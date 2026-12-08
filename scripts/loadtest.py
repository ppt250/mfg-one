"""并发压测（Agent 集成验收用）：20 并发用户混合读写，统计错误率与延迟。

用法：先起一个临时实例（种子库 + env 引导 admin），再运行本脚本指向其端口。
python3 scripts/loadtest.py --port 8773 --users 20 --rounds 30
"""
import argparse, http.client, re, statistics, threading, time, urllib.parse

def req(port, method, path, data=None, cookie=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    headers, body = {}, None
    if data is not None:
        body = urllib.parse.urlencode(data)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if cookie:
        headers["Cookie"] = cookie
    t0 = time.perf_counter()
    conn.request(method, path, body, headers)
    resp = conn.getresponse()
    raw = resp.read()
    dt = time.perf_counter() - t0
    sc = resp.getheader("Set-Cookie") or ""
    conn.close()
    return resp.status, raw, sc, dt

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8773)
    ap.add_argument("--users", type=int, default=20)
    ap.add_argument("--rounds", type=int, default=30)
    ap.add_argument("--password", default="adminpass123")
    args = ap.parse_args()

    st, _, sc, _ = req(args.port, "POST", "/login", {"username": "admin", "password": args.password})
    m = re.search(r"mfg_session=[^;]+", sc)
    assert m, f"login failed: {st}"
    cookie = m.group(0)

    lat, errors = [], []
    lock = threading.Lock()

    def worker(uid):
        for i in range(args.rounds):
            try:
                if i % 5 == 4:
                    st, raw, _, dt = req(args.port, "POST", "/warehouses",
                                         {"action": "create_warehouse", "code": f"LT-{uid}-{i}", "name": f"压测仓{uid}-{i}"},
                                         cookie)
                    ok = st in (200, 301, 302, 303)
                else:
                    path = ["/", "/stock", "/items", "/todos"][i % 4]
                    st, raw, _, dt = req(args.port, "GET", path, cookie=cookie)
                    ok = st == 200
                with lock:
                    lat.append(dt)
                    if not ok:
                        errors.append((uid, i, st))
            except Exception as e:  # noqa: BLE001
                with lock:
                    errors.append((uid, i, repr(e)))

    threads = [threading.Thread(target=worker, args=(u,)) for u in range(args.users)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - t0

    total = args.users * args.rounds
    lat.sort()
    p95 = lat[int(len(lat) * 0.95) - 1] if lat else 0
    print(f"并发用户 {args.users} × {args.rounds} 轮 = {total} 请求，墙钟 {wall:.1f}s（{total / wall:.0f} req/s）")
    print(f"成功 {len(lat)}/{total}，错误 {len(errors)}：{errors[:5]}")
    if lat:
        print(f"延迟 p50 {statistics.median(lat) * 1000:.0f}ms / p95 {p95 * 1000:.0f}ms / max {lat[-1] * 1000:.0f}ms")

if __name__ == "__main__":
    main()
