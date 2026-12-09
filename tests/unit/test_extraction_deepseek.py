"""Tests de DeepSeek como motor (por defecto) y del reintento ante 429."""

from unittest.mock import AsyncMock, patch

from app.expenses import extraction


class FakeResponse:
    def __init__(self, status_code: int, text: str = "", json_data: dict | None = None) -> None:
        self.status_code = status_code
        self.text = text
        self._json = json_data if json_data is not None else {}
        self.headers: dict[str, str] = {}

    def json(self) -> dict:
        return self._json


class FakeAsyncClient:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls = 0

    async def __aenter__(self) -> "FakeAsyncClient":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def post(
        self, url: str, headers: dict | None = None, json: dict | None = None
    ) -> FakeResponse:
        response = self._responses[self.calls]
        self.calls += 1
        return response


def _ok_json() -> dict:
    return {"choices": [{"message": {"content": '{"ok": 1}'}}]}


async def test_deepseek_retries_on_429_then_succeeds(tmp_path, monkeypatch):
    image = tmp_path / "ticket.jpg"
    image.write_bytes(b"\xff\xd8\xff\xe0")
    monkeypatch.setattr(extraction, "DEEPSEEK_API_KEY", "k")
    monkeypatch.setattr(extraction, "backoff_seconds", lambda attempt: 0.0)

    client = FakeAsyncClient(
        [FakeResponse(429, "rate limit"), FakeResponse(200, json_data=_ok_json())]
    )
    with patch("httpx.AsyncClient", lambda *a, **k: client):
        result = await extraction._deepseek_extract(str(image), "image/jpeg")

    assert result["engine"] == "deepseek"
    assert result["error_message"] is None
    assert result["raw_response"] == '{"ok": 1}'
    assert client.calls == 2


async def test_deepseek_non_retryable_error_does_not_retry(tmp_path, monkeypatch):
    image = tmp_path / "ticket.jpg"
    image.write_bytes(b"\xff\xd8\xff\xe0")
    monkeypatch.setattr(extraction, "DEEPSEEK_API_KEY", "k")

    client = FakeAsyncClient([FakeResponse(401, "invalid api key")])
    with patch("httpx.AsyncClient", lambda *a, **k: client):
        result = await extraction._deepseek_extract(str(image), "image/jpeg")

    assert client.calls == 1
    assert result["error_message"] is not None
    assert "401" in result["error_message"]


async def test_deepseek_gives_up_after_max_retries(tmp_path, monkeypatch):
    image = tmp_path / "ticket.jpg"
    image.write_bytes(b"\xff\xd8\xff\xe0")
    monkeypatch.setattr(extraction, "DEEPSEEK_API_KEY", "k")
    monkeypatch.setattr(extraction, "backoff_seconds", lambda attempt: 0.0)

    client = FakeAsyncClient([FakeResponse(429, "rate limit") for _ in range(8)])
    with patch("httpx.AsyncClient", lambda *a, **k: client):
        result = await extraction._deepseek_extract(str(image), "image/jpeg")

    assert client.calls == extraction.max_retries()
    assert result["error_message"] is not None
    assert "429" in result["error_message"]


async def test_default_engine_is_deepseek(monkeypatch):
    monkeypatch.setattr(extraction, "DEEPSEEK_API_KEY", "dk")
    monkeypatch.setattr(extraction, "GEMINI_API_KEYS", ["gk"])
    monkeypatch.setattr(extraction, "KIMI_API_KEY", "kk")
    ok = {"raw_response": "{}", "engine": "deepseek", "error_message": None}

    with (
        patch.object(extraction, "_deepseek_extract", AsyncMock(return_value=ok)) as deepseek,
        patch.object(extraction, "_gemini_extract", AsyncMock()) as gemini,
        patch.object(extraction, "_kimi_extract", AsyncMock()) as kimi,
    ):
        result = await extraction.extract_from_image("x.jpg")

    assert result["engine"] == "deepseek"
    deepseek.assert_awaited_once()
    gemini.assert_not_called()
    kimi.assert_not_called()


async def test_explicit_deepseek_ignores_other_engines(monkeypatch):
    monkeypatch.setattr(extraction, "DEEPSEEK_API_KEY", "dk")
    monkeypatch.setattr(extraction, "GEMINI_API_KEYS", ["gk"])
    monkeypatch.setattr(extraction, "KIMI_API_KEY", "kk")
    ok = {"raw_response": "{}", "engine": "deepseek", "error_message": None}

    with (
        patch.object(extraction, "_deepseek_extract", AsyncMock(return_value=ok)) as deepseek,
        patch.object(extraction, "_gemini_extract", AsyncMock()) as gemini,
        patch.object(extraction, "_kimi_extract", AsyncMock()) as kimi,
    ):
        result = await extraction.extract_from_image("x.jpg", preferred_engine="deepseek")

    assert result["engine"] == "deepseek"
    deepseek.assert_awaited_once()
    gemini.assert_not_called()
    kimi.assert_not_called()


async def test_deepseek_failure_falls_back_to_gemini(monkeypatch):
    monkeypatch.setattr(extraction, "DEEPSEEK_API_KEY", "dk")
    monkeypatch.setattr(extraction, "GEMINI_API_KEYS", ["gk"])
    monkeypatch.setattr(extraction, "KIMI_API_KEY", "")
    deepseek_err = {"raw_response": "", "engine": "deepseek", "error_message": "boom"}
    gemini_ok = {"raw_response": "{}", "engine": "gemini", "error_message": None}

    with (
        patch.object(extraction, "_deepseek_extract", AsyncMock(return_value=deepseek_err)),
        patch.object(extraction, "_gemini_extract", AsyncMock(return_value=gemini_ok)),
    ):
        result = await extraction.extract_from_image("x.jpg")

    assert result["engine"] == "gemini"
