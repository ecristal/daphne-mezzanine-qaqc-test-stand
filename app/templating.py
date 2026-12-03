from datetime import datetime
import os
from pathlib import Path
import re
import secrets
from zoneinfo import ZoneInfo

from fastapi.templating import Jinja2Templates

from . import qa, qc
from .database import SITE_CODE, SITE_NAME
from .models import VARIANTS


ROOT = Path(__file__).resolve().parent
SITE_TIMEZONE = ZoneInfo(os.environ.get("MEZZ_TIMEZONE", "UTC"))
TEMPLATES = Jinja2Templates(directory=ROOT / "templates")
TEMPLATES.env.filters["local_time"] = lambda value: value.astimezone(SITE_TIMEZONE).strftime("%d/%m/%Y · %H:%M")
TEMPLATES.env.filters["as_datetime"] = datetime.fromisoformat
CSRF_COOKIE = "mezz_pilot_csrf"
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


def render(request, template, status_code=200, **context):
    cookie = request.cookies.get(CSRF_COOKIE, "")
    token = cookie if TOKEN_PATTERN.fullmatch(cookie) else secrets.token_urlsafe(32)
    actor = getattr(request.state, "actor", None)
    response = TEMPLATES.TemplateResponse(
        request, template, {
            "site_code": SITE_CODE, "site_name": SITE_NAME, "variants": VARIANTS,
            "csrf_token": token, "latest": qa.latest, "board_status": qa.board_status, "actor": actor,
            "qc_states": qc.STATES, "qc_state": qc.state,
            "can_edit": actor is not None and actor.role != "viewer",
            **context,
        }, status_code=status_code,
    )
    if token != cookie:
        response.set_cookie(CSRF_COOKIE, token, httponly=True, samesite="strict")
    return response


def require_csrf(request, token):
    cookie = request.cookies.get(CSRF_COOKIE, "")
    if not TOKEN_PATTERN.fullmatch(token) or not secrets.compare_digest(cookie.encode(), token.encode()):
        raise qa.QaError("Vuelve a abrir el formulario antes de enviarlo.", 403)
