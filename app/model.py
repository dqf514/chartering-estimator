# -*- coding: utf-8 -*-
"""数据模型：航线 / 货源 / 船舶 / 港口 / 取数结果。

设计原则：engine.py 只吃这些数据结构，不做任何 I/O。
"""
from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


class Provenance(str, Enum):
    """数字的来源档次。报价单上必须显式标注，抓取失败绝不允许冒充实测值。"""

    FETCHED = "fetched"    # ① 实测抓取：有 URL 和时间戳
    BASELINE = "baseline"  # ② 内置基准：来自用户 Excel 或内置基线表
    AI = "ai"              # ③ AI 推断：必须附理由和置信度
    MANUAL = "manual"      # 用户手工输入
    DEFAULT = "default"    # 系统默认值，未经核实


class SourceNote(BaseModel):
    """一个数字的来源说明。"""

    key: str
    label: str
    value: Any = None
    unit: str = ""
    provenance: Provenance = Provenance.DEFAULT
    source_name: str = ""
    source_url: str = ""
    fetched_at: Optional[datetime] = None
    note: str = ""
    confidence: float | None = None   # 仅 AI 推断项使用，0~1
    is_estimate: bool = False         # True = 参考价，非实测

    def provenance_cn(self) -> str:
        return {
            Provenance.FETCHED: "① 实测抓取",
            Provenance.BASELINE: "② 内置基准",
            Provenance.AI: "③ AI 推断",
            Provenance.MANUAL: "手工输入",
            Provenance.DEFAULT: "默认值",
        }[self.provenance]


class CargoLine(BaseModel):
    """一行货（对应 Excel 行 9..16）。"""

    cargo: str = ""
    mt: float = 0.0                 # 实际吨 E 列
    rt: float = 0.0                 # 计费吨 W/M F 列
    freight: float = 0.0            # 运价 G 列
    liner_in: float = 0.0           # H 列
    liner_out: float = 0.0          # I 列
    comm: float = 0.0               # 佣金 J 列
    load_port: str = ""             # L 列
    disch_port: str = ""            # M 列


class PortCall(BaseModel):
    """港口挂靠行（对应 Excel 行 20..28 输入区 + 行 47..59 排程区）。"""

    name: str = ""
    kind: Literal["", "LDG", "BB", "DISCHG"] = ""
    distance_nm: float = 0.0        # F 列
    ld_rate: float = 0.0            # I 列 装卸率 mt/天
    waiting: float = 0.0            # K 列 等泊天
    port_da: float = 0.0            # L 列 港口装卸费
    draft_correction: float = 0.5   # 航速修正，对应原表 L47..L58（本表恒为 0.5）
    workg_override: Optional[float] = None  # 覆盖自动计算的作业天数


class Vessel(BaseModel):
    """船舶主数据（对应 Excel 行 31..35、32..35 的油耗/速率参数）。"""

    name: str = ""
    dwt: float = 64400.0
    grt: float = 39600.0
    draft: float = 13.0
    max_draft: float = 11.0
    tpc: float = 62.0
    bunker_capacity: float = 700.0
    constant: float = 300.0
    built_year: int = 2016
    loa: float = 199.99  # 注意：此处曾误用西里尔字母 а (U+0430)，已修正

    # 速率（节）参数 —— 对应 Excel K34/K35（基准航速，实际还要减 L 列修正）
    speed_idle: float = 1.5      # 停泊主机
    speed_fo_port: float = 3.0   # 港内机动（M33，实为油耗参数，见下）
    speed_ballast: float = 12.5  # 压载基准航速（Excel K34）
    speed_laden: float = 12.0    # 满载基准航速（Excel K35）

    # 油耗参数（t/天）—— 对应 Excel M32..M35 / N32..N35
    fo_idle: float = 0.1         # M32 停泊
    fo_port: float = 3.0         # M33 港内机动
    fo_ballast: float = 20.0     # M34 压载航行
    fo_laden: float = 20.5       # M35 满载航行
    do_idle: float = 0.1         # N32
    do_port: float = 0.1         # N33
    do_ballast: float = 0.1      # N34
    do_laden: float = 0.1        # N35

    model_config = {"populate_by_name": True}


