# -*- coding: utf-8 -*-
"""油价与干散货运价市场情报。

已实测可用的源（2026-12 验证）：
  - FRED 布伦特：fredgraph.csv?id=DCOILBRENTEU，免 key，**不能带浏览器 UA**
  - Ship & Bunker 港口页：203 港中仅 12 港免费，其余是订阅占位页
  - HSN 干散货 RSS：每日 BDI + 每周各船型 TCE（这是唯一免费的干散货运价基准，
    Baltic Exchange 官网 403 拿不到）

**拿不到的**（免费源无解，别重试）：
  - 尼日利亚全部港口、青岛、上海、Durban 的油价
  - 同航线具体成交运价（Platts/Argus 付费墙）
"""
from __future__ import annotations

import re
from typing import Optional

from ..model import Provenance
from .sources import FetchResult, cache_get, cache_put, fail, http_get, ok, stale_note

FRED_BRENT_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
HSN_DRYBULK_FEED = "https://www.hellenicshippingnews.com/category/Dry-Bulk-Market/feed/"

# FRED 明确要求不能伪装浏览器 UA（带了会被拒）
_FRED_HEADERS = {"Accept": "text/csv,*/*"}


def fetch_brent(*, allow_stale: bool = False) -> FetchResult:
    """布伦特原油现价。这是燃油成本的大盘锚，免费且可靠。

    allow_stale=True（首屏渲染）：缓存过期也直接用旧值，不联网干等。
    """
    key = "brent"
    c = cache_get(key, allow_stale=allow_stale)
    if c:
        note = f"数据日期 {c['date']}（缓存）"
        if c.get("_stale"):
            note = stale_note(c, note)
        return ok(
            key, "布伦特原油", c["value"], unit="美元/桶",
            source_name="FRED", source_url=FRED_BRENT_URL,
            note=note,
            is_estimate=bool(c.get("_stale")),
        )

    text, err = http_get(
        FRED_BRENT_URL,
        params={"id": "DCOILBRENTEU"},
        headers=_FRED_HEADERS,
    )
    if text is None:
        cs = cache_get(key, allow_stale=True)
        if cs:
            return ok(
                key, "布伦特原油", cs["value"], unit="美元/桶",
                source_name="FRED", source_url=FRED_BRENT_URL,
                note=stale_note(cs, f"数据日期 {cs['date']}"),
                is_estimate=True,
            )
        return fail(key, "布伦特原油", f"FRED 取数失败: {err}", source_name="FRED")

    # CSV 格式: observation_date,DCOILBRENTEU
    rows = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for line in reversed(rows[1:]):
        parts = line.split(",")
        if len(parts) >= 2:
            try:
                val = float(parts[1])
            except ValueError:
                continue  # 跳过 "." 表示的缺失值
            cache_put(key, {"value": val, "date": parts[0]})
            return ok(
                key, "布伦特原油", val, unit="美元/桶",
                source_name="FRED", source_url=FRED_BRENT_URL,
                note=f"数据日期 {parts[0]}",
            )
    return fail(key, "布伦特原油", "FRED 返回数据无法解析", source_name="FRED")


def fetch_bdi(*, allow_stale: bool = False) -> FetchResult:
    """波罗的海干散货指数 BDI。

    来源 HSN 干散货 RSS。这是**唯一**免费可得的干散货运价基准 ——
    Baltic Exchange 官网对本机 403，Drewry/Freightos 要么付费要么只有集装箱指数。
    """
    key = "bdi"
    c = cache_get(key, allow_stale=allow_stale)
    if c:
        note = f"{c.get('delta_text','')}（缓存）"
        if c.get("_stale"):
            note = stale_note(c, note)
        return ok(
            key, "BDI 干散货指数", c["value"], unit="点",
            source_name="Hellenic Shipping News", source_url=HSN_DRYBULK_FEED,
            note=note,
            is_estimate=bool(c.get("_stale")),
        )

    text, err = http_get(HSN_DRYBULK_FEED)
    if text is None:
        cs = cache_get(key, allow_stale=True)
        if cs:
            return ok(
                key, "BDI 干散货指数", cs["value"], unit="点",
                source_name="Hellenic Shipping News", source_url=HSN_DRYBULK_FEED,
                note=stale_note(cs, cs.get("delta_text", "")),
                is_estimate=True,
            )
        return fail(key, "BDI 干散货指数", f"HSN RSS 取数失败: {err}",
                    source_name="Hellenic Shipping News")

    m = re.search(
        r"Baltic Dry Index (?:[Ff]alls? to|[Cc]limbs? to|[Rr]ises? to) (\d+) "
        r"(?:down|up) (\d+) points",
        text,
    )
    if not m:
        return fail(key, "BDI 干散货指数", "RSS 中未找到 BDI 数值",
                    source_name="Hellenic Shipping News")

    val = float(m.group(1))
    delta = int(m.group(2))
    direction = "下跌" if "alls" in m.group(0) else "上涨"
    cache_put(key, {"value": val, "delta": delta, "delta_text": f"{direction} {delta} 点"})
    return ok(
        key, "BDI 干散货指数", val, unit="点",
        source_name="Hellenic Shipping News", source_url=HSN_DRYBULK_FEED,
        note=f"今日{direction} {delta} 点",
    )


