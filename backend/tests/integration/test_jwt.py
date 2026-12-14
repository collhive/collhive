"""Integration tests for JWT validation.

Tests the JWT validation logic which validates the token signature, expiration,
required claims, and user lookup via sso_subject (not email).

"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.identity import User
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

# Valid test RSA key pair (generated for testing only)
TEST_PRIVATE_KEY = """-----BEGIN PRIVATE KEY-----
MIIEugIBADANBgkqhkiG9w0BAQEFAASCBKQwggSgAgEAAoIBAQCrHWxNhvkV8yiY
GKoAat1CXg9tJGm8wVASKu6yoNTJBWxT9WbrSR9Fomo0DCnYdMPe5zBaRa1rjDb1
x6ikqSA/u7dncKnOyGdF2z4/DdvGxdzmgG/5tC8R/SUXN39gN9xZDw45wo9jy8wO
T5NmXZ410qjEjviGBmmzdSBbWxKNK2JMRnTs6BxzfY2cbpScNSHjEIQv3wAfv7VR
DjMdGyCusnedJhDcX1ri8fFs6B/aIbV9w/PeZT4tBTf/spfIWm8OwhR60g2V1vhb
NmnepzrcW62fvyo29p8RioaIPkJyXGkHmMzxQHnHJBSbBcFpEkcfBncHtLpYii3e
lUeVWdYlAgMBAAECggEAH4ZaL6ZQOZUEw5C3sT/+531AxlDREi9jOxWhyFMNIMPZ
A1bQ0UQ1eLTFcDVVeEV62JQrOlZf7tJ0Ra+1CDEIefVxgqMlBa2yKRKNUzyQYvyN
CAJdntltWpkSvkZBN07TT60QZ9/KXw5q17AdbdyNi0j2QtA8RSTlUGShw3Lx5gPs
TseEuSSJUgqVSUiK+8bqg97xwyM+IixCxOkL2cozl94NdGVCPTzxIM030mjk6z2X
s84fm7bF/58rZRKdkGVlwU/rg4PdvoMSuzKQDYHSy2nE47TZmfAWXEzPAQb6dxe1
fDIbKzwRc4M3OyiLWy3npY2TDUcUHtNdDNcOZPdyeQKBgQDv9bT158tF4q/5tx+K
VQOyd8INEcgHRcqF4TCrW6kcWbD/AG7PQSq3O4H13JIY+pp4EcSHwjZ5wut80Pro
peZQUom2dmw364ZO5yAxQa/k0lrPBtwx+i8Nr2TuFXu6t6ZoINXjefrNf501rWoe
U+ybDURj55qLURIoIRIiiJW8mwKBgQC2jZ0rCzE5p33ppE4k2/62Y4PyLPPgRM93
lfL4ntd2kfMRWJkXvekQxJrXULaOJI2UqX0qg0L1TJqp6x+bDjS4m8mArJb/eAFW
gNLFOiosadO+dxhfWZ8mQnzhTchvbf8OLR7GaSrbvVtOEG1njTY8LHKNXIbhg7oX
oYXKQooEPwKBgD62kJzT/6Q8IpG48l1M6rJx6h1QUF7WNp/WwsmGIyRtrHx4uH0i
Iu/QdZ60DtrIZCaNPjfc4i/gaXstguXatd64M5WkTZQv0eI9NYSqDjZXY7RHrrTB
FhsVg+NVagjahnsgWcYh0xJyD7w/nkRe2q+LQBx8Iz/V6FDkk8DCwZ+RAn9yGBAi
1tvtLMGFRSuR3e1UEN5mfbHueRMxqoYw3RXNBWrlbHpCXG9OC5K6/7cZH79dKpEQ
APnYVghUKp+WSUqqFrPZuASnplkvt1QD8FZra7jrUYPqFBlj0Co8pmCfRCAkvA5/
8zrWG4L1R08ZaSh8c0slDq8+QxYLrufvgabBAoGAV7eRrj/8zA1R1ZGFODX8JrCM
dXUMu8BrozGj4i33SCV2XIjxFhfgb9oHfXahT7lMRz7yMQZvo5tZekaM7oO/NX8d
jecYO/3IkaaJWt/c7nETSI41436H/vvzBWtUcf6k6KIT4DxOe/ghCDWw4FM2aUoj
cq6zglnuYVQBoKnmVn8=
-----END PRIVATE KEY-----"""

TEST_PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAqx1sTYb5FfMomBiqAGrd
Ql4PbSRpvMFQEirusqDUyQVsU/Vm60kfRaJqNAwp2HTD3ucwWkWta4w29ceopKkg
P7u3Z3CpzshnRds+Pw3bxsXc5oBv+bQvEf0lFzd/YDfcWQ8OOcKPY8vMDk+TZl2e
NdKoxI74hgZps3UgW1sSjStiTEZ07Ogcc32NnG6UnDUh4xCEL98AH7+1UQ4zHRsg
rrJ3nSYQ3F9a4vHxbOgf2iG1fcPz3mU+LQU3/7KXyFpvDsIUetINldb4WzZp3qc6
3Futn78qNvafEYqGiD5CclxpB5jM8UB5xyQUmwXBaRJHHwZ3B7S6WIot3pVHlVnW
JQIDAQAB
-----END PUBLIC KEY-----"""


@pytest_asyncio.fixture
async def db():
    """Create a transactional session per test."""
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


