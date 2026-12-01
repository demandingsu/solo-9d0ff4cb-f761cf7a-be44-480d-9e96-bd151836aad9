"""计时判罚核心逻辑。

判罚规则
--------
1. 校正时刻 = 本机时刻 + 该站在查询时刻生效的时差。
2. 从发令起按站序各取一笔：第 1 站取校正时刻 >= 发令且最早的一笔，
   其后每站取校正时刻 **严格大于** 上一站所选校正时刻的最早一笔。
3. 每站都能取到即为完赛，完赛用时 = 末站校正时刻 - 发令时刻；
   该贪心取法同时使末站时刻最小，故得到最早完赛用时。
4. 任一站凑不齐即未完赛（DNF）。
5. 时差更正未到 ``effective_from_ms`` 前，查询仍取旧时差；
   生效后自动以新时差重判全部历史打卡。
6. 整份榜单快照：一次取数（发令、站序、时差版本、打卡）后固定使用，
   中途补传的打卡 / 新版本时差留到下次查询，保证同一份榜单按同一时刻判罚。
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    ActiveOffset,
    JudgedPunch,
    PunchView,
    RaceJudgement,
    StationView,
)
from . import db


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def get_gun(session: Session) -> int | None:
    cfg = session.get(db.RaceConfig, 1)
    return cfg.gun_ms if cfg else None


def stations_ordered(session: Session) -> Sequence[db.Station]:
    return session.scalars(select(db.Station).order_by(db.Station.seq)).all()


def active_offsets(session: Session, at_ms: int) -> dict[int, ActiveOffset]:
    """返回 ``at_ms`` 时刻各站生效时差（取 effective_from <= at_ms 的最新版）。"""
    result: dict[int, ActiveOffset] = {}
    for st in stations_ordered(session):
        current = None
        for ver in st.offsets:  # 已按 effective_from_ms 升序
            if ver.effective_from_ms <= at_ms:
                current = ver
            else:
                break
        if current is not None:
            result[st.id] = ActiveOffset(
                station_id=st.id,
                offset_ms=current.offset_ms,
                effective_from_ms=current.effective_from_ms,
            )
    return result


def punches_for_bib(session: Session, bib: str) -> Sequence[db.Punch]:
    return session.scalars(
        select(db.Punch).where(db.Punch.bib == bib).order_by(db.Punch.id)
    ).all()


def all_punches(session: Session) -> Sequence[db.Punch]:
    return session.scalars(select(db.Punch).order_by(db.Punch.id)).all()


def judge_bib(
    session: Session,
    bib: str,
    at_ms: int | None = None,
) -> RaceJudgement:
    """按 ``at_ms``（默认当前主钟时刻）对一名选手重判成绩。"""
    if at_ms is None:
        at_ms = now_ms()

    gun = get_gun(session)
    stations = tuple(
        StationView(id=st.id, seq=st.seq, name=st.name)
        for st in stations_ordered(session)
    )
    raw = list(punches_for_bib(session, bib))

    if gun is None or not stations:
        return RaceJudgement(
            bib=bib,
            at_ms=at_ms,
            gun_ms=gun,
            finished=False,
            used=[],
            missing=[s.name for s in stations],
            stored_count=len(raw),
        )

    offsets = active_offsets(session, at_ms)
    return _judge(
        bib=bib,
        at_ms=at_ms,
        gun=gun,
        stations=stations,
        raw=[
            PunchView(
                id=p.id,
                bib=p.bib,
                station_id=p.station_id,
                local_ms=p.local_ms,
                received_ms=p.received_ms,
            )
            for p in raw
        ],
        offsets=offsets,
    )


@dataclass(frozen=True)
class ResultsSnapshot:
    """一次取数得到的整份榜单判罚依据，全部选手共用同一份快照。

    字段均为纯数据（非 ORM 对象），判罚期间不再访问数据库。
    """

    at_ms: int
    gun_ms: int | None
    stations: tuple[StationView, ...]
    # 每站按 effective_from_ms 升序的 (offset_ms, effective_from_ms) 版本历史
    offset_versions: dict[int, tuple[tuple[int, int], ...]]
    # bib -> 该选手当时已提交的全部原始打卡
    punches_by_bib: dict[str, tuple[PunchView, ...]]
    # 按站序排列的站名，供 DNF 响应直接使用
    station_by_id: dict[int, StationView]


def snapshot_results(session: Session, at_ms: int | None = None) -> ResultsSnapshot:
    """取数：固定查询时刻、发令、站序、时差版本与打卡，供整份榜单判罚。

    ``at_ms`` 缺省时取本次取数的主钟时刻 ``now_ms()``；返回的快照之后不再
    读库，取数完成后才提交的补传 / 校时不会影响本次榜单。
    """
    if at_ms is None:
        at_ms = now_ms()

    gun = get_gun(session)
    orm_stations = tuple(stations_ordered(session))
    stations = tuple(
        StationView(id=st.id, seq=st.seq, name=st.name) for st in orm_stations
    )
    version_map = {
        st.id: tuple((v.offset_ms, v.effective_from_ms) for v in st.offsets)
        for st in orm_stations
    }
    punches: dict[str, list[PunchView]] = {}
    for p in all_punches(session):
        punches.setdefault(p.bib, []).append(
            PunchView(
                id=p.id,
                bib=p.bib,
                station_id=p.station_id,
                local_ms=p.local_ms,
                received_ms=p.received_ms,
            )
        )

    return ResultsSnapshot(
        at_ms=at_ms,
        gun_ms=gun,
        stations=stations,
        offset_versions=version_map,
        punches_by_bib={bib: tuple(rows) for bib, rows in punches.items()},
        station_by_id={st.id: st for st in stations},
    )


def judge_snapshot(snapshot: ResultsSnapshot, bib: str) -> RaceJudgement:
    """用已固定的快照判一名选手，不访问数据库。"""
    raw = list(snapshot.punches_by_bib.get(bib, ()))
    gun = snapshot.gun_ms
    stations = list(snapshot.stations)

    if gun is None or not stations:
        return RaceJudgement(
            bib=bib,
            at_ms=snapshot.at_ms,
            gun_ms=gun,
            finished=False,
            used=[],
            missing=[s.name for s in stations],
            stored_count=len(raw),
        )

    offsets: dict[int, ActiveOffset] = {}
    for st in stations:
        current = None
        for offset_ms, effective_from_ms in snapshot.offset_versions.get(st.id, ()):
            if effective_from_ms <= snapshot.at_ms:
                current = ActiveOffset(
                    station_id=st.id,
                    offset_ms=offset_ms,
                    effective_from_ms=effective_from_ms,
                )
            else:
                break
        if current is not None:
            offsets[st.id] = current

    return _judge(
        bib=bib,
        at_ms=snapshot.at_ms,
        gun=gun,
        stations=stations,
        raw=raw,
        offsets=offsets,
    )


def judge_all(session: Session, at_ms: int | None = None) -> list[RaceJudgement]:
    """整份榜单：先一次取数固定快照，再用同一时刻判罚全部选手。"""
    snapshot = snapshot_results(session, at_ms)
    return [judge_snapshot(snapshot, bib) for bib in sorted(snapshot.punches_by_bib)]


def _judge(
    *,
    bib: str,
    at_ms: int,
    gun: int,
    stations: Sequence[StationView],
    raw: Sequence[PunchView],
    offsets: dict[int, ActiveOffset],
) -> RaceJudgement:
    station_by_id = {s.id: s for s in stations}
    # 只有赛事内站点（按站序）参与判罚；快照与单查都据此过滤
    station_ids = set(station_by_id)

    # 预计算每笔打卡的校正时刻并按站分组
    by_station: dict[int, list[JudgedPunch]] = {s.id: [] for s in stations}
    for p in raw:
        if p.station_id not in station_ids:
            continue  # 理论上外键保证不会发生
        off = offsets[p.station_id]
        by_station[p.station_id].append(
            JudgedPunch(
                punch_id=p.id,
                station_id=p.station_id,
                local_ms=p.local_ms,
                offset_ms=off.offset_ms,
                corrected_ms=p.local_ms + off.offset_ms,
                received_ms=p.received_ms,
            )
        )
    for lst in by_station.values():
        lst.sort(key=lambda j: (j.corrected_ms, j.punch_id))

    used: list[JudgedPunch] = []
    missing: list[str] = []
    prev_corrected = gun  # 第一站须 >= 发令；后续站须严格大于上一站
    finished = True

    for idx, st in enumerate(stations):
        candidates = by_station[st.id]
        chosen: JudgedPunch | None = None
        strict_prev = len(used) > 0  # 仅第一站允许 == 发令时刻
        for cand in candidates:
            if strict_prev:
                if cand.corrected_ms > prev_corrected:
                    chosen = cand
                    break
            elif cand.corrected_ms >= prev_corrected:
                chosen = cand
                break
        if chosen is None:
            finished = False
            missing.append(st.name)
            # 本站缺失后无法继续按严格递增串联，后续站全部记为缺失
            missing.extend(s.name for s in stations[idx + 1 :])
            break
        used.append(chosen)
        prev_corrected = chosen.corrected_ms

    elapsed = (
        used[-1].corrected_ms - gun if finished and used else None
    )
    return RaceJudgement(
        bib=bib,
        at_ms=at_ms,
        gun_ms=gun,
        finished=finished,
        used=used,
        missing=missing,
        stored_count=len(raw),
        elapsed_ms=elapsed,
        station_by_id=station_by_id,
    )
