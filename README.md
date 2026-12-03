# FumiSync Backend

FumiSync is a healthcare operations backend for clinics and dental service organizations (DSOs). It connects workspace management, CRM/PMS-style workflow sync, audit logs, and ToroForge/Toronet wallet billing into one API.

Live frontend demo: https://fumisync-project.vercel.app/

## What This Backend Does

- Registers users, DSOs, standalone clinics, and DSO-managed clinics.
- Manages workspace and team access with role-based authorization.
- Receives CRM/PMS webhook events and records sync activity.
- Exposes sync logs for clinic and DSO operations teams.
- Provisions ToroForge/Toronet wallets for clinics and DSO treasury accounts.
- Handles wallet KYC submission/status, funding initialization, funding verification, ledger entries, and DSO-to-clinic wallet transfers.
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
2. List the adapter in the registry (`crm/registry.py` or `practice/registry.py`).
3. Name its credentials in `services/clinic_connections.CREDENTIAL_NAMES`: they are saved in the
   clinic's `clinic_integrations` row, not in new columns.
4. Write its adapter tests like `tests/test_crm_adapters.py` or `tests/test_practice_adapters.py`.

The webhook route, the line, retries, the dead queue, alerts and sync logs need no change.
A CRM's webhook URL is `/webhook/<adapter name>/<clinic id>`. A CRM adapter also answers
`account_timezone` (the timezone its account keeps appointment times in, or `None` if the CRM
cannot say), which registration checks against the clinic's timezone. Its `check_sender` gets
the clinic's webhook secrets that work now (current first) and says which one the request
carried. A dental system's adapter answers `check_keys`, which the settings page calls before
saving new keys.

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
- **Dashboard caches** (sync-log pages, the DSO clinic list) go through
  `app/infrastructure/cache/versioned.py`. Each clinic and DSO has a version number in Redis that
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
   `await reload_expired(db, row)` first, or captures values such as ids beforehand.

### Resolving stuck provider actions

Every outside write (a booking, a patient, a transfer, a wallet step) is written down in the
operation journal before it is sent, and a failed one is sorted by whether the provider could
have acted on it:

| What happened | Recorded as | Next attempt |
| --- | --- | --- |
| **Never sent**: our circuit breaker blocked it, or no connection could be opened | Not sent (retired) | Goes out straight away. A transfer or funding start is marked failed, so a new one can start |
| **Refused**: the provider answered no (a refused transfer, a username ToroForge will not register) | Failed | The same request is never sent again (409); a new attempt with different details is, e.g. another username |
| **Unknown**: sent, then no clear answer (timed out waiting, connection dropped, 5xx) | Outcome unknown | Nothing is sent until a read of the provider, or a person, settles whether it happened |

A booking that timed out is looked for in the dental system before it is ever made again. If
it is not in the chair and time it was booked for, staff may have moved it, so all of the
patient's appointments are read (OpenDental API 21.4 or later). It counts as not made only when
none of them was entered since the booking was sent, allowing an hour for clock differences and
leaving out appointments this app booked itself. Otherwise a person checks with
`tools.stuck_operations`, and nothing is booked twice.

A clinic can choose another username after one is taken or refused, as long as the earlier
name cannot have been registered. If ToroForge is unavailable during wallet setup, the API
answers 503: try again.

For an unknown outcome the app refuses to repeat the action, so a retry can never pay or book
twice. Check the provider, then record what really happened (every resolution goes to the
audit log):

```bash
.venv/bin/python -m tools.stuck_operations list
.venv/bin/python -m tools.stuck_operations resolve <id> --happened --set TX_ID=<from ToroForge> --by "<your name>"
.venv/bin/python -m tools.stuck_operations resolve <id> --not-done --by "<your name>" --note "<what you checked>"
```

`--happened` reuses the provider's result (a confirmed transfer posts its balances immediately);
`--not-done` closes the action so the next attempt calls the provider again. Actions that started
less than 10 minutes ago may still be running and need `--force`. A `PatNum` or `AptNum` must be
OpenDental's number as shown there, plain digits above 0 (the rule OpenDental's own answers
follow, `app/domain/ids.py`); a typo such as `0` or `-12` is refused, never recorded as confirmed.

