"""Extraccion multimodal — DeepSeek / Gemini multi-key / Kimi (fallback en cadena).

Cada proveedor se espacia segun su limite real (ver ``app.expenses.rate_limit``):
DeepSeek no requiere pacing (limite por concurrencia), Gemini ~15 RPM y Kimi
~3 RPM. Ante 429/5xx se reintenta con backoff exponencial en lugar de fallar.
"""

import base64
import json
import os
import time
from collections.abc import Callable
from typing import Any

from app.expenses.rate_limit import (
    MinIntervalLimiter,
    backoff_seconds,
    deepseek_limiter,
    gemini_limiter,
    is_retryable_status,
    kimi_limiter,
    max_retries,
    parse_retry_after,
)

GEMINI_MODEL = os.environ.get("GASTOSIA_GEMINI_MODEL", "gemini-2.0-flash")

EXTRACTION_TIMEOUT_S = int(os.environ.get("GASTOSIA_EXTRACTION_TIMEOUT", "120"))
GEMINI_TIMEOUT_MS = EXTRACTION_TIMEOUT_S * 1000

KIMI_API_KEY = os.environ.get("GASTOSIA_KIMI_API_KEY", "").strip()
KIMI_MODEL = os.environ.get("GASTOSIA_KIMI_MODEL", "kimi-k2.6")
KIMI_BASE = "https://api.moonshot.ai/v1/chat/completions"

DEEPSEEK_API_KEY = os.environ.get("GASTOSIA_DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_MODEL = os.environ.get("GASTOSIA_DEEPSEEK_MODEL", "deepseek-flash")
DEEPSEEK_BASE = os.environ.get("GASTOSIA_DEEPSEEK_BASE", "https://api.deepseek.com").rstrip("/")
DEEPSEEK_URL = f"{DEEPSEEK_BASE}/chat/completions"

# Orden automatico cuando no se elige motor explicitamente. DeepSeek va primero
# porque no tiene limite por RPM; Gemini y Kimi quedan como respaldo.
AUTO_ENGINE_ORDER = ("deepseek", "gemini", "kimi")

EventCallback = Callable[[str], None] | None


def _collect_gemini_keys() -> list[str]:
    keys: list[str] = []
    for i in range(1, 10):
        key = os.environ.get(f"GASTOSIA_GEMINI_API_KEY_{i}", "").strip()
        if key:
            keys.append(key)
    return keys


GEMINI_API_KEYS = _collect_gemini_keys()

BANK_HINTS = """
Bancos frecuentes y como identificarlos en la imagen:
- NU: fondo oscuro/morado, interfaz minimalista, logo de "nU" o "Nu"
- HEYBANCO: fondo blanco con acentos naranjas/rojos, tipografia moderna, logo circular naranja
- BANORTE: fondo verde, logo con aguila, interfaz tradicional de banca
- BBVA: fondo azul, logo BBVA azul, comprobantes de transferencia con diseno corporativo
- HSBC: fondo rojo, logo hexagonal rojo y blanco
- SANTANDER: fondo rojo, logo con llama, interfaz corporativa
- BANAMEX/CITIBANAMEX: fondo azul marino, logo de Citibanamex
"""

_TICKET_HINT = (
    "concepto breve, maximo una linea. Si el ticket es de tarjeta de "
    "credito con concepto BPK*, usa ese concepto"
)
_BANK_HINT = (
    "nombre del banco EMISOR (el que genero el comprobante), en MAYUSCULAS. "
    "Observa colores, logos y diseno de la interfaz. SIEMPRE intenta identificar "
    "el banco, aunque no este escrito explicitamente"
)

PROMPT_EXTRACCION = f"""Analiza esta imagen de un ticket o comprobante bancario mexicano. \
Observa tanto el texto como los elementos visuales (colores, logos, interfaz) para \
identificar el banco.

{BANK_HINTS}

Devuelve SOLO un JSON sin markdown ni explicaciones:

{{
  "transaction_date": "YYYY-MM-DD",
  "amount": 0.00,
  "ticket_description": "descripcion breve en espanol",
  "bank": "NOMBRE_DEL_BANCO",
  "transaction_type": "Transferencia|Credito"
}}

Reglas IMPORTANTES:
- transaction_date: fecha del ticket en YYYY-MM-DD, inferir del contexto visual si no hay texto
- amount: SOLO numero decimal, sin signo de pesos ni comillas
- ticket_description: {_TICKET_HINT}
- bank: {_BANK_HINT}
- transaction_type: "Transferencia" si es envio de dinero, "Credito" si es deposito/abono
- Si no puedes identificar un campo con certeza, usa null"""


async def _gemini_extract(image_path: str, mime: str, api_key: str) -> dict[str, Any]:
    from google import genai
    from google.genai import types

    await gemini_limiter().acquire()

    with open(image_path, "rb") as f:
        image_data = f.read()

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS),
    )
    response = await client.aio.models.generate_content(
        model=GEMINI_MODEL,
        contents=[  # type: ignore[arg-type]
            PROMPT_EXTRACCION,
            {
                "inline_data": {
                    "mime_type": mime,
                    "data": base64.b64encode(image_data).decode("utf-8"),
                }
            },
        ],
    )
    return {
        "raw_response": response.text or "",
        "engine": "gemini",
        "error_message": None,
    }