def fetch_segment_tces() -> list[FetchResult]:
    """从 HSN 干散货周报正文里提取各船型 TCE。

    这是最接近「同船型市场运价」的免费数据，但**是散文不是结构化数据**，
    所以提取结果一律标 is_estimate=True，仅作参考，不参与自动定价。
    """
    key = "segment_tce"
    c = cache_get(key)
    if c:
        return [
            ok(key, "各船型周度 TCE", c["tces"], unit="美元/天",
               source_name="Hellenic Shipping News", is_estimate=True,
               note="周报散文提取，仅供参考")
        ]

    text, err = http_get(HSN_DRYBULK_FEED)
    if text is None:
        return [fail(key, "各船型周度 TCE", f"取数失败: {err}")]

    # 在正文里找 "XXXs ... $NN,NNN" 形态的表述
    tces: list[dict] = []
    patterns = [
        (r"(\d[\d,]{2,9})-dwt\s+(\w+)\s+.*?\$([\d,]{5,})", "dwt+船型+美元"),
        (r"(Capesize|Panamax|Supramax|Ultramax|Handysize|Handymax|Kamsarmax)"
         r"[^.]{0,80}?\$([\d,]{4,})", "船型+美元"),
    ]
    for pat, _ in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE | re.DOTALL):
            grp = m.groups()
            # 找最后一个纯数字组作为金额
            amt = None
            ship = None
            for g in grp:
                if re.fullmatch(r"[\d,]{4,}", g or ""):
                    amt = float(g.replace(",", ""))
                elif re.match(r"[A-Za-z]", g or "") and len(g) > 3:
                    ship = g
            if amt and ship and 1000 < amt < 500000:
                tces.append({"vessel": ship, "tce_usd_day": amt})
            if len(tces) >= 8:
                break
        if tces:
            break

    # 去重
    seen: set[tuple] = set()
    uniq = []
    for t in tces:
        k = (t["vessel"].lower(), t["tce_usd_day"])
        if k not in seen:
            seen.add(k)
            uniq.append(t)
    tces = uniq[:6]

    if not tces:
        return [fail(key, "各船型周度 TCE", "未从周报中提取到 TCE 数值",
                     source_name="Hellenic Shipping News")]

    cache_put(key, {"tces": tces})
    preview = ", ".join(f"{t['vessel']} ${t['tce_usd_day']:,.0f}" for t in tces[:3])
    return [ok(
        key, "各船型周度 TCE", tces, unit="美元/天",
        source_name="Hellenic Shipping News", source_url=HSN_DRYBULK_FEED,
        is_estimate=True, confidence=0.5,
        note=f"周报散文提取，非结构化数据，仅供参考：{preview}",
    )]


# Ship & Bunker 免费港口页面路径（2026-12 实测）。
# URL 结构是 /prices/{大区}/{子区}/{国家代码}-{港口代码}-{港口名}，
# 不能靠猜 —— 必须从 /prices 首页的链接里找。
# 实测：singapore/rotterdam/houston/fujairah 等可抓到真实价格；
#       shanghai 虽然在首页有链接，但页面没有价格表（订阅占位）。
_PORT_PATHS: dict[str, str] = {}


def _discover_port_paths(force: bool = False) -> dict[str, str]:
    """从 /prices 首页发现港口路径缓存起来。"""
    global _PORT_PATHS
    if _PORT_PATHS and not force:
        return _PORT_PATHS

    key = "bunker_port_paths"
    c = cache_get(key, ttl=7 * 24 * 3600)
    if c and not force:
        _PORT_PATHS = c.get("paths", {})
        return _PORT_PATHS

    text, err = http_get("https://shipandbunker.com/prices")
    if text is None:
        return _PORT_PATHS

    import re as _re

    paths: dict[str, str] = {}
    for m in _re.finditer(r'href="(/prices/(?:apac|emea|am)/[^"]+)"', text):
        path = m.group(1)
        # 取最后一段作为港口名 slug
        tail = path.rstrip("/").split("/")[-1]
        if tail.count("-") >= 2:
            paths[tail.split("-")[-1].lower()] = path
            # 也按「国家-港口」形式登记，便于消歧
            paths[tail.lower()] = path

    if paths:
        cache_put(key, {"paths": paths})
        _PORT_PATHS = paths
    return _PORT_PATHS


