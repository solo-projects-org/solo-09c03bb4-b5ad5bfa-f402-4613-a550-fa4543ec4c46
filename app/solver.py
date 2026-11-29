"""求解器：找出附加列最少的一组等值连接条件。

规则
----
1. 线路号 t.route = p.route 始终参与等值连接。
2. 候选列按文本比较；空单元格为 SQL NULL，NULL = NULL 在 SQL 中结果为 NULL（不匹配）。
3. 有核定行号的流水：只能连到该行；连不到即为无解。
4. 无适用费率（核定行号留空）的流水：在最终连接结果中必须保持无匹配。

建模
----
对同一线路号下的每个“危险配对” (t, p)：
  * 有核定行号流水 × 非指定价目行；
  * 无核定行号流水 × 任意价目行；
计算在哪些候选列上二者为“不同值”（NULL 或文本不同）。
一个候选子集 S 能阻断该配对，当且仅当 S 至少包含一个不同值列——
这正是 SQL 等值连接的语义（任一 ON 等值得 NULL/false，整行不匹配）。
因此问题转化为对这些“不同值掩码”的最小命中集合问题；
候选列至多 12 个，按子集大小枚举即可精确求最小解，并给出全部同规模解。
"""
from __future__ import annotations

import sqlite3
from itertools import combinations
from typing import Any

from . import db

# 单个掩码最多 12 位，用整数集合做命中判定。


def _precheck(
    conn: sqlite3.Connection, t_table: str, p_table: str
) -> list[dict[str, Any]]:
    """结构性前置校验，返回不可求解的原因列表（为空表示通过）。"""
    reasons: list[dict[str, Any]] = []

    # 1) 核定行号在价目表中不存在。
    bad_ref = conn.execute(
        f"""
        SELECT t.waybill, t.approved_row
        FROM {t_table} t
        WHERE t.approved_row IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM {p_table} p WHERE p.row_no = t.approved_row
          )
        """
    ).fetchall()
    for r in bad_ref:
        reasons.append(
            {
                "type": "missing_row",
                "waybill": r["waybill"],
                "approved_row": r["approved_row"],
                "message": f"运单 {r['waybill']} 核定行号 {r['approved_row']} 在价目表中不存在",
            }
        )

    # 2) 核定行号存在但线路号不同：线路号恒等连接，永远连不上。
    bad_route = conn.execute(
        f"""
        SELECT t.waybill, t.approved_row, t.route AS t_route, p.route AS p_route
        FROM {t_table} t
        JOIN {p_table} p
          ON p.row_no = t.approved_row
        WHERE t.approved_row IS NOT NULL
          AND (t.route IS NULL
               OR p.route IS NULL
               OR t.route <> p.route)
        """
    ).fetchall()
    for r in bad_route:
        reasons.append(
            {
                "type": "route_mismatch",
                "waybill": r["waybill"],
                "approved_row": r["approved_row"],
                "t_route": r["t_route"],
                "p_route": r["p_route"],
                "message": (
                    f"运单 {r['waybill']}（线路号 {r['t_route']}）核定的价目行 "
                    f"{r['approved_row']} 属于线路号 {r['p_route']}，线路号不同无法连接"
                ),
            }
        )
    return reasons


def _approved_pair_mismatch(
    conn: sqlite3.Connection,
    t_table: str,
    p_table: str,
    n: int,
    candidates: list[str],
) -> list[dict[str, Any]]:
    """核定流水必须能连到指定行：候选列文本不同、或任一侧为 NULL 都无法等值连接。"""
    col_list = ", ".join(f"t.c{i}, p.c{i}" for i in range(n))
    rows = conn.execute(
        f"""
        SELECT t.waybill, t.approved_row, {col_list}
        FROM {t_table} t
        JOIN {p_table} p ON p.row_no = t.approved_row
        WHERE t.approved_row IS NOT NULL
        """
    ).fetchall()

    reasons: list[dict[str, Any]] = []
    for r in rows:
        values = tuple(r)
        # 固定列 waybill(0), approved_row(1)，之后每个候选列占两列。
        for i in range(n):
            tv = values[2 + 2 * i]
            pv = values[3 + 2 * i]
            col = candidates[i]
            if tv is None or pv is None:
                reasons.append(
                    {
                        "type": "approved_null",
                        "waybill": values[0],
                        "approved_row": values[1],
                        "column": col,
                        "message": (
                            f"运单 {values[0]} 核定价目行 {values[1]}，但候选列“{col}”"
                            f"存在空值（流水={tv if tv is not None else 'NULL'}，"
                            f"价目={pv if pv is not None else 'NULL'}），"
                            "SQL 等值条件无法匹配 NULL，该核定配对永远连不上"
                        ),
                    }
                )
            elif tv != pv:
                reasons.append(
                    {
                        "type": "approved_value_mismatch",
                        "waybill": values[0],
                        "approved_row": values[1],
                        "column": col,
                        "message": (
                            f"运单 {values[0]} 核定价目行 {values[1]}，但候选列“{col}”"
                            f"文本不一致（流水={tv}，价目={pv}），等值连接无法命中指定行"
                        ),
                    }
                )
    return reasons


