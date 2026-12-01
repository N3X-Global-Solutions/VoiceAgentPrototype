"""Sign-in for the administrator (from .env) and client logins (ClientUser), with a signed,
HttpOnly session cookie. See app.core.security for roles and the API guard."""

import hmac
import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from app.core import accounts, config
from app.core.db import Client, ClientUser, get_session
from app.core.security import (
    COOKIE_NAME,
    Principal,
    admin_subject,
    check_password_or_dummy,
    client_subject,
    current_principal,
    make_token,
    me_payload,
    principal,
    principal_from_token,
    verify_password,
)

# ---------------------------------------------------------------- login throttle

# Per client IP: at most MAX_FAILURES failed logins per WINDOW_SECS. In memory, which is
# enough for the single-process server this app runs as.
MAX_FAILURES = 8
WINDOW_SECS = 15 * 60
_failures: dict[str, deque[float]] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _recent_failures(ip: str) -> deque[float]:
    attempts = _failures[ip]
    while attempts and attempts[0] < time.time() - WINDOW_SECS:
        attempts.popleft()
    return attempts


# ---------------------------------------------------------------- routes

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=1, max_length=200)


class PasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=1, max_length=200)


def _set_cookie(response: Response, request: Request, value: str, max_age: int) -> None:
    response.set_cookie(
        COOKIE_NAME,
        value,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        path="/",
    )


def _sign_in(response: Response, request: Request, token: str) -> dict:
    _set_cookie(response, request, token, config.SESSION_TTL_HOURS * 3600)
    who = principal_from_token(token)
    assert who is not None
    return me_payload(who)


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_session)):
    ip = _client_ip(request)
    attempts = _recent_failures(ip)
    if len(attempts) >= MAX_FAILURES:
        raise HTTPException(429, "Too many failed sign-in attempts. Try again in 15 minutes.")
    email = accounts.normalize_email(body.email)

    if hmac.compare_digest(email.encode(), config.ADMIN_EMAIL.lower().encode()):
        if hmac.compare_digest(body.password.encode(), config.ADMIN_PASSWORD.encode()):
            attempts.clear()
            return _sign_in(response, request, make_token(admin_subject()))
    else:
        login = db.exec(select(ClientUser).where(ClientUser.email == email)).first()
        if check_password_or_dummy(body.password, login.password_hash if login else None):
            assert login is not None
            if not login.active or db.get(Client, login.client_id) is None:
                raise HTTPException(403, "This login is disabled. Contact your administrator.")
            attempts.clear()
            accounts.touch_last_login(db, login)
            return _sign_in(response, request, make_token(client_subject(login), login.session_epoch))

    attempts.append(time.time())
    raise HTTPException(401, "Incorrect email or password.")


@router.post("/logout")
def logout(request: Request, response: Response):
    _set_cookie(response, request, "", 0)
    return {"ok": True}


@router.get("/me")
def me(request: Request):
    who = current_principal(request)
    if who is None:
        raise HTTPException(401, "Not signed in")
    return me_payload(who)


@router.post("/password")
def change_password(
    body: PasswordIn,
    request: Request,
    response: Response,
    who: Principal = Depends(principal),
    db: Session = Depends(get_session),
):
    """A client login changes its own password. Its other sessions end; this one carries on."""
    if who.is_admin:
        raise HTTPException(400, "The administrator password is set on the server (ADMIN_PASSWORD in .env).")
    login = db.get(ClientUser, who.login_id)
    if login is None:
        raise HTTPException(401, "Not signed in")
    if not verify_password(body.current_password, login.password_hash):
        raise HTTPException(400, "Your current password is not correct.")
    new = accounts.validate_password(body.new_password)
    if new == body.current_password:
        raise HTTPException(400, "Choose a password different from the current one.")
    accounts.set_password(login, new, temporary=False)
    db.add(login)
    db.commit()
    db.refresh(login)
    _set_cookie(response, request, make_token(client_subject(login), login.session_epoch), config.SESSION_TTL_HOURS * 3600)
    return {"ok": True}
