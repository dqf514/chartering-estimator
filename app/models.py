# -*- coding: utf-8 -*-
"""SQLAlchemy ORM 模型。

设计原则：**ORM 层只负责存取，不参与计算**。
计算全部由 engine.py 完成，它吃的是 app/model.py 里的 pydantic 对象。
repo.py 负责把 ORM 行转成 pydantic 对象，两边解耦。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 用户


class User(Base):
    """登录用户。用于区分不同人、隔离历史数据。"""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # bcrypt 哈希串（60 字符）。注意：不用 passlib —— 它与 bcrypt 4.x 不兼容。
    password_hash: Mapped[str] = mapped_column(String(128))
    display_name: Mapped[str] = mapped_column(String(64), default="")
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[str] = mapped_column(String(32), default=_now)

    voyages: Mapped[list["Voyage"]] = relationship(
        back_populates="owner", cascade="all, delete-orphan"
    )


# ---------------------------------------------------------------- 主数据
# 这些都可以在「主数据维护」页里改，改完对所有航线生效。


class Vessel(Base):
    """船舶主数据。字段对应 原始模型表 行 31..35 与 K32..N35。"""

    __tablename__ = "vessels"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), index=True)

    dwt: Mapped[float] = mapped_column(Float, default=64400)
    grt: Mapped[float] = mapped_column(Float, default=39600)
    draft: Mapped[float] = mapped_column(Float, default=13.0)
    max_draft: Mapped[float] = mapped_column(Float, default=11.0)
    tpc: Mapped[float] = mapped_column(Float, default=62.0)
    bunker_capacity: Mapped[float] = mapped_column(Float, default=700.0)
    constant: Mapped[float] = mapped_column(Float, default=300.0)
    built_year: Mapped[int] = mapped_column(Integer, default=2016)
    loa: Mapped[float] = mapped_column(Float, default=199.99)

    # 航速（节）—— 对应 Excel K34/K35
    speed_ballast: Mapped[float] = mapped_column(Float, default=12.5)
    speed_laden: Mapped[float] = mapped_column(Float, default=12.0)

    # 油耗（t/天）—— 对应 Excel M32..M35 / N32..N35
    # 注意别与航速搞混：Excel 里 K34/K35 是航速，M34/M35 才是油耗
    fo_idle: Mapped[float] = mapped_column(Float, default=0.1)
    fo_port: Mapped[float] = mapped_column(Float, default=3.0)
    fo_ballast: Mapped[float] = mapped_column(Float, default=20.0)
    fo_laden: Mapped[float] = mapped_column(Float, default=20.5)
    do_idle: Mapped[float] = mapped_column(Float, default=0.1)
    do_port: Mapped[float] = mapped_column(Float, default=0.1)
    do_ballast: Mapped[float] = mapped_column(Float, default=0.1)
    do_laden: Mapped[float] = mapped_column(Float, default=0.1)

    remark: Mapped[str] = mapped_column(Text, default="")

    # 软删除：归档而非硬删，保留用户维护的经验值，下拉候选里自动隐藏
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False)


class Port(Base):
    """港口主数据：装卸率、等泊、港口装卸费、所在国家。

    装卸率没有免费公开源，这里存的是用户自己的经验值（界面标 ② 内置基准）。
    """

    __tablename__ = "ports"
    __table_args__ = (UniqueConstraint("name", name="uq_ports_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    country: Mapped[str] = mapped_column(String(8), default="")

    load_rate: Mapped[float] = mapped_column(Float, default=3000.0)   # 吨/天
    discharge_rate: Mapped[float] = mapped_column(Float, default=3000.0)
    default_waiting: Mapped[float] = mapped_column(Float, default=2.0)  # 等泊天
    default_da: Mapped[float] = mapped_column(Float, default=0.0)       # 港口装卸费
    default_distance: Mapped[float] = mapped_column(Float, default=0.0)

    latitude: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    longitude: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    remark: Mapped[str] = mapped_column(Text, default="")

    is_archived: Mapped[bool] = mapped_column(Boolean, default=False)


class CargoType(Base):
    """货种 → 常用运价与佣金，录入时可自动带出。"""

    __tablename__ = "cargo_types"
    __table_args__ = (UniqueConstraint("name", name="uq_cargo_types_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    default_freight: Mapped[float] = mapped_column(Float, default=0.0)
    default_comm: Mapped[float] = mapped_column(Float, default=0.0)
    # 计费吨换算：W/M 取大者，或固定系数
    wm_factor: Mapped[float] = mapped_column(Float, default=1.0)
    remark: Mapped[str] = mapped_column(Text, default="")

    is_archived: Mapped[bool] = mapped_column(Boolean, default=False)


class PortDistance(Base):
    """港口之间的航距 —— 填过一次就成了船队自己的数据源。

    没有免费的港口间航距数据库（免费的是 AIS 轨迹与海岸线这些原料，
    不是答案），但船队跑的是固定几条线，几十对港口填一遍就够用。
    这个表就是把大家已经填过的数攒下来。

    存的是**无向对**（pair_key 用排序后的两个名字拼）：来回程航距基本
    一致，存两个方向只会让表翻倍、还容易自相矛盾。

    来源必须记清楚 —— 这是别人填的经验值，不是算出来的。
    没有出处的距离表，过半年没人敢用。
    """

    __tablename__ = "port_distances"
    __table_args__ = (UniqueConstraint("pair_key", name="uq_port_distances_pair"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # 排序后的 "名A|名B"，与方向无关
    pair_key: Mapped[str] = mapped_column(String(256), index=True)
    port_a: Mapped[str] = mapped_column(String(128))
    port_b: Mapped[str] = mapped_column(String(128))

    nm: Mapped[float] = mapped_column(Float, default=0.0)
    # 走了哪条路：苏伊士 / 好望角 / 巴拿马 …… 同两个港口不同走法差几千海里
    via: Mapped[str] = mapped_column(String(64), default="")
    # 这个数怎么来的：手填 / 从某条航线带过来 / 外部资料
    source: Mapped[str] = mapped_column(String(128), default="")
    remark: Mapped[str] = mapped_column(Text, default="")

    is_archived: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[str] = mapped_column(String(32), default=_now)
    updated_at: Mapped[str] = mapped_column(String(32), default=_now)


class NaviCostTemplate(Base):
    """航次使费默认值（对应 Excel N47..N57）。"""

    __tablename__ = "navi_cost_templates"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, default="默认")

    on_off_svy: Mapped[float] = mapped_column(Float, default=750.0)
    supercargo: Mapped[float] = mapped_column(Float, default=10000.0)
    pi_daily: Mapped[float] = mapped_column(Float, default=33.5)
    ilohc: Mapped[float] = mapped_column(Float, default=5000.0)
    cve_daily: Mapped[float] = mapped_column(Float, default=1250.0 / 30)
    weather_routing: Mapped[float] = mapped_column(Float, default=975.0)
    war_risk_prem: Mapped[float] = mapped_column(Float, default=70000.0)
    crew_bonus: Mapped[float] = mapped_column(Float, default=10000.0)
    misc_per_rt: Mapped[float] = mapped_column(Float, default=0.2)
    presling: Mapped[float] = mapped_column(Float, default=0.0)
    dunnage: Mapped[float] = mapped_column(Float, default=5000.0)
    cargo_claim_per_rt: Mapped[float] = mapped_column(Float, default=0.2)

    hire_rate_1: Mapped[float] = mapped_column(Float, default=25000.0)
    hire_days_1: Mapped[float] = mapped_column(Float, default=65.0)
    hire_rate_2: Mapped[float] = mapped_column(Float, default=25000.0)
    hire_commission: Mapped[float] = mapped_column(Float, default=0.0375)
    hire_deduction_2: Mapped[float] = mapped_column(Float, default=0.0)

    fo_price: Mapped[float] = mapped_column(Float, default=850.0)
    do_price: Mapped[float] = mapped_column(Float, default=1000.0)


# ---------------------------------------------------------------- 航线


class Voyage(Base):
    """一条航线（货源 + 港口挂靠 + 参数覆盖）。

    参数可以在这里覆盖主数据默认值，不填就用模板。
    """

    __tablename__ = "voyages"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)

    vessel_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("vessels.id"), nullable=True
    )
    navi_template_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("navi_cost_templates.id"), nullable=True
    )

    start_date: Mapped[str] = mapped_column(String(10), default="")
    start_port: Mapped[str] = mapped_column(String(128), default="ST")
    notes: Mapped[str] = mapped_column(Text, default="")

    # 口径修正开关（原始模型表 的 4 处问题），默认全关 = 与原表一致
    fix_drop_first_leg: Mapped[bool] = mapped_column(Boolean, default=False)
    fix_dedupe_port_da: Mapped[bool] = mapped_column(Boolean, default=False)
    fix_dedupe_cargo_claim: Mapped[bool] = mapped_column(Boolean, default=False)
    fix_use_curve: Mapped[bool] = mapped_column(Boolean, default=False)

    target_margin_pct: Mapped[float] = mapped_column(Float, default=8.0)
    band_pct: Mapped[float] = mapped_column(Float, default=5.0)

    # 航次级参数覆盖（反馈 #8）：NULL = 用全局使费/租金/油价模板。
    # 战争险附加、租金两段条款、燃油单价都不再一刀切。
    ov_war_risk: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ov_hire_rate_1: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ov_hire_days_1: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ov_hire_rate_2: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ov_fo_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ov_do_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    created_at: Mapped[str] = mapped_column(String(32), default=_now)
    updated_at: Mapped[str] = mapped_column(String(32), default=_now)
    # 乐观锁版本号，每次保存航线递增。自动保存靠它判断
    # 「这条航线是不是在我打开之后被别处改过」。
    rev: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    owner: Mapped["User"] = relationship(back_populates="voyages")
    vessel: Mapped[Optional["Vessel"]] = relationship()
    cargo_lines: Mapped[list["CargoLine"]] = relationship(
        back_populates="voyage",
        cascade="all, delete-orphan",
        order_by="CargoLine.sort_order",
    )
    port_calls: Mapped[list["PortCall"]] = relationship(
        back_populates="voyage",
        cascade="all, delete-orphan",
        order_by="PortCall.sort_order",
    )


class CargoLine(Base):
    """货源明细行（对应 Excel 行 9..16）。"""

    __tablename__ = "cargo_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    voyage_id: Mapped[int] = mapped_column(
        ForeignKey("voyages.id", ondelete="CASCADE"), index=True
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    cargo: Mapped[str] = mapped_column(String(128), default="")
    mt: Mapped[float] = mapped_column(Float, default=0.0)
    rt: Mapped[float] = mapped_column(Float, default=0.0)
    freight: Mapped[float] = mapped_column(Float, default=0.0)
    liner_in: Mapped[float] = mapped_column(Float, default=0.0)
    liner_out: Mapped[float] = mapped_column(Float, default=0.0)
    comm: Mapped[float] = mapped_column(Float, default=0.0)
    load_port: Mapped[str] = mapped_column(String(128), default="")
    disch_port: Mapped[str] = mapped_column(String(128), default="")

    voyage: Mapped["Voyage"] = relationship(back_populates="cargo_lines")


class PortCall(Base):
    """港口挂靠（对应 Excel 行 20..28 输入区）。

    ⚠ 顺序很重要：Excel 的 I48=J20、J48=K20 是**逐行硬引用**，
    所以这里必须保留 sort_order 且允许空行占位，不能压缩。
    """

    __tablename__ = "port_calls"

    id: Mapped[int] = mapped_column(primary_key=True)
    voyage_id: Mapped[int] = mapped_column(
        ForeignKey("voyages.id", ondelete="CASCADE"), index=True
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    name: Mapped[str] = mapped_column(String(128), default="")
    kind: Mapped[str] = mapped_column(String(8), default="")   # LDG/BB/DISCHG
    distance_nm: Mapped[float] = mapped_column(Float, default=0.0)
    ld_rate: Mapped[float] = mapped_column(Float, default=0.0)
    waiting: Mapped[float] = mapped_column(Float, default=0.0)
    port_da: Mapped[float] = mapped_column(Float, default=0.0)
    draft_correction: Mapped[float] = mapped_column(Float, default=0.5)
    # 作业天数覆盖（反馈 #7）：NULL = 引擎按 货量/装卸率 自动算
    workg_override: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    voyage: Mapped["Voyage"] = relationship(back_populates="port_calls")


# ---------------------------------------------------------------- 报价历史


class Quote(Base):
    """一次报价的存档，按用户隔离。"""

    __tablename__ = "quotes"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    voyage_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("voyages.id"), nullable=True
    )

    voyage_name: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[str] = mapped_column(String(32), default=_now)

    # 报价单要素（反馈 #11）：单号 / 客户 / 有效期
    quote_no: Mapped[str] = mapped_column(String(64), default="")
    customer: Mapped[str] = mapped_column(String(128), default="")
    valid_until: Mapped[str] = mapped_column(String(10), default="")

    # 结果快照
    tce: Mapped[float] = mapped_column(Float, default=0.0)
    total_days: Mapped[float] = mapped_column(Float, default=0.0)
    total_rt: Mapped[float] = mapped_column(Float, default=0.0)
    total_cost: Mapped[float] = mapped_column(Float, default=0.0)
    net_freight: Mapped[float] = mapped_column(Float, default=0.0)
    breakeven: Mapped[float] = mapped_column(Float, default=0.0)
    suggested: Mapped[float] = mapped_column(Float, default=0.0)
    range_low: Mapped[float] = mapped_column(Float, default=0.0)
    range_high: Mapped[float] = mapped_column(Float, default=0.0)
    profit: Mapped[float] = mapped_column(Float, default=0.0)

    # 完整结果 JSON，便于回溯当时用了什么参数
    payload_json: Mapped[str] = mapped_column(Text, default="{}")


# ---------------------------------------------------------------- 配置


class LLMProvider(Base):
    """LLM 配置条目。支持多条目 + 冗余顺序 + 连通测试。

    sort_order 小的先试；全部失败才降级到内置规则。
    """

    __tablename__ = "llm_providers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), default="")

    endpoint: Mapped[str] = mapped_column(String(255), default="")
    api_key: Mapped[str] = mapped_column(String(255), default="")
    deployment: Mapped[str] = mapped_column(String(128), default="")
    api_version: Mapped[str] = mapped_column(String(64), default="2024-12-01-preview")
    provider_type: Mapped[str] = mapped_column(String(32), default="azure")

    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)

    # 连通测试状态
    last_test_ok: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    last_test_msg: Mapped[str] = mapped_column(Text, default="")
    tested_at: Mapped[str] = mapped_column(String(32), default="")

    created_at: Mapped[str] = mapped_column(String(32), default=_now)


class Setting(Base):
    """键值设置表：数据源开关、GitHub 推送配置等。"""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[str] = mapped_column(String(32), default=_now)


class Feedback(Base):
    """内部反馈队列（形似 PR：提交 → 待评审 → 采纳/驳回）。"""

    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(64), default="bug")

    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    # pending / accepted / rejected / done

    user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id"), nullable=True
    )
    screenshot_path: Mapped[str] = mapped_column(String(255), default="")
    pushed_issue_url: Mapped[str] = mapped_column(String(255), default="")

    created_at: Mapped[str] = mapped_column(String(32), default=_now)
    reviewed_at: Mapped[str] = mapped_column(String(32), default="")
    review_note: Mapped[str] = mapped_column(Text, default="")