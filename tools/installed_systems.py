"""Our team's part of a clinic's setup when its dental system is reached through a sync program on
its server (Dentrix, Eaglesoft, Dentrix Enterprise: services.installed_settings has the steps).

    .venv/bin/python -m tools.installed_systems waiting                 # read-only: every setup not finished
    .venv/bin/python -m tools.installed_systems save-key --clinic <id> --by "<your name>"
    .venv/bin/python -m tools.installed_systems book --clinic <id> --at "2026-12-18 10:00" --by "<your name>"
    .venv/bin/python -m tools.installed_systems link --clinic <id> --subdomain <s> --location <n> --by "<your name>"
    .venv/bin/python -m tools.installed_systems webhook-endpoint --url https://<api host>/webhook/practice/nexhealth
    .venv/bin/python -m tools.installed_systems subscribe --clinic <id>

save-key asks for the key without echoing it (never type it on the command line: it would stay in
the shell's history). Saved, it is emailed to the clinic's IT at once, unless the program is
installed on a session. book takes the clinic's own local time. link checks the location with
NexHealth first (its id, and that it keeps the clinic's clock), then the clinic's managers are
emailed to match its chairs, and its practice is subscribed to FumiSync's webhook. Every step goes
in the clinic's audit log, as FumiSync support.

webhook-endpoint registers FumiSync's one webhook address with NexHealth, once (owner, 2026-12-16:
changes and our bookings' results come by webhook). It shows the endpoint's id and secret this once:
put them in NEXHEALTH_WEBHOOK_ENDPOINT_ID and NEXHEALTH_WEBHOOK_SECRET (Render / .env), never
anywhere else. subscribe makes a linked clinic's subscriptions again (one per event, skipping those
it has), e.g. for clinics linked before the endpoint was set.

Our team hears of what to do through internal alerts (tools.sync_line status): each closes once
its step is done here.
"""
import argparse
import asyncio
import getpass
import sys
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select

from app.config import settings
from app.infrastructure import line_queue
from app.infrastructure.database import AsyncSessionLocal, engine
from app.integrations.practice.nexhealth.client import NexHealthApi, create_webhook_endpoint, webhook_endpoints
from app.integrations.practice.registry import practice_system_name
from app.models.entities import PracticeInstall, RegisteredClinics
from app.security.encryption import encrypt_secret
from app.services import first_load, installed_settings, sync_alerts
from app.services.audit_logs import record_event, support
from app.services.clinic_connections import PRACTICE, connection_for, encrypted
from app.services.clinic_health import KEYS_REJECTED
from app.services.clinic_line import restart_after_new_keys
from app.services.clinic_time import same_clock, zone


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _clinic(db, clinic_id: UUID) -> tuple[RegisteredClinics, PracticeInstall] | None:
    clinic = await db.get(RegisteredClinics, clinic_id, populate_existing=True, with_for_update=True)
    if clinic is None:
        print("No such clinic.")
        return None
    install = await db.scalar(select(PracticeInstall).where(PracticeInstall.clinic_id == clinic_id))
    if install is None:
        print(f"{clinic.clinic_name}'s dental system ({practice_system_name(clinic)}) is not installed on its server.")
        return None
    return clinic, install


def _when(moment: datetime | None, tz: str | None) -> str:
    if moment is None:
        return "-"
    return moment.astimezone(zone(tz)).strftime("%d %b %Y %H:%M") + f" ({tz or 'UTC'})"


