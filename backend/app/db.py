"""Database Access Layer.

MVP: SQLite (WAL)
Optional test/V2: PostgreSQL when DATABASE_URL is set.

Reference:
- CONVENTIONS.md §13
- docs/adr/ADR-004-sqlite-to-postgres.md
- docker-compose.postgres.yml
"""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.config import settings

sqlite3.register_adapter(datetime, lambda value: value.isoformat(sep=" "))
sqlite3.register_adapter(date, lambda value: value.isoformat())

# Stable signed 64-bit key shared by every process serializing PostgreSQL init_db DDL.
POSTGRES_INIT_ADVISORY_LOCK_ID = 7_314_738_183_274_209_024

# ── backend detection ───────────────────────────


def is_postgres() -> bool:
    """True when DATABASE_URL points at PostgreSQL or DB_BACKEND=postgres."""
    if getattr(settings, "db_backend", "") == "postgres":
        return True
    url = (settings.database_url or "").strip()
    return url.startswith("postgresql://") or url.startswith("postgres://")


def backend_name() -> str:
    return "postgres" if is_postgres() else "sqlite"


# ── connection wrapper (minimal dual backend) ───


class DbConnection:
    """Thin wrapper so callers can use SQLite-style `?` placeholders on both backends."""

    def __init__(self, raw: Any, *, kind: str) -> None:
        self._raw = raw
        self.kind = kind  # "sqlite" | "postgres"

    def execute(self, sql: str, params: Iterable[Any] | None = None) -> Any:
        sql_n, params_n = self._normalize(sql, params)
        if self.kind == "postgres":
            cur = self._raw.cursor()
            cur.execute(sql_n, params_n or ())
            return cur
        if params_n is None:
            return self._raw.execute(sql_n)
        return self._raw.execute(sql_n, params_n)

    def executemany(self, sql: str, seq_of_params: Iterable[Iterable[Any]]) -> Any:
        sql_n, _ = self._normalize(sql, ())
        params_n = [self._normalize_params(params) for params in seq_of_params]
        if self.kind == "postgres":
            cur = self._raw.cursor()
            cur.executemany(sql_n, params_n)
            return cur
        return self._raw.executemany(sql_n, params_n)

    def executescript(self, script: str) -> None:
        if self.kind == "sqlite":
            self._raw.executescript(script)
            return
        # PG: run statements one-by-one (no SQLite executescript)。
        # 复用单个游标并在结束时关闭，避免每条 DDL 泄漏一个游标（init_db 约 90 条）。
        cur = self._raw.cursor()
        try:
            for stmt in _split_sql_statements(script):
                if stmt.strip():
                    cur.execute(stmt)
        finally:
            cur.close()

    def begin_serialized_write(self) -> None:
        """Start a write transaction before any state used for validation is read."""
        if self.kind == "sqlite":
            self._raw.execute("BEGIN IMMEDIATE")

    def begin_immediate(self) -> None:
        """Backward-compatible SQLite transaction helper."""
        self.begin_serialized_write()

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        self._raw.close()

    def __enter__(self) -> DbConnection:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _normalize(self, sql: str, params: Iterable[Any] | None) -> tuple[str, tuple[Any, ...] | None]:
        if self.kind == "postgres":
            # psycopg3 将 SQL 中的单 `%` 解析为占位符（仅允许 %s/%b/%t）。
            # 先把字面量 `%`（如 LIKE '%foo%'）统一转义为 `%%`，再将 `?` 改写为 `%s`。
            sql = re.sub(r"%%|%", "%%", sql)
            # datetime('now', ?)  must become interval cast before `?` rewrite
            # SQLite datetime('now') 语义为 UTC。Postgres NOW() 返回带时区的
            # timestamptz，写入 naive TIMESTAMP 列时按会话时区截断，非 UTC 服务器
            # 会产生偏移。统一改写为 UTC 墙钟以对齐两端行为。
            sql = re.sub(
                r"datetime\s*\(\s*'now'\s*,\s*\?\s*\)",
                "((NOW() AT TIME ZONE 'UTC') + (%s)::interval)",
                sql,
                flags=re.IGNORECASE,
            )
            sql = re.sub(
                r"datetime\s*\(\s*'now'\s*,\s*'([^']+)'\s*\)",
                r"((NOW() AT TIME ZONE 'UTC') + INTERVAL '\1')",
                sql,
                flags=re.IGNORECASE,
            )
            sql = re.sub(
                r"datetime\s*\(\s*'now'\s*\)",
                "(NOW() AT TIME ZONE 'UTC')",
                sql,
                flags=re.IGNORECASE,
            )
            # remaining SQLite placeholders
            sql = sql.replace("?", "%s")
        if params is None:
            return sql, None
        return sql, self._normalize_params(params)

    def _normalize_params(self, params: Iterable[Any]) -> tuple[Any, ...]:
        if self.kind == "postgres":
            return tuple(params)
        return tuple(
            value.isoformat(sep=" ")
            if isinstance(value, datetime)
            else value.isoformat()
            if isinstance(value, date)
            else value
            for value in params
        )


# 已确认存在的 SQLite 数据目录，避免每次建连重复 mkdir
_ENSURED_SQLITE_DIRS: set[str] = set()

# ── SQLite 连接池（2026-11-13 审查 P2-1）────────────────────────
# 每次建连都执行一整套 PRAGMA（cache_size=-64000 即 64MB 页缓存是**每连接**
# 的）+ WAL 模式设置 —— 每请求新建连接的成本远不止一次 open。
#
# 安全设计：
# - **APP_ENV=test 时整体关闭** —— 测试环境 db_path 被 per-test monkeypatch
#   （tmp_path）、库文件被会话级删除重建，池化会把"句柄指向已删除文件"
#   这类竞态引进测试；生产/开发的 db_path 稳定，才是池的受益场景。
# - close 归还前先 rollback（清掉遗留事务，不给下一个借用者接半截事务）；
# - 借用与归还两侧都校验库文件仍存在（删库重建场景不接幽灵句柄）；
# - 每个 db_path 独立成池（键控），永不跨路径复用；池满真关。
# - PG 后端不池化（psycopg_pool 是标准解，引入依赖需单独评估）。
#
# 对消费方完全透明：connection_scope 的 own 契约（close 恰一次）语义不变，
# 只是池化连接的"close"含义 = 归还池（回滚 + 入池）。
_SQLITE_POOL_MAX_PER_PATH = 4
_sqlite_pool: dict[str, list[Any]] = {}
_sqlite_pool_lock = threading.Lock()


def _sqlite_pool_enabled() -> bool:
    """测试环境关闭（理由见上）；池仅对 SQLite 默认后端生效。"""
    return settings.app_env not in ("test", "testing")


def _pool_return_sqlite(pool_key: str, raw: Any) -> None:
    try:
        raw.rollback()  # 清掉遗留事务，防止下一个借用者接上半截事务
    except Exception:
        # 连接已损坏（如库文件被删）：真关且不入池
        with contextlib.suppress(Exception):
            raw.close()
        return
    should_close = False
    with _sqlite_pool_lock:
        idle = _sqlite_pool.setdefault(pool_key, [])
        if len(idle) >= _SQLITE_POOL_MAX_PER_PATH:
            should_close = True
        else:
            idle.append(raw)
    if should_close:
        with contextlib.suppress(Exception):
            raw.close()


class PooledDbConnection(DbConnection):
    """池化 SQLite 连接：close() 语义 = 归还连接池（回滚遗留事务）。

    除 close 外与普通 DbConnection 完全一致；借用侧/归还侧都会校验库文件
    仍存在，会话级删库重建场景不接幽灵句柄。
    """

    def __init__(self, raw: Any, *, pool_key: str) -> None:
        super().__init__(raw, kind="sqlite")
        self._pool_key = pool_key

    def close(self) -> None:
        if not _sqlite_pool_enabled():
            # 测试中可能中途改 app_env —— 直接真关，不留在池里
            self._raw.close()
            return
        if not os.path.exists(self._pool_key):
            # 归还侧校验：库文件已删（重建场景）→ 真关不入池
            with contextlib.suppress(Exception):
                self._raw.close()
            return
        _pool_return_sqlite(self._pool_key, self._raw)


def get_connection() -> DbConnection:
    """Return a DB connection (SQLite by default; PostgreSQL if DATABASE_URL set)."""
    if is_postgres():
        return _connect_postgres()
    return _connect_sqlite()


@contextlib.contextmanager
def connection_scope(
    conn: DbConnection | None = None,
    *,
    factory: Callable[[], DbConnection] | None = None,
    owns: bool | None = None,
) -> Iterator[DbConnection]:
    """Borrow/own 连接所有权契约的统一作用域（app 级唯一权威实现）。

    全仓约定（见 main.py lifespan、CollectionRepository._should_close、
    _as_db_connection、connection_scope 的各消费者；CONVENTIONS.md §13.3）：

    - **own**（factory 每次新建 / conn 为 None）→ 作用域退出时 close 恰一次，
      不 close 即泄漏；
    - **borrow**（注入的共享连接）→ 永不在此关闭，由所有者在自己的生命周期
      终点关闭（如 lifespan finally），借用方多次使用也不得碰 close。

    用法一（短作用域，等价旧的 ``with get_connection() as conn:``）::

        with connection_scope() as conn:  # own: close 恰一次
            ...

    用法二（factory 风格消费者，如 LeaderElector.conn_factory)::

        with connection_scope(
            factory=self.conn_factory, owns=self.owns_connections
        ) as conn:
            ...

    所有权判定：显式 ``owns`` 优先（factory 形态必传：factory 产物默认按
    own 处理，但工厂可能返回借用连接，所有权只有调用方知道）；未传时由
    注入形态推导——``conn`` 注入即 borrow（None→own 自建）。``conn`` 与
    ``factory`` 互斥（都给以 ValueError 拒绝），``owns`` 只能与 ``factory``
    同用，与 ``conn`` 同用视为误用以 ValueError 拒绝。
    """
    if conn is not None and factory is not None:
        raise ValueError("connection_scope takes conn or factory, not both")
    if conn is not None and owns is not None:
        raise ValueError("owns is only valid with factory (injected conn is always borrowed)")
    if factory is not None:
        db = factory()
        should_close = owns is not False
    elif conn is not None:
        db = conn
        should_close = False  # injected conn is always borrowed
    else:
        db = get_connection()
        should_close = True
    try:
        yield db
    finally:
        if should_close:
            db.close()


