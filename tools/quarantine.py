"""See and settle the rows a dental system sent that FumiSync could not read (app.services.quarantine).

They are held, encrypted, instead of dropped: from Open Dental's webhook, NexHealth's, the read of
NexHealth's changes, and first loads. Our team is alerted (internal alerts, listed by
tools.sync_line status). Fix the reader, deploy, then replay them: they go through the same intake
as a delivery, so the line reads each appointment again and a newer change always wins. The worker
settles a replay once its changes went through, and removes what is kept past
QUARANTINE_KEEP_DAYS (14). Every command names whose rows it is about, and only reaches those:

    .venv/bin/python -m tools.quarantine list --clinic <clinic id>
    .venv/bin/python -m tools.quarantine list --dso <dso id> --state all
    .venv/bin/python -m tools.quarantine list --unattributed          # NexHealth messages naming no practice
    .venv/bin/python -m tools.quarantine show <id> --clinic <clinic id> --by "Funmi"
    .venv/bin/python -m tools.quarantine replay <id> --clinic <clinic id> --by "Funmi" --note "reader fixed in #14"
    .venv/bin/python -m tools.quarantine replay --all --clinic <clinic id> --by "Funmi" --note "reader fixed in #14"
    .venv/bin/python -m tools.quarantine drop <id> --clinic <clinic id> --by "Funmi" --note "test row from IT"
    .venv/bin/python -m tools.quarantine acknowledge --clinic <clinic id> --by "Funmi" --note "told the clinic"

show prints why a row could not be read and its shape (field names and kinds), never its values.
Every command but list is written to the audit log.
"""
import argparse
import asyncio
import sys
from uuid import UUID

from app.infrastructure.database import AsyncSessionLocal, engine
from app.services import quarantine


def _whose(args) -> quarantine.Whose:
    if args.clinic:
        return quarantine.Whose(clinic_id=args.clinic)
    if args.dso:
        return quarantine.Whose(dso_id=args.dso)
    return quarantine.Whose()


def _when(value) -> str:
    return f"{value:%Y-%m-%d %H:%M}" if value is not None else "-"


async def show_list(args) -> int:
    states = quarantine.STATES if args.state == "all" else quarantine.OPEN if args.state == "open" else (args.state,)
    async with AsyncSessionLocal() as db:
        rows = await quarantine.list_rows(db, _whose(args), states=states)
    if not rows:
        print("Nothing held.")
        return 0
    print(f"{len(rows)} row(s):\n")
    for row in rows:
        copies = f"{row.copies} cop{'y' if row.copies == 1 else 'ies'}"
        print(f"  {row.id}  {row.state}  {row.source} from {row.provider}, {copies}, {row.attempts} replay(s)")
        print(f"      arrived {_when(row.received_at)}  removed {_when(row.expires_at)}"
              + (f"  escalated {_when(row.escalated_at)}" if row.escalated_at else "")
              + (f"  settled {_when(row.settled_at)}" if row.settled_at else ""))
        print(f"      why: {row.reason}\n")
    return 0


async def run_show(args) -> int:
    async with AsyncSessionLocal() as db:
        found = await quarantine.show(db, args.id, _whose(args), by=args.by)
    if found is None:
        print("No such row for whose it was said to be.")
        return 1
    for name, value in found.items():
        print(f"  {name}: {value}")
    return 0


async def run_replay(args) -> int:
    whose = _whose(args)
    async with AsyncSessionLocal() as db:
        ids = [row.id for row in await quarantine.list_rows(db, whose, states=(quarantine.HELD,))] if args.all \
            else [args.id]
        if not ids:
            print("Nothing held.")
            return 0
        failed = 0
        for row_id in ids:
            outcome = await quarantine.replay(db, row_id, whose, by=args.by, note=args.note or "")
            failed += outcome in ("still unreadable", "failed", "not held", "expired") or outcome.startswith("not now")
            print(f"  {row_id}: {outcome}")
    return 1 if failed else 0


async def run_drop(args) -> int:
    async with AsyncSessionLocal() as db:
        dropped = await quarantine.drop(db, args.id, _whose(args), by=args.by, note=args.note)
    print("Dropped; nothing of it is kept." if dropped
          else "Not dropped: no held row with that id for whose it was said to be.")
    return 0 if dropped else 1


async def run_acknowledge(args) -> int:
    async with AsyncSessionLocal() as db:
        closed = await quarantine.acknowledge_expired(db, _whose(args), by=args.by, note=args.note or "")
    print("The alert of rows removed unread is closed." if closed else "No open alert of rows removed unread.")
    return 0 if closed else 1


def _scope(parser) -> None:
    whose = parser.add_mutually_exclusive_group(required=True)
    whose.add_argument("--clinic", type=UUID, help="the clinic's rows")
    whose.add_argument("--dso", type=UUID, help="a DSO's shared database's rows whose clinic could not be read")
    whose.add_argument("--unattributed", action="store_true", help="NexHealth messages naming no practice of ours")


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="See and settle rows FumiSync could not read.")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="the rows held (read-only)")
    _scope(listing)
    listing.add_argument("--state", default="open", choices=("open", "all") + quarantine.STATES)
    showing = commands.add_parser("show", help="why one row could not be read, and its shape (recorded)")
    showing.add_argument("id", type=UUID)
    _scope(showing)
    showing.add_argument("--by", required=True, help="who is looking")
    replaying = commands.add_parser("replay",
                                    help="send held rows through their intake again, once the reader is fixed")
    replaying.add_argument("id", type=UUID, nargs="?")
    replaying.add_argument("--all", action="store_true", help="every held row of whose they are")
    _scope(replaying)
    replaying.add_argument("--by", required=True, help="who is replaying")
    replaying.add_argument("--note", help="why now, for the audit log")
    dropping = commands.add_parser("drop", help="settle a held row that needs nothing; nothing of it is kept")
    dropping.add_argument("id", type=UUID)
    _scope(dropping)
    dropping.add_argument("--by", required=True, help="who decided")
    dropping.add_argument("--note", required=True, help="why it needs nothing, for the audit log")
    dropping.add_argument("--yes", action="store_true", help="skip the confirmation question")
    acknowledging = commands.add_parser("acknowledge", help="close the alert of rows removed unread")
    _scope(acknowledging)
    acknowledging.add_argument("--by", required=True, help="who looked at them")
    acknowledging.add_argument("--note", help="what was done, for the audit log")
    return parser


def checked(argv=None):
    """The command asked for, or None when it is not to run (drop not confirmed)."""
    found = parser()
    args = found.parse_args(argv)
    if args.command == "replay" and bool(args.id) == bool(args.all):
        found.error("replay takes one id, or --all")
    if args.command == "drop" and not args.yes:
        answer = input(f"Drop {args.id} for good (nothing of it is kept), decided by {args.by}? Type 'yes': ")
        if answer.strip().lower() != "yes":
            print("Cancelled; nothing changed.")
            return None
    return args


async def run(args) -> int:
    commands_run = {"list": show_list, "show": run_show, "replay": run_replay, "drop": run_drop,
                    "acknowledge": run_acknowledge}
    return await commands_run[args.command](args)


def main(argv=None) -> int:
    args = checked(argv)
    if args is None:
        return 1

    async def run_once():
        try:
            return await run(args)
        finally:
            await engine.dispose()

    return asyncio.run(run_once())


if __name__ == "__main__":
    sys.exit(main())