class Hire(BaseModel):
    """租船条款（对应 Excel 行 73..74）。"""

    rate_1: float = 25000.0   # E73
    days_1: float = 65.0      # G73
    rate_2: float = 25000.0   # E74
    commission: float = 0.0375  # 佣金比例
    commission_2: float = 0.0375
    deduction_2: float = 0.0  # L74


class BunkerPrice(BaseModel):
    """油价与加油计划（对应 Excel 行 63..70 的加油台账）。

    关键：K63 = SUMPRODUCT(I63:I66, J63:J66) 是**向量点积** ——
    行 63..66 是多个加油港，每个港有自己的加油量(I列)和单价(J列)，
    不是单一油价。第一行 I63 = D63 − I64 是「到港时需补充的量」。
    """

    # 加油计划：[(港口名, 单价), ...] 最多 4 行（对应 I63:I66）
    fo_stops: list[tuple[str, float]] = Field(
        default_factory=lambda: [("SINGAPORE", 850.0)]
    )
    do_stops: list[tuple[str, float]] = Field(
        default_factory=lambda: [("SINGAPORE", 1000.0)]
    )

    # 已在某港加过的量（I64 等），会从总需求里扣除
    fo_prebought: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    do_prebought: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])

    # 兼容旧字段
    @property
    def fo_price(self) -> float:
        return self.fo_stops[0][1] if self.fo_stops else 850.0

    @property
    def do_price(self) -> float:
        return self.do_stops[0][1] if self.do_stops else 1000.0

    # 台账 E78..E92（独立于 K63/K67 的另一套核算，用于对账实际耗油）
    fo_received: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    fo_bod: float = 0.0
    fo_bor: float = 0.0
    do_received: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    do_bod: float = 0.0
    do_bor: float = 0.0


class VoyageNaviCost(BaseModel):
    """航次固定使费（对应 Excel 行 47..58 的 N 列）。"""

    on_off_svy: float = 750.0        # N47
    supercargo: float = 10000.0      # N48
    pi_daily: float = 33.5           # N49 = 33.5 * 天数
    ilohc: float = 5000.0            # N50
    cve_daily: float = 1250.0 / 30   # N51 = (1250/30) * 天数
    weather_routing: float = 975.0   # N52
    war_risk_prem: float = 70000.0   # N53
    crew_bonus: float = 10000.0      # N54
    misc_per_rt: float = 0.2         # N55 = 计费吨 * 0.2
    presling: float = 0.0            # N56
    dunnage: float = 5000.0          # N57
    cargo_claim_per_rt: float = 0.2  # N58 = 计费吨 * 0.2（与 MISC 重复）


class Voyage(BaseModel):
    """一条完整航线。"""

    name: str = "新航次"
    start_date: date = Field(default_factory=date.today)
    start_port: str = "ST"

    vessel: Vessel = Field(default_factory=Vessel)
    cargo_lines: list[CargoLine] = Field(default_factory=list)
    port_calls: list[PortCall] = Field(default_factory=list)
    hire: Hire = Field(default_factory=Hire)
    bunkers: BunkerPrice = Field(default_factory=BunkerPrice)
    navi: VoyageNaviCost = Field(default_factory=VoyageNaviCost)

    # 货量台账 H63..H70（SINGAPORE 加油量等）
    bunker_ports: list[str] = Field(default_factory=lambda: ["SINGAPORE"])
    bunker_qty: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0, 0.0])


class QuirkFixes(BaseModel):
    """原始模型表 4 处口径问题的修正开关。默认全关 = 与原表完全一致。"""

    drop_first_leg_days: bool = False   # #1 首港航段天数未剔除
    dedupe_port_da: bool = False        # #2 PORT D/A 重复计入
    dedupe_cargo_claim: bool = False    # #3 CARGO CLAIM 重复计入
    use_consumption_curve: bool = False  # #4 固定油耗 → 实际油耗曲线

    @classmethod
    def all_off(cls) -> "QuirkFixes":
        return cls()

    @classmethod
    def all_on(cls) -> "QuirkFixes":
        return cls(
            drop_first_leg_days=True,
            dedupe_port_da=True,
            dedupe_cargo_claim=True,
            use_consumption_curve=True,
        )