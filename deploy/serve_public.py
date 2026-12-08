#!/usr/bin/env python3
"""统一入口：一个公网端口同时承载两套系统。

    /            -> MFG-ONE（mfg/app.py）
    /board       -> Agent 工作台看板（board/server.py）
    /board/ingest-> 看板快照注入接口（供定时同步任务推送最新 data-snapshot.json）

为什么这么做：
  1. 发布平台「一个对话只能挂一个应用」，两个项目没法各自独立上线；
     合成一个站才能让两套系统共用一个链接。
  2. 平台反代会剥掉 Authorization 头、改写 Host、把请求头名统一转小写，
     所以门禁必须自带 Cookie 通道，Origin 必须对齐，匹配必须大小写不敏感。
  3. 看板的数据快照由外部定时任务 POST 进来、落盘后立即生效（collect() 每次
     请求现读文件），因此数据更新不需要重新发布、不会碰 MFG 的 SQLite 库。

口令：同目录 auth.conf（内容 "user:pass"）或环境变量 AB_AUTH。
"""
import atexit
import base64
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import shell

HERE = os.path.dirname(os.path.abspath(__file__))          # mfg/deploy
# 站点根：auth.conf / open-access.flag / version.json / mfg/ / board/ 都在这儿。
# 网关实现住在 mfg 仓库里（跟着业务代码走版本），运行时由站点根那个 6 行启动器
# 用 MFG_SITE_ROOT 指过来；直接跑本文件时按上两级推（mfg/deploy -> mfg -> 站点根）。
ROOT = os.environ.get("MFG_SITE_ROOT") or os.path.abspath(os.path.join(HERE, "..", ".."))
PUB_PORT = int(os.environ.get("PORT", "3000"))
MFG_PORT = PUB_PORT + 1
BOARD_PORT = PUB_PORT + 2
AUTH_FILE = os.path.join(ROOT, "auth.conf")
REALM = "MFG-ONE"  # HTTP 头只能 latin-1，realm 必须是 ASCII
COOKIE = "ab_auth"

BOARD_DIR = os.path.join(ROOT, "board")
BOARD_SEED = os.path.join(BOARD_DIR, "data-snapshot.json")
BOARD_LIVE = os.path.join(BOARD_DIR, "live-snapshot.json")

HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer",
       "upgrade", "proxy-authenticate", "proxy-authorization"}
FS_LOCK = threading.Lock()


def load_auth():
    raw = os.environ.get("AB_AUTH", "").strip()
    if not raw and os.path.exists(AUTH_FILE):
        with open(AUTH_FILE, encoding="utf-8") as f:
            raw = f.read().strip()
    if ":" not in raw:
        sys.exit("[fatal] 没有配置访问口令（auth.conf 或 AB_AUTH），拒绝无口令上线")
    return raw.split(":", 1)


USER, PASS = load_auth()
TOKEN = base64.b64encode(f"{USER}:{PASS}".encode()).decode()
EXPECTED = "Basic " + TOKEN
# 关掉访问口令：只要站点目录里存在 open-access.flag，就对所有请求放行。
# 同步用的 /board/ingest、/__version 仍然校验 X-Sync-Token，不受开关影响。
NO_AUTH = os.path.exists(os.path.join(ROOT, "open-access.flag"))

# ---------- MFG 自动登录 ----------
# MFG-ONE 自带账号体系：未登录一律 302 到 /login，新建库还会先逼你去 /setup。
# 用户要求两个入口都直接进驾驶舱，所以由入口层持有一个受管账号，在内部换取
# mfg_session 后替访客带上。app.py 一行不改：登录、审计、权限、同源校验全部
# 照原逻辑工作，只是没人再看到登录页。
AUTO_FILE = os.path.join(ROOT, "mfg-autologin.conf")


def load_auto_auth():
    """优先使用环境变量，其次读取 mfg-autologin.conf。"""
    raw = os.environ.get("MFG_AUTO_AUTH", "").strip()
    if not raw and os.path.exists(AUTO_FILE):
        with open(AUTO_FILE, encoding="utf-8") as f:
            raw = f.read().strip()
    if ":" in raw:
        user, password = raw.split(":", 1)
        if user.strip() and password.strip():
            return user, password
    sys.exit("[fatal] 缺少有效的自动登录配置（mfg-autologin.conf 或 MFG_AUTO_AUTH），拒绝启动")


AUTO_USER, AUTO_PASS = load_auto_auth()
_auto = {"token": "", "lock": threading.Lock()}


def mfg_login(force=False):
    """内部登录取会话 token。串行化，避免并发访问时炸出一堆会话。"""
    with _auto["lock"]:
        if _auto["token"] and not force:
            return _auto["token"]
        body = urllib.parse.urlencode({"username": AUTO_USER, "password": AUTO_PASS}).encode()
        host = f"127.0.0.1:{MFG_PORT}"
        cookie = ""
        conn = http.client.HTTPConnection("127.0.0.1", MFG_PORT, timeout=15)
        try:
            # 直连上游端口，不过门禁；Origin 与 Host 对齐，才能通过 app.py 的同源校验
            conn.request("POST", "/login", body=body, headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Content-Length": str(len(body)),
                "Host": host,
                "Origin": "http://" + host,
            })
            resp = conn.getresponse()
            resp.read()
            cookie = resp.getheader("Set-Cookie") or ""
        except Exception:
            cookie = ""
        finally:
            conn.close()
        token = ""
        if "mfg_session=" in cookie:
            token = cookie.split("mfg_session=", 1)[1].split(";", 1)[0].strip()
        _auto["token"] = token
        return token


