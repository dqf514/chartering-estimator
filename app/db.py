# -*- coding: utf-8 -*-
"""SQLite 数据层。

模式照搬 D:\\AI\\MeetingRoom\\backend\\app\\db.py（本机 FastAPI 项目的既有惯例）：
  - check_same_thread=False + timeout（FastAPI 线程池会跨线程用连接）
  - WAL + busy_timeout + foreign_keys PRAGMA
  - **手写幂等 apply_schema_updates()**，不用 Alembic —— 这是本机惯例，
    对单机本地工具来说 Alembic 是过度工程。
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
DB_PATH = DATA_DIR / "chartering.db"

DATABASE_URL = f"sqlite:///{DB_PATH}"


class Base(DeclarativeBase):
    pass


def _make_engine():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    kwargs: dict = {"future": True, "echo": False}
    if DATABASE_URL.startswith("sqlite"):
        # FastAPI 的线程池会在不同线程里复用连接，不加这两项会随机报
        # "SQLite objects created in a thread can only be used in that same thread"
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    return create_engine(DATABASE_URL, **kwargs)


engine = _make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_conn, _record):
    """SQLite 的默认值对本工具不合适，逐项打开。"""
    cur = dbapi_conn.cursor()
    # WAL：允许读的时候写，避免报价页并发取数时 "database is locked"
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA busy_timeout=30000")
    cur.execute("PRAGMA synchronous=NORMAL")
    # SQLite 的外键约束**默认是关闭的**，必须显式打开，
    # 否则删航线时子表（货源行）会留下孤儿数据
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()


def init_db() -> None:
    """建表 + 幂等补列。可重复调用。"""
    from . import models  # noqa: F401  确保模型已注册到 Base.metadata

    Base.metadata.create_all(bind=engine)
    apply_schema_updates()


# {表名: {列名: "SQL 类型 DEFAULT ..."}}
# 后续加字段只需在这里补一行，老库会自动 ALTER TABLE 补上。
SCHEMA_UPDATES: dict[str, dict[str, str]] = {
    "voyages": {
        "notes": "TEXT DEFAULT ''",
        "updated_at": "TEXT DEFAULT ''",
        # 航次级参数覆盖（NULL = 用全局模板）。反馈 #8：
        # 战争险/租金/油价不再一刀切，允许按航次调整。
        "ov_war_risk": "FLOAT",
        "ov_hire_rate_1": "FLOAT",
        "ov_hire_days_1": "FLOAT",
        "ov_hire_rate_2": "FLOAT",
        "ov_fo_price": "FLOAT",
        "ov_do_price": "FLOAT",
        # 乐观锁版本号。工作台自动保存是「用本页快照整表覆盖」，
        # 没有版本号的两个标签页会互相静默回滚 —— A 页改完存回去，
        # 别处刚改的航距就被打回原值，而且不报任何错。
        "rev": "INTEGER DEFAULT 0",
    },
    "ports": {
        "is_archived": "BOOLEAN DEFAULT 0",
    },
    "vessels": {
        "is_archived": "BOOLEAN DEFAULT 0",
    },
    "cargo_types": {
        "is_archived": "BOOLEAN DEFAULT 0",
    },
    "port_distances": {
        "is_archived": "BOOLEAN DEFAULT 0",
    },
    "port_calls": {
        # 反馈 #7：作业天数覆盖（NULL = 引擎按货量/装卸率自动算）
        "workg_override": "FLOAT",
    },
    "quotes": {
        # 反馈 #11：报价单号 / 客户 / 有效期
        "quote_no": "TEXT DEFAULT ''",
        "customer": "TEXT DEFAULT ''",
        "valid_until": "TEXT DEFAULT ''",
    },
}


def apply_schema_updates() -> None:
    """对照 SCHEMA_UPDATES 给已有库补列（幂等）。"""
    insp = inspect(engine)
    existing_tables = set(insp.get_table_names())

    with engine.begin() as conn:
        for table, columns in SCHEMA_UPDATES.items():
            if table not in existing_tables:
                continue  # create_all 已按最新模型建好，无需补
            have = {c["name"] for c in insp.get_columns(table)}
            for col, decl in columns.items():
                if col in have:
                    continue
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {decl}"))

        # 常用索引
        for stmt in (
            "CREATE INDEX IF NOT EXISTS ix_voyages_owner ON voyages(owner_id)",
            "CREATE INDEX IF NOT EXISTS ix_vessels_name ON vessels(name)",
            "CREATE INDEX IF NOT EXISTS ix_quotes_user ON quotes(user_id)",
            "CREATE INDEX IF NOT EXISTS ix_feedback_status ON feedback(status)",
        ):
            try:
                conn.execute(text(stmt))
            except Exception:  # noqa: BLE001  表可能还不存在
                pass


@contextmanager
def session_scope() -> Iterator[Session]:
    """事务边界：成功提交，异常回滚。"""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_db():
    """FastAPI 依赖注入用。"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()