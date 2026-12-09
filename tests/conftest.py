import asyncio
import os
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio

# ---------------------------------------------------------------------------
# Set required env vars BEFORE any app imports that read os.environ at module level
# ---------------------------------------------------------------------------
if "GASTOSIA_DATABASE_HOST" not in os.environ:
    os.environ["GASTOSIA_DATABASE_HOST"] = "127.0.0.1"
if "GASTOSIA_DATABASE_PORT" not in os.environ:
    os.environ["GASTOSIA_DATABASE_PORT"] = os.environ.get("GASTOSIA_DATABASE_PORT", "5432")
if "GASTOSIA_DATABASE_NAME" not in os.environ:
    os.environ["GASTOSIA_DATABASE_NAME"] = os.environ.get("GASTOSIA_DATABASE_NAME", "gastos_ia")
if "GASTOSIA_DATABASE_USER" not in os.environ:
    os.environ["GASTOSIA_DATABASE_USER"] = os.environ.get("GASTOSIA_DATABASE_USER", "gastos_app")
if "GASTOSIA_DATABASE_PASSWORD" not in os.environ:
    os.environ["GASTOSIA_DATABASE_PASSWORD"] = os.environ.get("GASTOSIA_DATABASE_PASSWORD", "")

if os.environ.get("GASTOSIA_USE_ADMIN_DB") and "GASTOSIA_POSTGRES_ADMIN_PASSWORD" not in os.environ:
    os.environ["GASTOSIA_POSTGRES_ADMIN_PASSWORD"] = os.environ.get(
        "GASTOSIA_POSTGRES_ADMIN_PASSWORD", ""
    )

if "GASTOSIA_SESSION_SECRET" not in os.environ:
    os.environ["GASTOSIA_SESSION_SECRET"] = "test-session-secret-64chars-long-key-for-tests!!"

if "GASTOSIA_GEMINI_API_KEY" not in os.environ:
    os.environ["GASTOSIA_GEMINI_API_KEY"] = "test-gemini-api-key"

os.environ["GASTOSIA_TEST"] = "1"

# ---------------------------------------------------------------------------
# F4: los tests solo contra hosts loopback. El nombre de BD ya se protege
# abajo, pero el host venia de .envrc/direnv (192.168.100.24:5432 =
# produccion) y solo ufw evitaba el dano al correr sin sourcear el env de
# tests. Cualquier host no-loopback aborta con mensaje claro.
# ---------------------------------------------------------------------------
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def validate_test_db_host(host: str, *, allow_prod: bool | None = None) -> None:
    """Levanta RuntimeError si `host` no es loopback (escape: ALLOW_PROD)."""
    if allow_prod is None:
        allow_prod = bool(os.environ.get("GASTOSIA_ALLOW_PROD_TESTS"))
    if allow_prod:
        return
    if host.strip().lower() not in _LOOPBACK_HOSTS:
        raise RuntimeError(
            f"Tests contra host no-loopback ({host}); "
            "sourcea /tmp/gastosia-test-env.sh o exporta GASTOSIA_ALLOW_PROD_TESTS=1"
        )


validate_test_db_host(os.environ["GASTOSIA_DATABASE_HOST"])

# ---------------------------------------------------------------------------
# Aislamiento: los tests NUNCA corren contra la base de produccion.
# Sin importar lo que exporte .envrc/direnv, se fuerza la base de pruebas.
# Para otra base de pruebas: GASTOSIA_TEST_DATABASE_NAME.
# Escape intencional (peligroso): GASTOSIA_ALLOW_PROD_TESTS=1.
# ---------------------------------------------------------------------------
PROD_DB_NAME = "gastos_ia"
TEST_DB_NAME = os.environ.get("GASTOSIA_TEST_DATABASE_NAME", "gastos_ia_test")

if not os.environ.get("GASTOSIA_ALLOW_PROD_TESTS"):
    if TEST_DB_NAME == PROD_DB_NAME:
        raise RuntimeError(
            "GASTOSIA_TEST_DATABASE_NAME no puede ser la base de produccion "
            f"({PROD_DB_NAME}). Usa otra base o GASTOSIA_ALLOW_PROD_TESTS=1."
        )
    if os.environ["GASTOSIA_DATABASE_NAME"] == PROD_DB_NAME:
        os.environ["GASTOSIA_DATABASE_NAME"] = TEST_DB_NAME

# ---------------------------------------------------------------------------
# Now safe to import app modules
# ---------------------------------------------------------------------------
from app.auth.password import hash_password  # noqa: E402
from app.database.engine import engine  # noqa: E402
from app.database.models import ExpenseRecord, User  # noqa: E402

