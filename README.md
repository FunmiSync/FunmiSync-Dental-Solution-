# FumiSync Backend

FumiSync is a healthcare operations backend for clinics and dental service organizations (DSOs). It connects workspace management, CRM/PMS-style workflow sync, audit logs, and wallet billing (top-ups paid through ToroForge) into one API.

Live frontend demo: https://fumisync-project.vercel.app/

## What This Backend Does

- Registers users, DSOs, standalone clinics, and DSO-managed clinics.
- Manages workspace and team access with role-based authorization.
- Receives CRM/PMS webhook events and records sync activity.
- Exposes sync logs for clinic and DSO operations teams.
- Issues FumiSync wallets (a name and a balance in FumiSync's ledger) for clinics and DSO treasuries.
- Handles top-ups through ToroForge (paid into FumiSync's project wallet), ledger entries, and DSO-to-clinic transfers.
- Supports a wallet-based premium service model where billable actions such as eligibility checks, patient messaging, appointment reminders, and AI-assisted calls can be metered and debited from funded clinic wallets.

## Architecture

FumiSync connects a clinic's CRM (GoHighLevel today; HubSpot, Salesforce next) to its dental
system (OpenDental today; others next). Each vendor names and does things its own way, so the
app is built as **one core with an adapter per vendor** (ports and adapters), inside the MVC layers:

```txt
CRM webhook  /webhook/<crm>/<clinic id>
  |
  |-- controllers/webhooks      the CRM name in the URL picks its CRM adapter
  |-- integrations/crm/<crm>    checks the sender, reads the CRM's payload -> AppointmentChange
  |-- services                  the core: per-clinic line (clinic_line), booking rules, journal, alerts
  |-- infrastructure/workers    a job: session, the clinic's lock, the turn loop (line_queue rings it)
  |-- integrations/practice/<system>   the core's actions in the dental system's language
  |
dental system API
```

- **Ports** (`integrations/crm/ports.py`, `integrations/practice/ports.py`) say what the core needs
  from any CRM or dental system, in the core's words.
- **Adapters** (`integrations/crm/ghl/`, `integrations/practice/opendental/`) translate: GoHighLevel's
  `event_id` and `calendar_id`, OpenDental's `PatNum`, `Op` and 5-minute `Pattern` exist only there.
- **Registries** pick a clinic's adapters; the core never imports a vendor folder
  (`tests/test_mvc_architecture.py` fails if it does).
- **Accepting a webhook is all or nothing:** the event, its sync log and its place in the line
  are saved in one commit, and only then is the job queued. The CRM's payload is stored once,
  on the event; the sync-log detail view reads it from there.
- **Who commits what:** each line outcome commits its own event, sync log and alert; clinic
  health is recorded once per event by the line, never by a call to the dental system; the
  operation journal commits only its own rows and refuses to start while other changes are pending.
- **Shared** by every vendor: one HTTP client with retries and a circuit breaker
  (`infrastructure/http_client.py`; every call reports back to the breaker or frees its trial
  slot, even when cancelled or unreadable, so the breaker always recovers). One client per
  event loop, so calls reuse open connections (at most 50, 10 kept idle for 30 s); the API
  closes it when it stops and each worker job as it ends. It keeps no cookies, so nothing one
  clinic's answer sets travels with another clinic's request. A read is tried again after a
  random wait under a ceiling that doubles (up to 1, 2, 4, 8 s), so workers that failed together
  do not come back together, or after as long as the system asks (`Retry-After`, in seconds or
  as a date); never more than 20 s of waiting in all, after which the caller decides (a clinic's
  line pauses and tries later), the same failure kinds (`domain/errors.py`), the per-clinic
  line, the operation journal, alerts and notifications, sync logs and billing.

### Adding a CRM or a dental system

1. Create `app/integrations/crm/<name>/` (or `practice/<name>/`): a client that calls
   `call_provider` with the vendor's own error subclasses, and an adapter implementing the port.
2. List the adapter in the registry (`crm/registry.py` or `practice/registry.py`), under the name
   the registration form sends (`crm_type` or `emr_type`). A dental system's adapter class has its
   `name` as staff know it and `for_clinic(clinic, keys)`.
3. Name its credentials in `services/clinic_connections.CREDENTIAL_NAMES`: they are saved in the
   clinic's `clinic_integrations` row, not in new columns.
4. Write its adapter tests like `tests/test_crm_adapters.py` or `tests/test_practice_adapters.py`.

Each clinic chooses its CRM and its dental system when it is registered (`crm_type` and
`emr_type` on the clinic form, `POST /clinics/` and `POST /clinics/dso/{dso_id}`), and both are
saved on its `clinic_integrations` rows (`provider`). Nothing in the core names a CRM or a dental
system: the adapter and every name shown to people ("won't sync to OpenDental") come from what the
clinic chose: in the bell, the settings page, the DSO's clinic list, the alert emails, the sync-log
directions ("GoHighLevel -> OpenDental") and the audit log. The frontend offers only the systems
listed in the registries, so the backend takes
the form's choice as it comes; a system without an adapter keeps its registered name in messages,
and its events cannot sync (`LookupError`, our team's dead queue). Clinics registered before they
could choose are OpenDental, the only system then (`clinic_connections.OLD_CLINICS_DENTAL_SYSTEM`).

The webhook route, the line, retries, the dead queue, alerts and sync logs need no change.
A CRM's webhook URL is `/webhook/<adapter name>/<clinic id>`. A CRM adapter also answers
`account_timezone` (the timezone its account keeps appointment times in, or `None` if the CRM
cannot say), which registration checks against the clinic's timezone. Its `check_sender` gets
the clinic's webhook secret as saved (encrypted) and raises unless the request carries it. Only
the current secret works: a rotation stops the old one at once. A dental system's adapter answers
`check_keys`, which the settings page calls before saving new keys.

## Technology Stack

- Python 3.11+
- FastAPI
- SQLAlchemy
- Alembic
- PostgreSQL
- Redis/RQ-ready infrastructure
- Pydantic v2
- HTTPX async clients
- JWT authentication
- ToroForge/Toronet API integrations

## Repository Structure

```txt
.
|-- main.py                         # FastAPI app entrypoint
|-- requirements.txt                # Python dependencies
|-- app/
|   |-- config.py                   # Environment-backed settings
|   |-- controllers/                # HTTP routes (auth, registration, workspaces, sync, billing)
|   |-- models/entities.py          # Canonical SQLAlchemy models and enums
|   |-- schemas/api.py              # API input/output schemas (JSON presentation boundary)
|   |-- services/                   # Application workflows and billing services
|   |-- security/                   # JWT, CSRF, encryption, RBAC, webhook verification
|   |-- domain/                     # The core's own vocabulary (shared failure kinds)
|   |-- integrations/               # One folder per vendor: crm/ghl, practice/opendental; ports, registries
|   |-- infrastructure/             # Database, Redis/cache, queue, email, HTTP client, workers
|-- alembic/                        # Database migrations
|-- tests/                          # Contract, behavior and MVC compatibility checks
|-- tools/                          # Offline contract inspection and DOCX generation
|-- docs/                           # Contract snapshots and the master teaching guide
|-- api/, auth/, billing/, core/, infra/, caches/, sdk/, workers/
                                   # Compatibility modules; edit canonical files in app/
```

The backend uses an MVC-oriented API layout with services: controllers handle HTTP,
models describe persistence, and schemas define the JSON presentation contract.
Each layer has one job, and `tests/test_mvc_architecture.py` enforces the rules:

| Layer | Owns | Must not |
|---|---|---|
| `controllers/` | Route signature, auth guards, calling one service, shaping the response | Query or commit the database session; import another router module |
| `security/` | Request guards that raise `HTTPException` (RBAC, wallet access, CSRF, JWT) | Business workflows |
| `services/` | Business rules, transactions, cache invalidation, provider calls through ports | Raise `HTTPException`; import controllers; import a vendor folder |
| `integrations/` | One vendor's language: its client, payloads and the adapter implementing a port | Business rules shared by every vendor |
| `models/`, `schemas/` | Tables and JSON shapes | Workflow logic |

Services report expected failures by raising an error from `app/services/errors.py`
(`NotFound`, `PermissionDenied`, `InvalidRequest`, ...). `app/controllers/errors.py`
turns it into the HTTP status and `{"detail": ...}` body, so a route usually looks like:

```python
@router.post("/accept", status_code=status.HTTP_201_CREATED)
async def accept_invite(payload: accept_invite_request, current_user: Users = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    return invite_service.accept_invite(db, token=payload.token, user=current_user)
```

### Async database and I/O

The API and the background worker are fully async:

- **Database:** SQLAlchemy `AsyncSession` on `asyncpg` (`app/infrastructure/database.py`).
  Write queries as `await db.scalar(select(Model).where(...))`; the legacy `db.query()` API
  is not available on an async session, and a test rejects it in `app/`. Alembic migrations
  and `tools/` keep a separate synchronous engine (`psycopg2`).
- **Supabase:** SSL is required, and prepared-statement caching is disabled so the same
  settings work on the direct connection or session pooler (port 5432) and the transaction
  pooler (port 6543). Nothing relies on a PostgreSQL session lasting past its transaction:
  the clinic lock (`app/infrastructure/clinic_lock.py`) is a transaction lock held in a
  transaction that stays open for the whole turn, because the transaction pooler hands a
  connection a server session only for one transaction at a time.
- **Redis:** caches, rate limits and live-update pub/sub use the async client. RQ has no async
  client, so jobs are enqueued through `run_in_threadpool`.
- **CPU-heavy or blocking libraries:** bcrypt and Google token verification run in
  `run_in_threadpool` so they never freeze the event loop.
- **Background jobs:** each RQ job runs in its own event loop, so it opens a job-scoped session
  with `worker_session()` instead of the shared pool.
- **Dashboard caches** (sync-log pages, the DSO clinic list, and since Codex review #5 the billing
  and team pages) go through `app/infrastructure/cache/versioned.py`. The billing and team pages
  used to write their result after the rebuild with no version: a change saved while a page was
  being rebuilt was then hidden behind the old page until its TTL ran out. Now the version is read
  first, so such a page is written under a version that is already old and never read. Each clinic and DSO has a version number in Redis that
  is part of every cached key; a change adds one to it (a single `INCR`, never a `SCAN`), and the
  old entries expire on their TTL. When an entry is missing, one request rebuilds it while the
  others wait up to 3 seconds for its result instead of running the same queries. The rebuild's
  lock is released by a small Lua script that deletes it only if it is still that request's, in
  one step, so a request whose lock expired never frees the next builder's.

Two async rules to remember:

1. **Committed objects keep their values** (`expire_on_commit=False`); call
   `await db.refresh(obj)` when you need fresh database state.
2. **A rollback expires every row loaded in that transaction**, and reading an expired
   attribute raises `MissingGreenlet` instead of silently reloading. `ExternalOperations`
   rolls back when a provider call fails, so code that keeps using a row afterwards calls
   `await reload_expired(db, row)` first, or captures values such as ids beforehand. It reloads
   the row's columns and the rows loaded with it (a clinic's `integrations`), so
   `clinic.connection(...)` can be read after it.

### Resolving stuck provider actions

Every outside write (a booking, a patient, a top-up start) is written down in the
operation journal before it is sent, and a failed one is sorted by whether the provider could
have acted on it:

| What happened | Recorded as | Next attempt |
| --- | --- | --- |
| **Never sent**: our circuit breaker blocked it, or no connection could be opened | Not sent (retired) | Goes out straight away. A funding start is marked failed, so a new one can start. A funding start is also failed when ToroForge does not answer it (*A top-up nobody confirms*) |
| **Refused**: the provider answered no (a refused payment start) | Failed | The same request is never sent again (409); a new attempt with different details is |
| **Said no to this try**: a CRM or dental system refused it (400, 404, 422) or refused the keys (401, 403), so it did nothing (Codex review #5, 2026-12-09) | Not done (retired, `refused:<reason>`) | Goes out again once the clinic sets it right (a calendar, a key): it was never "unknown", so it never waits for a person |
| **Unknown**: sent, then no clear answer (timed out waiting, connection dropped, 5xx) | Outcome unknown | Nothing is sent until a read of the provider, or a person, settles whether it happened |

A booking that timed out is looked for in the dental system before it is ever made again. If
it is not in the chair and time it was booked for, staff may have moved it, so all of the
patient's appointments are read (OpenDental API 21.4 or later). It counts as not made only when
none of them was entered since the booking was sent, allowing an hour for clock differences and
leaving out appointments this app booked itself. Otherwise a person checks with
`tools.stuck_operations`, and nothing is booked twice.

For an unknown outcome the app refuses to repeat the action, so a retry can never pay or book
twice. Check the provider, then record what really happened (every resolution goes to the
audit log):

```bash
.venv/bin/python -m tools.stuck_operations list
.venv/bin/python -m tools.stuck_operations resolve <id> --happened --set TX_ID=<from ToroForge> --by "<your name>"
.venv/bin/python -m tools.stuck_operations resolve <id> --not-done --by "<your name>" --note "<what you checked>"
```

`--happened` reuses the provider's result (for a top-up start, ToroForge's `TX_ID`);
`--not-done` closes the action so the next attempt calls the provider again. Actions that started
less than 10 minutes ago may still be running and need `--force`. A `PatNum` or `AptNum` must be
OpenDental's number as shown there, plain digits above 0 (the rule OpenDental's own answers
follow, `app/domain/ids.py`); a typo such as `0` or `-12` is refused, never recorded as confirmed.

Most cases resolve themselves, with no command to run (owner, 2026-12-09). The worker asks the
providers (read-only) and records the answer through the same `resolve`, with `automatic check` as
the resolver in the audit log: the recovery sweep rings its job (`workers/stuck_actions.py`) every
few minutes while anything is stuck. What it cannot tell is left for a person, with the commands
above.

A wallets' job that could not settle the top-ups at all (the database gone as it picked them, say)
fails, and the queue keeps it among its failed jobs for a day (review, 2026-12-17). Before, it
logged the trouble and answered `{"status": "settled"}`, so the queue showed a job that had done its
work while no top-up was being added or closed. It still settles the funding starts first (what
those came to is in its error log line), and the next sweep rings a new job as always. One top-up's
own trouble (ToroForge not answering about it) does not fail the job: it is counted (`top-up error`)
and asked about again on the next run.

| Action | Counts as done when | Counts as not done when (after 1 hour; 10 minutes for OpenDental) |
| --- | --- | --- |
| Top-up start | ToroForge has exactly one unlinked payment of that amount for the wallet | ToroForge has none |
| OpenDental patient | the patient row already has a PatNum, or exactly one OpenDental patient has the same name and birth date | OpenDental has no patient with that last name and birth date |
| OpenDental appointment | exactly one appointment for that patient at that time in that operatory | none |
| CRM contact or booking (`crm_contact_create`, `crm_appointment_create`) | settled by the clinic's line itself when the change next runs; otherwise a person: `--set contact_ref=` or `--set appointment_ref=` the CRM's id | the same |

Anything else is left for a person: several matches, a near match (for example a different
amount), a provider error, comm logs and popups, and OpenDental actions started before request
details were kept. Before that time, "nothing found yet" waits for the next run. Requests are kept
encrypted in `external_operations.request_encrypted` until the result is applied.

The CRM worker does not wait for the worker's checks on OpenDental bookings and patients: when an event
reaches one whose earlier attempt timed out, it applies the same rule first (found: reuse it;
missing for 10 minutes: create it; otherwise wait or leave it for a person). A patient is looked
for by the details that attempt sent, kept in the journal, never by the CRM's latest: a surname
corrected in the meantime would not find the patient it added, who would be added twice. Once
that attempt is settled as not done, today's details are matched and, if need be, added. When the
journal already knows the number an earlier attempt got (OpenDental answered, but the worker
stopped before our row was linked), bookings and patients take that number before anything else.

### CRM events: one line per clinic

The webhook saves each CRM event in `inbound_events` as `queued`, then queues a job that only
says "this clinic has something waiting". The worker that runs it takes the clinic's PostgreSQL
lock and sends the clinic's waiting events to OpenDental **oldest first**, 20 per turn, then lets
other clinics have the worker. The rules are `app/services/clinic_line.py`; the job is
`app/infrastructure/workers/appointments.py`; `app/infrastructure/line_queue.py` queues it. Postgres holds
the line and Redis is only the doorbell, so a lost or repeated job cannot lose or double an event.
If the job cannot be queued (Redis down), the webhook still answers 202, because the event is saved:
it waits in its line, in its place, until the clinic's next job or the recovery sweep rings again.
The sweep is part of the worker (`app/infrastructure/workers/line_worker.py`): about every 5 minutes
(at most 10 when the worker is idle) one worker queues a job that rings every clinic with work due,
so a lost job, a Redis restart or a dropped delayed job only delays events. Nothing else has to be
scheduled; `tools.sync_line wake` does the same by hand.

### Two worker processes: emails apart from the clinics' work

`python -m app.infrastructure.workers` starts two RQ workers and watches them (owner,
2026-12-10), so a sign-up code, a password reset or an invite goes out within seconds however busy
the clinics are. One worker did one job at a time: a code waited behind a clinic job that ran for
minutes.

| Process | Queues, first served first | Does |
|---|---|---|
| `emails` | `account_emails`, `alert_emails` | sign-up codes, resets, invites, receipts and other account emails; then clinic alert emails |
| `clinics` | `appointments` | clinic lines, first loads, a dental system's changes switched off and on, stuck actions, the recovery sweep |

Within a process the queues take turns, so a code waits for at most one alert-email job. On a
deploy, the stop signal is passed to both once, and each finishes its job first. If one stops on
its own, the other is stopped too and the command exits with an error, so the host restarts both.
The start command stays `python -m app.infrastructure.workers`; `... workers emails` or
`... workers clinics` runs one alone, for a host that runs them as separate services. Both, idle,
take about 115 MB; each job runs in a short-lived copy of its worker (about 130 MB at most).

Events are never dropped for their age. Retries are counted, and stop after five. The one exception:
the events older code saved under GoHighLevel's old name, which migration `f4a100000018` retired.

### GoHighLevel's name: `ghl` (migration f4a100000018)

The integrations restructure named GoHighLevel `ghl`, the name its adapter answers to. Clinics
registered before it still said `gohighlevel`, which no adapter answers to, so their webhooks were
refused and the worker failed every change they had waiting. `f4a100000018` (owner, 2026-12-10):

- renames it in `registered_clinics.crm_type`, a CRM connection's `clinic_integrations.provider` and
  `inbound_events.crm_type`;
- first retires their events still open in the line: months old, they would put old bookings in
  the dental system today. They are closed as `retired` (kept for the record, never sent);
- takes each such clinic's lock before it changes anything, waiting for a worker's turn there to
  end, so a worker can never save one of them as retrying over `retired`.

The webhook address of those clinics now names `ghl` (Settings shows it): a CRM workflow still
sending to the old address needs the new one. Downgrade changes nothing: the code before it
already says `ghl`, and reopening the retired events would send them.

| What happened | What the line does | Who is told |
| --- | --- | --- |
| The CRM's location keeps another clock than the clinic (its timezone was changed in the CRM after registration). Asked once a turn, before anything is sent | Pauses the clinic's line before anything is booked (no event uses its retries). Asks again every 10 minutes, for as long as it takes; once the clocks agree the alert closes and the held changes go in order. If the CRM cannot answer, its last answer stands | The clinic, once (`crm_timezone`) |
| OpenDental does not answer (timeout, connection, 5xx) | Pauses the clinic's line and tries again after 2, then 5, then 15 minutes, for as long as it takes. Not counted as a retry | After an hour: the clinic |
| OpenDental asks FumiSync to slow down (429), or its database's pace has no free turn (below) | Pauses the clinic's line as long as OpenDental asked (30 seconds when it does not say; at least 5 seconds, at most an hour), then goes on in order. Not a retry and never an outage: the clinic's health is unchanged | Nobody |
| A timed-out booking or patient may still show in OpenDental | Checked again after 2 minutes; settles within 10. Not counted | Nobody (it settles itself) |
| OpenDental rejects the clinic's API keys | Pauses the clinic's line (no event uses its retries). Checks again every 10 minutes, 5 times; then waits for new keys. `resume_after_new_keys` (or `tools.sync_line resume`) restarts it at once; saving new keys on the settings page does this | The clinic, at the first rejection |
| A clinic problem: chair mapping, patient match, no free slot, a request OpenDental refuses, a booked appointment moved to another contact, a chair's day OpenDental does not return in full | `needs_attention`; retried after 1 min, 5 min, 30 min, 2 h and 6 h | The clinic, at the first failure |
| A problem in our app (including an OpenDental answer that is not what its API documents), or an outcome a person must settle | `retrying` (or `waiting` for a person); same five retries | Our team (logs; a person-to-settle case at once) |
| The fifth retry fails too | `dead`: kept in the **dead queue**, never resent on its own | Our team (`dead_queue` alert) |
| Someone on the clinic's team made a new webhook secret (the old one stopped at once) | The CRM's webhooks are refused until the new secret is in its workflow; the first one carrying it closes the alert | The clinic's whole team, in the app only (`webhook_secret_changed`) |

An appointment keeps the patient it was booked for. If the CRM puts a different contact on an
appointment that may already be in OpenDental (it has an AptNum, or an attempt to create it is
still in the journal), the event is refused before the contact is even looked up, and the clinic
is told (`patient_changed`): put the original contact back, or book a new appointment for the
right contact and cancel the old one in OpenDental. An appointment that never reached OpenDental
simply takes the new contact.

The same holds the other way (Codex review, 2026-12-09). If OpenDental shows a synced appointment
under another patient than the one its GoHighLevel booking was made for (merging two patient
records moves appointments from one to the other), the change is stopped before anything is sent
and the clinic is told (`patient_changed`): GoHighLevel's booking stays on the person it was made
for, and a person sets it right there. The webhook lets such a change into the line even when
nothing else about the visit changed, so it is never dropped unseen. A deletion still cancels the
booking. A change that names no patient, or a booking whose patient number FumiSync does not
keep, is synced as before.

A chair is free only if its whole day was read. OpenDental sends a list at most 100 rows at a
time, so the adapter reads page after page (`Offset`) until one has fewer than 100 rows. If it
gets 10 full pages and the day still isn't finished, or OpenDental keeps sending the first
page again, it stops: nothing is booked from part of the day, and the clinic is told
(`schedule_incomplete`). The checks that look for a timed-out booking in its chair read the
day the same way, so a booking on a later page is never missed and booked again.

A patient is matched only from the whole search. The search for a last name and birth date is
read page by page in the same way, because a second identical patient on a later page means
"a person decides", not "link the first". If it cannot be read in full (more than 10 pages, or
OpenDental ignoring `Offset`), nothing is linked or added: matching becomes the clinic's
`patient_match` problem, and a timed-out "add patient" is left for a person to settle.

Fix the cause, then resend: `python -m tools.sync_line replay --clinic <id> --by "<name>"` (or
`--event <id>`); each resent event gets a fresh set of retries, recorded in the audit log. A resent
event is bulk work (`inbound_events.replayed_at`): its OpenDental calls take only turns no live
change wants.

**A resend never sends old data** (owner, 2026-12-08). Two guards:
1. A newer change to the same appointment that goes through closes the older ones still retrying
   or in the dead queue as `superseded`, so they are never resent at all. An older change that
   reaches an appointment after a newer one was applied closes as `superseded` too.
2. An OpenDental change tried before (it waited, was retried, or was resent) first reads the
   appointment from OpenDental as it is now and syncs that, not the copy saved when the webhook
   came. The newer change that set it right may never have joined the line: a move undone
   ("nothing to do", since GoHighLevel already showed it), or a change made while the clinic
   was switched off. Gone from OpenDental: it is cancelled in GoHighLevel. Already what
   GoHighLevel shows: it closes as `unchanged`, nothing sent. A first try goes by its saved
   copy, seconds old, which saves a call on the pace, but only while it is fresh (Codex review,
   2026-12-09): received within `FRESH_FOR` (5 minutes), and the clinic not switched off since.
   One that waited longer (the line held up by an outage) is read again, so GoHighLevel never
   shows an old time, with its automations reacting to it, before a later change undoes it.
   One that waited across a switch-off is read again because the changes made while the clinic
   was off were dropped at the door. Switching a clinic on again, when it is built, must keep
   `disabled_at`.
3. A CRM change saved before the clinic was switched off reads the appointment from the CRM as
   it is now (its day, times, calendar and status; the contact and notes as sent), because the
   CRM's webhooks were refused while the clinic was off (Codex review, 2026-12-09). Deleted in the
   CRM since: it closes as `superseded`, nothing booked. Now under another contact (Codex review
   #4): stopped for a person (`patient_changed`), since the saved copy holds the old contact's
   name and birth date; saving the appointment again in the CRM sends its current details. Other CRM changes go by their saved copy
   however long they waited: the CRM's webhook drops no change while the clinic is on, so a later
   one is in the line behind it, and the newest wins.

**One pace per OpenDental database** (`app/infrastructure/pacer.py`). OpenDental takes one request
a second from each customer key, queues the rest, and answers 429 when that queue is full; each
request runs on the office's own server. So FumiSync sends a database's requests one at a time,
each starting at least `OPENDENTAL_PACE_SECONDS` (1) after the one before, whichever process sends
them: the API, every worker, the tools. Whose turn it is lives in Redis: for a clinic with its own
database, under a fingerprint of its customer key (the key itself is never there); for the clinics
of a DSO sharing one database, under the DSO, whatever their keys (each clinic keeps its own key,
but every request lands on the same server; Codex review, 2026-12-09). The client reads which DSO
from the clinic as it was loaded (`RegisteredClinics.shared_database_of`), never querying: a
clinic object made in the same request, not yet read back, paces on its own key. This costs almost
no speed, because OpenDental would make FumiSync wait that long anyway.

- **Live first.** A change someone just made, or a person waiting on a page, goes before bulk
  work: changes resent from the dead queue, the daily look at what each OpenDental sends, and the
  first load (part 3). Bulk work takes only a turn no live call is waiting for. Otherwise first
  come, first served, so clinics sharing a database take turns.
- **Slow down means everyone.** When OpenDental answers 429, every FumiSync caller of that database
  waits as long as it asked (`Retry-After`; 5 seconds when it does not say). The call gets
  `OpenDentalBusyError` (a `ProviderBusy`): nothing was done, so the operation journal sends it
  again without checking, and the circuit breaker counts nothing. The clinic's line waits (table
  above); the settings page says OpenDental is busy and FumiSync tries again within minutes.
- **No turn in time** (each call waits at most its own timeout: 15 seconds, 8 to 10 on the
  settings page): the same busy answer. Nothing was sent.
- **Redis down**: each process keeps the same rules on its own, and OpenDental's own queue
  absorbs the rest. Redis never stops a call. A turn whose process died frees itself 30 seconds
  after its timeout; a waiter that stopped asking loses its place after 5 seconds.

GoHighLevel is not paced: its 429 is still "unavailable", as before.

**The clinic is told** once per problem: the clinic's managers are emailed (if it has none, its
admins; else a stand-alone clinic's owner), every team member gets an in-app notification, the
DSO clinic list shows what needs fixing, and the event's sync log says "Needs the clinic: ... (N retries left)".
A new alert is saved in one commit with its notifications and its emails: a later sighting of
the problem finds the alert open and tells no one, so saved apart they could leave an alert the
team never heard of.

**Emails** wait in an outbox, one row per person (`alert_emails`), and are sent by their own job
(`services/alert_emails.py`), never by the clinic's line, so a slow email server holds up no
booking. The line rings the job after its commit; the recovery sweep rings it too, for retries
that come due or a ring Redis lost. The job has its own queue, served in turn with the others
(account emails, clinic lines, alert emails, then round again), so a busy day of clinic changes
never holds alert emails back for long. Each person's email is tried on its own: one that fails is tried again
after 5 min, 30 min, 2 h, 6 h and 12 h, then given up (logged as an error for our team), and those
who already have it are never emailed twice. Email that is not set up uses no try and is looked at
again every hour. A job claims an email before sending (it moves the next try forward in one
update), so two jobs never send the same one. An email still unsent when its alert closes is
dropped, as is one whose person no longer manages the clinic; if nobody manages it when the alert
opens, the next sighting emails whoever does by then. The alert's `emailed_at` is set once
everyone has it, and `tools.sync_line status` shows "NOT emailed" with the reason until then.
Two workers that both find no open alert are settled by the database's one-open-alert rule:
the second one's insert runs in a savepoint, so only that insert is undone, and it shares the
first one's alert. Its unsaved work (an event's retry count) is kept.

