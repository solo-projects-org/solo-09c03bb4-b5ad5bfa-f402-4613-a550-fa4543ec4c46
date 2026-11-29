"""端到端自测：不依赖网络框架，直接调用 db/solver 层与 Flask 测试客户端。

运行：python -I tests/selftest.py
"""
from __future__ import annotations

import io
import os
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# `python -I` 会禁用用户 site-packages；本地自测时 Flask 装在用户目录，
# 这里仅为测试进程补回用户 site 路径（Docker 镜像内依赖在系统路径，不受影响）。
import site  # noqa: E402

for _sp in site.getusersitepackages(), *site.getsitepackages():
    if _sp and os.path.isdir(_sp) and _sp not in sys.path:
        sys.path.append(_sp)

from app import db, solver  # noqa: E402

FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def upload(conn, kind: str, path: Path) -> dict:
    header, rows = db.parse_csv_text(path.read_text(encoding="utf-8-sig"))
    meta = db.create_version(conn, kind, path.name, header, rows)
    db.set_current(conn, kind, meta["version_id"])
    conn.commit()
    return meta


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="freight-selftest-")
    db_path = os.path.join(tmp, "test.sqlite3")
    db.init_db(db_path)
    conn = db.connect(db_path)
    samples = ROOT / "samples"

    # ---------- 1. 有解样例 ----------
    t_meta = upload(conn, "t", samples / "sample_billing_flow.csv")
    p_meta = upload(conn, "p", samples / "sample_price_list.csv")
    check("样例流水 7 行", t_meta["row_count"] == 7)
    check("样例价目 7 行", p_meta["row_count"] == 7)
    check("候选列 4 个", t_meta["candidates"] == ["吨位", "里程段", "货物类别", "时效"])

    candidates = [c for c in p_meta["candidates"] if c in set(t_meta["candidates"])]
    report = solver.solve(conn, t_meta["version_id"], p_meta["version_id"], candidates)
    check("样例有解", report["solvable"])
    check(
        "最小附加列数为 3",
        report["solvable"] and report["minimal_size"] == 3,
        str(report.get("minimal_size")),
    )
    check(
        "最小解为 吨位/货物类别/时效",
        report["solvable"] and set(report["subset"]) == {"吨位", "货物类别", "时效"},
        str(report.get("subset")),
    )
    from itertools import combinations as _combos
    valid_two = [
        combo for combo in _combos(candidates, 2)
        if solver.verify_subset(
            conn, t_meta["version_id"], p_meta["version_id"], candidates, list(combo)
        )["valid"]
    ]
    check("任何 2 列子集都不成立（最小性）", valid_two == [], str(valid_two))
    check(
        "仅线路号（0 附加列）不成立",
        not solver.verify_subset(
            conn, t_meta["version_id"], p_meta["version_id"], candidates, []
        )["valid"],
    )
    check(
        "5 笔核定流水全部恰好配对",
        report["solvable"] and report["stats"]["approved_ok"] == 5
        and report["stats"]["approved_bad"] == 0,
        str(report.get("stats")),
    )
    check(
        "2 笔无费率流水保持无匹配（含 NULL 时效 T007）",
        report["solvable"] and report["stats"]["no_rate_ok"] == 2
        and report["stats"]["no_rate_bad"] == 0,
        str(report.get("stats")),
    )
    check(
        "最终连接恰有 5 对",
        report["solvable"] and report["stats"]["join_pairs"] == 5,
        str(report.get("stats")),
    )
    check(
        "ON 子句始终包含线路号",
        report["solvable"] and "t.route = p.route" in report["on_clause"],
    )

    # ---------- 2. 两列子集应当失败 ----------
    bad = solver.verify_subset(
        conn, t_meta["version_id"], p_meta["version_id"], candidates,
        ["吨位", "里程段"],
    )
    check("两列子集校验不通过", not bad["valid"])
    check(
        "两列子集能报告误匹配运单",
        any(v["waybill"] in ("T001", "T002", "T005") for v in bad["violations"]),
        str(bad["violations"]),
    )

    # 手工勾选完整最小子集应通过
    good = solver.verify_subset(
        conn, t_meta["version_id"], p_meta["version_id"], candidates,
        ["吨位", "货物类别", "时效"],
    )
    check("手工勾选最小子集通过", good["valid"] and good["stats"]["join_pairs"] == 5)

    # ---------- 3. 直接验证 SQL NULL 语义：T007 时效为 NULL ----------
    t_table = db.table_name("t", t_meta["version_id"])
    p_table = db.table_name("p", p_meta["version_id"])
    null_rows = conn.execute(
        f"SELECT waybill FROM {t_table} WHERE waybill='T007'"
    ).fetchall()
    check("空单元格落库为 NULL", conn.execute(
        f"SELECT 1 FROM {t_table} WHERE waybill='T007' AND c3 IS NULL"
    ).fetchone() is not None)
    # NULL = NULL 不匹配：用含时效等值的 ON 验证 T007 不会连到 P005/P006
    null_join = conn.execute(
        f"SELECT COUNT(*) c FROM {t_table} t JOIN {p_table} p "
        "ON t.route=p.route AND t.c0=p.c0 AND t.c1=p.c1 AND t.c2=p.c2 AND t.c3=p.c3 "
        "WHERE t.waybill='T007'"
    ).fetchone()["c"]
    check("NULL=NULL 在 SQL 中不产生连接", null_join == 0, str(null_join))

    # ---------- 4. 无解样例：不存在的核定行 + 同线路不可区分 ----------
    nt = upload(conn, "t", samples / "nosolution_billing_flow.csv")
    np_ = upload(conn, "p", samples / "nosolution_price_list.csv")
    ncand = [c for c in np_["candidates"] if c in set(nt["candidates"])]
    nr = solver.solve(conn, nt["version_id"], np_["version_id"], ncand)
    check("无解样例判定无解", not nr["solvable"])
    types = {r["type"] for r in nr["reasons"]}
    check("报告核定行不存在", "missing_row" in types, str(types))

    # 前置校验短路后不再计算威胁掩码；不可区分原因用独立数据集验证。
    indist_path = Path(tmp) / "indistinct_flow.csv"
    indist_path.write_text(
        "运单号,线路号,核定行号,吨位,里程段\n"
        "T003,R001,,30T,短途\n",
        encoding="utf-8",
    )
    it = upload(conn, "t", indist_path)
    ir = solver.solve(conn, it["version_id"], np_["version_id"], ncand)
    check(
        "同线路全列相等的无费率流水报告不可区分",
        (not ir["solvable"])
        and {r["type"] for r in ir["reasons"]} == {"indistinguishable"},
        str(ir.get("reasons")),
    )
    # 仅修正核定行号问题后，仍应因不可区分而无解。
    # T002 与其核定行 P002（20T/长途）候选列完全相等，避免被前置校验拦截。
    fixed_path = Path(tmp) / "fixed_flow.csv"
    fixed_path.write_text(
        "运单号,线路号,核定行号,吨位,里程段\n"
        "T002,R001,P002,20T,长途\n"
        "T003,R001,,30T,短途\n",
        encoding="utf-8",
    )
    ft = upload(conn, "t", fixed_path)
    fr = solver.solve(conn, ft["version_id"], np_["version_id"], ncand)
    check("修正坏引用后仍因不可区分无解", (not fr["solvable"])
          and {r["type"] for r in fr["reasons"]} == {"indistinguishable"})

    # ---------- 5. 线路号不一致的核定行 ----------
    route_path = Path(tmp) / "route_flow.csv"
    route_path.write_text(
        "运单号,线路号,核定行号,吨位,里程段\n"
        "T100,R002,P001,30T,短途\n",
        encoding="utf-8",
    )
    rt = upload(conn, "t", route_path)
    rr = solver.solve(conn, rt["version_id"], np_["version_id"], ncand)
    check("跨线路核定行判定无解", (not rr["solvable"])
          and rr["reasons"][0]["type"] == "route_mismatch")

    # ---------- 5b. 核定配对自身候选列不等 / 含 NULL ----------
    ap_price = Path(tmp) / "ap_price.csv"
    ap_price.write_text(
        "行号,线路号,吨位,里程段\n"
        "P1,R1,30T,短途\nP2,R1,20T,长途\n",
        encoding="utf-8",
    )
    ap_p = upload(conn, "p", ap_price)
    ap_flow = Path(tmp) / "ap_flow.csv"
    ap_flow.write_text(
        "运单号,线路号,核定行号,吨位,里程段\n"
        "W1,R1,P1,31T,短途\n"      # 吨位文本不一致
        "W2,R1,P2,20T,\n",         # 里程段为 NULL
        encoding="utf-8",
    )
    ap_t = upload(conn, "t", ap_flow)
    ap_r = solver.solve(conn, ap_t["version_id"], ap_p["version_id"],
                        [c for c in ap_p["candidates"] if c in set(ap_t["candidates"])])
    ap_types = {r["type"] for r in ap_r["reasons"]} if not ap_r["solvable"] else set()
    check("核定配对候选列不一致判定无解", not ap_r["solvable"]
          and "approved_value_mismatch" in ap_types, str(ap_types))
    check("核定配对 NULL 判定无解", "approved_null" in ap_types, str(ap_types))

    # ---------- 6. 换版与旧条件、上传失败回滚 ----------
    sid = db.save_solution(conn, t_meta["version_id"], p_meta["version_id"],
                           report["subset"], True, report)
    conn.commit()
    before_current = db.get_current(conn)
    # 构造一个非法 CSV（重复价目行号），上传应整体回滚
    bad_csv = Path(tmp) / "bad_price.csv"
    bad_csv.write_text(
        "行号,线路号,吨位\nP001,R001,30T\nP001,R001,20T\n", encoding="utf-8"
    )
    header, rows = db.parse_csv_text(bad_csv.read_text(encoding="utf-8"))
    rolled_back = False
    try:
        db.create_version(conn, "p", bad_csv.name, header, rows)
        conn.commit()
    except db.AppError as exc:
        conn.rollback()
        rolled_back = True
        print(f"[INFO] 预期内的上传失败：{exc}")
    check("重复行号上传被拒绝并回滚", rolled_back)
    check("回滚后当前版本指针不变", db.get_current(conn) == before_current)
    old = db.get_solution(conn, sid)
    check("旧求解条件在失败后仍可取用", old["subset"] == report["subset"])

    # 合法换版：旧记录相对新当前版本变为 stale
    new_p = upload(conn, "p", samples / "sample_price_list.csv")
    cur = db.get_current(conn)
    check("换版后指针更新", cur["p"] == new_p["version_id"])
    stale = (old["t_version"] != cur["t"]) or (old["p_version"] != cur["p"])
    check("旧条件相对新版本被标记为需重新核准", stale)

    # 历史版本可回切
    db.set_current(conn, "p", p_meta["version_id"])
    conn.commit()
    cur2 = db.get_current(conn)
    check("可回切到旧版本", cur2["p"] == p_meta["version_id"])

    # ---------- 7. 超过 12 个候选列被拒绝 ----------
    many_cols = ["行号", "线路号"] + [f"列{i}" for i in range(13)]
    line1 = ",".join(many_cols)
    line2 = ",".join(["P1", "R1"] + ["x"] * 13)
    many_path = Path(tmp) / "many.csv"
    many_path.write_text(line1 + "\n" + line2 + "\n", encoding="utf-8")
    header, rows = db.parse_csv_text(many_path.read_text(encoding="utf-8"))
    rejected = False
    try:
        db.create_version(conn, "p", many_path.name, header, rows)
        conn.commit()
    except db.AppError as exc:
        conn.rollback()
        rejected = True
        print(f"[INFO] 预期内的列数限制：{exc}")
    check("超过 12 个候选列被拒绝", rejected)

    # ---------- 8. Flask 测试客户端：上传/求解/页面链路 ----------
    os.environ["APP_DB_PATH"] = os.path.join(tmp, "web.sqlite3")
    # 延迟导入以便环境变量生效
    from app import web as web_module  # noqa: E402
    web_module.DB_PATH = os.environ["APP_DB_PATH"]
    client = web_module.app.test_client()

    page = client.get("/")
    check("首页 200", page.status_code == 200)

    def post_upload(kind, path):
        with open(path, "rb") as fh:
            return client.post(
                f"/upload/{kind}",
                data={"file": (fh, path.name)},
                content_type="multipart/form-data",
                follow_redirects=True,
            )

    r1 = post_upload("t", samples / "sample_billing_flow.csv")
    r2 = post_upload("p", samples / "sample_price_list.csv")
    check("网页上传两表成功", r1.status_code == 200 and r2.status_code == 200
          and "候选列 4 个".encode() in r2.data)

    r3 = client.post("/solve", follow_redirects=False)
    check("求解请求 302 跳转到记录页", r3.status_code == 302
          and "/solutions/" in r3.headers["Location"])
    detail = client.get(r3.headers["Location"])
    check("记录详情页含 ON 条件", b"t.route = p.route" in detail.data
          and "附加列最少".encode() in detail.data)

    r4 = client.post("/verify", data={"candidate": ["吨位", "里程段"]},
                     follow_redirects=True)
    check("手工校验页展示未通过", r4.status_code == 200
          and "未通过".encode() in r4.data)

    # 换版后查看旧记录出现重新核准提示
    post_upload("p", samples / "nosolution_price_list.csv")
    detail2 = client.get(r3.headers["Location"])
    check("换版后旧记录显示重新核准提示", "重新核准".encode() in detail2.data)

    # 无解样例网页链路
    post_upload("t", samples / "nosolution_billing_flow.csv")
    r5 = client.post("/solve", follow_redirects=True)
    check("无解时页面展示原因", r5.status_code == 200
          and "无解".encode() in r5.data
          and "P999".encode() in r5.data)

    # 样例下载
    r6 = client.get("/samples/flow.csv")
    check("样例下载 200", r6.status_code == 200 and "运单号".encode() in r6.data)

    conn.close()
    print("\n" + ("=" * 50))
    if FAILURES:
        print(f"自测失败 {len(FAILURES)} 项：{FAILURES}")
        return 1
    print("全部自测通过")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        sys.exit(2)
