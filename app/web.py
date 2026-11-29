"""Flask 网页入口：上传两表、勾选候选列、求解/校验、历史与换版提示。"""
from __future__ import annotations

import os
from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)

from . import db, solver

BASE_DIR = Path(__file__).resolve().parent.parent
SAMPLE_DIR = BASE_DIR / "samples"
DB_PATH = os.environ.get("APP_DB_PATH", str(BASE_DIR / "data" / "app.sqlite3"))

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("APP_SECRET_KEY", "dev-only-secret-key")
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024  # 8MB


def get_conn() -> db.sqlite3.Connection:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    db.init_db(DB_PATH)
    return db.connect(DB_PATH)


def _version_or_none(conn, version_id: int | None) -> dict | None:
    if version_id is None:
        return None
    try:
        return db.get_version(conn, version_id)
    except db.AppError:
        return None


def _base_context(conn) -> dict:
    current = db.get_current(conn)
    t_meta = _version_or_none(conn, current["t"])
    p_meta = _version_or_none(conn, current["p"])
    return {
        "t_meta": t_meta,
        "p_meta": p_meta,
        "t_versions": db.list_versions(conn, "t"),
        "p_versions": db.list_versions(conn, "p"),
        "solutions": db.list_solutions(conn),
        "current": current,
    }


@app.errorhandler(db.AppError)
def handle_app_error(exc: db.AppError):
    """业务校验错误统一回首页提示，不产生 500。"""
    flash(str(exc), "error")
    conn = get_conn()
    try:
        return render_template("index.html", **_base_context(conn)), 400
    finally:
        conn.close()


@app.errorhandler(413)
def handle_too_large(_exc):
    flash("上传文件超过 8MB 限制", "error")
    return redirect(url_for("index"))


@app.route("/")
def index():
    conn = get_conn()
    try:
        ctx = _base_context(conn)
        return render_template("index.html", **ctx)
    finally:
        conn.close()


@app.route("/upload/<kind>", methods=["POST"])
def upload(kind: str):
    if kind not in ("t", "p"):
        abort(404)
    label = "计费流水" if kind == "t" else "价目表"
    file = request.files.get("file")
    if file is None or file.filename == "":
        flash(f"请先选择要上传的{label} CSV 文件", "error")
        return redirect(url_for("index"))

    raw = file.read()
    # utf-8-sig 自动去掉 Excel 导出常见的 BOM。
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        flash("文件不是 UTF-8 编码，请另存为 UTF-8 CSV 后重试", "error")
        return redirect(url_for("index"))

    conn = get_conn()
    try:
        header, rows = db.parse_csv_text(text)
        # 整体在一个事务内：建表/插数据/写版本任一步失败都回滚，
        # 当前表指针不变，旧条件继续可用。
        try:
            meta = db.create_version(conn, kind, file.filename, header, rows)
            db.set_current(conn, kind, meta["version_id"])
            conn.commit()
        except db.AppError as exc:
            conn.rollback()
            flash(f"{label}上传失败（未替换当前表）：{exc}", "error")
            return redirect(url_for("index"))
        except Exception:
            conn.rollback()
            raise
        flash(
            f"{label}已上传并设为当前版本：v{meta['version_id']}（{file.filename}，"
            f"{meta['row_count']} 行，候选列 {len(meta['candidates'])} 个）",
            "success",
        )
        return redirect(url_for("index"))
    finally:
        conn.close()


@app.route("/use-version/<kind>/<int:version_id>", methods=["POST"])
def use_version(kind: str, version_id: int):
    if kind not in ("t", "p"):
        abort(404)
    conn = get_conn()
    try:
        try:
            db.get_version(conn, version_id)
        except db.AppError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        db.set_current(conn, kind, version_id)
        conn.commit()
        flash(f"已将当前{ '计费流水' if kind == 't' else '价目表' }切换为 v{version_id}", "success")
        return redirect(url_for("index"))
    finally:
        conn.close()


def _require_both(conn):
    current = db.get_current(conn)
    t_meta = _version_or_none(conn, current["t"])
    p_meta = _version_or_none(conn, current["p"])
    missing = []
    if t_meta is None:
        missing.append("计费流水")
    if p_meta is None:
        missing.append("价目表")
    if missing:
        flash(f"请先上传：{'、'.join(missing)}", "error")
        return None, None, None
    return current, t_meta, p_meta


