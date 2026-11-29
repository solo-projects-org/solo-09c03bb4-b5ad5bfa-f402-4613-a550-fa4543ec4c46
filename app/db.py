"""SQLite 持久化层：版本管理、当前表指针、求解历史。

每张上传的表保存为一个带版本号的物理表：
  data_t_v<id>：计费流水（waybill, route, approved_row, c0..c11）
  data_p_v<id>：价目表（row_no, route, c0..c11）
候选列统一映射为 c0..c11，列名保存在 versions.columns_json 中，
从而拼接 SQL 时只会出现程序生成的安全标识符。
空单元格统一写为 SQL NULL。
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
from typing import Any

MAX_CANDIDATES = 12

T_SPECIAL = {"运单号": "waybill", "线路号": "route", "核定行号": "approved_row"}
P_SPECIAL = {"行号": "row_no", "线路号": "route"}


class AppError(Exception):
    """面向用户的可展示错误。"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db(db_path: str) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS versions (
                version_id   INTEGER PRIMARY KEY AUTOINCREMENT,
                table_kind   TEXT NOT NULL CHECK(table_kind IN ('t','p')),
                filename     TEXT NOT NULL,
                header_json  TEXT NOT NULL,
                columns_json TEXT NOT NULL,
                row_count    INTEGER NOT NULL,
                created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime'))
            );
            CREATE TABLE IF NOT EXISTS current_version (
                id        INTEGER PRIMARY KEY CHECK(id=1),
                t_version INTEGER,
                p_version INTEGER
            );
            INSERT OR IGNORE INTO current_version(id, t_version, p_version)
            VALUES (1, NULL, NULL);
            CREATE TABLE IF NOT EXISTS solutions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                t_version   INTEGER NOT NULL,
                p_version   INTEGER NOT NULL,
                subset_json TEXT NOT NULL,
                minimal     INTEGER NOT NULL,
                report_json TEXT NOT NULL,
                created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def parse_csv_text(text: str) -> tuple[list[str], list[list[str]]]:
    """解析 CSV 文本。表头去空白；跳过全空行；单元格不做 strip 以保证文本原值比较。"""
    reader = csv.reader(io.StringIO(text))
    raw_rows = [row for row in reader if any(cell.strip() != "" for cell in row)]
    if not raw_rows:
        raise AppError("CSV 文件为空，至少需要表头和一行数据")
    header = [h.strip() for h in raw_rows[0]]
    if any(h == "" for h in header):
        raise AppError("表头中存在空列名")
    if len(set(header)) != len(header):
        raise AppError("表头存在重名列，无法区分候选列")
    width = len(header)
    data: list[list[str]] = []
    for line_no, row in enumerate(raw_rows[1:], start=2):
        if len(row) > width:
            raise AppError(f"第 {line_no} 行的列数（{len(row)}）多于表头列数（{width}）")
        if len(row) < width:
            row = row + [""] * (width - len(row))
        data.append(row)
    if not data:
        raise AppError("CSV 只有表头，没有数据行")
    return header, data


def _cell(row: list[str], idx: int) -> str | None:
    value = row[idx]
    return None if value == "" else value


