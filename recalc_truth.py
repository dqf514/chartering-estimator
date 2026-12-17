# -*- coding: utf-8 -*-
"""用 Excel COM 重算 原始模型表，导出真实值为 data/truth.json。

**为什么必须这么做**：原始模型表 保存时的缓存值是陈旧的
（例：L6 是 N75 的直接引用，但缓存值与重算值不一致）。
所以任何对账都必须以 CalculateFullRebuild() 的结果为准，不能信缓存值。

用法: python recalc_truth.py
需要: 本机装有 Microsoft Excel + pywin32
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# 源工作簿由环境变量指定，代码里不写死业务文件名
SRC = Path(os.environ.get("CHARTERING_XLSX", "voyage_model.xlsx"))
if not SRC.is_absolute():
    SRC = ROOT / SRC
OUT = ROOT / "data" / "truth.json"

MAX_ROW, MAX_COL = 92, 34


def main() -> int:
    try:
        import win32com.client as win32
    except ImportError:
        print("需要 pywin32: pip install pywin32")
        return 2

    from openpyxl.utils import get_column_letter

    xl = win32.DispatchEx("Excel.Application")
    xl.Visible = False
    xl.DisplayAlerts = False
    xl.AskToUpdateLinks = False
    try:
        wb = xl.Workbooks.Open(str(SRC), UpdateLinks=0, ReadOnly=True)
        xl.CalculateFullRebuild()

        truth: dict[str, dict[str, object]] = {}
        for ws in wb.Worksheets:
            d: dict[str, object] = {}
            for r in range(1, MAX_ROW + 1):
                for c in range(1, MAX_COL + 1):
                    v = ws.Cells(r, c).Value
                    if v is not None:
                        d[f"{get_column_letter(c)}{r}"] = v
            truth[ws.Name] = d

        wb.Close(False)
    finally:
        xl.Quit()

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(truth, default=str, ensure_ascii=False), encoding="utf-8")

    n = sum(len(v) for v in truth.values())
    print(f"已导出 {len(truth)} 个 sheet, {n} 个单元格 → {OUT}")
    for name in truth:
        print(f"  - {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())