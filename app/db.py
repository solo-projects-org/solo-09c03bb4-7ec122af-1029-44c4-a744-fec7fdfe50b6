"""SQLite connection management and schema definition.

Concurrency model
------------------
* WAL journal + a single-writer connection guarded by a process-wide lock.
* Readers never block the writer: a recalculation (``publish``) runs in one
  transaction and simply flips the ``current_version_id`` pointer when it
  commits.  Queries arriving during the recalculation keep reading the
  previously published version until the new one is committed atomically.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

_SCHEMA = """
PRAGMA journal_mode=WAL;

-- 封装产线（演示环境固定两条）
CREATE TABLE IF NOT EXISTS lines (
    code        TEXT PRIMARY KEY,
    name        TEXT NOT NULL
);

-- 型号主数据（由报送数据自动登记）
CREATE TABLE IF NOT EXISTS models (
    model       TEXT PRIMARY KEY
);

-- 原始检验报数：产线 x 月份 x 型号 唯一，可批量更正（upsert）
CREATE TABLE IF NOT EXISTS reports (
    line_code   TEXT NOT NULL REFERENCES lines(code),
    month       TEXT NOT NULL,                 -- 'YYYY-MM'
    model       TEXT NOT NULL REFERENCES models(model),
    inspected   INTEGER NOT NULL CHECK (inspected >= 0),
    qualified   INTEGER NOT NULL CHECK (qualified >= 0),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (line_code, month, model)
);

-- 基准月配置：当前只有一行，单行即“当前基准”
CREATE TABLE IF NOT EXISTS baseline (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    month       TEXT NOT NULL
);

-- 发布版本：每次重算/更正发布生成一个不可变版本
CREATE TABLE IF NOT EXISTS result_versions (
    version_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    baseline_month TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    note        TEXT NOT NULL DEFAULT '',
    is_current  INTEGER NOT NULL DEFAULT 1
);

-- 当前生效版本指针；为 NULL 表示尚未发布任何结果
CREATE TABLE IF NOT EXISTS current_version (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    version_id  INTEGER NOT NULL REFERENCES result_versions(version_id)
);

-- 月份级结果（一个月份在一个版本内一行；两线共用同一组权重）
CREATE TABLE IF NOT EXISTS monthly_results (
    version_id  INTEGER NOT NULL REFERENCES result_versions(version_id),
    month       TEXT NOT NULL,
    -- 入选型号覆盖的基准权重比例（两线相同）；无入选型号时为 0
    coverage    REAL NOT NULL,
    -- 全部基准权重之和（恒大于 0 时系统才正常）
    baseline_total INTEGER NOT NULL,
    -- 入选型号的基准权重之和
    covered_weight  INTEGER NOT NULL,
    comparable  INTEGER NOT NULL,             -- 0 => 零覆盖，无法比较
    PRIMARY KEY (version_id, month)
);

-- 产线级结果
CREATE TABLE IF NOT EXISTS line_results (
    version_id  INTEGER NOT NULL REFERENCES result_versions(version_id),
    month       TEXT NOT NULL,
    line_code   TEXT NOT NULL REFERENCES lines(code),
    weighted_yield REAL,                      -- 无法比较时为 NULL
    PRIMARY KEY (version_id, month, line_code)
);

-- 供下一版增量重算复用的月度充分统计量（每个版本随结果一起写入）。
-- sum_wa / sum_wb = Σ_{入选型号} 基准权重 × 该线型号良率，
-- 线加权良率 = sum_w? / covered_weight；更正少量型号时只需
-- 扣除/加上涉及型号的贡献，无需逐项累加其余型号。
CREATE TABLE IF NOT EXISTS month_stats (
    version_id      INTEGER NOT NULL REFERENCES result_versions(version_id),
    month           TEXT NOT NULL,
    baseline_total  INTEGER NOT NULL,
    covered_weight  INTEGER NOT NULL,
    sum_wa          REAL NOT NULL,
    sum_wb          REAL NOT NULL,
    PRIMARY KEY (version_id, month)
);

-- 入选/排除型号明细（可解释权重与覆盖情况）
CREATE TABLE IF NOT EXISTS result_model_details (
    version_id      INTEGER NOT NULL REFERENCES result_versions(version_id),
    month           TEXT NOT NULL,
    model           TEXT NOT NULL,
    baseline_weight INTEGER NOT NULL,        -- 两线基准月合计检验数
    included        INTEGER NOT NULL,        -- 1=入选 0=排除（附原因）
    exclude_reason  TEXT NOT NULL DEFAULT '',
    norm_weight     REAL NOT NULL DEFAULT 0, -- 入选型号间归一化权重
    line_code       TEXT NOT NULL REFERENCES lines(code),
    inspected       INTEGER,                 -- 当月该线检验数（无报送为 NULL）
    qualified       INTEGER,
    model_yield     REAL,
    PRIMARY KEY (version_id, month, model, line_code)
);

CREATE INDEX IF NOT EXISTS idx_reports_month ON reports(month);
CREATE INDEX IF NOT EXISTS idx_reports_month_model ON reports(month, model);
CREATE INDEX IF NOT EXISTS idx_details_version ON result_model_details(version_id);
CREATE INDEX IF NOT EXISTS idx_details_version_model ON result_model_details(version_id, month, model);
"""

# 兼容旧库：schema 升级（CREATE TABLE IF NOT EXISTS 不会补列/补表）。
# 旧库首次启动时补建增量重算所需的统计量表与索引；可重复执行。
_MIGRATION_SCRIPTS = (
    """
    CREATE TABLE IF NOT EXISTS month_stats (
        version_id      INTEGER NOT NULL REFERENCES result_versions(version_id),
        month           TEXT NOT NULL,
        baseline_total  INTEGER NOT NULL,
        covered_weight  INTEGER NOT NULL,
        sum_wa          REAL NOT NULL,
        sum_wb          REAL NOT NULL,
        PRIMARY KEY (version_id, month)
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_reports_month_model ON reports(month, model);",
    "CREATE INDEX IF NOT EXISTS idx_details_version_model"
    " ON result_model_details(version_id, month, model);",
)

_write_lock = threading.RLock()


def get_db_path() -> Path:
    return Path(os.environ.get("YIELD_DB_PATH", str(Path.cwd() / "data" / "yields.db")))


def connect(db_path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path is not None else get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db(db_path: str | os.PathLike[str] | None = None) -> None:
    with _write_lock:
        conn = connect(db_path)
        try:
            conn.executescript(_SCHEMA)
            # 旧库首次启动：补建增量重算所需的表/索引（幂等）
            conn.executescript("\n".join(_MIGRATION_SCRIPTS))
            conn.execute(
                "INSERT OR IGNORE INTO lines(code, name) VALUES "
                "('A', '一号封装产线'), ('B', '二号封装产线')"
            )
        finally:
            conn.close()


@contextmanager
def write_transaction(conn: sqlite3.Connection):
    """Serialize all writes process-wide and wrap them in one transaction.

    On exception the transaction is rolled back: corrections and the newly
    computed results either all take effect together or none of them do.
    """
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise