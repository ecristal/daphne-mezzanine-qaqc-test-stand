from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse, RedirectResponse

from . import qa
from .auth import SignInRequired, router as auth_router
from .database import SITE_CODE, create_database_engine
from .evidence_web import router as evidence_router
from .models import Site
from .qc_web import router as qc_router
from .templating import ROOT, render
from .version import VERSION
from .web import router


@asynccontextmanager
async def lifespan(app):
    engine = create_database_engine()
    try:
        with Session(engine) as db:
            if db.get(Site, SITE_CODE) is None:
                raise RuntimeError("La sede no está registrada. Ejecuta las migraciones explícitamente.")
        app.state.engine = engine
        yield
    finally:
        engine.dispose()


def create_app():
    app = FastAPI(title="DAPHNE Mezzanine QA/QC", version=VERSION, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    app.include_router(auth_router)
    app.include_router(router)
    app.include_router(qc_router)
    app.include_router(evidence_router)

    @app.exception_handler(SignInRequired)
    async def sign_in_required(request: Request, error: SignInRequired):
        return RedirectResponse(request.url_for("login_page"), status_code=303)

    @app.exception_handler(qa.QaError)
    async def qa_error(request: Request, error: qa.QaError):
        return render(request, "error.html", error.status_code, detail=str(error))

    @app.exception_handler(IntegrityError)
    async def conflict(request: Request, error: IntegrityError):
        name = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
        messages = {
            "uq_board_serial": "Ese número de serie ya está registrado.",
            "uq_lot_site_reference": "Ya existe un lote con esa referencia en esta sede.",
            "uq_qa_board_release": "La placa ya tiene una liberación registrada.",
        }
        if name not in messages:
            raise error
        return render(request, "error.html", 409, detail=messages[name])

    @app.exception_handler(RequestValidationError)
    async def invalid_form(request: Request, error: RequestValidationError):
        names = {
            "reference": "Referencia", "supplier": "Proveedor", "received_on": "Fecha de llegada",
            "quantity": "Cantidad recibida", "username": "Usuario", "password": "Contraseña", "serial": "Número de serie",
            "revision": "Revisión", "variant": "Variante", "notes": "Notas", "result": "Resultado",
            "evidence_ref": "Referencia de evidencia", "csrf_token": "Formulario",
            "daphne": "Identificador DAPHNE", "boards": "Placas", "scenarios": "Escenarios",
            "voltage_5v": "Tensión de 5 V", "voltage_2v": "Tensión del riel 2", "action": "Disposición NCR",
        }
        fields = sorted({names.get(str(issue["loc"][-1]), "Datos de la solicitud") for issue in error.errors()})
        return render(request, "error.html", 422, detail="Revisa los campos indicados.", fields=fields)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException):
        detail = "La página solicitada no existe." if error.status_code == 404 else "La solicitud no está disponible."
        return render(request, "error.html", error.status_code, detail=detail)

    @app.get("/healthz", include_in_schema=False)
    def health(request: Request):
        with Session(request.app.state.engine) as db:
            if db.get(Site, SITE_CODE) is None:
                return JSONResponse({"status": "sede no registrada"}, status_code=503)
        return {"status": "ok", "site": SITE_CODE}

    return app
