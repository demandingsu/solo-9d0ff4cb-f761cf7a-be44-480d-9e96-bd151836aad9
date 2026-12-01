"""真并发实测：两个独立 SQLite 连接，一边跑整份榜单取数，一边提交补传/校时。

不依赖 FastAPI 测试客户端，直接用两个独立 Session 复现"查询进行中"的提交。
用服务层函数的调用点做确定性插入：此时取数事务已由第一条 SELECT 开启，
事务内后续 SELECT 应继续看到同一份已提交快照。
"""

from __future__ import annotations

import pytest

from app import db
from app import services


@pytest.fixture()
def db_tmp():
    db.Base.metadata.drop_all(db.engine)
    db.Base.metadata.create_all(db.engine)
    yield


def _setup(session):
    session.add(db.RaceConfig(id=1, gun_ms=1_000_000))
    for idx, name in enumerate(["cp1", "cp2", "finish"], start=1):
        st = db.Station(seq=idx, name=name)
        st.offsets.append(db.StationOffset(offset_ms=0, effective_from_ms=0))
        session.add(st)
    session.commit()


def _punch(session, bib, station, local_ms):
    st = session.query(db.Station).filter_by(name=station).one()
    session.add(
        db.Punch(bib=bib, station_id=st.id, local_ms=local_ms, received_ms=local_ms)
    )
    session.commit()


def _judged(snapshot):
    return {
        j.bib: j
        for j in (
            services.judge_snapshot(snapshot, b)
            for b in sorted(snapshot.punches_by_bib)
        )
    }


def test_cross_connection_backfill_not_visible_mid_snapshot(db_tmp, monkeypatch):
    """站序/时差读完后、打卡读出前，另一连接补传终点并新增选手。"""
    writer = db.SessionLocal()
    other = db.SessionLocal()
    main = db.SnapshotSessionLocal()
    try:
        _setup(writer)
        _punch(writer, "01", "cp1", 1_000_000 + 10_000)
        _punch(writer, "01", "cp2", 1_000_000 + 20_000)
        # 取数开始时 01 无终点卡（应判 DNF），02 尚不存在

        real_all_punches = services.all_punches
        state = {"fired": False}

        def all_punches_with_backfill(session):
            if not state["fired"]:
                state["fired"] = True
                # 取数事务已由前面的 SELECT 开启，这里提交的写入应留到下次查询
                _punch(other, "01", "finish", 1_000_000 + 30_000)
                _punch(other, "02", "cp1", 1_000_000 + 1_000)
            return real_all_punches(session)

        monkeypatch.setattr(services, "all_punches", all_punches_with_backfill)

        snapshot = services.snapshot_results(main)
        assert state["fired"] is True
        results = _judged(snapshot)

        # 本次取数看不到中途补传的终点卡，也看不到中途出现的新选手
        assert set(results) == {"01"}
        assert results["01"].finished is False
        assert results["01"].stored_count == 2
        main.close()
    finally:
        writer.close()
        other.close()

    # 下一次查询能看到补传后的结果
    main2 = db.SnapshotSessionLocal()
    try:
        results2 = _judged(services.snapshot_results(main2))
        assert set(results2) == {"01", "02"}
        assert results2["01"].finished is True
        assert results2["01"].elapsed_ms == 30_000
    finally:
        main2.close()


def test_cross_connection_offset_not_visible_mid_snapshot(db_tmp, monkeypatch):
    """站序读出后、时差版本惰性读入前，另一连接提交一笔新时差。"""
    writer = db.SessionLocal()
    other = db.SessionLocal()
    main = db.SnapshotSessionLocal()
    try:
        _setup(writer)
        for st, delta in [("cp1", 10_000), ("cp2", 20_000), ("finish", 30_000)]:
            _punch(writer, "01", st, 1_000_000 + delta)

        at = services.now_ms()
        real_stations_ordered = services.stations_ordered
        state = {"fired": False}

        def stations_ordered_with_correction(session):
            stations = real_stations_ordered(session)  # 第一条 SELECT，开启事务快照
            if not state["fired"]:
                state["fired"] = True
                st = other.query(db.Station).filter_by(name="cp1").one()
                other.add(
                    db.StationOffset(
                        station_id=st.id, offset_ms=45_000, effective_from_ms=at - 1
                    )
                )
                other.commit()
            return stations

        monkeypatch.setattr(
            services, "stations_ordered", stations_ordered_with_correction
        )

        snapshot = services.snapshot_results(main, at_ms=at)
        assert state["fired"] is True
        j = services.judge_snapshot(snapshot, "01")
        assert j.finished is True
        assert j.used[0].offset_ms == 0
        assert j.elapsed_ms == 30_000
        main.close()
    finally:
        writer.close()
        other.close()

    # 同 at_ms 的下一次查询 = 新请求 = 新会话/新事务，看到新版本
    main2 = db.SnapshotSessionLocal()
    try:
        j2 = services.judge_snapshot(services.snapshot_results(main2, at_ms=at), "01")
        assert j2.used[0].offset_ms == 45_000
        assert j2.finished is False  # cp1 校正后 +55s，破坏严格递增
    finally:
        main2.close()
