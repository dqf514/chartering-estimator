# -*- coding: utf-8 -*-
"""把 原始模型表 导入 SQLite（一次性播种）。

xlsx 从此只是**初始数据源**，运行时不再依赖它。
用户可以在主数据页改任何参数，改动只影响数据库。

用法:
    python import_xlsx.py                 # 导入默认 原始模型表
    python import_xlsx.py path/to.xlsx    # 导入指定文件
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select

from app import db as database
from app import models
from app.xlsx_loader import DEFAULT_XLSX, load_all


def import_workbook(
    xlsx: Path | str = DEFAULT_XLSX,
    *,
    owner_id: int = 1,
    verbose: bool = True,
) -> int:
    """把工作簿里的航线灌进数据库。返回导入条数。"""
    database.init_db()
    voyages = load_all(xlsx)

    with database.session_scope() as db:
        # 船舶：按名字去重
        vessel_cache: dict[str, models.Vessel] = {}
        # 同一事务里 SELECT 看不到未 flush 的行，港口/货种也必须内存去重
        port_cache: dict[str, models.Port] = {}
        cargo_cache: dict[str, models.CargoType] = {}
        for v in voyages:
            key = v.vessel.name or "默认船"
            if key in vessel_cache:
                vessel = vessel_cache[key]
            else:
                vessel = db.scalar(
                    select(models.Vessel).where(models.Vessel.name == key)
                )
                if vessel is None:
                    vessel = models.Vessel(
                        name=key,
                        dwt=v.vessel.dwt,
                        grt=v.vessel.grt,
                        draft=v.vessel.draft,
                        max_draft=v.vessel.max_draft,
                        tpc=v.vessel.tpc,
                        bunker_capacity=v.vessel.bunker_capacity,
                        constant=v.vessel.constant,
                        built_year=v.vessel.built_year,
                        loa=v.vessel.loa,
                        speed_ballast=v.vessel.speed_ballast,
                        speed_laden=v.vessel.speed_laden,
                        fo_idle=v.vessel.fo_idle,
                        fo_port=v.vessel.fo_port,
                        fo_ballast=v.vessel.fo_ballast,
                        fo_laden=v.vessel.fo_laden,
                        do_idle=v.vessel.do_idle,
                        do_port=v.vessel.do_port,
                        do_ballast=v.vessel.do_ballast,
                        do_laden=v.vessel.do_laden,
                    )
                    db.add(vessel)
                    db.flush()
                vessel_cache[key] = vessel

            # 使费模板：全局共用一个
            tpl = db.scalar(select(models.NaviCostTemplate).limit(1))
            if tpl is None:
                tpl = models.NaviCostTemplate(
                    name="默认",
                    on_off_svy=v.navi.on_off_svy,
                    supercargo=v.navi.supercargo,
                    pi_daily=v.navi.pi_daily,
                    ilohc=v.navi.ilohc,
                    cve_daily=v.navi.cve_daily,
                    weather_routing=v.navi.weather_routing,
                    war_risk_prem=v.navi.war_risk_prem,
                    crew_bonus=v.navi.crew_bonus,
                    misc_per_rt=v.navi.misc_per_rt,
                    presling=v.navi.presling,
                    dunnage=v.navi.dunnage,
                    cargo_claim_per_rt=v.navi.cargo_claim_per_rt,
                    hire_rate_1=v.hire.rate_1,
                    hire_days_1=v.hire.days_1,
                    hire_rate_2=v.hire.rate_2,
                    hire_commission=v.hire.commission,
                    hire_deduction_2=v.hire.deduction_2,
                    fo_price=v.bunkers.fo_price,
                    do_price=v.bunkers.do_price,
                )
                db.add(tpl)
                db.flush()

            # 港口主数据
            # 注意：SELECT 查不到本事务里尚未 flush 的新增行，
            # 所以必须用内存缓存去重，否则会撞 UNIQUE 约束。
            for pc in v.port_calls:
                if not pc.name:
                    continue
                if pc.name in port_cache:
                    continue
                exists = db.scalar(
                    select(models.Port).where(models.Port.name == pc.name)
                )
                if exists is None:
                    exists = models.Port(
                        name=pc.name,
                        load_rate=pc.ld_rate,
                        discharge_rate=pc.ld_rate,
                        default_waiting=pc.waiting,
                        default_da=pc.port_da,
                        default_distance=pc.distance_nm,
                    )
                    db.add(exists)
                elif pc.ld_rate and not exists.load_rate:
                    exists.load_rate = pc.ld_rate
                    exists.discharge_rate = pc.ld_rate
                port_cache[pc.name] = exists
            db.flush()

            # 货种
            for cl in v.cargo_lines:
                if not cl.cargo:
                    continue
                if cl.cargo in cargo_cache:
                    continue
                ct = db.scalar(
                    select(models.CargoType).where(models.CargoType.name == cl.cargo)
                )
                if ct is None:
                    ct = models.CargoType(
                        name=cl.cargo,
                        default_freight=cl.freight,
                        default_comm=cl.comm,
                    )
                    db.add(ct)
                cargo_cache[cl.cargo] = ct
            db.flush()

            # 航线本体
            existing = db.scalar(
                select(models.Voyage).where(
                    models.Voyage.name == v.name,
                    models.Voyage.owner_id == owner_id,
                )
            )
            if existing is not None:
                if verbose:
                    print(f"  跳过（已存在）: {v.name}")
                continue

            nv = models.Voyage(
                name=v.name,
                owner_id=owner_id,
                vessel_id=vessel.id,
                navi_template_id=tpl.id,
                start_date=v.start_date.isoformat(),
                start_port=v.start_port,
            )
            db.add(nv)
            db.flush()

            for i, cl in enumerate(v.cargo_lines):
                db.add(
                    models.CargoLine(
                        voyage_id=nv.id,
                        sort_order=i,
                        cargo=cl.cargo, mt=cl.mt, rt=cl.rt, freight=cl.freight,
                        liner_in=cl.liner_in, liner_out=cl.liner_out, comm=cl.comm,
                        load_port=cl.load_port, disch_port=cl.disch_port,
                    )
                )

            for i, pc in enumerate(v.port_calls):
                db.add(
                    models.PortCall(
                        voyage_id=nv.id,
                        sort_order=i,
                        name=pc.name,
                        kind=pc.kind or "",
                        distance_nm=pc.distance_nm,
                        ld_rate=pc.ld_rate,
                        waiting=pc.waiting,
                        port_da=pc.port_da,
                        draft_correction=pc.draft_correction,
                    )
                )

            if verbose:
                print(f"  已导入: {v.name}")

    return len(voyages)


def ensure_seeded(owner_id: int = 1) -> bool:
    """首次启动时自动播种。返回是否执行了导入。"""
    database.init_db()
    with database.session_scope() as db:
        n = len(list(db.scalars(select(models.Voyage))))
    if n > 0:
        return False
    src = DEFAULT_XLSX
    if not Path(src).exists():
        # 公开仓库里没有真实 原始模型表，改用合成示例
        sample = ROOT / "data" / "sample.xlsx"
        if not sample.exists():
            return False
        src = sample
    import_workbook(src, owner_id=owner_id, verbose=False)
    return True


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_XLSX
    print(f"导入 {target}")
    n = import_workbook(target)
    print(f"完成，处理 {n} 条航线")