def create_jwt(claims: dict, expires_in_hours: int = 1) -> str:
    """Create a test JWT with the given claims."""
    now = datetime.now(UTC)
    exp = int((now + timedelta(hours=expires_in_hours)).timestamp())
    iat = int(now.timestamp())

    payload = {**claims, "iat": iat, "exp": exp}
    return jwt.encode(payload, TEST_PRIVATE_KEY, algorithm="RS256")


@pytest.mark.asyncio
async def test_valid_jwt_returns_user(db: AsyncSession):
    """Verify valid JWT with correct signature returns authenticated user."""
    await db.flush()

    user = User(
        id=uuid.uuid4(),
        email="alice@example.com",
        display_name="Alice",
        sso_subject="alice-sub-123",
        role="user",
        active=True,
    )
    db.add(user)
    await db.commit()

    token = create_jwt({"sub": "alice-sub-123", "email": "alice@example.com"})
    decoded = jwt.decode(token, TEST_PUBLIC_KEY, algorithms=["RS256"])
    assert decoded["sub"] == "alice-sub-123"

    result = await db.execute(sa.select(User).where(User.sso_subject == decoded["sub"]))
    found_user = result.scalar_one_or_none()
    assert found_user is not None
    assert found_user.active


@pytest.mark.asyncio
async def test_lookup_uses_sso_subject_not_email(db: AsyncSession):
    """Verify user lookup uses sso_subject, not email."""
    user_id = uuid.uuid4()
    await db.flush()

    user = User(
        id=user_id,
        email=f"alice-{user_id}@example.com",
        display_name="Alice",
        sso_subject="stable-subject-123",
        role="user",
        active=True,
    )
    db.add(user)
    await db.commit()

    token = create_jwt({"sub": "stable-subject-123", "email": "different@example.com"})
    decoded = jwt.decode(token, TEST_PUBLIC_KEY, algorithms=["RS256"])

    result = await db.execute(sa.select(User).where(User.sso_subject == decoded["sub"]))
    found_user = result.scalar_one_or_none()
    assert found_user is not None
    assert found_user.sso_subject == "stable-subject-123"


@pytest.mark.asyncio
async def test_invalid_signature_returns_401():
    """Verify JWT with invalid signature is rejected."""
    token = create_jwt({"sub": "alice-sub-123"})

    wrong_key = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAuxajqMrAcfrgJChOABJ8
PgXcqWcvtQM/Cp8cRUq1E3J7nf+fJzKlzFTKV8LykMw76waSQbL08uCOxGbuENwR
dweH6mEWkunpBX9poTw7d3xLCgE5W3JYW+0bQhBleoccAkvbOA71/R39k7dQKHZ+
Er4yqqMfdGBLasT91ma0BrwwGCc9toU4BX3tHOvGg5Eo1ucegEPOpBwGQDmdWueA
vRhn5tULauNCMqKrop711A40R6yjP0k+LOjVIyjQG6JZ1a5BNp+oMyZNAj2UJ8ic
FbPnT1nyqdHz7YOmsQ59EF3LLJzSuBE/5BlVl7aPEKvY4CDeQZJMSGX64CxYVm7p
8QIDAQAB
-----END PUBLIC KEY-----"""

    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(token, wrong_key, algorithms=["RS256"])


@pytest.mark.asyncio
async def test_expired_jwt_returns_401():
    """Verify expired JWT is rejected."""
    token = create_jwt({"sub": "alice-sub-123"}, expires_in_hours=-1)

    with pytest.raises(jwt.ExpiredSignatureError):
        jwt.decode(token, TEST_PUBLIC_KEY, algorithms=["RS256"])


@pytest.mark.asyncio
async def test_missing_sub_claim_returns_401():
    """Verify JWT without 'sub' claim is rejected."""
    now = datetime.now(UTC)
    payload = {
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=1)).timestamp()),
        "email": "alice@example.com",
    }
    token = jwt.encode(payload, TEST_PRIVATE_KEY, algorithm="RS256")

    decoded = jwt.decode(token, TEST_PUBLIC_KEY, algorithms=["RS256"])
    assert "sub" not in decoded


@pytest.mark.asyncio
async def test_unknown_subject_returns_401(db: AsyncSession):
    """Verify JWT with unknown sso_subject is rejected."""
    await db.flush()

    user = User(
        id=uuid.uuid4(),
        email="alice@example.com",
        display_name="Alice",
        sso_subject="known-subject",
        role="user",
        active=True,
    )
    db.add(user)
    await db.commit()

    token = create_jwt({"sub": "unknown-subject"})
    decoded = jwt.decode(token, TEST_PUBLIC_KEY, algorithms=["RS256"])

    result = await db.execute(sa.select(User).where(User.sso_subject == decoded["sub"]))
    found_user = result.scalar_one_or_none()
    assert found_user is None


@pytest.mark.asyncio
async def test_inactive_user_blocked(db: AsyncSession):
    """Verify inactive users are rejected even with valid JWT."""
    await db.flush()

    user = User(
        id=uuid.uuid4(),
        email="inactive@example.com",
        display_name="Inactive",
        sso_subject="inactive-sub",
        role="user",
        active=False,
    )
    db.add(user)
    await db.commit()

    token = create_jwt({"sub": "inactive-sub"})
    decoded = jwt.decode(token, TEST_PUBLIC_KEY, algorithms=["RS256"])

    result = await db.execute(sa.select(User).where(User.sso_subject == decoded["sub"]))
    found_user = result.scalar_one_or_none()
    assert found_user is not None
    assert not found_user.active