def _connect_sqlite() -> DbConnection:
    db_path = Path(settings.db_path)
    pool_key = os.path.abspath(str(db_path)) if _sqlite_pool_enabled() else None
    if pool_key is not None:
        while True:
            with _sqlite_pool_lock:
                idle = _sqlite_pool.get(pool_key)
                raw = idle.pop() if idle else None
            if raw is None:
                break
            # 借用侧校验：库文件可能已被会话级删除重建（test-db-isolation 等），
            # 句柄指向已删除文件会写进"幽灵文件"——丢弃并新建。
            if os.path.exists(pool_key):
                return PooledDbConnection(raw, pool_key=pool_key)
            with contextlib.suppress(Exception):
                raw.close()
    parent = db_path.parent
    # mkdir 是 syscall，每次建连都做在热路径上是浪费；目录只需确认一次
    parent_key = str(parent)
    if parent_key not in _ENSURED_SQLITE_DIRS:
        with _sqlite_pool_lock:
            if parent_key not in _ENSURED_SQLITE_DIRS:
                parent.mkdir(parents=True, exist_ok=True)
                _ENSURED_SQLITE_DIRS.add(parent_key)
    # 路由处理器现由线程池并发执行，SQLite 写锁竞争是真实存在的；
    # 显式 busy_timeout 让并发写等待而不是直接抛 "database is locked"。
    # check_same_thread=False：同步生成器依赖（如 get_opportunity_workflow_service）
    # 的 __enter__ 建连、处理器使用、__exit__ close 分别跑在线程池的不同 worker
    # 线程上，默认 True 会概率性抛 ProgrammingError（表现为详情页间歇 500）。
    # 单连接在一次请求内是顺序使用，且底层 SQLite 为 serialized 模式
    # （sqlite3.threadsafety == 3），跨线程顺序访问安全。
    conn = sqlite3.connect(
        str(db_path),
        timeout=settings.sqlite_busy_timeout_seconds,
        check_same_thread=False,
    )
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={int(settings.sqlite_busy_timeout_seconds * 1000)}")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA cache_size=-64000")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA mmap_size=268435456")
    conn.row_factory = sqlite3.Row
    if pool_key is not None:
        return PooledDbConnection(conn, pool_key=pool_key)
    return DbConnection(conn, kind="sqlite")


# ── PostgreSQL 连接池（P2-2）────────────────────────────────────
# 优先使用 psycopg_pool.ConnectionPool（若环境已安装 psycopg_pool），
# 否则回退到内置的有界线程安全连接池，避免每次 connection_scope() 重新发起
# TCP/认证握手并在高并发下击穿 PG 默认 max_connections=100。
_PG_POOL_MAX_SIZE = 20
_pg_pools: dict[str, Any] = {}
_pg_fallback_pool: dict[str, list[Any]] = {}
_pg_pool_lock = threading.Lock()


def _pg_pool_enabled() -> bool:
    """与 SQLite 池一致：test/testing 环境关闭，避免测试 mock 跨用例残留。"""
    return settings.app_env not in ("test", "testing")


def _pool_return_postgres(dsn: str, raw: Any) -> None:
    if getattr(raw, "closed", False) or getattr(raw, "broken", False):
        with contextlib.suppress(Exception):
            raw.close()
        return
    try:
        raw.rollback()
    except Exception:
        with contextlib.suppress(Exception):
            raw.close()
        return
    should_close = False
    with _pg_pool_lock:
        idle = _pg_fallback_pool.setdefault(dsn, [])
        if len(idle) >= _PG_POOL_MAX_SIZE:
            should_close = True
        else:
            idle.append(raw)
    if should_close:
        with contextlib.suppress(Exception):
            raw.close()


class PooledPostgresDbConnection(DbConnection):
    """池化 PostgreSQL 连接：close() 语义 = 回滚遗留事务并归还连接池。"""

    def __init__(self, raw: Any, *, dsn: str, pool: Any = None) -> None:
        super().__init__(raw, kind="postgres")
        self._dsn = dsn
        self._pool = pool

    def close(self) -> None:
        if self._pool is not None:
            try:
                if not getattr(self._raw, "closed", False):
                    self._raw.rollback()
            except Exception:
                with contextlib.suppress(Exception):
                    self._raw.close()
            try:
                self._pool.putconn(self._raw)
            except Exception:
                with contextlib.suppress(Exception):
                    self._raw.close()
            return
        if not _pg_pool_enabled():
            with contextlib.suppress(Exception):
                self._raw.close()
            return
        _pool_return_postgres(self._dsn, self._raw)


def close_pg_pools() -> None:
    """进程关闭时排空并关闭全部 PostgreSQL 连接池（psycopg_pool 与内置回退池）。"""
    with _pg_pool_lock:
        pools = list(_pg_pools.values())
        _pg_pools.clear()
        fallback_conns = [raw for conns in _pg_fallback_pool.values() for raw in conns]
        _pg_fallback_pool.clear()
    for pool in pools:
        with contextlib.suppress(Exception):
            pool.close()
    for raw in fallback_conns:
        with contextlib.suppress(Exception):
            raw.close()


def _connect_postgres() -> DbConnection:
    import psycopg
    from psycopg.rows import dict_row

    dsn = _to_psycopg_dsn(settings.database_url or "")
    if not _pg_pool_enabled():
        conn = psycopg.connect(dsn, row_factory=dict_row, autocommit=False)
        return DbConnection(conn, kind="postgres")

    # 1. 优先复用 psycopg_pool.ConnectionPool（若环境中已安装）
    try:
        import psycopg_pool  # type: ignore[import-not-found]
    except ImportError:
        psycopg_pool = None

    if psycopg_pool is not None:
        with _pg_pool_lock:
            pool = _pg_pools.get(dsn)
            if pool is None:
                pool = psycopg_pool.ConnectionPool(
                    dsn,
                    min_size=1,
                    max_size=_PG_POOL_MAX_SIZE,
                    open=True,
                    kwargs={"row_factory": dict_row, "autocommit": False},
                )
                _pg_pools[dsn] = pool
        raw = pool.getconn()
        return PooledPostgresDbConnection(raw, dsn=dsn, pool=pool)

    # 2. 内置有界连接池回退（仅依赖 psycopg3，无需额外第三方包）
    while True:
        with _pg_pool_lock:
            idle = _pg_fallback_pool.get(dsn)
            raw = idle.pop() if idle else None
        if raw is None:
            break
        if not getattr(raw, "closed", False) and not getattr(raw, "broken", False):
            return PooledPostgresDbConnection(raw, dsn=dsn)
        with contextlib.suppress(Exception):
            raw.close()

    conn = psycopg.connect(dsn, row_factory=dict_row, autocommit=False)
    return PooledPostgresDbConnection(conn, dsn=dsn)


def _to_psycopg_dsn(url: str) -> str:
    """Accept postgresql:// or postgres:// URLs for psycopg3."""
    # strip SQLAlchemy-style +driver suffixes
    url = url.replace("postgresql+asyncpg://", "postgresql://")
    url = url.replace("postgresql+psycopg://", "postgresql://")
    url = url.replace("postgresql+psycopg2://", "postgresql://")
    return url


