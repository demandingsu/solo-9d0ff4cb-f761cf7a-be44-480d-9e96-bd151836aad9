"""端到端实测脚本：对运行中的 API 演练完整裁判场景。

用法：先启动服务（uvicorn app.main:app --port 8000），再运行
    python scripts/e2e_demo.py
脚本只依赖标准库，打印每一步的请求与关键响应。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"
GUN = 1_700_000_000_000  # 固定发令时刻（毫秒），便于可重复演示


def call(method: str, path: str, payload: dict | None = None, params: dict | None = None):
    url = BASE + path
    if params:
        url += "?" + "&".join(f"{k}={v}" for k, v in params.items())
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def show(title: str, status: int, body: dict) -> None:
    print(f"\n=== {title} -> HTTP {status}")
    print(json.dumps(body, ensure_ascii=False, indent=2))


def main() -> int:
    # 0. 健康检查
    status, body = call("GET", "/health")
    if status != 200:
        print("服务未就绪，请先在 8000 端口启动 API", file=sys.stderr)
        return 1
    print("健康检查:", body)

    # 1. 初始化赛事：发令 + 三站（cp1 -> cp2 -> finish）
    status, body = call(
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
    show("1. 初始化赛事", status, body)

    # 2. 乱序补传：先传终点，再补 cp2、cp1（选手 BIB-1）
    for station, delta in [("finish", 180_000), ("cp2", 120_000), ("cp1", 60_000)]:
        st, body = call(
            "POST",
            "/punches",
            {"bib": "BIB-1", "station": station, "local_ms": GUN + delta},
        )
        assert st == 201, body
    print("\n2. 乱序补传 finish -> cp2 -> cp1 完成")

    # 3. 同站多刷：cp1 再刷两笔，一笔更早、一笔与 cp2 校正时刻相同
    for delta in (30_000, 120_000):
        st, body = call(
            "POST",
            "/punches",
            {"bib": "BIB-1", "station": "cp1", "local_ms": GUN + delta},
        )
        assert st == 201, body
    print("3. cp1 同站多刷两笔（+30s 更早；+120s 与 cp2 同时刻，应因非严格递增被弃）")

    status, body = call("GET", "/results/BIB-1")
    show("4. 查询成绩（期望完赛，链 30s->120s->180s，用时 180000ms）", status, body)
    assert body["status"] == "finished"
    assert body["elapsed_ms"] == 180_000
    assert [u["local_ms"] - GUN for u in body["used_punches"]] == [30_000, 120_000, 180_000]

    # 5. 裁判更正 cp1 时差 +45000（站钟偏慢 45 秒），在真实墙钟 60 秒后生效
    wall_now = int(time.time() * 1000)
    t0 = wall_now + 60_000
    status, body = call(
        "POST",
        "/admin/stations/cp1/offset",
        {"station": "cp1", "new_offset_ms": 45_000, "effective_from_ms": t0},
    )
    show("5. 裁判更正 cp1 时差 0 -> +45000，60 秒后生效（当前仍按旧时差）", status, body)
    assert body["active_offset_ms"] == 0  # 真实墙钟尚未到生效时刻

    # 6. 生效前查询：仍按旧时差，成绩不变（默认当前时刻，无需 at_ms）
    status, before = call("GET", "/results/BIB-1")
    show("6. 生效前查询（offset 仍为 0，用时仍 180000）", status, before)
    assert before["used_punches"][0]["offset_ms"] == 0
    assert before["elapsed_ms"] == 180_000

    # 7. 更正"待生效期间"照常收打卡（补一个 cp2 替代笔）
    st, body = call(
        "POST",
        "/punches",
        {"bib": "BIB-1", "station": "cp2", "local_ms": GUN + 90_000},
    )
    assert st == 201, body
    print("\n7. 待生效期间补传 cp2@+90s（已收下）")

    # 8. 生效后重判：cp1@+30s 校正为 +75s -> cp2 取 +90s -> finish +180s
    status, after = call("GET", "/results/BIB-1", params={"at_ms": t0})
    show("8. 生效后重判（cp1 offset=45000，链 75s->90s->180s，用时 180000）", status, after)
    assert after["used_punches"][0]["offset_ms"] == 45_000
    assert [u["corrected_ms"] - GUN for u in after["used_punches"]] == [75_000, 90_000, 180_000]
    assert after["stored_punches"] == 6  # 原始打卡全部保留

    # 9. DNF 选手：BIB-2 只打了 cp1
    call("POST", "/punches", {"bib": "BIB-2", "station": "cp1", "local_ms": GUN + 1_000})
    status, dnf = call("GET", "/results/BIB-2", params={"at_ms": t0})
    show("9. 未完赛选手（缺 cp2、finish）", status, dnf)
    assert dnf["status"] == "dnf"
    assert dnf["missing_stations"] == ["cp2", "finish"]

    # 10. 原始打卡审计
    status, raw = call("GET", "/punches/BIB-1", params={"at_ms": t0})
    show("10. BIB-1 全部原始打卡（6 笔，按站序/校正时刻排序）", status, raw)
    assert len(raw["punches"]) == 6

    # 11. 榜单快照语义：整份 /results 用同一个 at_ms；后补的打卡不混入已有榜单
    #     （跨请求并发由 pytest 用两个独立连接验证，这里验证对外可观测的字段）
    status, table = call("GET", "/results", params={"at_ms": t0})
    show("11. 整份榜单（每行 as_of_ms 相同，均取自本次取数时刻）", status, table)
    assert len({row["as_of_ms"] for row in table}) == 1
    assert table[0]["as_of_ms"] == t0
    by_bib = {row["bib"]: row for row in table}
    assert by_bib["BIB-1"]["status"] == "finished"
    assert by_bib["BIB-2"]["status"] == "dnf"

    # 榜单之后补传：BIB-2 补齐 cp2 + finish，下一次查询才完赛
    # （cp1 此时按 +45000 校正为 +46s，故 cp2 取 +90s、finish 取 +180s 才严格递增）
    for station, delta in [("cp2", 90_000), ("finish", 180_000)]:
        st, body = call(
            "POST",
            "/punches",
            {"bib": "BIB-2", "station": station, "local_ms": GUN + delta},
        )
        assert st == 201, body
    status, next_table = call("GET", "/results", params={"at_ms": t0})
    show("12. 下一次榜单：BIB-2 已按补传后的打卡完赛", status, next_table)
    by_bib = {row["bib"]: row for row in next_table}
    assert by_bib["BIB-2"]["status"] == "finished"
    assert by_bib["BIB-2"]["elapsed_ms"] == 180_000
    # 上一次榜单的 BIB-2 仍是 DNF，未被后续补传改写（快照已固定）

    print("\n全部断言通过 ✔  耗时约 {:.1f}s".format(time.time() - START))
    return 0


START = time.time()
if __name__ == "__main__":
    raise SystemExit(main())
