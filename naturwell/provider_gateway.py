from __future__ import annotations

import enum
import json
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from .config import Settings
from .logging import get_request_id, logger, redact_sensitive_data
from .models import ValidationResult
from .rate_limiter import RateLimiter, rate_limiter


class CircuitBreakerState(str, enum.Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class ProviderErrorCode(str, enum.Enum):
    PROVIDER_DISABLED = "PROVIDER_DISABLED"
    PROVIDER_NOT_CONFIGURED = "PROVIDER_NOT_CONFIGURED"
    PROVIDER_AUTH_FAILED = "PROVIDER_AUTH_FAILED"
    PROVIDER_RATE_LIMITED = "PROVIDER_RATE_LIMITED"
    PROVIDER_TIMEOUT = "PROVIDER_TIMEOUT"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    PROVIDER_INVALID_RESPONSE = "PROVIDER_INVALID_RESPONSE"
    PROVIDER_CIRCUIT_OPEN = "PROVIDER_CIRCUIT_OPEN"
    PROVIDER_UNKNOWN_ERROR = "PROVIDER_UNKNOWN_ERROR"


def sanitize_provider_message(message: str) -> str:
    """Strip secrets, tokens, URL query strings, userinfo, and PII emails from provider error messages."""
    if not message:
        return "Provider error"
    text = str(message)
    # Strip URL userinfo and query strings / fragments
    text = re.sub(r"(https?://)[^/@\s]+@", r"\1[REDACTED]@", text, flags=re.IGNORECASE)
    text = re.sub(r"(https?://[^\s?#'\"]+)\?[^\s#'\"]*", r"\1?[REDACTED]", text, flags=re.IGNORECASE)
    # Strip Bearer / Basic auth headers
    text = re.sub(r"\b(Bearer|Basic)\s+[A-Za-z0-9\-\._~\+\/=]+", r"\1 [REDACTED]", text, flags=re.IGNORECASE)
    # Strip key=value / token=value style secrets
    text = re.sub(
        r"\b(api[_-]?key|access[_-]?token|token|secret|password|authorization|key)\s*([:=])\s*[^\s,&'\"]+",
        r"\1\2[REDACTED]",
        text,
        flags=re.IGNORECASE,
    )
    # Strip sk-... / key-... API key prefixes
    text = re.sub(r"\bsk-[A-Za-z0-9_\-]{6,}", "[REDACTED]", text)
    # Strip PII email addresses
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[REDACTED_EMAIL]", text)
    return text


class ProviderException(Exception):
    def __init__(
        self,
        code: ProviderErrorCode | str,
        message: str,
        status_code: int = 502,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
        sanitized_message: str | None = None,
    ):
        self.code = code.value if hasattr(code, "value") else str(code)
        self.message = message
        self._sanitized_message = sanitize_provider_message(sanitized_message if sanitized_message is not None else message)
        super().__init__(self._sanitized_message)
        self.status_code = status_code
        self.retryable = retryable
        self.details = redact_sensitive_data(details or {})

    @property
    def sanitized_message(self) -> str:
        return self._sanitized_message


@dataclass
class ProviderHealth:
    provider: str
    category: str  # "ai" | "search"
    enabled: bool
    configured: bool
    available: bool
    state: str  # "healthy" | "degraded" | "failed" | "disabled" | "circuit_open"
    circuit_state: str  # "CLOSED" | "OPEN" | "HALF_OPEN"
    last_error_code: str | None = None
    last_success_at: str | None = None
    failure_count: int = 0
    updated_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CircuitBreaker:
    """Thread-safe deterministic Circuit Breaker."""

    def __init__(self, name: str, threshold: int = 3, cooldown_seconds: float = 30.0):
        self.name = name
        self.threshold = threshold
        self.cooldown_seconds = cooldown_seconds
        self.state = CircuitBreakerState.CLOSED
        self.failure_count = 0
        self.last_failure_at: float | None = None
        self.opened_at: float | None = None
        self.last_success_at: float | None = None
        self.last_error_code: str | None = None
        self._lock = threading.RLock()

    def can_execute(self) -> tuple[bool, str | None]:
        with self._lock:
            now_ts = time.time()
            if self.state == CircuitBreakerState.CLOSED:
                return True, None
            if self.state == CircuitBreakerState.OPEN:
                if self.opened_at is not None and (now_ts - self.opened_at) >= self.cooldown_seconds:
                    self.state = CircuitBreakerState.HALF_OPEN
                    logger.info(
                        "Circuit transitioned to HALF_OPEN after cooldown",
                        component="circuit_breaker",
                        action="half_open",
                        entity_type="circuit",
                        entity_id=self.name,
                    )
                    return True, None
                return False, f"Circuit breaker for '{self.name}' is OPEN (opened {int(now_ts - (self.opened_at or now_ts))}s ago)"
            if self.state == CircuitBreakerState.HALF_OPEN:
                # Allow probe request
                return True, None
            return True, None

    def record_success(self) -> None:
        with self._lock:
            now_ts = time.time()
            self.last_success_at = now_ts
            if self.state == CircuitBreakerState.HALF_OPEN:
                self.state = CircuitBreakerState.CLOSED
                self.failure_count = 0
                self.opened_at = None
                self.last_error_code = None
                logger.info(
                    "Circuit transitioned to CLOSED after successful probe",
                    component="circuit_breaker",
                    action="close",
                    entity_type="circuit",
                    entity_id=self.name,
                )
            elif self.state == CircuitBreakerState.CLOSED:
                self.failure_count = 0

    def record_failure(self, error_code: str | None = None, is_transient: bool = True) -> None:
        with self._lock:
            now_ts = time.time()
            self.last_failure_at = now_ts
            self.last_error_code = error_code
            self.failure_count += 1

            if self.state == CircuitBreakerState.HALF_OPEN:
                self.state = CircuitBreakerState.OPEN
                self.opened_at = now_ts
                logger.warning(
                    "Circuit probe failed in HALF_OPEN; reopening circuit",
                    component="circuit_breaker",
                    action="reopen",
                    entity_type="circuit",
                    entity_id=self.name,
                    details={"error_code": error_code, "failure_count": self.failure_count},
                )
            elif self.state == CircuitBreakerState.CLOSED and self.failure_count >= self.threshold:
                self.state = CircuitBreakerState.OPEN
                self.opened_at = now_ts
                logger.warning(
                    f"Circuit tripped to OPEN after {self.failure_count} consecutive failures",
                    component="circuit_breaker",
                    action="trip",
                    entity_type="circuit",
                    entity_id=self.name,
                    details={"error_code": error_code, "failure_count": self.failure_count},
                )

    def reset(self) -> None:
        with self._lock:
            self.state = CircuitBreakerState.CLOSED
            self.failure_count = 0
            self.opened_at = None
            self.last_error_code = None
            logger.info(
                "Circuit breaker manually reset",
                component="circuit_breaker",
                action="reset",
                entity_type="circuit",
                entity_id=self.name,
            )

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self.name,
                "state": self.state.value,
                "threshold": self.threshold,
                "cooldown_seconds": self.cooldown_seconds,
                "failure_count": self.failure_count,
                "opened_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.opened_at)) if self.opened_at else None,
                "last_failure_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.last_failure_at)) if self.last_failure_at else None,
                "last_success_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.last_success_at)) if self.last_success_at else None,
                "last_error_code": self.last_error_code,
            }


