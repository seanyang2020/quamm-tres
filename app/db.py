"""数据库引擎与会话工厂。

本地开发 SQLite，生产 PostgreSQL 16（通过 RES_DATABASE_URL 覆盖）。
`SessionLocal` 是函数而非固定 sessionmaker：测试可调用 configure() 指向临时库。
"""
from __future__ import annotations

import logging
import time
import traceback
from collections.abc import Iterator
from contextvars import ContextVar

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings

_LOG = logging.getLogger("app.db")

# 当前请求路径（中间件写入）；长写事务告警时附带
_request_endpoint: ContextVar[str | None] = ContextVar(
    "db_request_endpoint", default=None,
)


def set_request_endpoint(path: str | None) -> None:
    """由 HTTP 中间件设置，供长写事务告警标注 endpoint。"""
    _request_endpoint.set(path)


def get_request_endpoint() -> str | None:
    return _request_endpoint.get()


class Base(DeclarativeBase):
    pass


def _make_engine(url: str):
    kwargs: dict = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        # 允许跨线程（worker / 多线程测试），设置 busy timeout 避免并发写锁冲突
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    engine = create_engine(url, **kwargs)

    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _sqlite_pragma(dbapi_conn, _record):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return engine


_long_write_listeners_installed = False


def _install_long_write_listeners() -> None:
    """写事务超过 N 秒记 WARNING（含调用栈 / endpoint）；仅日志，不改事务语义。"""
    global _long_write_listeners_installed
    if _long_write_listeners_installed:
        return
    _long_write_listeners_installed = True

    @event.listens_for(Session, "before_flush")
    def _mark_write_start(session, _flush_context, _instances):  # noqa: ANN001
        if session.new or session.dirty or session.deleted:
            session.info.setdefault("_write_t0", time.monotonic())

    def _maybe_warn(session: Session, op: str) -> None:
        t0 = session.info.pop("_write_t0", None)
        if t0 is None:
            return
        elapsed = time.monotonic() - t0
        warn_s = float(getattr(settings, "db_write_warn_s", 5.0) or 5.0)
        if elapsed < warn_s:
            return
        endpoint = get_request_endpoint() or "?"
        stack = "".join(traceback.format_stack(limit=24))
        _LOG.warning(
            "long write transaction: %.2fs (threshold=%.1fs) op=%s endpoint=%s\n%s",
            elapsed, warn_s, op, endpoint, stack,
        )

    @event.listens_for(Session, "after_commit")
    def _after_commit(session):  # noqa: ANN001
        _maybe_warn(session, "commit")

    @event.listens_for(Session, "after_rollback")
    def _after_rollback(session):  # noqa: ANN001
        _maybe_warn(session, "rollback")


_engine = None
_session_local: sessionmaker | None = None


def configure(url: str | None = None):
    """（重新）配置全局引擎与会话工厂。测试用它指向临时 SQLite。"""
    global _engine, _session_local
    _engine = _make_engine(url or settings.database_url)
    _session_local = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    _install_long_write_listeners()
    return _engine


def get_engine():
    if _engine is None:
        configure()
    return _engine


def get_session_factory() -> sessionmaker:
    if _session_local is None:
        configure()
    return _session_local


def SessionLocal() -> Session:
    """创建会话（函数形式，动态取当前工厂）。"""
    return get_session_factory()()


def get_session() -> Iterator[Session]:
    """FastAPI 依赖：每个请求一个会话。"""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def init_db() -> None:
    """建表（幂等）。"""
    from app import models  # noqa: F401 确保模型注册到 Base

    engine = get_engine()
    if engine.dialect.name == "sqlite":
        # The API and worker can start together on an existing installation.
        with engine.begin() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            Base.metadata.create_all(bind=conn)
    else:
        Base.metadata.create_all(bind=engine)
