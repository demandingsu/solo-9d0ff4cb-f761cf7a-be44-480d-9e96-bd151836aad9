"""写并发压力：多线程同时补传打卡 / 校时，检查是否出现 5xx。

显式 BEGIN 后每个事务从第一条 SELECT 起持读快照；写请求"先读后写"能否
在 WAL 下安全升级，用本脚本验证。
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"
GUN = 1_700_000_000_000


def post(path, payload):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(payload).encode(), method="POST"
    )
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:  # noqa: BLE001
        return repr(e)


def main():
    post("/admin/setup", {
        "gun_ms": GUN,
        "stations": [
            {"name": "cp1", "initial_offset_ms": 0},
            {"name": "cp2", "initial_offset_ms": 0},
            {"name": "finish", "initial_offset_ms": 0},
        ],
    })

    errors = []
    lock = threading.Lock()

    def worker(n):
        for i in range(40):
            status = post("/punches", {
                "bib": f"W{n}-{i}",
                "station": ["cp1", "cp2", "finish"][i % 3],
                "local_ms": GUN + 1000 + i,
            })
            if status != 201:
                with lock:
                    errors.append((n, i, status))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("errors:", errors[:10], "total:", len(errors))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
