# -*- coding: utf-8 -*-
"""各国公共假期与港口作业日历。

实测结论（2026-12）：
  - **Nager.Date 可用**：date.nager.at/api/v3/PublicHolidays/{year}/{ISO}，
    免 key，返回 JSON，2027 年数据已发布。对 NG/ZA/SG/ID 准确。
  - **中国要小心**：Nager 只返回 6 天法定节假日，**不含国庆/春节的调休安排**。
    中国港口的装卸与滞期计算需要国务院实际通知，
    所以中国的假期结果标 is_estimate=True 并提示人工确认。
  - Calendarific 需 key（401）、timeanddate 403 —— 都不可用。
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

from ..model import Provenance
from .sources import FetchResult, cache_get, cache_put, fail, http_get, ok

NAGER_URL = "https://date.nager.at/api/v3/PublicHolidays/{year}/{code}"

# 港口 → 国家代码。
# **优先读主数据库**（用户在「主数据 → 港口」页维护的 country 字段），
# 这里的常量只是数据库为空时的兜底。
PORT_COUNTRY_FALLBACK: dict[str, str] = {
    "sgp": "SG",
    "singapore": "SG",
    "jakarta": "ID",
    "tuban": "ID",
    "rotterdam": "NL",
    "antwerp": "BE",
    "houston": "US",
    "santos": "BR",
    "vancouver": "CA",
    "port-klang": "MY",
    "fujairah": "AE",
    "durban": "ZA",
}

_cached_country_map: Optional[dict[str, str]] = None

# 主数据的 country 字段允许填英文国名（用户在界面上看到的就是国名），
# 而 nager.at 假期接口要 ISO alpha-2 —— 在这里统一转换。
COUNTRY_NAME_TO_CC: dict[str, str] = {
    "CHINA": "CN", "NIGERIA": "NG", "SOUTH AFRICA": "ZA", "SINGAPORE": "SG",
    "INDONESIA": "ID", "UNITED STATES": "US", "USA": "US", "MALAYSIA": "MY",
    "AUSTRALIA": "AU", "BRAZIL": "BR", "NETHERLANDS": "NL", "BELGIUM": "BE",
    "CANADA": "CA", "UNITED ARAB EMIRATES": "AE", "UAE": "AE", "JAPAN": "JP",
    "KOREA": "KR", "SOUTH KOREA": "KR", "INDIA": "IN", "TURKEY": "TR",
    "GREECE": "GR", "NORWAY": "NO", "PANAMA": "PA", "LIBERIA": "LR",
    "MARSHALL ISLANDS": "MH", "MALTA": "MT", "CYPRUS": "CY", "BAHAMAS": "BS",
}


def _to_cc(raw: str) -> str:
    """country 字段 → alpha-2。已是两位代码原样用；英文国名查表；都不认识就大写返回。"""
    s = (raw or "").strip()
    if not s:
        return ""
    if len(s) == 2:
        return s.upper()
    return COUNTRY_NAME_TO_CC.get(s.upper(), s.upper())


def port_country_map() -> dict[str, str]:
    """港口→国家代码，数据库优先，兜底常量合并。"""
    global _cached_country_map
    if _cached_country_map is not None:
        return _cached_country_map

    merged = dict(PORT_COUNTRY_FALLBACK)
    try:
        from sqlalchemy import select

        from .. import db as database, models

        with database.session_scope() as db:
            for p in db.scalars(select(models.Port)):
                if p.name and p.country:
                    merged[p.name.strip().lower()] = _to_cc(p.country)
    except Exception:  # noqa: BLE001  数据库未初始化时只用兜底
        pass

    _cached_country_map = merged
    return merged


def country_of(port: str) -> str:
    return port_country_map().get(port.strip().lower(), "")

COUNTRY_CN = {
    "CN": "中国",
    "NG": "尼日利亚",
    "ZA": "南非",
    "SG": "新加坡",
    "ID": "印度尼西亚",
    "US": "美国",
    "MY": "马来西亚",
    "AU": "澳大利亚",
    "BR": "巴西",
}


def _fetch_country_holidays(
    cc: str, year: int, *, allow_stale: bool = False
) -> tuple[Optional[list[dict]], str, bool]:
    """返回 (假期列表, 错误, 是否旧缓存)。"""
    key = f"holidays_{cc}_{year}"
    c = cache_get(key, allow_stale=allow_stale)
    if c:
        return c["holidays"], "", bool(c.get("_stale"))

    url = NAGER_URL.format(year=year, code=cc)
    text, err = http_get(url)
    if text is None:
        cs = cache_get(key, allow_stale=True)
        if cs:
            return cs["holidays"], "", True
        return None, f"Nager.Date 取数失败: {err}", False

    import json

    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        return None, f"JSON 解析失败: {e}", False

    if not isinstance(data, list):
        return None, f"返回格式异常: {str(data)[:100]}", False

    holos = [
        {"date": d.get("date"), "name": d.get("localName") or d.get("name") or ""}
        for d in data
        if d.get("date")
    ]
    cache_put(key, {"holidays": holos})
    return holos, "", False


def fetch_port_holidays(
    ports: list[str],
    start: Optional[date] = None,
    horizon_days: int = 90,
    *,
    allow_stale: bool = False,
) -> FetchResult:
    """查一组港口在给定时间窗内的公共假期。

    返回结构：{港口: [{date, name, country}, ...]}
    """
    start = start or date.today()
    end = start + timedelta(days=horizon_days)
    years = sorted({start.year, end.year})

    ports = [p for p in ports if p]
    if not ports:
        return fail("port_holidays", "港口假期", "未提供港口")

    # 港口 → 国家去重，避免重复请求
    need: dict[str, str] = {}
    for p in ports:
        cc = country_of(p)
        if cc:
            need[cc] = p

    missing = [p for p in ports if not country_of(p)]

    by_country: dict[str, list[dict]] = {}
    errors: list[str] = []
    used_stale = False
    for cc in need:
        merged: list[dict] = []
        for y in years:
            holos, err, stale = _fetch_country_holidays(cc, y, allow_stale=allow_stale)
            if err:
                errors.append(err)
                continue
            used_stale = used_stale or stale
            merged.extend(holos)
        if merged:
            by_country[cc] = merged

    if not by_country:
        return fail(
            "port_holidays", "港口假期",
            "所有国家假期取数均失败: " + "; ".join(errors[:2]),
        )

    # 筛出落在窗口内的
    result: dict[str, list[dict]] = {}
    for cc, holos in by_country.items():
        in_window = [
            h for h in holos
            if h.get("date") and start.isoformat() <= h["date"] <= end.isoformat()
        ]
        # 该国家下的所有港口
        for p in ports:
            if country_of(p) == cc:
                result[p] = in_window

    cn_affected = any(
        country_of(p) == "CN" for p in ports
    )
    note = f"查询窗口 {start} ~ {end}"
    if missing:
        note += f"；以下港口无国家映射，未查询: {', '.join(missing)}"
    if cn_affected:
        note += "；⚠ 中国假期仅含 6 天法定节假日，不含调休安排，请人工核对"
    if used_stale:
        note += "；⚠ 部分假期数据来自过期缓存（旧值），请点刷新更新"

    return ok(
        "port_holidays", "港口假期", result,
        source_name="Nager.Date",
        source_url="https://date.nager.at/",
        provenance=Provenance.FETCHED,
        is_estimate=cn_affected or used_stale,
        note=note,
    )


def holiday_conflict(
    ports: list[str],
    start: Optional[date] = None,
    horizon_days: int = 90,
    *,
    allow_stale: bool = False,
) -> FetchResult:
    """检查假期是否与航期冲突，给出提示。"""
    res = fetch_port_holidays(ports, start, horizon_days, allow_stale=allow_stale)
    if not res.ok or not isinstance(res.value, dict):
        return res

    conflicts = {p: h for p, h in res.value.items() if h}
    total = sum(len(v) for v in conflicts.values())

    if total == 0:
        return ok(
            "holiday_conflict", "假期冲突检查", "无冲突",
            source_name="Nager.Date",
            note=f"{start} 起 {horizon_days} 天内查询港口无公共假期",
        )

    lines = []
    for p, holos in conflicts.items():
        cc = country_of(p) or "?"
        names = COUNTRY_CN.get(cc, cc)
        for h in holos[:5]:
            lines.append(f"{p}({names}) {h['date']} {h['name']}")

    return ok(
        "holiday_conflict", "假期冲突检查", conflicts,
        source_name="Nager.Date",
        note=f"发现 {total} 个假期可能影响装卸作业：\n" + "\n".join(lines[:10]),
        is_estimate=res.is_estimate,
    )