**Wallet creation requests.** Each Idempotency-Key is one request, which ends succeeded or
failed. Its success is saved in the same commit that makes the wallet active. A retry of a
request still "in progress" is refused for 10 minutes (it may still be running); after that, its
attempt has stopped (a worker restart, say), and the retry takes it over: it holds the request
for another 10 minutes and finishes it, or ends it with the wallet another request finished
under the same username. The journal keeps every ToroForge step from running twice.

Most cases resolve themselves. `auto` asks the providers (read-only) and records the answer
through the same `resolve`, with `automatic check` as the resolver in the audit log:

```bash
.venv/bin/python -m tools.stuck_operations auto --dry-run   # report only
.venv/bin/python -m tools.stuck_operations auto             # run as a Render Cron Job every 15 minutes
```

| Action | Counts as done when | Counts as not done when (after 1 hour; 10 minutes for OpenDental) |
| --- | --- | --- |
| DSO→clinic transfer | Toronet shows exactly one unused transfer of that exact amount from the treasury to the clinic since it started | Toronet shows no transfer from the treasury to the clinic since it started |
| Top-up start | ToroForge has exactly one unlinked payment of that amount for the wallet | ToroForge has none |
| Wallet key creation | (never; the address was lost) | always: no one can have paid into an address no one received |
| Wallet name (TNS) | the name points to this wallet | the name is not registered |
| Wallet password change | ToroForge accepts the new password (it is then saved on the wallet) | (never; a person decides) |
| OpenDental patient | the patient row already has a PatNum, or exactly one OpenDental patient has the same name and birth date | OpenDental has no patient with that last name and birth date |
| OpenDental appointment | exactly one appointment for that patient at that time in that operatory | none |

Anything else is left for a person: several matches, a near match (for example a different
amount), a provider error, comm logs and popups, and OpenDental actions started before request
details were kept. Before that time, "nothing found yet" waits for the next run. Requests are kept
encrypted in `external_operations.request_encrypted` until the result is applied.

A transfer is saved in one commit with its two pending ledger entries **and** its journal entry
(`ExternalOperations.prepare`, then `send`), so a pending transfer always has the entry that
lists it here. A pending transfer blocks its treasury, so every one is listed: through its
journal entry while the call's outcome is unknown, or as an `unfinished_transfer` when the worker
stopped after ToroForge's answer was recorded but before it was applied (the journal's answer is
used: confirmed means the balances are posted, refused means it is closed), or when it has no
entry at all (left by older code: Toronet decides, like any other transfer).

The CRM worker does not wait for `auto` on OpenDental bookings and patients: when an event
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

Events are never dropped for their age. Retries are counted, and stop after five.

| What happened | What the line does | Who is told |
| --- | --- | --- |
| The CRM's location keeps another clock than the clinic (its timezone was changed in the CRM after registration). Asked once a turn, before anything is sent | Pauses the clinic's line before anything is booked (no event uses its retries). Asks again every 10 minutes, for as long as it takes; once the clocks agree the alert closes and the held changes go in order. If the CRM cannot answer, its last answer stands | The clinic, once (`crm_timezone`) |
| OpenDental does not answer (timeout, connection, 5xx) | Pauses the clinic's line and tries again after 2, then 5, then 15 minutes, for as long as it takes. Not counted as a retry | After an hour: the clinic |
| A timed-out booking or patient may still show in OpenDental | Checked again after 2 minutes; settles within 10. Not counted | Nobody (it settles itself) |
| OpenDental rejects the clinic's API keys | Pauses the clinic's line (no event uses its retries). Checks again every 10 minutes, 5 times; then waits for new keys. `resume_after_new_keys` (or `tools.sync_line resume`) restarts it at once; saving new keys on the settings page does this | The clinic, at the first rejection |
| A clinic problem: chair mapping, patient match, no free slot, a request OpenDental refuses, a booked appointment moved to another contact, a chair's day OpenDental does not return in full | `needs_attention`; retried after 1 min, 5 min, 30 min, 2 h and 6 h | The clinic, at the first failure |
| A problem in our app (including an OpenDental answer that is not what its API documents), or an outcome a person must settle | `retrying` (or `waiting` for a person); same five retries | Our team (logs; a person-to-settle case at once) |
| The fifth retry fails too | `dead`: kept in the **dead queue**, never resent on its own | Our team (`dead_queue` alert) |

