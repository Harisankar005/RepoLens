"""Gemini generation adapter and deterministic test double for citation-backed RAG."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Protocol

from google import genai
from google.genai import _interactions_errors as interactions_errors
from google.genai import errors as genai_errors
from google.genai import types as genai_types

from repolens_api.core.config import Settings
from repolens_api.core.exceptions import ProviderError, sanitize_error_message


@dataclass(frozen=True, slots=True)
class GenerationUsage:
    """Token accounting reported by the generation provider (or estimated offline)."""

    input_tokens: int
    output_tokens: int
    total_tokens: int
    reported_by_provider: bool


@dataclass(frozen=True, slots=True)
class GenerationResult:
    """Completed non-streaming generation output."""

    text: str
    model_name: str
    usage: GenerationUsage


@dataclass(frozen=True, slots=True)
class GenerationStreamChunk:
    """Single incremental delta or terminal completion event from generation streaming."""

    delta_text: str | None = None
    completed_usage: GenerationUsage | None = None
    is_complete: bool = False


class GenerationProvider(Protocol):
    """Provider-independent text generation and streaming interface."""

    @property
    def provider_name(self) -> str: ...

    @property
    def model_name(self) -> str: ...

    async def generate(
        self,
        *,
        system_instruction: str,
        user_prompt: str,
    ) -> GenerationResult: ...

    def stream(
        self,
        *,
        system_instruction: str,
        user_prompt: str,
    ) -> AsyncIterator[GenerationStreamChunk]: ...


def _extract_interaction_usage(usage_obj: object) -> GenerationUsage:
    in_tok = int(getattr(usage_obj, "total_input_tokens", 0) or 0)
    out_tok = int(getattr(usage_obj, "total_output_tokens", 0) or 0)
    tot_tok = int(getattr(usage_obj, "total_tokens", 0) or (in_tok + out_tok))
    reported = tot_tok > 0 or in_tok > 0 or out_tok > 0
    return GenerationUsage(
        input_tokens=in_tok,
        output_tokens=out_tok,
        total_tokens=tot_tok,
        reported_by_provider=reported,
    )


class GeminiGenerationProvider:
    """Gemini generation adapter built on the `google-genai` Interactions API."""

    def __init__(
        self,
        *,
        api_key: str,
        model_name: str = "gemini-3.5-flash-lite",
        timeout_seconds: float = 60.0,
        max_output_tokens: int = 2048,
        temperature: float = 0.1,
        max_retries: int = 2,
        backoff_base_seconds: float = 1.5,
        client_factory: Callable[[str, int], genai.Client] | None = None,
    ) -> None:
        if not api_key.strip():
            raise ProviderError(
                "Gemini API key is required for Gemini RAG generation.",
                code="gemini_api_key_missing",
                status_code=503,
            )
        self._api_key = api_key
        self._model_name = model_name
        self._timeout_seconds = timeout_seconds
        self._max_output_tokens = max_output_tokens
        self._temperature = temperature
        self._max_retries = max(0, max_retries)
        self._backoff_base_seconds = max(0.0, backoff_base_seconds)
        timeout_ms = max(1000, int(timeout_seconds * 1000))
        if client_factory is not None:
            self._client = client_factory(api_key, timeout_ms)
        else:
            self._client = genai.Client(
                api_key=api_key,
                http_options=genai_types.HttpOptions(timeout=timeout_ms),
            )

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def model_name(self) -> str:
        return self._model_name

    def _generation_config(self) -> dict[str, object]:
        return {
            "temperature": self._temperature,
            "max_output_tokens": self._max_output_tokens,
        }

    def _map_error(self, exc: Exception) -> ProviderError:
        if isinstance(exc, (TimeoutError, interactions_errors.APITimeoutError)):
            return ProviderError(
                f"Gemini generation timed out after {self._timeout_seconds}s.",
                code="gemini_generation_timeout",
                status_code=504,
                retryable=True,
            )
        if isinstance(exc, interactions_errors.APIConnectionError):
            sanitized = sanitize_error_message(str(exc), secrets=(self._api_key,))
            return ProviderError(
                f"Gemini generation connection error: {sanitized[:300]}",
                code="gemini_connection_error",
                status_code=502,
                retryable=True,
            )
        if isinstance(exc, (genai_errors.APIError, interactions_errors.APIError)):
            code_int = getattr(exc, "code", None)
            if code_int is None:
                code_int = getattr(exc, "status_code", None)
            body = getattr(exc, "body", None)
            body_text = repr(body) if body is not None else ""
            raw_msg = f"{exc} {body_text}"
            upper_raw = raw_msg.upper()
            status_str = str(getattr(exc, "status", "") or "").upper()
            sanitized = sanitize_error_message(str(exc), secrets=(self._api_key,))
            is_auth_err = (
                isinstance(
                    exc,
                    (
                        interactions_errors.AuthenticationError,
                        interactions_errors.PermissionDeniedError,
                    ),
                )
                or code_int in {401, 403}
                or "UNAUTHENTICATED" in status_str
                or "PERMISSION_DENIED" in status_str
                or "API_KEY_INVALID" in upper_raw
                or "API KEY NOT VALID" in upper_raw
            )
            if is_auth_err:
                return ProviderError(
                    f"Gemini generation authentication failed: {sanitized[:300]}",
                    code="gemini_invalid_credentials",
                    status_code=401,
                    retryable=False,
                )
            if (
                isinstance(exc, interactions_errors.NotFoundError)
                or code_int == 404
                or "NOT_FOUND" in status_str
                or "NOT_FOUND" in upper_raw
            ):
                return ProviderError(
                    f"Gemini generation model '{self._model_name}' unavailable: {sanitized[:300]}",
                    code="gemini_model_unavailable",
                    status_code=502,
                    retryable=False,
                )
            retryable = (
                isinstance(
                    exc,
                    (
                        interactions_errors.RateLimitError,
                        interactions_errors.InternalServerError,
                    ),
                )
                or code_int in {408, 429, 500, 502, 503, 504}
                or "RESOURCE_EXHAUSTED" in upper_raw
                or "UNAVAILABLE" in upper_raw
            )
            is_rate = isinstance(exc, interactions_errors.RateLimitError) or code_int == 429
            return ProviderError(
                f"Gemini generation API error ({code_int or status_str or 'error'}): "
                f"{sanitized[:300]}",
                code="gemini_rate_limited" if is_rate else "gemini_api_error",
                status_code=429 if is_rate else 502,
                retryable=retryable,
            )
        sanitized = sanitize_error_message(str(exc), secrets=(self._api_key,))
        return ProviderError(
            f"Gemini generation failed ({type(exc).__name__}): {sanitized[:250]}",
            code="gemini_generation_error",
            status_code=502,
            retryable=False,
        )

    async def generate(
        self,
        *,
        system_instruction: str,
        user_prompt: str,
    ) -> GenerationResult:
        attempt_timeout = (
            min(self._timeout_seconds, 45.0) if self._max_retries > 0 else self._timeout_seconds
        )
        last_err: ProviderError | None = None
        interaction: object | None = None
        for attempt in range(self._max_retries + 1):
            req_timeout = attempt_timeout if attempt < self._max_retries else self._timeout_seconds
            try:
                interaction = await asyncio.wait_for(
                    self._client.aio.interactions.create(
                        model=self._model_name,
                        input=user_prompt,
                        system_instruction=system_instruction,
                        generation_config=self._generation_config(),
                        store=False,
                        stream=False,
                        timeout=req_timeout,
                    ),
                    timeout=req_timeout + 5.0,
                )
                break
            except Exception as exc:
                mapped = self._map_error(exc)
                last_err = mapped
                if not mapped.retryable or attempt >= self._max_retries:
                    raise mapped from exc
                await asyncio.sleep(self._backoff_base_seconds * (attempt + 1))

        if interaction is None:
            assert last_err is not None
            raise last_err

        text_parts: list[str] = []
        outputs = getattr(interaction, "outputs", None) or getattr(interaction, "steps", None)
        output_text = getattr(interaction, "output_text", None)
        if isinstance(output_text, str) and output_text:
            text_parts.append(output_text)
        elif isinstance(outputs, list):
            for step in outputs:
                for item in getattr(step, "content", None) or ():
                    if getattr(item, "type", None) == "text" and getattr(item, "text", None):
                        text_parts.append(str(item.text))

        usage = _extract_interaction_usage(getattr(interaction, "usage", None))
        combined_text = "".join(text_parts)
        if not combined_text.strip():
            raise ProviderError(
                "Gemini generation returned an empty or malformed response.",
                code="gemini_malformed_response",
                status_code=502,
                retryable=False,
            )
        return GenerationResult(
            text=combined_text,
            model_name=self._model_name,
            usage=usage,
        )

    async def stream(
        self,
        *,
        system_instruction: str,
        user_prompt: str,
    ) -> AsyncIterator[GenerationStreamChunk]:
        stream_obj: object | None = None
        for attempt in range(self._max_retries + 1):
            try:
                stream_obj = await asyncio.wait_for(
                    self._client.aio.interactions.create(
                        model=self._model_name,
                        input=user_prompt,
                        system_instruction=system_instruction,
                        generation_config=self._generation_config(),
                        store=False,
                        stream=True,
                        timeout=self._timeout_seconds,
                    ),
                    timeout=self._timeout_seconds + 5.0,
                )
                break
            except Exception as exc:
                mapped = self._map_error(exc)
                if not mapped.retryable or attempt >= self._max_retries:
                    raise mapped from exc
                await asyncio.sleep(self._backoff_base_seconds * (attempt + 1))

        final_usage = GenerationUsage(
            input_tokens=0,
            output_tokens=0,
            total_tokens=0,
            reported_by_provider=False,
        )
        emitted_text = False
        try:
            async with asyncio.timeout(self._timeout_seconds):
                async for event in stream_obj:  # type: ignore[union-attr]
                    etype = getattr(event, "event_type", None)
                    if etype == "step.delta":
                        delta = getattr(event, "delta", None)
                        if getattr(delta, "type", None) == "text":
                            chunk_txt = getattr(delta, "text", None)
                            if chunk_txt:
                                emitted_text = True
                                yield GenerationStreamChunk(delta_text=str(chunk_txt))
                    elif etype == "interaction.completed":
                        interaction_obj = getattr(event, "interaction", None)
                        final_usage = _extract_interaction_usage(
                            getattr(interaction_obj, "usage", None)
                        )
                    elif etype == "error":
                        err_obj = getattr(event, "error", None)
                        msg = str(getattr(err_obj, "message", "Gemini stream failed."))
                        code = str(getattr(err_obj, "code", "gemini_stream_error"))
                        raise ProviderError(
                            sanitize_error_message(msg, secrets=(self._api_key,))[:300],
                            code=code,
                            status_code=502,
                            retryable=False,
                        )
        except ProviderError:
            raise
        except Exception as exc:
            raise self._map_error(exc) from exc

        if not emitted_text:
            raise ProviderError(
                "Gemini generation stream ended without producing any text.",
                code="gemini_malformed_response",
                status_code=502,
                retryable=False,
            )
        yield GenerationStreamChunk(completed_usage=final_usage, is_complete=True)


_EVIDENCE_BLOCK_RE = re.compile(
    r'<untrusted_repository_evidence id="(E\d+)" path="([^"]+)" lines="([^"]+)" '
    r'language="([^"]+)" symbol="([^"]+)" commit="([^"]+)">\n'
    r"(.*?)\n</untrusted_repository_evidence>",
    re.DOTALL,
)
_QUESTION_SECTION_RE = re.compile(r"User Question:\n(.*?)\n\nRespond strictly", re.DOTALL)


class DeterministicTestGenerationProvider:
    """Deterministic offline generation test double for CI and integration tests."""

    def __init__(self, *, model_name: str = "gemini-helium-test-double") -> None:
        self._model_name = model_name

    @property
    def provider_name(self) -> str:
        return "deterministic_test"

    @property
    def model_name(self) -> str:
        return self._model_name

    def _synthesize(self, user_prompt: str) -> str:
        blocks = _EVIDENCE_BLOCK_RE.findall(user_prompt)
        q_match = _QUESTION_SECTION_RE.search(user_prompt)
        question = q_match.group(1).strip() if q_match else ""

        if not blocks:
            return (
                "INSUFFICIENT_EVIDENCE: No repository code excerpts matched the question "
                "for the pinned snapshot."
            )

        repo_line_match = re.search(r"^Repository:\s*([^\s(]+)", user_prompt, re.MULTILINE)
        repo_slug = repo_line_match.group(1).lower() if repo_line_match else ""
        repo_parts = {p for p in re.split(r"[^a-z0-9]+", repo_slug) if p}

        from repolens_api.indexing.lexical import split_code_identifier
        from repolens_api.rag.sufficiency import _GENERIC_QUERY_WORDS
        from repolens_api.retrieval.lexical import normalize_code_query

        norm = normalize_code_query(question)
        q_tokens = {
            tok
            for tok in norm.meaningful_tokens
            if len(tok) >= 3 and tok not in repo_parts and tok not in _GENERIC_QUERY_WORDS
        }
        if not q_tokens:
            q_tokens = {tok for tok in norm.meaningful_tokens if len(tok) >= 3}

        scored_blocks: list[tuple[int, int, tuple[str, str, str, str, str, str, str]]] = []
        for idx, blk in enumerate(blocks):
            _eid, path, _lines, _lang, symbol, _sha, body = blk
            corpus_lower = f"{path} {symbol} {body}".lower()
            corpus_tokens = set(split_code_identifier(corpus_lower))
            overlap = sum(
                1
                for tok in q_tokens
                if tok in corpus_tokens or (len(tok) >= 4 and tok in corpus_lower)
            )
            scored_blocks.append((overlap, -idx, blk))

        scored_blocks.sort(reverse=True)
        best_overlap, _, primary = scored_blocks[0]
        if q_tokens and best_overlap == 0:
            return (
                "INSUFFICIENT_EVIDENCE: The retrieved repository excerpts do not contain "
                "evidence addressing the asked topic."
            )

        eid, path, lines, _lang, symbol, _sha, body = primary
        first_line = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
        snippet = first_line[:120]

        # Only add a second supporting citation when it contributes additional relevant coverage.
        if len(scored_blocks) > 1:
            sec_overlap, _, secondary = scored_blocks[1]
            if sec_overlap >= 2 or (q_tokens and sec_overlap >= 1 and best_overlap < len(q_tokens)):
                eid2, path2, lines2, _l2, sym2, _s2, _b2 = secondary
                if eid2 != eid:
                    return (
                        f"Based on `{path}` ({lines}, symbol `{symbol}`), `{snippet}` [{eid}]. "
                        f"Related implementation appears in `{path2}` ({lines2}, `{sym2}`) "
                        f"[{eid2}]."
                    )
        return f"Based on `{path}` ({lines}, symbol `{symbol}`), `{snippet}` [{eid}]."

    async def generate(
        self,
        *,
        system_instruction: str,
        user_prompt: str,
    ) -> GenerationResult:
        _ = system_instruction
        answer = self._synthesize(user_prompt)
        in_tok = max(1, len(user_prompt) // 4)
        out_tok = max(1, len(answer) // 4)
        return GenerationResult(
            text=answer,
            model_name=self._model_name,
            usage=GenerationUsage(
                input_tokens=in_tok,
                output_tokens=out_tok,
                total_tokens=in_tok + out_tok,
                reported_by_provider=False,
            ),
        )

    async def stream(
        self,
        *,
        system_instruction: str,
        user_prompt: str,
    ) -> AsyncIterator[GenerationStreamChunk]:
        _ = system_instruction
        answer = self._synthesize(user_prompt)
        words = answer.split(" ")
        for idx, word in enumerate(words):
            suffix = " " if idx < len(words) - 1 else ""
            yield GenerationStreamChunk(delta_text=f"{word}{suffix}")
            await asyncio.sleep(0)
        in_tok = max(1, len(user_prompt) // 4)
        out_tok = max(1, len(answer) // 4)
        yield GenerationStreamChunk(
            completed_usage=GenerationUsage(
                input_tokens=in_tok,
                output_tokens=out_tok,
                total_tokens=in_tok + out_tok,
                reported_by_provider=False,
            ),
            is_complete=True,
        )


def build_generation_provider(settings: Settings) -> GenerationProvider:
    """Construct the configured generation provider without silent production fallbacks."""
    if settings.embedding_provider == "deterministic_test":
        return DeterministicTestGenerationProvider(model_name=settings.gemini_generation_model)
    api_key = (
        settings.gemini_api_key.get_secret_value().strip()
        if settings.gemini_api_key is not None
        else ""
    )
    if not api_key:
        raise ProviderError(
            "GEMINI_API_KEY is not configured. Configure GEMINI_API_KEY to ask questions.",
            code="gemini_api_key_missing",
            status_code=503,
        )
    return GeminiGenerationProvider(
        api_key=api_key,
        model_name=settings.gemini_generation_model,
        timeout_seconds=settings.gemini_generation_timeout_seconds,
        max_output_tokens=settings.gemini_generation_max_output_tokens,
        temperature=settings.gemini_generation_temperature,
    )
