#!/usr/bin/env python3
"""COMRes 发版前压测：并发伸缩 + 可选洪水可用性。

合并自 tres_scale2 / tres_flood；参数化 base_url / 节点数 / 端口数 / 间隔 / 时长。
默认结束后撤销本脚本创建的 apply（自清理）。

示例：
  python scripts/loadtest_comres.py --base-url http://127.0.0.1:9100 \\
      --nodes 15 --ports 4 --interval 2 --duration 30 --mode scale

  python scripts/loadtest_comres.py --mode flood --nodes 40 --duration 60
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

_LAT_LOCK = threading.Lock()
_LAT: list[float] = []
_ERR_5XX = 0


def _call(base: str, method: str, path: str, body=None, token=None,
          headers=None, timeout=60):
    global _ERR_5XX
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    if headers:
        h.update(headers)
    req = urllib.request.Request(base + path, data=data, headers=h, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, st = r.read(), r.status
    except urllib.error.HTTPError as e:
        raw, st = e.read(), e.code
    except Exception as e:  # noqa: BLE001
        return "ERR", str(e), (time.perf_counter() - t0) * 1000
    dt = (time.perf_counter() - t0) * 1000
    with _LAT_LOCK:
        _LAT.append(dt)
        if isinstance(st, int) and st >= 500:
            _ERR_5XX += 1
    try:
        return st, json.loads(raw), dt
    except Exception:  # noqa: BLE001
        return st, raw[:200], dt


def _stats(tag: str) -> dict:
    global _ERR_5XX
    with _LAT_LOCK:
        lat = sorted(_LAT)
        _LAT.clear()
        n5 = _ERR_5XX
        _ERR_5XX = 0
    if not lat:
        print(f"{tag}: no data")
        return {}
    q = lambda p: lat[min(len(lat) - 1, int(p / 100 * (len(lat) - 1)))]
    out = {
        "n": len(lat),
        "p50": q(50),
        "p95": q(95),
        "max": max(lat),
        "mean": statistics.mean(lat),
        "5xx": n5,
    }
    print(
        f"{tag}: n={out['n']} mean={out['mean']:.0f}ms "
        f"p50={out['p50']:.0f} p95={out['p95']:.0f} "
        f"max={out['max']:.0f}ms 5xx={out['5xx']}"
    )
    return out


def _ports(i: int, k: int, churn: int = 0) -> list[dict]:
    res = []
    for j in range(k):
        pn = 30000 + i * 20 + j + churn
        res.append({
            "slot": 1 + j,
            "com": f"COM{i}_{j}",
            "baud": 115200,
            "health_state": "online",
            "endpoint": f"tcp://127.0.0.1:{pn}",
            "tcp_port": pn,
            "com_key": f"127.0.0.1:{pn}",
        })
    return res


def _get_nodes(base: str, n: int, prefix: str, auto_approve_hint: bool = True):
    """申请节点。1.2.5 默认 auto_approve=false 时需管理面先开，或传 enroll token。"""
    out = []
    for i in range(n):
        st, b, _ = _call(
            base, "POST", "/api/comres/apply",
            {"client_id": f"{prefix}-{i}", "display_name": f"{prefix}-{i}"},
        )
        if st in (200, 202) and isinstance(b, dict) and b.get("node_token"):
            out.append({"node_id": b["node_id"], "token": b["node_token"],
                        "i": i, "request_id": b.get("request_id")})
        elif st == 202:
            print(f"apply pending (auto_approve=false?): client {prefix}-{i} "
                  f"request_id={b.get('request_id') if isinstance(b, dict) else b}")
        else:
            print(f"apply failed st={st} body={b!r}")
    if auto_approve_hint and len(out) < n:
        print("提示：若大量 pending，请在管理面开启 auto_approve 或配置 "
              "COMRES_APPLY_AUTO_APPROVE=true / COMRES_ENROLL_TOKEN 后再压测。")
    return out


def _cleanup(base: str, nodes: list, admin_cookie: str | None):
    if not admin_cookie:
        print("cleanup skipped (no --admin-cookie)")
        return
    for n in nodes:
        rid = n.get("request_id")
        if not rid:
            continue
        st, b, _ = _call(
            base, "POST", f"/api/comres/applications/{rid}/revoke",
            {}, headers={"Cookie": admin_cookie},
        )
        print(f"revoke {rid}: {st}")


def mode_scale(base: str, nodes: list, ports: int, rounds: int, interval: float):
    print("== scale ==", time.strftime("%H:%M:%S"))

    def round_(subset, k, beat=0):
        def one(n):
            return _call(
                base, "POST", "/api/comres/heartbeat",
                {"node_id": n["node_id"], "ports": _ports(n["i"], k, beat)},
                token=n["token"],
            )
        with ThreadPoolExecutor(max_workers=max(1, len(subset))) as ex:
            list(ex.map(one, subset))

    for k in (1, ports):
        for conc in (1, 5, 10, min(20, len(nodes)), len(nodes)):
            if conc > len(nodes):
                continue
            round_(nodes[:conc], k)
            _stats(f"conc={conc:2d} ports={k}")

    print(f"\n== {len(nodes)} nodes x{ports} ports x{rounds} rounds ==")
    for beat in range(rounds):
        round_(nodes, ports, beat=beat)
        if interval > 0:
            time.sleep(interval)
    _stats(f"{len(nodes)}x{ports} continuous")

    print("\n== read-only ==")
    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(lambda _: _call(base, "GET", "/api/health"), range(10)))
    _stats("health x10")


def mode_flood(base: str, nodes: list, ports: int, duration: float, interval: float):
    print("== flood ==", time.strftime("%H:%M:%S"))
    if len(nodes) < 2:
        print("need >=2 nodes")
        return
    victim = nodes[0]
    noise = nodes[1:]
    stop = time.time() + duration
    v_lat: list[float] = []
    h_lat: list[float] = []
    lock = threading.Lock()

    def flood_one(n):
        while time.time() < stop:
            _call(
                base, "POST", "/api/comres/heartbeat",
                {"node_id": n["node_id"], "ports": _ports(n["i"], ports)},
                token=n["token"],
            )

    def victim_loop():
        while time.time() < stop:
            _, _, dt = _call(
                base, "POST", "/api/comres/heartbeat",
                {"node_id": victim["node_id"],
                 "ports": _ports(victim["i"], ports)},
                token=victim["token"],
            )
            with lock:
                v_lat.append(dt)
            time.sleep(max(interval, 0.1))

    def health_loop():
        while time.time() < stop:
            _, _, dt = _call(base, "GET", "/api/health")
            with lock:
                h_lat.append(dt)
            time.sleep(max(interval, 0.1))

    ts = [threading.Thread(target=flood_one, args=(n,), daemon=True) for n in noise]
    tv = threading.Thread(target=victim_loop, daemon=True)
    th = threading.Thread(target=health_loop, daemon=True)
    for t in ts:
        t.start()
    tv.start()
    th.start()
    tv.join()
    th.join()
    for t in ts:
        t.join(timeout=5)

    def _p(tag, lat):
        if not lat:
            print(tag, "no data")
            return
        lat = sorted(lat)
        q = lambda p: lat[min(len(lat) - 1, int(p / 100 * (len(lat) - 1)))]
        print(f"{tag}: n={len(lat)} p50={q(50):.0f} p95={q(95):.0f} max={max(lat):.0f}ms")

    _p(f"victim heartbeat (under {len(noise)}-node flood)", v_lat)
    _p("health (under flood)", h_lat)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="TRES COMRes loadtest")
    ap.add_argument("--base-url", default="http://127.0.0.1:9100")
    ap.add_argument("--nodes", type=int, default=15)
    ap.add_argument("--ports", type=int, default=4)
    ap.add_argument("--interval", type=float, default=2.0,
                    help="heartbeat spacing in continuous/flood victim loops")
    ap.add_argument("--duration", type=float, default=30.0,
                    help="flood duration seconds")
    ap.add_argument("--rounds", type=int, default=5,
                    help="continuous heartbeat rounds in scale mode")
    ap.add_argument("--mode", choices=("scale", "flood", "both"), default="scale")
    ap.add_argument("--prefix", default="lt-load")
    ap.add_argument("--admin-cookie", default="",
                    help="session cookie for revoke cleanup, e.g. tres_session=...")
    ap.add_argument("--no-cleanup", action="store_true")
    args = ap.parse_args(argv)

    base = args.base_url.rstrip("/")
    nodes = _get_nodes(base, args.nodes, args.prefix)
    print(f"nodes ready: {len(nodes)}/{args.nodes}")
    if not nodes:
        return 2

    try:
        if args.mode in ("scale", "both"):
            mode_scale(base, nodes, args.ports, args.rounds, args.interval)
        if args.mode in ("flood", "both"):
            mode_flood(base, nodes, args.ports, args.duration, args.interval)
    finally:
        if not args.no_cleanup:
            _cleanup(base, nodes, args.admin_cookie or None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