async def _openai_vision_extract(
    *,
    provider: str,
    url: str,
    api_key: str,
    model: str,
    image_path: str,
    mime: str,
    limiter: MinIntervalLimiter,
    emit: EventCallback,
) -> dict[str, Any]:
    """Cliente OpenAI-compatible con imagen inline (Kimi y DeepSeek).

    Espacia cada intento con ``limiter`` y reintenta ante 429/5xx con backoff.
    Devuelve siempre un dict (nunca lanza por errores HTTP).
    """
    import httpx

    with open(image_path, "rb") as f:
        encoded = base64.b64encode(f.read()).decode("utf-8")

    data_url = f"data:{mime};base64,{encoded}"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    body = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_url}},
                    {"type": "text", "text": PROMPT_EXTRACCION},
                ],
            }
        ],
        "thinking": {"type": "disabled"},
    }

    attempts = max_retries()
    last_error = f"{provider}: sin respuesta"

    for attempt in range(1, attempts + 1):
        waited = await limiter.acquire()
        if waited > 0 and emit is not None:
            emit(f"{provider}: esperando {waited:.0f}s por limite de cuota")

        try:
            async with httpx.AsyncClient(timeout=EXTRACTION_TIMEOUT_S) as client:
                resp = await client.post(url, headers=headers, json=body)
        except Exception as e:  # noqa: BLE001 - red/timeout: reintentable
            last_error = f"{provider}: {e!s:.120}"
            if emit is not None:
                emit(last_error)
            if attempt < attempts:
                limiter.penalize(backoff_seconds(attempt))
                continue
            break

        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                data = json.loads(resp.text.strip())
            content = data["choices"][0]["message"]["content"]
            return {"raw_response": content, "engine": provider, "error_message": None}

        body_text = resp.text[:300]
        if is_retryable_status(resp.status_code, body_text):
            delay = parse_retry_after(resp.headers, body_text) or backoff_seconds(attempt)
            last_error = f"{provider} error {resp.status_code}: {body_text[:200]}"
            if emit is not None:
                emit(
                    f"{provider}: limite alcanzado (HTTP {resp.status_code}), "
                    f"reintento en {delay:.0f}s"
                )
            if attempt < attempts:
                limiter.penalize(delay)
                continue
            break

        return {
            "raw_response": "",
            "engine": provider,
            "error_message": f"{provider} error {resp.status_code}: {body_text[:200]}",
        }

    return {"raw_response": "", "engine": provider, "error_message": last_error}


async def _kimi_extract(image_path: str, mime: str, emit: EventCallback = None) -> dict[str, Any]:
    return await _openai_vision_extract(
        provider="kimi",
        url=KIMI_BASE,
        api_key=KIMI_API_KEY,
        model=KIMI_MODEL,
        image_path=image_path,
        mime=mime,
        limiter=kimi_limiter(),
        emit=emit,
    )


async def _deepseek_extract(
    image_path: str, mime: str, emit: EventCallback = None
) -> dict[str, Any]:
    return await _openai_vision_extract(
        provider="deepseek",
        url=DEEPSEEK_URL,
        api_key=DEEPSEEK_API_KEY,
        model=DEEPSEEK_MODEL,
        image_path=image_path,
        mime=mime,
        limiter=deepseek_limiter(),
        emit=emit,
    )


