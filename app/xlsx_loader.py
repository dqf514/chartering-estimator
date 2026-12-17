# -*- coding: utf-8 -*-
"""从 原始模型表 读取输入，构造 Voyage 对象。

只读输入区（行 9..16 货源、20..28 港口、31..35 船舶、47..58 修正、73..74 租船、
63/67 油价），**不读公式区**。计算全部由 engine.py 完成。

注意：原始模型表 必须只读，永不修改。
"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Optional

import openpyxl

from .model import (
    BunkerPrice,
    CargoLine,
    Hire,
    PortCall,
    Voyage,
    VoyageNaviCost,
    Vessel,
)

import os


def _resolve_xlsx() -> Path:
    """定位原始模型工作簿。

    优先级：环境变量 CHARTERING_XLSX > 项目根目录的 voyage_model.xlsx
    > data/sample.xlsx（仓库自带的合成示例）。

    这样代码里不出现任何具体的业务文件名；
    用户把自己的模型表命名为 voyage_model.xlsx，或设 CHARTERING_XLSX 指过去。
    """
    root = Path(__file__).resolve().parent.parent
    env = os.environ.get("CHARTERING_XLSX")
    if env:
        p = Path(env)
        if p.is_absolute():
            return p
        return root / p

    cand = root / "voyage_model.xlsx"
    if cand.exists():
        return cand
    return root / "data" / "sample.xlsx"


DEFAULT_XLSX = _resolve_xlsx()

# 港口装卸率不在代码里硬编码 —— 免费公开源没有这类数据，
# 各港口的经验值由用户在「主数据 → 港口」页维护，存在本地数据库里。
# 需要取用时调 app.intel.ai_fallback.baseline_port_rates()。


def _num(ws, cell, default: float = 0.0) -> float:
    v = ws[cell].value
    if v is None or v == "" or isinstance(v, str):
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _str(ws, cell, default: str = "") -> str:
    v = ws[cell].value
    return str(v).strip() if v is not None else default


def _date(ws, cell) -> Optional[date]:
    v = ws[cell].value
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return None


def load_voyage(xlsx: Path | str = DEFAULT_XLSX, sheet: Optional[str] = None) -> Voyage:
    """从工作簿读取一条航线。sheet=None 时读第一个 sheet。"""
    wb = openpyxl.load_workbook(xlsx, data_only=True, read_only=True)
    try:
        ws = wb[sheet] if sheet else wb.worksheets[0]
        name = ws.title

        # ---- 货源 行 9..16 ----
        cargo_lines: list[CargoLine] = []
        for r in range(9, 17):
            cl = CargoLine(
                cargo=_str(ws, f"D{r}"),
                mt=_num(ws, f"E{r}"),
                rt=_num(ws, f"F{r}"),
                freight=_num(ws, f"G{r}"),
                liner_in=_num(ws, f"H{r}"),
                liner_out=_num(ws, f"I{r}"),
                comm=_num(ws, f"J{r}"),
                load_port=_str(ws, f"L{r}"),
                disch_port=_str(ws, f"M{r}"),
            )
            # 只有填了计费吨的行才算有效货源
            if cl.rt > 0 or cl.mt > 0:
                cargo_lines.append(cl)

        # ---- 港口 行 20..28 ----
        # 关键：必须**保持行号对齐**，不能跳过空行后压缩列表。
        # Excel 的 I48 = J20、J48 = K20 是逐行硬引用，行 23 为空但行 24(sgp) 有效，
        # 若压缩列表会让所有后续港口错位一格（丢掉 sgp 的 0.5 天等泊）。
        port_calls: list[PortCall] = []
        for r in range(20, 29):
            pname = _str(ws, f"D{r}")
            dist = _num(ws, f"F{r}")
            ld = _num(ws, f"I{r}")
            wait = _num(ws, f"K{r}")
            da = _num(ws, f"L{r}")
            port_calls.append(
                PortCall(
                    name=pname,
                    kind=_str(ws, f"C{r}") or "",  # type: ignore[arg-type]
                    distance_nm=dist,
                    ld_rate=ld,
                    waiting=wait,
                    port_da=da,
                )
            )

        # ---- 船舶 ----
        vessel = Vessel(
            name=_str(ws, "C6") or _str(ws, "D6"),
            dwt=_num(ws, "D31", 64400),
            grt=_num(ws, "H31", 39600),
            draft=_num(ws, "D32", 13),
            max_draft=_num(ws, "D33", 11),
            tpc=_num(ws, "D34", 62),
            bunker_capacity=_num(ws, "H34", 700),
            constant=_num(ws, "H35", 300),
            built_year=int(_num(ws, "J33", 2016)),
            loa=_num(ws, "H32", 199.99),
            speed_idle=_num(ws, "M32", 1.5),
            speed_fo_port=_num(ws, "M33", 3.0),
            speed_ballast=_num(ws, "K34", 12.5),
            speed_laden=_num(ws, "K35", 12.0),
            fo_idle=_num(ws, "M32", 0.1),
            fo_port=_num(ws, "M33", 3.0),
            fo_ballast=_num(ws, "M34", 20.0),
            fo_laden=_num(ws, "M35", 20.5),
            do_idle=_num(ws, "N32", 0.1),
            do_port=_num(ws, "N33", 0.1),
            do_ballast=_num(ws, "N34", 0.1),
            do_laden=_num(ws, "N35", 0.1),
        )

        # ---- 租船 ----
        # 注意：佣金写死 0.0375，**不要**去读 F73。
        # F73 = E73-(E73*3.75%) 是派生公式格，不是输入格。
        # 之前写成 `_num(ws,"F73") and 0.0375`，在文件没有缓存值时
        # 会得到 0.0，导致佣金被静默清零（rate_1 不扣佣、rate_2 扣佣）。
        hire = Hire(
            rate_1=_num(ws, "E73", 25000),
            days_1=_num(ws, "G73", 65),
            rate_2=_num(ws, "E74", 25000),
            commission=0.0375,
            commission_2=0.0375,
            deduction_2=_num(ws, "L74", 0.0),
        )

        # ---- 油价 ----
        # K63 = SUMPRODUCT(I63:I66, J63:J66)：行 63..66 是 4 个加油港，各有数量与单价。
        # 本表只有行 63 填了值，但必须按向量读取。
        fo_stops: list[tuple[str, float]] = []
        do_stops: list[tuple[str, float]] = []
        for i, r in enumerate(range(63, 67)):
            port = _str(ws, f"H{r}") or ""
            fo_p = _num(ws, f"J{r}")
            do_p = _num(ws, f"J{r + 4}")
            if fo_p:
                fo_stops.append((port or f"FO-{i+1}", fo_p))
            if do_p:
                do_stops.append((port or f"DO-{i+1}", do_p))
        if not fo_stops:
            fo_stops = [("SINGAPORE", 850.0)]
        if not do_stops:
            do_stops = [("SINGAPORE", 1000.0)]

        bunkers = BunkerPrice(
            fo_stops=fo_stops,
            do_stops=do_stops,
            fo_prebought=[_num(ws, f"I{r}") for r in (64, 65, 66)],
            do_prebought=[_num(ws, f"I{r}") for r in (68, 69, 70)],
            fo_received=[_num(ws, f"E{r}") for r in (79, 80, 81)],
            fo_bod=_num(ws, "E82"),
            fo_bor=_num(ws, "E83"),
            do_received=[_num(ws, f"F{r}") for r in (79, 80, 81)],
            do_bod=_num(ws, "F82"),
            do_bor=_num(ws, "F83"),
        )

        # ---- 航次使费 ----
        navi = VoyageNaviCost(
            on_off_svy=_num(ws, "N47", 750),
            supercargo=_num(ws, "N48", 10000),
            pi_daily=33.5,
            ilohc=_num(ws, "N50", 5000),
            cve_daily=1250.0 / 30,
            weather_routing=_num(ws, "N52", 975),
            war_risk_prem=_num(ws, "N53", 70000),
            crew_bonus=_num(ws, "N54", 10000),
            misc_per_rt=0.2,
            presling=_num(ws, "N56", 0.0),
            dunnage=_num(ws, "N57", 5000),
            cargo_claim_per_rt=0.2,
        )

        start = _date(ws, "D36") or date.today()

        return Voyage(
            name=name,
            start_date=start,
            start_port=_str(ws, "B47", "ST"),
            vessel=vessel,
            cargo_lines=cargo_lines,
            port_calls=port_calls,
            hire=hire,
            bunkers=bunkers,
            navi=navi,
        )
    finally:
        wb.close()


def load_all(xlsx: Path | str = DEFAULT_XLSX) -> list[Voyage]:
    """读取工作簿全部 sheet。用于 selftest。"""
    wb = openpyxl.load_workbook(xlsx, data_only=True, read_only=True)
    names = list(wb.sheetnames)
    wb.close()
    return [load_voyage(xlsx, n) for n in names]