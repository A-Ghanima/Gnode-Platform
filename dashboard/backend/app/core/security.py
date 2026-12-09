from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from jwt.exceptions import InvalidTokenError as JWTError  # noqa: F401  (re-exported)

from app.core.config import settings

# Pin the algorithm in code. It must never come from the environment:
# an attacker-controlled or misconfigured ALGORITHM (e.g. "none") would
# silently disable signature verification.
ALGORITHM = "HS256"

if len(settings.SECRET_KEY) < 32:
    raise RuntimeError(
        "SECRET_KEY is too short: use at least 32 characters "
        "(generate one with: python3 -c 'import secrets; print(secrets.token_hex(32))')"
    )


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"), hashed_password.encode("utf-8")
        )
    except (ValueError, TypeError):
        return False


def get_password_hash(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def create_access_token(data: dict) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + timedelta(
        minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_token(token: str) -> dict:
    return jwt.decode(
        token,
        settings.SECRET_KEY,
        algorithms=[ALGORITHM],
        options={"require": ["exp", "sub"]},
    )