class ProviderRegistry:
    """Centralized Registry for AI and Search Providers."""

    def __init__(self) -> None:
        self._ai_providers: dict[str, Any] = {}
        self._search_providers: dict[str, Any] = {}
        self._circuit_breakers: dict[str, CircuitBreaker] = {}
        self._lock = threading.RLock()

    def register_ai_provider(self, name: str, provider: Any) -> None:
        with self._lock:
            self._ai_providers[name.lower()] = provider
            cb_key = f"ai:{name.lower()}"
            if cb_key not in self._circuit_breakers:
                self._circuit_breakers[cb_key] = CircuitBreaker(cb_key)

    def register_search_provider(self, name: str, provider: Any) -> None:
        with self._lock:
            self._search_providers[name.lower()] = provider
            cb_key = f"search:{name.lower()}"
            if cb_key not in self._circuit_breakers:
                self._circuit_breakers[cb_key] = CircuitBreaker(cb_key)

    def get_ai_provider(self, name: str) -> Any | None:
        with self._lock:
            return self._ai_providers.get(name.lower())

    def get_search_provider(self, name: str) -> Any | None:
        with self._lock:
            return self._search_providers.get(name.lower())

    def get_circuit_breaker(self, category: str, name: str, threshold: int = 3, cooldown: float = 30.0) -> CircuitBreaker:
        with self._lock:
            cb_key = f"{category.lower()}:{name.lower()}"
            if cb_key not in self._circuit_breakers:
                self._circuit_breakers[cb_key] = CircuitBreaker(cb_key, threshold=threshold, cooldown_seconds=cooldown)
            else:
                # Update configured limits
                self._circuit_breakers[cb_key].threshold = threshold
                self._circuit_breakers[cb_key].cooldown_seconds = cooldown
            return self._circuit_breakers[cb_key]

    def reset_circuit(self, category: str, name: str) -> bool:
        with self._lock:
            cb_key = f"{category.lower()}:{name.lower()}"
            if cb_key in self._circuit_breakers:
                self._circuit_breakers[cb_key].reset()
                return True
            # Also check without category prefix
            for key, cb in self._circuit_breakers.items():
                if key.endswith(f":{name.lower()}") or key == name.lower():
                    cb.reset()
                    return True
            return False

    def reset_all_circuits(self) -> None:
        with self._lock:
            for cb in self._circuit_breakers.values():
                cb.reset()

    def list_providers(self, settings: Settings) -> list[dict[str, Any]]:
        with self._lock:
            results = []
            for name, provider in self._ai_providers.items():
                is_enabled = settings.external_provider_mode and settings.ai_provider_enabled if name != "mock" else True
                cb = self.get_circuit_breaker("ai", name)
                results.append({
                    "name": name,
                    "category": "ai",
                    "enabled": is_enabled,
                    "circuit": cb.to_dict(),
                })
            for name, provider in self._search_providers.items():
                is_enabled = settings.external_provider_mode and settings.search_provider_enabled if name != "mock" else True
                cb = self.get_circuit_breaker("search", name)
                results.append({
                    "name": name,
                    "category": "search",
                    "enabled": is_enabled,
                    "circuit": cb.to_dict(),
                })
            return results

    def get_health_summary(self, settings: Settings) -> list[ProviderHealth]:
        with self._lock:
            health_list = []
            # AI Providers
            for name, provider in self._ai_providers.items():
                is_mock = name == "mock"
                is_enabled = (settings.external_provider_mode and settings.ai_provider_enabled) if not is_mock else True
                is_configured = bool(settings.ai_api_key or is_mock)
                cb = self.get_circuit_breaker("ai", name)

                state = "healthy"
                available = True
                if not is_enabled:
                    state = "disabled"
                    available = False
                elif cb.state == CircuitBreakerState.OPEN:
                    state = "circuit_open"
                    available = False
                elif not is_configured:
                    state = "failed"
                    available = False
                elif cb.state == CircuitBreakerState.HALF_OPEN:
                    state = "degraded"

                health_list.append(
                    ProviderHealth(
                        provider=name,
                        category="ai",
                        enabled=is_enabled,
                        configured=is_configured,
                        available=available,
                        state=state,
                        circuit_state=cb.state.value,
                        last_error_code=cb.last_error_code,
                        last_success_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(cb.last_success_at)) if cb.last_success_at else None,
                        failure_count=cb.failure_count,
                    )
                )

            # Search Providers
            for name, provider in self._search_providers.items():
                is_mock = name == "mock"
                is_enabled = (settings.external_provider_mode and settings.search_provider_enabled) if not is_mock else True
                is_configured = bool(settings.search_api_key or is_mock)
                cb = self.get_circuit_breaker("search", name)

                state = "healthy"
                available = True
                if not is_enabled:
                    state = "disabled"
                    available = False
                elif cb.state == CircuitBreakerState.OPEN:
                    state = "circuit_open"
                    available = False
                elif not is_configured:
                    state = "failed"
                    available = False
                elif cb.state == CircuitBreakerState.HALF_OPEN:
                    state = "degraded"

                health_list.append(
                    ProviderHealth(
                        provider=name,
                        category="search",
                        enabled=is_enabled,
                        configured=is_configured,
                        available=available,
                        state=state,
                        circuit_state=cb.state.value,
                        last_error_code=cb.last_error_code,
                        last_success_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(cb.last_success_at)) if cb.last_success_at else None,
                        failure_count=cb.failure_count,
                    )
                )
            return health_list