An appointment keeps the patient it was booked for. If the CRM puts a different contact on an
appointment that may already be in OpenDental (it has an AptNum, or an attempt to create it is
still in the journal), the event is refused before the contact is even looked up, and the clinic
is told (`patient_changed`): put the original contact back, or book a new appointment for the
right contact and cancel the old one in OpenDental. An appointment that never reached OpenDental
simply takes the new contact.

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
`--event <id>`); each resent event gets a fresh set of retries, recorded in the audit log.

**The clinic is told** once per problem: the clinic's managers are emailed (if it has none, its
admins; else a stand-alone clinic's owner), every team member gets an in-app notification, the
DSO clinic list shows what needs fixing, and the event's sync log says "Needs the clinic: ... (N retries left)".
A new alert is saved in one commit with its notifications and its emails: a later sighting of
the problem finds the alert open and tells no one, so saved apart they could leave an alert the
team never heard of.

**Emails** wait in an outbox, one row per person (`alert_emails`), and are sent by their own job
(`services/alert_emails.py`), never by the clinic's line, so a slow email server holds up no
booking. The line rings the job after its commit; the recovery sweep rings it too, for retries
that come due or a ring Redis lost. The job has its own queue, which a worker serves only when no
clinic line is waiting. Each person's email is tried on its own: one that fails is tried again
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
appointment.

**Email** is sent through any provider's SMTP server; set `SMTP_HOST` (and the variables in
Environment Variables). Without it no email is sent, and the in-app alerts still work.
Notifications: `GET /notifications`, `POST /notifications/{id}/read`, `POST /notifications/read-all`.

```bash
python -m app.infrastructure.workers                         # the worker: clinic lines, then alert emails; scheduler and recovery sweep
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

Revision `f4a100000005` adds the `alert_emails` table (one row per person per alert email). Apply
it before deploying this code: readiness reports "upgrade required" without it.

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
            "summary": "Sent 250.00 USD to Harbour", "target": "Harbour", "result": "success"}],
 "next_cursor": "eyJhdCI6…"}
```

- **Who**: a person's name (username) and email as they were then; never a user id.
  `who_kind` is `person`, `fumisync` ("FumiSync (automatic)": the app on its own, such as the
  stuck-action sweep) or `support` ("FumiSync support": our team with the tools; who in our team,
  and why, is kept encrypted for us). A row written after its person's account is gone says
  "A removed member".
- **Summary** says what happened, without who: the frontend shows them side by side, such as
  "tola · Sent 250.00 USD to Harbour". `result` is `success`, `failed` or `refused`.
- **Pages**: pass `next_cursor` back as `cursor` until it is `null`. The cursor is the time and
  id of the page's last row, so a row written meanwhile never shifts a page or shows twice.

What each log shows:

