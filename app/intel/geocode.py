# -*- coding: utf-8 -*-
"""港口经纬度自动补全。

实测结论（2026-12）：
  - 旧的 FreeGeoDB / LINERLIB 源已全部失效（S3 404 / 域名解析失败），别再试。
  - **UN/LOCODE 官方列表**为主：港口级精度，度分格式 ``3955N 11935E``，
    109801 行里 83171 行带坐标。unece.org 本体在本网络 403，
    用 GitHub 镜像（2018 年快照；UN/LOCODE 变更缓慢，可接受，
    新港口由 Open-Meteo 兜底补上）。
  - **Open-Meteo 地理编码**为兜底：免 key、国内可直连，城市/镇级坐标。
    坑：必须按国家过滤 —— Onne 不过滤会命中日本北海道同名镇；
    同国多名时按 feature code 排名（人口代理）挑。
  - Nominatim/OSM、Overpass、Wikipedia、Wikidata、GeoNames 官方 API
    在本网络全部不可达（超时/证书劫持），已排除。
  - 河口港（长江三角洲、尼日尔河三角洲）坐标能查到，但 Open-Meteo
    海洋模式在那些点返回 null 波高 —— 数据源限制，risk.py 已正确
    报「查不到」而不是「海况良好」，这里不用特殊处理。

两条使用路径：
  - 航线保存时新登记的港口：只查本地 UN/LOCODE 索引（不碰网络，
    保存不能被外网拖住），查不到就留空。
  - 主数据页「自动补全坐标」按钮：允许下载列表 + 调 Open-Meteo。
"""
from __future__ import annotations

import csv
import json
import re
import threading
from pathlib import Path
from typing import Optional

from .sources import CACHE_DIR, http_get

# UN/LOCODE 列表镜像（UNECE 官方列表的快照；unece.org 本体 403）。
UNLOCODE_URL = (
    "https://raw.githubusercontent.com/tomhibbers/un-locode"
    "/master/UNLOCODE/Data/code-list_csv.csv"
)
DATASET_PATH = CACHE_DIR / "unlocode.csv"
MIN_DATASET_BYTES = 1_000_000  # 小于 1MB 视为下载损坏（正常 6.8MB）

OM_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"

# Open-Meteo feature code 排名（人口/中心度代理），越小越像大城市。
_FEATURE_RANK = {
    "PPLC": 0, "PPLA": 1, "PPLA2": 2, "PPLA3": 3, "PPLA4": 4,
    "PPL": 5, "ISL": 6,
}

_download_lock = threading.Lock()


# ---------------------------------------------------------------- 坐标解析

def parse_dmm(s: str) -> Optional[tuple[float, float]]:
    """UN/LOCODE 度分格式 ``3955N 11935E`` → (39.9167, 119.5833)。

    纬度 DDMM/DDD、经度 DDDMM/DDMM —— 按位数推断。
    格式不对或分值越界一律返回 None，绝不猜。
    """
    s = (s or "").strip()
    if not s:
        return None
    toks = s.split()
    if len(toks) != 2:
        return None
    vals: list[float] = []
    for t, max_deg in zip(toks, (90, 180)):
        m = re.match(r"^(\d{3,5})([NSEW])$", t)
        if not m:
            return None
        digits, hemi = m.group(1), m.group(2)
        if len(digits) == 5:
            deg, mi = int(digits[:3]), int(digits[3:])
        elif len(digits) == 4:
            deg, mi = int(digits[:2]), int(digits[2:])
        else:
            deg, mi = int(digits[:1]), int(digits[1:])
        if mi >= 60 or deg > max_deg:
            return None
        v = deg + mi / 60.0
        vals.append(-v if hemi in "SW" else v)
    return (vals[0], vals[1])


# ---------------------------------------------------------------- 数据集

def dataset_ready() -> bool:
    return DATASET_PATH.exists() and DATASET_PATH.stat().st_size >= MIN_DATASET_BYTES


def ensure_dataset(timeout: int = 90) -> tuple[bool, str]:
    """UN/LOCODE 列表没缓存就下载。返回 (可用, 说明)。失败不抛异常。"""
    if dataset_ready():
        return True, "cached"
    import requests

    with _download_lock:
        if dataset_ready():  # 别的线程刚下完
            return True, "cached"
        try:
            DATASET_PATH.parent.mkdir(parents=True, exist_ok=True)
            r = requests.get(UNLOCODE_URL, timeout=timeout)
            if r.status_code != 200 or len(r.content) < MIN_DATASET_BYTES:
                return False, f"下载失败（HTTP {r.status_code}，{len(r.content)} 字节）"
            tmp = DATASET_PATH.with_name(DATASET_PATH.name + f".{threading.get_ident()}.part")
            tmp.write_bytes(r.content)
            tmp.replace(DATASET_PATH)
            _reset_caches()
            return True, "updated"
        except Exception as e:  # noqa: BLE001
            return False, f"下载失败: {type(e).__name__}: {str(e)[:80]}"