def _threat_masks(
    conn: sqlite3.Connection,
    t_table: str,
    p_table: str,
    n: int,
) -> list[dict[str, Any]]:
    """枚举所有危险配对，返回每个配对的不同值列掩码与定位信息。"""
    col_list = ", ".join(f"t.c{i}, p.c{i}" for i in range(n))
    rows = conn.execute(
        f"""
        SELECT t.waybill, t.approved_row, p.row_no AS p_row,
               t.route AS t_route, p.route AS p_route,
               {col_list}
        FROM {t_table} t
        JOIN {p_table} p ON t.route = p.route
        WHERE t.approved_row IS NULL
           OR p.row_no <> t.approved_row
        """
    ).fetchall()

    threats: list[dict[str, Any]] = []
    for r in rows:
        mask = 0
        # 行中同时存在 t.ci / p.ci 重名列，sqlite3.Row 按键只能取到第一个，
        # 因此按列位置访问：固定列占 5 列，之后每个候选列占两列。
        values = tuple(r)
        # 固定列: waybill(0), approved_row(1), p_row(2), t_route(3), p_route(4),
        # 之后每个候选列占两列。
        for i in range(n):
            tv = values[5 + 2 * i]
            pv = values[6 + 2 * i]
            if tv is None or pv is None or tv != pv:
                mask |= 1 << i
        threats.append(
            {
                "waybill": values[0],
                "approved_row": values[1],
                "p_row": values[2],
                "route": values[3],
                "mask": mask,
            }
        )
    return threats


def _on_clause(t_table: str, p_table: str, subset_idx: list[int]) -> str:
    parts = [f"t.route = p.route"]
    parts.extend(f"t.c{i} = p.c{i}" for i in subset_idx)
    return " AND ".join(parts)


def _verify(
    conn: sqlite3.Connection,
    t_table: str,
    p_table: str,
    subset_idx: list[int],
) -> dict[str, Any]:
    """用真实 SQL 连接验证候选子集，并统计连接结果。"""
    on = _on_clause(t_table, p_table, subset_idx)

    # 有核定行号流水：匹配行集合必须恰好等于 {核定行号}。
    approved_detail = conn.execute(
        f"""
        SELECT t.waybill, t.approved_row,
               GROUP_CONCAT(p.row_no, ' | ') AS matched_rows,
               COUNT(p.row_no) AS match_count
        FROM {t_table} t
        LEFT JOIN {p_table} p ON {on}
        WHERE t.approved_row IS NOT NULL
        GROUP BY t.id
        ORDER BY t.id
        """
    ).fetchall()

    violations: list[dict[str, Any]] = []
    approved_ok = approved_bad = 0
    for r in approved_detail:
        rows = (r["matched_rows"] or "").split(" | ") if r["matched_rows"] else []
        if r["match_count"] == 1 and rows[0] == r["approved_row"]:
            approved_ok += 1
        else:
            approved_bad += 1
            violations.append(
                {
                    "waybill": r["waybill"],
                    "approved_row": r["approved_row"],
                    "matched_rows": r["matched_rows"] or "",
                    "kind": "approved",
                    "message": (
                        f"运单 {r['waybill']} 应只匹配价目行 {r['approved_row']}，"
                        f"实际匹配：{r['matched_rows'] or '无'}"
                    ),
                }
            )

    # 无核定行号流水：匹配数必须为 0。
    null_detail = conn.execute(
        f"""
        SELECT t.waybill, t.route,
               GROUP_CONCAT(p.row_no, ' | ') AS matched_rows,
               COUNT(p.row_no) AS match_count
        FROM {t_table} t
        LEFT JOIN {p_table} p ON {on}
        WHERE t.approved_row IS NULL
        GROUP BY t.id
        ORDER BY t.id
        """
    ).fetchall()
    null_ok = null_bad = 0
    for r in null_detail:
        if r["match_count"] == 0:
            null_ok += 1
        else:
            null_bad += 1
            violations.append(
                {
                    "waybill": r["waybill"],
                    "approved_row": None,
                    "matched_rows": r["matched_rows"] or "",
                    "kind": "no_rate",
                    "message": (
                        f"无适用费率运单 {r['waybill']} 出现了匹配价目行："
                        f"{r['matched_rows']}"
                    ),
                }
            )

    total_pairs = conn.execute(
        f"SELECT COUNT(*) AS c FROM {t_table} t JOIN {p_table} p ON {on}"
    ).fetchone()["c"]

    return {
        "valid": not violations,
        "on_clause": on,
        "stats": {
            "approved_ok": approved_ok,
            "approved_bad": approved_bad,
            "no_rate_ok": null_ok,
            "no_rate_bad": null_bad,
            "join_pairs": total_pairs,
        },
        "violations": violations,
    }


