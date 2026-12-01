"""SQLite 持久层：发令时刻、站序、各站时差（含更正历史）与原始打卡。

时间约定
--------
所有时刻均为 **Unix 毫秒整数**。各站打卡上报的是该站本机毫秒时刻
``local_ms``，本站时差 ``offset_ms`` 与本机时刻相加即为主钟校正时刻::

    corrected_ms = local_ms + offset_ms

时差更正在 ``effective_from_ms`` 之前不生效：该时刻之前一律按旧时差计算；
生效之后以新时差重判，期间收到的打卡同样按新时差计算。
"""

from __future__ import annotations

import os

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker
from sqlalchemy.pool import NullPool

DB_PATH = os.environ.get("TIMING_DB_PATH", "/data/timing.db")
CONNECT_ARGS = {"check_same_thread": False}


class Base(DeclarativeBase):
    pass


class RaceConfig(Base):
    """单行表：发令时刻（主钟毫秒）。未初始化时表为空。"""

    __tablename__ = "race_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    gun_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class Station(Base):
    """必经站。``seq`` 从 1 开始且连续，最大 seq 的站即终点。"""

    __tablename__ = "stations"
    __table_args__ = (UniqueConstraint("seq", name="uq_stations_seq"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    offsets: Mapped[list["StationOffset"]] = relationship(
        back_populates="station",
        cascade="all, delete-orphan",
        order_by="StationOffset.effective_from_ms",
    )


class StationOffset(Base):
    """站时差的版本历史。

    建站时写入一条生效时刻为 0 的初始时差；裁判更正时追加新版本。
    任一时刻 ``at_ms`` 生效的是 ``effective_from_ms <= at_ms`` 中的最新一条。
    """

    __tablename__ = "station_offsets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    station_id: Mapped[int] = mapped_column(
        ForeignKey("stations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    offset_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    effective_from_ms: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    station: Mapped[Station] = relationship(back_populates="offsets")


class Punch(Base):
    """原始打卡。只追加、永不修改；同站多刷与乱序补传都各存一笔。"""

    __tablename__ = "punches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bib: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    station_id: Mapped[int] = mapped_column(
        ForeignKey("stations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    # 选手/站点本机毫秒时刻（未校正）
    local_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 服务端收到打卡的主钟毫秒，用于审计与演示
    received_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


def make_engine(db_path: str | None = None):
    url = f"sqlite:///{db_path or DB_PATH}"
    engine = create_engine(url, connect_args=CONNECT_ARGS, future=True)

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    return engine


def make_snapshot_engine(db_path: str | None = None):
    """榜单取数专用的只读引擎：每次请求独立连接，事务内固定读快照。

    写请求不能沿用同一套"显式 BEGIN"：SQLite 的延迟事务在 WAL 下由读升级
    为写会立即 ``database is locked``，``busy_timeout`` 也不会重试。因此
    只有榜单取数走这里，且 ``PRAGMA query_only`` 保证它绝不写库。
    """
    url = f"sqlite:///{db_path or DB_PATH}"
    engine = create_engine(
        url,
        connect_args=CONNECT_ARGS,
        poolclass=NullPool,
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _set_readonly_pragma(dbapi_connection, _connection_record):  # noqa: ANN001
        # 交给 "begin" 事件显式发 BEGIN；pysqlite 默认只在 DML 前隐式开事务，
        # 纯 SELECT 各读各的快照。
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA query_only=ON")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _do_begin(conn):  # noqa: ANN001
        # 第一条语句起固定读快照：同一事务内多次 SELECT（发令、站序、时差
        # 版本、打卡）看到的是同一份已提交数据。
        conn.exec_driver_sql("BEGIN")

    return engine


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)

# 榜单取数专用：独立只读连接，用完即关，不影响写路径的锁行为。
snapshot_engine = make_snapshot_engine()
SnapshotSessionLocal = sessionmaker(
    bind=snapshot_engine, expire_on_commit=False, future=True
)


def init_db() -> None:
    Base.metadata.create_all(engine)
