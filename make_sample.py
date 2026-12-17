# -*- coding: utf-8 -*-
"""生成合成示例数据 data/sample.xlsx。

**做法**：以真实工作簿为模板，**保留全部公式**，只替换敏感值。
手工重建 92 行交叉引用的工作簿必然出错（已验证过），所以必须走模板路线。

**敏感词表放在 data/sanitize_map.json，该文件已被 .gitignore 排除。**
本脚本本身不含任何真实船名/港口名，可以安全公开。

用法:
    # 首次：生成词表模板（手工填入真实名称）
    python make_sample.py --init-map
    # 生成示例
    python make_sample.py
    # 然后用 Excel 重算生成对账基准
    python recalc_truth_sample.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "data" / "sample.xlsx"
MAP_FILE = ROOT / "data" / "sanitize_map.json"
SHEET_MAP_FILE = ROOT / "data" / "sheet_map.json"

# 词表模板 —— 结构示例，不含真实名称
MAP_TEMPLATE = {
    "_说明": "把真实名称映射到无意义代号。键大小写不敏感、整词匹配。",
    "_用法": "python make_sample.py --init-map 会生成此文件，填好后重跑。",
    "text_map": {
        "真实船名": "SAMPLE VOYAGER",
        "真实港口甲": "port-alpha",
        "真实港口乙": "port-beta",
        "真实货种甲": "cargo-a",
    },
    "sheet_map": {
        "原sheet名甲": "SAMPLE-A",
        "原sheet名乙": "SAMPLE-B",
    },
    "source_xlsx": "原始模型表",
}

# 数字扰动系数。None = 保持不变（速率/油耗改了会让引擎口径漂移）
NUM_SCALE = {
    "D31": 0.98, "H31": 0.97, "D32": 0.99, "D33": 0.98, "D34": 0.97,
    "H34": 0.97, "H35": 0.96,
    "M32": None, "N32": None, "M33": None, "N33": None,
    "K34": None, "M34": None, "K35": None, "M35": None,
    "N34": None, "N35": None,
    "E73": 0.88, "G73": 0.92, "E74": 0.88,
    "J63": 0.73, "J67": 0.90,
    "N47": 0.93, "N48": 0.90, "N50": 0.90, "N52": 0.92,
    "N53": 0.86, "N54": 0.90, "N57": 0.90,
    "E80": 0.95, "E82": 0.94, "E83": 0.95, "F82": 0.94, "F83": 0.95,
    "E87": 0.90,
}

BUILT_YEAR_NEW = 2019


def init_map() -> int:
    """生成词表模板供用户填写。"""
    if MAP_FILE.exists():
        print(f"词表已存在: {MAP_FILE}")
        return 1
    MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
    MAP_FILE.write_text(
        json.dumps(MAP_TEMPLATE, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"已生成词表模板: {MAP_FILE}")
    print("请填入真实的船名/港口名/货种名 → 代号映射，然后重跑 python make_sample.py")
    print("⚠ 该文件已被 .gitignore 排除，不会进入仓库")
    return 0


def build() -> int:
    if not MAP_FILE.exists():
        print(f"缺少词表 {MAP_FILE}")
        print("先跑: python make_sample.py --init-map")
        return 1

    cfg = json.loads(MAP_FILE.read_text(encoding="utf-8"))
    text_map: dict[str, str] = cfg.get("text_map", {})
    sheet_map: dict[str, str] = cfg.get("sheet_map", {})
    src_name = cfg.get("source_xlsx", "原始模型表")
    src = ROOT / src_name

    if not src.exists():
        print(f"缺少模板 {src}")
        return 1

    import openpyxl

    wb = openpyxl.load_workbook(src, data_only=False)

    # ---- 数字扰动 ----
    for ws in wb.worksheets:
        for r in range(9, 17):          # 货源
            for col, f in (("E", 0.93), ("F", 0.93), ("G", 1.02)):
                cell = ws[f"{col}{r}"]
                if isinstance(cell.value, (int, float)):
                    cell.value = round(float(cell.value) * f, 2)

        for r in range(20, 29):         # 港口
            for col, f in (("F", 0.95), ("I", 0.97), ("K", 1.0), ("L", 0.92)):
                cell = ws[f"{col}{r}"]
                if isinstance(cell.value, (int, float)):
                    cell.value = round(float(cell.value) * f, 2)

        for ref, factor in NUM_SCALE.items():
            if factor is None:
                continue
            cell = ws[ref]
            if isinstance(cell.value, (int, float)):
                cell.value = round(float(cell.value) * factor, 2)

        j33 = ws["J33"]
        if isinstance(j33.value, (int, float)):
            j33.value = BUILT_YEAR_NEW

    # ---- 文本替换 ----
    # 整词匹配、大小写不敏感；长词优先，避免短词误伤
    compiled = [
        (
            re.compile(r"(?<![A-Za-z])" + re.escape(k) + r"(?![A-Za-z])", re.I),
            v,
        )
        for k, v in sorted(text_map.items(), key=lambda kv: -len(kv[0]))
    ]

    for ws in wb.worksheets:
        for row in ws.iter_rows(min_row=1, max_row=92, max_col=34):
            for cell in row:
                v = cell.value
                if not isinstance(v, str):
                    continue
                new = v
                for pat, rep in compiled:
                    new = pat.sub(rep, new)
                if new != v:
                    cell.value = new

    # ---- 重命名 sheet ----
    for old, new in sheet_map.items():
        if old in wb.sheetnames:
            wb[old].title = new

    OUT.parent.mkdir(parents=True, exist_ok=True)
    wb.save(OUT)

    print(f"已生成合成示例: {OUT}")
    print("  · 公式全部保留，仅替换敏感值")
    print(f"  · 文本替换规则 {len(compiled)} 条，sheet 改名 {len(sheet_map)} 个")
    print("  · 下一步: python recalc_truth_sample.py 生成对账基准")
    return 0


if __name__ == "__main__":
    if "--init-map" in sys.argv:
        sys.exit(init_map())
    sys.exit(build())