@app.route("/solve", methods=["POST"])
def solve():
    conn = get_conn()
    try:
        current, t_meta, p_meta = _require_both(conn)
        if t_meta is None:
            return redirect(url_for("index"))
        candidates = _common_candidates(t_meta, p_meta)
        if candidates is None:
            return redirect(url_for("index"))

        report = solver.solve(conn, t_meta["version_id"], p_meta["version_id"], candidates)
        if not report["solvable"]:
            flash("不存在满足全部配对约束的 ON 条件，原因见下方“最近一次求解结果”。", "error")
            return render_template(
                "index.html",
                **_base_context(conn),
                last_report=report,
                selected=[],
            )

        solution_id = db.save_solution(
            conn,
            t_meta["version_id"],
            p_meta["version_id"],
            report["subset"],
            True,
            report,
        )
        conn.commit()
        flash(
            f"已求出最小 ON 条件（附加 {report['minimal_size']} 列），保存为记录 #{solution_id}",
            "success",
        )
        return redirect(url_for("view_solution", solution_id=solution_id))
    finally:
        conn.close()


@app.route("/verify", methods=["POST"])
def verify():
    conn = get_conn()
    try:
        current, t_meta, p_meta = _require_both(conn)
        if t_meta is None:
            return redirect(url_for("index"))
        candidates = _common_candidates(t_meta, p_meta)
        if candidates is None:
            return redirect(url_for("index"))

        selected = request.form.getlist("candidate")
        if not selected:
            flash("请至少勾选一个候选列（线路号始终自动参与连接）", "error")
            return redirect(url_for("index"))
        report = solver.verify_subset(
            conn, t_meta["version_id"], p_meta["version_id"], candidates, selected
        )
        status = "通过" if report["valid"] and not report["precheck_reasons"] else "未通过"
        flash(f"手工勾选列校验{status}，详情见下方。", "success" if report["valid"] else "error")
        return render_template(
            "index.html",
            **_base_context(conn),
            last_report=report,
            selected=selected,
        )
    finally:
        conn.close()


def _common_candidates(t_meta: dict, p_meta: dict) -> list[str] | None:
    """取两表同名候选列（按价目表列序），候选列以两表同名为前提。"""
    t_set = set(t_meta["candidates"])
    p_set = set(p_meta["candidates"])
    common = [c for c in p_meta["candidates"] if c in t_set]
    only_t = [c for c in t_meta["candidates"] if c not in p_set]
    only_p = [c for c in p_meta["candidates"] if c not in t_set]
    if only_t or only_p:
        msg = ["两表候选列名不完全一致，仅同名列可参与连接。"]
        if only_t:
            msg.append(f"仅流水有：{'、'.join(only_t)}")
        if only_p:
            msg.append(f"仅价目表有：{'、'.join(only_p)}")
        flash(" ".join(msg), "error")
    if not common:
        flash("两表没有任何同名候选列，无法求解。", "error")
        return None
    return common


@app.route("/solutions/<int:solution_id>")
def view_solution(solution_id: int):
    conn = get_conn()
    try:
        try:
            solution = db.get_solution(conn, solution_id)
        except db.AppError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        current = db.get_current(conn)
        stale = (
            solution["t_version"] != current["t"]
            or solution["p_version"] != current["p"]
        )
        return render_template(
            "index.html",
            **_base_context(conn),
            solution=solution,
            stale=stale,
        )
    finally:
        conn.close()


@app.route("/solutions/<int:solution_id>/reapprove", methods=["POST"])
def reapprove(solution_id: int):
    """换版后重新核准：仅更新确认时间线语义，不自动重算。

    旧条件是针对旧时点两张表求出的；换版后只提示重新核准，
    是否在当前版本上重新求解由用户决定。
    """
    conn = get_conn()
    try:
        try:
            solution = db.get_solution(conn, solution_id)
        except db.AppError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        current = db.get_current(conn)
        if (
            solution["t_version"] == current["t"]
            and solution["p_version"] == current["p"]
        ):
            flash(f"记录 #{solution_id} 基于当前版本，无需重新核准。", "success")
        else:
            flash(
                f"记录 #{solution_id} 基于旧版本（流水 v{solution['t_version']} / "
                f"价目表 v{solution['p_version']}）。已提示重新核准："
                "请在当前版本上重新求解确认，旧条件不会被自动改写。",
                "error",
            )
        return redirect(url_for("view_solution", solution_id=solution_id))
    finally:
        conn.close()


@app.route("/samples/<name>")
def sample(name: str):
    mapping = {
        "price.csv": "sample_price_list.csv",
        "flow.csv": "sample_billing_flow.csv",
        "nosolution_price.csv": "nosolution_price_list.csv",
        "nosolution_flow.csv": "nosolution_billing_flow.csv",
    }
    if name not in mapping:
        abort(404)
    path = SAMPLE_DIR / mapping[name]
    if not path.exists():
        abort(404)
    return send_file(path, as_attachment=True, download_name=mapping[name])


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
