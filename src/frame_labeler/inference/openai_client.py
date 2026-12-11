"""Standard OpenAI-compatible vision client with strict finish_reason validation."""

from __future__ import annotations

import base64
import io
import json
import re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import httpx
from PIL import Image

from frame_labeler.inference.guardrails import TileRegion
from frame_labeler.inference.parsers.base import ParserError, strict_json_loads
from frame_labeler.inference.prompts import build_chat_messages
from frame_labeler.media.tiling import TileSpec, prepare_view_image

MAX_EXCERPT_CHARS = 1000
DEFAULT_MAX_TOKENS = 2048

_JSON_AUTH_BEARER_PATTERN = re.compile(
    r'(?i)("authorization"\s*:\s*"bearer\s+)(?!\[REDACTED\]")([^"]+)(")'
)
_PLAIN_AUTH_BEARER_PATTERN = re.compile(
    r"""(?i)(["']?authorization["']?\s*[:=]\s*["']?\s*bearer\s+)(?!\[REDACTED\])([^\s"',;}\]]+)"""
)


@dataclass(frozen=True)
class VisionCallResult:
    ok: bool
    content: str | None
    finish_reason: str | None
    http_status: int | None
    error_code: str | None
    error_message: str | None
    latency_ms: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    raw_response_excerpt: str | None = None


def prepare_tile_image_url(
    image_path: Path,
    tile: TileRegion | TileSpec,
    *,
    max_image_edge: int = 0,
) -> tuple[str, tuple[int, int]]:
    """Crop a tile from the immutable landed JPEG, optionally downscale, and base64-encode."""
    with Image.open(image_path) as opened:
        image = opened.convert("RGB")
    sent_image, width, height = prepare_view_image(image, tile, max_image_edge=max_image_edge)

    buffer = io.BytesIO()
    sent_image.save(buffer, format="JPEG", quality=92)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}", (width, height)


def build_vision_payload(
    *,
    model: str,
    image_url: str,
    prompt: str,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    system_prompt: str | None = None,
) -> dict[str, Any]:
    """Construct chat-completions payload placing image_url strictly before text."""
    return {
        "model": model,
        "temperature": 0,
        "max_tokens": max_tokens,
        "stream": False,
        "messages": build_chat_messages(image_url, prompt, system_prompt=system_prompt),
    }


def _excerpt(text: str | None) -> str | None:
    if not text:
        return None
    return text[:MAX_EXCERPT_CHARS]


def _scrub_secrets(text: str | None, api_key: str | None) -> str | None:
    """Redact plaintext/encoded api_key variants and Authorization Bearer headers."""
    if text is None:
        return None
    scrubbed = text
    if api_key:
        variants = {
            api_key,
            quote(api_key, safe=""),
            quote_plus(api_key),
            json.dumps(api_key, ensure_ascii=True)[1:-1],
            json.dumps(api_key, ensure_ascii=False)[1:-1],
        }
        non_empty = sorted((v for v in variants if v), key=len, reverse=True)
        if non_empty:
            pattern = re.compile("|".join(re.escape(v) for v in non_empty))
            scrubbed = pattern.sub("[REDACTED]", scrubbed)
    scrubbed = _JSON_AUTH_BEARER_PATTERN.sub(r"\1[REDACTED]\3", scrubbed)
    scrubbed = _PLAIN_AUTH_BEARER_PATTERN.sub(r"\1[REDACTED]", scrubbed)
    return scrubbed


