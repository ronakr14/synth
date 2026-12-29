"""OpenAI-compatible LLM client with retries, usage accounting and per-attempt logging."""
from __future__ import annotations

import logging
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TypeVar

import openai
from dotenv import find_dotenv, load_dotenv

log = logging.getLogger("synth.llm")

T = TypeVar("T")

DEFAULT_TIMEOUT_S = 180.0
DEFAULT_MAX_ATTEMPTS = 3
BACKOFF_BASE_S = 2.0


class LLMError(RuntimeError):
    """Raised when the LLM call ultimately fails."""


class LLMTruncatedError(LLMError):
    """Raised when the response was cut off by the output-token limit (finish_reason=length)."""


class LLMConfigError(Exception):
    """Raised when the LLM client cannot be created. Deliberately not an LLMError: retry/skip handlers must not catch it."""


@dataclass(frozen=True)
class LLMConfig:
    """Immutable connection settings for the LLM proxy.

    Attributes:
        base_url: OpenAI-compatible endpoint of the proxy.
        api_key: API key sent to the proxy.
        model: Model name to request.
        timeout_s: Per-request timeout in seconds.
        max_attempts: Total attempts per request (first try plus retries).
    """

    base_url: str
    api_key: str
    model: str
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_attempts: int = DEFAULT_MAX_ATTEMPTS

    @classmethod
    def from_env(cls) -> "LLMConfig":
        """Build a config from ``.env`` (found from the cwd upward) and the environment.

        Existing environment variables win over ``.env`` values. Requires
        ``FREELLM_BASE_URL``, ``FREELLM_API_KEY`` and ``FREELLM_MODEL``; optional
        ``LLM_TIMEOUT_S`` and ``LLM_MAX_ATTEMPTS`` override the defaults.

        Returns:
            The populated ``LLMConfig``.

        Raises:
            LLMError: If any required setting is missing or blank.
        """
        dotenv_path = find_dotenv(usecwd=True)
        if dotenv_path:
            load_dotenv(dotenv_path, override=False)
            log.info("Loaded environment from %s", Path(dotenv_path).resolve())
        else:
            log.warning("No .env file found; using process environment only")

        needed = ("FREELLM_BASE_URL", "FREELLM_API_KEY", "FREELLM_MODEL")
        missing = [k for k in needed if not os.getenv(k, "").strip()]
        if missing:
            raise LLMError(f"Missing LLM settings in .env / environment: {', '.join(missing)}")

        cfg = cls(
            base_url=os.environ["FREELLM_BASE_URL"].strip(),
            api_key=os.environ["FREELLM_API_KEY"].strip(),
            model=os.environ["FREELLM_MODEL"].strip(),
            timeout_s=float(os.getenv("LLM_TIMEOUT_S", DEFAULT_TIMEOUT_S)),
            max_attempts=int(os.getenv("LLM_MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS)),
        )
        log.info(
            "LLM config: provider=%s base_url=%s model=%s timeout=%ss max_attempts=%s",
            os.getenv("LLM_PROVIDER", "n/a"), cfg.base_url, cfg.model, cfg.timeout_s, cfg.max_attempts,
        )
        return cfg


def _is_retryable(exc: Exception) -> bool:
    """Return True if the API error is transient (connection/timeout, rate limit, 408/409/5xx)."""
    if isinstance(exc, (openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError)):
        return True  # APITimeoutError is a subclass of APIConnectionError
    if isinstance(exc, openai.APIStatusError):
        return exc.status_code in (408, 409) or exc.status_code >= 500
    return False


class LLMClient:
    """Chat-completion client with retries, per-attempt logging and usage accounting.

    Attributes:
        config: The ``LLMConfig`` in use.
        requests: Number of ``complete`` calls made.
        attempts: Total API attempts across all requests (including retries).
        prompt_tokens: Cumulative prompt tokens reported by the server.
        completion_tokens: Cumulative completion tokens reported by the server.
        total_tokens: Cumulative total tokens reported by the server.
        elapsed_s: Cumulative seconds spent waiting on the API (excludes backoff sleeps).
    """

    def __init__(self, config: LLMConfig) -> None:
        """Create the underlying OpenAI client and zero the usage counters.

        Args:
            config: Connection settings (see ``LLMConfig.from_env``).
        """
        self.config = config
        # SDK-level retries disabled: we retry ourselves so every attempt is logged.
        self._client = openai.OpenAI(
            base_url=config.base_url, api_key=config.api_key, timeout=config.timeout_s, max_retries=0
        )
        self.requests = 0
        self.attempts = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.elapsed_s = 0.0

    def complete(self, system: str, prompt: str, parse: Callable[[str], T]) -> T:
        """Send the request and return parse(response_text).

        `parse` must raise ValueError for unusable output; that, plus transient API
        errors, triggers a retry (up to config.max_attempts attempts in total).
        Retries wait BACKOFF_BASE_S ** attempt seconds.

        Args:
            system: System prompt.
            prompt: User prompt.
            parse: Converts the response text into the desired result; raises
                ValueError if the text is unusable.

        Returns:
            The value returned by ``parse`` for the first acceptable response.

        Raises:
            LLMError: On a non-retryable API error, a truncated response
                (finish_reason=length), or when all attempts are exhausted.
        """
        cfg = self.config
        req_id = uuid.uuid4().hex[:8]
        self.requests += 1
        log.info(
            "[%s] LLM request: model=%s system_chars=%d prompt_chars=%d max_attempts=%d",
            req_id, cfg.model, len(system), len(prompt), cfg.max_attempts,
        )
        log.debug("[%s] SYSTEM:\n%s", req_id, system)
        log.debug("[%s] PROMPT:\n%s", req_id, prompt)

        request_start = time.perf_counter()
        last_error = "unknown error"
        for attempt in range(1, cfg.max_attempts + 1):
            self.attempts += 1
            t0 = time.perf_counter()
            log.info("[%s] attempt %d/%d: sending", req_id, attempt, cfg.max_attempts)
            try:
                resp = self._client.chat.completions.create(
                    model=cfg.model,
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                )
            except Exception as exc:  # noqa: BLE001 - classified below
                elapsed = time.perf_counter() - t0
                self.elapsed_s += elapsed
                last_error = f"{type(exc).__name__}: {exc}"
                if not _is_retryable(exc):
                    log.error("[%s] attempt %d failed in %.2fs (not retryable): %s", req_id, attempt, elapsed, last_error)
                    raise LLMError(last_error) from exc
                log.warning("[%s] attempt %d failed in %.2fs (retryable): %s", req_id, attempt, elapsed, last_error)
            else:
                elapsed = time.perf_counter() - t0
                self.elapsed_s += elapsed
                usage = resp.usage
                p_tok = getattr(usage, "prompt_tokens", None) or 0
                c_tok = getattr(usage, "completion_tokens", None) or 0
                t_tok = getattr(usage, "total_tokens", None) or (p_tok + c_tok)
                self.prompt_tokens += p_tok
                self.completion_tokens += c_tok
                self.total_tokens += t_tok
                choice = resp.choices[0]
                content = choice.message.content or ""
                log.info(
                    "[%s] attempt %d response: %.2fs finish_reason=%s tokens in=%s out=%s total=%s%s",
                    req_id, attempt, elapsed, choice.finish_reason,
                    p_tok, c_tok, t_tok, "" if usage else " (usage not reported by server)",
                )
                log.debug("[%s] RESPONSE:\n%s", req_id, content)
                if choice.finish_reason == "length":
                    last_error = "response truncated (finish_reason=length)"
                    log.error("[%s] %s", req_id, last_error)
                    raise LLMTruncatedError(last_error)
                try:
                    result = parse(content)
                except ValueError as exc:
                    last_error = f"invalid response: {exc}"
                    log.warning("[%s] attempt %d: %s", req_id, attempt, last_error)
                else:
                    log.info(
                        "[%s] LLM request OK: attempts=%d total_time=%.2fs",
                        req_id, attempt, time.perf_counter() - request_start,
                    )
                    return result

            if attempt < cfg.max_attempts:
                delay = BACKOFF_BASE_S ** attempt
                log.info("[%s] retrying in %.1fs", req_id, delay)
                time.sleep(delay)

        log.error(
            "[%s] LLM request FAILED after %d attempts, total_time=%.2fs: %s",
            req_id, cfg.max_attempts, time.perf_counter() - request_start, last_error,
        )
        raise LLMError(f"LLM failed after {cfg.max_attempts} attempts: {last_error}")

    def log_summary(self) -> None:
        """Log cumulative requests, attempts, token usage and time spent in the LLM."""
        log.info(
            "LLM usage summary: requests=%d attempts=%d tokens in=%d out=%d total=%d time_in_llm=%.2fs",
            self.requests, self.attempts, self.prompt_tokens, self.completion_tokens,
            self.total_tokens, self.elapsed_s,
        )


class LazyLLM:
    """Creates the LLM client on first use, so runs that never need the LLM need no LLM settings."""

    def __init__(self) -> None:
        self._llm: LLMClient | None = None

    def get(self) -> LLMClient:
        """Return the client, creating it on first call; raises LLMConfigError on bad configuration."""
        if self._llm is None:
            try:
                self._llm = LLMClient(LLMConfig.from_env())
            except (LLMError, ValueError) as exc:
                raise LLMConfigError(f"LLM configuration problem: {exc}") from exc
        return self._llm

    def log_summary(self) -> None:
        """Log the usage summary if a client was created."""
        if self._llm is not None:
            self._llm.log_summary()
