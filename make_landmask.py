# -*- coding: utf-8 -*-
"""把 Natural Earth 陆地栅格化成点阵，供航线关键点路由用。

为什么要预栅格：路由器要反复问「这条大圆边穿不穿陆地」。
逐点跑多边形内含测试，13 个港口 + 8 个关键点的小图上就是上百万次，
每次请求都跑一遍太慢。栅格化之后判断退化成一次数组查表。

数据是 Natural Earth 110m 陆地（公有领域）。0.5° 一格，
赤道附近约 30 海里 —— 对「这条路是不是横穿大陆」够用了。

用法：python make_landmask.py <ne_110m_land.json>
产物 app/land_mask.bin.gz 进仓库（4KB），换机器不必重新下载源数据。
"""
import json
import sys
from pathlib import Path

import os
# 分辨率可调：越细越准，文件越大。默认 0.1°（3600×1800）。
RES = float(os.environ.get("LAND_RES", "0.1"))
W, H = int(360 / RES), int(180 / RES)
OUT = Path(__file__).resolve().parent / "app" / "land_mask.bin.gz"


def main(src: str) -> None:
    d = json.loads(Path(src).read_text(encoding="utf-8"))
    rings = []
    for feat in d.get("features", []):
        g = feat.get("geometry") or {}
        if g["type"] == "Polygon":
            rings.append(g["coordinates"])
        elif g["type"] == "MultiPolygon":
            rings.extend(g["coordinates"])

    # 每条扫描线做一遍奇偶填充：比逐格跑多边形快得多
    cells = bytearray(W * H)
    for poly in rings:
        for ring in poly:
            pts = [(lo, la) for lo, la in ring]
            ys = [int((90.0 - la) * (H / 180.0)) for _, la in pts]
            for y in range(max(0, min(ys)), min(H, max(ys) + 1)):
                lat = 90.0 - (y + 0.5) * (180.0 / H)
                xs = []
                n = len(pts)
                for i in range(n):
                    x1, y1 = pts[i]
                    x2, y2 = pts[(i + 1) % n]
                    if (y1 <= lat < y2) or (y2 <= lat < y1):
                        t = (lat - y1) / (y2 - y1)
                        xs.append(x1 + t * (x2 - x1))
                xs.sort()
                for k in range(0, len(xs) - 1, 2):
                    a = int((xs[k] + 180.0) * (W / 360.0))
                    b = int((xs[k + 1] + 180.0) * (W / 360.0))
                    for x in range(max(0, a), min(W, b + 1)):
                        cells[y * W + x] = 1

    # 1 字节/格是 253KB，gzip 之后 4KB —— 二值图压得好，没理由存展开的
    import gzip
    OUT.write_bytes(gzip.compress(bytes(cells), 9))
    land = sum(cells)
    print(f"{OUT.name}: {W}×{H} = {len(cells)} 格，陆地 {land} 格"
          f"（{land/len(cells)*100:.1f}%），压缩后 {OUT.stat().st_size/1024:.1f} KB")


if __name__ == "__main__":
    main(sys.argv[1])