def create_version(
    conn: sqlite3.Connection,
    kind: str,
    filename: str,
    header: list[str],
    data: list[list[str]],
) -> dict[str, Any]:
    """校验并写入一个新版本，返回版本元数据。调用方负责提交/回滚。"""
    specials = T_SPECIAL if kind == "t" else P_SPECIAL
    missing = [name for name in specials if name not in header]
    if missing:
        raise AppError(f"缺少必需列：{ '、'.join(missing) }")
    candidates = [h for h in header if h not in specials]
    if len(candidates) > MAX_CANDIDATES:
        raise AppError(
            f"候选列最多 {MAX_CANDIDATES} 个，当前有 {len(candidates)} 个："
            f"{'、'.join(candidates)}"
        )

    # 先做纯数据校验（不建任何对象），失败时调用方回滚即可，无残留。
    idx = {name: header.index(name) for name in header}
    seen_keys: set[str] = set()
    insert_rows: list[tuple] = []
    for line_no, row in enumerate(data, start=2):
        if kind == "t":
            waybill = _cell(row, idx["运单号"])
            route = _cell(row, idx["线路号"])
            approved = _cell(row, idx["核定行号"])
            if waybill is not None and waybill in seen_keys:
                raise AppError(f"第 {line_no} 行运单号 {waybill} 重复")
            if waybill is not None:
                seen_keys.add(waybill)
            values: list[Any] = [waybill, route, approved]
        else:
            row_no = _cell(row, idx["行号"])
            route = _cell(row, idx["线路号"])
            if row_no is None:
                raise AppError(f"第 {line_no} 行价目表行号为空，行号必须唯一且非空")
            if row_no in seen_keys:
                raise AppError(f"第 {line_no} 行价目表行号 {row_no} 重复，行号必须唯一")
            seen_keys.add(row_no)
            values = [row_no, route]
        for ci, col_name in enumerate(candidates):
            values.append(_cell(row, idx[col_name]))
        values.extend([None] * (MAX_CANDIDATES - len(candidates)))
        insert_rows.append(tuple(values))

    # 校验通过后再占版本号、建物理表。版本号由 AUTOINCREMENT 分配，
    # 即使本事务随后回滚，已消耗的 ID 也不会复用，杜绝物理表名冲突。
    cur = conn.execute(
        "INSERT INTO versions(version_id, table_kind, filename, header_json, columns_json, row_count)"
        " VALUES (NULL,?,?,?,?,?)",
        (kind, filename, json.dumps(header, ensure_ascii=False),
         json.dumps({"special": list(specials.keys()),
                     "candidates": candidates,
                     "header": header}, ensure_ascii=False),
         len(insert_rows)),
    )
    version_id = int(cur.lastrowid)
    table = f"data_{kind}_v{version_id}"
    col_defs = ", ".join(f"c{i} TEXT" for i in range(MAX_CANDIDATES))
    if kind == "t":
        conn.execute(
            f"CREATE TABLE {table} ("
            f"id INTEGER PRIMARY KEY AUTOINCREMENT, waybill TEXT, route TEXT, "
            f"approved_row TEXT, {col_defs})"
        )
    else:
        conn.execute(
            f"CREATE TABLE {table} ("
            f"id INTEGER PRIMARY KEY AUTOINCREMENT, row_no TEXT, route TEXT, {col_defs})"
        )

    if kind == "t":
        sql = (
            f"INSERT INTO {table} "
            f"(waybill, route, approved_row, {', '.join(f'c{i}' for i in range(MAX_CANDIDATES))}) "
            f"VALUES ({', '.join('?' * (3 + MAX_CANDIDATES))})"
        )
    else:
        sql = (
            f"INSERT INTO {table} "
            f"(row_no, route, {', '.join(f'c{i}' for i in range(MAX_CANDIDATES))}) "
            f"VALUES ({', '.join('?' * (1 + 1 + MAX_CANDIDATES))})"
        )
    conn.executemany(sql, insert_rows)

    return {
        "version_id": version_id,
        "table_kind": kind,
        "filename": filename,
        "row_count": len(insert_rows),
        "special": list(specials.keys()),
        "candidates": candidates,
        "header": header,
    }


def set_current(conn: sqlite3.Connection, kind: str, version_id: int) -> None:
    column = "t_version" if kind == "t" else "p_version"
    conn.execute(
        f"UPDATE current_version SET {column}=? WHERE id=1", (version_id,)
    )


def get_current(conn: sqlite3.Connection) -> dict[str, int | None]:
    row = conn.execute("SELECT t_version, p_version FROM current_version WHERE id=1").fetchone()
    return {"t": row["t_version"], "p": row["p_version"]}


def get_version(conn: sqlite3.Connection, version_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT version_id, table_kind, filename, header_json, columns_json, row_count, created_at"
        " FROM versions WHERE version_id=?",
        (version_id,),
    ).fetchone()
    if row is None:
        raise AppError(f"版本 {version_id} 不存在")
    meta = json.loads(row["columns_json"])
    return {
        "version_id": row["version_id"],
        "table_kind": row["table_kind"],
        "filename": row["filename"],
        "header": json.loads(row["header_json"]),
        "candidates": meta["candidates"],
        "special": meta["special"],
        "row_count": row["row_count"],
        "created_at": row["created_at"],
    }


def list_versions(conn: sqlite3.Connection, kind: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT version_id, filename, row_count, created_at FROM versions"
        " WHERE table_kind=? ORDER BY version_id",
        (kind,),
    ).fetchall()


def save_solution(
    conn: sqlite3.Connection,
    t_version: int,
    p_version: int,
    subset: list[str],
    minimal: bool,
    report: dict[str, Any],
) -> int:
    cur = conn.execute(
        "INSERT INTO solutions(t_version, p_version, subset_json, minimal, report_json)"
        " VALUES (?,?,?,?,?)",
        (t_version, p_version, json.dumps(subset, ensure_ascii=False),
         1 if minimal else 0, json.dumps(report, ensure_ascii=False)),
    )
    return int(cur.lastrowid)


def get_solution(conn: sqlite3.Connection, solution_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM solutions WHERE id=?", (solution_id,)
    ).fetchone()
    if row is None:
        raise AppError(f"求解记录 {solution_id} 不存在")
    return {
        "id": row["id"],
        "t_version": row["t_version"],
        "p_version": row["p_version"],
        "subset": json.loads(row["subset_json"]),
        "minimal": bool(row["minimal"]),
        "report": json.loads(row["report_json"]),
        "created_at": row["created_at"],
    }


def list_solutions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, t_version, p_version, subset_json, minimal, created_at"
        " FROM solutions ORDER BY id DESC"
    ).fetchall()
    return [
        {
            "id": r["id"],
            "t_version": r["t_version"],
            "p_version": r["p_version"],
            "subset": json.loads(r["subset_json"]),
            "minimal": bool(r["minimal"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def table_name(kind: str, version_id: int) -> str:
    return f"data_{kind}_v{version_id}"
