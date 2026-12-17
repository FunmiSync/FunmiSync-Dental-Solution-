"""See and resolve, by hand, outside actions whose outcome is unknown.

When ToroForge or a dental system does not answer, the app parks the action and refuses to repeat
it until what really happened is known. The worker finds that out by itself (owner, 2026-12-09: no
command to run): every few minutes it asks the provider, read-only, and settles what is clear
(app.infrastructure.workers.stuck_actions). What it cannot tell raises an alert for our team; check
the provider, then record the answer here. Every resolution is written to the audit log.

    .venv/bin/python -m tools.stuck_operations list
    .venv/bin/python -m tools.stuck_operations resolve <id> --happened --set AptNum=123 --by "Funmi" --note "seen in OpenDental"
    .venv/bin/python -m tools.stuck_operations resolve <id> --not-done --by "Funmi" --note "no payment in ToroForge"

Values needed with --happened (read them off the provider):
    appointment_create: AptNum     patient_create: PatNum         funding_start: TX_ID
    crm_contact_create: contact_ref                               crm_appointment_create: appointment_ref
    commslog, popup: nothing extra
"""
import argparse
import asyncio
import sys
from uuid import UUID

from app.infrastructure.database import AsyncSessionLocal, engine
from app.services import reconciliation_service as reconciliation
from app.services.errors import ServiceError


def format_age(age) -> str:
    minutes = int(age.total_seconds() // 60)
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes // 60
    return f"{hours} h" if hours < 48 else f"{hours // 24} days"


async def show_list() -> int:
    async with AsyncSessionLocal() as db:
        items = await reconciliation.list_unknown_outcomes(db)
    if not items:
        print("Nothing is stuck. Every outside action has a known outcome.")
        return 0
    print(f"{len(items)} action(s) with an unknown outcome:\n")
    for item in items:
        flag = "  (started recently; may still be running)" if item.may_still_be_running else ""
        print(f"  {item.id}  {item.action}  {item.state}, {format_age(item.age)} old{flag}")
        for name, value in item.context.items():
            print(f"      {name}: {value}")
        if item.checked_at is not None and item.next_check_at is not None:
            print(f"      last asked automatically {item.checked_at:%Y-%m-%d %H:%M} UTC; "
                  f"asked again from {item.next_check_at:%Y-%m-%d %H:%M} UTC")
        print(f"      check: {item.where_to_check}\n")
    print("Resolve each with: python -m tools.stuck_operations resolve <id> --happened|--not-done --by <name>")
    return 0


async def run_resolve(args) -> int:
    fields = {}
    for pair in args.set or []:
        name, separator, value = pair.partition("=")
        if not separator:
            print(f"--set expects NAME=VALUE, got '{pair}'")
            return 2
        fields[name.strip()] = value.strip()
    async with AsyncSessionLocal() as db:
        try:
            summary = await reconciliation.resolve(
                db, args.id, happened=args.happened, resolved_by=args.by, note=args.note or "",
                fields=fields, force=args.force)
        except ServiceError as exc:
            await db.rollback()
            print(f"Not resolved: {exc.detail}")
            return 1
    print(summary)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="See and resolve outside actions whose outcome is unknown.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="show every stuck action")
    resolve = commands.add_parser("resolve", help="record what the provider shows for one action")
    resolve.add_argument("id", type=UUID)
    outcome = resolve.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--happened", action="store_true", help="the provider shows the action took place")
    outcome.add_argument("--not-done", dest="happened", action="store_false", help="the provider shows it did not")
    resolve.add_argument("--set", action="append", metavar="NAME=VALUE", help="value read off the provider, e.g. TX_ID=abc")
    resolve.add_argument("--by", required=True, help="who checked the provider")
    resolve.add_argument("--note", help="what you saw, for the audit log")
    resolve.add_argument("--force", action="store_true", help="resolve even if the call started under 10 minutes ago")
    resolve.add_argument("--yes", action="store_true", help="skip the confirmation question")
    args = parser.parse_args(argv)

    if args.command == "resolve" and not args.yes:
        outcome_text = "HAPPENED at the provider" if args.happened else "did NOT happen at the provider"
        answer = input(f"Record {args.id} as {outcome_text}, checked by {args.by}? Type 'yes' to continue: ")
        if answer.strip().lower() != "yes":
            print("Cancelled; nothing changed.")
            return 1

    async def run():
        try:
            if args.command == "list":
                return await show_list()
            return await run_resolve(args)
        finally:
            await engine.dispose()

    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