async def extract_from_image(
    image_path: str,
    preferred_engine: str | None = None,
    on_event: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    collected_errors: list[str] = []
    mime = _guess_mime(image_path)

    def emit(msg: str) -> None:
        if on_event is not None:
            on_event(msg)

    def success(raw_response: str, engine: str) -> dict[str, Any]:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return _build_response(raw_response, elapsed_ms, engine, None)

    order = list(AUTO_ENGINE_ORDER) if preferred_engine is None else [preferred_engine]

    for engine in order:
        if engine == "deepseek":
            if not DEEPSEEK_API_KEY:
                collected_errors.append("DeepSeek: no configurado")
                emit("DeepSeek: no configurado")
                continue
            emit("DeepSeek: intentando extraccion...")
            try:
                result = await _deepseek_extract(image_path, mime, emit=emit)
            except Exception as e:  # noqa: BLE001 - una falla no debe abortar la cadena
                collected_errors.append(f"DeepSeek: {e!s:.120}")
                emit(f"DeepSeek: {e!s:.120}")
                continue
            if not result.get("error_message"):
                emit("DeepSeek: exitoso")
                return success(str(result.get("raw_response") or ""), "deepseek")
            collected_errors.append(f"DeepSeek: {result['error_message']}")
            emit(f"DeepSeek: {result['error_message']}")

        elif engine == "gemini":
            if not GEMINI_API_KEYS:
                collected_errors.append("Gemini: no configurado")
                emit("Gemini: no configurado")
                continue
            for i, key in enumerate(GEMINI_API_KEYS):
                label = f"Gemini({i + 1})"
                emit(f"{label}: intentando extraccion...")
                try:
                    result = await _gemini_extract(image_path, mime, key)
                    if not result.get("error_message"):
                        emit(f"{label}: exitoso")
                        return success(str(result.get("raw_response") or ""), "gemini")
                    collected_errors.append(f"{label}: {result['error_message']}")
                    emit(f"{label}: {result['error_message']}")
                except Exception as e:
                    err_str = str(e)
                    if "RESOURCE_EXHAUSTED" in err_str or "429" in err_str:
                        collected_errors.append(f"{label}: cuota agotada")
                        print(f"[Extraction] {label} sin cuota, probando siguiente...", flush=True)
                        emit(f"{label}: cuota agotada")
                    else:
                        collected_errors.append(f"{label}: {err_str[:120]}")
                        print(f"[Extraction] {label} error: {err_str[:120]}", flush=True)
                        emit(f"{label}: {err_str[:120]}")

        elif engine == "kimi":
            if not KIMI_API_KEY:
                collected_errors.append("Kimi: no configurado")
                emit("Kimi: no configurado")
                continue
            emit("Kimi: intentando extraccion...")
            try:
                result = await _kimi_extract(image_path, mime, emit=emit)
            except Exception as e:  # noqa: BLE001 - una falla no debe abortar la cadena
                collected_errors.append(f"Kimi: {e!s:.120}")
                emit(f"Kimi: {e!s:.120}")
                continue
            if not result.get("error_message"):
                emit("Kimi: exitoso")
                return success(str(result.get("raw_response") or ""), "kimi")
            collected_errors.append(f"Kimi: {result['error_message']}")
            emit(f"Kimi: {result['error_message']}")

    error_msg = " | ".join(collected_errors) if collected_errors else "Ningun motor configurado"
    print(f"[Extraction] Todos los motores fallaron: {error_msg}", flush=True)
    emit(f"Todos los motores fallaron: {error_msg}")

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    return _build_response("", elapsed_ms, None, error_msg)


def _build_response(
    raw_response: str, elapsed_ms: int, engine: str | None, error_msg: str | None
) -> dict[str, Any]:
    parsed = None
    is_valid = False

    if raw_response and not error_msg:
        parsed, is_valid = _parse_json_response(raw_response)

    if parsed:
        parsed = _normalize_extraction(parsed)

    return {
        "raw_response": raw_response,
        "parsed_json": parsed,
        "is_valid_json": is_valid,
        "elapsed_ms": elapsed_ms,
        "error_message": error_msg,
        "engine": engine,
    }


def _guess_mime(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".png",):
        return "image/png"
    if ext in (".webp",):
        return "image/webp"
    return "image/jpeg"


def _parse_json_response(text: str) -> tuple[dict[str, Any] | None, bool]:
    text = text.strip()
    if "```json" in text:
        text = text.split("```json")[1].split("```")[0].strip()
    elif "```" in text:
        text = text.split("```")[1].split("```")[0].strip()

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]

    try:
        data = json.loads(text)
        required = ["transaction_date", "amount", "ticket_description", "bank", "transaction_type"]
        if all(k in data for k in required):
            return data, True
        return data, False
    except json.JSONDecodeError:
        return None, False


def _normalize_amount(value: Any) -> float:
    """Convierte el monto a float positivo (los gastos se registran positivos)."""
    if isinstance(value, str):
        cleaned = value.replace("$", "").replace(",", "").replace(" ", "").strip()
        cleaned = cleaned.strip("()")
        try:
            amount = float(cleaned)
        except (ValueError, TypeError):
            return 0.0
    elif isinstance(value, (int, float)):
        amount = float(value)
    else:
        return 0.0
    return abs(amount)


# Variantes que devuelven los modelos para un mismo banco.
_BANK_ALIASES = {
    "HEY BANCO": "HEYBANCO",
    "HEY": "HEYBANCO",
    "HEYBANK": "HEYBANCO",
    "BANCO NU": "NU",
    "NU BANK": "NU",
    "NUBANK": "NU",
    "BBVA BANCOMER": "BBVA",
}


def _normalize_bank(value: Any) -> str:
    bank = " ".join(str(value).split()).upper()
    return _BANK_ALIASES.get(bank, bank)


def _normalize_extraction(data: dict[str, Any]) -> dict[str, Any]:
    if data.get("amount") is not None:
        data["amount"] = _normalize_amount(data["amount"])

    if "transaction_type" in data:
        tt = str(data["transaction_type"]).strip().lower()
        if "credito" in tt or "crédito" in tt:
            data["transaction_type"] = "Credito"
        else:
            data["transaction_type"] = "Transferencia"

    if data.get("bank") is not None:
        data["bank"] = _normalize_bank(data["bank"])

    if "confidence" not in data:
        data["confidence"] = {
            k: 0.8
            for k in [
                "transaction_date",
                "amount",
                "ticket_description",
                "bank",
                "transaction_type",
            ]
        }

    return data
