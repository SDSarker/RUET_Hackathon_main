"""Accounts and sessions for the two panels. Every data route goes through `signed_in`."""

import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import APIRouter, Cookie, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from app import db
from app.config import settings
from app.rules.resolve import BANKS

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth")
COOKIE = "golden_hour_session"
_hasher = PasswordHasher()
_NOBODY = _hasher.hash("no account has this password")  # so unknown emails take as long as known ones


class User(BaseModel):
    id: int
    email: str
    name: str
    role: str
    bank: str | None
    status: str


class SignIn(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)


class SignUp(SignIn):
    name: str = Field(min_length=2, max_length=100)
    password: str = Field(min_length=8, max_length=200)
    bank: str


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def signed_in(golden_hour_session: Annotated[str | None, Cookie()] = None) -> User:
    """The user behind the cookie. Their status is read again each time, so a suspension works at once."""
    found = golden_hour_session and await db.row(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = %s AND s.expires_at > now()",
        _hash_token(golden_hour_session),
    )
    if not found:
        raise HTTPException(401, "Please sign in")
    return User.model_validate(found)


async def admin(user: Annotated[User, Depends(signed_in)]) -> User:
    if user.role != "ADMIN":
        raise HTTPException(403, "Only the service's own staff can see this")
    return user


async def officer(user: Annotated[User, Depends(signed_in)]) -> User:
    if user.role != "BANK":
        raise HTTPException(403, "This page is for bank officers")
    if user.status != "APPROVED":
        raise HTTPException(403, f"Your bank's access is {user.status.lower()}")
    return user


Admin = Annotated[User, Depends(admin)]
Officer = Annotated[User, Depends(officer)]


@router.post("/sign-up", status_code=201)
async def sign_up(form: SignUp) -> dict:
    if form.bank not in BANKS:
        raise HTTPException(422, "Choose one of the five banks")
    email = form.email.strip().lower()
    if "@" not in email:
        raise HTTPException(422, "Enter a valid email address")
    added = await db.run(
        """INSERT INTO users (email, name, password_hash, role, bank, status)
           VALUES (%s, %s, %s, 'BANK', %s, 'PENDING') ON CONFLICT (email) DO NOTHING""",
        email,
        form.name.strip(),
        _hasher.hash(form.password),
        form.bank,
    )
    if not added:
        raise HTTPException(409, "This email is already registered")
    return {"status": "PENDING"}


@router.post("/sign-in")
async def sign_in(form: SignIn, response: Response) -> User:
    found = await db.row("SELECT * FROM users WHERE email = %s", form.email.strip().lower())
    try:
        _hasher.verify(found["password_hash"] if found else _NOBODY, form.password)
    except (VerifyMismatchError, InvalidHashError):
        found = None
    if not found:
        raise HTTPException(401, "The email or password is wrong")
    token = secrets.token_urlsafe(32)
    lifetime = timedelta(hours=settings().session_hours)
    await db.run(
        "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
        _hash_token(token),
        found["id"],
        datetime.now(UTC) + lifetime,
    )
    response.set_cookie(
        COOKIE,
        token,
        max_age=int(lifetime.total_seconds()),
        httponly=True,
        secure=settings().cookie_secure,
        samesite="strict",
    )
    return User.model_validate(found)


@router.post("/sign-out")
async def sign_out(response: Response, golden_hour_session: Annotated[str | None, Cookie()] = None) -> dict:
    if golden_hour_session:
        await db.run("DELETE FROM sessions WHERE token_hash = %s", _hash_token(golden_hour_session))
    response.delete_cookie(COOKIE)
    return {"ok": True}


@router.get("/me")
async def me(user: Annotated[User, Depends(signed_in)]) -> User:
    return user


async def ensure_admin() -> None:
    """Create the admin from the settings, or update the password when it was changed there."""
    email, password = settings().admin_email.lower(), settings().admin_password
    if not password:
        log.warning("ADMIN_PASSWORD is empty, so no admin account was created")
        return
    await db.run(
        """INSERT INTO users (email, name, password_hash, role, status) VALUES (%s, 'Administrator', %s, 'ADMIN', 'APPROVED')
           ON CONFLICT (email) DO UPDATE SET password_hash = EXCLUDED.password_hash""",
        email,
        _hasher.hash(password),
    )
