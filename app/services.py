"""Domain logic: validation, weighted-yield calculation and atomic publishing.

业务规则
========
1. 基准月权重：型号 m 的权重 = 基准月两条产线该型号检验数之和
   ``w_m = inspected_A(m) + inspected_B(m)``。
2. 比较某月 t 时，仅保留满足以下条件的型号：
   a. 基准权重 ``w_m > 0``；
   b. 当月两条产线都有该型号的检验（报送存在且检验数 > 0）。
3. 两线对入选型号使用同一组归一化权重：
   ``p_m = w_m / Σ_included w_j``，
   加权良率 ``yield_line = Σ p_m × qualified_line,m / inspected_line,m``。
4. 覆盖率 = 入选型号基准权重之和 / 全部基准权重之和；零覆盖 => 无法比较。
5. 每次“发布”在一个事务内完成：批量更正报数（upsert）+ 重算 +
   版本指针切换 + 供下次重算复用的月度统计量，任一步失败则整体回滚，
   沿用原数据与原结果。
6. 基准月报数更正后重新发布，所有已发布月份都会按新权重重算；
   重算提交前，查询仍读到上一版结果。

增量重算（小批更正提速）
========================
当满足以下条件时，发布走增量路径：
* 基准月未变更；
* 整批记录都落在基准月，且都是该月**已有**报数（按 产线+月份+型号 命中）。

增量路径只查询“涉及型号”的源报数，并复用上一版的月度充分统计量
``sum_w{line} = Σ_included w_m × y_line,m`` 与 ``covered_weight``：
对涉及型号先扣除旧贡献、再加入新贡献，无需逐项累加其余型号。
``baseline_total`` 由上一版总量加上涉及型号权重变化量得到；即使某月没有
涉及型号的报数，其覆盖率分母也随新基准权重总量更新。
两个入口产出的结果与全量公式一致（浮点误差 ≤ 1e-12）。
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any, Iterable, Mapping, Sequence

from .db import write_transaction

MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
LINE_CODES = ("A", "B")


class ValidationError(ValueError):
    """输入数据不合法；调用方映射为 HTTP 400。"""


# ---------------------------------------------------------------------------
# 输入校验
# ---------------------------------------------------------------------------

def _as_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        # 允许数字字符串（表单场景）
        if isinstance(value, str) and re.fullmatch(r"\d+", value.strip()):
            return int(value.strip())
        raise ValidationError(f"字段 {field} 必须是非负整数，收到: {value!r}")
    return value


def validate_records(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """校验一批报送记录，返回规范化后的列表。"""
    clean: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for idx, raw in enumerate(records):
        prefix = f"第 {idx + 1} 条记录"
        missing = [k for k in ("line_code", "month", "model", "inspected", "qualified") if k not in raw]
        if missing:
            raise ValidationError(f"{prefix} 缺少字段: {', '.join(missing)}")

        line_code = str(raw["line_code"]).strip()
        if line_code not in LINE_CODES:
            raise ValidationError(f"{prefix} 产线编号非法: {line_code!r}（仅支持 A / B）")

        month = str(raw["month"]).strip()
        if not MONTH_RE.fullmatch(month):
            raise ValidationError(f"{prefix} 月份格式应为 YYYY-MM: {month!r}")

        model = str(raw["model"]).strip()
        if not model:
            raise ValidationError(f"{prefix} 型号不能为空")

        inspected = _as_int(raw["inspected"], "inspected")
        qualified = _as_int(raw["qualified"], "qualified")
        if inspected < 0 or qualified < 0:
            raise ValidationError(f"{prefix} 检验数/合格数不能为负")
        if qualified > inspected:
            raise ValidationError(
                f"{prefix} 合格数({qualified})不能大于检验数({inspected})："
                f"{line_code} {month} {model}"
            )

        key = (line_code, month, model)
        if key in seen:
            raise ValidationError(f"{prefix} 与批次内另一条记录重复: {key}")
        seen.add(key)
        clean.append(
            {"line_code": line_code, "month": month, "model": model,
             "inspected": inspected, "qualified": qualified}
        )
    return clean


# ---------------------------------------------------------------------------
# 报数写入（仅在发布事务内调用）
# ---------------------------------------------------------------------------

def upsert_reports(conn: sqlite3.Connection, records: list[dict[str, Any]]) -> int:
    for rec in records:
        conn.execute("INSERT OR IGNORE INTO models(model) VALUES (?)", (rec["model"],))
        conn.execute(
            """
            INSERT INTO reports(line_code, month, model, inspected, qualified, updated_at)
            VALUES (:line_code, :month, :model, :inspected, :qualified, datetime('now'))
            ON CONFLICT(line_code, month, model) DO UPDATE SET
                inspected  = excluded.inspected,
                qualified  = excluded.qualified,
                updated_at = datetime('now')
            """,
            rec,
        )
    return len(records)


# ---------------------------------------------------------------------------
# 基准月
# ---------------------------------------------------------------------------

def get_baseline_month(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT month FROM baseline WHERE id = 1").fetchone()
    return row["month"] if row else None


def _set_baseline_month(conn: sqlite3.Connection, month: str) -> None:
    if not MONTH_RE.fullmatch(month):
        raise ValidationError(f"基准月份格式应为 YYYY-MM: {month!r}")
    conn.execute(
        "INSERT INTO baseline(id, month) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET month = excluded.month",
        (month,),
    )


# ---------------------------------------------------------------------------
# 加权良率计算（纯读操作，在发布事务内执行）
# ---------------------------------------------------------------------------

def _baseline_weights(conn: sqlite3.Connection, baseline_month: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT model, SUM(inspected) AS w FROM reports WHERE month = ? GROUP BY model",
        (baseline_month,),
    ).fetchall()
    return {r["model"]: r["w"] for r in rows}


def _month_rows(conn: sqlite3.Connection, month: str) -> dict[tuple[str, str], sqlite3.Row]:
    rows = conn.execute(
        "SELECT line_code, model, inspected, qualified FROM reports WHERE month = ?",
        (month,),
    ).fetchall()
    return {(r["line_code"], r["model"]): r for r in rows}


def _evaluate_model(
    weight: int,
    row_a: Mapping[str, Any] | None,
    row_b: Mapping[str, Any] | None,
) -> tuple[bool, str]:
    """判定型号是否入选，返回 (included, exclude_reason)。

    全量与增量路径共用同一判定，保证排除原因与入选口径完全一致。
    """
    if weight <= 0:
        return False, "基准月两线合计检验数为零（权重为 0），按规则排除"
    if row_a is None or row_b is None:
        missing = [c for c, r in (("A", row_a), ("B", row_b)) if r is None]
        return False, f"当月产线 {'/'.join(missing)} 无该型号报送，两线未同时有检验"
    if row_a["inspected"] <= 0 or row_b["inspected"] <= 0:
        return False, "当月某条产线该型号检验数为 0，无法计算良率"
    return True, ""


def _line_yield(row: Mapping[str, Any]) -> float:
    return row["qualified"] / row["inspected"]


def compute_all(conn: sqlite3.Connection, baseline_month: str) -> dict[str, dict[str, Any]]:
    """对报数中出现的每个月份（含基准月）计算一版完整结果。"""
    weights = _baseline_weights(conn, baseline_month)
    baseline_total = sum(weights.values())

    months = [r["month"] for r in conn.execute(
        "SELECT DISTINCT month FROM reports ORDER BY month"
    ).fetchall()]

    results: dict[str, dict[str, Any]] = {}
    for month in months:
        month_data = _month_rows(conn, month)
        month_models = {m for (_line, m) in month_data.keys()}
        all_models = sorted(set(weights) | month_models)

        included: list[str] = []
        details: list[dict[str, Any]] = []

        for model in all_models:
            w = weights.get(model, 0)
            row_a = month_data.get(("A", model))
            row_b = month_data.get(("B", model))
            is_included, reason = _evaluate_model(w, row_a, row_b)
            if is_included:
                included.append(model)

            for line_code, row in (("A", row_a), ("B", row_b)):
                inspected = row["inspected"] if row is not None else None
                qualified = row["qualified"] if row is not None else None
                model_yield = (qualified / inspected) if inspected else None
                details.append({
                    "month": month, "model": model, "line_code": line_code,
                    "baseline_weight": w, "included": 0 if reason else 1,
                    "exclude_reason": reason, "norm_weight": 0.0,
                    "inspected": inspected, "qualified": qualified,
                    "model_yield": model_yield,
                })

        covered_weight = sum(weights[m] for m in included)
        comparable = baseline_total > 0 and bool(included)
        coverage = (covered_weight / baseline_total) if baseline_total > 0 else 0.0

        # 充分统计量：Σ w_m × y_line,m（未除以 covered_weight）
        sum_wa = 0.0
        sum_wb = 0.0
        line_yields: dict[str, float | None] = {}
        if comparable:
            for model in included:
                p = weights[model]
                sum_wa += p * _line_yield(month_data[("A", model)])
                sum_wb += p * _line_yield(month_data[("B", model)])
            line_yields["A"] = sum_wa / covered_weight
            line_yields["B"] = sum_wb / covered_weight
            for d in details:
                if d["included"]:
                    d["norm_weight"] = weights[d["model"]] / covered_weight
        else:
            for line_code in LINE_CODES:
                line_yields[line_code] = None

        results[month] = {
            "month": month,
            "baseline_total": baseline_total,
            "covered_weight": covered_weight,
            "coverage": coverage,
            "comparable": comparable,
            "line_yields": line_yields,
            "included_models": included,
            "details": details,
            "stats": {
                "baseline_total": baseline_total,
                "covered_weight": covered_weight,
                "sum_wa": sum_wa,
                "sum_wb": sum_wb,
            },
        }
    return results


# ---------------------------------------------------------------------------
# 发布版本写入
# ---------------------------------------------------------------------------

def _insert_version(conn: sqlite3.Connection, baseline_month: str, note: str) -> int:
    cur = conn.execute(
        "INSERT INTO result_versions(baseline_month, note) VALUES (?, ?)",
        (baseline_month, note),
    )
    return cur.lastrowid


def _write_full_results(
    conn: sqlite3.Connection, version_id: int, results: dict[str, dict[str, Any]]
) -> None:
    for month, r in results.items():
        conn.execute(
            "INSERT INTO monthly_results(version_id, month, coverage, baseline_total,"
            " covered_weight, comparable) VALUES (?, ?, ?, ?, ?, ?)",
            (version_id, month, r["coverage"], r["baseline_total"],
             r["covered_weight"], 1 if r["comparable"] else 0),
        )
        for line_code in LINE_CODES:
            conn.execute(
                "INSERT INTO line_results(version_id, month, line_code, weighted_yield)"
                " VALUES (?, ?, ?, ?)",
                (version_id, month, line_code, r["line_yields"][line_code]),
            )
        for d in r["details"]:
            conn.execute(
                "INSERT INTO result_model_details(version_id, month, model, line_code,"
                " baseline_weight, included, exclude_reason, norm_weight, inspected,"
                " qualified, model_yield) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (version_id, d["month"], d["model"], d["line_code"],
                 d["baseline_weight"], d["included"], d["exclude_reason"],
                 d["norm_weight"], d["inspected"], d["qualified"], d["model_yield"]),
            )
        s = r["stats"]
        conn.execute(
            "INSERT INTO month_stats(version_id, month, baseline_total, covered_weight,"
            " sum_wa, sum_wb) VALUES (?, ?, ?, ?, ?, ?)",
            (version_id, month, s["baseline_total"], s["covered_weight"],
             s["sum_wa"], s["sum_wb"]),
        )


def _switch_current(conn: sqlite3.Connection, version_id: int) -> None:
    # 旧版本下线、指针切换到新版本（同一事务，对外原子可见）
    conn.execute(
        "UPDATE result_versions SET is_current = 0 WHERE version_id <> ?",
        (version_id,),
    )
    conn.execute(
        "UPDATE result_versions SET is_current = 1 WHERE version_id = ?",
        (version_id,),
    )
    conn.execute(
        "INSERT INTO current_version(id, version_id) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET version_id = excluded.version_id",
        (version_id,),
    )


# ---------------------------------------------------------------------------
# 增量重算：规划（upsert 之前读取旧报数）
# ---------------------------------------------------------------------------

def _ensure_month_stats(conn: sqlite3.Connection, version_id: int) -> None:
    """旧库首次增量重算前，从已发布明细补算月度充分统计量。

    仅补当前生效版本；历史版本保持原样，仍可按 version_id 回查。
    """
    existing = conn.execute(
        "SELECT COUNT(*) AS c FROM month_stats WHERE version_id = ?", (version_id,)
    ).fetchone()["c"]
    expected = conn.execute(
        "SELECT COUNT(*) AS c FROM monthly_results WHERE version_id = ?", (version_id,)
    ).fetchone()["c"]
    if existing >= expected:
        return
    conn.execute(
        """
        INSERT OR REPLACE INTO month_stats(
            version_id, month, baseline_total, covered_weight, sum_wa, sum_wb)
        SELECT mr.version_id, mr.month, mr.baseline_total, mr.covered_weight,
               COALESCE(SUM(CASE WHEN d.line_code = 'A' AND d.included = 1
                                 THEN d.baseline_weight * d.model_yield END), 0.0),
               COALESCE(SUM(CASE WHEN d.line_code = 'B' AND d.included = 1
                                 THEN d.baseline_weight * d.model_yield END), 0.0)
        FROM monthly_results mr
        LEFT JOIN result_model_details d
               ON d.version_id = mr.version_id AND d.month = mr.month
        WHERE mr.version_id = ?
        GROUP BY mr.version_id, mr.month
        """,
        (version_id,),
    )


def _baseline_rows_for_models(
    conn: sqlite3.Connection, month: str, models: Sequence[str]
) -> dict[tuple[str, str], dict[str, Any]]:
    """只读取涉及型号在基准月的源报数（增量路径的唯一报数读取入口）。"""
    placeholders = ",".join("?" for _ in models)
    rows = conn.execute(
        "SELECT line_code, model, inspected, qualified FROM reports"
        f" WHERE month = ? AND model IN ({placeholders})",
        (month, *models),
    ).fetchall()
    return {(r["line_code"], r["model"]): dict(r) for r in rows}


def _plan_incremental(
    conn: sqlite3.Connection, records: list[dict[str, Any]], baseline_month: str
) -> dict[str, Any] | None:
    """判断能否走增量路径；能则返回规划数据，否则返回 None（走全量）。

    要求：整批都在基准月，且每条记录都能命中该月已有报数。
    """
    if not records:
        return None
    if any(r["month"] != baseline_month for r in records):
        return None

    version_id = current_version_id(conn)
    if version_id is None:
        return None

    models = sorted({r["model"] for r in records})
    old_rows = _baseline_rows_for_models(conn, baseline_month, models)
    if any((r["line_code"], r["model"]) not in old_rows for r in records):
        # 批次包含新增报数：不属于“只更正已有报数”，退回全量路径
        return None

    # 上一版明细必须完整覆盖涉及型号，否则旧统计量不可信（如直接改过库），走全量
    known = conn.execute(
        "SELECT DISTINCT model FROM result_model_details"
        f" WHERE version_id = ? AND month = ? AND model IN ({','.join('?' for _ in models)})",
        (version_id, baseline_month, *models),
    ).fetchall()
    if len(known) != len(models):
        return None

    _ensure_month_stats(conn, version_id)
    stats_rows = conn.execute(
        "SELECT month, baseline_total, covered_weight, sum_wa, sum_wb"
        " FROM month_stats WHERE version_id = ? ORDER BY month",
        (version_id,),
    ).fetchall()
    if not stats_rows:
        return None
    stats = {r["month"]: dict(r) for r in stats_rows}
    baseline_total = stats_rows[0]["baseline_total"]

    old_weights: dict[str, int] = {}
    for model in models:
        old_weights[model] = sum(
            row["inspected"] for (line, m), row in old_rows.items() if m == model
        )

    return {
        "version_id": version_id,
        "models": models,
        "old_rows": old_rows,
        "old_weights": old_weights,
        "baseline_total": baseline_total,
        "stats": stats,
    }


# ---------------------------------------------------------------------------
# 增量重算：应用（upsert 之后调用）
# ---------------------------------------------------------------------------

def _publish_incremental(
    conn: sqlite3.Connection,
    baseline_month: str,
    plan: dict[str, Any],
    note: str,
) -> int:
    old_version_id = plan["version_id"]
    models = plan["models"]
    old_weights: dict[str, int] = plan["old_weights"]
    old_baseline_rows: dict[tuple[str, str], dict[str, Any]] = plan["old_rows"]
    stats: dict[str, dict[str, Any]] = plan["stats"]

    # 新权重：仍只读涉及型号的基准月源报数
    new_baseline_rows = _baseline_rows_for_models(conn, baseline_month, models)
    new_weights: dict[str, int] = {}
    for model in models:
        new_weights[model] = sum(
            row["inspected"] for (line, m), row in new_baseline_rows.items() if m == model
        )

    # 基准权重总量只随涉及型号的权重差变化，无需扫全表
    baseline_total = plan["baseline_total"] + sum(
        new_weights[m] - old_weights.get(m, 0) for m in models
    )

    version_id = _insert_version(conn, baseline_month, note)

    # 以最新生效版为底本复制不可变快照，随后仅改动受影响的行
    conn.execute(
        "INSERT INTO monthly_results(version_id, month, coverage, baseline_total,"
        " covered_weight, comparable)"
        " SELECT ?, month, coverage, baseline_total, covered_weight, comparable"
        " FROM monthly_results WHERE version_id = ?",
        (version_id, old_version_id),
    )
    conn.execute(
        "INSERT INTO line_results(version_id, month, line_code, weighted_yield)"
        " SELECT ?, month, line_code, weighted_yield"
        " FROM line_results WHERE version_id = ?",
        (version_id, old_version_id),
    )
    conn.execute(
        "INSERT INTO result_model_details(version_id, month, model, line_code,"
        " baseline_weight, included, exclude_reason, norm_weight, inspected,"
        " qualified, model_yield)"
        " SELECT ?, month, model, line_code, baseline_weight, included,"
        " exclude_reason, norm_weight, inspected, qualified, model_yield"
        " FROM result_model_details WHERE version_id = ?",
        (version_id, old_version_id),
    )
    conn.execute(
        "INSERT INTO month_stats(version_id, month, baseline_total, covered_weight,"
        " sum_wa, sum_wb)"
        " SELECT ?, month, baseline_total, covered_weight, sum_wa, sum_wb"
        " FROM month_stats WHERE version_id = ?",
        (version_id, old_version_id),
    )

    for month, old_stat in stats.items():
        month_new_rows = _baseline_rows_for_models(conn, month, models)
        # 基准月的旧报数在 upsert 前已留存；其他月份报数未变，新旧相同
        month_old_rows = old_baseline_rows if month == baseline_month else month_new_rows

        covered = int(old_stat["covered_weight"])
        sum_wa = float(old_stat["sum_wa"])
        sum_wb = float(old_stat["sum_wb"])

        for model in models:
            w_old = old_weights.get(model, 0)
            w_new = new_weights.get(model, 0)
            row_a_old = month_old_rows.get(("A", model))
            row_b_old = month_old_rows.get(("B", model))
            row_a_new = month_new_rows.get(("A", model))
            row_b_new = month_new_rows.get(("B", model))

            included_old, _ = _evaluate_model(w_old, row_a_old, row_b_old)
            if included_old:
                covered -= w_old
                sum_wa -= w_old * _line_yield(row_a_old)
                sum_wb -= w_old * _line_yield(row_b_old)

            included_new, reason_new = _evaluate_model(w_new, row_a_new, row_b_new)
            if included_new:
                covered += w_new
                sum_wa += w_new * _line_yield(row_a_new)
                sum_wb += w_new * _line_yield(row_b_new)

            for line_code in LINE_CODES:
                row_new = row_a_new if line_code == "A" else row_b_new
                inspected = row_new["inspected"] if row_new is not None else None
                qualified = row_new["qualified"] if row_new is not None else None
                model_yield = (qualified / inspected) if inspected else None
                conn.execute(
                    """
                    INSERT INTO result_model_details(
                        version_id, month, model, line_code, baseline_weight,
                        included, exclude_reason, norm_weight, inspected, qualified,
                        model_yield) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    ON CONFLICT(version_id, month, model, line_code) DO UPDATE SET
                        baseline_weight = excluded.baseline_weight,
                        included        = excluded.included,
                        exclude_reason  = excluded.exclude_reason,
                        inspected       = excluded.inspected,
                        qualified       = excluded.qualified,
                        model_yield     = excluded.model_yield
                    """,
                    (version_id, month, model, line_code, w_new,
                     1 if included_new else 0, reason_new,
                     inspected, qualified, model_yield),
                )

        # 整数权重，covered 不会因浮点误差变成极小正数
        if covered < 0:
            covered = 0
        if covered == 0:
            sum_wa = 0.0
            sum_wb = 0.0
        comparable = baseline_total > 0 and covered > 0
        yield_a = (sum_wa / covered) if covered > 0 else None
        yield_b = (sum_wb / covered) if covered > 0 else None
        coverage = (covered / baseline_total) if baseline_total > 0 else 0.0

        conn.execute(
            "UPDATE monthly_results SET coverage = ?, baseline_total = ?,"
            " covered_weight = ?, comparable = ?"
            " WHERE version_id = ? AND month = ?",
            (coverage, baseline_total, covered, 1 if comparable else 0,
             version_id, month),
        )
        conn.execute(
            "UPDATE line_results SET weighted_yield = ?"
            " WHERE version_id = ? AND month = ? AND line_code = 'A'",
            (yield_a, version_id, month),
        )
        conn.execute(
            "UPDATE line_results SET weighted_yield = ?"
            " WHERE version_id = ? AND month = ? AND line_code = 'B'",
            (yield_b, version_id, month),
        )
        # 归一化权重随 covered_weight 变化，对本月全部入选型号统一刷新
        if covered > 0:
            conn.execute(
                "UPDATE result_model_details SET norm_weight ="
                " CASE WHEN included = 1 THEN baseline_weight * 1.0 / ? ELSE 0.0 END"
                " WHERE version_id = ? AND month = ?",
                (covered, version_id, month),
            )
        else:
            conn.execute(
                "UPDATE result_model_details SET norm_weight = 0.0"
                " WHERE version_id = ? AND month = ?",
                (version_id, month),
            )
        conn.execute(
            "UPDATE month_stats SET baseline_total = ?, covered_weight = ?,"
            " sum_wa = ?, sum_wb = ? WHERE version_id = ? AND month = ?",
            (baseline_total, covered, sum_wa, sum_wb, version_id, month),
        )

    return version_id


# ---------------------------------------------------------------------------
# 原子发布：更正 + 重算 + 版本切换
# ---------------------------------------------------------------------------

def publish(
    conn: sqlite3.Connection,
    records: Iterable[dict[str, Any]] | None = None,
    *,
    baseline_month: str | None = None,
    note: str = "",
) -> int:
    """在单个事务内完成报数更正、重算、版本发布，返回新版本号。

    基准月不变且整批仅更正基准月已有报数时走增量路径，只读涉及型号的源报数；
    其余情况全量重算。任何校验/写入/计算错误都会抛异常并回滚，
    旧数据、旧统计量与旧结果保持不变。
    """
    clean = validate_records(records or [])
    if baseline_month is not None and not MONTH_RE.fullmatch(baseline_month):
        raise ValidationError(f"基准月份格式应为 YYYY-MM: {baseline_month!r}")

    with write_transaction(conn):
        previous_baseline = get_baseline_month(conn)
        if baseline_month is not None:
            _set_baseline_month(conn, baseline_month)
        current_baseline = get_baseline_month(conn)
        if current_baseline is None:
            raise ValidationError("尚未设置基准月，请先指定基准月再发布")

        # 规划必须在 upsert 之前读取旧报数。
        # 基准月未变更 + 整批只更正该月已有报数 => 增量；否则全量。
        plan = None
        if previous_baseline == current_baseline:
            plan = _plan_incremental(conn, clean, current_baseline)

        upsert_reports(conn, clean)

        if plan is not None:
            version_id = _publish_incremental(conn, current_baseline, plan, note)
        else:
            results = compute_all(conn, current_baseline)
            version_id = _insert_version(conn, current_baseline, note)
            _write_full_results(conn, version_id, results)

        _switch_current(conn, version_id)
        return version_id


# ---------------------------------------------------------------------------
# 已发布结果查询（只读，直接取已发布表，不做即时计算）
# ---------------------------------------------------------------------------

def current_version_id(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT version_id FROM current_version WHERE id = 1").fetchone()
    return row["version_id"] if row else None


def list_published_months(conn: sqlite3.Connection, version_id: int | None = None) -> list[sqlite3.Row]:
    vid = version_id or current_version_id(conn)
    if vid is None:
        return []
    return conn.execute(
        """
        SELECT mr.month, mr.coverage, mr.baseline_total, mr.covered_weight,
               mr.comparable,
               la.weighted_yield AS yield_a,
               lb.weighted_yield AS yield_b,
               rv.version_id, rv.baseline_month, rv.created_at, rv.note
        FROM monthly_results mr
        JOIN result_versions rv ON rv.version_id = mr.version_id
        JOIN line_results la ON la.version_id = mr.version_id
            AND la.month = mr.month AND la.line_code = 'A'
        JOIN line_results lb ON lb.version_id = mr.version_id
            AND lb.month = mr.month AND lb.line_code = 'B'
        WHERE mr.version_id = ?
        ORDER BY mr.month
        """,
        (vid,),
    ).fetchall()


def get_published_month(
    conn: sqlite3.Connection, month: str, version_id: int | None = None
) -> dict[str, Any] | None:
    vid = version_id or current_version_id(conn)
    if vid is None:
        return None
    header = conn.execute(
        """
        SELECT rv.version_id, rv.baseline_month, rv.created_at, rv.note,
               mr.month, mr.coverage, mr.baseline_total, mr.covered_weight,
               mr.comparable
        FROM monthly_results mr
        JOIN result_versions rv ON rv.version_id = mr.version_id
        WHERE mr.version_id = ? AND mr.month = ?
        """,
        (vid, month),
    ).fetchone()
    if header is None:
        return None

    lines = conn.execute(
        "SELECT line_code, weighted_yield FROM line_results"
        " WHERE version_id = ? AND month = ? ORDER BY line_code",
        (vid, month),
    ).fetchall()
    details = conn.execute(
        "SELECT model, line_code, baseline_weight, included, exclude_reason,"
        " norm_weight, inspected, qualified, model_yield"
        " FROM result_model_details WHERE version_id = ? AND month = ?"
        " ORDER BY model, line_code",
        (vid, month),
    ).fetchall()
    return {"header": header, "lines": lines, "details": details}


def list_versions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT version_id, baseline_month, created_at, note, is_current"
        " FROM result_versions ORDER BY version_id DESC"
    ).fetchall()


def list_raw_reports(conn: sqlite3.Connection, month: str | None = None) -> list[sqlite3.Row]:
    if month is None:
        return conn.execute(
            "SELECT line_code, month, model, inspected, qualified, updated_at"
            " FROM reports ORDER BY month, line_code, model"
        ).fetchall()
    return conn.execute(
        "SELECT line_code, month, model, inspected, qualified, updated_at"
        " FROM reports WHERE month = ? ORDER BY line_code, model",
        (month,),
    ).fetchall()


def distinct_months(conn: sqlite3.Connection) -> list[str]:
    return [r["month"] for r in conn.execute(
        "SELECT DISTINCT month FROM reports ORDER BY month"
    ).fetchall()]
