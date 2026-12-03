import os

from fastapi import Request
from sqlalchemy import create_engine
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session


SITE_CODE = os.environ.get("MEZZ_SITE_CODE", "SEDE-PILOTO-02")
SITE_NAME = os.environ.get("MEZZ_SITE_NAME", "Sede piloto")
PILOT_DATABASE = "daphne_mezz_pilot"


def create_database_engine():
    raw_url = os.environ.get("MEZZ_DATABASE_URL")
    if raw_url:
        url = make_url(raw_url)
    elif os.environ.get("MEZZ_DB_SOCKET"):
        url = URL.create(
            "postgresql+psycopg",
            database=os.environ.get("MEZZ_DB_NAME", PILOT_DATABASE),
            query={"host": os.environ["MEZZ_DB_SOCKET"], "port": os.environ["MEZZ_DB_PORT"]},
        )
    else:
        raise RuntimeError("Define MEZZ_DATABASE_URL o inicia el banco con scripts/local.sh.")
    if url.drivername != "postgresql+psycopg":
        raise RuntimeError("MEZZ_DATABASE_URL debe usar postgresql+psycopg.")
    return create_engine(url, pool_pre_ping=True)


def get_db(request: Request):
    with Session(request.app.state.engine) as session:
        yield session