def validate_chat_completion_response(
    status_code: int,
    raw_text: str,
    *,
    latency_ms: int,
) -> VisionCallResult:
    """Strictly require HTTP 200, non-empty choices, finish_reason == 'stop', and text content."""
    excerpt = _excerpt(raw_text)
    if status_code != 200:
        if status_code == 429:
            code = "HTTP_429"
        elif 500 <= status_code <= 599:
            code = "HTTP_5XX"
        else:
            code = f"HTTP_{status_code}"
        return VisionCallResult(
            ok=False,
            content=None,
            finish_reason=None,
            http_status=status_code,
            error_code=code,
            error_message=f"模型节点返回 HTTP {status_code}",
            latency_ms=latency_ms,
            raw_response_excerpt=excerpt,
        )

    try:
        data = strict_json_loads(raw_text)
    except ParserError as exc:
        return VisionCallResult(
            ok=False,
            content=None,
            finish_reason=None,
            http_status=status_code,
            error_code="INVALID_RESPONSE",
            error_message=f"响应不是有效 JSON: {exc}",
            latency_ms=latency_ms,
            raw_response_excerpt=excerpt,
        )

    if not isinstance(data, dict):
        return VisionCallResult(
            ok=False,
            content=None,
            finish_reason=None,
            http_status=status_code,
            error_code="INVALID_RESPONSE",
            error_message="响应顶层必须为 JSON 对象",
            latency_ms=latency_ms,
            raw_response_excerpt=excerpt,
        )

    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return VisionCallResult(
            ok=False,
            content=None,
            finish_reason=None,
            http_status=status_code,
            error_code="INVALID_RESPONSE",
            error_message="响应 choices 为空或结构无效",
            latency_ms=latency_ms,
            raw_response_excerpt=excerpt,
        )

    first = choices[0]
    finish_reason_raw = first.get("finish_reason")
    finish_reason = finish_reason_raw if isinstance(finish_reason_raw, str) else None

    usage = data.get("usage")
    prompt_tokens = None
    completion_tokens = None
    if isinstance(usage, dict):
        raw_pt = usage.get("prompt_tokens")
        raw_ct = usage.get("completion_tokens")
        max_sqlite_int = (1 << 63) - 1
        if type(raw_pt) is int and 0 <= raw_pt <= max_sqlite_int:
            prompt_tokens = raw_pt
        if type(raw_ct) is int and 0 <= raw_ct <= max_sqlite_int:
            completion_tokens = raw_ct

    if finish_reason_raw != "stop":
        if finish_reason == "length":
            code = "TRUNCATED"
            msg = "模型输出因达到长度上限被截断（finish_reason=length）"
        elif finish_reason == "content_filter":
            code = "CONTENT_FILTER"
            msg = "模型输出触发内容过滤（finish_reason=content_filter）"
        else:
            code = "INVALID_FINISH_REASON"
            msg = f"模型结束状态异常（finish_reason={finish_reason_raw!r}）"
        return VisionCallResult(
            ok=False,
            content=None,
            finish_reason=finish_reason,
            http_status=status_code,
            error_code=code,
            error_message=msg,
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            raw_response_excerpt=excerpt,
        )

    message = first.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        return VisionCallResult(
            ok=False,
            content=None,
            finish_reason=finish_reason,
            http_status=status_code,
            error_code="PARSE_ERROR",
            error_message="响应缺少字符串类型的 message.content",
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            raw_response_excerpt=excerpt,
        )

    return VisionCallResult(
        ok=True,
        content=content,
        finish_reason="stop",
        http_status=status_code,
        error_code=None,
        error_message=None,
        latency_ms=latency_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        raw_response_excerpt=_excerpt(content),
    )


class OpenAIVisionClient:
    """Async OpenAI Vision client with pooled HTTP connections and no secret leakage."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            limits=httpx.Limits(max_connections=128, max_keepalive_connections=64),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def call_vision(
        self,
        *,
        base_url: str,
        model: str,
        image_url: str,
        prompt: str,
        timeout_sec: float = 60.0,
        api_key: str | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        system_prompt: str | None = None,
    ) -> VisionCallResult:
        url = base_url.rstrip("/") + "/chat/completions"
        payload = build_vision_payload(
            model=model,
            image_url=image_url,
            prompt=prompt,
            max_tokens=max_tokens,
            system_prompt=system_prompt,
        )
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        start = time.monotonic()
        try:
            response = await self._client.post(
                url,
                content=body,
                headers=headers,
                timeout=timeout_sec,
            )
        except httpx.TimeoutException:
            latency_ms = max(0, round((time.monotonic() - start) * 1000))
            return VisionCallResult(
                ok=False,
                content=None,
                finish_reason=None,
                http_status=None,
                error_code="TIMEOUT",
                error_message=f"请求超时（>{timeout_sec}s）",
                latency_ms=latency_ms,
            )
        except (httpx.RequestError, httpx.InvalidURL, UnicodeEncodeError) as exc:
            latency_ms = max(0, round((time.monotonic() - start) * 1000))
            return VisionCallResult(
                ok=False,
                content=None,
                finish_reason=None,
                http_status=None,
                error_code="CONNECTION_ERROR",
                error_message=f"节点连接失败: {type(exc).__name__}",
                latency_ms=latency_ms,
            )

        latency_ms = max(0, round((time.monotonic() - start) * 1000))
        result = validate_chat_completion_response(
            response.status_code,
            response.text,
            latency_ms=latency_ms,
        )
        raw_excerpt_source = result.content if result.ok else response.text
        return replace(
            result,
            error_message=_scrub_secrets(result.error_message, api_key),
            raw_response_excerpt=_excerpt(_scrub_secrets(raw_excerpt_source, api_key)),
        )