def _reset_caches() -> None:
    """数据集变动后清索引。测试与重新下载后用。"""
    global _index_cache
    _index_cache = None


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _cc(raw: str) -> str:
    """国家字段（英文国名或 alpha-2）→ alpha-2。不认识返回空串。"""
    from .calendar import COUNTRY_NAME_TO_CC

    s = (raw or "").strip().upper()
    if not s:
        return ""
    if len(s) == 2:
        return s
    return COUNTRY_NAME_TO_CC.get(s, "")


def _cc_to_en(cc: str) -> str:
    """alpha-2 → 英文国名（与主数据「国家(英文)」列的口径一致）。"""
    if not cc:
        return ""
    from .calendar import COUNTRY_NAME_TO_CC

    for en, c in COUNTRY_NAME_TO_CC.items():
        if c == cc:
            return en.title()
    return cc


# ---------------------------------------------------------------- UN/LOCODE 匹配

def build_index(rows: list[dict]) -> dict[str, list[tuple]]:
    """CSV 行 → {规范化地名: [(cc, (locode, name, function, lat, lon)), ...]}。

    无坐标的行不进索引；``Pt``/``Port`` 后缀同时挂在去掉后缀的键下
    （库里叫 Qinhuangdao，列表里叫 Qinhuangdao Pt）。
    """
    idx: dict[str, list[tuple]] = {}
    for r in rows:
        cc = (r.get("Country") or "").strip().upper()
        coord = parse_dmm(r.get("Coordinates") or "")
        name = (r.get("Name") or "").strip()
        if not cc or not coord or not name:
            continue
        entry = (
            (r.get("Location") or "").strip(),
            name,
            (r.get("Function") or ""),
            coord[0],
            coord[1],
        )
        keys = {_norm(name)}
        stripped = re.sub(r"(pt|port)$", "", _norm(name))
        if stripped:
            keys.add(stripped)
        for k in keys:
            idx.setdefault(k, []).append((cc, entry))
    return idx


_index_cache: Optional[dict[str, list[tuple]]] = None


def _index() -> dict[str, list[tuple]]:
    """加载索引。数据集不在就返回空表（绝不联网、绝不阻塞主流程）。"""
    global _index_cache
    if _index_cache is not None:
        return _index_cache
    if not dataset_ready():
        return {}
    try:
        with open(DATASET_PATH, encoding="utf-8", errors="replace", newline="") as f:
            rows = list(csv.DictReader(f))
    except OSError:
        return {}
    _index_cache = build_index(rows)
    return _index_cache


def lookup_unlocode(
    name: str, country: str = "", *, unique_only: bool = False
) -> Optional[dict]:
    """在 UN/LOCODE 索引里查坐标（纯本地，无网络）。

    country 为空或 unique_only=True 时，只接受**全球唯一国家**的命中
    —— 新登记的港口没有国家信息，宁可不填也不填错。
    """
    q = _norm(name)
    if not q:
        return None
    idx = _index()
    if not idx:
        return None

    cc = _cc(country)
    cands: list[tuple[str, tuple]] = []

    exact = idx.get(q) or []
    if exact:
        cands = [(c, e) for c, e in exact if not cc or c == cc]
    if not cands:
        base = re.sub(r"(pt|port)$", "", q)
        if base and base != q:
            alt = idx.get(base) or []
            cands = [(c, e) for c, e in alt if not cc or c == cc]
    if not cands and len(q) >= 4:
        # 包含匹配：查询名是地名的子串（Singapore → Jurong/Singapore）
        hits = []
        for k, lst in idx.items():
            if q in k:
                for c, e in lst:
                    if not cc or c == cc:
                        hits.append((len(k), c, e))
        if hits:
            hits.sort()
            cands = [(c, e) for _, c, e in hits[:10]]

    if not cands:
        return None
    if unique_only and len({c for c, _ in cands}) > 1:
        return None
    # 港口功能位（'1' 开头）优先，其次名字最短（最贴切）
    cands.sort(key=lambda ce: (0 if ce[1][2].startswith("1") else 1, len(ce[1][1])))
    c, e = cands[0]
    return {
        "lat": e[3], "lon": e[4], "source": "UN/LOCODE",
        "matched": e[1], "locode": e[0], "country_cc": c,
    }


