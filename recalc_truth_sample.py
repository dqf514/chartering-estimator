# -*- coding: utf-8 -*-
"""用 Excel 重算 data/sample.xlsx，生成 data/sample_truth.json 对账基准。

用法: python recalc_truth_sample.py
需要: 本机装有 Microsoft Excel + pywin32
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "data" / "sample.xlsx"
OUT = ROOT / "data" / "sample_truth.json"
MAX_ROW, MAX_COL = 92, 34


def main() -> int:
    if not SRC.exists():
        print(f"缺少 {SRC}，先跑 python make_sample.py")
        return 2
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
        wb = xl.Workbooks.Open(str(SRC.resolve()), UpdateLinks=0, ReadOnly=True)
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

    OUT.write_text(json.dumps(truth, default=str, ensure_ascii=False), encoding="utf-8")
    print(f"已生成 {OUT}（{len(truth)} 个 sheet）")
    for name in truth:
        print(f"  - {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())