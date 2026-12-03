"""Site-local operator accounts and expiring browser sessions."""

import argparse
from datetime import datetime, timedelta, timezone
import getpass
import hashlib
import re
import secrets
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, Form, Request
from pydantic import ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse

from .database import SITE_CODE, create_database_engine, get_db
from .forms import FormFields
from .models import OperatorAccount, WebSession
from .qa import QaError
from .templating import TOKEN_PATTERN, render, require_csrf


COOKIE = "mezz_operator"
SESSION_SECONDS = 8 * 60 * 60
USERNAME_PATTERN = re.compile(r"[a-z][a-z0-9._-]{2,31}")
ROLES = ("viewer", "operator", "reviewer")
router = APIRouter()
Db = Annotated[Session, Depends(get_db)]


class SignIn(FormFields):
    model_config = ConfigDict(str_strip_whitespace=False)

    username: str = Field(max_length=32)
    password: str = Field(max_length=256, repr=False)


class SignInRequired(Exception):
    pass


def password_digest(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32).hex()


def register_operator(db, site, username, display_name, role, password):
    if not USERNAME_PATTERN.fullmatch(username) or not 1 <= len(display_name.strip()) <= 80 or role not in ROLES:
        raise ValueError("Cuenta inválida. Usa un identificador de 3 a 32 caracteres y un rol admitido.")
    if not 12 <= len(password) <= 256:
        raise ValueError("La contraseña debe tener entre 12 y 256 caracteres.")
    salt = secrets.token_bytes(16)
    db.add(OperatorAccount(
        id=uuid4(), site_code=site, username=username, display_name=display_name.strip(), role=role,
        password_hash=f"{salt.hex()}:{password_digest(password, salt)}",
    ))


def authenticate(db, username, password):
    actor = db.scalar(select(OperatorAccount).where(
        OperatorAccount.site_code == SITE_CODE, OperatorAccount.username == username,
    ))
    salt, expected = actor.password_hash.split(":") if actor else ("00" * 16, "00" * 32)
    valid = secrets.compare_digest(password_digest(password, bytes.fromhex(salt)), expected)
    return actor if valid else None


def session_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def require_operator(request: Request, db: Db):
    token = request.cookies.get(COOKIE, "")
    if TOKEN_PATTERN.fullmatch(token):
        actor = db.scalar(select(OperatorAccount).join(WebSession, WebSession.operator_id == OperatorAccount.id).where(
            WebSession.token_hash == session_hash(token), WebSession.expires_at > datetime.now(timezone.utc),
            OperatorAccount.site_code == SITE_CODE,
        ))
        if actor is not None:
            request.state.actor = actor
            return actor
    raise SignInRequired


def authorized_operator(request, *, release=False):
    actor = request.state.actor
    if actor.role == "viewer" or (release and actor.role != "reviewer"):
        raise QaError("La cuenta no tiene permiso para esta acción.", 403)
    return actor.username


@router.get("/login")
def login_page(request: Request):
    return render(request, "login.html")


@router.post("/login")
def login(request: Request, form: Annotated[SignIn, Form()], db: Db):
    require_csrf(request, form.csrf_token)
    actor = authenticate(db, form.username.strip(), form.password)
    if actor is None:
        return render(request, "login.html", 401, error="Usuario o contraseña incorrectos.")

    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    db.execute(delete(WebSession).where(WebSession.expires_at <= now))
    db.add(WebSession(token_hash=session_hash(token), operator_id=actor.id, expires_at=now + timedelta(seconds=SESSION_SECONDS)))
    db.commit()
    response = RedirectResponse(request.url_for("dashboard"), status_code=303)
    response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True, samesite="strict")
    return response


@router.post("/logout")
def logout(request: Request, form: Annotated[FormFields, Form()], db: Db):
    require_csrf(request, form.csrf_token)
    token = request.cookies.get(COOKIE, "")
    if TOKEN_PATTERN.fullmatch(token):
        db.execute(delete(WebSession).where(WebSession.token_hash == session_hash(token)))
        db.commit()
    response = RedirectResponse(request.url_for("login_page"), status_code=303)
    response.delete_cookie(COOKIE)
    return response


def main():
    parser = argparse.ArgumentParser(description="Registrar una cuenta en la sede local")
    parser.add_argument("username")
    parser.add_argument("--name", required=True)
    parser.add_argument("--role", required=True, choices=ROLES)
    args = parser.parse_args()
    password = getpass.getpass("Contraseña: ")
    if password != getpass.getpass("Repetir contraseña: "):
        parser.error("Las contraseñas deben coincidir.")
    engine = create_database_engine()
    try:
        with Session(engine) as db, db.begin():
            register_operator(db, SITE_CODE, args.username, args.name, args.role, password)
    except ValueError as exc:
        parser.error(str(exc))
    except IntegrityError:
        parser.error("La sede no está registrada o el identificador de cuenta ya existe.")
    finally:
        engine.dispose()
    print(f"Cuenta registrada en {SITE_CODE}: {args.username}")


if __name__ == "__main__":
    main()