# ---------------------------------------------------------------- Open-Meteo 兜底

def pick_open_meteo(results: list[dict], country: str) -> Optional[dict]:
    """从 Open-Meteo 候选里挑最合适的：先按国家过滤，再按 feature 排名。

    单独成函数是为了能离线测试（Onne 必须挑尼日利亚的，不是日本北海道的）。
    """
    cc = _cc(country)
    cname = (country or "").strip().lower()
    pool = []
    for x in results or []:
        xcc = (x.get("country_code") or "").upper()
        if cc:
            if xcc != cc:
                continue
        else:
            # 国家字段不认识时退而求其次：按国名粗匹配
            xname = (x.get("country") or "").lower()
            if cname and xname and not (xname == cname or xname.startswith(cname[:4])):
                continue
        if x.get("latitude") is None or x.get("longitude") is None:
            continue
        pool.append(x)
    if not pool:
        return None
    pool.sort(key=lambda x: (
        _FEATURE_RANK.get(x.get("feature_code") or "", 9),
        -(x.get("population") or 0),
    ))
    best = pool[0]
    admin = best.get("admin1") or ""
    return {
        "lat": float(best["latitude"]), "lon": float(best["longitude"]),
        "source": "Open-Meteo",
        "matched": f"{best.get('name', '')}{', ' + admin if admin else ''}",
        "locode": "", "country_cc": (best.get("country_code") or "").upper(),
    }


def lookup_open_meteo(name: str, country: str) -> Optional[dict]:
    """Open-Meteo 地理编码。需要国家信息做过滤，没有就放弃（不猜）。"""
    name = (name or "").strip()
    country = (country or "").strip()
    if not name or not country:
        return None
    text, _err = http_get(
        OM_GEOCODE_URL,
        params={"name": name, "count": 10, "language": "en"},
        timeout=12, retries=1,
    )
    if text is None:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return pick_open_meteo(data.get("results") or [], country)


# ---------------------------------------------------------------- 对外入口

def lookup(name: str, country: str = "") -> Optional[dict]:
    """UN/LOCODE 优先；查不到且有国家信息时走 Open-Meteo 兜底。"""
    hit = lookup_unlocode(name, country)
    if hit:
        return hit
    if (country or "").strip():
        return lookup_open_meteo(name, country)
    return None


def autofill_new_port(row) -> bool:
    """给新登记的港口补经纬度。只用本地索引，不联网 —— 航线保存不能被
    外网拖住。查不到就留空，用户之后在主数据页点「自动补全坐标」。"""
    hit = lookup_unlocode(row.name, "", unique_only=True)
    if not hit:
        return False
    row.latitude, row.longitude = hit["lat"], hit["lon"]
    if not (row.country or "").strip():
        row.country = _cc_to_en(hit.get("country_cc", ""))
    return True


def fill_missing_coords(db, ids=None, *, download: bool = True) -> dict:
    """给库里缺坐标的港口补全。调用方负责 commit。

    ids 为空 = 所有缺坐标的启用港口；download=False 时不下载列表
    （索引已在内存/磁盘就直接用）。
    """
    from sqlalchemy import select

    from .. import models

    ds_msg = "skipped"
    if download:
        _ok, ds_msg = ensure_dataset()

    q = select(models.Port).where(
        models.Port.latitude.is_(None) | models.Port.longitude.is_(None)
    )
    if ids:
        q = q.where(models.Port.id.in_(list(ids)))

    filled: list[dict] = []
    failed: list[dict] = []
    for p in db.scalars(q.order_by(models.Port.id)):
        if p.is_archived:
            continue
        hit = lookup(p.name, p.country or "")
        if hit:
            p.latitude, p.longitude = hit["lat"], hit["lon"]
            if not (p.country or "").strip() and hit.get("country_cc"):
                p.country = _cc_to_en(hit["country_cc"])
            filled.append({
                "id": p.id, "name": p.name,
                "lat": round(hit["lat"], 4), "lon": round(hit["lon"], 4),
                "source": hit["source"], "matched": hit.get("matched", ""),
            })
        else:
            failed.append({"id": p.id, "name": p.name})
    db.flush()
    return {"filled": filled, "failed": failed, "dataset": ds_msg}