**Who is on a clinic's team** (`rbac.on_clinic_team`, the one rule for opening a clinic's pages,
receiving its alerts and seeing them in the bell): everyone with an active role in the clinic,
plus the owner of a stand-alone clinic. The DSO runs the business (money, new clinics, switching
clinics off, the overview); each clinic's team runs that clinic. So owning the DSO, or a DSO
role, opens no DSO clinic: no clinic pages, no settings, no alerts, until someone gives that
person a role in the clinic. Only the clinic's admins and managers change its settings. Someone
who leaves a team stops seeing its alerts at once; they reappear, as left, if the person rejoins.
**Our team** sees errors in the logs and open alerts in `tools.sync_line status`. Events with the
same problem share one alert (`sync_alerts`), which closes when an event with that cause goes
through and none is still waiting on it.

A later change to the same appointment waits only behind short waits (an outage, a booking
being checked, an outcome a person must settle). Otherwise it goes through, and the older
event, still retrying or dead, closes as `superseded` (never billed); so does an older event
that runs after a newer one was applied. A superseded event still sends a comm log or pop-up
the appointment never had. A disabled clinic's webhooks are refused (403, nothing saved);
events already in its line wait, untouched, until it is enabled again, and `wake` skips it.

**Changes staff made in OpenDental.** A CRM change can reach an appointment staff have changed
in OpenDental since we wrote it. This happens most often when an event is resent from the dead
queue hours later. So before moving an appointment, FumiSync reads it there
(`GET /appointments/{AptNum}`). The newest change wins, in whichever system it was made
(`booking_rules.against_the_system`):

| OpenDental shows | What FumiSync does |
|---|---|
| The CRM's change already, in any chair | Sends nothing; the event is processed. This also ends an echo, a change of ours coming back |
| A completed visit | Never changes it; alerts the clinic (`visit_completed`) |
| The time and status we last wrote | Sends the CRM change, keeping the appointment's own chair if it is mapped and free |
| Another time or status, changed after the CRM change arrived | Leaves OpenDental as it is; alerts the clinic (`changed_in_practice`) |
| Another time or status, changed before the CRM change arrived | Sends the CRM change, because it is newer |
| Another time or status, changed within 2 minutes of the CRM change, or at an unknown time | A person decides (`changed_in_practice`) |
| Nothing: the appointment was deleted | Books nothing; alerts the clinic (`appointment_gone`). If staff book the visit again at the CRM's time, the next try links to it |

Only time and status count: a changed note, chair or provider is not a conflict. An alerted
event retries as usual, and each try reads OpenDental again. Once the clinic makes the two
agree, in either system, it finishes and its alert closes.

To put the two changes in order, OpenDental's `DateTStamp` (when the appointment last changed)
is placed on our clock using `serverDateTime` (OpenDental's clock as it answered). Neither
field gives a timezone. That clock is read as the clinic's local time, or else as UTC, whichever
agrees with ours to within 10 minutes; whatever difference remains is taken off as clock drift
(`clinic_time.system_time_in_utc`). Reading in a timezone keeps a daylight-saving change between
the two times from moving the stamp by an hour. A clock that matches neither reading, or a stamp
in the hour that clocks go back, leaves the order unknown, so a person decides.

Before creating an appointment, FumiSync also reads the patient's appointments. If staff already
booked this patient at the same time and status, and no other CRM appointment is linked to it,
FumiSync links to it instead of booking the patient twice; staff's note there is kept. This
uses OpenDental's `PatNum` filter (API 21.4 and later).

**Sync logs.** A resend of a change (an identical webhook) shares that change's sync log; the
same payload after a different change (Scheduled, Cancelled, then Scheduled again) is a new
change with its own log. Once a log records a success it is final: no other delivery of that
change (an older copy still retrying, one closed as superseded) can overwrite it, so it is
counted and billed once. Each delivery's own progress stays on its `inbound_events` row.
An event's status and its sync log's are saved in one commit (`clinic_line._save`): a finished
event is never picked up again, so a log saved separately could stay "processing" for good, or
stay billable after its change was replaced.

**OpenDental answers.** Every list OpenDental returns must be a list of records, and each record
must carry what the core reads: an appointment's `AptNum`, `AptDateTime` and `Pattern` (its
length), a patient's `PatNum`. An empty list means nothing was found; anything else (`null`, an
object, an appointment without its length) is refused, never read as "nothing there", which
would show a taken chair as free or add a patient twice. The event retries as our problem.
Ids (`PatNum`, `AptNum`) are taken exactly as sent, a whole number above 0 or a string of plain
digits, and never converted: `int()` would make `7.9` patient 7, someone else's record.

**Duplicates.** Postgres alone decides whether a webhook is accepted, so it is saved while Redis
is down. A webhook is answered as a duplicate (409) when it is the appointment's latest change
again and a copy of it was saved in the last 5 minutes: a CRM retry. The same payload after a
different change (09:00, moved to 10:00, then back to 09:00) is a new change, however soon it
comes. The CRM sends no delivery id or version, so one case cannot be told apart: a retry of an
old delivery that arrives only after a newer change is taken as that change being undone. It
needs our first answer to have failed and the appointment to change before the CRM retries.

**Notes.** The appointment note comes from the webhook's `Note` field (or the older `Notes`).
OpenDental's note is replaced whenever the CRM's note changes; a note-only change sends only
the note, and an empty note leaves OpenDental's note alone. Comm logs and pop-ups go once per
appointment, under one journal key that keeps the text first sent. Before sending one, the
journal is read (Codex, 2026-12-06): if OpenDental already confirmed it but saving that here
failed, it counts as sent; if an earlier attempt's outcome is unknown, nothing is sent until a
person settles it (`tools.stuck_operations`). Either way the event carries on, and a newer
event's text, even a different one, is never sent. Before, that newer text reused the key, the
journal refused it (`OperationRequestMismatch`), and the event failed until the dead queue,
though its appointment went through.

**What the webhook must send** (owner, 2026-12-07). Required: the appointment (`event_id`,
`calendar_id`, `status`, `Date`, `start_time`, `end_time`) and the patient's `first_name`,
`last_name` and `BirthDate`: the patient is matched in OpenDental by last name and date of birth,
so without it an existing patient could be added twice. Optional: `Email` (not every patient has
one; a blank one counts as none, but one that is given must be a real address), `Note`, and
`PriProv`, the dentist marketing picked (blank: OpenDental uses the patient's own dentist, or the
office's default). Before, a contact without an email was refused with a 422 and never booked.
`PriProv` is accepted but not yet used: matching the dentist's name to OpenDental's provider
number is a separate change. A new patient is sent to OpenDental without the details they don't
have (no email, a blank gender), so OpenDental keeps its own default rather than being sent null
or "".

**Email** is sent through any provider's SMTP server; set `SMTP_HOST` (and the variables in
Environment Variables). Without it no email is sent, and the in-app alerts still work. Alert
emails also need `ALERT_EMAILS_ENABLED=true` (off by default): SMTP can be set up for sign-up
codes without clinic alerts going out.
Notifications: `GET /notifications`, `POST /notifications/{id}/read`, `POST /notifications/read-all`,
`DELETE /notifications/{id}` and `DELETE /notifications` (sync alerts, and notices such as a clinic
switched off: see "Switching a clinic off" and "Clearing the bell").

