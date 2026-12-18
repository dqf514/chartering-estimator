# -*- coding: utf-8 -*-
"""港口间距离：大圆距离与「穿不穿陆」判定。

为什么不用大圆距离
------------------
大圆就是两点间直线。实测（13 个采样点）：
    南非德班 → 西非 Onne   100% 落在陆地上（横穿非洲大陆）
    南非德班 → 西非 Apapa   93%
    东亚 → 西非             61%
真船要绕马六甲、过苏伊士或绕好望角。拿直线距离当航距填进去，报价直接偏。

这里**只提供下限，不提供航距**。

试过关键点路由（马六甲/苏伊士/好望角…跑最短路），不成立：
关键点之间的直线段本身就穿陆 —— Singapore→Suez 跨印度、Suez→Lagos
跨撒哈拉。船贴海岸走，直线段不会。调阈值只是换一种错法，实测出过
「Lagos→Onne 经巴拿马运河 10,096 海里」这种结果。
真要做航距，得沿海岸线建几千个节点的图，或接航运路线数据库。

所以现在这个模块只做两件可靠的事：
  - hav_nm()      两点大圆距离，精确
  - leg_blocked() 这条直线是不是穿大陆，用来判断「这个数可不可信」
界面据此给一个**下限提示**：填进去的航距若小于直线距离，那是物理上不可能的。
"""
from __future__ import annotations

import gzip
import math
from functools import lru_cache
from pathlib import Path

R_NM = 3440.065          # 地球半径，海里
_MASK_W, _MASK_H = 3600, 1800   # 0.1°/格

@lru_cache(maxsize=1)
def _mask() -> bytes:
    """陆地点阵。见 make_landmask.py。"""
    p = Path(__file__).resolve().parent / "land_mask.bin.gz"
    return gzip.decompress(p.read_bytes())


def is_land(lat: float, lng: float) -> bool:
    """这一格是不是陆地。0.5° 一格，赤道附近约 30 海里。"""
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return False
    x = int((lng + 180.0) * (_MASK_W / 360.0))
    y = int((90.0 - lat) * (_MASK_H / 180.0))
    x = min(max(x, 0), _MASK_W - 1)
    y = min(max(y, 0), _MASK_H - 1)
    return bool(_mask()[y * _MASK_W + x])


def hav_nm(a: tuple[float, float], b: tuple[float, float]) -> float:
    """大圆距离，海里。"""
    la1, lo1 = math.radians(a[0]), math.radians(a[1])
    la2, lo2 = math.radians(b[0]), math.radians(b[1])
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2)
    return 2 * R_NM * math.asin(math.sqrt(h))


def _sample(a, b, n: int = 48):
    """大圆弧上的中间点（不含两端）。"""
    la1, lo1 = math.radians(a[0]), math.radians(a[1])
    la2, lo2 = math.radians(b[0]), math.radians(b[1])
    d = hav_nm(a, b) / R_NM
    if d < 1e-9:
        return []
    out = []
    for i in range(1, n):
        f = i / n
        A = math.sin((1 - f) * d) / math.sin(d)
        B = math.sin(f * d) / math.sin(d)
        x = A * math.cos(la1) * math.cos(lo1) + B * math.cos(la2) * math.cos(lo2)
        y = A * math.cos(la1) * math.sin(lo1) + B * math.cos(la2) * math.sin(lo2)
        z = A * math.sin(la1) + B * math.sin(la2)
        out.append((math.degrees(math.atan2(z, math.hypot(x, y))),
                    math.degrees(math.atan2(y, x))))
    return out


def leg_blocked(a, b) -> tuple[bool, float]:
    """这条边穿不穿陆。返回 (是否禁行, 穿陆比例)。

    两端点本身不算 —— 港口就建在海岸上，110m 的陆地点阵分不出
    港口是在这边还是那边。只看中间采样点。

    短边（< 150 海里）放宽：这个分辨率下近岸的判定本来就不可靠，
    卡太死会让同一港区内的短驳（尼日尔河三角洲那几个港相距几海里）
    全部走不通。
    """
    pts = _sample(a, b)
    if not pts:
        return False, 0.0
    hits = sum(1 for la, lo in pts if is_land(la, lo))
    frac = hits / len(pts)
    dist = hav_nm(a, b)
    if dist < 150.0:
        return False, frac
    return frac > 0.5, frac


@lru_cache(maxsize=512)
def _edge_cost(a: tuple[float, float], b: tuple[float, float]):
    """边的代价；穿陆的边代价为 None（不走）。"""
    blocked, _ = leg_blocked(a, b)
    return None if blocked else hav_nm(a, b)