def seed_snapshot():
    """首启时用仓库自带的快照垫底，之后由注入接口覆盖。"""
    if not os.path.exists(BOARD_LIVE) and os.path.exists(BOARD_SEED):
        with open(BOARD_SEED, "rb") as src, open(BOARD_LIVE, "wb") as dst:
            dst.write(src.read())


def wait_port(port, timeout=40):
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.3)
    return False


def start_children():
    seed_snapshot()

    env = dict(os.environ)
    env["MFG_PORT"] = str(MFG_PORT)
    env["MFG_BIND"] = "127.0.0.1"
    # 不再由门禁接管内网认证，改为交给 app.py 自带的 bootstrap_account()：
    # 库是空的时候（新沙箱）它会用这组账号自动建管理员，自动登录才不会落空。
    env["MFG_AUTH_USER"] = AUTO_USER
    env["MFG_AUTH_PASS"] = AUTO_PASS
    mfg = subprocess.Popen([sys.executable, os.path.join(ROOT, "mfg", "app.py")],
                           cwd=os.path.join(ROOT, "mfg"), env=env)

    benv = dict(os.environ)
    benv["AB_PORT"] = str(BOARD_PORT)
    benv["AB_SNAPSHOT"] = BOARD_LIVE
    benv["AB_TASKS"] = os.path.join(BOARD_DIR, "tasks.json")
    board = subprocess.Popen([sys.executable, os.path.join(BOARD_DIR, "server.py")],
                             cwd=BOARD_DIR, env=benv)

    atexit.register(lambda: (mfg.terminate(), board.terminate()))
    return mfg, board