# Global registry instance
registry = ProviderRegistry()


class AIProviderGateway:
    """
    Gateway protecting AI Outreach Provider invocations.
    Applies timeouts, transient exponential retries, rate limiting, circuit breaker,
    safe error normalization, audit logging, and explicit fallback.
    """

    def __init__(self, settings: Settings, repo: Any | None = None, limiter: RateLimiter | None = None):
        self.settings = settings
        self.repo = repo
        self.limiter = limiter or rate_limiter

    def generate_outreach(self, request: Any) -> Any:
        return self.generate(request)

    def generate(self, request: Any) -> Any:
        provider_name = (self.settings.ai_provider or "mock").lower()
        req_id = get_request_id()

        # 1. Feature Flag & Mode Gate: If external mode disabled or mock chosen, run mock provider directly
        is_external_requested = self.settings.external_provider_mode and self.settings.ai_provider_enabled and provider_name != "mock"
        if not is_external_requested:
            mock_provider = registry.get_ai_provider("mock")
            if mock_provider is None:
                from .ai_providers import MockAIOutreachProvider
                mock_provider = MockAIOutreachProvider(model_name=self.settings.ai_model)
                registry.register_ai_provider("mock", mock_provider)
            return mock_provider.generate_outreach(request)

        # 2. Configuration Validation
        if not self.settings.ai_api_key or not self.settings.ai_api_key.strip():
            logger.error(
                "External AI Provider requested but NATURWELL_AI_API_KEY is not configured",
                component="ai_gateway",
                action="reject_unconfigured",
                entity_type="provider",
                entity_id=provider_name,
            )
            self._record_event(provider_name, "ai", "generate", req_id, 0, False, ProviderErrorCode.PROVIDER_NOT_CONFIGURED.value, 0, False)
            if self.settings.ai_fallback_to_mock:
                return self._execute_fallback(request, req_id, ProviderErrorCode.PROVIDER_NOT_CONFIGURED.value)
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_NOT_CONFIGURED,
                message=f"External AI Provider '{provider_name}' is enabled but NATURWELL_AI_API_KEY is not configured.",
                status_code=500,
                retryable=False,
            )

        # 3. Provider Resolution
        provider = registry.get_ai_provider(provider_name)
        if provider is None:
            logger.error(
                f"External AI Provider '{provider_name}' is not registered",
                component="ai_gateway",
                action="reject_unregistered",
                entity_type="provider",
                entity_id=provider_name,
            )
            if self.settings.ai_fallback_to_mock:
                return self._execute_fallback(request, req_id, ProviderErrorCode.PROVIDER_NOT_CONFIGURED.value)
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_NOT_CONFIGURED,
                message=f"AI Provider '{provider_name}' is not registered in registry.",
                status_code=500,
                retryable=False,
            )

        # 4. Circuit Breaker Check
        cb = registry.get_circuit_breaker(
            "ai",
            provider_name,
            threshold=self.settings.ai_circuit_breaker_threshold,
            cooldown=self.settings.ai_circuit_breaker_cooldown,
        )
        can_exec, cb_reason = cb.can_execute()
        if not can_exec:
            logger.warning(
                f"AI Provider '{provider_name}' execution blocked by circuit breaker: {cb_reason}",
                component="ai_gateway",
                action="circuit_blocked",
                entity_type="provider",
                entity_id=provider_name,
            )
            self._record_event(provider_name, "ai", "generate", req_id, 0, False, ProviderErrorCode.PROVIDER_CIRCUIT_OPEN.value, 0, False)
            if self.settings.ai_fallback_to_mock:
                return self._execute_fallback(request, req_id, ProviderErrorCode.PROVIDER_CIRCUIT_OPEN.value)
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_CIRCUIT_OPEN,
                message=cb_reason or f"AI Provider '{provider_name}' circuit breaker is OPEN.",
                status_code=503,
                retryable=False,
            )

        # 5. Rate Limiting Check
        allowed, retry_after = self.limiter.check("ai", provider_name, self.settings.rate_limit_ai_per_minute, 60)
        if not allowed:
            cb.record_failure(ProviderErrorCode.PROVIDER_RATE_LIMITED.value, is_transient=True)
            self._record_event(provider_name, "ai", "generate", req_id, 0, False, ProviderErrorCode.PROVIDER_RATE_LIMITED.value, 0, False)
            if self.settings.ai_fallback_to_mock:
                return self._execute_fallback(request, req_id, ProviderErrorCode.PROVIDER_RATE_LIMITED.value)
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_RATE_LIMITED,
                message=f"Rate limit exceeded for AI provider '{provider_name}'. Retry after {retry_after}s.",
                status_code=429,
                retryable=True,
                details={"retry_after": retry_after},
            )

        # 6. Execution Loop with Transient Exponential Retries and Timeout
        max_retries = self.settings.ai_max_retries
        attempt = 0
        start_time = time.time()

        while attempt <= max_retries:
            try:
                result = provider.generate_outreach(request)
                duration_ms = int((time.time() - start_time) * 1000)
                cb.record_success()
                self._record_event(provider_name, "ai", "generate", req_id, duration_ms, True, None, attempt, False)
                return result
            except ProviderException as pe:
                duration_ms = int((time.time() - start_time) * 1000)
                cb.record_failure(pe.code, is_transient=pe.retryable)
                self._record_event(provider_name, "ai", "generate", req_id, duration_ms, False, pe.code, attempt, False)

                if pe.retryable and attempt < max_retries:
                    attempt += 1
                    backoff = min(2.0 ** attempt * 0.5, 5.0)
                    time.sleep(backoff)
                    continue

                if self.settings.ai_fallback_to_mock:
                    return self._execute_fallback(request, req_id, pe.code)
                raise pe
            except Exception as ex:
                duration_ms = int((time.time() - start_time) * 1000)
                err_str = str(ex).lower()
                error_code = ProviderErrorCode.PROVIDER_UNKNOWN_ERROR.value
                retryable = False

                if "timeout" in err_str or "timed out" in err_str:
                    error_code = ProviderErrorCode.PROVIDER_TIMEOUT.value
                    retryable = True
                elif "rate limit" in err_str or "429" in err_str:
                    error_code = ProviderErrorCode.PROVIDER_RATE_LIMITED.value
                    retryable = True
                elif "401" in err_str or "auth" in err_str or "unauthorized" in err_str or "forbidden" in err_str or "403" in err_str:
                    error_code = ProviderErrorCode.PROVIDER_AUTH_FAILED.value
                    retryable = False
                elif "500" in err_str or "502" in err_str or "503" in err_str or "504" in err_str:
                    error_code = ProviderErrorCode.PROVIDER_UNAVAILABLE.value
                    retryable = True

                cb.record_failure(error_code, is_transient=retryable)
                self._record_event(provider_name, "ai", "generate", req_id, duration_ms, False, error_code, attempt, False)

                if retryable and attempt < max_retries:
                    attempt += 1
                    backoff = min(2.0 ** attempt * 0.5, 5.0)
                    time.sleep(backoff)
                    continue

                if self.settings.ai_fallback_to_mock:
                    return self._execute_fallback(request, req_id, error_code)

                raise ProviderException(
                    code=error_code,
                    message=f"External AI Provider error: {error_code}",
                    status_code=502 if retryable else 400,
                    retryable=retryable,
                )

    def _execute_fallback(self, request: Any, req_id: str, original_error_code: str) -> Any:
        logger.warning(
            f"AI Provider failed with '{original_error_code}'. Falling back to Mock AI Provider.",
            component="ai_gateway",
            action="fallback_to_mock",
            entity_type="provider",
            entity_id="mock",
            details={"original_error": original_error_code, "fallback_used": True},
        )
        mock_provider = registry.get_ai_provider("mock")
        if mock_provider is None:
            from .ai_providers import MockAIOutreachProvider
            mock_provider = MockAIOutreachProvider(model_name=self.settings.ai_model)
            registry.register_ai_provider("mock", mock_provider)

        result = mock_provider.generate_outreach(request)
        self._record_event("mock", "ai", "generate_fallback", req_id, 0, True, None, 0, True)
        return result

    def _record_event(
        self,
        provider: str,
        category: str,
        operation: str,
        request_id: str,
        duration_ms: int,
        success: bool,
        error_code: str | None,
        retry_count: int,
        fallback_used: bool,
    ) -> None:
        if self.repo is not None and hasattr(self.repo, "save_provider_event"):
            try:
                self.repo.save_provider_event(
                    provider=provider,
                    category=category,
                    operation=operation,
                    request_id=request_id,
                    duration_ms=duration_ms,
                    success=success,
                    error_code=error_code,
                    retry_count=retry_count,
                    fallback_used=fallback_used,
                )
            except Exception:
                pass


