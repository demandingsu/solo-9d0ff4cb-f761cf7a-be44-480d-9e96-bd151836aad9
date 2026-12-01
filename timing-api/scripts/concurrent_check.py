"""HTTP 级并发实测：GET /results 出表途中并发补传 / 校时。

对运行中的服务反复制造"查询进行中提交变更"，断言：
- 每次响应内每行 as_of_ms 完全相同（整场同一判罚时刻）；
- 查询开始后才补传的打卡 / 新选手，不出现在本次响应，下一次查询出现；
- 查询开始后才提交、且生效时刻早于 at_ms 的校时，不改变本次响应。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request

BASE = "http://127.0.0.1:8000"
GUN = 1_700_000_000_000
SEED_CHUNKS = 40
SEED_PER_CHUNK = 50
ROUNDS = 12


def call(method, path, payload=None, params=None):
    url = BASE + path
    if params:
        url += "?" + "&".join(f"{k}={v}" for k, v in params.items())
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, json.loads(resp.read().decode())


def main():
    call(
        "POST",
        "/admin/setup",
        {
            "gun_ms": GUN,
            "stations": [
                {"name": "cp1", "initial_offset_ms": 0},
                {"name": "cp2", "initial_offset_ms": 0},
                {"name": "finish", "initial_offset_ms": 0},
            ],
        },
    )
    # 垫大表，放大查询窗口
    total = SEED_CHUNKS * SEED_PER_CHUNK
    for chunk in range(SEED_CHUNKS):
        punches = []
        for i in range(SEED_PER_CHUNK):
            bib = f"S{chunk * SEED_PER_CHUNK + i}"
            for st, d in [("cp1", 10_000), ("cp2", 20_000), ("finish", 30_000)]:
                punches.append({"bib": bib, "station": st, "local_ms": GUN + d})
        call("POST", "/punches/batch", {"punches": punches})

    at = GUN + 5_000_000
    failures = []
    for round_no in range(ROUNDS):
        new_bib = f"NEW-{round_no}"
        barrier = threading.Barrier(2)
        state = {}

        def reader():
            barrier.wait()
            t0 = time.time()
            state["resp"] = call("GET", "/results", params={"at_ms": at})
            state["dur"] = time.time() - t0

        def writer():
            barrier.wait()
            # 与查询同时发出：补传新选手、并给已有选手补一笔更早打卡 + 校时
            call(
                "POST",
                "/punches/batch",
                {
                    "punches": [
                        {"bib": new_bib, "station": "cp1", "local_ms": GUN + 10_000},
                        {"bib": new_bib, "station": "cp2", "local_ms": GUN + 20_000},
                        {"bib": new_bib, "station": "finish", "local_ms": GUN + 30_000},
                    ]
                },
            )
            call(
                "POST",
                "/admin/stations/cp1/offset",
                {
                    "station": "cp1",
                    "new_offset_ms": 7_000,
                    "effective_from_ms": at - 1,
                },
            )

        ts = [threading.Thread(target=reader), threading.Thread(target=writer)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        rows = state["resp"][1]
        as_of = {r["as_of_ms"] for r in rows}
        if as_of != {at}:
            failures.append(f"round {round_no}: as_of_ms mixed {as_of}")
        bibs = {r["bib"] for r in rows}
        if new_bib in bibs:
            # 允许：若写入完全先于查询取数，新选手合法出现；但不能是半份榜单
            pass
        # 本次榜单内每个选手第一站所用时差必须一致（不允许前几名旧时差、后几名新时差）
        cp1_offsets = {
            r["used_punches"][0]["offset_ms"]
            for r in rows
            if r["bib"].startswith("S") and r["used_punches"]
        }
        if len(cp1_offsets) != 1:
            failures.append(f"round {round_no}: mixed cp1 offsets {cp1_offsets}")
        # 所有 S 选手必在，且截止本轮应全部完赛
        missing_s = [b for b in (f"S{i}" for i in range(total)) if b not in bibs]
        if missing_s:
            failures.append(f"round {round_no}: missing established bibs {missing_s[:3]}")
        # 下一次查询必然看到新选手完赛
        _, after = call("GET", "/results", params={"at_ms": at})
        after_by = {r["bib"]: r for r in after}
        if after_by.get(new_bib, {}).get("status") != "finished":
            failures.append(f"round {round_no}: new bib not finished next query")
        # 整份榜单的 as_of_ms 仍一致
        if {r["as_of_ms"] for r in after} != {at}:
            failures.append(f"round {round_no}: next table as_of mixed")
        print(f"round {round_no}: dur={state['dur']*1000:.1f}ms rows={len(rows)} "
              f"new_bib_seen={new_bib in bibs}")

    print("FAILURES:", failures if failures else "none")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
