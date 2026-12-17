# -*- coding: utf-8 -*-
"""阶段 1 关卡：验证「Excel → SQLite → 引擎」这条链路没有改变任何数字。

selftest.py 验证的是「xlsx 直读 → 引擎」与 Excel 一致。
本测试验证的是「xlsx → SQLite → 引擎」与 Excel 一致。
两者都必须误差 0 —— 否则说明迁移过程改坏了口径。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

TRUTH = ROOT / "data" / "truth.json"
TOL = 1e-6

from selftest import METRICS  # 复用同一套指标定义


def main() -> int:
    if not TRUTH.exists():
        print(f"缺少 {TRUTH}，请先跑 python recalc_truth.py")
        return 2

    # 用独立临时库，**不碰生产库** ——
    # 本测试要删库重建，若直接操作 data/chartering.db 会抹掉用户数据。
    import tempfile

    from app import db as database

    tmp = Path(tempfile.mkdtemp(prefix="ce_mig_"))
    database.DB_PATH = tmp / "mig.db"
    database.DATABASE_URL = f"sqlite:///{database.DB_PATH}"
    database.engine.dispose()
    database.engine = database._make_engine()
    database.SessionLocal.configure(bind=database.engine)

    import import_xlsx
    from app import models
    from app import repo
    from app.engine import compute
    from app.xlsx_loader import load_all

    database.init_db()

    # 确保有 owner
    with database.session_scope() as db:
        from app.auth import create_user

        if db.query(models.User).count() == 0:
            create_user(db, "test", "test")

    import_xlsx.import_workbook(verbose=False)

    truth = json.loads(TRUTH.read_text(encoding="utf-8"))

    # 名字 → 数据库航线
    with database.session_scope() as db:
        db_voyages = {v.name: v for v in db.query(models.Voyage).all()}
        xlsx_voyages = {v.name: v for v in load_all()}

    print("=" * 78)
    print("阶段 1 关卡：xlsx → SQLite → 引擎  vs  Excel")
    print("=" * 78)

    total, fails = 0, 0
    for name, xv in xlsx_voyages.items():
        if name not in db_voyages:
            print(f"[跳过] 数据库里没有 {name}")
            continue
        if name not in truth:
            print(f"[跳过] truth 里没有 {name}")
            continue

        t = truth[name]
        with database.session_scope() as db:
            dv = db.query(models.Voyage).filter_by(name=name).first()
            pyd = repo.voyage_to_pydantic(dv, db)

        res = compute(pyd)

        # 先验证 pydantic 对象与 xlsx 直读的对象逐字段等价
        diffs = _compare_voyage(xv, pyd)
        if diffs:
            print(f"\n!! {name}: 迁移后字段与 xlsx 直读不一致")
            for d in diffs[:10]:
                print("   ", d)
            fails += len(diffs)

        print(f"\n--- {name} ---")
        row_fails = 0
        for attr, cell, label in METRICS:
            got = getattr(res, attr)
            raw = t.get(cell)
            if raw is None:
                continue
            try:
                exp = float(raw)
            except (TypeError, ValueError):
                continue
            err = abs(got - exp)
            total += 1
            if err > TOL:
                row_fails += 1
                fails += 1
                print(f"  !! {label:<10} {cell:<6} 引擎 {got:>18,.6f}  Excel {exp:>18,.6f}")

        if row_fails == 0:
            print("  全部 21 项指标误差 0")

    print("\n" + "=" * 78)
    print(f"总计 {total} 项检查，{fails} 项不符")
    print("=" * 78)
    if fails:
        print("结论: 迁移改变了计算结果，不可接受。")
        return 1
    print("结论: SQLite 迁移未改变任何数字，可继续。")
    return 0


def _compare_voyage(a, b, _path="") -> list[str]:
    """逐字段比较两个 Voyage 对象。"""
    diffs: list[str] = []

    def cmp(field: str, va, vb):
        if va != vb:
            diffs.append(f"{_path}{field}: xlsx={va!r} db={vb!r}")

    cmp("name", a.name, b.name)
    cmp("start_port", a.start_port, b.start_port)

    for i, (ca, cb) in enumerate(zip(a.cargo_lines, b.cargo_lines)):
        for f in ("cargo", "mt", "rt", "freight", "liner_in", "liner_out",
                  "comm", "load_port", "disch_port"):
            cmp(f"cargo[{i}].{f}", getattr(ca, f), getattr(cb, f))

    for i, (pa, pb) in enumerate(zip(a.port_calls, b.port_calls)):
        for f in ("name", "kind", "distance_nm", "ld_rate", "waiting",
                  "port_da", "draft_correction"):
            cmp(f"port[{i}].{f}", getattr(pa, f), getattr(pb, f))

    for f in ("dwt", "grt", "draft", "max_draft", "tpc", "built_year",
              "speed_ballast", "speed_laden",
              "fo_idle", "fo_port", "fo_ballast", "fo_laden",
              "do_idle", "do_port", "do_ballast", "do_laden"):
        cmp(f"vessel.{f}", getattr(a.vessel, f), getattr(b.vessel, f))

    for f in ("on_off_svy", "supercargo", "pi_daily", "ilohc", "cve_daily",
              "weather_routing", "war_risk_prem", "crew_bonus",
              "misc_per_rt", "dunnage", "cargo_claim_per_rt"):
        cmp(f"navi.{f}", getattr(a.navi, f), getattr(b.navi, f))

    for f in ("rate_1", "days_1", "rate_2", "commission", "deduction_2"):
        cmp(f"hire.{f}", getattr(a.hire, f), getattr(b.hire, f))

    for f in ("fo_price", "do_price"):
        cmp(f"bunkers.{f}", getattr(a.bunkers, f), getattr(b.bunkers, f))

    return diffs


if __name__ == "__main__":
    sys.exit(main())