def solve(
    conn: sqlite3.Connection,
    t_version: int,
    p_version: int,
    candidates: list[str],
) -> dict[str, Any]:
    """求附加列最少的 ON 条件。返回结构化报告。"""
    n = len(candidates)
    t_table = db.table_name("t", t_version)
    p_table = db.table_name("p", p_version)

    pre = _precheck(conn, t_table, p_table)
    if pre:
        return {"solvable": False, "stage": "precheck", "reasons": pre}
    pair_issues = _approved_pair_mismatch(conn, t_table, p_table, n, candidates)
    if pair_issues:
        return {"solvable": False, "stage": "precheck", "reasons": pair_issues}

    threats = _threat_masks(conn, t_table, p_table, n)

    # 若某危险配对在所有候选列上都等值（含同为非空文本），
    # 任何子集都无法阻断它 → 无解。
    undefeatable = [t for t in threats if t["mask"] == 0]
    if undefeatable:
        reasons = [
            {
                "type": "indistinguishable",
                "waybill": t["waybill"],
                "approved_row": t["approved_row"],
                "p_row": t["p_row"],
                "route": t["route"],
                "message": (
                    f"线路 {t['route']} 下运单 {t['waybill']}"
                    + (f"（核定行 {t['approved_row']}）" if t["approved_row"] else "（无适用费率）")
                    + f" 与价目行 {t['p_row']} 在全部候选列上都相等"
                    "（线路号也相同），没有任何候选列能把二者区分开"
                ),
            }
            for t in undefeatable
        ]
        return {"solvable": False, "stage": "threat", "reasons": reasons}

    # 按子集大小升序枚举，找最小命中集；收集同一最小规模的全部解。
    all_masks = [t["mask"] for t in threats]
    minimal_size = None
    minimal_solutions: list[list[int]] = []
    for size in range(0, n + 1):
        found_here: list[list[int]] = []
        for combo in combinations(range(n), size):
            union = 0
            for bit in combo:
                union |= 1 << bit
            if all(mask & union for mask in all_masks):
                found_here.append(list(combo))
        if found_here:
            minimal_size = size
            minimal_solutions = found_here
            break

    # 威胁为空（例如没有任何同线路危险配对）时 size=0 即命中；
    # 但仍需用真实 SQL 验证核定流水确实连得到指定行。
    chosen = minimal_solutions[0]
    verification = _verify(conn, t_table, p_table, chosen)

    all_solutions_named = [
        [candidates[i] for i in idxs] for idxs in minimal_solutions
    ]
    chosen_names = [candidates[i] for i in chosen]

    if not verification["valid"]:
        # 理论上不应发生（前置校验已覆盖），作为兜底给出真实冲突。
        return {
            "solvable": False,
            "stage": "verify",
            "reasons": [
                {"type": "verify", "message": v["message"]}
                for v in verification["violations"]
            ],
        }

    return {
        "solvable": True,
        "stage": "done",
        "subset": chosen_names,
        "subset_indexes": chosen,
        "minimal_size": minimal_size,
        "alternative_count": len(minimal_solutions) - 1,
        "alternatives": all_solutions_named[1:],
        "on_clause": verification["on_clause"],
        "on_clause_named": _render_named_on(chosen_names),
        "executable_sql": _render_executable_sql(t_table, p_table, verification["on_clause"]),
        "stats": verification["stats"],
        "threat_pair_count": len(threats),
    }


def verify_subset(
    conn: sqlite3.Connection,
    t_version: int,
    p_version: int,
    candidates: list[str],
    selected: list[str],
) -> dict[str, Any]:
    """校验网页上手工勾选的候选列。"""
    unknown = [c for c in selected if c not in candidates]
    if unknown:
        raise db.AppError(f"未知候选列：{'、'.join(unknown)}")
    t_table = db.table_name("t", t_version)
    p_table = db.table_name("p", p_version)

    pre = _precheck(conn, t_table, p_table)
    pre.extend(_approved_pair_mismatch(conn, t_table, p_table, len(candidates), candidates))
    idxs = [candidates.index(c) for c in selected]
    result = _verify(conn, t_table, p_table, idxs)
    result["subset"] = selected
    result["on_clause_named"] = _render_named_on(selected)
    result["executable_sql"] = _render_executable_sql(t_table, p_table, result["on_clause"])
    result["precheck_reasons"] = pre
    return result


def _render_named_on(subset: list[str]) -> str:
    parts = ["流水.线路号 = 价目表.线路号"]
    parts.extend(f"流水.{c} = 价目表.{c}" for c in subset)
    return " AND ".join(parts)


def _render_executable_sql(t_table: str, p_table: str, on: str) -> str:
    return (
        "SELECT 流水.运单号, 流水.核定行号, 价目表.行号 AS 匹配价目行\n"
        f"FROM {t_table} AS 流水\n"
        f"JOIN {p_table} AS 价目表\n"
        f"  ON {on};"
    )
