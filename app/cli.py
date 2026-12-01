"""Command-line entry points: schema init, demo seeding, manual publish."""

from __future__ import annotations

import json
import sys

from . import services
from .db import connect, get_db_path, init_db
from .services import ValidationError

BASELINE_MONTH = "2026-01"

# 演示数据：
# - 基准月 2026-01：两线各型号检验数之和即权重
# - 2026-02：两线共同型号只有 M3（部分覆盖）
# - 2026-03：共同型号 M2/M3（覆盖率不同，可演示权重传播）
# - 2026-04：两线型号完全不相交（零覆盖，无法比较）
SEED_RECORDS = [
    # 基准月 2026-01
    {"line_code": "A", "month": "2026-01", "model": "M1", "inspected": 200, "qualified": 190},
    {"line_code": "A", "month": "2026-01", "model": "M2", "inspected": 120, "qualified": 114},
    {"line_code": "A", "month": "2026-01", "model": "M3", "inspected": 150, "qualified": 138},
    {"line_code": "B", "month": "2026-01", "model": "M2", "inspected": 80, "qualified": 72},
    {"line_code": "B", "month": "2026-01", "model": "M3", "inspected": 180, "qualified": 171},
    {"line_code": "B", "month": "2026-01", "model": "M4", "inspected": 100, "qualified": 95},
    {"line_code": "B", "month": "2026-01", "model": "M5", "inspected": 90, "qualified": 81},
    # 2026-02：共同型号只有 M3
    {"line_code": "A", "month": "2026-02", "model": "M1", "inspected": 110, "qualified": 104},
    {"line_code": "A", "month": "2026-02", "model": "M3", "inspected": 90, "qualified": 81},
    {"line_code": "B", "month": "2026-02", "model": "M3", "inspected": 130, "qualified": 122},
    {"line_code": "B", "month": "2026-02", "model": "M4", "inspected": 70, "qualified": 66},
    # 2026-03：共同型号 M2、M3
    {"line_code": "A", "month": "2026-03", "model": "M2", "inspected": 60, "qualified": 57},
    {"line_code": "A", "month": "2026-03", "model": "M3", "inspected": 100, "qualified": 88},
    {"line_code": "B", "month": "2026-03", "model": "M2", "inspected": 50, "qualified": 46},
    {"line_code": "B", "month": "2026-03", "model": "M3", "inspected": 140, "qualified": 133},
    # 2026-04：两线型号不相交 -> 零覆盖
    {"line_code": "A", "month": "2026-04", "model": "M1", "inspected": 80, "qualified": 76},
    {"line_code": "A", "month": "2026-04", "model": "M2", "inspected": 60, "qualified": 56},
    {"line_code": "B", "month": "2026-04", "model": "M4", "inspected": 40, "qualified": 38},
    {"line_code": "B", "month": "2026-04", "model": "M5", "inspected": 50, "qualified": 44},
]


def cmd_init_db() -> None:
    init_db()
    print(f"database initialised at {get_db_path()}")


def cmd_seed_demo() -> None:
    conn = connect()
    try:
        if services.current_version_id(conn) is not None:
            print("database already contains a published version; seed skipped")
            return
        if services.list_raw_reports(conn):
            print("database already contains reports; seed skipped")
            return
        vid = services.publish(
            conn, SEED_RECORDS,
            baseline_month=BASELINE_MONTH,
            note="演示数据初始发布（基准月 2026-01）",
        )
        print(f"demo data seeded and published as version v{vid}")
    finally:
        conn.close()


def cmd_publish(json_path: str, baseline_month: str | None, note: str) -> None:
    with open(json_path, encoding="utf-8") as fh:
        records = json.load(fh)
    conn = connect()
    try:
        vid = services.publish(conn, records, baseline_month=baseline_month, note=note)
        print(f"published version v{vid} ({len(records)} records)")
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 1
    cmd = argv[0]
    try:
        if cmd == "init-db":
            cmd_init_db()
        elif cmd == "seed-demo":
            cmd_seed_demo()
        elif cmd == "publish":
            import argparse
            parser = argparse.ArgumentParser(prog="python -m app.cli publish")
            parser.add_argument("json_path")
            parser.add_argument("--baseline-month", default=None)
            parser.add_argument("--note", default="CLI 发布")
            args = parser.parse_args(argv[1:])
            cmd_publish(args.json_path, args.baseline_month, args.note)
        else:
            print(f"unknown command: {cmd}")
            return 1
    except (ValidationError, FileNotFoundError, json.JSONDecodeError) as exc:
        # 校验/输入错误：事务已回滚，以非零码退出，不打印堆栈
        print(f"发布失败，已回滚，沿用原数据和结果: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
