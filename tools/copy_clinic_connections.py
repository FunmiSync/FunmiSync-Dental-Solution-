"""Copy clinic keys still only in registered_clinics into clinic_integrations.

Migration f4a100000007 copies every clinic's keys when it runs. Migrations run before the
deploy, so a clinic the previous code registers in between keeps its keys only in the old
columns, and the new code would find it without connections (its webhooks refused, its line
waiting for keys). Run this once the new code is live; the deploy order is

    alembic upgrade head  ->  deploy  ->  python -m tools.copy_clinic_connections --apply

It runs the migration's own copy, which skips clinics that already have their connections, so
it is safe to run again. Without --apply it only says how many it would copy.
"""
import argparse
import importlib.util
import json
from pathlib import Path

from sqlalchemy import text

MIGRATION = Path(__file__).resolve().parents[1] / "alembic/versions/f4a100000007_clinic_integrations.py"


def migration_copy() -> tuple[str, str]:
    """The migration's two copy statements (dental system, CRM), read from the migration itself
    so the two never drift apart."""
    spec = importlib.util.spec_from_file_location("clinic_integrations_revision", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.COPY_PRACTICE, module.COPY_CRM


def copy_connections(db) -> dict[str, int]:
    """Copy what is missing; how many connections of each kind were copied. The caller commits."""
    practice, crm = migration_copy()
    return {"practice": db.execute(text(practice)).rowcount, "crm": db.execute(text(crm)).rowcount}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="copy them (otherwise only count them)")
    args = parser.parse_args()
    from app.infrastructure.database import SyncSessionLocal
    db = SyncSessionLocal()
    try:
        copied = copy_connections(db)
        print(json.dumps({"mode": "apply" if args.apply else "dry-run", "copied": copied}, sort_keys=True))
        db.commit() if args.apply else db.rollback()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