async def show_waiting() -> int:
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(RegisteredClinics, PracticeInstall)
                                 .join(PracticeInstall, PracticeInstall.clinic_id == RegisteredClinics.id)
                                 .order_by(PracticeInstall.created_at))).all()
        shown = 0
        for clinic, install in rows:
            stage = installed_settings.stage_of(clinic, install)
            if stage == installed_settings.LIVE:
                continue
            shown += 1
            tz = clinic.clinic_timezone
            needs = {
                installed_settings.INSTALL: "a key" if not install.key_saved_at else "its IT to install, then link",
                installed_settings.BOOKED: ("a key and a session" if not install.key_saved_at and not install.session_at
                                            else "a key" if not install.key_saved_at
                                            else "a session" if not install.session_at
                                            else "the session, then link"),
                installed_settings.CHAIRS: "the clinic to match its chairs",
            }[stage]
            print(f"{clinic.clinic_name}  {clinic.id}  {practice_system_name(clinic)}  {'off' if clinic.is_disabled else 'on'}")
            print(f"  stage {stage}: waits for {needs}")
            print(f"  installer {install.installer}  IT {installed_settings._it(install)}")
            print(f"  registered {_when(install.created_at, tz)}  key {_when(install.key_saved_at, tz)}  "
                  f"emailed {_when(install.key_emailed_at, tz)}")
            print(f"  session asked {_when(install.session_asked_at, tz)}  booked for {_when(install.session_at, tz)}  "
                  f"linked {_when(install.linked_at, tz)}")
        if not shown:
            print("Every setup is finished.")
    return 0