```bash
python -m app.infrastructure.workers                         # both workers: emails (codes first), and clinic work; scheduler and recovery sweep
.venv/bin/python -m tools.sync_line status                   # waiting, dead and stray events, open alerts (read-only)
.venv/bin/python -m tools.sync_line replay --clinic <id> --by "<name>"   # resend the dead queue once fixed
.venv/bin/python -m tools.sync_line resume --clinic <id> --by "<name>"   # after fixing a clinic's keys
.venv/bin/python -m tools.sync_line wake                     # ring every waiting line now (the worker's sweep does this on its own)
```

Deploying needs revision `f4a100000002` first: every clinic query reads its new
`sync_paused_until` column, while older code ignores the new columns. Run the migration, then
deploy. `/health/ready` checks that the tables and columns this code reads exist
(`REQUIRED_SCHEMA` in `app/infrastructure/database.py`) rather than one exact revision, so an
additive migration never makes the running app "not ready"; list new columns there when code
starts reading them. It also checks the four unique indexes of `f4a100000004`
(`REQUIRED_INDEXES`), which add no table or column a probe would notice; a missing one is named
in the log.

Revision `f4a100000004` adds four partial unique indexes: one clinic number per DSO, one
stand-alone clinic name per owner, and one pending invite per person for a DSO and for a clinic.
Registration and invites check before inserting; the indexes hold when two requests race. A
registration that loses the race gets the usual duplicate answer (400). Invites for the same
person and scope take turns under a PostgreSQL lock (`infrastructure/transaction_lock.py`), so
the second replaces the first as if sent later; one that still collides answers 409. The upgrade
counts existing duplicates first and stops, changing nothing, if there are any.

**Memberships (Codex, 2026-12-07).** A clinic role is the person and the clinic: its DSO is the
clinic's (`registered_clinics.dso_id`), never copied onto the role. Registration writes none, and
accepting a clinic invite no longer copies the invite's `dso_id` either. Roles accepted before
then still carry it; nothing reads it on a clinic role, and a later migration may clear it and
add a check rule. Accepting an invite asks what the database's one-role rule asks (person +
clinic, or person + DSO, active), so a clinic's registered admin invited to it is "Already a
member", not a failed insert. When two requests race and the database refuses the second role,
the answer is "Already a member" too; any other refusal still fails, with its own error in the
log (the session is rolled back before logging). Who a clinic invite may name depends on the
inviter's role in that clinic only: an admin may invite managers, a manager only staff. A DSO
role neither opens a clinic nor limits anyone in it.

Revision `f4a100000005` adds the `alert_emails` table (one row per person per alert email). Apply
it before deploying this code: readiness reports "upgrade required" without it.

### OpenDental → GoHighLevel (front-desk changes)

