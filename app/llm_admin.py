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
    """一次 LLM 调用需要的全部参数。

    provider_type:
      - "azure"    Azure OpenAI（URL 形如 /openai/deployments/{dep}/chat/completions?api-version=...）
      - "openai"   任何 OpenAI 兼容端点（Ollama、vLLM、本地代理、OpenRouter…）
                   URL 形如 {endpoint}/chat/completions，endpoint 通常已含 /v1
      - "anthropic" Anthropic  Messages API
    """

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

    @property
    def needs_key(self) -> bool:
        """本地 Ollama / 内网代理通常不需要 key。"""
        return self.provider_type in ("azure",)

    def chat_url(self) -> str:
        base = self.endpoint.rstrip("/")
        if self.provider_type == "azure":
            return (
                f"{base}/openai/deployments/{self.deployment}"
                f"/chat/completions?api-version={self.api_version}"
            )
        if self.provider_type == "anthropic":
            return f"{base}/v1/messages"
        # openai 兼容
        return f"{base}/chat/completions"

    def headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.provider_type == "azure":
            h["api-key"] = self.api_key
        elif self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def payload(self, messages: list[dict], max_tokens: int) -> dict:
        """各家参数名不同：gpt-5.x 只认 max_completion_tokens。"""
        if self.provider_type == "anthropic":
            p: dict = {
                "model": self.deployment,
                "max_tokens": max_tokens,
                "messages": [
                    m for m in messages if m.get("role") != "system"
                ],
            }
            sys_msg = next((m["content"] for m in messages if m.get("role") == "system"), None)
            if sys_msg:
                p["system"] = sys_msg
            return p
        if self.provider_type == "azure" and self.deployment.startswith("gpt-5"):
            # gpt-5.x 不接受 max_tokens
            return {
                "model": self.deployment,
                "messages": messages,
                "max_completion_tokens": max_tokens,
            }
        return {
            "model": self.deployment,
            "messages": messages,
            "max_tokens": max_tokens,
        }

    def extract_content(self, data: dict) -> str:
        """从各家响应里取出正文。"""
        if self.provider_type == "anthropic":
            blocks = data.get("content") or []
            return "".join(
                b.get("text", "") for b in blocks if b.get("type") == "text"
            )
        return (data.get("choices") or [{}])[0].get("message", {}).get("content", "")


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
        if p.is_active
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
    provider_type: str = "azure",
    timeout: int = 60,
) -> tuple[bool, str]:
    """测试一个 LLM 条目能否真正完成一次调用。返回 (成功, 说明)。"""
    import requests

    cfg = ProviderConfig(
        name="test",
        endpoint=endpoint,
        api_key=api_key,
        deployment=deployment,
        api_version=api_version,
        provider_type=provider_type,
    )

    # 本地/内网端点不要求 key；Azure 必须填
    if not endpoint or not deployment:
        return False, "端点与模型名都不能为空"
    if cfg.needs_key and not api_key:
        return False, "该类型必须填 API Key"

    try:
        r = requests.post(
            cfg.chat_url(),
            headers=cfg.headers(),
            json=cfg.payload(
                [{"role": "user", "content": "只回复两个字：正常"}], 512
            ),
            timeout=timeout,
        )
    except Exception as e:  # noqa: BLE001
        return False, f"请求失败: {type(e).__name__}: {e}"

    if r.status_code != 200:
        return False, f"HTTP {r.status_code}: {r.text[:150]}"

    try:
        content = cfg.extract_content(r.json())
    except (KeyError, IndexError, ValueError):
        return False, "返回结构异常，可能模型名不对"

    # 推理型模型会把思考放在 reasoning_content，content 可能为空 ——
    # 只要 HTTP 200 且结构正常就算连通，不因正文空而误判失败。
    del content
    return True, f"连通正常（{deployment}）"


def chat_with_fallback(
    db: Session,
    messages: list[dict],
    *,
    max_tokens: int = 2000,
    timeout: int = 120,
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
                headers=cfg.headers(),
                json=cfg.payload(messages, max_tokens),
                timeout=timeout,
            )
        except Exception as e:  # noqa: BLE001
            errors.append(f"{cfg.name}: {type(e).__name__}")
            continue

        if r.status_code != 200:
            errors.append(f"{cfg.name}: HTTP {r.status_code}")
            continue

        try:
            return cfg.extract_content(r.json()), ""
        except (KeyError, IndexError, ValueError):
            errors.append(f"{cfg.name}: 响应解析失败")
            continue

    return None, "所有 LLM 条目均失败 → " + "; ".join(errors[:3])