"""Control de tasa y backoff para los motores de extraccion multimodal.

Cada proveedor tiene un limite distinto:

- Kimi (Moonshot): los tiers bajos permiten ~3 RPM. Hay que espaciar las
  solicitudes para no recibir 429 ("solicitudes demasiado frecuentes").
- Gemini: plan gratuito ~15 RPM. Se espacia de forma conservadora.
- DeepSeek: el limite es por concurrencia (2500 peticiones simultaneas para
  ``deepseek-flash``), no por RPM. Como el procesamiento es secuencial, no
  necesita pacing; ``GASTOSIA_DEEPSEEK_RPM=0`` lo deja deshabilitado.

El espaciamiento es configurable por variable de entorno (RPM) y todas las
esperas se pueden reportar al panel de actividad. Ademas de espaciar, se
reintenta con backoff exponencial + jitter cuando el servidor responde 429/5xx.
"""

import asyncio
import os
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime


async def _default_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


# Status HTTP que conviene reintentar (limite de tasa o sobrecarga transitoria).
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

_RETRYABLE_HINTS = (
    "rate limit",
    "too many requests",
    "concurrency",
    "resource_exhausted",
    "quota",
)

_RETRY_AFTER_BODY_RE = re.compile(r'"retry_?after"\s*:\s*"?([0-9]+(?:\.[0-9]+)?)', re.IGNORECASE)
_RETRY_DELAY_BODY_RE = re.compile(
    r'"retryDelay"\s*:\s*"?([0-9]+(?:\.[0-9]+)?)\s*s?"', re.IGNORECASE
)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return default


def max_retries() -> int:
    """Intentos maximos por proveedor ante 429/5xx (minimo 1)."""
    return max(1, _env_int("GASTOSIA_EXTRACTION_MAX_RETRIES", 8))


def backoff_base() -> float:
    return _env_float("GASTOSIA_EXTRACTION_BACKOFF_BASE_S", 2.0)


def max_backoff() -> float:
    return _env_float("GASTOSIA_EXTRACTION_MAX_BACKOFF_S", 90.0)


def backoff_seconds(attempt: int) -> float:
    """Backoff exponencial con jitter: base*2^(attempt-1), tope configurable."""
    base = backoff_base()
    cap = max_backoff()
    delay = min(cap, base * (2.0 ** max(0, attempt - 1)))
    jitter = random.uniform(0.0, min(1.0, base)) if base > 0 else 0.0
    return delay + jitter


def parse_retry_after(headers: Mapping[str, str], body_text: str = "") -> float | None:
    """Extrae los segundos que pide esperar el servidor, si los informa."""
    raw_header = headers.get("retry-after")
    if raw_header:
        try:
            return max(0.0, float(raw_header.strip()))
        except ValueError:
            try:
                when = parsedate_to_datetime(raw_header)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                return max(0.0, (when - datetime.now(UTC)).total_seconds())
            except (TypeError, ValueError):
                pass

    if body_text:
        match = _RETRY_DELAY_BODY_RE.search(body_text) or _RETRY_AFTER_BODY_RE.search(body_text)
        if match:
            try:
                return max(0.0, float(match.group(1)))
            except ValueError:
                return None
    return None


def is_retryable_status(status_code: int, body_text: str = "") -> bool:
    if status_code in _RETRYABLE_STATUS:
        return True
    lowered = body_text.lower()
    return any(hint in lowered for hint in _RETRYABLE_HINTS)


class MinIntervalLimiter:
    """Garantiza un intervalo minimo entre solicitudes (pacing).

    ``rpm <= 0`` desactiva el intervalo fijo, pero ``penalize`` sigue pudiendo
    imponer una espera puntual (usado por el backoff ante 429).
    """

    def __init__(
        self,
        rpm: int,
        safety: float = 1.1,
        name: str = "",
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.rpm = rpm
        self.safety = safety
        self.name = name
        self.interval = (60.0 / rpm * safety) if rpm > 0 else 0.0
        self._lock = asyncio.Lock()
        self._next_allowed = 0.0
        self._clock = clock or time.monotonic
        self._sleep = sleeper or _default_sleep

    @property
    def enabled(self) -> bool:
        return self.interval > 0.0

    async def acquire(self) -> float:
        """Espera hasta el siguiente slot. Devuelve los segundos esperados."""
        async with self._lock:
            now = self._clock()
            wait = self._next_allowed - now
            if wait > 0:
                await self._sleep(wait)
                now = self._clock()
            self._next_allowed = max(now, self._next_allowed) + self.interval
            return max(0.0, wait)

    def penalize(self, seconds: float) -> None:
        """Adelanta la proxima solicitud (p. ej. por Retry-After del servidor)."""
        if seconds <= 0:
            return
        target = self._clock() + seconds
        if target > self._next_allowed:
            self._next_allowed = target

    def reset(self) -> None:
        self._next_allowed = 0.0


_limiters: dict[str, MinIntervalLimiter] = {}


def _get_limiter(name: str, env_var: str, default_rpm: int) -> MinIntervalLimiter:
    limiter = _limiters.get(name)
    if limiter is None:
        limiter = MinIntervalLimiter(rpm=_env_int(env_var, default_rpm), name=name)
        _limiters[name] = limiter
    return limiter


def kimi_limiter() -> MinIntervalLimiter:
    # 3 RPM es el limite de los tiers bajos de Moonshot.
    return _get_limiter("kimi", "GASTOSIA_KIMI_RPM", 3)


def gemini_limiter() -> MinIntervalLimiter:
    return _get_limiter("gemini", "GASTOSIA_GEMINI_RPM", 15)


def deepseek_limiter() -> MinIntervalLimiter:
    # Sin limite por RPM (solo concurrencia); 0 desactiva el pacing.
    return _get_limiter("deepseek", "GASTOSIA_DEEPSEEK_RPM", 0)


def reset_limiters() -> None:
    """Reinicia los singletons (tests / cambios de configuracion)."""
    _limiters.clear()
