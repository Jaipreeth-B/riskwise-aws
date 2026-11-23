"""Thin LLM layer over the Amazon Bedrock Converse API.

Agents never depend on boto3 directly. They call `safe_complete`, which returns
None when no model is configured or the call fails, so every agent can fall back
to deterministic logic instead of crashing the pipeline.
"""

from __future__ import annotations

import json
import logging
from typing import Protocol

from .config import Settings

log = logging.getLogger(__name__)


class LLMClient(Protocol):
    def complete(self, system: str, prompt: str, *, max_tokens: int = 1024, temperature: float = 0.2) -> str: ...


class BedrockLLM:
    def __init__(self, model_id: str, region: str, max_attempts: int = 3) -> None:
        import boto3
        from botocore.config import Config

        cfg = Config(retries={"max_attempts": max_attempts, "mode": "adaptive"}, read_timeout=60)
        self._client = boto3.client("bedrock-runtime", region_name=region, config=cfg)
        self.model_id = model_id

    def complete(self, system: str, prompt: str, *, max_tokens: int = 1024, temperature: float = 0.2) -> str:
        resp = self._client.converse(
            modelId=self.model_id,
            system=[{"text": system}],
            messages=[{"role": "user", "content": [{"text": prompt}]}],
            inferenceConfig={"maxTokens": max_tokens, "temperature": temperature},
        )
        parts = resp["output"]["message"]["content"]
        return "".join(p.get("text", "") for p in parts).strip()


def get_llm(settings: Settings) -> LLMClient | None:
    if settings.llm_provider == "bedrock":
        return BedrockLLM(settings.bedrock_model_id, settings.aws_region)
    return None  # "mock": agents use their deterministic fallbacks


def safe_complete(llm: LLMClient | None, system: str, prompt: str, **kwargs) -> str | None:
    if llm is None:
        return None
    try:
        return llm.complete(system, prompt, **kwargs) or None
    except Exception as exc:  # network, throttling, access denied, ...
        log.warning("LLM call failed, using fallback: %s", exc)
        return None


def extract_json(text: str | None) -> dict | None:
    """Pull the first {...} object out of a model response."""
    if not text:
        return None
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        value = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None