| What happened | `action` | DSO log | Clinic log |
|---|---|---|---|
| DSO created | `dso_created` | yes | |
| Clinic registered | `clinic_created` | yes, for its clinics | yes |
| Clinic switched off | `clinic_disabled` | yes | yes |
| Money sent to a clinic (a second row only if it fails) | `transfer_sent`, `transfer_failed` | yes | |
| Team invite sent, sent again, accepted | `invite_sent`, `invite_resent`, `invite_accepted` | DSO invites | clinic invites |
| Wallet created | `wallet_created` | the DSO's wallet | the clinic's wallet |
| KYC opened, refused, verified | `kyc_started`, `kyc_refused`, `kyc_verified` | the DSO's wallet | a stand-alone clinic's wallet |
| Funding started; succeeded or failed | `funding_started`, `funding_succeeded`, `funding_failed` | the DSO's wallet | a stand-alone clinic's wallet |
| Webhook secret viewed | `webhook_secret_viewed` | | yes |
| OpenDental keys changed, or refused by OpenDental | `practice_keys_changed` | | yes |
| CRM key or location changed, or refused by the CRM | `crm_connection_changed` | | yes |
| Chair map changed | `chair_map_changed` | | yes |
| Clinic renamed (old and new name) | `clinic_renamed` | | yes |
| Timezone changed (old and new), or refused | `clinic_timezone_changed` | | yes |
| New webhook secret | `webhook_secret_rotated` | | yes |
| Old webhook secret stopped (by a person, or by FumiSync once the CRM sends the new one) | `webhook_secret_previous_stopped` | | yes |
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
POST   /clinics/{clinic_id}/settings/webhook-secret      {"stop_old_now": false}
DELETE /clinics/{clinic_id}/settings/webhook-secret/old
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
- **New OpenDental keys restart a waiting line.** If OpenDental had rejected the old keys, the
  line starts again at once (`clinic_line.resume_after_new_keys`) and the answer has
  `"sync_restarted": true`.
- **A new CRM location on another clock is still saved**, with a warning in the answer: a clinic
  moving to such a location changes both, and neither may block the other. Until the clocks
  agree, the line holds the clinic's changes (none are lost).
- **The timezone** can be changed only to the clock the CRM location keeps (checked as at
  registration; allowed when the CRM cannot say). Appointments already booked are not touched.
- **The chair map** follows registration's rules. Changes held for a calendar with no chair go
  through at their next retry (one already in the dead queue needs `tools.sync_line replay`).
- **A new webhook secret** is shown once, in the answer, to paste into the CRM workflow. The old
  one keeps working for 24 hours, so webhooks are not refused while the workflow is updated; it
  stops sooner once the CRM sends the new one (FumiSync writes that row), or at once with
  `stop_old_now` or `DELETE .../webhook-secret/old` (it leaked). Rotating again stops the
  secret before the old one.
