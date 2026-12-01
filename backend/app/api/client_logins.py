"""Administrator-only: the portal logins of each client (add, edit, reset password, disable, remove).
A client's logins are also in GET /api/clients for the admin, under "logins"."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session

from app.api.deps import client_or_404
from app.core import accounts
from app.core.db import ClientUser, get_session
from app.core.security import Principal, require_admin

router = APIRouter(tags=["client logins"], dependencies=[Depends(require_admin)])


class NewLoginIn(BaseModel):
    email: str = Field(default="", max_length=200)  # blank = a generated placeholder
    name: str = Field(default="", max_length=120)
    password: str = Field(default="", max_length=200)  # blank = generated


class LoginUpdateIn(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    name: str = Field(default="", max_length=120)
    active: bool = True


class PasswordIn(BaseModel):
    password: str = Field(default="", max_length=200)  # blank = generate a new one


def _login_or_404(db: Session, login_id: str) -> ClientUser:
    login = db.get(ClientUser, login_id)
    if login is None:
        raise HTTPException(404, "Login not found")
    return login


@router.post("/api/clients/{client_id}/logins", status_code=201)
def add_login(client_id: str, body: NewLoginIn, who: Principal = Depends(require_admin), db: Session = Depends(get_session)):
    client = client_or_404(db, who, client_id)
    login = accounts.create_login(db, client, email=body.email, name=body.name, password=body.password)
    db.commit()
    db.refresh(login)
    return accounts.login_out(login)


@router.put("/api/client-logins/{login_id}")
def update_login(login_id: str, body: LoginUpdateIn, db: Session = Depends(get_session)):
    login = _login_or_404(db, login_id)
    email = accounts.validate_email(body.email)
    if accounts.email_taken(db, email, except_id=login.id):
        raise HTTPException(409, f"{email} already has a login.")
    if login.active and not body.active:
        login.session_epoch += 1  # disabling signs the client out now
    login.email = email
    login.name = body.name.strip()
    login.active = body.active
    db.add(login)
    db.commit()
    db.refresh(login)
    return accounts.login_out(login)


@router.post("/api/client-logins/{login_id}/password")
def reset_password(login_id: str, body: PasswordIn, db: Session = Depends(get_session)):
    """Set a new password (or generate one). The client's sessions end; share the new one with them."""
    login = _login_or_404(db, login_id)
    password = accounts.validate_password(body.password) if body.password else accounts.generate_password()
    accounts.set_password(login, password, temporary=True)
    db.add(login)
    db.commit()
    db.refresh(login)
    return accounts.login_out(login)


@router.delete("/api/client-logins/{login_id}", status_code=204)
def delete_login(login_id: str, db: Session = Depends(get_session)):
    db.delete(_login_or_404(db, login_id))
    db.commit()