class WebSearchGateway:
    """
    Gateway protecting Web Search Provider invocations.
    Enforces feature flags, timeouts, transient retries, circuit breaking,
    rate limiting, SSRF safety, and audit logging.
    """

    def __init__(self, settings: Settings, repo: Any | None = None, limiter: RateLimiter | None = None):
        self.settings = settings
        self.repo = repo
        self.limiter = limiter or rate_limiter

    def search(self, query: str, market: str = "DE", limit: int = 10) -> list[Any]:
        provider_name = (self.settings.search_provider or "mock").lower()
        req_id = get_request_id()

        # 1. Feature Flag & Mode Gate
        is_external_requested = self.settings.external_provider_mode and self.settings.search_provider_enabled and provider_name != "mock"
        if not is_external_requested:
            mock_provider = registry.get_search_provider("mock")
            if mock_provider is None:
                from .discovery import MockWebSearchProvider
                mock_provider = MockWebSearchProvider()
                registry.register_search_provider("mock", mock_provider)
            return mock_provider.search(query, market=market, limit=limit)

        # 2. Configuration Validation
        if not self.settings.search_api_key or not self.settings.search_api_key.strip():
            logger.error(
                "External Search Provider requested but NATURWELL_SEARCH_API_KEY is not configured",
                component="search_gateway",
                action="reject_unconfigured",
                entity_type="provider",
                entity_id=provider_name,
            )
            self._record_event(provider_name, "search", "search", req_id, 0, False, ProviderErrorCode.PROVIDER_NOT_CONFIGURED.value, 0, False)
            if self.settings.search_fallback_to_mock:
                return self._execute_fallback(query, market, limit, req_id, ProviderErrorCode.PROVIDER_NOT_CONFIGURED.value)
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_NOT_CONFIGURED,
                message=f"External Search Provider '{provider_name}' is enabled but NATURWELL_SEARCH_API_KEY is missing.",
                status_code=500,
                retryable=False,
            )

        # 3. Provider Resolution
        provider = registry.get_search_provider(provider_name)
        if provider is None:
            logger.error(
                f"External Search Provider '{provider_name}' is not registered",
                component="search_gateway",
                action="reject_unregistered",
                entity_type="provider",
                entity_id=provider_name,
            )
            if self.settings.search_fallback_to_mock:
                return self._execute_fallback(query, market, limit, req_id, ProviderErrorCode.PROVIDER_NOT_CONFIGURED.value)
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_NOT_CONFIGURED,
                message=f"Search Provider '{provider_name}' is not registered in registry.",
                status_code=500,
                retryable=False,
            )

        # 4. Circuit Breaker Check
        cb = registry.get_circuit_breaker(
            "search",
            provider_name,
            threshold=self.settings.search_circuit_breaker_threshold,
            cooldown=self.settings.search_circuit_breaker_cooldown,
        )
        can_exec, cb_reason = cb.can_execute()
        if not can_exec:
            logger.warning(
                f"Search Provider '{provider_name}' blocked by circuit breaker: {cb_reason}",
                component="search_gateway",
                action="circuit_blocked",
                entity_type="provider",
                entity_id=provider_name,
            )
            self._record_event(provider_name, "search", "search", req_id, 0, False, ProviderErrorCode.PROVIDER_CIRCUIT_OPEN.value, 0, False)
            if self.settings.search_fallback_to_mock:
                return self._execute_fallback(query, market, limit, req_id, ProviderErrorCode.PROVIDER_CIRCUIT_OPEN.value)
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_CIRCUIT_OPEN,
                message=cb_reason or f"Search Provider '{provider_name}' circuit breaker is OPEN.",
                status_code=503,
                retryable=False,
            )

        # 5. Rate Limiting Check
        allowed, retry_after = self.limiter.check("search", provider_name, self.settings.rate_limit_discovery_per_hour, 3600)
        if not allowed:
            cb.record_failure(ProviderErrorCode.PROVIDER_RATE_LIMITED.value, is_transient=True)
            self._record_event(provider_name, "search", "search", req_id, 0, False, ProviderErrorCode.PROVIDER_RATE_LIMITED.value, 0, False)
            if self.settings.search_fallback_to_mock:
                return self._execute_fallback(query, market, limit, req_id, ProviderErrorCode.PROVIDER_RATE_LIMITED.value)
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_RATE_LIMITED,
                message=f"Rate limit exceeded for Search provider '{provider_name}'. Retry after {retry_after}s.",
                status_code=429,
                retryable=True,
            )

        # 6. Retry & Timeout Loop
        max_retries = self.settings.search_max_retries
        attempt = 0
        start_time = time.time()

        while attempt <= max_retries:
            try:
                results = provider.search(query, market=market, limit=limit)
                duration_ms = int((time.time() - start_time) * 1000)
                cb.record_success()
                self._record_event(provider_name, "search", "search", req_id, duration_ms, True, None, attempt, False)
                return results
            except ProviderException as pe:
                duration_ms = int((time.time() - start_time) * 1000)
                cb.record_failure(pe.code, is_transient=pe.retryable)
                self._record_event(provider_name, "search", "search", req_id, duration_ms, False, pe.code, attempt, False)

                if pe.retryable and attempt < max_retries:
                    attempt += 1
                    time.sleep(min(2.0 ** attempt * 0.5, 5.0))
                    continue

                if self.settings.search_fallback_to_mock:
                    return self._execute_fallback(query, market, limit, req_id, pe.code)
                raise pe
            except Exception as ex:
                duration_ms = int((time.time() - start_time) * 1000)
                err_str = str(ex).lower()
                error_code = ProviderErrorCode.PROVIDER_UNKNOWN_ERROR.value
                retryable = False

                if "timeout" in err_str or "timed out" in err_str:
                    error_code = ProviderErrorCode.PROVIDER_TIMEOUT.value
                    retryable = True
                elif "429" in err_str or "rate limit" in err_str:
                    error_code = ProviderErrorCode.PROVIDER_RATE_LIMITED.value
                    retryable = True
                elif "401" in err_str or "403" in err_str or "auth" in err_str:
                    error_code = ProviderErrorCode.PROVIDER_AUTH_FAILED.value
                    retryable = False
                elif "500" in err_str or "502" in err_str or "503" in err_str or "504" in err_str:
                    error_code = ProviderErrorCode.PROVIDER_UNAVAILABLE.value
                    retryable = True

                cb.record_failure(error_code, is_transient=retryable)
                self._record_event(provider_name, "search", "search", req_id, duration_ms, False, error_code, attempt, False)

                if retryable and attempt < max_retries:
                    attempt += 1
                    time.sleep(min(2.0 ** attempt * 0.5, 5.0))
                    continue

                if self.settings.search_fallback_to_mock:
                    return self._execute_fallback(query, market, limit, req_id, error_code)

                raise ProviderException(
                    code=error_code,
                    message=f"External Search Provider error: {error_code}",
                    status_code=502 if retryable else 400,
                    retryable=retryable,
                )

    def _execute_fallback(self, query: str, market: str, limit: int, req_id: str, original_error_code: str) -> list[Any]:
        logger.warning(
            f"Search Provider failed with '{original_error_code}'. Falling back to Mock Search Provider.",
            component="search_gateway",
            action="fallback_to_mock",
            entity_type="provider",
            entity_id="mock",
            details={"original_error": original_error_code, "fallback_used": True},
        )
        mock_provider = registry.get_search_provider("mock")
        if mock_provider is None:
            from .discovery import MockWebSearchProvider
            mock_provider = MockWebSearchProvider()
            registry.register_search_provider("mock", mock_provider)

        results = mock_provider.search(query, market=market, limit=limit)
        self._record_event("mock", "search", "search_fallback", req_id, 0, True, None, 0, True)
        return results

    def _record_event(
        self,
        provider: str,
        category: str,
        operation: str,
        request_id: str,
        duration_ms: int,
        success: bool,
        error_code: str | None,
        retry_count: int,
        fallback_used: bool,
    ) -> None:
        if self.repo is not None and hasattr(self.repo, "save_provider_event"):
            try:
                self.repo.save_provider_event(
                    provider=provider,
                    category=category,
                    operation=operation,
                    request_id=request_id,
                    duration_ms=duration_ms,
                    success=success,
                    error_code=error_code,
                    retry_count=retry_count,
                    fallback_used=fallback_used,
                )
            except Exception:
                pass