# 已知免费港的完整路径（首页发现失败时的兜底）
_FALLBACK_PATHS = {
    "singapore": "/prices/apac/sea/sg-sin-singapore",
    "rotterdam": "/prices/emea/nwe/nl-rtm-rotterdam",
    "houston": "/prices/am/usgac/us-hou-houston",
    "fujairah": "/prices/emea/me/ae-fjr-fujairah",
    "gibraltar": "/prices/emea/medabs/gi-gib-gibraltar",
    "colombo": "/prices/apac/sa/lk-cmb-colombo",
    "port-klang": "/prices/apac/sea/my-pkl-port-klang",
    "hong-kong": "/prices/apac/ea/cn-hok-hong-kong",
    "busan": "/prices/apac/ea/kr-pus-busan",
    "tokyo": "/prices/apac/ea/jp-tyo-tokyo",
    "piraeus": "/prices/emea/medabs/gr-pir-piraeus",
    "antwerp": "/prices/emea/nwe/be-anr-antwerp",
    "las-palmas": "/prices/emea/nwe/es-lpa-las-palmas",
    "istanbul": "/prices/emea/me/tr-ist-istanbul",
    "santos": "/prices/am/samatl/br-ssz-santos",
    "vancouver": "/prices/am/nampac/ca-van-vancouver",
    "new-york": "/prices/am/namatl/us-nyc-new-york",
    "balboa": "/prices/am/usgac/pa-blb-balboa-panama",
    "rio-de-janeiro": "/prices/am/samatl/br-rio-rio-de-janeiro",
}


def _parse_vlsfo(html: str) -> tuple[Optional[float], str]:
    """从页面里解析 VLSFO 现价。

    真实表格结构（2026-12 实测）：
        <th>Date</th><th>VLSFO</th>...
        <tbody><tr><td class="row-label">Wed, Dec 16</td>
                   <td><span class="price-val">634.00</span>...
    注意：页面 CSS 里也出现 "VLSFO" 字样，必须定位到表头之后的 tbody 才行。
    """
    import re

    hdr = re.search(r"<th>Date</th>\s*<th>VLSFO</th>", html)
    if not hdr:
        return None, "页面无 VLSFO 价格表（订阅占位页）"

    seg = html[hdr.end(): hdr.end() + 2000]
    m = re.search(r'<span class="price-val">\s*([\d,]+(?:\.\d+)?)\s*</span>', seg)
    if not m:
        return None, "找到表头但无价格数值"

    try:
        val = float(m.group(1).replace(",", ""))
    except ValueError:
        return None, "价格解析失败"

    # 日期在 row-label 里
    dm = re.search(r'<span class="rl-full">([^<]+)</span>', seg)
    date_str = dm.group(1).strip() if dm else ""

    if not (200 < val < 2000):
        return None, f"价格 {val} 不在合理区间(200-2000)，页面结构可能已变"

    return val, date_str


def fetch_bunker_price(port: str, *, allow_stale: bool = False) -> FetchResult:
    """抓取指定港口的 VLSFO 油价。

    **重要**：绝大多数港口（含尼日利亚全部、青岛、上海、Durban）没有免费价格。
    抓不到时返回失败，让上层标注为「参考价」，绝不伪造。
    """
    key = f"bunker_{port.lower().replace(' ', '-')}"
    c = cache_get(key, allow_stale=allow_stale)
    if c:
        note = f"{c.get('date','')}（缓存）"
        if c.get("_stale"):
            note = stale_note(c, note)
        return ok(
            key, f"VLSFO @{port}", c["value"], unit="美元/吨",
            source_name="Ship & Bunker", source_url=c.get("url", ""),
            note=note,
            is_estimate=bool(c.get("_stale")),
        )

    discovered = _discover_port_paths()
    slug = port.lower().strip().replace(" ", "-")
    path = discovered.get(slug) or _FALLBACK_PATHS.get(slug)
    if not path:
        return fail(
            key, f"VLSFO @{port}",
            f"「{port}」不在 Ship & Bunker 免费港口列表内。"
            "该港口油价无免费源，请使用参考价或手工输入。",
            source_name="Ship & Bunker",
            note=f"免费港口共 {len(_FALLBACK_PATHS)} 个，"
                 f"含 {', '.join(sorted(_FALLBACK_PATHS)[:6])} 等",
        )

    url = f"https://shipandbunker.com{path}"
    text, err = http_get(url)
    if text is None:
        cs = cache_get(key, allow_stale=True)
        if cs:
            return ok(
                key, f"VLSFO @{port}", cs["value"], unit="美元/吨",
                source_name="Ship & Bunker", source_url=cs.get("url", ""),
                note=stale_note(cs, cs.get("date", "")),
                is_estimate=True,
            )
        return fail(
            key, f"VLSFO @{port}", f"页面不可达: {err}",
            source_name="Ship & Bunker", source_url=url,
        )

    val, info = _parse_vlsfo(text)
    if val is None:
        return fail(
            key, f"VLSFO @{port}",
            f"无法取得价格：{info}。该港口可能只有订阅价，请使用参考价。",
            source_name="Ship & Bunker", source_url=url,
        )

    cache_put(key, {"value": val, "date": info, "url": url})
    return ok(
        key, f"VLSFO @{port}", val, unit="美元/吨",
        source_name="Ship & Bunker", source_url=url,
        note=f"报价日期 {info}" if info else "",
    )