def _split_sql_statements(script: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    for line in script.splitlines():
        stripped = line.strip()
        if stripped.startswith("--"):
            continue
        buf.append(line)
        if stripped.endswith(";"):
            parts.append("\n".join(buf))
            buf = []
    if buf:
        parts.append("\n".join(buf))
    return parts


def _column_exists(conn: DbConnection, table: str, column: str) -> bool:
    if conn.kind == "sqlite":
        cursor = conn.execute(f"PRAGMA table_info({table})")
        return any(row["name"] == column for row in cursor.fetchall())
    cursor = conn.execute(
        """
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = ? AND column_name = ?
        """,
        (table, column),
    )
    return cursor.fetchone() is not None


def _add_column_if_not_exists(
    conn: DbConnection,
    table: str,
    column: str,
    definition: str,
) -> None:
    if not _column_exists(conn, table, column):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _sqlite_ddl() -> str:
    return """
            CREATE TABLE IF NOT EXISTS projects (
                id              TEXT PRIMARY KEY,
                name            TEXT NOT NULL,
                url             TEXT,
                sector          TEXT,
                stage           TEXT,
                score           INTEGER,
                label           TEXT,
                recommendation  TEXT,
                confidence      REAL,
                weight_version  TEXT,
                veto            TEXT,
                reason          TEXT,
                narrative_json  TEXT,
                team_json       TEXT,
                risk_json       TEXT,
                tokenomics_json TEXT,
                raw_signals     TEXT,
                sub_scores      TEXT,
                meta            TEXT,
                source          TEXT,
                raw_signals_hash TEXT,
                fetched_at      TIMESTAMP,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS logs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id      TEXT NOT NULL,
                project_id  TEXT,
                agent_name  TEXT,
                input       TEXT,
                output      TEXT,
                error       TEXT,
                duration_ms INTEGER,
                timestamp   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS data_sources (
                source_id       TEXT PRIMARY KEY,
                source_type     TEXT NOT NULL,
                source_name     TEXT NOT NULL,
                enabled         INTEGER DEFAULT 1,
                last_sync       TIMESTAMP,
                sync_status     TEXT DEFAULT 'idle',
                api_calls_today INTEGER DEFAULT 0,
                api_limit       INTEGER,
                config          TEXT,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS raw_projects (
                raw_id          TEXT PRIMARY KEY,
                source_id       TEXT NOT NULL,
                dedup_key       TEXT NOT NULL,
                raw_data        TEXT NOT NULL,
                discovered_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                processed       INTEGER DEFAULT 0,
                processed_at    TIMESTAMP,
                project_id      TEXT,
                discovery_score REAL DEFAULT 0.0,
                quarantined     INTEGER DEFAULT 0,
                quarantine_reason TEXT
            );

            CREATE TABLE IF NOT EXISTS project_signals (
                signal_id       TEXT PRIMARY KEY,
                project_id      TEXT,
                dedup_key       TEXT,
                signal_type     TEXT NOT NULL,
                signal_source   TEXT NOT NULL,
                signal_data     TEXT NOT NULL,
                signal_strength REAL DEFAULT 0.0,
                captured_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                external_id     TEXT
            );

            CREATE TABLE IF NOT EXISTS collection_logs (
                log_id          TEXT PRIMARY KEY,
                source_id       TEXT NOT NULL,
                started_at      TIMESTAMP NOT NULL,
                finished_at     TIMESTAMP,
                items_collected INTEGER DEFAULT 0,
                items_new       INTEGER DEFAULT 0,
                items_duplicate INTEGER DEFAULT 0,
                status          TEXT,
                error_message   TEXT
            );

            CREATE TABLE IF NOT EXISTS raw_projects_archive (
                raw_id          TEXT PRIMARY KEY,
                source_id       TEXT NOT NULL,
                dedup_key       TEXT NOT NULL,
                raw_data        TEXT NOT NULL,
                discovered_at   TIMESTAMP,
                processed       INTEGER DEFAULT 0,
                processed_at    TIMESTAMP,
                project_id      TEXT,
                discovery_score REAL DEFAULT 0.0,
                archived_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS project_signals_archive (
                signal_id       TEXT PRIMARY KEY,
                project_id      TEXT,
                dedup_key       TEXT,
                signal_type     TEXT NOT NULL,
                signal_source   TEXT NOT NULL,
                signal_data     TEXT NOT NULL,
                signal_strength REAL DEFAULT 0.0,
                captured_at     TIMESTAMP,
                archived_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS feedback (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id  TEXT NOT NULL,
                user_id     TEXT,
                signal      TEXT NOT NULL,
                note        TEXT,
                outcome     TEXT,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id  TEXT,
                user_id     TEXT,
                event_type  TEXT NOT NULL,
                detail      TEXT,
                timestamp   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- 用户交互/参与记录（用于后期校准与复盘）
            CREATE TABLE IF NOT EXISTS interactions (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id      TEXT NOT NULL,
                user_id         TEXT,
                status          TEXT NOT NULL DEFAULT 'planned',
                started_at      TEXT,
                ended_at        TEXT,
                cost_usd        REAL,
                profit_usd      REAL,
                hours_spent     REAL,
                activities      TEXT,
                note            TEXT,
                outcome         TEXT,
                score_at_start  INTEGER,
                label_at_start  TEXT,
                wallet_cohort_id TEXT,
                wallet_count INTEGER DEFAULT 1,
                actual_hard_cost_usd REAL,
                actual_time_minutes INTEGER,
                eligibility_result TEXT,
                survival_result TEXT,
                disqualification_reason TEXT,
                reward_received_usd REAL,
                claim_cost_usd REAL,
                opportunity_assessment_id TEXT,
                opportunity_model_version TEXT,
                opportunity_profile_version TEXT,
                outcome_observed_at TIMESTAMP,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS opportunity_evidence (
                evidence_id         TEXT PRIMARY KEY,
                project_id          TEXT NOT NULL,
                factor_key          TEXT NOT NULL,
                value_json          TEXT NOT NULL,
                value_type          TEXT NOT NULL,
                observation_type    TEXT NOT NULL,
                source_url          TEXT NOT NULL,
                source_type         TEXT NOT NULL,
                source_grade        TEXT NOT NULL,
                observed_at         TIMESTAMP NOT NULL,
                effective_at        TIMESTAMP,
                expires_at          TIMESTAMP,
                verification_status TEXT NOT NULL,
                independence_group  TEXT NOT NULL,
                raw_snapshot_ref    TEXT,
                supersedes_evidence_id TEXT,
                created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS opportunity_assessments (
                assessment_id      TEXT PRIMARY KEY,
                project_id         TEXT NOT NULL,
                model_version      TEXT NOT NULL,
                profile_version    TEXT NOT NULL,
                assessment_json    TEXT NOT NULL,
                decision_status    TEXT NOT NULL,
                public_label       TEXT NOT NULL,
                decision_value     REAL,
                overall_confidence REAL NOT NULL,
                scored_at          TIMESTAMP NOT NULL,
                review_at          TIMESTAMP,
                expires_at         TIMESTAMP NOT NULL,
                created_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS opportunity_economic_snapshots (
                snapshot_id        TEXT PRIMARY KEY,
                schema_version     TEXT NOT NULL,
                run_id             TEXT NOT NULL,
                source_id          TEXT NOT NULL,
                dedup_key          TEXT NOT NULL CHECK(length(trim(dedup_key))>0),
                provider_entity_id TEXT NOT NULL,
                payload_sha256     TEXT NOT NULL,
                payload_json       TEXT NOT NULL,
                source_url         TEXT NOT NULL,
                collected_at       TIMESTAMP NOT NULL
            );

            -- 用户 Watchlist（ADR-008 V2）
            CREATE TABLE IF NOT EXISTS watchlist (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id  TEXT NOT NULL,
                user_id     TEXT,
                note        TEXT,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(project_id, user_id)
            );

            -- 用户自主「不参与」标记（2026-09-08）：与 veto / 评分无关，只表示
            -- 「这个用户主动放弃这个项目」（如没资金跑再质押）。工作台默认隐藏，
            -- 可从「显示不参与」开关再看回来。刻意不与 veto 复用同一字段 ——
            -- veto 是系统判断，跳过是用户选择，两者要能被分别清掉。
            CREATE TABLE IF NOT EXISTS project_skips (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id  TEXT NOT NULL,
                user_id     TEXT,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(project_id, user_id)
            );

            -- 通知已读状态（按用户 + 稳定 notification_id）
            CREATE TABLE IF NOT EXISTS notification_reads (
                user_id          TEXT NOT NULL,
                notification_id  TEXT NOT NULL,
                read_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, notification_id)
            );
            CREATE INDEX IF NOT EXISTS idx_notification_reads_user
                ON notification_reads(user_id);

            -- 决策推派出站日志（ACTION_LOOP_DESIGN.md §2.5）
            -- (event_key, channel) 唯一：同事件同通道天然去重，重发靠 UPSERT 忽略。
            CREATE TABLE IF NOT EXISTS notify_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type  TEXT NOT NULL,
                event_key   TEXT NOT NULL,
                channel     TEXT NOT NULL,
                title       TEXT NOT NULL,
                body        TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'pending',
                attempts    INTEGER NOT NULL DEFAULT 0,
                last_error  TEXT,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                sent_at     TIMESTAMP,
                UNIQUE (event_key, channel)
            );
            CREATE INDEX IF NOT EXISTS idx_notify_log_status
                ON notify_log(status, created_at);

            -- 参与流水（ACTION_LOOP_DESIGN.md §3，F2）
            -- plan/task 两级：plan 是「我在参与这个项目」，task 是具体动作。
            -- user_id 来自 token 身份（get_current_user），不接受请求体自报。
            -- 刻意不设 SQL 级外键（全仓约定，见 opportunity 的同类测试）：
            -- 级联删除由路由层显式先删 task 再删 plan 保证。
            --
            CREATE TABLE IF NOT EXISTS participation_plans (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     TEXT NOT NULL,
                project_id  TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'active',
                note        TEXT,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at  TIMESTAMP,
                UNIQUE (user_id, project_id)
            );

            CREATE TABLE IF NOT EXISTS participation_tasks (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                plan_id      INTEGER NOT NULL,
                ref          TEXT,
                title        TEXT NOT NULL,
                kind         TEXT NOT NULL DEFAULT 'other',
                status       TEXT NOT NULL DEFAULT 'todo',
                url          TEXT,
                due_at       TIMESTAMP,
                note         TEXT,
                completed_at TIMESTAMP,
                created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_participation_tasks_plan
                ON participation_tasks(plan_id, status);

            -- 收益台账（ACTION_LOOP_DESIGN.md §4，F3）
            -- entries = 投入，outcomes = 产出，按 (user_id, project_id) 聚合出 ROI。
            -- 诚实边界：amount_usd 以人工录入为准，MVP 不做链上自动取价；
            -- tx_hash 只是凭证存档，不自动验证。
            -- source 区分 live（真实操作留痕）与 backtest（历史回测导出），
            -- 校准时两类样本分开统计（§4.3），不混算。
            --
            CREATE TABLE IF NOT EXISTS roi_entries (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     TEXT NOT NULL,
                project_id  TEXT NOT NULL,
                kind        TEXT NOT NULL,
                amount_usd  REAL,
                hours       REAL,
                note        TEXT,
                recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_roi_entries_user_project
                ON roi_entries(user_id, project_id);

            CREATE TABLE IF NOT EXISTS roi_outcomes (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     TEXT NOT NULL,
                project_id  TEXT NOT NULL,
                event       TEXT NOT NULL,
                amount_usd  REAL,
                tokens      REAL,
                tx_hash     TEXT,
                source      TEXT NOT NULL DEFAULT 'manual',
                recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_roi_outcomes_user_project
                ON roi_outcomes(user_id, project_id);

            -- 领取监控的自有地址（ACTION_LOOP_DESIGN.md §5，F4）
            -- address 一律**小写存储**：归一必须写入侧与匹配侧同时做，否则
            -- UNIQUE 形同虚设（0xAbC 与 0xabc 各占一行），而 Alchemy payload
            -- 实际返回 EIP-55 混合大小写。同 competition 分组的教训。
            -- active=0 表示保留登记但停止匹配（临时静音），与删除区分。
            CREATE TABLE IF NOT EXISTS watched_wallets (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                address    TEXT NOT NULL UNIQUE,
                label      TEXT NOT NULL,
                chain      TEXT NOT NULL DEFAULT 'ethereum',
                active     INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_watched_wallets_active
                ON watched_wallets(active, address);

            -- CoinGecko 全量币表本地缓存（2026-10-08，发币核实）
            -- 给「发币状态未知」的项目补正面证据：名称归一后唯一命中一个币才算。
            -- name_key = 名称小写去掉非字母数字，与 app/services/token_registry.py 同一口径。
            -- 整表由 refresh 覆盖重建，不存历史；没刷过时表为空，核实不生效。
            CREATE TABLE IF NOT EXISTS token_registry (
                coin_id    TEXT PRIMARY KEY,
                symbol     TEXT NOT NULL,
                name       TEXT NOT NULL,
                name_key   TEXT NOT NULL,
                fetched_at TIMESTAMP NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_token_registry_name_key
                ON token_registry(name_key);

            -- 权重校准变更日志（WEIGHT_CALIBRATION.md §7）
            CREATE TABLE IF NOT EXISTS weight_changelog (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                from_version    TEXT,
                to_version      TEXT,
                weights_json    TEXT NOT NULL,
                sample_size     INTEGER,
                metrics_json    TEXT,
                triggered_by    TEXT,
                status          TEXT DEFAULT 'candidate',
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- ── V2 新表（§5.4） ──────────────────────
            CREATE TABLE IF NOT EXISTS quarantine (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id      TEXT,
                raw_data        TEXT NOT NULL,
                failure_reason  TEXT NOT NULL,
                severity        TEXT DEFAULT 'warning',
                status          TEXT DEFAULT 'pending',
                resolved_at     TIMESTAMP,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS project_history (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id      TEXT NOT NULL,
                run_id          TEXT NOT NULL,
                score           INTEGER,
                label           TEXT,
                stage           TEXT,
                weight_version  TEXT,
                snapshot        TEXT NOT NULL,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                action      TEXT NOT NULL,
                "user"      TEXT NOT NULL,
                detail      TEXT,
                ip          TEXT,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS llm_eval_changelog (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                eval_date       TIMESTAMP NOT NULL,
                sample_count    INTEGER NOT NULL,
                rule_accuracy   REAL NOT NULL,
                llm_accuracy    REAL NOT NULL,
                llm_cost_usd    REAL NOT NULL,
                decision        TEXT NOT NULL,
                detail          TEXT,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS metrics (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id      TEXT NOT NULL,
                metric_name TEXT NOT NULL,
                metric_value REAL NOT NULL,
                detail      TEXT,
                timestamp   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- LLM 日花费账本（迁移 0004）。
            -- LLM_DAILY_BUDGET_USD 此前是装饰性配置：能填、能查、不拦截，
            -- 因为全仓没有任何地方在累计花费 —— 没有累计就无从超限。
            --
            -- 为什么必须落库而不是内存计数：内存计数在进程重启时归零，而
            -- "花超了"恰好是最可能伴随重启的场景；多 worker / 滚动更新时
            -- 每个进程各记一份，每份都没超，合起来是 N 倍预算。
            -- **按进程计的预算不是预算。**
            --
            -- 为什么金额列是 INTEGER 而不是 REAL：累加在 SQL 里做，REAL 累加
            -- 会漂（实测 0.1+0.2 存回来是 0.30000000000000004）。在 Python 侧
            -- 用 Decimal 只能保证"读出来是 Decimal"，管不住 SQL 里的加法。
            -- 所以金额以 **纳美元（1e-9 USD）整数**存储，SQL 加法完全精确；
            -- 单位选纳而不是微，是为了让一次很便宜的调用（约 1.5e-5 USD）
            -- 也不会被舍入成 0 —— 舍成 0 就回到了"成本静默变成零"。
            -- int64 上限对应 9.2e9 美元，不存在溢出问题。
            --
            -- spend_date 是 PRIMARY KEY（UTC 日期字符串）：累加走 UPSERT
            -- 单语句完成，先 SELECT 再 UPDATE 在并发下会丢记账。
            CREATE TABLE IF NOT EXISTS llm_spend_daily (
                spend_date        TEXT PRIMARY KEY,
                cost_nano_usd     INTEGER NOT NULL DEFAULT 0,
                calls             INTEGER NOT NULL DEFAULT 0,
                prompt_tokens     INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                updated_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS narratives (
                sector      TEXT PRIMARY KEY,
                aliases     TEXT,
                base_heat   REAL,
                stage       TEXT,
                momentum    REAL,
                updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS dedup_keys (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                dedup_key   TEXT UNIQUE NOT NULL,
                project_id  TEXT NOT NULL,
                name_raw    TEXT NOT NULL,
                sector_raw  TEXT NOT NULL,
                -- 别名来源（manual / backfill / auto）。NULL = 改造前的历史行，不参与解析。
                source      TEXT,
                confidence  REAL,
                notes       TEXT,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS prompt_versions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_name  TEXT NOT NULL,
                prompt_key  TEXT NOT NULL,
                version     TEXT NOT NULL,
                content     TEXT NOT NULL,
                is_default  INTEGER DEFAULT 0,
                created_by  TEXT NOT NULL,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- 归档运行历史：每次 RawDataArchiver.run() 记一行。
            -- 此前归档只有手动脚本、跑完不留痕，前端 /archive 页因此只能显示
            -- "暂无运行历史接口"。
            CREATE TABLE IF NOT EXISTS archive_runs (
                id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at              TIMESTAMP NOT NULL,
                finished_at             TIMESTAMP NOT NULL,
                duration_ms             INTEGER DEFAULT 0,
                trigger                 TEXT NOT NULL,
                dry_run                 INTEGER DEFAULT 0,
                status                  TEXT NOT NULL,
                raw_archived            INTEGER DEFAULT 0,
                unprocessed_archived    INTEGER DEFAULT 0,
                signals_archived        INTEGER DEFAULT 0,
                logs_deleted            INTEGER DEFAULT 0,
                raw_archive_pruned      INTEGER DEFAULT 0,
                signals_archive_pruned  INTEGER DEFAULT 0,
                error_message           TEXT
            );

            -- V3 用户认证表（ADR-008 & ROADMAP §25.4）
            CREATE TABLE IF NOT EXISTS users (
                id              TEXT PRIMARY KEY,
                email           TEXT UNIQUE NOT NULL,
                password_hash   TEXT NOT NULL,
                display_name    TEXT,
                role            TEXT NOT NULL DEFAULT 'viewer',
                is_active       INTEGER DEFAULT 1,
                preferences     TEXT,
                last_login_at   TIMESTAMP,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id                  TEXT PRIMARY KEY,
                user_id             TEXT NOT NULL,
                refresh_token_hash  TEXT NOT NULL UNIQUE,
                ip                  TEXT,
                user_agent          TEXT,
                expires_at          TIMESTAMP NOT NULL,
                revoked             INTEGER DEFAULT 0,
                created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS blacklisted_jti (
                jti             TEXT PRIMARY KEY,
                expires_at      TIMESTAMP NOT NULL,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS api_keys (
                id              TEXT PRIMARY KEY,
                user_id         TEXT NOT NULL,
                name            TEXT NOT NULL,
                key_hash        TEXT NOT NULL UNIQUE,
                role            TEXT NOT NULL,
                last_used_at    TIMESTAMP,
                expires_at      TIMESTAMP,
                is_revoked      INTEGER DEFAULT 0,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- V3 多实例 HA 选主租约表（W12-03）
            CREATE TABLE IF NOT EXISTS leader_election (
                resource_id       TEXT PRIMARY KEY,
                leader_id         TEXT NOT NULL,
                lease_expires_at  TIMESTAMP NOT NULL,
                acquired_at       TIMESTAMP NOT NULL,
                version           INTEGER NOT NULL DEFAULT 1
            );
            CREATE INDEX IF NOT EXISTS idx_leader_election_expires ON leader_election(lease_expires_at);

            -- 收口运行时业务表（迁移 0016）：避免在 HTTP 请求期动态 CREATE TABLE
            CREATE TABLE IF NOT EXISTS harvest_records (
                id                TEXT PRIMARY KEY,
                project_name      TEXT NOT NULL,
                token_symbol      TEXT NOT NULL,
                amount_claimed    REAL NOT NULL,
                ath_price_usd     REAL NOT NULL,
                current_price_usd REAL NOT NULL,
                gas_spent_usd     REAL NOT NULL DEFAULT 0,
                claimed_at        TEXT,
                notes             TEXT,
                is_default        INTEGER NOT NULL DEFAULT 0,
                created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_harvest_records_claimed ON harvest_records(claimed_at DESC);

            CREATE TABLE IF NOT EXISTS faucet_claims (
                claim_id       TEXT PRIMARY KEY,
                user_id        TEXT NOT NULL,
                faucet_id      TEXT NOT NULL,
                claimed_at     TIMESTAMP NOT NULL,
                cooldown_hours INTEGER DEFAULT 24
            );
            CREATE INDEX IF NOT EXISTS idx_faucet_claims_user ON faucet_claims(user_id, faucet_id);

            CREATE TABLE IF NOT EXISTS gas_alert_rules (
                rule_id        TEXT PRIMARY KEY,
                chain          TEXT NOT NULL,
                condition      TEXT NOT NULL,
                threshold_gwei REAL NOT NULL,
                label          TEXT NOT NULL,
                enabled        INTEGER NOT NULL DEFAULT 1,
                created_at     TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_gas_alert_rules_chain ON gas_alert_rules(chain, enabled);

            CREATE TABLE IF NOT EXISTS team_studio_operators (
                operator_id        TEXT PRIMARY KEY,
                name               TEXT NOT NULL,
                role               TEXT NOT NULL DEFAULT 'Operator',
                assigned_wallets   INTEGER NOT NULL DEFAULT 10,
                assigned_projects  TEXT NOT NULL DEFAULT '[]',
                today_completed_tx INTEGER NOT NULL DEFAULT 0,
                today_target_tx    INTEGER NOT NULL DEFAULT 0,
                completion_rate    REAL NOT NULL DEFAULT 0.0,
                gas_spent_usd      REAL NOT NULL DEFAULT 0.0,
                status             TEXT NOT NULL DEFAULT 'idle',
                ip_proxy_isolated  INTEGER,
                last_active        TEXT,
                updated_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS team_studio_tasks (
                task_id             TEXT PRIMARY KEY,
                title               TEXT NOT NULL,
                project             TEXT NOT NULL,
                operator_id         TEXT NOT NULL,
                target_wallet_count INTEGER NOT NULL DEFAULT 1,
                status              TEXT NOT NULL DEFAULT 'pending',
                priority            TEXT NOT NULL DEFAULT 'medium',
                deadline            TEXT,
                created_at          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_team_studio_tasks_operator ON team_studio_tasks(operator_id, status);

            -- 今日行动真实推荐留痕（迁移 0017）：只追加实际发出的推荐明细，
            -- 为同批真实推荐对账提供可核对分母；不影响既有推荐筛选或评分逻辑。
            CREATE TABLE IF NOT EXISTS action_queue_recommendations (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id          TEXT NOT NULL,
                user_id           TEXT NOT NULL,
                project_id        TEXT NOT NULL,
                project_name      TEXT,
                task_id           TEXT NOT NULL,
                task_title        TEXT,
                category          TEXT,
                label             TEXT,
                stage             TEXT,
                project_score     REAL,
                rank_score        REAL,
                entry_url         TEXT,
                project_source    TEXT,
                evidence_snapshot TEXT,
                recommended_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_aq_rec_time ON action_queue_recommendations(recommended_at);
            CREATE INDEX IF NOT EXISTS idx_aq_rec_user_project_task ON action_queue_recommendations(user_id, project_id, task_id, recommended_at);
            CREATE INDEX IF NOT EXISTS idx_aq_rec_batch ON action_queue_recommendations(batch_id);

            CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
            CREATE INDEX IF NOT EXISTS idx_users_role ON users(role);
            CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
            CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);
            CREATE INDEX IF NOT EXISTS idx_blacklisted_expires ON blacklisted_jti(expires_at);
            CREATE INDEX IF NOT EXISTS idx_api_keys_user ON api_keys(user_id);
            CREATE INDEX IF NOT EXISTS idx_api_keys_revoked ON api_keys(is_revoked);

            CREATE INDEX IF NOT EXISTS idx_projects_score ON projects(score);
            CREATE INDEX IF NOT EXISTS idx_projects_label ON projects(label);
            CREATE INDEX IF NOT EXISTS idx_projects_sector ON projects(sector);
            CREATE INDEX IF NOT EXISTS idx_projects_updated ON projects(updated_at);
            CREATE INDEX IF NOT EXISTS idx_logs_run ON logs(run_id);
            CREATE INDEX IF NOT EXISTS idx_logs_project ON logs(project_id);
            CREATE INDEX IF NOT EXISTS idx_data_sources_enabled ON data_sources(enabled);
            CREATE INDEX IF NOT EXISTS idx_data_sources_status ON data_sources(sync_status);
            CREATE INDEX IF NOT EXISTS idx_raw_projects_dedup ON raw_projects(dedup_key);
            CREATE INDEX IF NOT EXISTS idx_raw_projects_unprocessed ON raw_projects(processed) WHERE processed = 0;
            CREATE INDEX IF NOT EXISTS idx_raw_projects_source ON raw_projects(source_id);
            CREATE INDEX IF NOT EXISTS idx_raw_projects_discovered ON raw_projects(discovered_at DESC);
            CREATE INDEX IF NOT EXISTS idx_signals_project ON project_signals(project_id);
            CREATE INDEX IF NOT EXISTS idx_signals_dedup ON project_signals(dedup_key);
            CREATE INDEX IF NOT EXISTS idx_signals_type ON project_signals(signal_type, signal_source);
            CREATE INDEX IF NOT EXISTS idx_signals_captured ON project_signals(captured_at DESC);
            CREATE INDEX IF NOT EXISTS idx_collection_logs_source ON collection_logs(source_id);
            CREATE INDEX IF NOT EXISTS idx_collection_logs_started ON collection_logs(started_at DESC);
            CREATE INDEX IF NOT EXISTS idx_collection_logs_status ON collection_logs(status);
            CREATE INDEX IF NOT EXISTS idx_archive_dedup ON raw_projects_archive(dedup_key);
            CREATE INDEX IF NOT EXISTS idx_archive_discovered ON raw_projects_archive(discovered_at DESC);
            CREATE INDEX IF NOT EXISTS idx_archive_archived_at ON raw_projects_archive(archived_at);
            CREATE INDEX IF NOT EXISTS idx_signals_archive_project ON project_signals_archive(project_id);
            CREATE INDEX IF NOT EXISTS idx_signals_archive_captured ON project_signals_archive(captured_at DESC);
            CREATE INDEX IF NOT EXISTS idx_signals_archive_archived_at ON project_signals_archive(archived_at);
            CREATE INDEX IF NOT EXISTS idx_archive_runs_started ON archive_runs(started_at DESC);
            CREATE INDEX IF NOT EXISTS idx_feedback_project ON feedback(project_id);
            CREATE INDEX IF NOT EXISTS idx_feedback_outcome ON feedback(outcome) WHERE outcome IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_events_project ON events(project_id);
            CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
            CREATE INDEX IF NOT EXISTS idx_events_timestamp ON events(timestamp DESC);
            CREATE INDEX IF NOT EXISTS idx_interactions_project ON interactions(project_id);
            CREATE INDEX IF NOT EXISTS idx_interactions_status ON interactions(status);
            CREATE INDEX IF NOT EXISTS idx_interactions_started ON interactions(started_at);
            CREATE INDEX IF NOT EXISTS idx_opportunity_evidence_project ON opportunity_evidence(project_id, observed_at DESC);
            CREATE INDEX IF NOT EXISTS idx_opportunity_evidence_factor ON opportunity_evidence(project_id, factor_key, verification_status);
            CREATE INDEX IF NOT EXISTS idx_opportunity_assessment_latest ON opportunity_assessments(project_id, profile_version, scored_at DESC);
            CREATE INDEX IF NOT EXISTS idx_opportunity_assessment_label ON opportunity_assessments(public_label, expires_at);
            CREATE INDEX IF NOT EXISTS idx_opportunity_economic_snapshots_run_source ON opportunity_economic_snapshots(run_id, source_id);
            CREATE INDEX IF NOT EXISTS idx_opportunity_economic_snapshots_identity ON opportunity_economic_snapshots(source_id, dedup_key);
            CREATE INDEX IF NOT EXISTS idx_opportunity_economic_snapshots_collected ON opportunity_economic_snapshots(collected_at DESC);
            CREATE INDEX IF NOT EXISTS idx_watchlist_project ON watchlist(project_id);
            CREATE INDEX IF NOT EXISTS idx_watchlist_user ON watchlist(user_id);
            CREATE INDEX IF NOT EXISTS idx_weight_changelog_created ON weight_changelog(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_feedback_signal ON feedback(signal);
            CREATE INDEX IF NOT EXISTS idx_feedback_created ON feedback(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_quarantine_status ON quarantine(status);
            CREATE INDEX IF NOT EXISTS idx_quarantine_reason ON quarantine(failure_reason);
            CREATE INDEX IF NOT EXISTS idx_quarantine_created ON quarantine(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_project_history_project ON project_history(project_id);
            CREATE INDEX IF NOT EXISTS idx_project_history_run ON project_history(run_id);
            CREATE INDEX IF NOT EXISTS idx_project_history_created ON project_history(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_logs(action);
            CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_logs("user");
            CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_llm_eval_date ON llm_eval_changelog(eval_date DESC);
            CREATE INDEX IF NOT EXISTS idx_metrics_run_id ON metrics(run_id);
            CREATE INDEX IF NOT EXISTS idx_metrics_name ON metrics(metric_name);
            CREATE INDEX IF NOT EXISTS idx_metrics_timestamp ON metrics(timestamp DESC);
            CREATE INDEX IF NOT EXISTS idx_narratives_stage ON narratives(stage);
            CREATE INDEX IF NOT EXISTS idx_dedup_key ON dedup_keys(dedup_key);
            CREATE INDEX IF NOT EXISTS idx_dedup_project ON dedup_keys(project_id);
            CREATE INDEX IF NOT EXISTS idx_prompt_agent ON prompt_versions(agent_name);
            CREATE INDEX IF NOT EXISTS idx_prompt_version ON prompt_versions(agent_name, version);
    """


def _postgres_ddl() -> str:
    # Same schema; SERIAL for auto ids; INTEGER flags kept for app compatibility
    return """
            CREATE TABLE IF NOT EXISTS projects (
                id              TEXT PRIMARY KEY,
                name            TEXT NOT NULL,
                url             TEXT,
                sector          TEXT,
                stage           TEXT,
                score           INTEGER,
                label           TEXT,
                recommendation  TEXT,
                confidence      DOUBLE PRECISION,
                weight_version  TEXT,
                veto            TEXT,
                reason          TEXT,
                narrative_json  TEXT,
                team_json       TEXT,
                risk_json       TEXT,
                tokenomics_json TEXT,
                raw_signals     TEXT,
                sub_scores      TEXT,
                meta            TEXT,
                source          TEXT,
                raw_signals_hash TEXT,
                fetched_at      TIMESTAMP,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS logs (
                id          SERIAL PRIMARY KEY,
                run_id      TEXT NOT NULL,
                project_id  TEXT,
                agent_name  TEXT,
                input       TEXT,
                output      TEXT,
                error       TEXT,
                duration_ms INTEGER,
                timestamp   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS data_sources (
                source_id       TEXT PRIMARY KEY,
                source_type     TEXT NOT NULL,
                source_name     TEXT NOT NULL,
                enabled         INTEGER DEFAULT 1,
                last_sync       TIMESTAMP,
                sync_status     TEXT DEFAULT 'idle',
                api_calls_today INTEGER DEFAULT 0,
                api_limit       INTEGER,
                config          TEXT,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS raw_projects (
                raw_id          TEXT PRIMARY KEY,
                source_id       TEXT NOT NULL,
                dedup_key       TEXT NOT NULL,
                raw_data        TEXT NOT NULL,
                discovered_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                processed       INTEGER DEFAULT 0,
                processed_at    TIMESTAMP,
                project_id      TEXT,
                discovery_score DOUBLE PRECISION DEFAULT 0.0,
                quarantined     INTEGER DEFAULT 0,
                quarantine_reason TEXT
            );

            CREATE TABLE IF NOT EXISTS project_signals (
                signal_id       TEXT PRIMARY KEY,
                project_id      TEXT,
                dedup_key       TEXT,
                signal_type     TEXT NOT NULL,
                signal_source   TEXT NOT NULL,
                signal_data     TEXT NOT NULL,
                signal_strength DOUBLE PRECISION DEFAULT 0.0,
                captured_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                external_id     TEXT
            );

            CREATE TABLE IF NOT EXISTS collection_logs (
                log_id          TEXT PRIMARY KEY,
                source_id       TEXT NOT NULL,
                started_at      TIMESTAMP NOT NULL,
                finished_at     TIMESTAMP,
                items_collected INTEGER DEFAULT 0,
                items_new       INTEGER DEFAULT 0,
                items_duplicate INTEGER DEFAULT 0,
                status          TEXT,
                error_message   TEXT
            );

            CREATE TABLE IF NOT EXISTS raw_projects_archive (
                raw_id          TEXT PRIMARY KEY,
                source_id       TEXT NOT NULL,
                dedup_key       TEXT NOT NULL,
                raw_data        TEXT NOT NULL,
                discovered_at   TIMESTAMP,
                processed       INTEGER DEFAULT 0,
                processed_at    TIMESTAMP,
                project_id      TEXT,
                discovery_score DOUBLE PRECISION DEFAULT 0.0,
                archived_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS project_signals_archive (
                signal_id       TEXT PRIMARY KEY,
                project_id      TEXT,
                dedup_key       TEXT,
                signal_type     TEXT NOT NULL,
                signal_source   TEXT NOT NULL,
                signal_data     TEXT NOT NULL,
                signal_strength DOUBLE PRECISION DEFAULT 0.0,
                captured_at     TIMESTAMP,
                archived_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS feedback (
                id          SERIAL PRIMARY KEY,
                project_id  TEXT NOT NULL,
                user_id     TEXT,
                signal      TEXT NOT NULL,
                note        TEXT,
                outcome     TEXT,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS events (
                id          SERIAL PRIMARY KEY,
                project_id  TEXT,
                user_id     TEXT,
                event_type  TEXT NOT NULL,
                detail      TEXT,
                timestamp   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS interactions (
                id              SERIAL PRIMARY KEY,
                project_id      TEXT NOT NULL,
                user_id         TEXT,
                status          TEXT NOT NULL DEFAULT 'planned',
                started_at      TEXT,
                ended_at        TEXT,
                cost_usd        DOUBLE PRECISION,
                profit_usd      DOUBLE PRECISION,
                hours_spent     DOUBLE PRECISION,
                activities      TEXT,
                note            TEXT,
                outcome         TEXT,
                score_at_start  INTEGER,
                label_at_start  TEXT,
                wallet_cohort_id TEXT,
                wallet_count INTEGER DEFAULT 1,
                actual_hard_cost_usd DOUBLE PRECISION,
                actual_time_minutes INTEGER,
                eligibility_result TEXT,
                survival_result TEXT,
                disqualification_reason TEXT,
                reward_received_usd DOUBLE PRECISION,
                claim_cost_usd DOUBLE PRECISION,
                opportunity_assessment_id TEXT,
                opportunity_model_version TEXT,
                opportunity_profile_version TEXT,
                outcome_observed_at TIMESTAMPTZ,
                created_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS opportunity_evidence (
                evidence_id         TEXT PRIMARY KEY,
                project_id          TEXT NOT NULL,
                factor_key          TEXT NOT NULL,
                value_json          TEXT NOT NULL,
                value_type          TEXT NOT NULL,
                observation_type    TEXT NOT NULL,
                source_url          TEXT NOT NULL,
                source_type         TEXT NOT NULL,
                source_grade        TEXT NOT NULL,
                observed_at         TIMESTAMPTZ NOT NULL,
                effective_at        TIMESTAMPTZ,
                expires_at          TIMESTAMPTZ,
                verification_status TEXT NOT NULL,
                independence_group  TEXT NOT NULL,
                raw_snapshot_ref    TEXT,
                supersedes_evidence_id TEXT,
                created_at          TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS opportunity_assessments (
                assessment_id      TEXT PRIMARY KEY,
                project_id         TEXT NOT NULL,
                model_version      TEXT NOT NULL,
                profile_version    TEXT NOT NULL,
                assessment_json    TEXT NOT NULL,
                decision_status    TEXT NOT NULL,
                public_label       TEXT NOT NULL,
                decision_value     DOUBLE PRECISION,
                overall_confidence DOUBLE PRECISION NOT NULL,
                scored_at          TIMESTAMPTZ NOT NULL,
                review_at          TIMESTAMPTZ,
                expires_at         TIMESTAMPTZ NOT NULL,
                created_at         TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS opportunity_economic_snapshots (
                snapshot_id        TEXT PRIMARY KEY,
                schema_version     TEXT NOT NULL,
                run_id             TEXT NOT NULL,
                source_id          TEXT NOT NULL,
                dedup_key          TEXT NOT NULL CHECK(length(trim(dedup_key))>0),
                provider_entity_id TEXT NOT NULL,
                payload_sha256     TEXT NOT NULL,
                payload_json       TEXT NOT NULL,
                source_url         TEXT NOT NULL,
                collected_at       TIMESTAMPTZ NOT NULL
            );

            -- 用户 Watchlist（ADR-008 V2）
            CREATE TABLE IF NOT EXISTS watchlist (
                id          SERIAL PRIMARY KEY,
                project_id  TEXT NOT NULL,
                user_id     TEXT,
                note        TEXT,
                created_at  TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(project_id, user_id)
            );

            -- 用户自主「不参与」标记，语义同 sqlite 段
            CREATE TABLE IF NOT EXISTS project_skips (
                id          SERIAL PRIMARY KEY,
                project_id  TEXT NOT NULL,
                user_id     TEXT,
                created_at  TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(project_id, user_id)
            );

            -- 通知已读状态（按用户 + 稳定 notification_id）
            CREATE TABLE IF NOT EXISTS notification_reads (
                user_id          TEXT NOT NULL,
                notification_id  TEXT NOT NULL,
                read_at          TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, notification_id)
            );
            CREATE INDEX IF NOT EXISTS idx_notification_reads_user
                ON notification_reads(user_id);

            -- 决策推派出站日志（ACTION_LOOP_DESIGN.md §2.5）
            -- (event_key, channel) 唯一：同事件同通道天然去重，重发靠 UPSERT 忽略。
            CREATE TABLE IF NOT EXISTS notify_log (
                id          SERIAL PRIMARY KEY,
                event_type  TEXT NOT NULL,
                event_key   TEXT NOT NULL,
                channel     TEXT NOT NULL,
                title       TEXT NOT NULL,
                body        TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'pending',
                attempts    INTEGER NOT NULL DEFAULT 0,
                last_error  TEXT,
                created_at  TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                sent_at     TIMESTAMPTZ,
                UNIQUE (event_key, channel)
            );
            CREATE INDEX IF NOT EXISTS idx_notify_log_status
                ON notify_log(status, created_at);

            -- 参与流水（ACTION_LOOP_DESIGN.md §3，F2）
            -- plan/task 两级：plan 是「我在参与这个项目」，task 是具体动作。
            -- user_id 来自 token 身份（get_current_user），不接受请求体自报。
            -- 刻意不设 SQL 级外键（全仓约定，见 opportunity 的同类测试）：
            -- 级联删除由路由层显式先删 task 再删 plan 保证。
            --
            CREATE TABLE IF NOT EXISTS participation_plans (
                id          SERIAL PRIMARY KEY,
                user_id     TEXT NOT NULL,
                project_id  TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'active',
                note        TEXT,
                created_at  TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_at  TIMESTAMPTZ,
                UNIQUE (user_id, project_id)
            );

            CREATE TABLE IF NOT EXISTS participation_tasks (
                id           SERIAL PRIMARY KEY,
                plan_id      INTEGER NOT NULL,
                ref          TEXT,
                title        TEXT NOT NULL,
                kind         TEXT NOT NULL DEFAULT 'other',
                status       TEXT NOT NULL DEFAULT 'todo',
                url          TEXT,
                due_at       TIMESTAMPTZ,
                note         TEXT,
                completed_at TIMESTAMPTZ,
                created_at   TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_participation_tasks_plan
                ON participation_tasks(plan_id, status);

            -- 收益台账（ACTION_LOOP_DESIGN.md §4，F3）
            -- 同 SQLite 侧口径：投入/产出分表，source 区分 live 与 backtest，
            -- 校准时分开统计。金额人工录入，不做链上取价。
            CREATE TABLE IF NOT EXISTS roi_entries (
                id          SERIAL PRIMARY KEY,
                user_id     TEXT NOT NULL,
                project_id  TEXT NOT NULL,
                kind        TEXT NOT NULL,
                amount_usd  DOUBLE PRECISION,
                hours       DOUBLE PRECISION,
                note        TEXT,
                recorded_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_roi_entries_user_project
                ON roi_entries(user_id, project_id);

            CREATE TABLE IF NOT EXISTS roi_outcomes (
                id          SERIAL PRIMARY KEY,
                user_id     TEXT NOT NULL,
                project_id  TEXT NOT NULL,
                event       TEXT NOT NULL,
                amount_usd  DOUBLE PRECISION,
                tokens      DOUBLE PRECISION,
                tx_hash     TEXT,
                source      TEXT NOT NULL DEFAULT 'manual',
                recorded_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_roi_outcomes_user_project
                ON roi_outcomes(user_id, project_id);

            -- 领取监控的自有地址（ACTION_LOOP_DESIGN.md §5，F4）
            -- 同 SQLite 侧口径：address 小写归一 + UNIQUE，active 为软开关。
            -- 这里用 BOOLEAN 而非 INTEGER —— PG 有原生布尔，读出来就是 True/False，
            -- 路由层不必再做 1/0 转换（SQLite 侧读出的是 int，转换在读取侧统一做）。
            CREATE TABLE IF NOT EXISTS watched_wallets (
                id         SERIAL PRIMARY KEY,
                address    TEXT NOT NULL UNIQUE,
                label      TEXT NOT NULL,
                chain      TEXT NOT NULL DEFAULT 'ethereum',
                active     BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_watched_wallets_active
                ON watched_wallets(active, address);

            -- CoinGecko 全量币表本地缓存（2026-10-08，发币核实）。同 SQLite 侧。
            CREATE TABLE IF NOT EXISTS token_registry (
                coin_id    TEXT PRIMARY KEY,
                symbol     TEXT NOT NULL,
                name       TEXT NOT NULL,
                name_key   TEXT NOT NULL,
                fetched_at TIMESTAMPTZ NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_token_registry_name_key
                ON token_registry(name_key);

            -- 权重校准变更日志（WEIGHT_CALIBRATION.md §7）
            CREATE TABLE IF NOT EXISTS weight_changelog (
                id              SERIAL PRIMARY KEY,
                from_version    TEXT,
                to_version      TEXT,
                weights_json    TEXT NOT NULL,
                sample_size     INTEGER,
                metrics_json    TEXT,
                triggered_by    TEXT,
                status          TEXT DEFAULT 'candidate',
                created_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            -- ── V2 新表（§5.4） ──────────────────────
            CREATE TABLE IF NOT EXISTS quarantine (
                id              SERIAL PRIMARY KEY,
                project_id      TEXT,
                raw_data        TEXT NOT NULL,
                failure_reason  TEXT NOT NULL,
                severity        TEXT DEFAULT 'warning',
                status          TEXT DEFAULT 'pending',
                resolved_at     TIMESTAMPTZ,
                created_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS project_history (
                id              SERIAL PRIMARY KEY,
                project_id      TEXT NOT NULL,
                run_id          TEXT NOT NULL,
                score           INTEGER,
                label           TEXT,
                stage           TEXT,
                weight_version  TEXT,
                snapshot        TEXT NOT NULL,
                created_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                id          SERIAL PRIMARY KEY,
                action      TEXT NOT NULL,
                "user"      TEXT NOT NULL,
                detail      TEXT,
                ip          TEXT,
                created_at  TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS llm_eval_changelog (
                id              SERIAL PRIMARY KEY,
                eval_date       TIMESTAMPTZ NOT NULL,
                sample_count    INTEGER NOT NULL,
                rule_accuracy   REAL NOT NULL,
                llm_accuracy    REAL NOT NULL,
                llm_cost_usd    REAL NOT NULL,
                decision        TEXT NOT NULL,
                detail          TEXT,
                created_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS metrics (
                id          SERIAL PRIMARY KEY,
                run_id      TEXT NOT NULL,
                metric_name TEXT NOT NULL,
                metric_value REAL NOT NULL,
                detail      TEXT,
                timestamp   TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            -- LLM 日花费账本（迁移 0004）。说明见 SQLite 分支的同名表注释。
            -- cost_nano_usd 用 BIGINT：纳美元整数，int64 上限约 9.2e9 美元。
            CREATE TABLE IF NOT EXISTS llm_spend_daily (
                spend_date        TEXT PRIMARY KEY,
                cost_nano_usd     BIGINT NOT NULL DEFAULT 0,
                calls             INTEGER NOT NULL DEFAULT 0,
                prompt_tokens     INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                updated_at        TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS narratives (
                sector      TEXT PRIMARY KEY,
                aliases     TEXT,
                base_heat   REAL,
                stage       TEXT,
                momentum    REAL,
                updated_at  TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS dedup_keys (
                id          SERIAL PRIMARY KEY,
                dedup_key   TEXT UNIQUE NOT NULL,
                project_id  TEXT NOT NULL,
                name_raw    TEXT NOT NULL,
                sector_raw  TEXT NOT NULL,
                -- 别名来源（manual / backfill / auto）。NULL = 改造前的历史行，不参与解析。
                source      TEXT,
                confidence  REAL,
                notes       TEXT,
                created_at  TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_at  TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS prompt_versions (
                id          SERIAL PRIMARY KEY,
                agent_name  TEXT NOT NULL,
                prompt_key  TEXT NOT NULL,
                version     TEXT NOT NULL,
                content     TEXT NOT NULL,
                is_default  INTEGER DEFAULT 0,
                created_by  TEXT NOT NULL,
                created_at  TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            -- 归档运行历史（见 SQLite 分支同名表的注释）
            CREATE TABLE IF NOT EXISTS archive_runs (
                id                      SERIAL PRIMARY KEY,
                started_at              TIMESTAMPTZ NOT NULL,
                finished_at             TIMESTAMPTZ NOT NULL,
                duration_ms             INTEGER DEFAULT 0,
                trigger                 TEXT NOT NULL,
                dry_run                 INTEGER DEFAULT 0,
                status                  TEXT NOT NULL,
                raw_archived            INTEGER DEFAULT 0,
                unprocessed_archived    INTEGER DEFAULT 0,
                signals_archived        INTEGER DEFAULT 0,
                logs_deleted            INTEGER DEFAULT 0,
                raw_archive_pruned      INTEGER DEFAULT 0,
                signals_archive_pruned  INTEGER DEFAULT 0,
                error_message           TEXT
            );

            -- V3 用户认证表（ADR-008 & ROADMAP §25.4）
            CREATE TABLE IF NOT EXISTS users (
                id              TEXT PRIMARY KEY,
                email           TEXT UNIQUE NOT NULL,
                password_hash   TEXT NOT NULL,
                display_name    TEXT,
                role            TEXT NOT NULL DEFAULT 'viewer',
                is_active       INTEGER DEFAULT 1,
                preferences     TEXT,
                last_login_at   TIMESTAMPTZ,
                created_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                updated_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id                  TEXT PRIMARY KEY,
                user_id             TEXT NOT NULL,
                refresh_token_hash  TEXT NOT NULL UNIQUE,
                ip                  TEXT,
                user_agent          TEXT,
                expires_at          TIMESTAMPTZ NOT NULL,
                revoked             INTEGER DEFAULT 0,
                created_at          TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS blacklisted_jti (
                jti             TEXT PRIMARY KEY,
                expires_at      TIMESTAMPTZ NOT NULL,
                created_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS api_keys (
                id              TEXT PRIMARY KEY,
                user_id         TEXT NOT NULL,
                name            TEXT NOT NULL,
                key_hash        TEXT NOT NULL UNIQUE,
                role            TEXT NOT NULL,
                last_used_at    TIMESTAMPTZ,
                expires_at      TIMESTAMPTZ,
                is_revoked      INTEGER DEFAULT 0,
                created_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            -- V3 多实例 HA 选主租约表（W12-03）
            CREATE TABLE IF NOT EXISTS leader_election (
                resource_id       TEXT PRIMARY KEY,
                leader_id         TEXT NOT NULL,
                lease_expires_at  TIMESTAMPTZ NOT NULL,
                acquired_at       TIMESTAMPTZ NOT NULL,
                version           INTEGER NOT NULL DEFAULT 1
            );
            CREATE INDEX IF NOT EXISTS idx_leader_election_expires ON leader_election(lease_expires_at);

            -- 收口运行时业务表（迁移 0016）：避免在 HTTP 请求期动态 CREATE TABLE
            CREATE TABLE IF NOT EXISTS harvest_records (
                id                TEXT PRIMARY KEY,
                project_name      TEXT NOT NULL,
                token_symbol      TEXT NOT NULL,
                amount_claimed    DOUBLE PRECISION NOT NULL,
                ath_price_usd     DOUBLE PRECISION NOT NULL,
                current_price_usd DOUBLE PRECISION NOT NULL,
                gas_spent_usd     DOUBLE PRECISION NOT NULL DEFAULT 0,
                claimed_at        TEXT,
                notes             TEXT,
                is_default        INTEGER NOT NULL DEFAULT 0,
                created_at        TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_harvest_records_claimed ON harvest_records(claimed_at DESC);

            CREATE TABLE IF NOT EXISTS faucet_claims (
                claim_id       TEXT PRIMARY KEY,
                user_id        TEXT NOT NULL,
                faucet_id      TEXT NOT NULL,
                claimed_at     TIMESTAMPTZ NOT NULL,
                cooldown_hours INTEGER DEFAULT 24
            );
            CREATE INDEX IF NOT EXISTS idx_faucet_claims_user ON faucet_claims(user_id, faucet_id);

            CREATE TABLE IF NOT EXISTS gas_alert_rules (
                rule_id        TEXT PRIMARY KEY,
                chain          TEXT NOT NULL,
                condition      TEXT NOT NULL,
                threshold_gwei DOUBLE PRECISION NOT NULL,
                label          TEXT NOT NULL,
                enabled        INTEGER NOT NULL DEFAULT 1,
                created_at     TIMESTAMPTZ
            );
            CREATE INDEX IF NOT EXISTS idx_gas_alert_rules_chain ON gas_alert_rules(chain, enabled);

            CREATE TABLE IF NOT EXISTS team_studio_operators (
                operator_id        TEXT PRIMARY KEY,
                name               TEXT NOT NULL,
                role               TEXT NOT NULL DEFAULT 'Operator',
                assigned_wallets   INTEGER NOT NULL DEFAULT 10,
                assigned_projects  TEXT NOT NULL DEFAULT '[]',
                today_completed_tx INTEGER NOT NULL DEFAULT 0,
                today_target_tx    INTEGER NOT NULL DEFAULT 0,
                completion_rate    DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                gas_spent_usd      DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                status             TEXT NOT NULL DEFAULT 'idle',
                ip_proxy_isolated  INTEGER,
                last_active        TEXT,
                updated_at         TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS team_studio_tasks (
                task_id             TEXT PRIMARY KEY,
                title               TEXT NOT NULL,
                project             TEXT NOT NULL,
                operator_id         TEXT NOT NULL,
                target_wallet_count INTEGER NOT NULL DEFAULT 1,
                status              TEXT NOT NULL DEFAULT 'pending',
                priority            TEXT NOT NULL DEFAULT 'medium',
                deadline            TEXT,
                created_at          BIGINT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_team_studio_tasks_operator ON team_studio_tasks(operator_id, status);

            -- 今日行动真实推荐留痕（迁移 0017）：只追加实际发出的推荐明细，
            -- 为同批真实推荐对账提供可核对分母；不影响既有推荐筛选或评分逻辑。
            CREATE TABLE IF NOT EXISTS action_queue_recommendations (
                id                SERIAL PRIMARY KEY,
                batch_id          TEXT NOT NULL,
                user_id           TEXT NOT NULL,
                project_id        TEXT NOT NULL,
                project_name      TEXT,
                task_id           TEXT NOT NULL,
                task_title        TEXT,
                category          TEXT,
                label             TEXT,
                stage             TEXT,
                project_score     DOUBLE PRECISION,
                rank_score        DOUBLE PRECISION,
                entry_url         TEXT,
                project_source    TEXT,
                evidence_snapshot TEXT,
                recommended_at    TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_aq_rec_time ON action_queue_recommendations(recommended_at);
            CREATE INDEX IF NOT EXISTS idx_aq_rec_user_project_task ON action_queue_recommendations(user_id, project_id, task_id, recommended_at);
            CREATE INDEX IF NOT EXISTS idx_aq_rec_batch ON action_queue_recommendations(batch_id);

            CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
            CREATE INDEX IF NOT EXISTS idx_users_role ON users(role);
            CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
            CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);
            CREATE INDEX IF NOT EXISTS idx_blacklisted_expires ON blacklisted_jti(expires_at);
            CREATE INDEX IF NOT EXISTS idx_api_keys_user ON api_keys(user_id);
            CREATE INDEX IF NOT EXISTS idx_api_keys_revoked ON api_keys(is_revoked);

            CREATE INDEX IF NOT EXISTS idx_projects_score ON projects(score);
            CREATE INDEX IF NOT EXISTS idx_projects_label ON projects(label);
            CREATE INDEX IF NOT EXISTS idx_projects_sector ON projects(sector);
            CREATE INDEX IF NOT EXISTS idx_projects_updated ON projects(updated_at);
            CREATE INDEX IF NOT EXISTS idx_logs_run ON logs(run_id);
            CREATE INDEX IF NOT EXISTS idx_logs_project ON logs(project_id);
            CREATE INDEX IF NOT EXISTS idx_data_sources_enabled ON data_sources(enabled);
            CREATE INDEX IF NOT EXISTS idx_data_sources_status ON data_sources(sync_status);
            CREATE INDEX IF NOT EXISTS idx_raw_projects_dedup ON raw_projects(dedup_key);
            CREATE INDEX IF NOT EXISTS idx_raw_projects_unprocessed ON raw_projects(processed) WHERE processed = 0;
            CREATE INDEX IF NOT EXISTS idx_raw_projects_source ON raw_projects(source_id);
            CREATE INDEX IF NOT EXISTS idx_raw_projects_discovered ON raw_projects(discovered_at DESC);
            CREATE INDEX IF NOT EXISTS idx_signals_project ON project_signals(project_id);
            CREATE INDEX IF NOT EXISTS idx_signals_dedup ON project_signals(dedup_key);
            CREATE INDEX IF NOT EXISTS idx_signals_type ON project_signals(signal_type, signal_source);
            CREATE INDEX IF NOT EXISTS idx_signals_captured ON project_signals(captured_at DESC);
            CREATE INDEX IF NOT EXISTS idx_collection_logs_source ON collection_logs(source_id);
            CREATE INDEX IF NOT EXISTS idx_collection_logs_started ON collection_logs(started_at DESC);
            CREATE INDEX IF NOT EXISTS idx_collection_logs_status ON collection_logs(status);
            CREATE INDEX IF NOT EXISTS idx_archive_dedup ON raw_projects_archive(dedup_key);
            CREATE INDEX IF NOT EXISTS idx_archive_discovered ON raw_projects_archive(discovered_at DESC);
            CREATE INDEX IF NOT EXISTS idx_archive_archived_at ON raw_projects_archive(archived_at);
            CREATE INDEX IF NOT EXISTS idx_signals_archive_project ON project_signals_archive(project_id);
            CREATE INDEX IF NOT EXISTS idx_signals_archive_captured ON project_signals_archive(captured_at DESC);
            CREATE INDEX IF NOT EXISTS idx_signals_archive_archived_at ON project_signals_archive(archived_at);
            CREATE INDEX IF NOT EXISTS idx_archive_runs_started ON archive_runs(started_at DESC);
            CREATE INDEX IF NOT EXISTS idx_feedback_project ON feedback(project_id);
            CREATE INDEX IF NOT EXISTS idx_feedback_outcome ON feedback(outcome) WHERE outcome IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_events_project ON events(project_id);
            CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
            CREATE INDEX IF NOT EXISTS idx_events_timestamp ON events(timestamp DESC);
            CREATE INDEX IF NOT EXISTS idx_interactions_project ON interactions(project_id);
            CREATE INDEX IF NOT EXISTS idx_interactions_status ON interactions(status);
            CREATE INDEX IF NOT EXISTS idx_interactions_started ON interactions(started_at);
            CREATE INDEX IF NOT EXISTS idx_opportunity_evidence_project ON opportunity_evidence(project_id, observed_at DESC);
            CREATE INDEX IF NOT EXISTS idx_opportunity_evidence_factor ON opportunity_evidence(project_id, factor_key, verification_status);
            CREATE INDEX IF NOT EXISTS idx_opportunity_assessment_latest ON opportunity_assessments(project_id, profile_version, scored_at DESC);
            CREATE INDEX IF NOT EXISTS idx_opportunity_assessment_label ON opportunity_assessments(public_label, expires_at);
            CREATE INDEX IF NOT EXISTS idx_opportunity_economic_snapshots_run_source ON opportunity_economic_snapshots(run_id, source_id);
            CREATE INDEX IF NOT EXISTS idx_opportunity_economic_snapshots_identity ON opportunity_economic_snapshots(source_id, dedup_key);
            CREATE INDEX IF NOT EXISTS idx_opportunity_economic_snapshots_collected ON opportunity_economic_snapshots(collected_at DESC);
            CREATE INDEX IF NOT EXISTS idx_watchlist_project ON watchlist(project_id);
            CREATE INDEX IF NOT EXISTS idx_watchlist_user ON watchlist(user_id);
            CREATE INDEX IF NOT EXISTS idx_weight_changelog_created ON weight_changelog(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_feedback_signal ON feedback(signal);
            CREATE INDEX IF NOT EXISTS idx_feedback_created ON feedback(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_quarantine_status ON quarantine(status);
            CREATE INDEX IF NOT EXISTS idx_quarantine_reason ON quarantine(failure_reason);
            CREATE INDEX IF NOT EXISTS idx_quarantine_created ON quarantine(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_project_history_project ON project_history(project_id);
            CREATE INDEX IF NOT EXISTS idx_project_history_run ON project_history(run_id);
            CREATE INDEX IF NOT EXISTS idx_project_history_created ON project_history(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_logs(action);
            CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_logs("user");
            CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_llm_eval_date ON llm_eval_changelog(eval_date DESC);
            CREATE INDEX IF NOT EXISTS idx_metrics_run_id ON metrics(run_id);
            CREATE INDEX IF NOT EXISTS idx_metrics_name ON metrics(metric_name);
            CREATE INDEX IF NOT EXISTS idx_metrics_timestamp ON metrics(timestamp DESC);
            CREATE INDEX IF NOT EXISTS idx_narratives_stage ON narratives(stage);
            CREATE INDEX IF NOT EXISTS idx_dedup_key ON dedup_keys(dedup_key);
            CREATE INDEX IF NOT EXISTS idx_dedup_project ON dedup_keys(project_id);
            CREATE INDEX IF NOT EXISTS idx_prompt_agent ON prompt_versions(agent_name);
            CREATE INDEX IF NOT EXISTS idx_prompt_version ON prompt_versions(agent_name, version);
    """


def _as_db_connection(conn: Any) -> tuple[DbConnection, bool]:
    """Normalize optional conn to DbConnection. Returns (conn, owns_lifecycle).

    薄包装：所有权判定统一走 ``connection_scope`` 同源约定 —— None 即 own
    （新建并自管生命周期），注入即 borrow（调用方负责关闭，本 helper 永不 close）。
    """
    if conn is None:
        return get_connection(), True
    if isinstance(conn, DbConnection):
        return conn, False
    # Legacy: raw sqlite3.Connection from tests
    if isinstance(conn, sqlite3.Connection):
        if conn.row_factory is None:
            conn.row_factory = sqlite3.Row
        return DbConnection(conn, kind="sqlite"), False
    raise TypeError(f"Unsupported connection type: {type(conn)}")


# project_signals.signal_data 里承载稳定外部 ID 的键（写入与回填共用）。
# 带 ID 的信号参与幂等去重；无 ID 的信号（如 discord 作者级）不参与。
_SIGNAL_EXTERNAL_ID_KEYS = ("tweet_id", "post_id", "message_id")


def _backfill_project_signal_external_ids(db: Any) -> None:
    """从存量行 signal_data 回填 external_id（SQLite json_extract / PG json 提取）。"""
    for key in _SIGNAL_EXTERNAL_ID_KEYS:
        expr = f"signal_data::json->>'{key}'" if db.kind == "postgres" else f"json_extract(signal_data, '$.{key}')"
        # 表达式为内部常量拼接，无用户输入
        db.execute(
            f"UPDATE project_signals SET external_id = {expr} "  # noqa: S608
            f"WHERE external_id IS NULL AND {expr} IS NOT NULL"
        )


def _dedupe_project_signals(db: Any) -> int:
    """同 identity（dedup_key+type+source+external_id）的存量重复保留最新一条。

    唯一索引 ux_project_signals_identity 的前置步骤。captured_at 是双格式
    TEXT（datetime('now') 空格 vs isoformat T），字典序排序对混合格式不可靠 ——
    这里取近似"最新"即可，正确性只要求每组恰好剩一行。
    """
    dup = db.execute(
        """
        SELECT 1 FROM project_signals
        WHERE external_id IS NOT NULL
        GROUP BY dedup_key, signal_type, signal_source, external_id
        HAVING COUNT(*) > 1
        LIMIT 1
        """
    ).fetchone()
    if not dup:
        return 0

    rows = db.execute(
        """
        SELECT signal_id, dedup_key, signal_type, signal_source, external_id, captured_at
        FROM project_signals
        WHERE external_id IS NOT NULL
        ORDER BY captured_at DESC
        """
    ).fetchall()
    keep: dict[tuple[str, str, str, str], bool] = {}
    drop: list[str] = []
    for row in rows:
        rec = dict_from_row(row)
        key = (
            str(rec["dedup_key"]),
            str(rec["signal_type"]),
            str(rec["signal_source"]),
            str(rec["external_id"]),
        )
        if key not in keep:
            keep[key] = True
        else:
            drop.append(str(rec["signal_id"]))
    for sid in drop:
        db.execute("DELETE FROM project_signals WHERE signal_id = ?", (sid,))
    return len(drop)


def _dedupe_raw_projects(db: Any) -> int:
    """清掉 raw_projects 里 (source_id, dedup_key) 重复的存量行，返回删除数。

    唯一索引（ux_raw_projects_source_dedup）的前置步骤：CREATE UNIQUE INDEX
    遇到存量重复行会直接失败，所以必须先清重。保留规则：

    - 优先保留 processed=1 的行 —— 出队状态不能丢，否则重复采集的历史会让
      已分析的项目重新回到分析队列；
    - 同状态保留最早写入的一行（SQLite 用 rowid=插入序；PG 用 discovered_at
      首见时间近似 —— raw_id 是随机 uuid，没有时序语义）。

    带上唯一索引后，重复行不可能再产生，本函数在干净库上是一次廉价空扫。
    """
    if db.kind == "postgres":
        rows = db.execute(
            """
            SELECT raw_id AS rid, source_id, dedup_key, processed
            FROM raw_projects
            ORDER BY discovered_at ASC
            """
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT raw_id AS rid, source_id, dedup_key, processed FROM raw_projects ORDER BY rowid"
        ).fetchall()

    keep: dict[tuple[str, str], str] = {}
    kept_processed: dict[tuple[str, str], int] = {}
    drop: list[str] = []
    for row in rows:
        rec = dict_from_row(row)
        key = (str(rec["source_id"]), str(rec["dedup_key"]))
        if key not in keep:
            keep[key] = str(rec["rid"])
            kept_processed[key] = int(rec["processed"] or 0)
            continue
        if int(rec["processed"] or 0) == 1 and kept_processed[key] != 1:
            # 当前这组还保留着未处理行，而来的是已处理行 —— 换它当代表
            drop.append(keep[key])
            keep[key] = str(rec["rid"])
            kept_processed[key] = 1
        else:
            drop.append(str(rec["rid"]))

    for rid in drop:
        db.execute("DELETE FROM raw_projects WHERE raw_id = ?", (rid,))
    return len(drop)


def init_db(conn: Any = None) -> None:
    """Idempotent schema init for SQLite or PostgreSQL."""
    db, should_close = _as_db_connection(conn)

    try:
        if db.kind == "postgres":
            db.execute(
                "SELECT pg_advisory_xact_lock(?)",
                (POSTGRES_INIT_ADVISORY_LOCK_ID,),
            )
        ddl = _postgres_ddl() if db.kind == "postgres" else _sqlite_ddl()
        db.executescript(ddl)

        _add_column_if_not_exists(db, "projects", "discovery_source", "TEXT DEFAULT 'manual'")
        _add_column_if_not_exists(db, "projects", "discovered_at", "TIMESTAMP")
        _add_column_if_not_exists(db, "projects", "auto_discovered", "INTEGER DEFAULT 0")
        _add_column_if_not_exists(db, "projects", "signal_count", "INTEGER DEFAULT 0")
        # 子分快照（WEIGHT_CALIBRATION §4.3 步骤 1：离线重加权需要"固定 Agent 子分"）。
        # 不复用 raw_signals：那一列存的是采集到的**输入**信号（scripts/seed.py 与
        # raw_signals_hash 均按此语义写入），子分是**输出**，两者形状不兼容。
        _add_column_if_not_exists(db, "projects", "sub_scores", "TEXT")
        # 资格门否决原因（ADR-015）。CREATE TABLE IF NOT EXISTS 不会给既有库补列，
        # 漏登记这行会让所有已存在的开发/生产库在 save 时报
        # "table projects has no column named veto"（评分成功但落库失败 → run 变 failed）。
        _add_column_if_not_exists(db, "projects", "veto", "TEXT")
        # 默认列表隐藏（2026-10-08，launch_review）：非空 = 系统判定不该出现在
        # 默认列表里的原因。只隐藏不删除 —— 历史、反馈、参与计划都还挂在这一行上；
        # 判定条件消失（出现积分 / 任务入口）时由同一 job 清回 NULL。save() 的
        # UPSERT 不列这两列，重新评分不会顺手清掉。
        _add_column_if_not_exists(db, "projects", "hidden_reason", "TEXT")
        _add_column_if_not_exists(db, "projects", "hidden_at", "TIMESTAMPTZ" if db.kind == "postgres" else "TIMESTAMP")
        # 用户手动恢复显示的时间：非空即「用户说要看」，launch_review 不再自动隐藏它。
        _add_column_if_not_exists(
            db, "projects", "unhidden_by_user_at", "TIMESTAMPTZ" if db.kind == "postgres" else "TIMESTAMP"
        )
        _add_column_if_not_exists(db, "raw_projects", "quarantined", "INTEGER DEFAULT 0")
        _add_column_if_not_exists(db, "raw_projects", "quarantine_reason", "TEXT")
        # 项目身份别名（app/identity.py）：dedup_keys 从"未使用的映射表"升级为别名表。
        # CREATE TABLE IF NOT EXISTS 不会给存量库补列，必须逐列登记。
        _add_column_if_not_exists(db, "dedup_keys", "source", "TEXT")
        _add_column_if_not_exists(db, "dedup_keys", "confidence", "REAL")
        _add_column_if_not_exists(db, "dedup_keys", "notes", "TEXT")
        _add_column_if_not_exists(
            db,
            "dedup_keys",
            "updated_at",
            "TIMESTAMPTZ" if db.kind == "postgres" else "TIMESTAMP",
        )

        interaction_columns = {
            "wallet_cohort_id": "TEXT",
            "wallet_count": "INTEGER DEFAULT 1",
            "actual_hard_cost_usd": ("DOUBLE PRECISION" if db.kind == "postgres" else "REAL"),
            "actual_time_minutes": "INTEGER",
            "eligibility_result": "TEXT",
            "survival_result": "TEXT",
            "disqualification_reason": "TEXT",
            "reward_received_usd": ("DOUBLE PRECISION" if db.kind == "postgres" else "REAL"),
            "claim_cost_usd": ("DOUBLE PRECISION" if db.kind == "postgres" else "REAL"),
            "opportunity_assessment_id": "TEXT",
            "opportunity_model_version": "TEXT",
            "opportunity_profile_version": "TEXT",
            "outcome_observed_at": ("TIMESTAMPTZ" if db.kind == "postgres" else "TIMESTAMP"),
        }
        for column, definition in interaction_columns.items():
            _add_column_if_not_exists(db, "interactions", column, definition)
        _add_column_if_not_exists(db, "opportunity_evidence", "supersedes_evidence_id", "TEXT")

        # ── raw_projects 唯一约束（2026-11-13）──────────────────────
        # 此前去重幂等只靠"先 SELECT 后 INSERT"：定时采集（不 claim_run）与
        # 手动触发可在同一源上并发，各自用独立连接持久化，同一 dedup_key 会
        # 插重。先清存量重复，再建唯一索引 —— 把这类竞态从"数据失真"降级为
        # "被数据库拒绝/合并"（写入路径配 ON CONFLICT，见 collectors/persistence.py）。
        _dedupe_raw_projects(db)
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_raw_projects_source_dedup ON raw_projects(source_id, dedup_key)"
        )

        # ── project_signals 幂等键（2026-11-13）────────────────────
        # 同一条推文/帖子每轮采集都会重新落一行信号，heat_signals 的 COUNT(*)
        # 在 lookback 窗口内被灌水、captured_at 每轮刷新让旧内容永远"新鲜"。
        # 带 external_id 的信号按 identity 去重；无 external_id 的行不受唯一
        # 索引约束（唯一索引把 NULL 视为互异），行为不变。
        _add_column_if_not_exists(db, "project_signals", "external_id", "TEXT")
        _backfill_project_signal_external_ids(db)
        _dedupe_project_signals(db)
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_project_signals_identity "
            "ON project_signals(dedup_key, signal_type, signal_source, external_id)"
        )

        db.executescript("""
            CREATE INDEX IF NOT EXISTS idx_projects_auto_discovered ON projects(auto_discovered);
            CREATE INDEX IF NOT EXISTS idx_projects_discovery_source ON projects(discovery_source);
            CREATE INDEX IF NOT EXISTS idx_projects_discovered_at ON projects(discovered_at DESC);
            CREATE INDEX IF NOT EXISTS idx_raw_quarantined ON raw_projects(quarantined);
            CREATE INDEX IF NOT EXISTS idx_dedup_source ON dedup_keys(source);
        """)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        if should_close:
            db.close()


