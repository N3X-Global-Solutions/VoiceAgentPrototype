"""Client portal logins: create them, set passwords, and seed one for every existing client.

New logins get a generated password unless the admin types one. Until the client sets their own,
that password is kept encrypted so the admin can see it and share it (Clients → Portal access).
"""

import re
import secrets
from datetime import UTC, datetime

from fastapi import HTTPException
from loguru import logger
from sqlmodel import Session, select

from app.core import config, crypto
from app.core.db import Client, ClientUser, engine, get_setting, set_setting
from app.core.security import hash_password

# Placeholder domain for generated logins (".local" is never a real mail domain). Change the email
# to the client's real one on the Clients page whenever you like.
GENERATED_DOMAIN = "voicepilot.local"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_PASSWORD = 8
_SEEDED_KEY = "client_logins_seeded_at"
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i: easy to read out


def generate_password() -> str:
    """Three groups of four, e.g. "k7mq-x4tp-9wfr" (about 59 bits)."""
    return "-".join("".join(secrets.choice(_ALPHABET) for _ in range(4)) for _ in range(3))


def normalize_email(email: str) -> str:
    return email.strip().lower()


def validate_email(email: str) -> str:
    email = normalize_email(email)
    if not EMAIL_RE.fullmatch(email) or len(email) > 200:
        raise HTTPException(422, "Enter a valid email address for the login.")
    if email == config.ADMIN_EMAIL.lower():
        raise HTTPException(409, "That email is the administrator's. Use a different one for the client.")
    return email


def validate_password(password: str) -> str:
    if len(password) < MIN_PASSWORD:
        raise HTTPException(422, f"Passwords need at least {MIN_PASSWORD} characters.")
    if len(password) > 200:
        raise HTTPException(422, "That password is too long.")
    return password


def email_taken(db: Session, email: str, except_id: str = "") -> bool:
    row = db.exec(select(ClientUser).where(ClientUser.email == email)).first()
    return row is not None and row.id != except_id


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:32].strip("-") or "client"


def generated_email(db: Session, client: Client) -> str:
    base = _slug(client.name)
    email, n = f"{base}@{GENERATED_DOMAIN}", 2
    while email_taken(db, email):
        email, n = f"{base}-{n}@{GENERATED_DOMAIN}", n + 1
    return email


def set_password(login: ClientUser, password: str, *, temporary: bool) -> None:
    """Change the password and end the login's other sessions. temporary=True keeps it readable for
    the admin (they chose or generated it); False means the client chose it."""
    login.password_hash = hash_password(password)
    login.temp_password = crypto.encrypt({"password": password}) if temporary else ""
    login.session_epoch += 1


def create_login(db: Session, client: Client, email: str = "", name: str = "", password: str = "") -> ClientUser:
    email = validate_email(email) if email.strip() else generated_email(db, client)
    if email_taken(db, email):
        raise HTTPException(409, f"{email} already has a login.")
    password = validate_password(password) if password else generate_password()
    login = ClientUser(client_id=client.id, email=email, name=name.strip() or client.contact_name or client.name, password_hash="")
    set_password(login, password, temporary=True)
    login.session_epoch = 0
    db.add(login)
    return login


def login_out(login: ClientUser) -> dict:
    """A login for the admin UI. temp_password is "" once the client has set their own."""
    return {
        "id": login.id,
        "client_id": login.client_id,
        "email": login.email,
        "name": login.name,
        "active": login.active,
        "temp_password": crypto.decrypt(login.temp_password).get("password", ""),
        "last_login_at": login.last_login_at,
        "created_at": login.created_at,
    }


def logins_of(db: Session, client_id: str) -> list[ClientUser]:
    return list(db.exec(select(ClientUser).where(ClientUser.client_id == client_id).order_by(ClientUser.created_at)).all())


def seed_client_logins() -> None:
    """Once per database: give every client that has no login a generated one, so clients created
    before portal logins existed can sign in. Later clients get theirs when they are onboarded, and
    a login the admin deletes stays deleted."""
    if get_setting(_SEEDED_KEY):
        return
    with Session(engine) as db:
        created = []
        for client in db.exec(select(Client).order_by(Client.created_at)).all():
            if db.exec(select(ClientUser.id).where(ClientUser.client_id == client.id)).first():
                continue
            login = create_login(db, client)
            db.flush()
            created.append(f"{client.name} → {login.email}")
        set_setting(db, _SEEDED_KEY, datetime.now(UTC).isoformat())
        db.commit()
    for line in created:
        logger.info(f"Client portal login created: {line} (password: Clients → Portal access)")


def touch_last_login(db: Session, login: ClientUser) -> None:
    login.last_login_at = datetime.now(UTC)
    db.add(login)
    db.commit()
