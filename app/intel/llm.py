# -*- coding: utf-8 -*-
"""LLM 客户端（Azure OpenAI）。

镜像 D:\\AI\\PriceManagement\\app\\azure_chat.py 的约定：
    chat_completion(...) -> (content, err)   返回元组，不抛异常

实测（2026-12）：
    端点   https://TradingAgentGPT5.cognitiveservices.azure.com
    部署   gpt-5.2
    版本   api-version=2024-12-01-preview
    参数   max_completion_tokens（不是 max_tokens）

注意：用户其他项目里还有 gpt-5-chat / openai4tradingagent 等分歧配置，
本文件只认上面这一组（已实测可用）。要改就在 .env 里改。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent.parent

DEFAULT_ENDPOINT = "https://TradingAgentGPT5.cognitiveservices.azure.com"
DEFAULT_DEPLOYMENT = "gpt-5.2"
DEFAULT_API_VERSION = "2024-12-01-preview"


def _load_config() -> dict:
    """从 .env / 环境变量读配置。"""
    cfg = {
        "api_key": "",
        "endpoint": DEFAULT_ENDPOINT,
        "deployment": DEFAULT_DEPLOYMENT,
        "api_version": DEFAULT_API_VERSION,
    }

    # .env
    env_file = ROOT / ".env"
    if env_file.exists():
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                cfg[k.strip().lower()] = v.strip().strip('"').strip("'")
        except OSError:
            pass

    # 环境变量优先
    for k in list(cfg):
        env_v = os.environ.get(f"AZURE_{k.upper()}") or os.environ.get(k.upper())
        if env_v:
            cfg[k] = env_v

    return cfg


def is_enabled() -> bool:
    """LLM 是否可用。设置 LLM_OFF=1 可强制关闭（优雅降级）。"""
    if os.environ.get("LLM_OFF", "").lower() in ("1", "true", "yes"):
        return False
    return bool(_load_config()["api_key"])


def chat_completion(
    messages: list[dict],
    *,
    max_tokens: int = 2000,
    temperature: Optional[float] = None,
    timeout: int = 90,
) -> tuple[Optional[str], str]:
    """调用 LLM。返回 (内容, 错误)。失败时内容为 None。

    不抛异常 —— 报价工具不能因为 AI 挂了就算不出来。
    """
    cfg = _load_config()
    if not cfg["api_key"]:
        return None, "未配置 Azure OpenAI API Key（在项目 .env 里设 AZURE_API_KEY）"

    url = (
        f"{cfg['endpoint'].rstrip('/')}/openai/deployments/"
        f"{cfg['deployment']}/chat/completions"
        f"?api-version={cfg['api_version']}"
    )

    payload: dict = {
        "messages": messages,
        "max_completion_tokens": max_tokens,
    }
    if temperature is not None:
        payload["temperature"] = temperature

    import requests

    try:
        r = requests.post(
            url,
            headers={"api-key": cfg["api_key"], "Content-Type": "application/json"},
            json=payload,
            timeout=timeout,
        )
    except Exception as e:  # noqa: BLE001
        return None, f"请求失败: {type(e).__name__}: {e}"

    if r.status_code != 200:
        return None, f"HTTP {r.status_code}: {r.text[:200]}"

    try:
        data = r.json()
        return data["choices"][0]["message"]["content"], ""
    except (KeyError, IndexError, json.JSONDecodeError) as e:
        return None, f"响应解析失败: {e}"


def extract_json(text: str) -> Optional[dict]:
    """从 LLM 回复里抽出 JSON。容忍 ```json 围栏与前后废话。"""
    if not text:
        return None
    # 去掉代码围栏
    t = re.sub(r"```(?:json)?", "", text).strip().rstrip("`").strip()
    # 直接试
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    # 找第一个 { ... } 块
    m = re.search(r"\{.*\}", t, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
    return None