def cookie_token(cookie_header):
    for part in (cookie_header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE:
            return v
    return ""


def sharecode_of(query):
    return urllib.parse.parse_qs(query).get("sharecode", [""])[0]


class Gate(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "unified"

    # ---------- 门禁 ----------
    def _deny(self):
        body = b"401 Unauthorized"
        self.send_response(401)
        self.send_header("WWW-Authenticate", f'Basic realm="{REALM}", charset="UTF-8"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check(self):
        if NO_AUTH:
            return True
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if qs.get("k", [""])[0] == PASS:
            rest = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query) if k != "k"]
            target = parsed.path or "/"
            if rest:
                target += "?" + urllib.parse.urlencode(rest)
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header(
                "Set-Cookie",
                f"{COOKIE}={TOKEN}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000",
            )
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        if self.headers.get("Authorization", "") == EXPECTED:
            return True
        if cookie_token(self.headers.get("Cookie", "")) == TOKEN:
            return True
        self._deny()
        return False

    def _sync_token_ok(self):
        for k, v in self.headers.items():
            if k.lower() == "x-sync-token" and v == PASS:
                return True
        return cookie_token(self.headers.get("Cookie", "")) == TOKEN

    def _origin_ok(self, origin):
        """同源校验在入口完成：只接受与本请求 Host 一致的 Origin。

        平台反代会改写 Host，所以按「请求里带的 Host」和各跳转层级都放行，
        但排除 null / 任意第三方站点。
        """
        try:
            netloc = urllib.parse.urlsplit(origin).netloc.lower()
        except Exception:
            return False
        if not netloc:
            return False
        host = (self.headers.get("Host") or "").lower()
        xfh = ""
        for k, v in self.headers.items():
            if k.lower() in ("x-forwarded-host", "x-forwarded-server"):
                xfh = v.lower().split(",")[0].strip()
        allowed = {
            host, xfh,
            "example-mfg.app.example.com",
            f"127.0.0.1:{PUB_PORT}", f"localhost:{PUB_PORT}",
        }
        allowed |= {h.strip().lower() for h in os.environ.get("ORIGIN_ALLOW", "").split(",") if h.strip()}
        return netloc in allowed

    # ---------- 快照注入 ----------
    def _ingest(self):
        if not self._sync_token_ok():
            self._json(403, {"ok": False, "error": "bad token"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict) or "usage" not in data:
                raise ValueError("缺少 usage 字段，不是有效的看板快照")
        except Exception as e:
            self._json(400, {"ok": False, "error": f"invalid snapshot: {e}"})
            return
        with FS_LOCK:
            tmp = BOARD_LIVE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, BOARD_LIVE)
        self._json(200, {"ok": True, "now": data.get("now"), "bytes": len(raw)})

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---------- 转发 ----------
    def _forward(self):
        path = urllib.parse.urlparse(self.path).path
        is_board = path == "/board" or path.startswith("/board/")

        # 注入接口只认 X-Sync-Token / 门禁 Cookie，不能被口令重定向拦截
        if path == "/board/ingest":
            self._ingest()
            return

        # 版本探针：同步脚本靠它判断线上代码是不是最新
        if path == "/__version":
            if not self._sync_token_ok():
                self._json(403, {"ok": False, "error": "bad token"})
                return
            vp = os.path.join(ROOT, "version.json")
            try:
                with open(vp, encoding="utf-8") as f:
                    info = json.load(f)
            except Exception:
                info = {}
            self._json(200, info)
            return

        if not self._check():
            return

        # 统一外壳的资源：手机添加到桌面用，不进子服务
        if path == "/manifest.webmanifest":
            body = shell.manifest(sharecode_of(urllib.parse.urlparse(self.path).query))
            self.send_response(200)
            self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/icons/app.svg":
            body = shell.ICON.encode()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else None

        if is_board:
            port = BOARD_PORT
            # 看板子服务只认精确的 "/" 和 "/index.html"，任何多余查询串都会 404。
            # 平台强制带 sharecode，所以这里只把它自己的参数（如 range=30）透传过去。
            parsed = urllib.parse.urlparse(self.path)
            up_path = parsed.path[len("/board"):] or "/"
            if not up_path.startswith("/"):
                up_path = "/" + up_path
            keep = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query)
                    if k not in ("sharecode", "k", "code")]
            if keep:
                up_path += "?" + urllib.parse.urlencode(keep)
        else:
            port = MFG_PORT
            up_path = self.path or "/"

        headers = {}
        for k, v in self.headers.items():
            if k.lower() in HOP or k.lower() in ("authorization", "content-length", "x-sync-token"):
                continue
            headers[k] = v

        # app.py 用 Origin 的 netloc 与 HTTP_HOST 比对做同源校验，但平台反代会改写
        # Host，这个比对在公网上永远失败（400 无效表单来源）。做法是：在本层把
        # Origin 校验接管掉，通过后直接剥掉 Origin/Referer，让下游比对自然通过。
        origin_keys = [x for x in headers if x.lower() == "origin"]
        if origin_keys:
            origin = headers[origin_keys[0]]
            if not self._origin_ok(origin):
                body = b"403 cross-origin form blocked"
                self.send_response(403)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            for k in origin_keys:
                headers.pop(k, None)
        for k in [x for x in headers if x.lower() == "referer"]:
            headers.pop(k, None)

        if body is not None:
            headers["Content-Length"] = str(len(body))

        # 驾驶舱侧：登录页、初始设置页、退出登录一律不出现在浏览器里。
        if not is_board:
            entry = urllib.parse.urlparse(self.path).path
            if entry in ("/login", "/setup", "/logout") and mfg_login():
                self.send_response(303)  # 303 强制浏览器改用 GET 落地
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

        def call(token):
            h = dict(headers)
            if not is_board:
                if token:
                    h["Cookie"] = f"mfg_session={token}"
                else:
                    h.pop("Cookie", None)
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
            try:
                c.request(self.command, up_path, body=body, headers=h)
                r = c.getresponse()
                return r.status, r.getheaders(), r.read()
            finally:
                c.close()

        try:
            token = "" if is_board else mfg_login()
            if not is_board and not token:
                # 拿不到内部会话就如实报错，绝不把 /login 重定向成死循环
                msg = "503 cockpit session unavailable (check mfg-autologin.conf)".encode()
                self.send_response(503)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(msg)))
                self.end_headers()
                self.wfile.write(msg)
                return

            status, rheaders, data = call(token)

            # 会话过期或被 /logout 销毁时，换一个再发一次
            if not is_board and status in (301, 302, 303):
                loc = next((v for k, v in rheaders if k.lower() == "location"), "")
                if loc.startswith("/login") or loc.startswith("/setup"):
                    status, rheaders, data = call(mfg_login(force=True))

            ctype = next((v for k, v in rheaders if k.lower() == "content-type"), "").lower()

            if "text/html" in ctype and status == 200 and self.command == "GET":
                sc = sharecode_of(urllib.parse.urlparse(self.path).query)
                # 看板是单页应用，把 /api 指到 /board/api
                if is_board:
                    data = data.replace(b'fetch("/api"', b'fetch("/board/api"')
                data = shell.inject(data, "board" if is_board else "mfg", sc)

            self.send_response(status)
            for k, v in rheaders:
                if k.lower() in HOP or k.lower() == "content-length":
                    continue
                if k.lower() == "location" and is_board and v.startswith("/"):
                    v = "/board" + v
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except Exception as e:
            msg = f"502 upstream error: {e}".encode()
            self.send_response(502)
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)

    do_GET = _forward
    do_POST = _forward
    do_HEAD = _forward
    do_PUT = _forward
    do_DELETE = _forward

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    start_children()
    if not wait_port(MFG_PORT) or not wait_port(BOARD_PORT):
        sys.exit("[fatal] 子服务未能在 40 秒内就绪")
    print(f"gate 0.0.0.0:{PUB_PORT} -> mfg:{MFG_PORT} board:{BOARD_PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PUB_PORT), Gate).serve_forever()
