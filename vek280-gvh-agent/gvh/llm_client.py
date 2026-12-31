"""Configurable third-party OpenAI-compatible LLM client (DeepSeek V4.1 ready).

Zero external dependencies: uses only Python's standard ``urllib.request``.
Never hardcodes official vendor domains or API keys; all endpoints, keys, and
model names come strictly from configuration or environment variables.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import time
from typing import Any, Callable, Mapping, Protocol, Sequence
import urllib.error
import urllib.parse
import urllib.request


@dataclass(frozen=True)
class LLMConfig:
    """Connection settings for an OpenAI-compatible third-party API endpoint."""

    base_url: str
    api_key: str
    model: str = "deepseek-v4.1-flash"
    evolver_model: str = ""
    reasoning_effort: str = ""
    prompt_cache_key: str = ""
    timeout_s: float = 180.0
    max_retries: int = 2
    temperature: float = 0.2
    stream: bool = True
    extra_headers: dict[str, str] = field(default_factory=dict)

    @property
    def effective_evolver_model(self) -> str:
        return self.evolver_model.strip() or self.model

    @classmethod
    def from_env(cls) -> "LLMConfig":
        """Build config from GVH_* environment variables (never hardcoded)."""
        base_url = os.environ.get("GVH_API_BASE_URL", "").strip()
        api_key = os.environ.get("GVH_API_KEY", "").strip()
        model = os.environ.get("GVH_MODEL", "deepseek-v4.1-flash").strip()
        evolver_model = os.environ.get("GVH_EVOLVER_MODEL", "").strip()
        reasoning_effort = os.environ.get("GVH_REASONING_EFFORT", "").strip()
        prompt_cache_key = os.environ.get("GVH_PROMPT_CACHE_KEY", "").strip()
        timeout_s = float(os.environ.get("GVH_API_TIMEOUT_S", "180"))
        max_retries = int(os.environ.get("GVH_API_MAX_RETRIES", "2"))
        temperature = float(os.environ.get("GVH_TEMPERATURE", "0.2"))
        stream_env = os.environ.get("GVH_API_STREAM", "1").strip().lower()
        stream = stream_env not in {"0", "false", "no", "off"}
        return cls(
            base_url=base_url,
            api_key=api_key,
            model=model,
            evolver_model=evolver_model,
            reasoning_effort=reasoning_effort,
            prompt_cache_key=prompt_cache_key,
            timeout_s=timeout_s,
            max_retries=max_retries,
            temperature=temperature,
            stream=stream,
        )


@dataclass(frozen=True)
class LLMResponse:
    """Normalized chat completion response with usage accounting."""

    content: str
    model: str
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    elapsed_s: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class UsageLedger:
    """Tracks cumulative LLM call counts, tokens, cache hits, and wall-clock time."""

    calls: int = 0
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    total_elapsed_s: float = 0.0
    calls_by_role: dict[str, int] = field(default_factory=dict)

    def record(self, resp: LLMResponse, *, role: str = "stimulus") -> None:
        self.calls += 1
        self.prompt_tokens += int(resp.prompt_tokens)
        self.cached_tokens += int(resp.cached_tokens)
        self.completion_tokens += int(resp.completion_tokens)
        self.total_tokens += int(resp.total_tokens)
        self.total_elapsed_s += float(resp.elapsed_s)
        self.calls_by_role[role] = self.calls_by_role.get(role, 0) + 1

    def snapshot(self) -> tuple[int, int]:
        return self.calls, self.total_tokens

    def to_dict(self) -> dict[str, Any]:
        rate = round(self.cached_tokens / self.prompt_tokens, 4) if self.prompt_tokens else 0.0
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "cached_tokens": self.cached_tokens,
            "cache_hit_rate": rate,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "total_elapsed_s": round(self.total_elapsed_s, 3),
            "calls_by_role": dict(self.calls_by_role),
        }


class LLMClientError(RuntimeError):
    """Raised when an OpenAI-compatible HTTP request fails after retries."""


class LLMClient(Protocol):
    """Minimal protocol implemented by both HTTP and mock LLM clients."""

    ledger: UsageLedger

    def chat(
        self,
        messages: Sequence[Mapping[str, str]],
        *,
        role: str = "stimulus",
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse: ...


def _chat_completions_url(base_url: str) -> str:
    clean = base_url.strip().rstrip("/")
    if not clean:
        raise LLMClientError("GVH_API_BASE_URL is empty; configure your third-party OpenAI-compatible endpoint")
    if clean.endswith("/chat/completions"):
        return clean
    return f"{clean}/chat/completions"


def _is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _extract_cached_tokens(usage: Mapping[str, Any]) -> int:
    """Extract cached prompt tokens across OpenAI and DeepSeek usage schemas."""
    if not isinstance(usage, Mapping):
        return 0
    details = usage.get("prompt_tokens_details")
    if isinstance(details, Mapping) and details.get("cached_tokens") is not None:
        return int(details.get("cached_tokens") or 0)
    if usage.get("prompt_cache_hit_tokens") is not None:
        return int(usage.get("prompt_cache_hit_tokens") or 0)
    return 0


def _parse_sse_stream(resp: Any, chosen_model: str, elapsed_fn: Callable[[], float]) -> LLMResponse:
    """Assemble content and usage from an OpenAI-compatible SSE stream."""
    content_parts: list[str] = []
    usage: dict[str, Any] = {}
    resp_model = chosen_model
    saw_data = False
    raw_lines: list[str] = []
    for raw_line in resp:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        if len(raw_lines) < 4:
            raw_lines.append(line)
        if not line.startswith("data:"):
            continue
        saw_data = True
        data_str = line[5:].strip()
        if data_str == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if chunk.get("model"):
            resp_model = str(chunk["model"])
        if chunk.get("usage"):
            usage = chunk["usage"]
        choices = chunk.get("choices") or []
        if choices:
            delta = choices[0].get("delta") or {}
            piece = delta.get("content")
            if piece:
                content_parts.append(str(piece))
    if not saw_data:
        # Fallback in case server ignored stream=True and returned plain JSON
        joined = "\n".join(raw_lines)
        rest = resp.read().decode("utf-8", errors="replace")
        raw_text = (joined + rest).strip()
        parsed = json.loads(raw_text)
        choices = parsed.get("choices") or []
        if not choices:
            raise LLMClientError(f"empty choices from stream fallback: {raw_text[:300]}")
        msg = choices[0].get("message") or {}
        usage = parsed.get("usage") or {}
        prompt_tok = int(usage.get("prompt_tokens") or 0)
        cached_tok = _extract_cached_tokens(usage)
        comp_tok = int(usage.get("completion_tokens") or 0)
        total_tok = int(usage.get("total_tokens") or (prompt_tok + comp_tok))
        return LLMResponse(
            content=str(msg.get("content") or ""),
            model=str(parsed.get("model") or chosen_model),
            prompt_tokens=prompt_tok,
            cached_tokens=cached_tok,
            completion_tokens=comp_tok,
            total_tokens=total_tok,
            elapsed_s=elapsed_fn(),
            raw=parsed,
        )
    content = "".join(content_parts)
    if not content:
        raise LLMClientError("empty content in SSE stream response")
    prompt_tok = int(usage.get("prompt_tokens") or 0)
    cached_tok = _extract_cached_tokens(usage)
    comp_tok = int(usage.get("completion_tokens") or 0)
    total_tok = int(usage.get("total_tokens") or (prompt_tok + comp_tok))
    return LLMResponse(
        content=content,
        model=resp_model,
        prompt_tokens=prompt_tok,
        cached_tokens=cached_tok,
        completion_tokens=comp_tok,
        total_tokens=total_tok,
        elapsed_s=elapsed_fn(),
        raw={"streamed": True, "usage": usage},
    )


class OpenAICompatibleClient:
    """Standard-library HTTP client for any third-party OpenAI-compatible API."""

    def __init__(self, config: LLMConfig) -> None:
        self.config = config
        self.ledger = UsageLedger()

    def chat(
        self,
        messages: Sequence[Mapping[str, str]],
        *,
        role: str = "stimulus",
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        if not self.config.api_key:
            raise LLMClientError("GVH_API_KEY is empty; export GVH_API_KEY before running with live LLM")
        url = _chat_completions_url(self.config.base_url)
        chosen_model = model or (
            self.config.effective_evolver_model if role == "evolver" else self.config.model
        )
        payload: dict[str, Any] = {
            "model": chosen_model,
            "messages": [dict(m) for m in messages],
            "temperature": self.config.temperature if temperature is None else float(temperature),
        }
        effective_max_tokens = max_tokens
        if effective_max_tokens is None:
            effective_max_tokens = 16384 if role == "evolver" else 12288
        payload["max_tokens"] = int(effective_max_tokens)
        eff = self.config.reasoning_effort
        if not eff:
            mlow = chosen_model.lower()
            if "deepseek" in mlow:
                eff = "high"
            elif "glm" in mlow:
                eff = "low"
        if eff:
            payload["reasoning_effort"] = eff
        if self.config.prompt_cache_key:
            payload["prompt_cache_key"] = f"{self.config.prompt_cache_key}:{role}"
        if self.config.stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
            "User-Agent": "vek280-gvh-agent/0.1",
            **self.config.extra_headers,
        }

        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if _is_loopback_url(url)
            else None
        )

        last_err: Exception | None = None
        for attempt in range(self.config.max_retries + 1):
            t0 = time.monotonic()
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                open_ctx = (
                    opener.open(req, timeout=self.config.timeout_s)
                    if opener is not None
                    else urllib.request.urlopen(req, timeout=self.config.timeout_s)
                )
                with open_ctx as resp:
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if self.config.stream and "text/event-stream" in ctype:
                        out = _parse_sse_stream(resp, chosen_model, lambda: time.monotonic() - t0)
                    else:
                        raw_text = resp.read().decode("utf-8", errors="replace")
                        elapsed = time.monotonic() - t0
                        if raw_text.lstrip().startswith("data:"):
                            out = _parse_sse_stream(
                                [ln.encode("utf-8") for ln in raw_text.splitlines()],
                                chosen_model,
                                lambda: elapsed,
                            )
                        else:
                            parsed = json.loads(raw_text)
                            choices = parsed.get("choices") or []
                            if not choices:
                                raise LLMClientError(f"empty choices from {url}: {raw_text[:300]}")
                            msg = choices[0].get("message") or {}
                            content = str(msg.get("content") or "")
                            usage = parsed.get("usage") or {}
                            prompt_tok = int(usage.get("prompt_tokens") or 0)
                            comp_tok = int(usage.get("completion_tokens") or 0)
                            total_tok = int(usage.get("total_tokens") or (prompt_tok + comp_tok))
                            cached_tok = _extract_cached_tokens(usage)
                            out = LLMResponse(
                                content=content,
                                model=str(parsed.get("model") or chosen_model),
                                prompt_tokens=prompt_tok,
                                completion_tokens=comp_tok,
                                total_tokens=total_tok,
                                cached_tokens=cached_tok,
                                elapsed_s=elapsed,
                                raw=parsed,
                            )
                self.ledger.record(out, role=role)
                return out
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, LLMClientError) as exc:
                last_err = exc
                if isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500 and exc.code != 429:
                    detail = ""
                    try:
                        detail = exc.read().decode("utf-8", errors="replace")[:400]
                    except Exception:
                        pass
                    raise LLMClientError(f"HTTP {exc.code} from {url}: {detail}") from exc
                if attempt < self.config.max_retries:
                    time.sleep(min(2.0 * (attempt + 1), 6.0))
        raise LLMClientError(f"LLM request failed after {self.config.max_retries + 1} attempts: {last_err}") from last_err


class MockLLMClient:
    """Deterministic scripted LLM client for offline unit and E2E testing."""

    def __init__(
        self,
        handler: Callable[[Sequence[Mapping[str, str]], str], str] | None = None,
        *,
        model: str = "mock-deepseek-v4.1",
        tokens_per_call: int = 1200,
    ) -> None:
        self._handler = handler
        self.model = model
        self.tokens_per_call = int(tokens_per_call)
        self.ledger = UsageLedger()
        self.history: list[dict[str, Any]] = []

    def chat(
        self,
        messages: Sequence[Mapping[str, str]],
        *,
        role: str = "stimulus",
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        del temperature, max_tokens
        msg_list = [dict(m) for m in messages]
        self.history.append({"role": role, "messages": msg_list})
        if self._handler is None:
            content = '{"tag": "noop", "controls": {}, "asm": "OBS_MAGIC\\nnop\\n"}'
        else:
            content = self._handler(msg_list, role)
        out = LLMResponse(
            content=content,
            model=model or self.model,
            prompt_tokens=self.tokens_per_call // 2,
            completion_tokens=self.tokens_per_call - (self.tokens_per_call // 2),
            total_tokens=self.tokens_per_call,
            elapsed_s=0.002,
        )
        self.ledger.record(out, role=role)
        return out
