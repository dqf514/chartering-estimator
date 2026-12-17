# -*- coding: utf-8 -*-
"""海况与季节因素。

实测结论（2026-12）：
  - **Open-Meteo 海洋 API 可用**：marine-api.open-meteo.com/v1/marine，免 key，
    返回波高/周期/涌浪，支持 current / daily / hourly / 历史回补。
    限制：非商用；10000 次/天/IP。
    坑：一次请求里同时给 daily+hourly+current 会只返回 current，必须分开调用；
        wind_waves_height 不是合法变量名（会硬报错）。
  - **没有免费的季节 API**：季风/台风季节没有可用的免费接口。
    metoc.navy.mil 不通，nhc.noaa.gov 只有大西洋，nmc.cn 的台风接口已 404。
    所以季节因素用**静态规则表**，可选用 Open-Meteo 历史波高校准。
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from ..model import Provenance
from .sources import FetchResult, cache_get, cache_put, fail, http_get, ok, stale_note

MARINE_URL = "https://marine-api.open-meteo.com/v1/marine"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

# 港口坐标（纬度, 经度）。
# **优先读主数据库** —— 「主数据 → 港口」页可手填，也可点「自动补全坐标」
# 从 UN/LOCODE / Open-Meteo 自动取（见 app/intel/geocode.py，
# 旧的 FreeGeoDB/LINERLIB 源已失效）。下面的常量只是数据库为空时的兜底。
# 实测：河口港（长江沿岸、尼日尔河三角洲）坐标查得到，但海洋模式
# 在那些点返回 null 波高，fetch_wave_height 会如实报「查不到」。
PORT_COORDS_FALLBACK: dict[str, tuple[float, float]] = {
    "sgp": (1.26, 103.83),
    "singapore": (1.26, 103.83),
    "rotterdam": (51.95, 4.14),
    "antwerp": (51.26, 4.40),
    "houston": (29.73, -95.22),
    "santos": (-23.96, -46.33),
    "vancouver": (49.29, -123.11),
    "durban": (-29.86, 31.02),
    "fujairah": (25.14, 56.34),
    "port-klang": (3.00, 101.39),
}

_cached_coords: Optional[dict[str, tuple[float, float]]] = None


def coords_map() -> dict[str, tuple[float, float]]:
    """港口→坐标，数据库优先，兜底常量合并。"""
    global _cached_coords
    if _cached_coords is not None:
        return _cached_coords

    merged = dict(PORT_COORDS_FALLBACK)
    try:
        from sqlalchemy import select

        from .. import db as database, models

        with database.session_scope() as db:
            for p in db.scalars(select(models.Port)):
                if p.name and p.latitude is not None and p.longitude is not None:
                    merged[p.name.strip().lower()] = (p.latitude, p.longitude)
    except Exception:  # noqa: BLE001  数据库未初始化时只用兜底
        pass

    _cached_coords = merged
    return merged

# 静态季节因素规则表（无免费 API，按航运常识给出）。
# 值 = 建议的航速/油耗/等泊调整系数，1.0 = 无影响。
SEASON_RULES: dict[str, list[dict]] = {
    "CN": [
        {
            "months": [12, 1, 2],
            "factor": 1.06,
            "reason": "冬季北方港寒潮与大雾，等泊与航行效率下降",
        },
        {
            "months": [7, 8, 9],
            "factor": 1.05,
            "reason": "台风季，东海/黄海锚地避风",
        },
    ],
    "NG": [
        {
            "months": [6, 7, 8, 9],
            "factor": 1.08,
            "reason": "西南季风期，几内亚湾涌浪大，装卸窗收窄",
        },
    ],
    "ZA": [
        {
            "months": [5, 6, 7],
            "factor": 1.04,
            "reason": "南非冬季风暴，德班外海锚地风浪",
        },
    ],
    "SG": [{"months": [], "factor": 1.0, "reason": "赤道无风带，全年稳定"}],
}


def _season_factor(port: str, when: date) -> tuple[float, str]:
    """按港口所属国家与月份给季节系数。"""
    from .calendar import country_of

    cc = country_of(port)
    for rule in SEASON_RULES.get(cc, []):
        if when.month in rule["months"]:
            return rule["factor"], rule["reason"]
    return 1.0, "无特殊季节因素"


def fetch_season(port: str, when: Optional[date] = None) -> FetchResult:
    """季节因素。静态规则表，标 BASELINE（不是实测数据）。"""
    when = when or date.today()
    factor, reason = _season_factor(port, when)
    return ok(
        f"season_{port.lower()}", f"季节因素 @{port}", factor,
        unit="系数",
        provenance=Provenance.BASELINE,
        source_name="内置规则表",
        note=f"{reason}（{when.strftime('%Y-%m')}）— 静态规则，非实测数据",
        is_estimate=True,
        confidence=0.6,
    )


def fetch_wave_height(
    port: str, days: int = 3, *, allow_stale: bool = False
) -> FetchResult:
    """抓取港口当前与未来波高。Open-Meteo，免 key。

    allow_stale=True（首屏渲染）：缓存过期也用旧值，并如实标注「旧数据」。
    波高是预报值，旧数据只作参考，不影响计算。
    """
    coords = coords_map().get(port.strip().lower())
    if not coords:
        return fail(
            f"wave_{port.lower()}", f"海况 @{port}",
            "该港口无内置坐标，无法查询海况",
        )

    key = f"wave_{port.lower()}_{days}"
    c = cache_get(key, allow_stale=allow_stale)
    if c:
        note = f"{c.get('note','')}（缓存）"
        if c.get("_stale"):
            note = stale_note(c, note)
        return ok(
            key, f"海况 @{port}", c["payload"],
            unit="米",
            source_name="Open-Meteo",
            source_url=MARINE_URL,
            note=note,
            is_estimate=bool(c.get("_stale")),
        )

    lat, lon = coords
    # 注意：daily 和 current 必须分开请求，混在一起只会返回 current
    text, err = http_get(
        MARINE_URL,
        params={
            "latitude": lat,
            "longitude": lon,
            "daily": "wave_height_max,wave_direction_dominant,wave_period_max",
            "forecast_days": max(1, min(days, 16)),
            "timezone": "auto",
        },
    )
    if text is None:
        cs = cache_get(key, allow_stale=True)
        if cs:
            return ok(
                key, f"海况 @{port}", cs["payload"],
                unit="米",
                source_name="Open-Meteo",
                source_url=MARINE_URL,
                note=stale_note(cs, cs.get("note", "")),
                is_estimate=True,
            )
        return fail(
            key, f"海况 @{port}", f"Open-Meteo 取数失败: {err}",
            source_name="Open-Meteo",
        )

    import json

    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        return fail(key, f"海况 @{port}", f"JSON 解析失败: {e}")

    daily = data.get("daily") or {}
    dates = daily.get("time") or []
    heights = daily.get("wave_height_max") or []
    if not dates:
        return fail(
            key, f"海况 @{port}",
            "Open-Meteo 未返回日预报数据（可能是坐标落在陆地）",
            source_name="Open-Meteo",
        )

    payload = [
        {"date": d, "wave_height_max_m": h}
        for d, h in zip(dates, heights)
        if h is not None
    ]

    # 全部为 null 说明坐标落在江河/河口（如泰州在长江口），
    # 海洋模式那里没有波浪数据。**必须报失败**，
    # 绝不能返回「波高 0 米」——那是把「查不到」伪装成「海况良好」。
    if not payload:
        return fail(
            key, f"海况 @{port}",
            "该坐标位于江河/河口，海洋模式无波浪数据（不代表海况良好）",
            source_name="Open-Meteo",
        )

    mx = max((p["wave_height_max_m"] for p in payload), default=0.0)
    note = f"未来 {len(payload)} 天最大有效波高 {mx:.1f} 米"

    cache_put(key, {"payload": payload, "note": note})
    return ok(
        key, f"海况 @{port}", payload, unit="米",
        source_name="Open-Meteo", source_url=MARINE_URL,
        note=note,
    )


def weather_warning(res: FetchResult) -> Optional[str]:
    """波高超过 2.5 米通常影响装卸作业，给出提示。"""
    if not res.ok or not isinstance(res.value, list):
        return None
    bad = [p for p in res.value if (p.get("wave_height_max_m") or 0) >= 2.5]
    if not bad:
        return None
    lines = [f"{b['date']} 波高 {b['wave_height_max_m']:.1f}m" for b in bad[:5]]
    return "以下日期波高 ≥2.5m，可能影响装卸：" + "; ".join(lines)