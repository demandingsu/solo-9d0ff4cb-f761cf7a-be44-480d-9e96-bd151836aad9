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
"""

from __future__ import annotations

import time
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    ActiveOffset,
    JudgedPunch,
    RaceJudgement,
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


def judge_bib(
    session: Session,
    bib: str,
    at_ms: int | None = None,
) -> RaceJudgement:
    """按 ``at_ms``（默认当前主钟时刻）对一名选手重判成绩。"""
    if at_ms is None:
        at_ms = now_ms()

    gun = get_gun(session)
    stations = list(stations_ordered(session))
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
    station_by_id = {s.id: s for s in stations}

    # 预计算每笔打卡的校正时刻并按站分组
    by_station: dict[int, list[JudgedPunch]] = {s.id: [] for s in stations}
    for p in raw:
        if p.station_id not in by_station:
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

    for st in stations:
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
            idx = stations.index(st)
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


def list_bibs(session: Session) -> list[str]:
    rows = session.scalars(select(db.Punch.bib).distinct()).all()
    return sorted(rows)
