"""GET /results 整份榜单快照：补传 / 校时与查询交错。

榜单必须在开始取数时固定发令、站序、时差版本与打卡，并对整份榜单使用
同一个判罚时刻；取数开始后才提交的变更留到下一次查询。
"""

from tests.conftest import GUN, setup_race

from app import db as app_db
from app import services


def _punch(client, bib, station, local_ms):
    r = client.post(
        "/punches", json={"bib": bib, "station": station, "local_ms": local_ms}
    )
    assert r.status_code == 201, r.text


def _insert_punch_midquery(bib, station_name, local_ms):
    """模拟另一个连接在查询进行中提交补传打卡。"""
    session = app_db.SessionLocal()
    try:
        station = session.query(app_db.Station).filter_by(name=station_name).one()
        session.add(
            app_db.Punch(
                bib=bib,
                station_id=station.id,
                local_ms=local_ms,
                received_ms=services.now_ms(),
            )
        )
        session.commit()
    finally:
        session.close()


def _insert_offset_midquery(station_name, new_offset_ms, effective_from_ms):
    """模拟裁判在查询进行中提交一笔时差更正。"""
    session = app_db.SessionLocal()
    try:
        station = session.query(app_db.Station).filter_by(name=station_name).one()
        session.add(
            app_db.StationOffset(
                station_id=station.id,
                offset_ms=new_offset_ms,
                effective_from_ms=effective_from_ms,
            )
        )
        session.commit()
    finally:
        session.close()


def _hook_after(monkeypatch, after_bib, action):
    """在判完 ``after_bib`` 时执行一次并发写入（仅一次）。"""
    real = services.judge_snapshot
    state = {"fired": False}

    def wrapper(snapshot, bib):
        judgement = real(snapshot, bib)
        if bib == after_bib and not state["fired"]:
            state["fired"] = True
            action()
        return judgement

    monkeypatch.setattr(services, "judge_snapshot", wrapper)
    return state


def test_midquery_backfill_excluded_from_current_table(client, monkeypatch):
    """榜单出到一半补传终点卡：本次榜单保持取数时的判罚。"""
    setup_race(client)
    # 01 完赛；02 只有 cp1，取数时是 DNF；之后补传的 03 不应出现
    for st, delta in [("cp1", 10_000), ("cp2", 20_000), ("finish", 30_000)]:
        _punch(client, "01", st, GUN + delta)
    _punch(client, "02", "cp1", GUN + 10_000)

    def backfill():
        # 02 在查询中途补齐 cp2 + finish；03 是新选手
        _insert_punch_midquery("02", "cp2", GUN + 20_000)
        _insert_punch_midquery("02", "finish", GUN + 30_000)
        _insert_punch_midquery("03", "cp1", GUN + 1_000)
        _insert_punch_midquery("03", "cp2", GUN + 2_000)
        _insert_punch_midquery("03", "finish", GUN + 3_000)

    # 在判 01 之后（即榜单中途）补传
    state = _hook_after(monkeypatch, "01", backfill)
    first = client.get("/results").json()
    assert state["fired"] is True

    by_bib = {x["bib"]: x for x in first}
    assert set(by_bib) == {"01", "02"}  # 03 取数时不存在，不进入本次榜单
    assert by_bib["01"]["status"] == "finished"
    assert by_bib["01"]["elapsed_ms"] == 30_000
    assert by_bib["02"]["status"] == "dnf"  # 补传的终点卡不参加本次判罚
    assert by_bib["02"]["stored_punches"] == 1
    assert by_bib["02"]["missing_stations"] == ["cp2", "finish"]

    # 下一次查询才看到补传后的结果
    second = {x["bib"]: x for x in client.get("/results").json()}
    assert set(second) == {"01", "02", "03"}
    assert second["02"]["status"] == "finished"
    assert second["02"]["elapsed_ms"] == 30_000
    assert second["03"]["status"] == "finished"


def test_midquery_offset_correction_not_mixed_into_table(client, monkeypatch):
    """出表途中校时生效：本次榜单全程用旧时差，下一次查询整份改用新时差。"""
    setup_race(client)
    for bib in ("01", "02"):
        for st, delta in [("cp1", 10_000), ("cp2", 20_000), ("finish", 30_000)]:
            _punch(client, bib, st, GUN + delta)

    # 生效时刻取"当前主钟"，即本次查询取数之后、下一次查询之前
    effective = services.now_ms()

    def correct():
        _insert_offset_midquery("cp1", 45_000, effective)

    state = _hook_after(monkeypatch, "01", correct)
    first = client.get("/results").json()
    assert state["fired"] is True

    by_bib = {x["bib"]: x for x in first}
    # 整份榜单统一按同一个 at_ms 判罚
    assert len({x["as_of_ms"] for x in first}) == 1
    for bib in ("01", "02"):
        assert by_bib[bib]["used_punches"][0]["offset_ms"] == 0
        assert by_bib[bib]["used_punches"][0]["corrected_ms"] == GUN + 10_000
        assert by_bib[bib]["elapsed_ms"] == 30_000

    # 下一次查询：整份榜单都改用新时差（cp1 校正后 +55s，与 cp2 不再递增）
    second = client.get("/results", params={"at_ms": effective}).json()
    for row in second:
        assert row["used_punches"][0]["offset_ms"] == 45_000
        assert row["used_punches"][0]["corrected_ms"] == GUN + 55_000


def test_explicit_at_ms_applied_to_whole_table(client, monkeypatch):
    """传了 at_ms 就整场用该时刻：取数后提交的校时（即使已到生效时刻）也不参与。"""
    setup_race(client)
    at = GUN + 5_000_000
    for bib in ("01", "02"):
        for st, delta in [("cp1", 10_000), ("cp2", 20_000), ("finish", 30_000)]:
            _punch(client, bib, st, GUN + delta)

    def correct():
        # 生效时刻早于本次查询的 at_ms：若取数后读库，后续选手会混用新时差
        _insert_offset_midquery("cp1", 45_000, at - 1)

    state = _hook_after(monkeypatch, "01", correct)
    first = client.get("/results", params={"at_ms": at}).json()
    assert state["fired"] is True

    assert {x["as_of_ms"] for x in first} == {at}
    for row in first:
        assert row["used_punches"][0]["offset_ms"] == 0
        assert row["elapsed_ms"] == 30_000

    # 下一次查询整份榜单才按新时差判罚（cp1 校正后 +55s，破坏严格递增）
    later = client.get("/results", params={"at_ms": at}).json()
    for row in later:
        assert row["used_punches"][0]["offset_ms"] == 45_000
        assert row["status"] == "dnf"


def test_snapshot_shared_across_bibs(client):
    """同一份榜单内发令时刻/时差版本只取一次，各选手字段一致。"""
    setup_race(client)
    for bib in ("01", "02", "03"):
        _punch(client, bib, "cp1", GUN + 1_000)
    rows = client.get("/results").json()
    assert len(rows) == 3
    assert {r["as_of_ms"] for r in rows} == {rows[0]["as_of_ms"]}
    assert {r["gun_ms"] for r in rows} == {GUN}
