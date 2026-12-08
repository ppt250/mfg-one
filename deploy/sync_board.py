#!/usr/bin/env python3
"""把 git 上的更新推到线上站点（数据 + 代码两条线）。

每次运行的顺序：
  1. board / mfg 两个仓库各做一次 git pull --ff-only
  2. 数据线：看板的 data-snapshot.json 若有变化 -> 时区转换后 POST 到
     /board/ingest，线上立即可见，不重启、不动 MFG 数据库
  3. 代码线：对比本地 HEAD 与线上 /__version 里记录的提交
     - MFG 或看板的代码有更新 -> 生成 version.json（随发布一起上传）并返回 2，
       由调用方触发一次重新发布
     - 一致 -> 什么都不做

退出码：0 正常且线上已是最新；2 需要重新发布；1 出错
"""
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))          # mfg/deploy
ROOT = os.environ.get("MFG_SITE_ROOT") or os.path.abspath(os.path.join(HERE, "..", ".."))
BOARD = os.path.join(ROOT, "board")
MFG = os.path.join(ROOT, "mfg")
STATE = os.path.join(ROOT, ".sync-state.json")
VERSION = os.path.join(ROOT, "version.json")
LOG = os.path.join(ROOT, "sync.log")

SITE = os.environ.get("SYNC_BASE", "https://example-mfg.app.example.com")
SHARE = "sharecode=<YOUR_SHARECODE>"
INGEST = f"{SITE}/board/ingest?{SHARE}"
VERSION_URL = f"{SITE}/__version?{SHARE}"
# 快照里的 now 字段是 UTC（Agent 云电脑走 UTC），加 8 小时转本地
TZ_OFFSET_HOURS = 8


def read_pass():
    with open(os.path.join(ROOT, "auth.conf"), encoding="utf-8") as f:
        return f.read().strip().split(":", 1)[1]


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


def git(repo, *args):
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=180)
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def pull(repo, name):
    code, out, err = git(repo, "pull", "--ff-only", "-q")
    head = git(repo, "rev-parse", "--short", "HEAD")[1]
    if code != 0:
        log(f"! {name} 拉取失败：{(err or out).splitlines()[:1]}（当前 HEAD={head}）")
        return False, head
    log(f"  {name} 已同步，HEAD={head}")
    return True, head


def shift_now(snap):
    """把快照里的 UTC 时间转成本地时间，避免页面显示凌晨的时间。"""
    now = snap.get("now")
    if not isinstance(now, str) or ":" not in now:
        return snap
    try:
        hh, mm = now.split(":")[:2]
        total = ((int(hh) + TZ_OFFSET_HOURS) % 24) * 60 + int(mm)
        snap["now"] = f"{total // 60:02d}:{total % 60:02d}"
    except Exception:
        pass
    return snap


def post_json(url, payload, token, timeout=30):
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode(), method="POST",
        headers={"Content-Type": "application/json", "X-Sync-Token": token},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_json(url, token, timeout=20):
    req = urllib.request.Request(url, headers={"X-Sync-Token": token})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    token = read_pass()
    st = load_state()

    ok_board, board_head = pull(BOARD, "board")
    ok_mfg, mfg_head = pull(MFG, "mfg")
    if not (ok_board and ok_mfg):
        return 1

    # ---------- 数据线：看板快照 ----------
    snap_path = os.path.join(BOARD, "data-snapshot.json")
    if os.path.exists(snap_path):
        raw = open(snap_path, "rb").read()
        digest = hashlib.sha256(raw).hexdigest()[:16]
        if digest == st.get("snapshot_hash"):
            log("  看板快照无变化")
        else:
            snap = shift_now(json.loads(raw.decode("utf-8")))
            try:
                res = post_json(INGEST, snap, token)
                if not res.get("ok"):
                    log(f"! 快照推送被拒：{res}")
                    return 1
                st["snapshot_hash"] = digest
                save_state(st)
                log(f"  已推送看板快照 {len(raw)}B，线上 now={res.get('now')}")
            except Exception as e:
                log(f"! 快照推送失败：{e}")
                return 1
    else:
        log("! 找不到 board/data-snapshot.json")

    # ---------- 代码线：线上跑的是不是最新提交 ----------
    try:
        live = get_json(VERSION_URL, token)
    except Exception as e:
        log(f"! 读不到线上版本：{e}")
        return 1

    live_mfg, live_board = live.get("mfg"), live.get("board")
    if live_mfg == mfg_head and live_board == board_head:
        log(f"  线上代码已是最新（mfg={mfg_head} board={board_head}）")
        st["good"] = {"mfg": mfg_head, "board": board_head}
        save_state(st)
        return 0

    detail = []
    if live_mfg != mfg_head:
        detail.append(f"mfg {live_mfg or '(未记录)'} -> {mfg_head}")
    if live_board != board_head:
        detail.append(f"board {live_board or '(未记录)'} -> {board_head}")
    log("! 线上代码落后：" + "；".join(detail))
    with open(VERSION, "w", encoding="utf-8") as f:
        json.dump(
            {"mfg": mfg_head, "board": board_head,
             "built": f"{datetime.now():%Y-%m-%d %H:%M:%S}"},
            f, ensure_ascii=False, indent=2,
        )
    log("  已生成 version.json，需要重新发布后生效")
    return 2


if __name__ == "__main__":
    sys.exit(main())
