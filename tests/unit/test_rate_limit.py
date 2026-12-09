"""Tests del control de tasa (pacing) y backoff."""

from app.expenses import rate_limit as rl


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


def _make_sleeper(clock: FakeClock, sleeps: list[float]):
    async def sleeper(seconds: float) -> None:
        sleeps.append(seconds)
        clock.t += seconds

    return sleeper


async def test_disabled_limiter_does_not_wait():
    clock = FakeClock()
    sleeps: list[float] = []
    limiter = rl.MinIntervalLimiter(rpm=0, clock=clock, sleeper=_make_sleeper(clock, sleeps))

    assert await limiter.acquire() == 0.0
    assert await limiter.acquire() == 0.0
    assert sleeps == []
    assert limiter.enabled is False


async def test_limiter_paces_consecutive_requests():
    clock = FakeClock(start=100.0)
    sleeps: list[float] = []
    limiter = rl.MinIntervalLimiter(
        rpm=3, safety=1.0, clock=clock, sleeper=_make_sleeper(clock, sleeps)
    )

    first = await limiter.acquire()
    second = await limiter.acquire()

    assert first == 0.0
    assert sleeps == [20.0]
    assert second == 20.0


async def test_limiter_applies_safety_margin():
    limiter = rl.MinIntervalLimiter(rpm=3, safety=1.1)
    assert limiter.interval == 22.0


async def test_penalize_delays_next_request_even_when_disabled():
    clock = FakeClock()
    sleeps: list[float] = []
    limiter = rl.MinIntervalLimiter(rpm=0, clock=clock, sleeper=_make_sleeper(clock, sleeps))

    limiter.penalize(30.0)
    waited = await limiter.acquire()

    assert waited == 30.0
    assert sleeps == [30.0]


async def test_reset_clears_pacing():
    clock = FakeClock()
    sleeps: list[float] = []
    limiter = rl.MinIntervalLimiter(
        rpm=60, safety=1.0, clock=clock, sleeper=_make_sleeper(clock, sleeps)
    )
    await limiter.acquire()
    limiter.reset()

    assert await limiter.acquire() == 0.0


def test_backoff_grows_exponentially_and_caps(monkeypatch):
    monkeypatch.setenv("GASTOSIA_EXTRACTION_BACKOFF_BASE_S", "2")
    monkeypatch.setenv("GASTOSIA_EXTRACTION_MAX_BACKOFF_S", "90")
    monkeypatch.setattr(rl.random, "uniform", lambda _a, _b: 0.0)

    assert rl.backoff_seconds(1) == 2.0
    assert rl.backoff_seconds(2) == 4.0
    assert rl.backoff_seconds(4) == 16.0
    assert rl.backoff_seconds(8) == 90.0


def test_parse_retry_after_numeric_header():
    assert rl.parse_retry_after({"retry-after": "5"}) == 5.0


def test_parse_retry_after_from_body():
    body = '{"error": {"message": "slow down", "retryDelay": "12s"}}'
    assert rl.parse_retry_after({}, body) == 12.0


def test_parse_retry_after_absent():
    assert rl.parse_retry_after({}, "too many requests") is None


def test_is_retryable_status():
    assert rl.is_retryable_status(429) is True
    assert rl.is_retryable_status(503) is True
    assert rl.is_retryable_status(400, "rate limit reached") is True
    assert rl.is_retryable_status(401, "invalid api key") is False
    assert rl.is_retryable_status(402, "insufficient balance") is False