async def save_key(args) -> int:
    key = getpass.getpass("Install key (not shown): ").strip()
    if not key or len(key) > 200:
        print("No key saved: it must be 1 to 200 characters.")
        return 1
    async with AsyncSessionLocal() as db:
        found = await _clinic(db, args.clinic)
        if found is None:
            return 1
        clinic, install = found
        install.install_key, install.key_saved_at = encrypt_secret(key), _now()
        emailed = False
        if not installed_settings.on_a_session(clinic, install) and not args.no_email:
            emailed = await installed_settings.queue_key_email(db, clinic, install, sender=None)
        record_event(db, by=support(args.by), action="install_key_saved", category="settings",
                     summary="FumiSync's team saved the server's install key"
                             + (f" and emailed it to {install.it_name} ({install.it_email})" if emailed else ""),
                     clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
        await db.commit()
        await sync_alerts.resolve_codes(db, clinic, (installed_settings.KEY_NEEDED, installed_settings.NEW_KEY_ASKED))
        name, it = clinic.clinic_name, installed_settings._it(install)
    if emailed:
        await line_queue.ring_account_emails()
    print(f"Saved {name}'s install key." + (f" Emailed to {it}." if emailed else
                                            " Not emailed: it shows on the clinic's settings page."))
    return 0


async def book(args) -> int:
    try:
        local = datetime.fromisoformat(args.at)
    except ValueError:
        print('--at must look like "2026-12-18 10:00" (the clinic\'s own time).')
        return 1
    async with AsyncSessionLocal() as db:
        found = await _clinic(db, args.clinic)
        if found is None:
            return 1
        clinic, install = found
        at = local.replace(tzinfo=zone(clinic.clinic_timezone)).astimezone(timezone.utc)
        install.session_at = at
        install.session_asked_at = install.session_asked_at or _now()
        record_event(db, by=support(args.by), action="install_session_booked", category="settings",
                     summary=f"FumiSync's team booked the install session for {_when(at, clinic.clinic_timezone)}",
                     clinic_id=clinic.id, entity_type="clinic", entity_id=clinic.id)
        await db.commit()
        await sync_alerts.resolve_codes(db, clinic, (installed_settings.SESSION_ASKED,))
        print(f"Booked {clinic.clinic_name}'s session for {_when(at, clinic.clinic_timezone)}.")
    return 0


async def link(args) -> int:
    keys = {"subdomain": args.subdomain.strip(), "location_id": str(args.location)}
    async with AsyncSessionLocal() as db:
        found = await _clinic(db, args.clinic)
        if found is None:
            return 1
        clinic, install = found
        system, tz = practice_system_name(clinic), clinic.clinic_timezone
        await db.commit()  # nothing waits on NexHealth inside a transaction
        api = NexHealthApi(clinic, keys, system=system, allow_switched_off=True)
        try:
            location = await api.location(read_tries=2, timeout=15.0)
            status = await api.sync_status()
        except Exception as exc:
            print(f"Not linked: {system} could not be read there ({type(exc).__name__}: {exc}).")
            return 1
        if str(location.get("id")) != keys["location_id"]:
            print("Not linked: NexHealth answered with another location.")
            return 1
        if not same_clock(location.get("tz"), tz):
            print(f"Not linked: the location keeps time in {location.get('tz')}, the clinic in {tz}. "
                  "Fix one of them first: every booking would be off.")
            return 1
        print(f"Location {location.get('name')!r}  tz {location.get('tz')}  "
              f"insert_appt_client {location.get('insert_appt_client')}  map_by_operatory {location.get('map_by_operatory')}")
        for row in status:
            print(f"  sync: read {row.get('read_status')}  write {row.get('write_status')}  "
                  f"last read {row.get('last_sync_time') or row.get('read_status_updated_at')}")

        found = await _clinic(db, args.clinic)
        if found is None:
            return 1
        clinic, install = found
        taken = await db.scalar(select(PracticeInstall).where(
            PracticeInstall.subdomain == keys["subdomain"], PracticeInstall.location_id == args.location,
            PracticeInstall.clinic_id != clinic.id))
        if taken is not None:
            await db.commit()
            print("Not linked: another clinic is linked to that location already.")
            return 1
        actor = support(args.by)
        practice = connection_for(clinic, PRACTICE)
        practice.credentials = encrypted(keys)
        install.subdomain, install.location_id = keys["subdomain"], args.location
        practice.keys_changed_at, practice.keys_changed_by = _now(), None
        first_link = install.linked_at is None
        install.linked_at = _now()
        if first_link:
            await installed_settings.linked(db, clinic, install, by=actor)
        else:
            record_event(db, by=actor, action="dental_server_connected", category="settings",
                         summary=f"Connected the clinic's {system} server again", clinic_id=clinic.id,
                         entity_type="clinic", entity_id=clinic.id)
        # Linked again (a new server): a first load or a line waiting for the connection goes on.
        start = installed_settings.chairs_matched(clinic) and await first_load.keys_saved(db, clinic)
        waiting = clinic.od_health_status == KEYS_REJECTED
        if waiting:
            restart_after_new_keys(db, clinic, by=actor)
        await db.commit()
        await sync_alerts.resolve_codes(db, clinic, (installed_settings.KEY_NEEDED,))
        name = clinic.clinic_name
    await line_queue.ring_account_emails()
    if waiting:
        await line_queue.wake_clinic(clinic.id)
    if start:
        await line_queue.ring_first_load(clinic.id)
    print(f"Linked {name}." + (" Its managers are emailed to match its chairs." if first_link else ""))
    await _subscribe(args.clinic)
    return 0


# Each practice's events FumiSync's endpoint is sent: its changes, and what became of our bookings.
SUBSCRIPTIONS = (("Appointment", "appointment_created"), ("Appointment", "appointment_updated"),
                 ("Appointment", "appointment_insertion"))


def _endpoint_id() -> int | None:
    value = settings.nexhealth_webhook_endpoint_id.strip()
    return int(value) if value.isdigit() else None


async def _subscribe(clinic_id: UUID) -> bool:
    """The clinic's practice subscribed to FumiSync's endpoint: each event it is not subscribed to
    yet. False when it could not be done; the 30-minute read still brings its changes."""
    endpoint = _endpoint_id()
    if endpoint is None:
        print("Not subscribed: NEXHEALTH_WEBHOOK_ENDPOINT_ID is not set (run webhook-endpoint once). Its changes "
              "come only from the 30-minute read until it is, then run subscribe.")
        return False
    async with AsyncSessionLocal() as db:
        found = await _clinic(db, clinic_id)
        if found is None:
            return False
        clinic, install = found
        keys = {"subdomain": install.subdomain or "", "location_id": str(install.location_id or "")}
        system = practice_system_name(clinic)
        await db.commit()
        if not install.subdomain or not install.location_id:
            print("Not subscribed: the clinic is not linked yet.")
            return False
        api = NexHealthApi(clinic, keys, system=system, allow_switched_off=True)
        try:
            have = {(row.get("resource_type"), row.get("event")) for row in await api.subscriptions(endpoint)
                    if row.get("active") is not False}
            made = []
            for resource_type, event in SUBSCRIPTIONS:
                if (resource_type, event) not in have:
                    await api.subscribe(endpoint, resource_type=resource_type, event=event)
                    made.append(event)
        except Exception as exc:
            print(f"Not subscribed ({type(exc).__name__}: {exc}). Run subscribe again; the 30-minute read brings "
                  "its changes meanwhile.")
            return False
        found = await _clinic(db, clinic_id)
        if found is None:
            return False
        found[1].subscribed_at = _now()
        await db.commit()
    print(f"Subscribed {install.subdomain} to FumiSync's webhook"
          + (f": {', '.join(made)}." if made else " (it already was)."))
    return True


async def subscribe(args) -> int:
    return 0 if await _subscribe(args.clinic) else 1


async def make_endpoint(args) -> int:
    url = args.url.strip()
    if not url.startswith("https://") or not url.rstrip("/").endswith("/webhook/practice/nexhealth"):
        print("The address must be https://<FumiSync's API host>/webhook/practice/nexhealth.")
        return 1
    try:
        existing = [row for row in await webhook_endpoints() if (row.get("target_url") or "").rstrip("/") == url.rstrip("/")]
        if existing and not args.again:
            print(f"An endpoint for that address exists already (id {existing[0].get('id')}). Its secret was shown "
                  "when it was made; to make a new one, run this again with --again (then subscribe every clinic again).")
            return 1
        made = await create_webhook_endpoint(url)
    except Exception as exc:
        print(f"Not made ({type(exc).__name__}: {exc}).")
        return 1
    print(f"Made. Put these in Render (and .env where you test), then restart:\n"
          f"  NEXHEALTH_WEBHOOK_ENDPOINT_ID={made.get('id')}\n"
          f"  NEXHEALTH_WEBHOOK_SECRET={made.get('secret_key')}\n"
          "The secret is not shown again. Then run subscribe for each linked clinic.")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Our team's part of an installed dental system's setup.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("waiting", help="every setup not finished, and what it waits for (read-only)")
    key = commands.add_parser("save-key", help="save the server's install key (asked for, not shown)")
    key.add_argument("--clinic", type=UUID, required=True)
    key.add_argument("--no-email", action="store_true", help="do not email it to the clinic's IT")
    key.add_argument("--by", required=True, help="who in our team (kept in the audit log)")
    session = commands.add_parser("book", help="the install session's time, in the clinic's own time")
    session.add_argument("--clinic", type=UUID, required=True)
    session.add_argument("--at", required=True, help='e.g. "2026-12-18 10:00"')
    session.add_argument("--by", required=True, help="who in our team (kept in the audit log)")
    connect = commands.add_parser("link", help="link the clinic to its location, checked first")
    connect.add_argument("--clinic", type=UUID, required=True)
    connect.add_argument("--subdomain", required=True, help="the institution's subdomain")
    connect.add_argument("--location", type=int, required=True, help="the location id")
    connect.add_argument("--by", required=True, help="who in our team (kept in the audit log)")
    endpoint = commands.add_parser("webhook-endpoint", help="register FumiSync's webhook address with NexHealth, once")
    endpoint.add_argument("--url", required=True, help="https://<api host>/webhook/practice/nexhealth")
    endpoint.add_argument("--again", action="store_true", help="make a new one though one exists for the address")
    sub = commands.add_parser("subscribe", help="subscribe a linked clinic's practice to the webhook")
    sub.add_argument("--clinic", type=UUID, required=True)
    args = parser.parse_args(argv)
    if args.command not in ("waiting", "webhook-endpoint", "subscribe") and not args.by.strip():
        parser.error("--by must name who is doing this")
    if args.command == "link" and (args.location <= 0 or not args.subdomain.strip()):
        parser.error("--subdomain and a positive --location are required")

    async def run():
        try:
            if args.command == "waiting":
                return await show_waiting()
            if args.command == "save-key":
                return await save_key(args)
            if args.command == "book":
                return await book(args)
            if args.command == "webhook-endpoint":
                return await make_endpoint(args)
            if args.command == "subscribe":
                return await subscribe(args)
            return await link(args)
        finally:
            await engine.dispose()

    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