- **Every change is in the clinic's log** (category `settings`): who changed what. Keys and
  secrets never; plain settings show the old and new value ("Changed the timezone from UTC to
  America/New_York").

Where the keys live: `clinic_integrations`, one row per clinic and connection (`practice`,
`crm`), so another CRM or dental system is a new provider name and new credential names, not
new columns (`services/clinic_connections.CREDENTIAL_NAMES`). Each credential is encrypted on
its own; the CRM's row also holds the webhook secret and, after a rotation, the previous one.
The clinic is loaded with its rows (`RegisteredClinics.integrations`, one more query per
query), so `clinic.connection("practice")` works anywhere, also in async code.

Revision `f4a100000007` creates the table and copies every clinic's encrypted keys into it as
they are (no encryption key needed). The old columns on `registered_clinics` stay, may be empty
from now on, and are no longer read: the code still on Render keeps working between the
migration and the deploy. A later migration drops them. A clinic the old code registers in that
window has no connections: its team saves its keys on the settings page, which creates them.
Readiness reports "upgrade required" without the table. Apply `f4a100000002` to `f4a100000007`
in order.

`tests/test_mvc_architecture.py` fails if an `async def` never awaits or a session call
(`commit`, `execute`, ...) is not awaited.

Billing controllers share `controllers/billing/dependencies.py` (per-request ToroForge
clients) and `controllers/billing/errors.py` (provider-error mapping); the sync-log
streams share `controllers/sync_logs/streaming.py`.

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
- Redis. `REDIS_URL` is used by the rate-limit middleware and RQ-ready queue setup.
- ToroForge/Toronet credentials and provider URLs. Wallet creation, KYC links, funding, deposit verification, and transfers call ToroForge upstream services.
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
- Infrastructure: `REDIS_URL`, `BACKEND_BASE_URL`
- Alert email (optional): `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `ALERT_EMAIL_FROM`, `FRONTEND_BASE_URL`
- Google auth: `GOOGLE_CLIENT_ID`
- ToroForge/Toronet: `TOROFORGE_NETWORK`, `TOROFORGE_BASE_URL`, `TOROFORGE_CONNECTW_URL`, `TOROFORGE_DEPLOYER_URL`, `TOROFORGE_ADMIN`, `TOROFORGE_ADMINPWD`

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
| `REDIS_URL` | Yes | Redis URL for rate limiting and queue infrastructure |
| `BACKEND_BASE_URL` | Yes | Public or local backend URL used by generated links |
| `GOOGLE_CLIENT_ID` | Yes | Google OAuth client ID when Google auth is enabled |
| `TOROFORGE_NETWORK` | Yes | ToroForge/Toronet network name, for example `testnet` |
| `TOROFORGE_BASE_URL` | Yes | ToroForge API base URL |
| `TOROFORGE_CONNECTW_URL` | Yes | ConnectW URL used for KYC links |
| `TOROFORGE_DEPLOYER_URL` | Yes | ToroForge deployer URL |
| `TOROFORGE_ADMIN` | Yes | ToroForge admin credential |
| `TOROFORGE_ADMINPWD` | Yes | ToroForge admin password |
| `SMTP_HOST` | No | SMTP server for clinic alert emails (any provider). Unset: no email is sent |
| `SMTP_PORT` | No | `587` (STARTTLS, the default) or `465` (TLS) |
| `SMTP_USERNAME`, `SMTP_PASSWORD` | No | SMTP login, if the server needs one |
| `ALERT_EMAIL_FROM` | No | Sender address for alert emails; required for email to be sent |
| `FRONTEND_BASE_URL` | No | App link in alert emails; defaults to `https://www.fumisync.com` |

## ToroForge / Toronet Usage

FumiSync uses ToroForge/Toronet as the wallet and transaction layer for healthcare operations billing.

Main integration points:

- Wallet provisioning for standalone clinics, DSO clinics, and DSO treasury accounts.
- TNS name checks/registration during wallet creation.
- KYC submission and status checks for wallets.
- Funding initialization for the DSO treasury and stand-alone clinic wallets (a DSO's clinics get money only by transfer from the DSO).
- Deposit verification using ToroForge transaction lookups and wallet balance checks.
- Ledger entries for wallet funding and transfers.
- DSO-to-clinic wallet transfers with cached balance validation.
- Planned premium-service debits for billable events such as eligibility checks, patient messaging, appointment reminders, and AI-assisted calls.

ToroForge clients live in:

```txt
billing/toroforge/toroforge_client/
```

Business services live in:

```txt
billing/toroforge/toroforge_service/
```

API routers live in:

```txt
api/routers/toroforge_endpoint/
```

Important ToroForge endpoints:

```txt
POST /toroforge/clinics/{clinic_id}/wallet
POST /toroforge/dsos/{dso_id}/wallet
POST /toroforge/dsos/{dso_id}/clinics/{clinic_id}/wallet
POST /toroforge/wallets/{wallet_id}/kyc
GET  /toroforge/wallets/{wallet_id}/kyc-status
POST /toroforge/wallets/{wallet_id}/funding
POST /toroforge/wallets/{wallet_id}/funding/{payment_transaction_id}/verify-deposit
POST /toroforge/dsos/{dso_id}/clinics/{clinic_id}/wallet-transfer
```

### Wallet passwords: custodial

Customers never hold a wallet's password. FumiSync makes it when the wallet is created,
keeps it encrypted, and uses it for them. Wallet creation does not return it.

- **Shown once, for KYC.** `POST /kyc` gives ToroForge's KYC link and the password to the
  wallet's admins and managers:
  - a DSO's treasury wallet: the DSO's admins and managers;
  - a stand-alone clinic's wallet: that clinic's admins and managers;
  - a clinic under a DSO: refused, because its KYC is done at DSO level.
- **Replaced as soon as KYC passes.** The frontend's "I'm done" button calls
  `GET /kyc-status?refresh=true`. The first time ToroForge answers "verified", that same
  request gives the wallet a new password, marks it verified and writes the audit log's
  "KYC verified" row, all saved together: never a verified wallet without its row. The frontend
  makes no other call.
  - If ToroForge does not answer, the wallet stays unverified and the next check tries again.
  - If the change may or may not have reached ToroForge, the check answers 503 "check again in
    a few minutes" until ToroForge shows the new password works.
- **Never shown again.** Once KYC is verified, `POST /kyc` answers 409 "KYC has already been
  verified for this wallet". If ToroForge ever withdraws the verification, KYC opens again, and
  the next verification replaces the password again.
- **No password route.** No route on the internet changes a password. Our team uses
  `tools.wallet_password` (below).
- **Audit log.** The wallet owner's audit log (the DSO's, or a stand-alone clinic's; see
  "Audit logs") shows who opened KYC (`kyc_started`), who was refused and why (`kyc_refused`:
  not allowed, or already verified), and whose check saw KYC verified (`kyc_verified`). Each new
  password is recorded for our team only (source `system` after KYC, `tools` with who and why).
  Who filled in ToroForge's own KYC form is ToroForge's to know.

```bash
.venv/bin/python -m tools.wallet_password rotate <wallet_id> --by "<your name>" --note "<why>"
```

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

2. Create a DSO treasury wallet:

```http
POST /toroforge/dsos/{dso_id}/wallet
Authorization: Bearer <access_token>
Content-Type: application/json
Idempotency-Key: dso-wallet-001

{
  "username": "fumi-dso-treasury"
}
```

Example response:

```json
{
  "wallet_id": "11111111-1111-4111-8111-111111111111",
  "scope_type": "dso",
  "dso_id": "22222222-2222-4222-8222-222222222222",
  "external_wallet_address": "0xabc123...",
  "external_wallet_username": "fumi-dso-treasury"
}
```

3. Create a standalone clinic wallet:

```http
POST /toroforge/clinics/{clinic_id}/wallet
Authorization: Bearer <access_token>
Content-Type: application/json
Idempotency-Key: clinic-wallet-001

{
  "username": "fumi-clinic-main"
}
```

Example response:

```json
{
  "wallet_id": "33333333-3333-4333-8333-333333333333",
  "scope_type": "clinic",
  "clinic_id": "44444444-4444-4444-8444-444444444444",
  "external_wallet_address": "0xdef456...",
  "external_wallet_username": "fumi-clinic-main"
}
```

For a DSO-managed clinic, use this endpoint instead:

```http
POST /toroforge/dsos/{dso_id}/clinics/{clinic_id}/wallet
```

4. Start wallet KYC:

```http
POST /toroforge/wallets/{wallet_id}/kyc
Authorization: Bearer <access_token>
Content-Type: application/json
X-CSRF-Token: <the csrf_token cookie's value>
```

Current response shape:

```json
[
  "https://connectw.example/KYC/project-verify?address=0xabc123...",
  "wallet-password-for-kyc"
]
```

The first item is the ConnectW KYC URL. The second item is the wallet password needed by the provider KYC flow:
the only time anyone outside FumiSync sees it. Once KYC is verified the answer is 409 instead
(see "Wallet passwords: custodial").

5. Check KYC status (the "I'm done" button; `refresh=true` asks ToroForge, and the first
"verified" also gives the wallet its new password):

```http
GET /toroforge/wallets/{wallet_id}/kyc-status?refresh=true
Authorization: Bearer <access_token>
```

Example response:

```json
{
  "wallet_id": "11111111-1111-4111-8111-111111111111",
  "verified": true,
  "provider": "toroforge"
}
```

6. Initialize wallet funding:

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
  "amount_minor": 10000
}
```

7. Verify the deposit after ToroForge confirms the transaction:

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

8. Transfer funds from a DSO treasury wallet to a DSO-managed clinic wallet:

```http
POST /toroforge/dsos/{dso_id}/clinics/{clinic_id}/wallet-transfer
Authorization: Bearer <access_token>
Content-Type: application/json
Idempotency-Key: transfer-001

