# -*- coding: utf-8 -*-
"""启动航次报价估算器。

用法:
    python run.py            # http://127.0.0.1:8000
    python run.py --port 9000
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--reload", action="store_true")
    args = ap.parse_args()

    import uvicorn

    print(f"航次报价估算器 → http://{args.host}:{args.port}")
    print("按 Ctrl+C 停止")
    uvicorn.run(
        "app.web.server:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())