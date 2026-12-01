"""步行赛计时 API。

启动：``uvicorn app.main:app --host 0.0.0.0 --port 8000``，Swagger 演示在 ``/docs``。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import db, schemas, services
from .db import Punch, RaceConfig, Station, StationOffset

@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="步行赛计时 API",
    version="1.0.0",
    lifespan=lifespan,
    description=(
        "各站按选手号 + 本机毫秒时刻报打卡（可乱序补传、同站多刷）；"
        "校正时刻 = 本机时刻 + 本站时差。按站序贪心取最早严格递增打卡链，"
        "返回最早完赛用时。时差更正可定时生效，生效前后按各自时差重判。"
    ),
)


def get_session() -> Iterator[Session]:
    session = db.SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def require_race(session: Session) -> int:
    gun = services.get_gun(session)
    if gun is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="赛事尚未初始化，请先调用 POST /admin/setup",
        )
    return gun


def get_station_or_404(session: Session, name: str) -> Station:
    st = session.scalar(select(Station).where(Station.name == name))
    if st is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"未知站点: {name}",
        )
    return st


# ---------------------------------------------------------------------------
# 管理端
# ---------------------------------------------------------------------------


@app.post("/admin/setup", response_model=schemas.RaceInfo, tags=["管理端"])
def setup_race(
    payload: schemas.SetupRequest,
    session: Session = Depends(get_session),
) -> schemas.RaceInfo:
    """重置并初始化赛事：发令时刻 + 必经站序（末站为终点）。"""
    names = [s.name for s in payload.stations]
    if len(names) != len(set(names)):
        raise HTTPException(status_code=400, detail="站名必须唯一")

    # 全量重置
    session.query(Punch).delete()
    session.query(StationOffset).delete()
    session.query(Station).delete()
    session.query(RaceConfig).delete()
    session.flush()

    session.add(RaceConfig(id=1, gun_ms=payload.gun_ms))
    at_ms = services.now_ms()
    infos: list[schemas.StationInfo] = []
    for idx, s in enumerate(payload.stations, start=1):
        station = Station(seq=idx, name=s.name)
        station.offsets.append(
            StationOffset(offset_ms=s.initial_offset_ms, effective_from_ms=0)
        )
        session.add(station)
        session.flush()
        infos.append(
            schemas.StationInfo(
                seq=idx,
                name=s.name,
                active_offset_ms=s.initial_offset_ms,
                offset_versions=[
                    schemas.OffsetVersion(
                        offset_ms=s.initial_offset_ms, effective_from_ms=0
                    )
                ],
            )
        )
    return schemas.RaceInfo(
        initialized=True, gun_ms=payload.gun_ms, stations=infos, as_of_ms=at_ms
    )


@app.post("/admin/stations/{station_name}/offset", response_model=schemas.StationInfo, tags=["管理端"])
def correct_offset(
    station_name: str,
    payload: schemas.CorrectOffsetRequest,
    session: Session = Depends(get_session),
) -> schemas.StationInfo:
    """裁判更正一站时差。

    ``effective_from_ms`` 缺省为当前时刻；可给未来时刻。生效前查询成绩仍按
    旧时差，生效后该站全部历史与新打卡均按新时差重判。
    """
    if payload.station != station_name:
        raise HTTPException(status_code=400, detail="路径站名与请求体站名不一致")
    require_race(session)
    station = get_station_or_404(session, station_name)

    effective_from = (
        payload.effective_from_ms
        if payload.effective_from_ms is not None
        else services.now_ms()
    )
    last_version = max(station.offsets, key=lambda v: v.effective_from_ms)
    if effective_from < last_version.effective_from_ms:
        raise HTTPException(
            status_code=400,
            detail=(
                f"生效时刻 {effective_from} 早于已有更正的生效时刻 "
                f"{last_version.effective_from_ms}，时差版本只能按时间追加"
            ),
        )

    session.add(
        StationOffset(
            station_id=station.id,
            offset_ms=payload.new_offset_ms,
            effective_from_ms=effective_from,
        )
    )
    session.flush()
    session.refresh(station)
    return _station_info(session, station, services.now_ms())


@app.get("/race", response_model=schemas.RaceInfo, tags=["查询"])
def race_info(
    at_ms: int | None = Query(None, description="模拟查询时刻（毫秒），默认服务端当前时刻"),
    session: Session = Depends(get_session),
) -> schemas.RaceInfo:
    at = at_ms if at_ms is not None else services.now_ms()
    gun = services.get_gun(session)
    if gun is None:
        return schemas.RaceInfo(initialized=False, as_of_ms=at)
    stations = services.stations_ordered(session)
    return schemas.RaceInfo(
        initialized=True,
        gun_ms=gun,
        stations=[_station_info(session, s, at) for s in stations],
        as_of_ms=at,
    )


def _station_info(session: Session, station: Station, at_ms: int) -> schemas.StationInfo:
    offsets = services.active_offsets(session, at_ms)
    active = offsets.get(station.id)
    return schemas.StationInfo(
        seq=station.seq,
        name=station.name,
        active_offset_ms=active.offset_ms if active else 0,
        offset_versions=[
            schemas.OffsetVersion(
                offset_ms=v.offset_ms, effective_from_ms=v.effective_from_ms
            )
            for v in station.offsets
        ],
    )


# ---------------------------------------------------------------------------
# 打卡上报
# ---------------------------------------------------------------------------


def _store_punch(session: Session, p: schemas.PunchRequest, received: int) -> Punch:
    require_race(session)
    station = get_station_or_404(session, p.station)
    row = Punch(
        bib=p.bib,
        station_id=station.id,
        local_ms=p.local_ms,
        received_ms=received,
    )
    session.add(row)
    session.flush()
    return row


@app.post("/punches", response_model=schemas.StoredPunch, status_code=201, tags=["打卡"])
def report_punch(
    payload: schemas.PunchRequest,
    session: Session = Depends(get_session),
) -> schemas.StoredPunch:
    """上报一笔打卡；乱序补传、同站多刷均接受，原始数据只追加。"""
    received = services.now_ms()
    row = _store_punch(session, payload, received)
    return schemas.StoredPunch(
        punch_id=row.id,
        bib=row.bib,
        station=payload.station,
        local_ms=row.local_ms,
        received_ms=row.received_ms,
    )


@app.post("/punches/batch", response_model=schemas.BatchAccepted, status_code=201, tags=["打卡"])
def report_batch(
    payload: schemas.PunchBatchRequest,
    session: Session = Depends(get_session),
) -> schemas.BatchAccepted:
    """批量补传打卡（同一提交内也允许同站多刷）。"""
    received = services.now_ms()
    stored: list[schemas.StoredPunch] = []
    for p in payload.punches:
        row = _store_punch(session, p, received)
        stored.append(
            schemas.StoredPunch(
                punch_id=row.id,
                bib=row.bib,
                station=p.station,
                local_ms=row.local_ms,
                received_ms=received,
            )
        )
    return schemas.BatchAccepted(accepted=len(stored), punches=stored)


# ---------------------------------------------------------------------------
# 成绩查询
# ---------------------------------------------------------------------------


def _judgement_to_response(j: services.RaceJudgement) -> schemas.ResultResponse:
    used = []
    for jp in j.used:
        st = j.station_by_id[jp.station_id]
        used.append(
            schemas.UsedPunch(
                seq=st.seq,
                station=st.name,
                punch_id=jp.punch_id,
                local_ms=jp.local_ms,
                offset_ms=jp.offset_ms,
                corrected_ms=jp.corrected_ms,
            )
        )
    return schemas.ResultResponse(
        bib=j.bib,
        status="finished" if j.finished else "dnf",
        as_of_ms=j.at_ms,
        gun_ms=j.gun_ms,
        elapsed_ms=j.elapsed_ms,
        used_punches=used,
        missing_stations=j.missing,
        stored_punches=j.stored_count,
    )


@app.get("/results/{bib}", response_model=schemas.ResultResponse, tags=["查询"])
def get_result(
    bib: str,
    at_ms: int | None = Query(None, description="模拟查询时刻（毫秒），默认当前时刻"),
    session: Session = Depends(get_session),
) -> schemas.ResultResponse:
    """查询单个选手：返回最早完赛用时及所用打卡；凑不齐站序即 DNF。"""
    require_race(session)
    judgement = services.judge_bib(session, bib, at_ms=at_ms)
    return _judgement_to_response(judgement)


@app.get("/results", response_model=list[schemas.ResultResponse], tags=["查询"])
def list_results(
    at_ms: int | None = Query(None, description="模拟查询时刻（毫秒），默认当前时刻"),
) -> list[schemas.ResultResponse]:
    """所有出现过打卡的选手成绩一览（整份榜单按同一次取数判罚）。

    开始取数时固定发令时刻、站序、时差版本与打卡，并固定判罚时刻：传了
    ``at_ms`` 用传入值，否则用本次取数时的主钟时刻。取数开始后才提交的
    补传打卡或时差更正，留到下一次查询生效。
    """
    # 用独立的只读连接取数：事务内固定读快照，且不会与写请求争锁。
    with db.SnapshotSessionLocal() as snapshot_session:
        require_race(snapshot_session)
        judgements = services.judge_all(snapshot_session, at_ms=at_ms)
    return [_judgement_to_response(j) for j in judgements]


@app.get("/punches/{bib}", response_model=schemas.RawPunchesResponse, tags=["查询"])
def get_raw_punches(
    bib: str,
    at_ms: int | None = Query(None, description="模拟查询时刻（毫秒），默认当前时刻"),
    session: Session = Depends(get_session),
) -> schemas.RawPunchesResponse:
    """查看选手的全部原始打卡及按当前生效时差换算的校正时刻。"""
    require_race(session)
    at = at_ms if at_ms is not None else services.now_ms()
    stations = {s.id: s for s in services.stations_ordered(session)}
    offsets = services.active_offsets(session, at)
    records = []
    for p in services.punches_for_bib(session, bib):
        off = offsets[p.station_id]
        records.append(
            schemas.PunchRecord(
                punch_id=p.id,
                station=stations[p.station_id].name,
                seq=stations[p.station_id].seq,
                local_ms=p.local_ms,
                offset_ms=off.offset_ms,
                corrected_ms=p.local_ms + off.offset_ms,
                received_ms=p.received_ms,
            )
        )
    records.sort(key=lambda r: (r.seq, r.corrected_ms, r.punch_id))
    return schemas.RawPunchesResponse(bib=bib, as_of_ms=at, punches=records)


@app.get("/health", tags=["运维"])
def health() -> dict[str, str]:
    return {"status": "ok"}
