"""判罚过程使用的轻量数据结构（非 ORM）。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class StationView:
    """判罚用的站点纯数据视图（取数时固定，判罚期间不再读库）。"""

    id: int
    seq: int
    name: str


@dataclass(frozen=True)
class PunchView:
    """判罚用的原始打卡纯数据视图（取数时固定，判罚期间不再读库）。"""

    id: int
    bib: str
    station_id: int
    local_ms: int
    received_ms: int


@dataclass(frozen=True)
class ActiveOffset:
    station_id: int
    offset_ms: int
    effective_from_ms: int


@dataclass(frozen=True)
class JudgedPunch:
    punch_id: int
    station_id: int
    local_ms: int
    offset_ms: int
    corrected_ms: int
    received_ms: int


@dataclass
class RaceJudgement:
    bib: str
    at_ms: int
    gun_ms: int | None
    finished: bool
    used: list[JudgedPunch]
    missing: list[str]
    stored_count: int
    elapsed_ms: int | None = None
    station_by_id: dict = field(default_factory=dict)