def dict_from_row(row: Any) -> dict[str, Any]:
    """Convert a DB row to a plain dict."""
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    return dict(row)


def scalar(row: Any, default: Any = 0) -> Any:
    """Read first column from a fetchone() result (sqlite Row or dict)."""
    if row is None:
        return default
    if isinstance(row, dict):
        return next(iter(row.values()), default)
    try:
        return row[0]
    except Exception:
        return default


def insert_returning_id(conn: Any, sql: str, params: Iterable[Any], *, id_column: str = "id") -> Any:
    """Execute an INSERT and return the new row's id on both SQLite and Postgres.

    psycopg3 dropped ``cursor.lastrowid``; use ``RETURNING`` where available and
    fall back to ``last_insert_rowid()`` on ancient SQLite runtimes.
    """
    kind = getattr(conn, "kind", "sqlite")
    supports_returning = kind == "postgres" or sqlite3.sqlite_version_info >= (3, 35, 0)
    if supports_returning:
        cursor = conn.execute(sql.rstrip().rstrip(";") + f" RETURNING {id_column}", tuple(params))
        return scalar(cursor.fetchone(), None)
    cursor = conn.execute(sql, tuple(params))
    if kind == "postgres":  # pragma: no cover - PG always supports RETURNING
        return None
    return scalar(conn.execute("SELECT last_insert_rowid()").fetchone(), None)