TEST_USER_ADMIN_NAME = f"test_admin_{uuid.uuid4().hex[:8]}"
TEST_USER_STANDARD_NAME = f"test_standard_{uuid.uuid4().hex[:8]}"
TEST_USER_ADMIN_PASSWORD = "admin-test-password-12345"
TEST_USER_STANDARD_PASSWORD = "standard-test-password-67890"
TEST_USER_ADMIN_HASH = hash_password(TEST_USER_ADMIN_PASSWORD)
TEST_USER_STANDARD_HASH = hash_password(TEST_USER_STANDARD_PASSWORD)
TEST_USER_ADMIN_ID: uuid.UUID | None = None
TEST_USER_STANDARD_ID: uuid.UUID | None = None


def _make_session():
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return maker()


@pytest_asyncio.fixture(loop_scope="function")
async def db_session():
    """Provide a clean async database session per test function."""
    session = _make_session()
    try:
        yield session
    finally:
        await session.close()
        # Dispose pool connections so the next test (on a new event loop)
        # doesn't reuse stale connections from this loop.
        await engine.dispose()


@pytest_asyncio.fixture(loop_scope="function")
async def _test_users_setup(db_session):
    """Create test users once (lazily, per first test that needs them).

    Uses the module-level globals so users are created just once across
    all tests in a run. The db_session fixture is still function-scoped
    but we check if users already exist before creating.
    """
    global TEST_USER_ADMIN_ID, TEST_USER_STANDARD_ID

    if TEST_USER_ADMIN_ID is not None:
        # Already created by a previous test
        return

    admin_user = User(
        username=TEST_USER_ADMIN_NAME,
        password_hash=TEST_USER_ADMIN_HASH,
        role="admin",
        is_active=True,
        password_change_required=False,
    )
    standard_user = User(
        username=TEST_USER_STANDARD_NAME,
        password_hash=TEST_USER_STANDARD_HASH,
        role="standard",
        is_active=True,
        password_change_required=False,
    )
    db_session.add_all([admin_user, standard_user])
    await db_session.flush()

    TEST_USER_ADMIN_ID = admin_user.id
    TEST_USER_STANDARD_ID = standard_user.id

    await db_session.commit()


@pytest_asyncio.fixture(loop_scope="function")
async def test_admin_user(db_session, _test_users_setup):
    """Return the pre-created admin user."""
    from sqlalchemy import select as sa_select

    result = await db_session.execute(sa_select(User).where(User.username == TEST_USER_ADMIN_NAME))
    row = result.scalar_one()
    row.id = row.id  # ensure loaded
    return row


@pytest_asyncio.fixture(loop_scope="function")
async def test_standard_user(db_session, _test_users_setup):
    """Return the pre-created standard user."""
    from sqlalchemy import select as sa_select

    result = await db_session.execute(
        sa_select(User).where(User.username == TEST_USER_STANDARD_NAME)
    )
    row = result.scalar_one()
    return row


def _unique_hash() -> str:
    return f"sha256_test_{uuid.uuid4().hex}"


@pytest_asyncio.fixture(loop_scope="function")
async def test_record(db_session, _test_users_setup, test_admin_user):
    """Create a test expense record and clean it up after the test."""
    record = ExpenseRecord(
        owner_id=test_admin_user.id,
        image_hash=_unique_hash(),
        status="DETECTADO",
        source_filename=f"test_{uuid.uuid4().hex[:8]}.jpg",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    db_session.add(record)
    await db_session.commit()
    await db_session.refresh(record)

    yield record

    await db_session.delete(record)
    await db_session.commit()


@pytest.fixture(autouse=True)
def _fresh_claim_lock():
    """Una instancia del lock compartido [route POST /process <-> worker] por test.

    asyncio.Lock se ata al loop que la contiende primero; pytest-asyncio usa un
    loop distinto por test, asi que reutilizarla entre tests lanzaria
    RuntimeError ("bound to a different event loop").
    """
    from app.expenses import activity

    activity._claim_lock = asyncio.Lock()


@pytest.fixture(autouse=True)
def _no_rate_limit_pacing(monkeypatch):
    """Sin esperas de pacing en la suite; el espaciamiento se prueba aparte.

    Los limitadores se cachean como singletons, asi que se reinician antes y
    despues de cada test. Los tests de pacing inyectan reloj/sleep falsos.
    """
    monkeypatch.setenv("GASTOSIA_KIMI_RPM", "0")
    monkeypatch.setenv("GASTOSIA_GEMINI_RPM", "0")
    monkeypatch.setenv("GASTOSIA_DEEPSEEK_RPM", "0")

    from app.expenses import extraction, rate_limit

    # Sin key de DeepSeek por defecto: evita llamadas de red accidentales.
    # Los tests que lo necesitan la activan explicitamente.
    monkeypatch.setattr(extraction, "DEEPSEEK_API_KEY", "", raising=False)

    rate_limit.reset_limiters()
    yield
    rate_limit.reset_limiters()
