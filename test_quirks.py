# -*- coding: utf-8 -*-
"""验证 4 个口径修正开关的行为。

- 全关：必须与 Excel 完全一致（由 selftest.py 保证）
- 逐项开：影响方向与量级必须符合预期
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from app.engine import compute
from app.model import QuirkFixes
from app.xlsx_loader import load_all

SWITCHES = [
    ("drop_first_leg_days", "#1 剔除首港航段天数"),
    ("dedupe_port_da", "#2 去重 PORT D/A 重复计入"),
    ("dedupe_cargo_claim", "#3 去重 CARGO CLAIM 重复计入"),
    ("use_consumption_curve", "#4 使用实际油耗曲线"),
]


def main() -> int:
    voyages = load_all()
    ok = True

    print("=" * 78)
    print("口径修正开关验证")
    print("=" * 78)

    for v in voyages:
        base = compute(v, QuirkFixes.all_off())
        print(f"\n--- {v.name} ---")
        print(f"  基准(全关): TCE {base.tce:>12,.2f}   成本 {base.total_cost:>14,.2f}   天数 {base.total_days:>8.2f}")

        for attr, label in SWITCHES:
            kw = {attr: True}
            r = compute(v, QuirkFixes(**kw))
            d_tce = r.tce - base.tce
            d_cost = r.total_cost - base.total_cost
            d_days = r.total_days - base.total_days

            changed = abs(d_tce) > 1e-9 or abs(d_cost) > 1e-9 or abs(d_days) > 1e-9
            flag = "有变化" if changed else "无变化"
            print(
                f"  {label:<28} TCE {d_tce:>+12,.2f}  成本 {d_cost:>+14,.2f}  天数 {d_days:>+8.2f}   [{flag}]"
            )

            # 方向性断言
            if attr == "dedupe_port_da" and d_cost > 1e-9:
                print("      !! 错误：去重后成本不应增加")
                ok = False
            if attr == "dedupe_cargo_claim" and d_cost > 1e-9:
                print("      !! 错误：去重后成本不应增加")
                ok = False
            if attr == "drop_first_leg_days" and d_days > 1e-9:
                print("      !! 错误：剔除航段后天数不应增加")
                ok = False

        # 全开
        all_on = compute(v, QuirkFixes.all_on())
        print(
            f"  {'全部开启':<28} TCE {all_on.tce - base.tce:>+12,.2f}  成本 "
            f"{all_on.total_cost - base.total_cost:>+14,.2f}"
        )
        print(f"      已应用的修正: {', '.join(all_on.fixes_applied) or '(无)'}")

    # 全开时不应有任何警告提示"原始口径"
    print("\n" + "=" * 78)
    v0 = voyages[0]
    r_all = compute(v0, QuirkFixes.all_on())
    if any("原始口径" in w for w in r_all.warnings):
        print("!! 错误：全开修正后仍提示原始口径问题")
        ok = False
    else:
        print("OK 全开修正后不再提示原始口径问题")

    r_off = compute(v0, QuirkFixes.all_off())
    if not any("原始口径" in w for w in r_off.warnings):
        print("!! 错误：全关时未提示口径问题")
        ok = False
    else:
        print("OK 全关时正确提示口径问题")

    print("=" * 78)
    print("结论: 开关行为正确" if ok else "结论: 开关行为有误")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())