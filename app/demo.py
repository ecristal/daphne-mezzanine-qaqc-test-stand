"""Optional, repeatable example data for the local web pilot."""

from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import qa
from .database import SITE_CODE, create_database_engine
from .models import Lot


OPERATOR = "Operador demo"


def seed(db):
    examples = [
        ("DEMO-HD-001", "Proveedor demo A", "fd1-hd", "HD", 3, 1, "accepted"),
        ("DEMO-FBK-002", "Proveedor demo B", "fd2-vd-fbk", "FBK", 3, 2, "accepted"),
        ("DEMO-HPK-003", "Proveedor demo B", "fd2-vd-hpk", "HPK", 2, 3, "observed"),
    ]
    for reference, supplier, variant, label, size, age, result in examples:
        if db.scalar(select(Lot.id).where(Lot.site_code == SITE_CODE, Lot.reference == reference)):
            continue
        lot = qa.register_lot(
            db, SITE_CODE, reference=reference, supplier=supplier,
            received_on=date.today() - timedelta(days=age), quantity=size, operator=OPERATOR,
        )
        db.flush()
        qa.record_qa(
            db, lot, "reception", result=result, operator=OPERATOR, evidence_ref=f"DOC-{reference}",
            notes="Embalaje exterior con marcas. Revisión pendiente." if result == "observed" else "",
        )
        for index in range(1, size + 1):
            board = qa.register_board(
                db, lot, serial=f"DEMO-{label}-{index:03d}", revision="A",
                variant=variant, operator=OPERATOR,
            )
            if result == "accepted" and index <= 2:
                db.flush()
                qa.record_qa(
                    db, board, "visual", result="accepted", operator=OPERATOR,
                    evidence_ref=f"FOTO-{board.serial}",
                )
                if index == 1:
                    qa.record_qa(db, board, "release", result="accepted", operator=OPERATOR)


if __name__ == "__main__":
    engine = create_database_engine()
    try:
        with Session(engine) as session, session.begin():
            seed(session)
        print("Datos ficticios DEMO disponibles en la sede piloto.")
    finally:
        engine.dispose()
