"""读写混合压力：榜单查询与补传 / 校时同时进行，检查 5xx 与快照一致性。

写路径用普通会话（隐式延迟事务），榜单取数用只读快照会话；这里从 HTTP
层验证两类请求并发时互不干扰、且每次榜单内部一致。
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"
GUN = 1_700_000_000_000
READERS = 4
WRITERS = 8
WRITES_PER_WRITER = 60


def _request(method, path, payload=None, params=None):
    url = BASE + path
    if params:
        url += "?" + "&".join(f"{k}={v}" for k, v in params.items())
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.status, json.loads(resp.read().decode())


def main():
    _request("POST", "/admin/setup", {
        "gun_ms": GUN,
        "stations": [
            {"name": "cp1", "initial_offset_ms": 0},
            {"name": "cp2", "initial_offset_ms": 0},
            {"name": "finish", "initial_offset_ms": 0},
        ],
    })
    # 垫底数据，让榜单查询有实际耗时
    for chunk in range(20):
        _request("POST", "/punches/batch", {
            "punches": [
                {"bib": f"S{chunk * 20 + i}", "station": st, "local_ms": GUN + d}
                for i in range(20)
                for st, d in [("cp1", 10_000), ("cp2", 20_000), ("finish", 30_000)]
            ]
        })

    at = GUN + 5_000_000
    failures = []
    lock = threading.Lock()
    stop = threading.Event()

    def reader(n):
        while not stop.is_set():
            try:
                status, rows = _request("GET", "/results", params={"at_ms": at})
            except Exception as e:  # noqa: BLE001
                with lock:
                    failures.append(f"reader {n}: {e!r}")
                continue
            if status != 200:
                with lock:
                    failures.append(f"reader {n}: HTTP {status}")
                continue
            if {r["as_of_ms"] for r in rows} != {at}:
                with lock:
                    failures.append(f"reader {n}: mixed as_of_ms")
            offsets = {
                r["used_punches"][0]["offset_ms"]
                for r in rows
                if r["bib"].startswith("S") and r["used_punches"]
            }
            if len(offsets) != 1:
                with lock:
                    failures.append(f"reader {n}: mixed cp1 offsets {offsets}")

    def writer(n):
        for i in range(WRITES_PER_WRITER):
            bib = f"W{n}-{i}"
            try:
                status, _ = _request("POST", "/punches/batch", {
                    "punches": [
                        {"bib": bib, "station": st, "local_ms": GUN + d}
                        for st, d in [("cp1", 10_000), ("cp2", 20_000), ("finish", 30_000)]
                    ]
                })
                if status != 201:
                    with lock:
                        failures.append(f"writer {n}.{i}: HTTP {status}")
            except Exception as e:  # noqa: BLE001
                with lock:
                    failures.append(f"writer {n}.{i}: {e!r}")
            if i % 10 == 0:
                try:
                    status, _ = _request("POST", "/admin/stations/cp1/offset", {
                        "station": "cp1",
                        "new_offset_ms": 0,
                        "effective_from_ms": at - 1,
                    })
                    if status != 200:
                        with lock:
                            failures.append(f"writer {n}.{i} offset: HTTP {status}")
                except Exception as e:  # noqa: BLE001
                    with lock:
                        failures.append(f"writer {n}.{i} offset: {e!r}")

    readers = [threading.Thread(target=reader, args=(n,)) for n in range(READERS)]
    writers = [threading.Thread(target=writer, args=(n,)) for n in range(WRITERS)]
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join()
    stop.set()
    for t in readers:
        t.join()

    print(f"requests: {WRITERS * WRITES_PER_WRITER} batches + reads")
    print("FAILURES:", failures[:10] if failures else "none", "total:", len(failures))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
