"""核心规则测试：乱序补传、同站多刷、严格递增、时差更正交错。"""

from tests.conftest import GUN, setup_race


def _punch(client, bib, station, local_ms):
    r = client.post(
        "/punches",
        json={"bib": bib, "station": station, "local_ms": local_ms},
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_out_of_order_backfill_and_strict_increase(client):
    """乱序补传后按站序取链；相等校正时刻因非严格递增被跳过。"""
    setup_race(client)

    # 先到终点，再补中间站，最后发第一站
    _punch(client, "7", "finish", GUN + 30_000)
    _punch(client, "7", "cp2", GUN + 20_000)
    _punch(client, "7", "cp1", GUN + 10_000)

    r = client.get("/results/7")
    body = r.json()
    assert body["status"] == "finished"
    assert body["elapsed_ms"] == 30_000
    assert [u["station"] for u in body["used_punches"]] == ["cp1", "cp2", "finish"]
    assert body["stored_punches"] == 3
    # 严格递增
    corrected = [u["corrected_ms"] for u in body["used_punches"]]
    assert all(b > a for a, b in zip(corrected, corrected[1:]))


def test_duplicate_punches_pick_earliest_chain(client):
    """同站多刷：贪心选择最早且能串起后续站的一笔。"""
    setup_race(client)

    # cp1 刷两次，取早的；cp2 有两笔，晚的那笔会挤掉 finish 之前的空间
    _punch(client, "8", "cp1", GUN + 5_000)
    _punch(client, "8", "cp1", GUN + 15_000)
    _punch(client, "8", "cp2", GUN + 12_000)
    _punch(client, "8", "cp2", GUN + 25_000)
    _punch(client, "8", "finish", GUN + 20_000)

    body = client.get("/results/8").json()
    assert body["status"] == "finished"
    # 链：cp1@5000 -> cp2@12000 -> finish@20000，用时 20000
    assert body["elapsed_ms"] == 20_000
    assert [u["local_ms"] for u in body["used_punches"]] == [
        GUN + 5_000,
        GUN + 12_000,
        GUN + 20_000,
    ]
    assert body["stored_punches"] == 5


def test_non_strict_equal_timing_dnf_then_recover(client):
    """校正时刻相等不算严格递增：先 DNF，补一笔更晚打卡后完赛。"""
    setup_race(client)

    _punch(client, "9", "cp1", GUN + 10_000)
    _punch(client, "9", "cp2", GUN + 10_000)  # 与 cp1 相等，不能采用
    body = client.get("/results/9").json()
    assert body["status"] == "dnf"
    assert body["missing_stations"] == ["cp2", "finish"]

    _punch(client, "9", "cp2", GUN + 12_000)
    _punch(client, "9", "finish", GUN + 18_000)
    body = client.get("/results/9").json()
    assert body["status"] == "finished"
    assert body["elapsed_ms"] == 18_000


def test_dnf_reports_missing_stations(client):
    setup_race(client)
    _punch(client, "10", "cp1", GUN + 1_000)
    body = client.get("/results/10").json()
    assert body["status"] == "dnf"
    assert body["missing_stations"] == ["cp2", "finish"]


def test_offset_correction_before_and_after_effective_time(client):
    """时差更正交错：生效前旧时差查成绩照常，生效后以新时差重判。

    cp1 站钟偏慢，裁判把时差从 0 更正为 +30（生效时刻 T0）。
    """
    setup_race(client)
    t0 = GUN + 5_000_000

    # 更正"预定"在未来生效：更正前查询仍按旧时差
    r = client.post(
        "/admin/stations/cp1/offset",
        json={"station": "cp1", "new_offset_ms": 30, "effective_from_ms": t0},
    )
    assert r.status_code == 200
    # 端点按真实墙钟回报；待生效语义用显式 at_ms 验证
    race_before = client.get("/race", params={"at_ms": t0 - 1}).json()
    cp1_before = next(s for s in race_before["stations"] if s["name"] == "cp1")
    assert cp1_before["active_offset_ms"] == 0
    assert len(cp1_before["offset_versions"]) == 2
    race_after = client.get("/race", params={"at_ms": t0}).json()
    cp1_after = next(s for s in race_after["stations"] if s["name"] == "cp1")
    assert cp1_after["active_offset_ms"] == 30

    # 生效前陆续打卡（含乱序补传）
    _punch(client, "11", "cp1", GUN + 10_000)
    _punch(client, "11", "cp2", GUN + 20_000)
    _punch(client, "11", "finish", GUN + 30_000)

    before = client.get("/results/11", params={"at_ms": t0 - 1}).json()
    assert before["status"] == "finished"
    assert before["elapsed_ms"] == 30_000
    assert before["used_punches"][0]["offset_ms"] == 0
    assert before["used_punches"][0]["corrected_ms"] == GUN + 10_000

    # 生效时刻之后到达的打卡（"期间收下的打卡也算"）
    _punch(client, "11", "cp1", GUN + 10_050)  # 校正后 GUN+10080，反而最晚
    _punch(client, "11", "cp2", GUN + 10_060)  # 校正后 GUN+10060

    after = client.get("/results/11", params={"at_ms": t0}).json()
    assert after["status"] == "finished"
    # cp1 旧打卡校正 GUN+10030 -> cp2 取 GUN+10060（新补的）-> finish GUN+30000
    used = after["used_punches"]
    assert used[0]["station"] == "cp1"
    assert used[0]["offset_ms"] == 30
    assert used[0]["corrected_ms"] == GUN + 10_030
    assert used[1]["local_ms"] == GUN + 10_060
    assert used[1]["corrected_ms"] == GUN + 10_060
    assert used[2]["corrected_ms"] == GUN + 30_000
    assert after["elapsed_ms"] == 30_000
    # 原始打卡一条没丢
    assert after["stored_punches"] == 5


def test_offset_correction_can_change_finish_to_dnf(client):
    """更正后站钟整体后移，可能破坏严格递增而变成 DNF。"""
    setup_race(client)
    t0 = GUN + 9_000_000
    client.post(
        "/admin/stations/cp1/offset",
        json={"station": "cp1", "new_offset_ms": 60, "effective_from_ms": t0},
    )

    _punch(client, "12", "cp1", GUN + 10_000)  # 新校正 GUN+10060
    _punch(client, "12", "cp2", GUN + 10_050)  # GUN+10050 < 上一站 -> 不可用
    _punch(client, "12", "finish", GUN + 20_000)

    before = client.get("/results/12", params={"at_ms": t0 - 1}).json()
    assert before["status"] == "finished"
    assert before["elapsed_ms"] == 20_000

    after = client.get("/results/12", params={"at_ms": t0}).json()
    assert after["status"] == "dnf"
    assert "cp2" in after["missing_stations"]


def test_second_correction_versions_chain(client):
    """连续两次更正，按生效时刻分段取值。"""
    setup_race(client)
    t1, t2 = GUN + 1_000_000, GUN + 2_000_000
    client.post(
        "/admin/stations/cp1/offset",
        json={"station": "cp1", "new_offset_ms": 100, "effective_from_ms": t1},
    )
    client.post(
        "/admin/stations/cp1/offset",
        json={"station": "cp1", "new_offset_ms": -50, "effective_from_ms": t2},
    )
    _punch(client, "13", "cp1", GUN + 10_000)
    _punch(client, "13", "cp2", GUN + 20_000)
    _punch(client, "13", "finish", GUN + 30_000)

    v0 = client.get("/results/13", params={"at_ms": t1 - 1}).json()
    v1 = client.get("/results/13", params={"at_ms": t1}).json()
    v2 = client.get("/results/13", params={"at_ms": t2}).json()
    assert v0["used_punches"][0]["offset_ms"] == 0
    assert v1["used_punches"][0]["offset_ms"] == 100
    assert v2["used_punches"][0]["offset_ms"] == -50
    assert v2["used_punches"][0]["corrected_ms"] == GUN + 9_950
    assert v2["elapsed_ms"] == 30_000

    # 不能插入早于已有版本的生效时刻
    bad = client.post(
        "/admin/stations/cp1/offset",
        json={"station": "cp1", "new_offset_ms": 9, "effective_from_ms": t1 - 1},
    )
    assert bad.status_code == 400


def test_batch_upload_and_listing(client):
    setup_race(client)
    r = client.post(
        "/punches/batch",
        json={
            "punches": [
                {"bib": "20", "station": "finish", "local_ms": GUN + 40_000},
                {"bib": "20", "station": "cp1", "local_ms": GUN + 10_000},
                {"bib": "21", "station": "cp1", "local_ms": GUN + 11_000},
                {"bib": "20", "station": "cp1", "local_ms": GUN + 10_500},
            ]
        },
    )
    assert r.status_code == 201
    assert r.json()["accepted"] == 4

    results = client.get("/results").json()
    by_bib = {x["bib"]: x for x in results}
    assert by_bib["20"]["status"] == "dnf"  # 缺 cp2
    assert by_bib["21"]["status"] == "dnf"
    assert by_bib["20"]["stored_punches"] == 3

    raw = client.get("/punches/20").json()
    assert len(raw["punches"]) == 3
    assert [p["seq"] for p in raw["punches"]] == [1, 1, 3]  # 同站多刷保留，按站序排序


def test_error_paths(client):
    # 未初始化赛事
    r = client.post(
        "/punches", json={"bib": "1", "station": "cp1", "local_ms": 123}
    )
    assert r.status_code == 409

    setup_race(client)
    r = client.post(
        "/punches", json={"bib": "1", "station": "ghost", "local_ms": 123}
    )
    assert r.status_code == 404

    r = client.post(
        "/admin/setup",
        json={
            "gun_ms": GUN,
            "stations": [
                {"name": "cp1", "initial_offset_ms": 0},
                {"name": "cp1", "initial_offset_ms": 1},
            ],
        },
    )
    assert r.status_code == 400

    r = client.post(
        "/admin/stations/cp1/offset",
        json={"station": "cp2", "new_offset_ms": 5},
    )
    assert r.status_code == 400


def test_punch_before_gun_skipped(client):
    """发令前的打卡不能作为第一站（第一站须 >= 发令）。"""
    setup_race(client)
    _punch(client, "30", "cp1", GUN - 100)
    _punch(client, "30", "cp1", GUN + 100)
    _punch(client, "30", "cp2", GUN + 200)
    _punch(client, "30", "finish", GUN + 300)

    body = client.get("/results/30").json()
    assert body["status"] == "finished"
    assert body["used_punches"][0]["local_ms"] == GUN + 100
    assert body["elapsed_ms"] == 300