{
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
  "external_transaction_id": "TORO_TRANSFER_123",
  "sender_new_cached_balance_minor": 7500,
  "receiver_new_cached_balance_minor": 2500,
  "provider_response": {
    "result": true
  },
  "reused": false
}
```

9. Inspect wallet center and ledger records:

```http
GET /dsos/{dso_id}/billing/wallet_center
GET /clinics/{clinic_id}/billing/wallet_center
```

Original short flow:

1. Register a user.
2. Create a DSO or standalone clinic.
3. Create a clinic wallet or DSO treasury wallet.
4. Submit/check wallet KYC.
5. Initialize wallet funding.
6. Verify a deposit after ToroForge confirms the transaction/balance.
7. Create a DSO-to-clinic wallet transfer.
8. Inspect wallet center and ledger responses.

The hosted frontend provides a user-facing demo path:

```txt
https://fumisync-project.vercel.app/
```

## Known Limitations

- Automated contract, unit, mocked HTTP and import/metadata/worker compatibility checks are included. They do not replace a real database/provider integration run or browser frontend testing. The manual reviewer flow above requires working service credentials.
- Premium service wallet debits for eligibility checks, patient messaging, appointment reminders, and AI-assisted calls are part of the billing model and roadmap, but the current submitted backend focuses on wallet creation, KYC, funding, ledger entries, wallet-center reads, and DSO-to-clinic transfers.
- Full review of wallet funding and transfers requires valid ToroForge/Toronet credentials and provider-side transactions. Without those credentials, reviewers can still inspect the code, run the API, view `/docs`, and validate local setup/migrations.
- The KYC start endpoint currently returns a two-item response containing the provider KYC URL and wallet password. A future cleanup can wrap this in a named response object.

## Security Notes

- Never commit real `.env` files or production secrets.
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
`.venv/bin/python` explicitly if the environment is not activated.

## Deployment Notes

Recommended production shape:

- FastAPI app deployed behind HTTPS.
- Managed PostgreSQL with SSL enabled.
- Managed Redis.
- Environment secrets stored outside Git.
- CORS restricted to trusted frontend origins.
- Alembic migrations run before application startup.
- Separate staging and production ToroForge/Toronet credentials.

## License

MIT.

## Phase 4 local changes

The master learning guide is [FumiSync_Junior_Developer_Guide.docx](docs/FumiSync_Junior_Developer_Guide.docx), updated in place; Phase 4 is in sections 45–61. It includes code examples, engineering reasoning, recovery scenarios and the rollout sequence. See [local validation](docs/phase_4_validation.md) for evidence and limitations.

**Migration preparation is not deployment.** These workflows now require revision `f4a100000001`. The migration and `tools/backfill_private_data.py` have been prepared but have not been executed against a database. Review the guide's rollout steps and obtain approval for the actual target before running them. Preserve original encryption/HMAC keys.

`GET /health/ready` checks the expected schema plus PostgreSQL/Redis. Configure `CORS_ORIGINS` as explicit JSON origins. Existing API shapes remain checked, while validation, name-prefix searching and uncertain-operation behavior are intentionally stricter.

Deposit verification makes two independent ToroForge checks: the payment lookup by transaction ID (`getfiattransactions_txid`; `result` must be boolean `true` with an exact transaction ID, destination, currency and amount match), and the wallet's real Toronet balance (`getaddrbalance`), which must already include the deposit. The balance is compared under a row lock, so one arrival cannot credit two deposits. DSO-to-clinic transfers follow the same ToroForge contract: a reply with `result: true` and a `TX_ID` means the money moved, so balances post immediately. Both rules follow the provider behavior confirmed by the project owner; live integration remains untested.
