"""Agent 集成验收 v0.3a：真实 HTTP 全链（setup→登录→建号→权限门→备份/导出）。"""
import http.client, re, sys, urllib.parse

BASE = ("127.0.0.1", 8771)
results = []

def call(method, path, data=None, cookie=None):
    conn = http.client.HTTPConnection(*BASE, timeout=10)
    headers = {}
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if cookie:
        headers["Cookie"] = cookie
    conn.request(method, path, body, headers)
    resp = conn.getresponse()
    raw = resp.read()
    set_cookie = resp.getheader("Set-Cookie") or ""
    conn.close()
    return resp.status, raw.decode("utf-8", "replace"), set_cookie

def check(name, ok, extra=""):
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + (f" [{extra}]" if extra and not ok else ""))

def session_cookie(set_cookie):
    m = re.search(r"mfg_session=[^;]+", set_cookie)
    return m.group(0) if m else None

# 1. 未登录且无用户 → 跳 /setup
st, body, _ = call("GET", "/")
check("空库首页跳 setup", st in (301, 302, 303))
st, body, sc = call("POST", "/setup", {"username": "admin", "password": "adminpass123", "display_name": "管理员"})
check("setup 建首个 admin", st in (301, 302, 303, 200), f"status={st}")
st, body, _ = call("GET", "/setup")
check("setup 建后锁定 403", st == 403, f"status={st}")

# 2. 错误密码进不去，正确密码进得去
st, body, sc = call("POST", "/login", {"username": "admin", "password": "wrongpass1"})
check("错误密码无会话", session_cookie(sc) is None)
st, body, sc = call("POST", "/login", {"username": "admin", "password": "adminpass123"})
admin_cookie = session_cookie(sc)
check("admin 登录拿到会话", admin_cookie is not None)
st, body, _ = call("GET", "/", cookie=admin_cookie)
check("admin 首页 200 含系统管理", st == 200 and "系统管理" in body)
st, body, _ = call("GET", "/")
check("无 Cookie 首页仍被拦", st in (301, 302, 303), f"status={st}")

# 3. admin 建 warehouse 用户
st, body, _ = call("POST", "/admin", {"action": "create_user", "username": "ck", "password": "ckpass1234", "role": "warehouse", "display_name": "仓库员"}, cookie=admin_cookie)
check("admin 建仓库用户", st in (200, 301, 302, 303), f"status={st}")
st, body, sc = call("POST", "/login", {"username": "ck", "password": "ckpass1234"})
ck_cookie = session_cookie(sc)
check("仓库用户可登录", ck_cookie is not None)

# 4. 权限硬门：仓库角色卖/审/管全拒，仓库动作放行
st, body, _ = call("POST", "/sales", {"action": "create_order", "customer_id": "1", "order_date": "2026-11-26", "due_date": "2026-12-15"}, cookie=ck_cookie)
check("仓库角色 POST 销售 → 403", st == 403, f"status={st}")
st, body, _ = call("GET", "/audit", cookie=ck_cookie)
check("仓库角色看审计 → 403", st == 403, f"status={st}")
st, body, _ = call("GET", "/admin", cookie=ck_cookie)
check("仓库角色进管理页 → 403", st == 403, f"status={st}")
st, body, _ = call("POST", "/warehouses", {"action": "create_warehouse", "code": "WH-02", "name": "二号仓"}, cookie=ck_cookie)
check("仓库角色建仓库放行", st in (200, 301, 302, 303), f"status={st}")
st, body, _ = call("GET", "/sales", cookie=ck_cookie)
check("仓库角色可读销售页但无写表单", st == 200 and 'action="create_order"' not in body and "create_order" not in body)

# 5. 备份与导出（admin）
st, body, _ = call("POST", "/admin", {"action": "create_backup"}, cookie=admin_cookie)
check("立即备份成功", st in (200, 301, 302, 303), f"status={st}")
st, body, _ = call("GET", "/admin", cookie=admin_cookie)
m = re.search(r"(mfg-\d{8}-\d{6}(?:-\d+)?\.db)", body)
check("备份列表出现新备份", m is not None)
if m:
    st, body, _ = call("GET", f"/admin?download={m.group(1)}", cookie=admin_cookie)
    check("备份可下载且是 SQLite 文件", st == 200 and body.startswith("SQLite format 3"), f"status={st}")
st, body, _ = call("GET", "/admin?download=../mfg.db", cookie=admin_cookie)
check("路径穿越被拒", st in (400, 404), f"status={st}")
conn = http.client.HTTPConnection(*BASE, timeout=10)
conn.request("GET", "/admin?export=1", headers={"Cookie": admin_cookie})
resp = conn.getresponse(); raw = resp.read(); conn.close()
check("全量导出是 zip", resp.status == 200 and raw[:2] == b"PK", f"status={resp.status}")

# 6. 登出后会话失效
st, body, sc = call("POST", "/logout", {}, cookie=ck_cookie)
st, body, _ = call("GET", "/", cookie=ck_cookie)
check("登出后旧会话失效", st in (301, 302, 303), f"status={st}")

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