Marketing books in GoHighLevel; the front desk edits in OpenDental (owner, 2026-12-07). Since
2026-12-08 the front desk's changes go back to the CRM, so both show the same visit. Built: the
live changes (part 1), FumiSync telling OpenDental where to send them (part 2, "Telling
OpenDental where to send its changes" below), and since 2026-12-09 the first load (part 3, "A new
clinic's start" below): after registration the keys are tested, then the coming 60 days are copied,
then OpenDental is subscribed. Nothing is subscribed until a clinic's first load has finished.

**The route.** OpenDental's API Service posts to `POST /webhook/practice/{emr_type}/{clinic_id}`
(`controllers/webhooks/webhook_practice.py`; for OpenDental, `emr_type` is `opendental`). The
`Authorization` header must hold the clinic's OpenDental customer key, compared in constant time
(403 otherwise; 403 too if `emr_type` is not the clinic's dental system). Nothing is taken from a
switched-off clinic, from the moment it is switched off (owner, 2026-12-08): its deliveries are
answered 200 with `queued: 0`, so OpenDental drops them. A refusal would make it try again every
few seconds, re-reading up to 3 days of changes on the office's server each time, and deliver
them all once the clinic is switched on again. The body is a list of whole appointment rows. The `Event-Type` header says which
table: `WatchTable: Appointment` or `WatchTable: AppointmentDeleted`; with no header the rows are
appointments, and any other event (a screen click) is ignored. A row that cannot be read is
skipped and logged; the others go on. The reader is `integrations/practice/opendental/events.py`,
behind the `PracticeEvents` port, so another dental system is a new reader, not a new route.

**What is kept.** Before saving, `crm_appointment_service.worth_queueing` drops:
- rows of another clinic in the same OpenDental (`ClinicNum` set and not this clinic's; `0` or
  none is kept), unless the appointment was this clinic's: then it was moved to the other clinic,
  left this clinic's schedule, and is taken as gone from it (Codex review #4, 2026-12-09:
  `crm_appointment_service.seen_by`). Its GoHighLevel booking here is cancelled, as for a deleted
  appointment, and the other clinic books it in its own GoHighLevel. Left alone, both clinics'
  CRMs showed the visit as booked. A change that waited reads the clinic from OpenDental as well;
  moved back, it is booked here again;
- our own change coming back: OpenDental shows what the logbook row already holds;
- a new appointment whose chair the chair map does not list;
- Planned and patient-note rows, which are not visits, and a new appointment already taken off
  the schedule (Unscheduled List: no chair, no time), which has no place on a calendar. An
  appointment already synced that staff turn into a Planned or patient-note row left the schedule:
  it is cancelled in GoHighLevel, as a deleted one is (Codex review #5, 2026-12-09), unless it is
  cancelled there already.

Every visit on the schedule is synced, whatever its status (owner, 2026-12-08): Scheduled,
Complete or Broken, so GoHighLevel shows what OpenDental shows.

The rest is saved in `inbound_events` (`origin = "practice"`, event id `practice:<AptNum>`) and
goes through the clinic's own line, with the same order, retries, dead queue and alerts as the
CRM's events. Its sync log has direction `OD_TO_CRM` and the AptNum. Answer: `{"status": 200,
"received": n, "queued": m, "clinic": id}`.

**Statuses.** The core keeps OpenDental's words (`domain/appointment_status.py`: Scheduled,
Broken, Complete), so existing rows and chair maps still match. Each CRM adapter translates its
own (`integrations/crm/ghl/statuses.py`):

| GoHighLevel | Core | Back to GoHighLevel |
|---|---|---|
| `new`, `confirmed` | Scheduled | `confirmed` |
| `showed` | Complete | `showed` |
| `noshow` | Broken (no-show) | `noshow` |
| `cancelled` | Broken (cancelled) | `cancelled` |

OpenDental's ASAP counts as Scheduled and its Unscheduled list as Broken. Why a visit broke is
read from the procedure charted on it that day: D9986 is a no-show, D9987 a cancellation, and
no code means cancelled. Staff may chart the code after breaking the appointment (Codex review,
2026-12-09): while OpenDental has not said why (no code yet), the appointment's next change, for
7 days after the break (`BREAK_REASON_FOR`), joins the line and asks OpenDental again. A D9986
charted since turns GoHighLevel's `cancelled` into `noshow`; still no code, or D9987, changes
nothing and is not billed (`skipped`). OpenDental sends no appointment change for a code charted
on its own: the next change to the appointment carries it. A break made in GoHighLevel keeps
GoHighLevel's reason (`noshow` stays a no-show), so OpenDental's echo of it is no news. A deleted appointment is cancelled in the CRM, never deleted there.
Workflows that still send OpenDental's words keep working.

**An appointment already synced** is found in the logbook by its AptNum, with no patient search:
1. If what the CRM would show (calendar, time, status) is what the row holds, nothing is sent.
   A note change or a chair move within one calendar ends here.
2. Otherwise the CRM's appointment is read by its id (`booking_rules.against_the_crm`):

| GoHighLevel shows | What FumiSync does |
|---|---|
| The change already | Sends nothing; the event is processed |
| What we last wrote | Updates it |
| Something else, changed after OpenDental's change arrived | Leaves it; alerts the clinic (`changed_in_crm`) |
| Something else, changed before | Updates it, because OpenDental's change is newer |
| Nothing: deleted in GoHighLevel | Books nothing; alerts the clinic (`crm_appointment_gone`) |

The calendar comes from the chair (`booking_rules.crm_calendar_for`). If the chair map lists the
new chair under the new status, the chair decides: its one calendar, or, when it has several,
the current calendar if it is one of them. A chair not listed under that status (OpenDental
leaves a broken visit in its own chair) keeps the current calendar if the map lists that
calendar under the status, or lists nothing for the status (Complete, usually); otherwise it
moves to the only calendar listed for the status. In every other case a person decides
(`chair_mapping`), and nothing is changed in the CRM.

**A new appointment**, in any status, is booked in GoHighLevel in that status: Scheduled as
`confirmed`, Complete as `showed`, Broken as `noshow` or `cancelled` (from the procedure code, as
above). Its calendar (`booking_rules.new_appointment_calendars`): the calendar the chair map lists
for its chair under its status (a separate "broken" chair); otherwise its chair's scheduled
calendar, moved as an appointment we already sync would move when it turns to that status
(OpenDental leaves a broken or completed visit in its own chair). Several possible calendars: a
person decides (`chair_mapping`). It needs the patient's contact
(`services/contact_creation.py`):
1. The patient is already linked in the logbook: that contact.
2. Otherwise the patient is read from OpenDental. Their mobile phone must turn into a full
   international number (10 digits read as +1); without one, nothing is created and the clinic
   is told (`contact_no_phone`).
3. GoHighLevel is searched by last name and that phone. Of the contacts it lists, only the same
   person counts: the first name agrees too (case and spacing ignored), and the birth date when
   both have one (Codex review #7, 2026-12-11). A family shares a phone: Ann Cole's appointment
   is never booked under Bob Cole's contact. A patient with no first name is not matched or added
   (`contact_no_phone`, as with no phone). One same person: it is linked. None: a contact is
   created for the patient (first and last name, phone, and email and birth date if OpenDental
   has them), even when another person's contact has that phone (owner, 2026-12-11: a child
   booked on a parent's phone gets their own). At worst a nickname (Bob, Robert) makes a second
   contact for one person, for the clinic to merge, never another person's. If the location
   refuses a second contact with that phone, GoHighLevel's refusal alerts the clinic. Several,
   or a contact already linked to another patient: a person decides (`contact_match`).

A contact is created through the operation journal too (action `crm_contact_create`, Codex
review, 2026-12-08): what is sent is written down first. If GoHighLevel's answer is lost, the
next try looks for that contact by the name and phone *that try sent* (a phone corrected in
OpenDental since would miss it), before anything else. GoHighLevel may list a new contact in its
search late, so "not found" only counts as not created once `CRM_NOT_DONE_AFTER` (10 minutes) has
passed; until then the change waits, using no retry. Found once: it is linked. Several: a person
merges them (`contact_match`). So a lost answer never creates the contact twice.

Then the appointment is booked, with GoHighLevel's automations on (`toNotify: true`; the first
load will send `false`). No host is sent, so GoHighLevel uses the calendar's own.

**Lost answers.** A booking goes through the operation journal (`external_operations`, action
`crm_appointment_create`), as the other direction's do: what is sent (contact, calendar, time,
status) is written down before GoHighLevel is called. If its answer never comes, the next try
looks for *that* booking among the contact's appointments, whatever its status now, never for the
appointment as OpenDental shows it by then (it may have been moved or completed meanwhile):
- found, and not linked to another appointment: it is linked, then brought up to what OpenDental
  shows (moved, completed, cancelled), so there is still one appointment;
- several: a person decides (`crm_duplicates`);
- not found: only taken as not made once `CRM_NOT_DONE_AFTER` (10 minutes) has passed since it
  was sent, because GoHighLevel may list a new appointment late. Until then the change waits and
  looks again every 2 minutes, using no retry, with later changes to it held behind it.
- not found after that: missing from where it was sent does not prove it was never made (Codex
  review, 2026-12-08). Staff may have moved it in GoHighLevel, or deleted it, before it was looked
  for. So the contact's other appointments are read too: any added since it was sent (GoHighLevel's
  `dateAdded`, 5 minutes early for clock differences; one without a `dateAdded` counts too), deleted
  or not, and not linked to anything FumiSync syncs, could be it. Then a person settles it with
  `tools.stuck_operations` (`--happened --set appointment_ref=<GoHighLevel's id>`, or `--not-done`)
  and the change goes on from there. Only when there is none is it taken as not made, and booked.
A worker that stopped after GoHighLevel answered but before the link was saved finds the answer
in the journal. If a CRM booking of the same patient at the same time is still being written to
OpenDental, the change waits, so the two directions never book the visit twice. The alert for a
person (`outcome_unclear`) names the system to check: GoHighLevel for a change from OpenDental,
OpenDental for a change from GoHighLevel.

**When GoHighLevel has trouble:**

| What happened | What the line does | Who is told |
|---|---|---|
| No answer (timeout, connection, circuit open) | The change waits 5 minutes and goes again, for as long as it takes. Not counted as a retry; the clinic's other changes go on | Nobody yet |
| GoHighLevel rejects the clinic's key | `needs_attention`, the usual retries | The clinic (`crm_credentials`) |
| GoHighLevel refuses the request | `needs_attention`, the usual retries | The clinic (`crm_refused`) |

Alert text names the appointment by its time and the clinic's clock, never by a record number,
because alerts are emailed. An older change that arrives after a newer one was applied, in
either direction, closes as `superseded` (never billed). A change FumiSync does not sync (`skipped`: a visit taken
off the schedule, a new one in an unmapped chair) is not billed either.

**Telling OpenDental where to send its changes** (`services/practice_changes.py`). GoHighLevel
is told by the clinic, who pastes our URL into its workflow. OpenDental has no screen for a URL,
so FumiSync makes its API subscriptions itself, with the clinic's keys. The clinic only types the
computer that sends the changes: the server running OpenDental's API Service, which runs day and
night (never "every computer": then each front-desk PC would ask the office's database too).
`PUT /clinics/{clinic_id}/settings/dental-computer` (`{"computer_name": "FRONTSERVER"}`, admins
and managers; kept in capitals, as Windows gives it; `null` removes it). The settings page shows
`dental_system.changes`: the computer, a status (`no_computer`, `waiting_for_first_load`,
`connecting`, `connected`, `problem`), a message for the team, since when it is connected, and
when the last change arrived.

The rule (owner, 2026-12-08): **nothing is subscribed before the clinic's first load has
finished.** Then FumiSync subscribes (`practice_changes.first_load_finished`, which part 3 calls
when it is done, or at once when the computer is saved after it), and OpenDental sends every change
from that moment, never the appointments already there. Door 2 takes nothing before the first
load has finished (answered 200 with `queued: 0`, so OpenDental does not keep resending it).

**Where a subscription starts** (Codex review, 2026-12-08). FumiSync keeps the moment OpenDental
owes its changes from (`clinic_integrations.changes_owed_from`): the first load's end, then how
far OpenDental's own record says it has delivered. That record is each subscription's
`DateTimeStart`: OpenDental moves it to the time it polled whenever a delivery reaches us, and
leaves it where it was when one fails. FumiSync takes the earliest of the two subscriptions'
(`FeedState.delivered_until`), and moves nothing when one was only just made (it has delivered
nothing yet) or shows no start. Being subscribed is not having delivered: a subscription that
keeps failing (FumiSync unreachable, a refused key) still owes everything since its last delivery.
A subscription FumiSync creates starts there, not when creating it finally worked, so nothing
changed in between is lost:
- the first subscribe fails (OpenDental down, a wrong computer) and works an hour later;
- someone deletes a subscription and the daily look puts it back, even while deliveries failed;
- new keys: the subscriptions are made again under the new key.
It starts an hour early, on the clinic's clock: OpenDental's documentation names no timezone for
it, and its server's clock may differ from ours. A change sent twice is dropped as nothing to do,
while one never sent would be lost. A subscription that exists keeps its own start. A deliberate
stop (switch-off, computer removed) clears it, so switching back on starts from then, as before.

Once it can deliver again, OpenDental re-sends at most the last **three days** of changes. When a
subscription has been failing for longer than that (its `DateTimeLastFailure` more than three days
after its `DateTimeStart`), the settings page says so: nothing has been delivered since then, and
appointments changed before the three days must be checked by hand. FumiSync does not yet re-read
those appointments itself.

What FumiSync sends OpenDental (`GET`/`POST`/`PUT`/`DELETE /subscriptions`, no `ClinicNum`: a
subscription belongs to the customer key):

| Subscription | Sent |
|---|---|
| For changed appointments, and for deleted ones | `EndPointUrl` (Door 2's address for this clinic), `Workstation` (the computer), `WatchTable` (`Appointment`, `AppointmentDeleted`), `PollingSeconds: 30`, and `DateTimeStart` when changes are owed from an earlier moment |

Ours are found by their URL, so other programs' subscriptions, and other clinics' sharing the
same OpenDental, are never touched. Each time, what is missing is added, a different computer or
interval is corrected (`PUT`), a copy is removed (it would post every change twice), and anything
else pointing at our URL is removed. Door 2 also takes the URL with a word added
(`.../appointmentevent`), as in OpenDental's own example.

| What happens | What FumiSync does |
|---|---|
| The computer is saved after the first load | Subscribes at once. Saving the same name again asks again (a "try again") |
| The computer is changed | Moves the subscriptions to it (`PUT`) |
| The computer is removed | Deletes them; if OpenDental cannot be reached, the sweep deletes them within the hour. Also when FumiSync never heard they were made (OpenDental made them, but its answer was lost to a timeout, so the clinic was never marked connected): a delete is owed with the clinic's keys, in `practice_sending_cleanups`, saved with the removal. Typed again before that delete runs, the computer keeps its subscriptions |
| New OpenDental keys are saved | Subscribes with the new ones, and deletes what the old keys made: they would keep posting the old key, which Door 2 refuses, and OpenDental would keep re-reading the changes it owes at each try. Only the old key can delete them, so the old keys are kept, encrypted, in `practice_sending_cleanups`, in the same commit as the new ones. Deleted at once; if OpenDental cannot be reached, the sweep tries again every hour (minutes when it was only busy), and gives up after 14 days with an error in the log. Old keys OpenDental no longer takes, or keys the clinic went back to, end it at once. The new subscriptions do not wait for it: Door 2 takes only the new key, so nothing is taken twice. They are made at once whether or not the clinic was connected (keys OpenDental refused leave it unconnected, and good ones must not wait an hour), and the same save marks the sending due at the next sweep, should the server stop right after |
| The DSO switches the clinic off | Door 2 takes nothing from that moment. The switch-off queues a job (`line_queue.ring_stop_practice_changes`) that deletes them within seconds, as a live call; should it be lost or fail, the sweep does it (within 5 minutes, or an hour after a failure). The only OpenDental call a switched-off clinic may make. Switched on again before the job runs: nothing is deleted. Also when FumiSync never heard they were made (a computer typed, the first load done, but OpenDental's answer lost): a delete is owed with the clinic's keys, in `practice_sending_cleanups`, saved with the switch-off, and made by the same job or the sweep (Codex review, 2026-12-09) |
| Every day | The worker's sweep looks again: puts back what someone deleted, notes what OpenDental reports (its `FailureReason` while its sends fail) and how far it has delivered (`DateTimeStart`). Bulk work: live changes take OpenDental's turns first |
| OpenDental cannot be reached | Asked again within the hour (also after a refusal or a reported problem); within minutes when it was only busy |

**One caller at a time** (`app/infrastructure/work_lock.py`; Codex review, 2026-12-09). Setting
up reads what exists, then makes what is missing. Two callers at once (the daily look and a
computer saved on the page, or a job tried again after a timeout while OpenDental is slow) would
both read "nothing there" and both make the subscriptions: every change read and sent twice until
the next daily look. So setting up or deleting the subscriptions of one address is done by one
FumiSync process at a time: a PostgreSQL advisory lock on a connection of its own, held only while
OpenDental is asked, never inside a business transaction, and freed if the process dies. A second
caller does not wait: it gets the "busy" answer and is asked again within minutes. Other clinics'
addresses are never held up. Should the process holding it die, or hang for ten minutes, the
server ends its connection, and the lock with it; what it did meanwhile stands.

An answer is kept only if the computer and the keys it was asked with are still the saved ones
(Codex review, 2026-12-09). New keys saved while the old ones were still setting up would
otherwise be marked connected for a day with nothing sending under them: the new keys' own setup
had been told "busy", and the old answer, saved after it, put the next look a day away. Such an
answer is dropped, the sending is due at the next sweep, and whatever the old keys made goes on
the list of what is still to be deleted with them.

The sweep looks at 20 clinics at most per round, starting none after 60 seconds, and a clinic
still waiting for its first load takes no turn. A wrong computer name raises no error anywhere:
nothing asks the database, so nothing is sent. That is why the page shows when the last change
arrived; after saving, the answer asks the team to change any appointment to check.

**A DSO whose clinics share one OpenDental database** (owner, 2026-12-08;
`services/shared_practice_changes.py`). The DSO says so when it registers (`POST /DSO/` with
`shares_practice_database: true`, `emr_type`, and optionally `computer_name`), or its owner later
(`GET`/`PUT /dsos/{dso_id}/settings/dental-system`: the whole DSO team sees it, only the owner
changes it). FumiSync then makes **one** set of subscriptions for the database, from the one
computer the DSO typed, to `POST /webhook/practice/{emr_type}/dso/{dso_id}`
(`dso_practice_feeds`). Each row names its clinic (`ClinicNum`) and goes to the DSO's clinic
registered with that number, which syncs it to its own GoHighLevel, exactly as its own webhook
would. A clinic whose logbook holds the AptNum but is not the one named takes the row too, as
gone from its schedule: the visit moved between the DSO's clinics, so its booking there is
cancelled (Codex review #4, 2026-12-09). A row naming no clinic (a deletion may not) goes to the
clinic that holds that AptNum: booked in its logbook first, then a change of it still waiting in
its line (its first sync not made yet), then cancelled there (Codex review #5, 2026-12-09). Before
that, a deletion arriving before the first sync found no clinic and was lost. A deletion naming
no clinic goes to every clinic holding the AptNum (Codex review #7, 2026-12-11): moved, then
deleted before either line ran, the clinic it left still shows it booked while the clinic it
moved to waits to book it, and that one would otherwise book a visit that no longer exists. Each
cancels its own; one with nothing to cancel drops it. Any other row naming no clinic still goes
to one. A row is dropped
(counted as `ignored`; the batch is still answered 200) when its clinic is not registered with
FumiSync, is switched off, or has not started its first load. A clinic whose first load is under
way takes its rows: the sending already runs for the DSO's other clinics and would never send them
again. Its first-load copies are dated when they were read, so these newer changes win.

Each clinic keeps its own keys: the customer key is always the clinic's own. The subscriptions are
made with one clinic's key (`sender_clinic_id`): the first clinic whose first load finished. Only
that key is taken at the DSO's webhook. When the sender is switched off, its subscriptions are
deleted with its keys first and made again with the next clinic's. If OpenDental cannot be reached
to delete them, the sender stays as it is (its deliveries are still taken) and the sweep tries
again in an hour: making the new ones anyway would send every change twice. When the sender's keys
change, the subscriptions are made again with its new keys at once, and what the old keys made is
deleted with them as for a clinic's own (`practice_sending_cleanups`, above): Door 2 then takes
only the new key, so nothing is taken twice. As for a clinic's own, an answer is kept only if the
sender and its keys are still the ones it was asked with: otherwise every clinic of the DSO would
go unsynced for a day. New keys for any of the DSO's clinics make its sending due at the next
sweep (they may be what it lacked). When no clinic takes changes any more, the subscriptions are
deleted.

When the switched-off clinic is the sender, the DSO's team is told in the same words where the
sending goes ("Your clinics' OpenDental changes were sent with Harbour's keys. FumiSync is moving
the sending to Marina's keys.", or that it stops, or that it stays on Harbour's keys until another
clinic has keys FumiSync can use; see "Switching a clinic off"). Once the move or the stop is done,
whichever process made it (the switch-off's job or the sweep) writes it in the DSO's log, as
FumiSync: `shared_sending_moved` ("Moved OpenDental's sending of your clinics' changes from
Harbour's keys to Marina's") or `shared_sending_stopped` ("... no clinic takes them now"). It is
read under the feed's lock, so a move is logged once; a try that could not reach OpenDental logs
nothing until the move is made. A stop the DSO asked for (it stopped sharing, removed its
computer) is in its log already, under the person who did it.

| What happens | What FumiSync does |
|---|---|
| The DSO registers as sharing | Its sending is saved, with the computer if typed. Nothing is subscribed before a clinic's first load |
| A clinic of it registers | It must be on the DSO's dental system and have its number in it (≥ 1). It types no computer: the DSO's is used |
| The first clinic's first load finishes | Subscribes with that clinic's key, from that moment (an hour early), as a clinic's own sending does |
| Another clinic's first load finishes | Nothing new in OpenDental: its rows are taken from then on |
| The owner switches separate → shared | Every switched-on clinic must be on that system and numbered. Each clinic's own subscriptions are deleted (also one whose answer was lost: a delete is owed with its keys, saved with the switch, so the database never sends each change twice); the DSO's start from the earliest moment any clinic was still owed changes from |
| The owner switches shared → separate | Each clinic is owed its changes from where the shared sending had got to; the DSO's subscriptions are deleted; each clinic types its own computer, and the sweep subscribes it within minutes |
| A clinic's own page | Shows the DSO's sending (`shared: true`); saving a computer there is refused |

The clinics may be in different time zones, and FumiSync cannot know which one the database's
server keeps. A start is read on the clock furthest behind, and what OpenDental says it delivered
on the clock furthest ahead. A change may then come twice (dropped as nothing to do), but none is
skipped. A DSO that does not share works exactly as before; revision `f4a100000010` adds
`Dsos.shares_practice_database` (existing DSOs: false) and `dso_practice_feeds`. Revision
`f4a100000011` adds `practice_sending_cleanups` (old keys kept until what they made is deleted).
Both only add; apply them before deploying this code (readiness reports "upgrade required").

Revision `f4a100000008` adds `inbound_events.origin` (existing rows: `crm`),
`inbound_events.replayed_at` (a change resent from the dead queue: bulk work),
`appointments.broken_kind`, and on `clinic_integrations` the computer and the sending's state
(`computer_name`, `first_load_done_at`, `changes_connected_at`, `changes_problem`,
`changes_check_at`, `last_change_at`, `changes_owed_from`). Apply it before deploying this code; readiness reports
"upgrade required" without it. The frontend needs the computer box and the status on the
settings page.

**Still to check against real systems:** which clock OpenDental reads `DateTimeStart` on;
whether it moves `DateTimeStart` on when a poll finds nothing to send (its pages disagree; if not,
a quiet clinic's start stays back, which only re-sends more after a subscription is made again);
whether a start more than 3 days back sends everything since (its documentation caps only the
resend after failed deliveries at 3 days); whether GoHighLevel lists a new appointment or a new
contact late, and for how long (FumiSync waits up to 10 minutes for either); that a contact's
appointments carry `dateAdded`; the AppointmentDeleted body (`AptNum` or
`ObjectNum`); whether a break code carries its `AptNum`; the `Authorization` header's exact
form; `ClinicNum` on a single-clinic office; GoHighLevel's create-appointment answer (`id`), the
time format of a contact's appointments, its answer to a duplicate contact, and whether
`toNotify: false` also stops workflow triggers. For the subscriptions: which permission deleting
one needs (OpenDental lists only GET, POST and PUT under the free Read All); whether OpenDental adds
a word to the URL; how the computer name is compared (capitals, and Windows' 15-character short
name); whether the API Service picks up a new subscription at once; and what OpenDental does after
a weekend with the computer off. For the pace: whether OpenDental's limit is per customer key or
per database (FumiSync paces a shared database as one either way), and that its 429 carries
`Retry-After`. The lock (`work_lock.py`) and the pace are checked against PostgreSQL 16, PgBouncer
in transaction mode, and Redis 7 (`tests/test_real_services.py`); Supabase's own pooler
(Supavisor) works the same way in transaction mode, but was not part of that check. For a shared
database: that subscriptions made with one clinic's customer key send the rows of every clinic in
the database (each with its `ClinicNum`), and not only that clinic's. Not done yet: the patient's
name on `OD_TO_CRM` sync logs; an alert when GoHighLevel stays down for over an hour; picking a
clinic's number from OpenDental's own clinic list at registration (it is typed); a DSO where only
some clinics share a database.

### A new clinic's start: keys tested, then the first load

Owner, 2026-12-09: "After registration, the first thing we do is to test the keys." Registration
itself never waits on them. `services/first_load.py` does the rest in the worker, one row per
clinic in `clinic_first_loads` (migration `f4a100000013`, not applied). The row is saved in the
clinic's own commit, so a lost ring is picked up by the sweep within 5 minutes.

1. **The keys.** OpenDental is asked for the clinic's chairs (no patient data); GoHighLevel for the
   location. Only a yes (200) from both goes on.
   - **Said no:** nothing is copied, and the clinic's team gets one email (managers) and one bell
     notification (everyone) per wrong key, saying which key is not correct. GoHighLevel tells key
     and location apart; OpenDental refuses its developer key and customer key together, so both
     are named. Saving keys on the settings page tests again at once, and so does saving the same
     CRM key once it was set right in GoHighLevel.
   - **No answer** (down, slow, the office's API Service off): tested again every 10 minutes. After
     an hour the team is told the clinic is waiting (`first_load_waiting`).
2. **The load.** OpenDental's appointments dated from the clinic's today to 60 days on
   (`GET /appointments?dateStart&dateEnd`, every page) join the clinic's line as first-load events
   (`inbound_events.first_load`). They run:
   - after the clinic's live changes, at bulk pace, with the CRM's automations off (owner, 2026-12-08);
   - not billed (my default: setting the clinic up, not a change it made).

   Before booking one, the patient's GoHighLevel appointments are read. One at the same time, not
   linked to another appointment, is linked and brought to what OpenDental shows. If several match,
   the one on its calendar, then in its status; still several, a person settles it. What already
   matches the logbook, isn't a visit, or sits in an unmapped chair does not join. A problem alerts
   once per kind (no mobile phone, a chair map gap), not per appointment; the sync log lists each.
3. **Done.** Once none of them holds later changes (waiting its first turn, or a short wait),
   OpenDental is subscribed, owing changes from the moment the appointments were read. A change
   made during the copy is sent too. One that failed keeps its retries in the line.

The settings page shows it (`first_load`: `not_started`, `testing_keys`, `keys_wrong`, `loading`
with how many are left, `done`, `incomplete`). The dental system starting to send its changes is
not the appointments copied (Codex review #7, 2026-12-11): a CRM that refused its key left every
one failing, and the page said "copied". Now `loading` lasts while any is waiting or tried again
(the message says how many failed so far, and that new changes already go through), `done` only
once every one went through (processed, or a newer change went through instead), and
`incomplete` when some stopped for good (the dead queue, or refused): `failed` says how many, and
the sync log says which. Clinics registered before have no row. Saving their keys again
starts theirs (`not_started` says so). Unverified on a real OpenDental: `GET /appointments` with
`dateStart`/`dateEnd` and no `Op`, and that the chairs list answers 401 for wrong keys.

### Clinic timezones

Everything is stored in UTC. Each clinic registers an IANA timezone (`clinic_timezone`, such as
`Africa/Lagos`), and `app/services/clinic_time.py` turns UTC into that clinic's clock:

- **Booking times** from the CRM are read on the clinic's clock (`booking_rules.appointment_window`).
- **Times sent to the CRM keep the clinic's clock.** OpenDental keeps `2026-12-01 08:00` with no
  timezone; the CRM keeps an exact moment and shows it on the location's clock. So a dental time
  is sent with the clinic's offset on that date (`clinic_time.clinic_moment`:
  `2026-12-01T08:00:00+01:00` in Lagos; New York is `-04:00` in July, `-05:00` in December), and
  GoHighLevel's appointment body refuses a time without an offset or ending before it starts.
  An update sends only the fields GoHighLevel's edit lists (no `locationId` or `contactId`).
  A time the clinic's clock shows twice or never, or a missing timezone, is refused, never
  guessed. `tests/test_crm_requests.py` sends 08:00 to the CRM and reads the workflow's webhook
  back as 08:00. That round trip has to hold before appointments go both ways: a time that came
  back an hour off would be written to OpenDental, sent on, and move an hour every round.
- **"Today" and date filters** follow each clinic's own calendar: "synced today" on the DSO clinic
  list, and `date_from`/`date_to` on the sync-log pages. A DSO page covering clinics in several
  timezones counts each clinic from its own midnight, and the day the clocks change is 23 or 25
  hours. Dates are whole local days; the API is unchanged.
- **Messages to clinic staff** (the outage alert and its email, the clinic list's reason) show
  the clinic's time, e.g. `since 01 Dec 03:00 (America/New_York)`. Team-only tools keep UTC.
- **Times in API responses are UTC** (`started_at`, `completed_at`, `last_sync_at`). Every
  sync-log row and detail, and every DSO clinic-list row, carries its clinic's `clinic_timezone`,
  so the frontend shows each time on that clinic's clock, also on a DSO page that mixes clinics.
- **Registration checks the CRM agrees.** Before saving, it asks the CRM which timezone the
  account keeps its times in (GoHighLevel: `GET /locations/{location_id}`, one try, 5 s). If the
  two keep different time (compared by clock, so `US/Central` matches `America/Chicago`), it
  refuses with a 400 that names both, because bookings would land hours off. The clocks must agree at every moment of
  the next three years, checked at each clock change of either zone (`same_clock`): Jerusalem
  and Athens agree most of the year but change on different days, so they do not match. If the CRM cannot say (slow, down, key
  refused, no timezone in its reply), the clinic is registered and a warning is logged.
- **The clinic's line asks again** before it sends anything, once a turn
  (`clinic_line.crm_keeps_clinic_clock`, sharing `crm_clock.crm_timezone` with registration),
  because the location's timezone can be changed later in the CRM: its 09:00 would then be
  booked as 08:00. A line held for this asks every 10 minutes and moves on as soon as the
  clocks agree (see the table under "CRM events").
- **The clinic can change its timezone** on its settings page, but only to the clock the CRM
  location keeps, checked the same way (see "Clinic settings").

### Switching a clinic off: who is told

When a DSO's owner or manager switches one of its clinics off
(`PATCH /dsos/{dso_id}/clinics/{clinic_id}/disable`), the owner's rule (2026-12-09) is:

| Who | How | What it says |
|---|---|---|
| The DSO's owner (who created it, its only admin) | Email (`clinic_switched_off`) | "Hi Tola, Ade Bello (ade@clinic.com) switched off Harbour Dental on 9 December 2026 at 14:05 (Africa/Lagos). Its appointments have stopped syncing." ("you switched off" when the owner did it), plus the sending line below |
| Everyone on the DSO's team (owner, managers, staff) | Bell | "Ade Bello switched off Harbour Dental. Its appointments have stopped syncing." plus the sending line |
| Everyone on the clinic's own team | Bell | "Your DSO (Ade Bello) switched off Harbour Dental. Its appointments have stopped syncing." |

- **The sending line** is only there when the DSO shares one OpenDental database and the clinic's
  keys were the ones sending it (see "A DSO's clinics share one database").
- **Someone on both teams** (a DSO manager who also runs the clinic) gets the DSO's notice only.
  Deactivated accounts get nothing; the time in the email is the clinic's own.
- **All of it is saved in the switch-off's own commit**, with the audit rows (who did it, by name
  and email, in the DSO's log and the clinic's), so either everyone is told or the switch-off did
  not happen. The clinic row is locked while it is switched off: a second click, or a retry after a
  timeout, finds it already off and tells nobody twice. The worker sends the email (the API rings
  it after the commit; `ALERT_EMAILS_ENABLED` does not apply, as for invites).
- **The clinic's team keeps its access**: dashboard, sync logs and settings stay open to read.
  Changing a setting is refused while it is off, and nothing is synced.
- **The bell** shows a notice only while its reader is on the team it was sent to: a DSO notice
  (it has `dso_id`) while they hold an active DSO role, a clinic notice while they are on the
  clinic's team, exactly as sync alerts. They come back, as left, if the person rejoins.
  `GET /notifications` items now have `kind` (`sync_alert`, `clinic_switched_off`,
  `clinic_switched_on`, `transfer_update` (older notices only: a transfer ToroForge was slow
  to confirm, before wallets became FumiSync's own), or `wallet_topped_up`, see "A top-up's receipt") and `dso_id`
  (set: link to the DSO's page; absent: the clinic's). A notice's `problem` repeats its kind and
  it is never resolved. **The frontend must show the new kind**; a sync alert reads exactly as
  before.

Revision `f4a100000012` lets `user_notifications` carry notices (`kind`, `clinic_id`, `dso_id`,
`message`; `alert_id` optional; each row is an alert, or a notice with a clinic and words). It only
adds: the previous code runs on it, but its bell never lists a notice, so deploy this code before
the next switch-off.

### Switching a clinic back on

`PATCH /dsos/{dso_id}/clinics/{clinic_id}/enable` (owner, 2026-12-09). The same people who may
switch a clinic off may switch it back on: the DSO's admins and managers (`can_enable` on each row
of the DSO's clinic list). Anyone else gets 403; another DSO's clinic is 404. The code is
`app/services/clinic_switch_on.py`.

**What happens to its appointments depends on how long it was off:**

| Off for | What happens | `sync` |
|---|---|---|
| 30 days or less | It goes on from where it stopped. OpenDental sends again every change made since the switch-off, and the GoHighLevel changes that waited in its line go on (each checked against GoHighLevel first) | `catching_up` |
| More than 30 days | It starts again like a new clinic: its keys tested, then its appointments of the next 60 days copied, then live syncing (see "A new clinic's start") | `starting_again` |
| Its first load had not finished | Its start goes on from the key test | `starting_again` |
| Its DSO shares one OpenDental database | Starts again like a new clinic, however short the time: the DSO's one sending carries every clinic's changes, so it cannot send again only this clinic's | `starting_again` |

Either way, what the CRM sent while the clinic was off was turned away by its webhook and is not
fetched: everyone told is asked to save it again in the CRM. Copies are matched to what the CRM
already has, so nothing is booked twice.

**How "sends again from the switch-off" works.** Switching on saves the switch-off time in
`clinic_integrations.changes_resend_from` (migration `f4a100000016`). The next connect (a job rung
at once; the 5-minute sweep should it be lost) first stops whatever sending is there, then makes a
new one starting at that time (an hour early, as every start). It stops first because a sending
that was never stopped (OpenDental unreachable at the switch-off, or the worker down) kept
delivering while the clinic was off: those changes were turned away, but OpenDental counts them as
delivered and moves its own start past them. Until the stop works, nothing new is set up, and the
sweep tries again an hour later (minutes when OpenDental was only busy). `disabled_at` is kept: the
line reads it as the last time the clinic was switched off.

**Who is told:** the same people as at switch-off, in the switch-on's own commit (a second click
answers `already_on` and tells nobody again):

| Who | How | What it says |
|---|---|---|
| The DSO's owner | Email (`clinic_switched_on`) | "Hi Tola, on 10 December 2026 at 09:30 (Africa/Lagos), Ade Bello (ade@clinic.com) switched Harbour Dental back on." then what happens, then the CRM line |
| The DSO's team | Bell, kind `clinic_switched_on` | "Ade Bello switched Harbour Dental back on. Its appointments are syncing again, starting with the changes made while it was off. Anything booked or changed in GoHighLevel while it was off was not received: save it again in GoHighLevel to sync it." |
| The clinic's team | Bell, kind `clinic_switched_on` | "Your DSO (Ade Bello) switched Harbour Dental back on. ..." with the same words |

Both logs record `clinic_enabled`. The answer, `dso_clinic_enabled_out`, carries `sync` and the
same `message`. **The frontend** must offer the button (replacing "contact support" in the
switch-off pop-up) and show the new bell kind.

**Not checked against a real OpenDental yet:** that a new subscription given a start up to 30 days
back sends every change since then. OpenDental's guide limits only a failing subscription's replay
(three days); try it on a test clinic before relying on it.

### Your name, and clearing the bell

- **Your name:** `PATCH /me/profile` with `{"full_name": "..."}` changes your own name, with the
  sign-up rules (2 to 80 characters, spaces tidied, no link or email address: names go into emails
  to others). It answers `{"full_name", "email"}`; a name that breaks a rule is 422. Pages read the
  name from the user's row, so it shows everywhere at once; audit logs keep the name a person had
  when they acted. Your email does not change here; your password changes through the emailed code.
- **Clearing the bell** (owner, 2026-12-09): `DELETE /notifications/{id}` takes one notice out of
  your own bell (204; 404 when it is not yours to see), `DELETE /notifications` empties it and
  answers `{"cleared": n}`. Only your bell changes: a clinic's problem stays open on its page. A
  problem still open does not come back once cleared; a new one, after it was fixed, does. Notices
  from a team you have left stay hidden, as before, and are not cleared.

### Team members: changing a role, removing someone

The same rules for a DSO's team and a clinic's (owner, 2026-12-09):

```
PATCH  /dsos/{dso_id}/team/{user_id}           {"role": "manager" | "staff"}   the member's row
DELETE /dsos/{dso_id}/team/{user_id}                                           204
PATCH  /clinics/{clinic_id}/team/{user_id}     {"role": "manager" | "staff"}   the member's row
DELETE /clinics/{clinic_id}/team/{user_id}                                     204
```

- The team's **admin** (who set it up) changes a manager's or a staff member's role, between
  those two. Nobody else changes roles.
- The admin removes a manager or a staff member; a **manager** removes staff only, as a manager
  invites staff only. Staff remove nobody.
- Nobody changes or removes the admin, or changes or removes themselves: a team always keeps
  the one who runs it. A refusal is 403 with the reason; someone not on the team is 404.
- Each team on its own: removing someone from a DSO's team leaves them on its clinics' teams,
  and a DSO role changes no clinic's team.
- Removing someone switches their role off. Every request reads the role again, so their access
  ends at their next click; being invited back gives them a new role.
- Sent again after a timeout, a change gives the same answer: the same role is no change, and a
  member removed already is 204 again. Each change is one row in the team's audit log
  ("Changed sade (sade@example.com) from Staff to Manager", "Removed …, who was Staff").

### Wallet activity: each wallet its own

The DSO's wallet page lists the treasury's own entries; each clinic's page lists its own wallet's
(owner, 2026-12-09). A transfer shows once on each side: "Funded Harbour" on the treasury, the
allocation received on Harbour's page, each with that wallet's balance.

### Audit logs

Each DSO and each clinic has its own audit log: who did what, newest first. The whole team
reads it, staff included: the DSO's log is for everyone with a role in the DSO, a clinic's log
for everyone on that clinic's team. A DSO role does not open a DSO clinic's log, as elsewhere
(`rbac.on_clinic_team`).

```
GET /dsos/{dso_id}/audit-log
GET /clinics/{clinic_id}/audit-log
    ?category=organization|team|money|settings|support   optional
    &limit=50                                             1 to 200
    &cursor=<next_cursor of the previous page>            for older rows
```

```json
{"items": [{"id": "…", "at": "2026-12-03T09:00:00Z",
            "who": "tola", "who_email": "tola@example.com", "who_kind": "person",
            "action": "transfer_sent", "category": "money",
            "summary": "Sending 250.00 USD to Harbour", "target": "Harbour", "result": "success"}],
 "next_cursor": "eyJhdCI6…"}
```

- **Who**: a person's name (username) and email as they were then; never a user id.
  `who_kind` is `person`, `fumisync` ("FumiSync (automatic)": the app on its own, such as the
  stuck-action sweep) or `support` ("FumiSync support": our team with the tools; who in our team,
  and why, is kept encrypted for us). A row written after its person's account is gone says
  "A removed member".
- **Summary** says what happened, without who: the frontend shows them side by side, such as
  "tola · Sending 250.00 USD to Harbour". `result` is `success`, `failed` or `refused`.
- **Pages**: pass `next_cursor` back as `cursor` until it is `null`. The cursor is the time and
  id of the page's last row, so a row written meanwhile never shifts a page or shows twice.

What each log shows:

| What happened | `action` | DSO log | Clinic log |
|---|---|---|---|
| DSO created | `dso_created` | yes | |
| Clinic registered | `clinic_created` | yes, for its clinics | yes |
| Clinic switched off | `clinic_disabled` | yes | yes |
| Clinic switched back on | `clinic_enabled` | yes | yes |
| The shared OpenDental sending moved to another clinic's keys, or stopped with no clinic left (FumiSync) | `shared_sending_moved`, `shared_sending_stopped` | yes | |
| Money sent to a clinic: "Sent 25.00 USD to Harbour" by the sender. Older entries, from transfers through ToroForge: "Sending ...", then "... reached Harbour" or "Sending ... failed: ...", and a late arrival | `transfer_completed`; older: `transfer_sent`, `transfer_failed`, `transfer_arrived_late` | yes | |
| Team invite sent, sent again, accepted | `invite_sent`, `invite_resent`, `invite_accepted` | DSO invites | clinic invites |
| Wallet created | `wallet_created` | the DSO's wallet | the clinic's wallet |
| KYC opened, refused, verified (older entries only: wallets have had no KYC since 2026-12-10) | `kyc_started`, `kyc_refused`, `kyc_verified` | the DSO's wallet | a stand-alone clinic's wallet |
| Funding started; succeeded or failed | `funding_started`, `funding_succeeded`, `funding_failed` | the DSO's wallet | a stand-alone clinic's wallet |
| Webhook secret viewed | `webhook_secret_viewed` | | yes |
| OpenDental keys changed, or refused by OpenDental | `practice_keys_changed` | | yes |
| CRM key or location changed, or refused by the CRM | `crm_connection_changed` | | yes |
| Chair map changed | `chair_map_changed` | | yes |
| Clinic renamed (old and new name) | `clinic_renamed` | | yes |
| Timezone changed (old and new), or refused | `clinic_timezone_changed` | | yes |
| New webhook secret (the old one stopped at once) | `webhook_secret_rotated` | | yes |
| Syncing restarted after new OpenDental keys | `practice_keys_resumed` | | yes |
| Failed changes resent to OpenDental (our team) | `changes_resent` | | yes |

Money is in the log of whoever runs it: the DSO for its own wallet and its clinics, a
stand-alone clinic for its own. A DSO clinic's log has no money rows: what reached its wallet
is in the wallet ledger. A DSO clinic's wallet is never funded directly; its money comes only
by transfer from the DSO's treasury (`POST /dsos/{dso_id}/clinics/{clinic_id}/wallet-transfer`,
the DSO's admins and managers). Its wallet is created by the clinic's own admin or manager,
and the row names whoever did.

Everything else about a clinic stays in the clinic's own log. Not tracked yet: role changes,
removing a member, switching a clinic back on, and deleting a clinic (no routes for them yet).
Sign-in lockouts are not tracked. A settings row never holds a key or a secret.

- **Saved with the change.** `services/audit_logs.record_event` joins the caller's transaction:
  a change is never saved without its row, nor a row without its change.
- **Final.** Neither the app (an ORM check) nor the database (the `audit_logs_are_final`
  trigger) changes or deletes a row. A later migration that must rewrite rows drops the trigger
  first.
- **Fresh start.** Rows from before these logs (and the journal's steps, internal wallet saves)
  stay in the same table for our team only (`shown` is false); no log shows them.
- **Cache.** Pages are cached in Redis per log: the first page 60 s, older pages 1 h, since rows
  never change. A commit that writes a row drops its logs' cached pages at once
  (`database.AppSession`, used by requests, the worker and the tools alike). Without Redis,
  pages are read from the database.

Revision `f4a100000006` adds the columns (all nullable, `shown` false by default), an index per
log and the trigger. Apply it before deploying this code: readiness reports "upgrade required"
without it, and older code ignores the new columns.

### Clinic settings

A clinic's own page for what it needs to keep syncing: its OpenDental keys, its CRM key and
location, its chair map, its webhook secret, and its name and timezone. The clinic's whole team
sees it; its admins and managers change it. No DSO role opens it: the DSO runs the business,
the clinic's team runs the clinic. A switched-off clinic's settings cannot be changed (403).

```
GET    /clinics/{clinic_id}/settings                     the page (can_edit: may this person change it)
PUT    /clinics/{clinic_id}/settings/dental-keys         {"developer_key", "customer_key"}
PUT    /clinics/{clinic_id}/settings/crm-connection      {"api_key", "location_id", "calendar_id"}
PUT    /clinics/{clinic_id}/settings/chair-map           {"chair_map": {"Scheduled": [{"calendar_id", "operatories": [1, 2]}]}}
PATCH  /clinics/{clinic_id}/settings                     {"clinic_name"?, "clinic_timezone"?}
POST   /clinics/{clinic_id}/settings/webhook-secret      (no body)
```

- **Keys are never shown back.** Once saved, a key never leaves the server. The page says whether
  every key is saved, who changed it and when (name and email; empty for keys saved before this
  page, or when that person's account is gone). Not even the last four characters.
- **Keys are checked before they are saved.** New OpenDental keys read the clinic's chairs
  (`GET /operatories`, no patient data); a new GoHighLevel key, location and calendar read the
  location (`GET /locations/{id}`), then the calendar (`GET /calendars/{id}`, which names its
  location). Each is tried once, as a person is waiting. If the provider clearly refuses them,
  nothing is saved (400, and a `refused` row in the clinic's log): keys refused, no such
  location or calendar, or a calendar of another location. If it cannot answer (down, slow), or
  answers about the calendar in a way GoHighLevel does not document, they are saved anyway and
  the answer has `"checked": false`: wrong keys then only hold the clinic's changes, with an
  alert, as before. A wrong key does not trip the provider's circuit breaker for the clinic's
  line (only outages do).
- **The CRM key, location and calendar change together.** A GoHighLevel calendar belongs to one
  location, and it is the calendar appointments from OpenDental are booked on, so a clinic
  without a readable one counts as "settings incomplete". The page shows the location and
  calendar ids (they are not keys); the log names what changed ("Changed the GoHighLevel
  location from A to B, calendar from C to D and key"). Saving the same values again changes
  nothing.
- **New dental-system keys restart a waiting line.** If the dental system had rejected the old
  keys, the line starts again at once and the answer has `"sync_restarted": true`. The keys and
  the restart are saved in one commit (`clinic_line.restart_after_new_keys`), and the worker is
  woken after it: saved apart, a stop between them left the keys saved and the line waiting for
  good (the recovery sweep skips a line waiting for keys). The clinic is read again after the
  keys are checked, so a line that rejected the old keys during the check is restarted too.
- **A new CRM location on another clock is still saved**, with a warning in the answer: a clinic
  moving to such a location changes both, and neither may block the other. Until the clocks
  agree, the line holds the clinic's changes (none are lost).
- **The timezone** can be changed only to the clock the CRM location keeps (checked as at
  registration; allowed when the CRM cannot say). Appointments already booked are not touched.
- **The chair map** follows registration's rules. Changes held for a calendar with no chair go
  through at their next retry (one already in the dead queue needs `tools.sync_line replay`).
- **The webhook secret** is on the clinic's webhook setup page (`GET /webhook/{clinic_id}/webhook-config`):
  the URL, the header name and the current secret, for the clinic's whole team, staff included.
  Each view is in the clinic's log ("Viewed the webhook secret"); no DSO role opens it.
- **A new webhook secret stops the old one at once** (the owner's decision of 2026-12-06): a
  secret still accepted after it is replaced is a way in. The answer has the new secret and a
  `message` to show with it ("The old secret has stopped working. Paste this one into your
  GoHighLevel workflow now: until you do, appointments booked in GoHighLevel won't sync to
  OpenDental."). Until it is pasted, the CRM's webhooks are refused (403, counted on the clinic
  as before).
- **The whole clinic team is told in the app** when the secret changes, staff included, no DSO
  role, nobody emailed (the person who rotated already knows): a notification, problem
  `webhook_secret_changed`, "Kemi made a new webhook secret on 06 Dec 14:05 (Africa/Lagos). The
  old one has stopped working. Paste the new secret into your GoHighLevel workflow now, or
  appointments booked in GoHighLevel won't sync to OpenDental." It is saved in the same commit as
  the new secret, so the secret never changes without the team hearing of it. It stays open (and
  shows on the DSO's clinic list) until the CRM sends a webhook with the new secret, which closes
  it; rotating again closes it and tells everyone afresh (`sync_alerts.tell_team`). A webhook
  closes it only if the secret it was let in with is still the clinic's current one, checked in
  the statement that closes it (`sync_alerts.resolve_code_while`): one let in just before a
  rotation does not close the notice about the newer secret, which the CRM does not have yet.
- **Pages already open are not updated** (the owner's choice): a page opened after a rotation
  shows the new secret; one already open shows it after a refresh. The frontend drops its own
  cached webhook config after its rotate.
- **A switched-off clinic's settings cannot change**, also when the DSO switches it off while the
  dental system or CRM is being asked about new keys, a new location or a new timezone (Codex,
  2026-12-06). "Switched on" is checked first, and again right before the save, on the clinic
  read again and locked until the save commits (`clinic_settings._still_on`, `SELECT ... FOR
  UPDATE`): a switch-off at that moment waits for the save. Refused, nothing is saved or logged.
- **A webhook secret with an accent or other non-ASCII character in it is a wrong secret** (403,
  counted on the clinic like any other), not a crash: the two secrets are compared as bytes
  (`security/webhook_secret.py`; Codex, 2026-12-06).
- **Every change is in the clinic's log** (category `settings`): who changed what. Keys and
  secrets never; plain settings show the old and new value ("Changed the timezone from UTC to
  America/New_York").

Where the keys live: `clinic_integrations`, one row per clinic and connection (`practice`,
`crm`), so another CRM or dental system is a new provider name and new credential names, not
new columns (`services/clinic_connections.CREDENTIAL_NAMES`). Each credential is encrypted on
its own; the CRM's row also holds the webhook secret (only the current one).
The clinic is loaded with its rows (`RegisteredClinics.integrations`, one more query per
query), so `clinic.connection("practice")` works anywhere, also in async code.

Revision `f4a100000007` creates the table and copies every clinic's encrypted keys into it as
they are (no encryption key needed). The old columns on `registered_clinics` stay, may be empty
from now on, and are no longer read: the code still on Render keeps working between the
migration and the deploy. A later migration drops them. A clinic the old code registers in that
window has its keys only in the old columns, so the copy runs again once the new code is live:

```
alembic upgrade head                                 # f4a100000002 .. f4a100000008, in order
# deploy the new code (backend and frontend together: the clinic form sends emr_type)
python -m tools.copy_clinic_connections              # how many clinics registered in between
python -m tools.copy_clinic_connections --apply      # copy them
```

Each copy skips clinics that already have their connection, so it can run any number of times;
the tool runs the migration's own statements, so the two cannot drift apart. Readiness reports
"upgrade required" without the table.

`tests/test_mvc_architecture.py` fails if an `async def` never awaits or a session call
(`commit`, `execute`, ...) is not awaited.

Billing controllers share `controllers/billing/dependencies.py` (per-request ToroForge
clients) and `controllers/billing/errors.py` (provider-error mapping); the sync-log
streams share `controllers/sync_logs/streaming.py`. A live update arrives as the SSE event
`sync_logs_changed`, and the JSON in it has the same `type` (one constant,
`sync_log_events.SYNC_LOGS_CHANGED`). Until 2026-12-07 the JSON said `sync_logs_chnaged`.

For example, edit `app/controllers/auth/login.py` for login behavior. The old
`auth/login.py` path aliases that same module for existing imports. Old queued
`workers.workers.process_crm_load_job` references still resolve; new code uses
`app.infrastructure.workers.appointments.work_through_clinic_job` (an old job just wakes its clinic's line). Keep compatibility
modules until callers and queued jobs have been audited. The full mapping is in
`docs/mvc_module_map.json`.

The single continuously updated teaching document is
`docs/FumiSync_Junior_Developer_Guide.docx`, generated from
`docs/junior_developer_guide.md`. It includes before/after examples, decision
tradeoffs, tests and independent debugging exercises.

### Emails: sign-up codes, password reset, invites, new clinics

The owner's rules (2026-12-08): **no code, no account**. A 6-digit code works once and dies after 10
minutes (checked once the code's row is ours: a check that waited for another one of the same
address cannot slip in late) or 5 wrong tries; one address gets at most one code email a minute and five an hour.
Google sign-ups, and every account that existed before, count as verified.

**The API never sends an email.** It saves the email in an outbox (`outbound_emails`) in the same
commit as what it is about, then rings the worker; the worker sends it (`services/account_emails.py`)
on its own queue (`account_emails`). The worker's queues take turns (Codex review, 2026-12-09:
`LineWorker` is RQ's round-robin worker): after a job from one queue it serves the next one that
has work, so a long burst of clinic changes never keeps a sign-up code waiting, and the other way
round. On start it serves account emails first, because a person is waiting for their code. A failed delivery is tried again after 30 s, 1, 2, 5 and 15 min, then 1 and 3 h,
until its deadline (a code's own 10 minutes, an invite's expiry; two days otherwise): an email not
sent by then is dropped. A newer email to the same person of the same kind (a new code, a new
invite to the same team) replaces one still waiting. Once sent, an email's content (codes,
links) is emptied. The recovery sweep rings the worker for retries and lost rings, and removes
sign-ups older than a day, dead codes, and emails finished 30 days ago.

| Email | When | Sent to |
| --- | --- | --- |
| Verification code | `POST /register`, `/register/resend-code`, a login before the code was entered | The address signing up |
| Password reset code (or, for a Google account, "use Continue with Google") | `POST /password/forgot` | The account's address |
| Password changed | `POST /password/reset` | The account's address |
| Invite (link to `/accept-invite?token=…&email=…`) | A DSO or clinic invite | The invited address |
| Clinic registered (link to `/clinic/{id}/settings`) | A new clinic | Who registered it, and the DSO's owner |

Every email uses one layout (`app/emails/layout.html`, the FumiSync wordmark on the site's colours)
with a plain-text copy, and ends with "FumiSync never asks for your password, codes or card
details". The wording lives in `app/emails/messages.py`. What people typed is escaped, and a
person's full name may hold no link or email address (2 to 80 characters): names reach other
people's inboxes ("{name} invited you").

**Sign-up flow, for the frontend:**

1. `POST /register` with `full_name` (was `username`), `email`, `password` answers **202**
   `{message, email, code_expires_in, resend_after}`. No account exists yet: show the code screen.
2. `POST /register/verify` with `email`, `code` and the same `password` answers **201** with the
   login tokens and cookies, as login does. The password is asked again so that someone who signs
   up again with the same email (and their own password) can never get the account when the real
   owner types the code; keep it in memory from step 1.
3. `POST /register/resend-code` with `email` (429 within a minute of the last code, with the wait).
4. `POST /login` answers **403** "Finish signing up…" for a sign-up still waiting for its code
   (the right password); a new code is emailed. Show the code screen.
5. `POST /register/google`: `full_name` is optional (Google's name is used); a sign-up waiting for
   a code with that email is dropped, since Google has proved the email.
6. `POST /password/forgot` with `email` always answers **202** the same; `POST /password/reset`
   with `email`, `code`, `new_password` changes it and signs out every device. Every refused reset
   (wrong, expired or used code, too many tries, no account, an account moved to Google since)
   answers **400** with the same words, so the answer never tells whether an email has an account
   (Codex review, 2026-12-09). Show that message as it is.
7. `GET /me/workspaces` returns `full_name` (was `username`).

**Deploying:** revision `f4a100000009` renames `users.username` to `full_name` and adds
`pending_signups`, `email_codes` and `outbound_emails`; apply it with the new code (the old code reads
`username`). The worker must run, or no code arrives. Only the worker needs the SMTP key.

## Prerequisites

- Python 3.11 or newer
- PostgreSQL database reachable from the app
- Redis instance for rate limiting/session-related infrastructure
- ToroForge/Toronet credentials and base URLs
- Google OAuth client ID if Google sign-in is enabled

The current database connector uses `sslmode=require`, so a managed PostgreSQL instance with SSL support is recommended for review and deployment.

## Required Services

The backend needs these services before a reviewer can run the full wallet flow:

- PostgreSQL with SSL enabled. The app builds a database URL from `DATABASE_USERNAME`, `DATABASE_PASSWORD`, `DATABASE_HOSTNAME`, `DATABASE_PORTNAME`, and `DATABASE_NAME`.
- Redis. `REDIS_URL` holds the job queues, pacing, rate limits and sign-in attempts. `REDIS_CACHE_URL`
  (optional) is a second server for page caches and live screen updates; empty, they share `REDIS_URL`.
  See [Two Redis servers](#two-redis-servers).
- ToroForge/Toronet credentials and provider URLs. Top-ups (starting one, confirming its payment) and the daily project-wallet check call ToroForge. Opening a wallet and transfers do not.
- Google OAuth client ID only if Google sign-in is being used. Email/password registration and login can be reviewed without using Google OAuth directly.

## Local Setup

Clone the repository:

```powershell
git clone https://github.com/FunmiSync/FunmiSync-Dental-Solution-.git
cd FunmiSync-Dental-Solution-
```

Create and activate a virtual environment:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

Install dependencies:

```powershell
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

If an existing virtual environment is already present, run the same install command again to sync missing packages:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Create your local environment file:

```powershell
Copy-Item .env.example .env
```

Edit `.env` and fill in the database, Redis, Google, and ToroForge values for your environment.

Generate a Fernet encryption key for `ENCRYPTION_KEY`:

```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Run database migrations:

```powershell
alembic upgrade head
```

If `alembic` is not on your shell path, use the virtual-environment executable:

```powershell
.\.venv\Scripts\alembic.exe upgrade head
```

Start the API:

```powershell
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

Or start it through the virtual environment:

```powershell
.\.venv\Scripts\uvicorn.exe main:app --reload --host 127.0.0.1 --port 8000
```

Open the API docs:

```txt
http://localhost:8000/docs
```

Health check:

```txt
GET http://localhost:8000/
```

Expected response:

```json
{
  "status": "running",
  "message": "Welcome to PMS CRM Sync API"
}
```

The first endpoint to open is `GET /`. If that returns the health-check response above, open `/docs` and continue with the authenticated reviewer flow.

## Environment Variables

Use `.env.example` as the source of truth for required configuration. Do not commit real `.env` files.

Core groups:

- Database: `DATABASE_USERNAME`, `DATABASE_PASSWORD`, `DATABASE_HOSTNAME`, `DATABASE_PORTNAME`, `DATABASE_NAME`
- Auth/security: `SECRET_KEY`, `ALGORITHM`, `ACCESS_TOKEN_EXPIRE_MINUTES`, `REFRESH_TOKEN_EXPIRE_DAYS`, `INVITE_TTL_HOURS`, `ENCRYPTION_KEY`, `HASH_KEY`
- Infrastructure: `REDIS_URL`, `REDIS_CACHE_URL` (optional), `BACKEND_BASE_URL`
- Email (needed for email sign-up): `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `EMAIL_FROM`, `EMAIL_REPLY_TO`, `ALERT_EMAILS_ENABLED`, `FRONTEND_BASE_URL`
- OpenDental pace (optional): `OPENDENTAL_PACE_SECONDS`
- Google auth: `GOOGLE_CLIENT_ID`
- ToroForge/Toronet: `TOROFORGE_NETWORK`, `TOROFORGE_BASE_URL`, `TOROFORGE_CONNECTW_URL`, `TOROFORGE_DEPLOYER_URL`, `TOROFORGE_ADMIN`, `TOROFORGE_ADMINPWD`, `TOROFORGE_PROJECT_ADDRESS`
- FumiSync's top-up fee (optional, off until set): `FUNDING_CARD_FEE_RATE`, `FUNDING_BANK_FEE_USD`

Required values:

| Variable | Required | Purpose |
| --- | --- | --- |
| `DATABASE_USERNAME` | Yes | PostgreSQL username |
| `DATABASE_PASSWORD` | Yes | PostgreSQL password |
| `DATABASE_HOSTNAME` | Yes | PostgreSQL host |
| `DATABASE_PORTNAME` | Yes | PostgreSQL port, usually `5432` |
| `DATABASE_NAME` | Yes | PostgreSQL database name |
| `SECRET_KEY` | Yes | JWT signing secret |
| `ALGORITHM` | Yes | JWT signing algorithm, usually `HS256` |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | Yes | Access token lifetime |
| `REFRESH_TOKEN_EXPIRE_DAYS` | Yes | Refresh token lifetime |
| `INVITE_TTL_HOURS` | Yes | Team invite expiration window |
| `ENCRYPTION_KEY` | Yes | Fernet key for encrypted stored secrets |
| `HASH_KEY` | Yes | Separate HMAC/hash secret |
| `REDIS_URL` | Yes | The ops Redis: job queues, pacing, rate limits, sign-in attempts. Set its server to `noeviction` |
| `REDIS_CACHE_URL` | No | The cache Redis: page caches, live screen updates. Set its server to `volatile-lru`. Empty: `REDIS_URL` |
| `BACKEND_BASE_URL` | Yes | Public or local backend URL used by generated links |
| `GOOGLE_CLIENT_ID` | Yes | Google OAuth client ID when Google auth is enabled |
| `TOROFORGE_NETWORK` | Yes | ToroForge/Toronet network name, for example `testnet` |
| `TOROFORGE_BASE_URL` | Yes | ToroForge API base URL |
| `TOROFORGE_CONNECTW_URL` | Yes | ConnectW URL. Unused since wallets lost their KYC (2026-12-10), but the settings still require it |
| `TOROFORGE_DEPLOYER_URL` | Yes | ToroForge deployer URL |
| `TOROFORGE_ADMIN` | Yes | ToroForge admin credential |
| `TOROFORGE_ADMINPWD` | Yes | ToroForge admin password |
| `TOROFORGE_PROJECT_ADDRESS` | No | FumiSync's project wallet at ToroForge, which every top-up is paid into. Empty: the admin address, `TOROFORGE_ADMIN`. Set it on the API and the worker alike. See "Wallets are FumiSync's own" |
| `SMTP_HOST` | For email sign-up | SMTP server for every FumiSync email (any provider; Resend: `smtp.resend.com`). Unset: no email is sent, so nobody can finish an email sign-up. Only the worker sends email |
| `SMTP_PORT` | No | `587` (STARTTLS, the default) or `465` (TLS) |
| `SMTP_USERNAME`, `SMTP_PASSWORD` | No | SMTP login, if the server needs one (Resend: `resend` and a sending-only API key) |
| `EMAIL_FROM` | For email sign-up | Sender, e.g. `FumiSync <notifications@notify.fumisync.com>`; falls back to `ALERT_EMAIL_FROM` (its old name) |
| `EMAIL_REPLY_TO` | No | Where replies go, e.g. `support@fumisync.com` |
| `ALERT_EMAILS_ENABLED` | No | `true` to email clinic managers about sync alerts; off by default (in-app alerts are always on) |
| `FRONTEND_BASE_URL` | No | The app's address in emails (invite links, settings links); defaults to `https://www.fumisync.com` |
| `FUNDING_CARD_FEE_RATE` | No | FumiSync's fee on a card top-up, as a fraction of the amount: `0.003` is 0.3%. Defaults to `0` (no fee). See "FumiSync's fee on a top-up" |
| `FUNDING_BANK_FEE_USD` | No | FumiSync's flat fee on a USD bank-transfer top-up, in dollars: `1.00`. Defaults to `0` (no fee) |
| `OPENDENTAL_PACE_SECONDS` | No | Seconds between two calls to one OpenDental database, across every FumiSync process; defaults to `1` (OpenDental's limit; `0.5` with its Enterprise plan). `0` is for the tests only |

## ToroForge / Toronet Usage

Every wallet is FumiSync's own: a name and a balance in FumiSync's ledger (owner, 2026-12-10).
ToroForge/Toronet is where money comes in: every top-up is paid into FumiSync's project wallet at
ToroForge, which holds the money behind every balance.

Main integration points:

- Opening a wallet for a DSO's treasury, a stand-alone clinic or a DSO's clinic: a name, at once, no provider call.
- Top-ups for the DSO treasury and stand-alone clinic wallets (a DSO's clinics get money only from their DSO), through ToroForge's checkout.
- Confirming a top-up from ToroForge's record of the payment.
- Ledger entries for top-ups and transfers.
- DSO-to-clinic transfers: a move in the ledger, at once.
- A daily check that the project wallet holds at least every balance together.
- Planned premium-service debits for billable events such as eligibility checks, patient messaging, appointment reminders, and AI-assisted calls.

The code lives in:

```txt
app/services/billing/                     wallets, top-ups, transfers and the ledger
app/controllers/billing/                  the routes
app/infrastructure/providers/toroforge/   ToroForge's HTTP client
```

(The older paths, `billing/toroforge/` and `api/routers/toroforge_endpoint/`, still import them.)

Important endpoints:

```txt
POST /toroforge/clinics/{clinic_id}/wallet
POST /toroforge/dsos/{dso_id}/wallet
POST /toroforge/dsos/{dso_id}/clinics/{clinic_id}/wallet
GET  /toroforge/wallets/{wallet_id}/funding/fee?amount=1000&payment_type=card
POST /toroforge/wallets/{wallet_id}/funding
POST /toroforge/wallets/{wallet_id}/funding/{payment_transaction_id}/verify-deposit
POST /toroforge/wallets/{wallet_id}/funding/{payment_transaction_id}/cancel
POST /toroforge/dsos/{dso_id}/clinics/{clinic_id}/wallet-transfer
```

### Wallets are FumiSync's own

FumiSync issues a wallet itself, at once, from a name, with an address of its own (owner,
2026-12-10). There is no ToroForge wallet behind it: no KYC, no password. The code is
`app/services/billing/wallet_service.py`.

- **A name.** `POST .../wallet` takes `{"name": "Harbour Dental"}`. Extra spaces are dropped. It
  need not be unique: two wallets may share one. A name has at most 80 characters and no control
  characters (400).
- **An address, unique across FumiSync** (`app/domain/wallet_address.py`), like
  `FSW-KEWE-9149-B331`: "FSW", then eleven random characters and a check character. The
  characters are Crockford's base32 (no I, L, O or U, so none reads as another; O, I and L typed
  by mistake read as 0, 1 and 1), and the check character (Luhn mod 32, as on a card number)
  catches any one mistyped character. It is never shaped like a blockchain address (`0x...`):
  someone could send real tokens to one on chain, and nobody holds it. The database refuses a
  second wallet with the same address (`uq_wallet_address`); the one-in-tens-of-quadrillions draw
  of an address already given is drawn again. Every wallet read and every new wallet carries
  `address`.
- **One wallet per clinic, one per DSO.** Asking again for a clinic or DSO that has a wallet
  answers that wallet with 200 (201 when made), whatever name is sent. No Idempotency-Key is
  needed. Who may open one is as before (`security/wallet_access.py`).
- **Active at once**, in USD, with a balance of 0. The audit log reads "Created the wallet Harbour
  Dental".
- **Sending goes to an address.** A DSO's clinic gets money only from its DSO. The DSO picks the
  clinic on its dashboard, which shows the clinic's wallet address, and the transfer carries it
  (see *Money from the DSO to its clinic*). A DSO and a stand-alone clinic add money by top-up.
- **Where the money is.** Every top-up is paid into FumiSync's project wallet at ToroForge
  (`TOROFORGE_PROJECT_ADDRESS`, or the admin address when that is empty;
  `app/services/billing/project_wallet.py`). A wallet's balance is what our ledger says. Spending
  only lowers it in our ledger; nothing moves at ToroForge.
- **The daily check.** Once a day the worker's sweep compares the project wallet's balance at
  ToroForge with every wallet's balance added together. If the project wallet holds less, our
  team gets an error in the logs, "The project wallet holds less than the customers' balances
  together", with both numbers. What it holds beyond that is FumiSync's: fees, and what customers
  have spent. If ToroForge does not answer, the next sweep tries again.

**Deploying migration `f4a100000019`.**
- Each wallet's name is its old ToroForge username. A wallet with none is named "Wallet <its
  id>". Each wallet is given an address (the migration's own copy of the address maker, checked
  against the app's by a test).
- Pending and failed wallets become active. Dropped: the ToroForge columns (address, encrypted
  password, KYC, last sync), the wallet creation requests, the journal rows that held wallet
  passwords, and transfer emails not yet sent.
- It refuses while a transfer is still pending at ToroForge. Settle it first with
  `tools.stuck_operations`, on the previous code.
- Old code cannot run on the new database, nor new code on the old one: `/health/ready` answers
  "not ready". Migrate, then deploy the API and the worker straight away.

### FumiSync's fee on a top-up

Adding money to a wallet (a "top-up") costs the customer a small FumiSync fee on top of the
amount (owner, 2026-12-09). The wallet receives the full amount; the fee is ours. Moving money
between wallets (a DSO to its clinic) has no fee.

| Paid by | Fee | Setting |
| --- | --- | --- |
| Card | 0.3% of the amount ($3 on $1,000) | `FUNDING_CARD_FEE_RATE=0.003` |
| Bank transfer | $1 flat, USD wallets only | `FUNDING_BANK_FEE_USD=1.00` |

Both settings are `0` (no fee) until set. Wire is not offered.

**How it is collected.** The payer is charged the amount and the fee as one payment into
FumiSync's project wallet (since 2026-12-10). The wallet's balance in our ledger grows by the
amount alone, and the fee stays in the project wallet. ToroForge's own processing fee comes on
top of both at its checkout. A bank top-up must be more than its $1 fee. The code is
`app/services/billing/funding_fees.py`.

**What the customer sees first.** `GET /toroforge/wallets/{wallet_id}/funding/fee` (same access
as starting a top-up) answers the amount that reaches the wallet and our fee:

```json
{
  "payment_type": "card",
  "currency": "USD",
  "amount_minor": 100000,
  "fee_minor": 300,
  "amount_display": "$1,000",
  "fee_display": "$3"
}
```

There is **no total**, on purpose. ToroForge adds its own processing fee on its payment page
(we send `feetype` 0, "the customer is charged the fee as a service charge") and does not say
how much beforehand, so any total we showed would not match what the customer pays. The page
should say so: "The payment provider's processing fee is added on the payment page."

**What is kept.** Each top-up saves its fee (`payment_transactions.fee_minor`, migration
`f4a100000015`; older rows read 0). Starting a
top-up answers `fee_minor` too, and the `funding_started` audit row ends ", plus a 3.00 USD fee".

**Finding the payment afterwards.** ToroForge is asked for the amount with our fee, and at least
that much must arrive in the project wallet on Toronet (see *ToroForge's real replies*). Only the
amount is credited; the fee stays in the project wallet. The first real paid top-up (2026-12-10,
$3.00 by card, fee 1¢) showed it: $3.0132 arrived, our $3.01 plus the cent the card charge was
rounded up by. Bank transfer is not offered yet.

### A top-up's receipt

When a top-up succeeds (its deposit is confirmed and the wallet credited), FumiSync tells people
about it (owner, 2026-12-10). The code is `app/services/billing/funding_receipts.py`.

| Who | What they get |
| --- | --- |
| Whoever started the top-up | An email receipt (`funding_receipt`), with the same receipt attached as a PDF |
| Everyone else who can see the wallet | A bell notice, kind `wallet_topped_up`: "The DSO's wallet was topped up with $500.00 by Tola Adeyemi." |

- **"Can see the wallet"** follows `security/wallet_access.py`. For the DSO's own wallet, that
  is the DSO's team. For a stand-alone clinic's wallet, it is that clinic's team.
- **Only the person who paid gets the email.** Someone else may confirm the deposit; the
  receipt still goes to whoever started the top-up (`payment_transactions.started_by_user_id`).
- **A failed top-up sends nothing.**

**What the receipt shows.**
- The total paid, made of three parts:
  - the amount added to the wallet;
  - FumiSync's fee;
  - ToroForge's processing fee, which the customer paid on ToroForge's payment page.
- The receipt number, which is the payment's own id.
- The date paid, the payment method, who paid, and which wallet was paid into.
- The wallet's balance after the top-up, and ToroForge's reference.

There is no company registration number, as the owner asked. Times are in the clinic's own time
zone. A DSO has no time zone, so its receipts use UTC.

**Where the processing fee comes from.** ToroForge's payment record reports its fee (`TX_Fee`),
but not always in the same unit: cents on the unpaid $5.00 record (157.5), dollars on the paid
$3.00 one (1.5468, shown as $1.55). So the record must add up: its card charge (`TX_Amount`) less
its fee is what Toronet shows arrived, in dollars or in cents, and the fee is read in that unit
(see *ToroForge's real replies*). It is saved on the payment as
`payment_transactions.provider_fee_minor` (migration `f4a100000017`), so the accounts can find
it. When the record has no fee, or one that adds up in neither unit, the receipt says "Not
reported", and its total is labelled "Total, without the processing fee".

**How it is sent.**
- The receipt and the notices are saved in the same transaction that credits the wallet.
- They are saved under a savepoint, so a failure in them is logged and never stops the credit.
- A deposit confirmed twice is credited once, so people are told once.
- The worker builds the PDF and sends the email; the API never sends email.
- If the PDF cannot be built, the email still goes without it, because the email itself is a
  full receipt.

**How the PDF is made.** It is one A4 page in the app's colours. The text is Inter, cut down to
the Latin letters, and its license is in `app/emails/fonts/OFL.txt`. The libraries are fpdf2,
with uharfbuzz for text shaping, so Yoruba names print with their tone marks over the right
letters (Ọlọ́ṣẹ). Characters the font lacks, such as emoji, are left out.

**What the frontend must do.** The bell has a new kind, `wallet_topped_up`. A notice about the
DSO's own wallet has `dso_id` set and `clinic_id` and `clinic_name` null: link it to the DSO's
wallet. A notice about a stand-alone clinic's wallet has `clinic_id` set.

### A top-up nobody confirms: found, or expired

A person who starts a top-up may pay and never come back, or never pay at all (ToroForge's
checkout page was down for maintenance, say). Nobody needs to press "check" for the money to
arrive, and nothing waits long (owner, 2026-12-10). The code is
`app/services/billing/top_up_confirmation.py`; the recovery sweep rings it through the
stuck-actions job every few minutes.

- **No transaction ID, no top-up.** ToroForge gives the payment's ID the moment it takes a
  payment, with the checkout link, before anyone pays. A start that comes back without one is
  failed at once (`funding_service.StartWithoutId`, the API answers 502): the link is never shown,
  nothing was charged, and the wallet can start another straight away.
- **10 minutes after it started**, the worker asks ToroForge for the payment by its ID (read-only,
  the same lookup "I've paid, check it" uses), and keeps asking on each sweep:
  - **paid** (the record, for that ID, amount, currency and the project wallet, shows the money
    on chain; see *ToroForge's real replies*): added at once, exactly as a check by hand would,
    receipt and notices included, by FumiSync in the audit log;
  - **not paid yet** (the record says nobody paid, or ToroForge answered with no record: an
    empty `data` list): it waits;
  - **ToroForge did not answer, or answered without a `data` list** (an error message while its
    API is down): it waits, logged as a warning (`toroforge_records.answered`). Never expired on a
    failed lookup: the payer may have paid meanwhile, and would be told it expired;
  - **a record that does not match** (another amount or wallet): left for a person, logged as an
    error, never added and never expired.
- **An hour with no payment**: the top-up expires (`EXPIRE_AFTER`). The payment is closed
  (canceled) and its ledger row failed; no money was taken, and the wallet's activity shows it as
  `expired`, "No money moved". Whoever started it gets a bell notice, kind `top_up_expired`
  ("No money was taken: your top-up of $500.00 to ... expired, ..."), and the audit log reads
  "Adding 500.00 USD to ... expired: no payment reached ToroForge within an hour. No money was
  taken." Nobody else is told: nobody else was waiting for it. There is no email.
- **Back from the checkout, to the right payment**: the server adds `payment=<id>` to both return
  links before it gives them to ToroForge (`funding_service.returning_to`; the links' other
  parameters are kept, and a `payment` the caller sent is replaced). The return pages work on that
  payment only, never "the newest": someone with two top-ups open would otherwise check, or
  cancel, the other one. A link without it (if ToroForge ever drops it) checks nothing, and the
  worker settles the top-up as above.
- **Cancelled on ToroForge's page**: ToroForge's checkout has a cancel button, which brings the
  payer back to FumiSync's "Payment cancelled" page (`/funding/cancel`). That page calls
  `POST /toroforge/wallets/{wallet_id}/funding/{payment_transaction_id}/cancel` (owner,
  2026-12-10), so the top-up closes at once instead of after the hour. Only whoever started the
  top-up may call it (403 for anyone else, 404 for one not in that wallet). FumiSync asks
  ToroForge first, because the payer may have paid in another tab before pressing cancel in an
  old one:
  - **not paid** (ToroForge's record says so, or it has no record): closed as cancelled
    (`outcome: "cancelled"`). The ledger row is failed, the wallet's activity shows `cancelled`,
    and the audit log reads "Cancelled adding 500.00 USD to ... on ToroForge's checkout page. No
    money was taken." It is not a failed payment (the month's count leaves it out) and there is
    no bell notice: the payer is on the page;
  - **paid**: added, never cancelled (`outcome: "added"`);
  - **paid but not on Toronet yet, a record that does not match, or a start without ToroForge's
    ID**: left pending for the worker (`outcome: "pending"`);
  - **ToroForge did not answer** (down, or a reply without a `data` list while its API is):
    not cancelled, and nothing says "no money was taken", because nothing shows it (review,
    2026-12-17; it used to be cancelled at once, so a payer who had paid in another tab during
    the outage was told no money was taken, and could pay again). The page gets
    `outcome: "pending"` with its own `message` ("Your checkout is closed, but ToroForge could
    not be reached to confirm that no payment was made ... Please wait for that before trying
    again."). The top-up stays pending with the cancel noted on it (`details.cancel_asked_at`),
    and the worker asks about it on its next run, without the first check's 10 minutes: as soon
    as ToroForge says nobody paid it is cancelled, whatever its age, with the same audit line in
    the payer's name and a bell notice (kind `top_up_expired`: "No money was taken: your top-up
    of $500.00 to ... is cancelled, now that ToroForge has confirmed no payment was made.");
    if somebody did pay, it is added.
  - One already closed (cancelled, expired or failed) answers `cancelled`, and one already added
    answers `added`, without asking ToroForge again.
- **Paid late**: an expired or cancelled top-up is still looked up once an hour for 7 days
  (`LATE_FOR`). If it was paid after all, it is added then (audit `funding_arrived_late`) and the
  receipt goes out as usual. So the hour, or a cancel, only decides how long "Pending" shows; it
  never loses anyone money.
- **Shown paid, but not addable yet, after it was closed** (review, 2026-12-17): when a late
  look finds ToroForge's record showing a payment whose money cannot be added yet (not minted,
  not on Toronet, Toronet not answering, or the wallet could not take it), the top-up is opened
  again at once: pending, as its record says, the ledger row pending, audit `funding_reopened`,
  worker count `top-up reopened`. From there it is asked about on every run for as long as it
  takes, like any pending top-up, and our team is told in the log while its money stays away.
  Before, it stayed closed and was asked about only until its 7 days ended: one ToroForge
  called paid on the sixth day, its money not on Toronet yet, was dropped on the seventh and
  stayed "no money was taken" for good, with the card charged.
- **Once paid, never "unpaid" again**: the first time ToroForge's record names a top-up's chain
  transaction and its money is not added there and then, that is noted on the payment
  (`details.toroforge_paid_at`). Such a top-up is never expired and never cancelled as unpaid,
  whatever ToroForge answers later (its API answering wrongly during trouble, or a refund): it
  stays pending, with an error in the log for a person.
- **No connection held while a provider is asked** (review, 2026-12-17): the worker's check, the
  payer's cancel and "I've paid, check it" read what they need, end that transaction, and only
  then ask ToroForge and Toronet. Whatever they do with the answer starts a new transaction and
  checks the top-up again under its row lock, so one settled meanwhile is left alone. A slow
  provider no longer keeps a database connection waiting with it.
- **Two runs at once ask once** (review, 2026-12-17): the wallets' job can be on both worker
  processes at a time (one still working when the next sweep rings another), and both pick the same
  top-ups. The second waited for the first one's row lock and then asked ToroForge about the same
  top-up again: two questions for one answer, for every top-up, against ToroForge's own limits (no
  money was ever added twice). Each run now carries when a top-up was last asked as it picked it
  (`checked_at`), and under the row lock leaves one that has been asked about since: worker count
  `top-up asked by another run`. The next run picks it again as usual.

**No answer, no top-up.** A start ToroForge did not answer (a timeout, a server error, a dropped
connection) is failed at once too, and the wallet can start another straight away. Even if
ToroForge made the payment before its answer was lost, the checkout link never reached anyone, so
nobody can pay it. Only a start cut off with no outcome at all (the API restarting mid-call, say
during a deploy) is left pending, and the "Top-up start" row in *Resolving stuck provider actions*
closes it after an hour.

**What the frontend must do.** The bell has a new kind, `top_up_expired`, placed like
`wallet_topped_up` (link it to the wallet). A wallet activity row may have status `expired` or
`cancelled`. The return pages read `payment` from their link and work on that top-up only: the
"Payment cancelled" page calls the cancel route for it, the success page checks it.

### ToroForge's real replies

ToroForge's docs never showed a reply, and the first real top-up (2026-12-10, $5.00 by card,
not paid) showed we read four things wrongly, so no top-up could ever be added. The rules now
live in one place, `app/services/billing/toroforge_records.py`, tested with copies of the real
replies in `tests/test_toroforge_replies.py`:

| What | We read | ToroForge really sends |
| --- | --- | --- |
| The ID when a payment starts | `TX_ID` | `txid`, next to `url` and `kyclink` (`TX_ID` still read) |
| The lookup by ID (`getfiattransactions_txid`) | `result: true` when found | `result: false` even when it found it; the records decide |
| What goes into the wallet | `TX_Amount` in dollars | Unpaid ($5.00, exchange 0): `TX_AmountToken` 5, `TX_Amount` 657.5 in cents. Paid ($3.00, exchange 72): `TX_AmountToken` **0**, `TX_Amount` 4.56 in dollars. Not to be trusted: Toronet proves it |
| The processing fee | `TX_Fee` in dollars | Cents when unpaid (157.5), dollars when paid (1.5468) |
| Unpaid | | `TX_StatusID`, `TX_Approved` and `TX_PaidAmount` all 0, no chain transaction |
| Paid | all three above zero | **None of those three fields at all.** `ChainTXID` empty, `TX_ChainTXID` names the chain transaction |

**When a top-up is added.** Every customer's money lands in the one project wallet, so its
balance cannot say whose payment arrived. Two things must hold:

1. ToroForge's record names its chain transaction (`TX_ChainTXID` or `ChainTXID`): its word that
   the payment was made and minted.
2. Toronet shows that money. Its history of the project wallet (`getaddrtransactions_dollar`,
   `_naira` for NGN, read-only) has a line for that transaction (`EV_Hash`), into the project
   wallet (`EV_To`), of at least what ToroForge was asked for, rounded down to the cent
   (`EV_Value`, in dollars; the real one was 3.0132 for $3.01, an `ImportCurrencyWithCustomFee`).

The first real paid top-up was refused before this ("does not match this funding request"):
its record had none of the fields we waited for and `TX_AmountToken` 0. Until Toronet shows the
money, "I've paid, check it" answers 400 "ToroForge has this payment, but its money hasn't reached
FumiSync's wallet yet" (the app says it's on its way), and the worker keeps asking, never expiring
or cancelling it. An hour on, it logs an error for our team. The worker reads the newest 100
lines of the project wallet's history, so a line pushed past them by many later top-ups needs a
person. An **unpaid record with exchange 72** has not been seen yet: if it, too, lacks the three
fields, unpaid top-ups are never expired after the hour (they stay pending, nothing lost).
**Check it on the next top-up left unpaid.**

### Money from the DSO to its clinic

A transfer is a move in FumiSync's ledger (owner, 2026-12-10): the treasury's balance goes down
and the clinic's goes up, in one commit, and the answer is 201 `completed` at once. No provider is
called, so a transfer is never left pending. The code is
`app/services/billing/wallet_transfer_service.py`.

- **To the clinic's wallet address.** The body carries `to_address`, and it must be the wallet of
  the clinic in the path (owner, 2026-12-10): any other address (the DSO's own treasury, a wallet
  outside the DSO) is refused with 400 "That address is not Harbour's wallet", and nothing moves.
  A mistyped address is refused first, 400 "That isn't a FumiSync wallet address. Check it for
  typos." Capitals, spaces and dashes do not matter. A clinic outside the DSO is still 404.

- **Two transfers at once never spend the same money.** Both wallets are locked, in id order,
  while one is made. The second waits, then sees the lower balance: 409 "DSO treasury wallet has
  insufficient balance".
- **The same Idempotency-Key again** answers the transfer already made, with `reused: true`; no
  money moves twice. The same key with another clinic, amount or currency is refused (400).
  The web app keeps a send's key in the browser until the server answers it (sent, or turned down
  with a 4xx), so the same clinic and amount sent again, even after a reload, reuses it, and the
  send dialog offers to finish it.
- **The DSO's audit log** reads "Sent 25.00 USD to Harbour".

Everyone on the clinic's team gets a notice in the bell (owner, 2026-12-10): "Your DSO (Tola
Adeyemi) sent $250.00 to Harbour's wallet." The person who sent it is skipped if they are on the
clinic's team. There is no email. The code is `app/services/billing/transfer_notices.py`.

- **Each transfer is made once, so the team is told once.**
- **It never stops the transfer.** As with receipts, the notices are saved with it under a
  savepoint, and a failure in them is only logged.

The notice uses the same kind as a top-up's notice, `wallet_topped_up` ("money came into a
wallet you can see"), with `clinic_id` set, so the bell links it to the clinic's wallet.
`transfer_update` notices are older: a transfer ToroForge was slow to confirm. None are made now,
and old ones still show.

## Reviewer Flow

A reviewer can evaluate the main wallet flow with the steps below. Protected endpoints require:

```txt
Authorization: Bearer <access_token>
Content-Type: application/json
Idempotency-Key: <unique-key-for-write-operations>
```

First create or sign in as a user, then create a DSO or standalone clinic through the registration endpoints. Use the returned `dso_id`, `clinic_id`, and login token in the examples below.

1. Confirm the app is alive:

```http
GET /
```

Expected response:

```json
{
  "status": "running",
  "message": "Welcome to PMS CRM Sync API"
}
```

2. Create a DSO treasury wallet (any name; FumiSync gives it a unique address):

```http
POST /toroforge/dsos/{dso_id}/wallet
Authorization: Bearer <access_token>
Content-Type: application/json

{
  "name": "Sunrise Dental Group"
}
```

Example response (201; 200 with the wallet it already had when asked again):

```json
{
  "wallet_id": "11111111-1111-4111-8111-111111111111",
  "scope_type": "dso",
  "clinic_id": null,
  "dso_id": "22222222-2222-4222-8222-222222222222",
  "name": "Sunrise Dental Group",
  "address": "FSW-C99G-K0PM-EH16",
  "status": "active",
  "currency": "USD"
}
```

3. Create a standalone clinic wallet:

```http
POST /toroforge/clinics/{clinic_id}/wallet
Authorization: Bearer <access_token>
Content-Type: application/json

{
  "name": "Harbour Dental"
}
```

Example response:

```json
{
  "wallet_id": "33333333-3333-4333-8333-333333333333",
  "scope_type": "clinic",
  "clinic_id": "44444444-4444-4444-8444-444444444444",
  "dso_id": null,
  "name": "Harbour Dental",
  "address": "FSW-KEWE-9149-B331",
  "status": "active",
  "currency": "USD"
}
```

For a DSO-managed clinic, use this endpoint instead:

```http
POST /toroforge/dsos/{dso_id}/clinics/{clinic_id}/wallet
```

4. Initialize wallet funding:

```http
POST /toroforge/wallets/{wallet_id}/funding
Authorization: Bearer <access_token>
Content-Type: application/json
Idempotency-Key: funding-001

{
  "amount": "100.00",
  "currency": "USD",
  "payment_type": "card",
  "success_url": "https://example.com/funding/success",
  "cancel_url": "https://example.com/funding/cancel",
  "token": "USD",
  "payer_name": "FumiSync Reviewer",
  "payer_address": "123 Demo Street",
  "payer_city": "New York",
  "payer_state": "NY",
  "payer_country": "US",
  "payer_zipcode": "10001",
  "payer_phone": "+15555550100",
  "description": "Reviewer wallet top-up"
}
```

Example response:

```json
{
  "payment_transaction_id": "55555555-5555-4555-8555-555555555555",
  "ledger_entry_id": "66666666-6666-4666-8666-666666666666",
  "status": "pending",
  "external_payment_id": "TORO_TX_123",
  "provider_response": {
    "result": true,
    "TX_ID": "TORO_TX_123"
  },
  "amount_minor": 10000,
  "fee_minor": 30
}
```

5. Verify the deposit after ToroForge confirms the payment. One already added (by the worker, or
   an earlier check) answers from FumiSync's own records without asking ToroForge, so it works
   while ToroForge is down; only for the ID it was added with (another is refused):

```http
POST /toroforge/wallets/{wallet_id}/funding/{payment_transaction_id}/verify-deposit
Authorization: Bearer <access_token>
Content-Type: application/json

{
  "txid": "TORO_TX_123"
}
```

Example response:

```json
{
  "payment_transaction_id": "55555555-5555-4555-8555-555555555555",
  "ledger_entry_id": "66666666-6666-4666-8666-666666666666",
  "wallet_id": "11111111-1111-4111-8111-111111111111",
  "status": "succeeded",
  "currency": "USD",
  "txid": "TORO_TX_123",
  "new_cached_balance_minor": 10000,
  "provider_response": {
    "result": true,
    "data": []
  }
}
```

6. Transfer funds from a DSO treasury wallet to a DSO-managed clinic wallet:

```http
POST /toroforge/dsos/{dso_id}/clinics/{clinic_id}/wallet-transfer
Authorization: Bearer <access_token>
Content-Type: application/json
Idempotency-Key: transfer-001

{
  "to_address": "FSW-KEWE-9149-B331",
  "amount": "25.00",
  "currency": "USD"
}
```

Example response:

```json
{
  "wallet_transfer_id": "77777777-7777-4777-8777-777777777777",
  "sender_ledger_entry_id": "88888888-8888-4888-8888-888888888888",
  "receiver_ledger_entry_id": "99999999-9999-4999-8999-999999999999",
  "from_wallet_id": "11111111-1111-4111-8111-111111111111",
  "to_wallet_id": "33333333-3333-4333-8333-333333333333",
  "status": "completed",
  "amount_minor": 2500,
  "currency": "USD",
  "sender_new_cached_balance_minor": 7500,
  "receiver_new_cached_balance_minor": 2500,
  "reused": false
}
```

It answers 201 at once: a transfer is a move in FumiSync's ledger. The same Idempotency-Key again
answers that transfer, with `reused: true`, and moves nothing.

7. Inspect wallet center and ledger records:

```http
GET /dsos/{dso_id}/billing/wallet_center
GET /clinics/{clinic_id}/billing/wallet_center
```

Original short flow:

1. Register a user.
2. Create a DSO or standalone clinic.
3. Create a clinic wallet or DSO treasury wallet, by name.
4. Initialize wallet funding.
5. Verify a deposit after ToroForge confirms the payment.
6. Create a DSO-to-clinic wallet transfer.
7. Inspect wallet center and ledger responses.

The hosted frontend provides a user-facing demo path:

```txt
https://fumisync-project.vercel.app/
```

## Known Limitations

- Automated contract, unit, mocked HTTP and import/metadata/worker compatibility checks are included. They do not replace a real database/provider integration run or browser frontend testing. The manual reviewer flow above requires working service credentials.
- Premium service wallet debits for eligibility checks, patient messaging, appointment reminders, and AI-assisted calls are part of the billing model and roadmap, but the current submitted backend focuses on wallets, funding, ledger entries, wallet-center reads, and DSO-to-clinic transfers. Charging subscriptions and usage from wallets comes next.
- Full review of wallet funding requires valid ToroForge/Toronet credentials and a real payment (transfers need neither). Without those credentials, reviewers can still inspect the code, run the API, view `/docs`, and validate local setup/migrations.

## Security Notes

- Never commit real `.env` files or production secrets.
- **Rate limits** (`infrastructure/middleware.py`): 100 requests a minute per bucket. A signed-in
  person has their own bucket; anyone else, their IP's. Health checks (`/`, `/health/...`) have
  their own per IP, and each webhook feed (a clinic's CRM, a clinic's dental system, a DSO's
  shared database) its own per sender IP (Codex review #4, 2026-12-09): clinics sharing an IP
  never hold up each other's changes, a busy clinic never makes the API look down, and someone who
  learns a webhook address cannot fill its bucket from elsewhere.
- The CSRF check compares the cookie and header as bytes, so a token with other characters is
  refused (403), not a crash.
- Rotate any secret that has ever been pushed to a public repository.
- Use separate ToroForge credentials for local, staging, and production environments.
- Use HTTPS-only deployments for cookie-based authentication.
- Keep `ENCRYPTION_KEY` stable per environment; changing it breaks decryption of stored encrypted secrets.
- Store production secrets in the deployment provider's secret manager, not in source control.

## Development Commands

Run the API:

```powershell
uvicorn main:app --reload
```

Run migrations:

```powershell
alembic upgrade head
```

Create a new migration:

```powershell
alembic revision --autogenerate -m "describe change"
```

Check Python syntax quickly:

```powershell
python -m compileall app api auth billing core infra caches sdk workers main.py config.py
```

Run the automated checks from the project root, using the configured virtual environment:

```powershell
python -B -m unittest discover -s tests -v
```

The tests install dummy settings in their process and mock/guard service boundaries;
they do not execute migrations or real provider transactions. On macOS/Linux, use
`.venv/bin/python` explicitly if the environment is not activated. Install
`requirements-dev.txt` (the app's requirements plus `fakeredis[lua]`): without it, the pace's
Redis rules are skipped.

A few things only the real services can prove: the lock that lets one process at a time set up a
dental system's sending (a PostgreSQL advisory lock, checked directly and through a transaction
pooler, as production reaches Supabase), the OpenDental pace in a real Redis, across two
processes, migrations `f4a100000012`, `f4a100000017` and `f4a100000018` run by Alembic (in a
schema of their own, dropped after), the two worker processes on a real Redis, and a full cache
Redis dropping pages but never the cache version numbers. `tests/test_real_services.py` runs them against throwaway local containers (never
Supabase or Render), and is skipped without them:

```bash
docker compose -f docker-compose.test.yml up -d --wait
FUMISYNC_TEST_POSTGRES_URL=postgresql+asyncpg://postgres:fumisync-test@127.0.0.1:55432/fumisync_test \
FUMISYNC_TEST_POOLER_URL=postgresql+asyncpg://postgres:fumisync-test@127.0.0.1:56432/fumisync_test \
FUMISYNC_TEST_REDIS_URL=redis://127.0.0.1:56379/0 \
FUMISYNC_TEST_CACHE_REDIS_URL=redis://127.0.0.1:56380/0 \
.venv/bin/python -m unittest discover -s tests -p test_real_services.py
docker compose -f docker-compose.test.yml down
```

## Deployment Notes

Recommended production shape:

- FastAPI app deployed behind HTTPS.
- Managed PostgreSQL with SSL enabled.
- Managed Redis: two servers, see below.
- Environment secrets stored outside Git.
- CORS restricted to trusted frontend origins.
- Alembic migrations run before application startup.
- Separate staging and production ToroForge/Toronet credentials.

### Two Redis servers

What must not be lost and what can be built again live on separate Redis servers
(`app/infrastructure/queue.py`), so a full cache can never push out a job:

| | Ops (`REDIS_URL`) | Cache (`REDIS_CACHE_URL`) |
| --- | --- | --- |
| Holds | Job queues (clinic lines, emails), dental systems' pace, rate limits, sign-in attempts, the marks that decide when work runs again | Page caches, the dental systems' sign-in token, live sync-log screen updates |
| Maxmemory policy | `noeviction`: full, it refuses a write instead of dropping a job | `volatile-lru`: full, it drops cached entries, which all have a lifetime |
| Down | Not ready (`/health/ready` answers 503) | Still ready: pages come from the database, live updates pause |

Not `allkeys-lru` for the cache: the cache version numbers (`cache/versioned.py`) have no lifetime on
purpose, and `allkeys-lru` drops them when full (on a full test server, 48 of 50). A number dropped
starts again at 0, and a page cached under an old number is served as current.

Setting `REDIS_CACHE_URL` moves the caches. Set it on the worker first, and on the API once the
worker has restarted. The worker only marks pages out of date (it builds none, apart from a chair's
day kept 30 seconds), so when the API moves, the new server holds no page built before a change.
The other way round, the API would cache pages on the new server while the worker marked changes on
the old one, and a past day's sync-log page could be shown out of date for up to 24 hours. Between
the two restarts, screens miss live updates (the worker sends them, the API listens for them); that
ends when the API restarts. Empty, everything stays on `REDIS_URL`; going back within a day of the
split, pages cached on `REDIS_URL` before it may show until they expire (24 hours at most).
`/health/ready` reports both servers (`redis`, `cache_redis`). It asks the database and both servers at
once, and waits one second for the cache server, three for the ops server.

A change saved while the cache server cannot be reached is not lost to it. Marking pages out of date
runs after the change is saved: all its scopes in one round trip, half a second at most. Those the
cache server did not take are noted on the ops server (`app/infrastructure/owed_invalidations.py`),
and the next request that reads or marks a cache tells the cache server first, each process looking
once a second at most. So when the cache server answers again, still holding the pages it held, the
first page read is built from the database. With one server for both there is nowhere else to note
it: the failure is logged and the page lasts until its own time runs out, as before the split.

Two things keep that true when several processes and requests are at it together (review,
2026-12-17):

- **Each note is a generation of its own.** What is owed was a count per scope, and each process
  took one off for what it had told. Two processes (the API and the worker) that read the same owed
  change each took one off: the first the one both had read, and the second, arriving late, one
  noted since, for a change saved during a second outage. Nothing was owed any more, and the page
  stayed as it was before that change (55 appointments shown, 60 saved). Now each note is a fresh
  mark for its scope, and a process takes off only the mark it read, as one step on the ops server:
  a newer one stays, and is told at the next read.
- **One look at a time in a process, and reads wait for it.** A process looks once a second at
  most, and the second of two requests for the same page found the look "done for this second"
  while the first was still telling the cache server: it read the old number and showed the page
  from before the change, next to the first request's fresh one. A read that arrives during a look
  now waits for it and reads the number again; so does one whose number was read just as a look
  began. A saved change marking its pages is not kept waiting for another request's look.

## License

MIT.

## Phase 4 local changes

The master learning guide is [FumiSync_Junior_Developer_Guide.docx](docs/FumiSync_Junior_Developer_Guide.docx), updated in place; Phase 4 is in sections 45–61. It includes code examples, engineering reasoning, recovery scenarios and the rollout sequence. See [local validation](docs/phase_4_validation.md) for evidence and limitations.

**Migration preparation is not deployment.** These workflows now require revision `f4a100000001`. The migration and `tools/backfill_private_data.py` have been prepared but have not been executed against a database. Review the guide's rollout steps and obtain approval for the actual target before running them. Preserve original encryption/HMAC keys.

`GET /health/ready` checks the expected schema plus PostgreSQL/Redis (the ops server; the cache server is reported only). Configure `CORS_ORIGINS` as explicit JSON origins. Existing API shapes remain checked, while validation, name-prefix searching and uncertain-operation behavior are intentionally stricter.

Deposit verification makes two independent ToroForge checks: the payment lookup by transaction ID (`getfiattransactions_txid`; `result` must be boolean `true` with an exact transaction ID, destination, currency and amount match), and the wallet's real Toronet balance (`getaddrbalance`), which must already include the deposit. The balance is compared under a row lock, so one arrival cannot credit two deposits. DSO-to-clinic transfers follow the same ToroForge contract: a reply with `result: true` and a `TX_ID` means the money moved, so balances post immediately. Both rules follow the provider behavior confirmed by the project owner; live integration remains untested.
