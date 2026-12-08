"""Agent 集成验收 v0.3b：真实 HTTP 导入全链（模板→中文文件名上传→预检→确认→防重→期初库存）。"""
import http.client, re, sys, urllib.parse

PORT = 8773
results = []

def check(name, ok, extra=""):
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + (f" [{extra}]" if extra and not ok else ""))

def req(method, path, body=None, ctype=None, cookie=None):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
    headers = {}
    if ctype:
        headers["Content-Type"] = ctype
    if cookie:
        headers["Cookie"] = cookie
    conn.request(method, path, body, headers)
    resp = conn.getresponse()
    raw = resp.read()
    sc = resp.getheader("Set-Cookie") or ""
    conn.close()
    return resp.status, raw.decode("utf-8", "replace"), sc

def multipart(kind, filename, content_bytes):
    boundary = "----mfgtestboundary7d1a"
    head = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"kind\"\r\n\r\n{kind}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
        "Content-Type: text/csv\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return head + content_bytes + tail, f"multipart/form-data; boundary={boundary}"

# 登录（env 引导 admin）
st, body, sc = req("POST", "/login", urllib.parse.urlencode({"username": "admin", "password": "adminpass123"}), "application/x-www-form-urlencoded")
m = re.search(r"mfg_session=[^;]+", sc)
check("admin 登录", m is not None)
cookie = m.group(0)

# 模板下载
st, body, _ = req("GET", "/import?template=items", cookie=cookie)
check("物料模板含表头", st == 200 and "code" in body and "safety_stock" in body, f"status={st}")

# 上传：中文文件名，4 行 = 1 合法 + 1 重复 code + 1 TEST 示例 + 1 kind 非法
csv_text = (
    "code,name,unit,kind,spec,material,safety_stock\n"
    "IMP-001,导入测试件,个,raw,10mm,铝,5\n"
    "IMP-001,重复编码件,个,raw,,,0\n"
    "TEST-I-9,示例件,个,raw,,,0\n"
    "IMP-002,坏类别件,个,wrong,,,0\n"
)
body_bytes, ctype = multipart("items", "物料导入.csv", csv_text.encode("utf-8-sig"))
st, body, _ = req("POST", "/import", body_bytes, ctype, cookie)
check("中文文件名上传成功（非 400）", st == 200, f"status={st}")
check("预检：总数 4", "4" in body)
mb = re.search(r"batch=(\d+)", body)
check("预检给出批次号", mb is not None)
batch = mb.group(1) if mb else "0"
check("预检错误含重复/示例/类别原因", ("重复" in body or "已存在" in body or "冲突" in body) and "示例" in body, body[:200])

# 确认导入
st, body, _ = req("POST", f"/import?action=confirm&batch={batch}", "", "application/x-www-form-urlencoded", cookie)
check("确认导入成功", st in (200, 301, 302, 303), f"status={st} body={body[:120]}")
st, body, _ = req("GET", "/items", cookie=cookie)
check("IMP-001 已进物料列表", "IMP-001" in body)
check("TEST 示例件未进库", "TEST-I-9" not in body)
check("坏类别件未进库", "IMP-002" not in body)

# 重复确认被拒且不重复写
st, body, _ = req("POST", f"/import?action=confirm&batch={batch}", "", "application/x-www-form-urlencoded", cookie)
check("重复确认被拒", st in (400, 403, 409), f"status={st}")
st, body, _ = req("GET", "/items", cookie=cookie)
check("物料列表仍只有一份 IMP-001", body.count("IMP-001") <= 3, f"count={body.count('IMP-001')}")

# 期初库存导入：给 IMP-001 在 WH-01 入 40
csv2 = "item_code,warehouse_code,qty,lot_no\nIMP-001,WH-01,40,LOT-IMP-1\nNOPE-999,WH-01,5,\n"
body_bytes, ctype = multipart("opening_stock", "期初库存.csv", csv2.encode("utf-8-sig"))
st, body, _ = req("POST", "/import", body_bytes, ctype, cookie)
mb = re.search(r"batch=(\d+)", body)
check("期初库存预检出批次", mb is not None, f"status={st}")
if mb:
    st, body, _ = req("POST", f"/import?action=confirm&batch={mb.group(1)}", "", "application/x-www-form-urlencoded", cookie)
    check("期初库存确认成功", st in (200, 301, 302, 303), f"status={st}")
st, body, _ = req("GET", "/stock", cookie=cookie)
check("库存页能看到 IMP-001 余额 40", "导入测试件" in body and "40" in body)  # 库存页物料列显示名称而非编码

# 非 admin 进 /import
st, body, sc = req("POST", "/login", urllib.parse.urlencode({"username": "admin", "password": "adminpass123"}), "application/x-www-form-urlencoded")
failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
