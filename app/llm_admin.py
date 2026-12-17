# -*- coding: utf-8 -*-
"""LLM 配置管理与连通测试。

取代第一轮里硬编码在 .env 的单端点。现在支持：
  - 多条目（主 + 备用）
  - 按 sort_order 依次尝试，任一成功即返回（冗余降级）
  - 每个条目可独立「测试连通」
  - 界面只显示掩码，绝不回传明文 key

配置来源优先级：数据库 > .env（首次启动时把 .env 灌进数据库）
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models


@dataclass
class ProviderConfig:
    """一次 LLM 调用需要的全部参数。"""

    name: str
    endpoint: str
    api_key: str
    deployment: str
    api_version: str
    provider_type: str = "azure"

    @property
    def masked_key(self) -> str:
        k = self.api_key or ""
        if not k:
            return "(未设置)"
        if len(k) <= 8:
            return "*" * len(k)
        return f"{k[:4]}{'*' * (len(k) - 8)}{k[-4:]}"

    def chat_url(self) -> str:
        return (
            f"{self.endpoint.rstrip('/')}/openai/deployments/"
            f"{self.deployment}/chat/completions"
            f"?api-version={self.api_version}"
        )


def list_providers(db: Session) -> list[models.LLMProvider]:
    return list(
        db.scalars(
            select(models.LLMProvider).order_by(
                models.LLMProvider.sort_order, models.LLMProvider.id
            )
        )
    )


def to_config(p: models.LLMProvider) -> ProviderConfig:
    return ProviderConfig(
        name=p.name,
        endpoint=p.endpoint,
        api_key=p.api_key,
        deployment=p.deployment,
        api_version=p.api_version,
        provider_type=p.provider_type,
    )


def active_providers(db: Session) -> list[ProviderConfig]:
    """按冗余顺序返回启用的条目。"""
    return [
        to_config(p)
        for p in list_providers(db)
        if p.is_active and p.api_key
    ]


def ensure_seeded_from_env(db: Session) -> None:
    """首次启动时把 .env 里的配置变成数据库条目。"""
    if list_providers(db):
        return

    key = os.environ.get("AZURE_API_KEY", "")
    if not key:
        env_file = models.__file__ and os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"
        )
        if os.path.exists(env_file):
            try:
                for line in open(env_file, encoding="utf-8").read().splitlines():
                    line = line.strip()
                    if line.startswith("AZURE_API_KEY="):
                        key = line.split("=", 1)[1].strip().strip('"').strip("'")
                        break
            except OSError:
                pass

    if not key:
        return  # 没配 key 就不建条目，界面会提示去添加

    db.add(
        models.LLMProvider(
            name="Azure OpenAI（主）",
            endpoint=os.environ.get(
                "AZURE_ENDPOINT",
                "https://TradingAgentGPT5.cognitiveservices.azure.com",
            ),
            api_key=key,
            deployment=os.environ.get("AZURE_DEPLOYMENT", "gpt-5.2"),
            api_version=os.environ.get("AZURE_API_VERSION", "2024-12-01-preview"),
            sort_order=0,
            is_default=True,
        )
    )
    db.flush()


# ------------------------------------------------------------ 连通测试


def test_provider(
    endpoint: str,
    api_key: str,
    deployment: str,
    api_version: str = "2024-12-01-preview",
    timeout: int = 30,
) -> tuple[bool, str]:
    """测试一个 LLM 条目能否真正完成一次调用。返回 (成功, 说明)。"""
    import requests

    if not endpoint or not api_key or not deployment:
        return False, "端点/Key/部署名 有未填项"

    url = (
        f"{endpoint.rstrip('/')}/openai/deployments/"
        f"{deployment}/chat/completions?api-version={api_version}"
    )
    try:
        r = requests.post(
            url,
            headers={"api-key": api_key, "Content-Type": "application/json"},
            json={
                "messages": [{"role": "user", "content": "ping"}],
                "max_completion_tokens": 5,
            },
            timeout=timeout,
        )
    except Exception as e:  # noqa: BLE001
        return False, f"请求失败: {type(e).__name__}: {e}"

    if r.status_code != 200:
        return False, f"HTTP {r.status_code}: {r.text[:150]}"

    try:
        _ = r.json()["choices"][0]["message"]["content"]
        return True, f"连通正常（{deployment}）"
    except (KeyError, IndexError, ValueError):
        return False, "返回结构异常，可能部署名不对"


def chat_with_fallback(
    db: Session,
    messages: list[dict],
    *,
    max_tokens: int = 2000,
    timeout: int = 90,
) -> tuple[Optional[str], str]:
    """按冗余顺序依次尝试所有启用的条目。

    返回 (内容, 错误)。全部失败才返回错误，由调用方降级到内置规则。
    """
    import requests

    providers = active_providers(db)
    if not providers:
        return None, "未配置任何 LLM 条目（可在「设置」页添加，或设 LLM_OFF=1）"

    errors: list[str] = []
    for cfg in providers:
        try:
            r = requests.post(
                cfg.chat_url(),
                headers={"api-key": cfg.api_key, "Content-Type": "application/json"},
                json={
                    "messages": messages,
                    "max_completion_tokens": max_tokens,
                },
                timeout=timeout,
            )
        except Exception as e:  # noqa: BLE001
            errors.append(f"{cfg.name}: {type(e).__name__}")
            continue

        if r.status_code != 200:
            errors.append(f"{cfg.name}: HTTP {r.status_code}")
            continue

        try:
            return r.json()["choices"][0]["message"]["content"], ""
        except (KeyError, IndexError, ValueError):
            errors.append(f"{cfg.name}: 响应解析失败")
            continue

    return None, "所有 LLM 条目均失败 → " + "; ".join(errors[:3])