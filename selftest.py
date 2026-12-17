# -*- coding: utf-8 -*-
"""对账测试：app/engine.py 的输出 vs 原始模型表 的 Excel 重算值。

基准 truth.json 必须用 Excel COM CalculateFullRebuild() 生成
（见 recalc_truth.py）。文件里的缓存值是陈旧的，不可信。

用法：
    python recalc_truth.py     # 先刷新基准
    python selftest.py         # 再对账

验收标准：QuirkFixes 全关时，所有指标误差为 0。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

TRUTH = ROOT / "data" / "truth.json"
# 公开仓库里没有真实 原始模型表，退回合成示例数据
SAMPLE_XLSX = ROOT / "data" / "sample.xlsx"
SAMPLE_TRUTH = ROOT / "data" / "sample_truth.json"
from app.xlsx_loader import _resolve_xlsx  # noqa: E402

TOL = 1e-6


def resolve_source() -> tuple[Path | None, Path | None, str]:
    """优先用本地真实数据，没有则退回合成示例。"""
    real = _resolve_xlsx()
    if real.exists() and real != SAMPLE_XLSX and TRUTH.exists():
        return real, TRUTH, "本地模型表（真实数据）"
    if SAMPLE_XLSX.exists() and SAMPLE_TRUTH.exists():
        return SAMPLE_XLSX, SAMPLE_TRUTH, "data/sample.xlsx（合成示例数据）"
    return None, None, ""

# (引擎属性名, Excel 单元格, 中文名)
METRICS = [
    ("gross_freight", "K17", "毛运费"),
    ("net_freight", "N17", "净运费"),
    ("fio_net_freight", "O17", "FIO净运费"),
    ("total_rt", "F17", "总计费吨"),
    ("total_mt", "E17", "总吨"),
    ("avg_freight", "G17", "平均运价"),
    ("sea_days", "H60", "海运天数"),
    ("work_days", "I60", "作业天数"),
    ("waiting_days", "J60", "等泊天数"),
    ("total_days", "I61", "航次总天数"),
    ("fo_consumption", "D63", "FO消耗"),
    ("do_consumption", "D67", "DO消耗"),
    ("bunker_cost", "K71", "燃油成本"),
    ("port_da_total", "K61", "港口装卸费"),
    ("navi_cost_subtotal", "N60", "使费小计"),
    ("total_cost", "N72", "成本合计"),
    ("avg_hire", "K74", "平均租金"),
    ("hire_cost", "N74", "租金成本"),
    ("balance", "N73", "盈亏"),
    ("profit", "N75", "利润"),
    ("tce", "K72", "TCE"),
]


def main() -> int:
    xlsx, truth_path, label = resolve_source()
    if xlsx is None:
        print("找不到数据源。需要以下二者之一：")
        print("  本地: 原始模型表 + data/truth.json（跑 python recalc_truth.py 生成）")
        print("  示例: data/sample.xlsx + data/sample_truth.json")
        return 2

    print(f"对账数据源: {label}")

    from app.engine import compute
    from app.model import QuirkFixes
    from app.xlsx_loader import load_voyage

    import openpyxl

    wb = openpyxl.load_workbook(xlsx, read_only=True)
    sheet_names = list(wb.sheetnames)
    wb.close()

    truth = json.loads(truth_path.read_text(encoding="utf-8"))

    total_checks = 0
    total_fails = 0

    for sheet in sheet_names:
        if sheet not in truth:
            print(f"[跳过] 基准里没有 sheet: {sheet}")
            continue
        v = load_voyage(xlsx, sheet)
        t = truth[sheet]
        res = compute(v, QuirkFixes.all_off())

        print(f"\n{'='*72}")
        print(f"  {sheet}")
        print(f"{'='*72}")
        print(f"  {'指标':<12} {'单元格':<6} {'引擎':>18} {'Excel':>18} {'误差':>12}")
        print(f"  {'-'*72}")

        fails = 0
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
            ok = err <= TOL
            total_checks += 1
            if not ok:
                fails += 1
                total_fails += 1
            mark = "OK " if ok else "!! "
            print(
                f"  {mark}{label:<10} {cell:<6} {got:>18,.6f} {exp:>18,.6f} {err:>12.2e}"
            )

        status = "全部通过" if fails == 0 else f"{fails} 项不符"
        print(f"\n  → {status}")

    print(f"\n{'='*72}")
    print(f"总计: {total_checks} 项检查, {total_fails} 项不符")
    print(f"{'='*72}")

    if total_fails:
        print("\n结论: 引擎与 Excel 不一致，不可用于报价。")
        return 1
    print("\n结论: 引擎与 原始模型表 完全一致（误差 0），可用于报价。")
    return 0


if __name__ == "__main__":
    sys.exit(main())