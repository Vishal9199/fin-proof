"""Local / On-Prem AI provider (Ollama native + OpenAI-compatible local endpoints).

Enables zero-egress, air-gapped financial reconciliation using locally hosted
open-weights models (Qwen 2.5, Llama 3.1/3.2-Vision, Mistral) via:
  - Ollama native REST API (default `http://localhost:11434`, `/api/chat` + `/api/tags`)
  - Any OpenAI-compatible local runtime whose base URL ends with `/v1`
    (e.g. LM Studio `http://localhost:1234/v1` or vLLM `http://localhost:8001/v1`)

Token counts map directly from the local inference runtime (`prompt_eval_count` /
`eval_count`), while USD cost reports $0.00 in `catalog.py` for full on-prem
AgentOps visibility.
"""
from __future__ import annotations

import base64
from typing import Any

from .base import (
    Attachment,
    LLMProvider,
    LLMResponse,
    ProviderCapabilityError,
    TransientProviderError,
)


def _normalize_base_url(base_url: str | None) -> str:
    url = (base_url or "http://localhost:11434").strip().rstrip("/")
    return url or "http://localhost:11434"


class OllamaProvider(LLMProvider):
    """Provider adapter for local Ollama and OpenAI-compatible local servers."""

    id = "ollama"
    supports_attachments = True

    def __init__(
        self,
        api_key: str = "",
        *,
        base_url: str = "http://localhost:11434",
    ) -> None:
        self._api_key = api_key
        self._base_url = _normalize_base_url(base_url)

    @property
    def is_openai_compat(self) -> bool:
        return self._base_url.endswith("/v1")

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        import httpx  # lazy import consistent with sibling providers

        url = f"{self._base_url}{path}"
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(url, json=payload, headers=self._headers())
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
            raise TransientProviderError(
                f"Cannot reach local model runtime at {self._base_url}: {exc}"
            ) from exc

        if resp.status_code in (408, 409, 429) or resp.status_code >= 500:
            raise TransientProviderError(
                f"Local model runtime returned HTTP {resp.status_code}: {resp.text[:200]}"
            )
        resp.raise_for_status()
        return resp.json()

    async def _get_json(self, path: str) -> dict[str, Any]:
        import httpx

        url = f"{self._base_url}{path}"
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(url, headers=self._headers())
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
            raise TransientProviderError(
                f"Cannot reach local model runtime at {self._base_url}: {exc}"
            ) from exc
        resp.raise_for_status()
        return resp.json()

    async def complete(
        self,
        *,
        model: str,
        prompt: str,
        system: str | None = None,
        max_tokens: int = 512,
    ) -> LLMResponse:
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        if self.is_openai_compat:
            data = await self._post_json(
                "/chat/completions",
                {
                    "model": model,
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "temperature": 0.1,
                },
            )
            choices = data.get("choices") or []
            text = (choices[0].get("message") or {}).get("content", "") if choices else ""
            usage = data.get("usage") or {}
            return LLMResponse(
                text=str(text or ""),
                input_tokens=int(usage.get("prompt_tokens") or 0),
                output_tokens=int(usage.get("completion_tokens") or 0),
                model=model,
            )

        data = await self._post_json(
            "/api/chat",
            {
                "model": model,
                "messages": messages,
                "stream": False,
                "options": {"num_predict": max_tokens, "temperature": 0.1},
            },
        )
        msg = data.get("message") or {}
        return LLMResponse(
            text=str(msg.get("content") or ""),
            input_tokens=int(data.get("prompt_eval_count") or 0),
            output_tokens=int(data.get("eval_count") or 0),
            model=model,
        )

    async def complete_multimodal(
        self,
        *,
        model: str,
        prompt: str,
        attachments: list[Attachment],
        system: str | None = None,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        for att in attachments:
            if att.media_type == "application/pdf":
                raise ProviderCapabilityError(
                    "Local Ollama vision accepts image attachments; PDFs must have a text layer or be rendered to PNG."
                )

        if self.is_openai_compat:
            parts: list[dict[str, Any]] = []
            for att in attachments:
                b64 = base64.b64encode(att.data).decode("ascii")
                parts.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{att.media_type};base64,{b64}"},
                })
            parts.append({"type": "text", "text": prompt})
            messages: list[dict[str, Any]] = []
            if system:
                messages.append({"role": "system", "content": system})
            messages.append({"role": "user", "content": parts})
            data = await self._post_json(
                "/chat/completions",
                {
                    "model": model,
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "temperature": 0.1,
                },
            )
            choices = data.get("choices") or []
            text = (choices[0].get("message") or {}).get("content", "") if choices else ""
            usage = data.get("usage") or {}
            return LLMResponse(
                text=str(text or ""),
                input_tokens=int(usage.get("prompt_tokens") or 0),
                output_tokens=int(usage.get("completion_tokens") or 0),
                model=model,
            )

        encoded_images = [base64.b64encode(att.data).decode("ascii") for att in attachments]
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt, "images": encoded_images})
        data = await self._post_json(
            "/api/chat",
            {
                "model": model,
                "messages": messages,
                "stream": False,
                "options": {"num_predict": max_tokens, "temperature": 0.1},
            },
        )
        msg = data.get("message") or {}
        return LLMResponse(
            text=str(msg.get("content") or ""),
            input_tokens=int(data.get("prompt_eval_count") or 0),
            output_tokens=int(data.get("eval_count") or 0),
            model=model,
        )

    async def list_models(self) -> list[tuple[str, str]]:
        if self.is_openai_compat:
            data = await self._get_json("/models")
            models = data.get("data") or []
            out = [(str(m["id"]), str(m["id"])) for m in models if m.get("id")]
            return sorted(out)

        data = await self._get_json("/api/tags")
        models = data.get("models") or []
        out: list[tuple[str, str]] = []
        for m in models:
            name = m.get("name") or m.get("model")
            if not name:
                continue
            size_gb = ""
            if isinstance(m.get("size"), (int, float)) and m["size"] > 0:
                size_gb = f" ({m['size'] / (1024 ** 3):.1f} GB)"
            out.append((str(name), f"{name}{size_gb}"))
        return sorted(out)
