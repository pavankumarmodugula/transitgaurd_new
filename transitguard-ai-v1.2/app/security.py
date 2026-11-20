"""Authentication, authorisation, CSRF and rate limiting."""
from __future__ import annotations

import hmac
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from threading import Lock

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from .config import get_settings
from .database import get_db
from .models import User, UserSession

settings = get_settings()
ALGORITHM = "HS256"
COOKIE_NAME = "tg_token"
CSRF_COOKIE = "tg_csrf"


# ---------------- passwords ----------------
def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode()


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))
    except ValueError:
        return False


def validate_password_strength(password: str) -> None:
    problems = []
    if len(password) < 10:
        problems.append("at least 10 characters")
    if not any(c.isdigit() for c in password):
        problems.append("a number")
    if not any(c.isalpha() for c in password):
        problems.append("a letter")
    if problems:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Password must contain " + ", ".join(problems) + ".")


# ---------------- tokens / sessions ----------------
def create_session_token(db: Session, user: User, ip: str | None = None, user_agent: str | None = None) -> str:
    jti = secrets.token_hex(16)
    now = datetime.now(timezone.utc)
    exp = now + timedelta(minutes=settings.access_token_minutes)
    db.add(UserSession(jti=jti, user_id=user.id, expires_at=exp, ip=ip, user_agent=(user_agent or "")[:300]))
    user.last_login_at = now
    db.commit()
    payload = {"sub": str(user.id), "role": user.role, "jti": jti, "iat": int(now.timestamp()), "exp": int(exp.timestamp())}
    return jwt.encode(payload, settings.secret_key, algorithm=ALGORITHM)


def decode_token(token: str) -> dict | None:
    try:
        return jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        return None


def user_from_token(db: Session, token: str | None) -> User | None:
    if not token:
        return None
    payload = decode_token(token)
    if not payload:
        return None
    sess = db.get(UserSession, payload.get("jti"))
    if not sess or sess.revoked:
        return None
    exp = sess.expires_at if sess.expires_at.tzinfo else sess.expires_at.replace(tzinfo=timezone.utc)
    if exp < datetime.now(timezone.utc):
        return None
    user = db.get(User, int(payload["sub"]))
    if not user or not user.is_active:
        return None
    return user


def revoke_token(db: Session, token: str | None) -> None:
    payload = decode_token(token) if token else None
    if payload:
        sess = db.get(UserSession, payload.get("jti"))
        if sess:
            sess.revoked = True
            db.commit()


def token_from_request(request: Request) -> tuple[str | None, str]:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip(), "bearer"
    return request.cookies.get(COOKIE_NAME), "cookie"


# ---------------- CSRF (double-submit cookie) ----------------
def ensure_csrf_token(request: Request) -> str:
    return request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(32)


def check_csrf(request: Request, supplied: str | None) -> None:
    expected = request.cookies.get(CSRF_COOKIE)
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid or missing CSRF token. Refresh the page and try again.")


# ---------------- dependencies ----------------
class LoginRequired(Exception):
    """Raised by web dependencies to redirect to the login page."""


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    token, kind = token_from_request(request)
    user = user_from_token(db, token)
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated", headers={"WWW-Authenticate": "Bearer"})
    # Cookie-authenticated unsafe API calls must carry the CSRF header.
    if kind == "cookie" and request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith("/api/"):
        check_csrf(request, request.headers.get("x-csrf-token"))
    request.state.user = user
    return user


def require_roles(*roles: str):
    def dep(user: User = Depends(get_current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You do not have permission for this action.")
        return user

    return dep


def web_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = user_from_token(db, request.cookies.get(COOKIE_NAME))
    if not user:
        raise LoginRequired()
    request.state.user = user
    return user


def web_roles(*roles: str):
    def dep(user: User = Depends(web_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You do not have permission to view this page.")
        return user

    return dep


# ---------------- rate limiting ----------------
class RateLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = Lock()

    def hit(self, key: str, limit: int, window: float = 60.0) -> None:
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > window:
                q.popleft()
            if len(q) >= limit:
                raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests. Please wait a moment and try again.")
            q.append(now)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


rate_limiter = RateLimiter()


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"
