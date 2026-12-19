"""Regression tests exercise real modules with fake DB/Redis/provider boundaries.

Run with: .venv/bin/python -B -m unittest discover -s tests -v
"""
from datetime import date, datetime, timedelta, timezone
import json
import logging
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment

configure_test_environment()

import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import true
from sqlalchemy.dialects import postgresql

from auth import oauth2, login_helper
from auth.security import encrypt_secret
from caches import sync_log_cache, toroforge_billing_cache, operatory_cache
from core.middleware import RateLimitMiddleware
from core.models import RegisteredClinics, Wallet, PaymentTransaction
from core.schemas import AppointmentRequest
from core import utils
from infra.appointment_service import AppointmentService, CustomerConfigurationSyncError
from infra.sync_log_service import build_clinic_items, _encode_cursor, what_happened
from sdk.opendental_sdk import openDentalApi, OpenDentalAuthError, OpenDentalUnavailableError
from app.integrations.practice.registry import practice_system_for
from clinic_rows import connections, lookup
from app.integrations.practice.opendental.adapter import OpenDentalPractice
from local_database import fake_async_session


def session_context(db):
    """Stand-in for `async with worker_session() as db`."""
    context = MagicMock(name="session context")
    context.__aenter__ = AsyncMock(return_value=db)
    context.__aexit__ = AsyncMock(return_value=False)
    return context


_service_guards = []


def setUpModule():
    # Fail immediately if a regression test accidentally reaches a real service.
    for target in ("sqlalchemy.engine.Engine.connect", "redis.Redis.execute_command",
                   "redis.asyncio.Redis.execute_command", "httpx.AsyncClient.send"):
        guard = patch(target, side_effect=AssertionError("Real service access is forbidden in regression tests"))
        guard.start()
        _service_guards.append(guard)


def tearDownModule():
    for guard in reversed(_service_guards):
        guard.stop()


def clinic(**overrides):
    values = dict(id=uuid4(), dso_id=None, is_disabled=False, clinic_name="Test",
                  clinic_timezone="UTC", clinic_number=1,
                  connection=lookup(connections(developer_key="developer", customer_key="customer",
                                                webhook_secret="webhook-secret")))
    return SimpleNamespace(**(values | overrides))


def request_data():
    return AppointmentRequest(date_str="2026-10-17", start_str="09:00", end_str="09:30",
                              status="Scheduled", calendar_id="calendar", event_id="event",
                              contact_id="contact", pat_id=uuid4(), pat_Num=10,
                              clinic_timezone="UTC", commslog="Call completed", pop_up="Reminder")


class AppointmentTests(unittest.IsolatedAsyncioTestCase):
    def test_duration_round_trip_and_plain_or_legacy_timestamps(self):
        start, end, pattern = utils.opendental_pattern_time_build("2026-10-17", "09:00", "09:30", "UTC")
        self.assertEqual(pattern, "XXXXXX")
        for suffix in ("", " "):
            self.assertEqual(utils.get_pattern_from_od("2026-10-17 09:00:00" + suffix, pattern), end)
        self.assertEqual(start, datetime(2026, 10, 17, 9))

    def test_invalid_durations_and_dst_are_rejected(self):
        for start, end in (("09:00", "09:00"), ("09:30", "09:00"), ("09:00", "09:07"), ("00:00", "10:00")):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                utils.opendental_pattern_time_build("2026-10-17", start, end, "UTC")
        import pytz
        with self.assertRaises(pytz.NonExistentTimeError):
            utils.opendental_pattern_time_build("2026-03-08", "02:00", "02:30", "America/New_York")
        with self.assertRaises(ValueError):
            utils.opendental_pattern_time_build("2026-03-08", "01:30", "03:30", "America/New_York")

    def test_update_excludes_self_but_not_other_bookings(self):
        start, end = datetime(2026, 10, 17, 9), datetime(2026, 10, 17, 9, 30)
        own = {"AptNum": "12", "AptDateTime": "2026-10-17 09:00:00", "Pattern": "XXXXXX"}
        self.assertTrue(utils.check_time_slot([own], start, end, exclude_apt_num=12))
        self.assertFalse(utils.check_time_slot([own | {"AptNum": 13}], start, end, exclude_apt_num=12))
        self.assertTrue(utils.check_time_slot([own], end, end + timedelta(minutes=30)))

    async def test_reading_a_chair_never_commits_the_workflows_session(self):
        # Clinic health is recorded by the worker once per event; a call to the dental
        # system must not decide when other changes in the session are saved.
        db = fake_async_session()
        od = SimpleNamespace(get_appointments_in_operatory=AsyncMock(return_value=[]))
        service = AppointmentService(db, clinic(), OpenDentalPractice(od))
        with patch("infra.appointment_service.set_operatory_day_appointments_cached") as save:
            self.assertEqual(await service.chair_day(1, date(2026, 10, 17)), [])
        od.get_appointments_in_operatory.assert_awaited_once()
        db.commit.assert_not_awaited()
        save.assert_called_once()

    async def test_unchanged_booking_resumes_side_effects_exactly_once(self):
        db = fake_async_session()
        service = AppointmentService(db, clinic(), MagicMock())
        req = request_data()
        reserve = SimpleNamespace(AptNum=12, pat_id=req.pat_id, status=req.status, date=req.date_str,
                                  start_time="2026-10-17 09:00:00 ", end_time="2026-10-17 09:30:00 ",
                                  calendar_id=req.calendar_id, commslog_done=False, popups_done=False)
        service.book_reserve = AsyncMock(return_value=reserve)
        service.handle_commslog = AsyncMock()
        service.handle_popups = AsyncMock()
        # Side-effect helpers are stubbed in this unit test; the journal has no earlier attempt.
        service.operations = MagicMock(mark_applied=AsyncMock(), get=AsyncMock(return_value=None),
                                       unknown=MagicMock(return_value=False))
        service.mapped_chairs = MagicMock()
        for _ in range(2):
            result = await service.book(req)
            self.assertEqual(result.action, "unchanged")
        service.handle_commslog.assert_awaited_once()
        service.handle_popups.assert_awaited_once()
        service.mapped_chairs.assert_not_called()
        self.assertTrue(reserve.popups_done)

    async def test_disabled_clinic_stops_before_any_provider_call(self):
        od = MagicMock()
        service = AppointmentService(MagicMock(), clinic(is_disabled=True), od)
        with self.assertRaises(CustomerConfigurationSyncError):
            await service.book(request_data())
        self.assertEqual(od.mock_calls, [])


class OpenDentalTests(unittest.IsolatedAsyncioTestCase):
    def make_sdk(self, row=None):
        # The registry reads the clinic's saved keys and gives them to the client.
        return practice_system_for(row or clinic()).client, None

    async def test_credentials_are_decrypted_and_breakers_are_per_clinic(self):
        sdk, _ = self.make_sdk(clinic())
        self.assertEqual(sdk.headers["Authorization"], "ODFHIR developer/customer")
        self.assertEqual(sdk.base_url, "https://api.opendental.com/api/v1")
        other, _ = self.make_sdk(clinic())
        self.assertIsNot(sdk.cb, other.cb)

    async def test_bad_ciphertext_or_disabled_clinic_is_an_auth_error(self):
        broken = connections()
        broken[0].credentials = {"developer_key": "broken", "customer_key": encrypt_secret("customer")}
        for row in (clinic(connection=lookup(broken)), clinic(connection=lookup([])), clinic(is_disabled=True)):
            with self.subTest(row=row), self.assertRaises(OpenDentalAuthError):
                practice_system_for(row)

    async def test_auth_failure_is_not_retried(self):
        sdk, _ = self.make_sdk()
        response = httpx.Response(401, request=httpx.Request("GET", "https://provider.invalid/patients"))
        client = MagicMock()
        client.request = AsyncMock(return_value=response)
        with patch("app.infrastructure.http_client.shared_client", return_value=client), \
             self.assertRaises(OpenDentalAuthError):
            await sdk._request("GET", "/patients")
        client.request.assert_awaited_once()

    async def test_timed_out_write_is_not_replayed(self):
        sdk, _ = self.make_sdk()
        client = MagicMock()
        client.request = AsyncMock(side_effect=httpx.ReadTimeout("uncertain result"))
        with patch("app.infrastructure.http_client.shared_client", return_value=client), self.assertRaises(OpenDentalUnavailableError):
            await sdk._request("POST", "/patients", json={})
        client.request.assert_awaited_once()

    async def test_transient_read_retries_and_preserves_final_error(self):
        error = httpx.HTTPStatusError("unavailable", request=httpx.Request("GET", "https://provider.invalid"),
                                     response=httpx.Response(503))
        call = AsyncMock(side_effect=error)
        with patch("app.infrastructure.http_client.asyncio.sleep", new_callable=AsyncMock) as sleep, self.assertRaises(httpx.HTTPStatusError):
            await utils.retry_with_bak_off(call, retries=3)  # the old name still works
        self.assertEqual(call.await_count, 3)
        self.assertEqual(sleep.await_count, 2)

    async def test_update_uses_documented_resource(self):
        sdk, _ = self.make_sdk()
        sdk._request = AsyncMock(return_value={})
        from core.schemas import Appointments_update
        await sdk.update_appointment(12, Appointments_update(Pattern="XXXXXX", AptDateTime="2026-10-17 09:00:00",
                                                            Op="1", AptStatus="Scheduled"))
        self.assertEqual(sdk._request.call_args.args, ("PUT", "/appointments/12"))

    async def test_toroforge_transient_http_reads_retry_but_auth_does_not(self):
        from billing.toroforge.toroforge_client.client import ToroForgeClient
        from billing.toroforge.exceptions import ToroForgeHTTPError, ToroForgeAuthError
        client = object.__new__(ToroForgeClient)
        for code in (408, 429, 500, 502, 503, 504):
            self.assertTrue(client.should_retry_read(ToroForgeHTTPError(f"HTTP failure: {code}")))
        self.assertFalse(client.should_retry_read(ToroForgeAuthError("HTTP failure: 401")))


class DisabledWorkerTests(unittest.IsolatedAsyncioTestCase):
    # A disabled clinic's events through the worker: test_clinic_line.FailureTests.

    async def test_explicit_nonbillable_failure_is_persisted(self):
        from infra.appointment_sync_log_helper import AppointmentSyncLogService
        from core.models import AppointmentSyncLog, SyncFailureSource
        db = fake_async_session()
        log = AppointmentSyncLog()
        service = AppointmentSyncLogService(db)
        with patch.object(service, "publish_change"):
            await service.mark_failure(log, reason="Clinic is disabled", should_retry=False, operation=None,
                                 failure_source=SyncFailureSource.CUSTOMER_CONFIGURATION, billable=False)
        self.assertFalse(log.is_billable)
        self.assertFalse(log.counts_toward_usage)
        db.commit.assert_awaited_once()


class AuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_headers_do_not_crash_or_accept_other_schemes(self):
        middleware = RateLimitMiddleware(MagicMock())
        for header in (None, "Bearer", "Bearer ", "BearerFake token", "Bearer a b"):
            request = SimpleNamespace(headers={} if header is None else {"Authorization": header}, cookies={})
            with self.subTest(header=header):
                self.assertIsNone(middleware._get_user_id_from_token(request))
                self.assertIsNone(oauth2.get_stream_token_from_request(request))
        with patch("core.middleware.decode_token", return_value={"id": "user", "type": "access"}):
            self.assertEqual(middleware._get_user_id_from_token(SimpleNamespace(headers={"Authorization": "bearer token"})), "user")

    async def test_spoofed_forwarding_header_does_not_change_identity(self):
        request = SimpleNamespace(headers={"x-forwarded-for": "attacker", "X_forwarded_for": "attacker"},
                                  client=SimpleNamespace(host="127.0.0.2"))
        self.assertEqual(RateLimitMiddleware(MagicMock())._get_client_ip(request), "127.0.0.2")
        self.assertEqual(login_helper.get_client_ip(request), "127.0.0.2")

    async def test_login_counter_uses_atomic_expiring_increment(self):
        redis = SimpleNamespace(eval=AsyncMock(side_effect=[1, 2, 5]))
        with patch("auth.login_helper.ops_redis", redis):
            for _ in range(3):
                await login_helper.increment_attempts_with_key("test-key")
        from app.infrastructure.rate_counter import COUNTER_SCRIPT
        self.assertEqual(redis.eval.await_count, 3)
        redis.eval.assert_awaited_with(COUNTER_SCRIPT, 1, "test-key", login_helper.LOCK_WINDOWS_SECONDS)

    async def test_inactive_account_cannot_refresh(self):
        user = SimpleNamespace(token_version=1, refresh_jti="jti", is_active=False)
        db = fake_async_session(scalar=user)
        payload = {"id": str(uuid4()), "type": "refresh", "token_version": 1, "jti": "jti"}
        with patch("auth.oauth2.decode_token", return_value=payload), self.assertRaises(HTTPException) as caught:
            await oauth2.validate_refresh_token("token", db)
        self.assertEqual(caught.exception.status_code, 401)


class SentTogether:
    """The cache's Redis, taking commands sent together (a pipeline): `trips` counts round trips."""

    def __init__(self, *, down=False):
        self.counters, self.trips, self.down = {}, 0, down

    def pipeline(self, transaction=False):
        keys, server = [], self

        async def execute(raise_on_error=True):
            server.trips += 1
            if server.down:
                raise RedisConnectionError("offline")
            for key in keys:
                server.counters[key] = server.counters.get(key, 0) + 1
            return [server.counters[key] for key in keys]
        return SimpleNamespace(incr=keys.append, execute=execute)


class CacheAndPagingTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalidating_a_clinic_moves_on_its_own_and_its_dsos_versions_only(self):
        # Every page, history range and cursor of a scope carries its version, so one
        # counter per scope retires them all (tests/test_page_queries.py has the details).
        cid, did = uuid4(), uuid4()
        redis = SentTogether()
        with patch("app.infrastructure.cache.versioned.cache_redis", redis):
            await sync_log_cache.invalidate_hot_sync_log_cache(dso_id=did, clinic_id=cid)
        self.assertEqual(redis.counters, {f"cache_version:sync_logs:clinic:{cid}": 1,
                                          f"cache_version:sync_logs:dso:{did}": 1})
        self.assertEqual(redis.trips, 1)  # both in one round trip

    async def test_cache_outage_is_optional(self):
        fake = MagicMock()
        fake.get = AsyncMock(side_effect=RedisConnectionError("offline"))
        fake.delete = AsyncMock(side_effect=RedisConnectionError("offline"))
        with patch("caches.operatory_cache.cache_redis", fake), self.assertLogs("app.infrastructure.cache.resilience", level="WARNING"):
            self.assertIsNone(await operatory_cache.get_operatory_day_appointments_cached(clinic_id=uuid4(), operatory=1,
                              date_start="2026-10-17", date_end="2026-10-17"))
        # Billing pages are versioned (Codex review #5). Their scopes are dropped together: a server
        # that does not answer is waited for once, not once for each (review, 2026-12-17).
        down = SentTogether(down=True)
        with patch("app.infrastructure.cache.versioned.cache_redis", down), \
                self.assertLogs("app.infrastructure.cache.versioned", level="WARNING"):
            await toroforge_billing_cache.invalidate_billing_scope(clinic_id=uuid4(), dso_id=uuid4())
        self.assertEqual(down.trips, 1)

    async def test_clinic_cursor_is_an_or_condition(self):
        db = fake_async_session()
        # The date condition has its own tests (test_clinic_time); this one is about the cursor.
        with patch("app.services.sync_log_service._on_local_days", AsyncMock(return_value=true())):
            await build_clinic_items(db, clinic_id=uuid4(), status=None, search=None, limit=50,
                                     date_from=None, date_to=None,
                                     cursor=_encode_cursor(datetime.now(timezone.utc), uuid4()))
        statement = db.execute.await_args.args[0]
        compiled = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        self.assertIn(" OR ", compiled)
        self.assertIn("appointment_sync_logs.id <", compiled)

    async def test_completed_operations_have_specific_labels(self):
        for operation, expected in (("created", "Appointment Created"), ("updated", "Appointment Updated")):
            self.assertEqual(what_happened(SimpleNamespace(operation=operation, appointment_status="Scheduled")), expected)

    async def test_opening_a_wallet_invalidates_its_views(self):
        from billing.toroforge.toroforge_service.wallet_service import WalletService
        dso_id = uuid4()
        service = WalletService(fake_async_session(scalar=None))  # no wallet yet, the name is free
        with patch("billing.toroforge.toroforge_service.wallet_service.invalidate_billing_scope") as invalidate:
            await service.open_dso_wallet(dso_id=dso_id, name="Bright Smiles", by_user_id=uuid4())
        invalidate.assert_awaited_once_with(clinic_id=None, dso_id=dso_id)

    async def test_funding_commit_invalidates_affected_scope(self):
        from billing.toroforge.toroforge_service.funding_service import ToroForgeFundingService
        from app.models.entities import PaymentTransactionStatus
        row = PaymentTransaction(id=uuid4(),clinic_id=uuid4(),dso_id=uuid4(),status=PaymentTransactionStatus.PENDING)
        service = ToroForgeFundingService(fake_async_session(), MagicMock())
        with patch("billing.toroforge.toroforge_service.funding_service.invalidate_billing_scope") as invalidate:
            await service.commit_and_refresh(row, action="test", log_ctx={})
        invalidate.assert_awaited_once_with(clinic_id=row.clinic_id, dso_id=row.dso_id)

    async def test_invalid_cached_json_is_a_miss(self):
        fake = MagicMock()
        fake.get = AsyncMock(return_value="{broken")
        from app.infrastructure.cache import versioned
        with patch("app.infrastructure.cache.versioned.cache_redis", fake), self.assertLogs("app.infrastructure.cache.resilience", level="WARNING"):
            self.assertIsNone(await versioned._get("test"))


class ApiBehaviorTests(unittest.TestCase):
    def setUp(self):
        from main import app
        from core.database import get_db
        self.app = app
        self.db = fake_async_session()
        self.user = SimpleNamespace(id=uuid4())
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[oauth2.get_current_user] = lambda: self.user
        redis = SimpleNamespace(eval=AsyncMock(return_value=1))
        self.rate_patch = patch("core.middleware.ops_redis", redis)
        self.rate_patch.start()
        # No lifespan context: tests must not run the real startup database probe.
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.app.dependency_overrides.clear()
        self.rate_patch.stop()

    def test_dso_default_pagination_and_bounds(self):
        result = dict(generated_at=datetime.now(timezone.utc), visible_count=0,
                      summary=dict(synced_today=0, in_progress=0, needs_attention=0, failed=0),
                      clinics=[], items=[], next_cursor=None)
        url = f"/dsos/{uuid4()}/sync-logs"
        with patch("api.routers.synclog.sync_log_dso.require_dso_access"), \
             patch("api.routers.synclog.sync_log_dso.build_dso_page_snapshot_cached", return_value=result) as build:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(build.call_args.kwargs["limit"], 50)
            for limit in (0, -1, 201):
                self.assertEqual(self.client.get(url, params={"limit": limit}).status_code, 422)
        self.assertEqual(set(response.json()), {"generated_at", "visible_count", "summary", "clinics", "items", "next_cursor"})

    def test_runtime_openapi_preserves_original_contract_except_reviewed_limit(self):
        from tools.api_contract import ROOT
        expected = json.loads((ROOT / "docs/api_openapi_baseline.json").read_text())
        parameters = expected["paths"]["/dsos/{dso_id}/sync-logs"]["get"]["parameters"]
        limit = next(item for item in parameters if item["name"] == "limit")
        self.assertNotIn("maximum", limit["schema"])
        limit["schema"].update(default=50, minimum=1, maximum=200)
        expected["paths"]["/health/ready"] = {"get":{"tags":["Health"],"summary":"Readiness",
            "operationId":"readiness_health_ready_get","responses":{"200":{"description":"Successful Response",
            "content":{"application/json":{"schema":{}}}}}}}
        # Reviewed 2026-11-13: new routes only (in-app notifications); existing routes unchanged.
        additions = json.loads((ROOT / "docs/api_reviewed_additions.json").read_text())
        expected["paths"].update(additions["openapi_paths"])
        expected["components"]["schemas"].update(additions["openapi_schemas"])
        webhook = additions["webhook_route"]  # reviewed: each CRM adapter reads its own body
        expected["paths"]["/webhook/{crm_type}/{clinic_id}"] = webhook["openapi_path"]
        for name in webhook["openapi_removed_schemas"]:
            expected["components"]["schemas"].pop(name)
        custody = additions["wallet_custody"]  # reviewed 2026-12-03: customers never hold a wallet's password
        for path in custody["openapi_removed_paths"]:
            expected["paths"].pop(path)
        expected["paths"].update(custody["openapi_paths"])
        expected["components"]["schemas"].update(custody["openapi_schemas"])
        audit_log = additions["audit_log"]  # reviewed 2026-12-03: new routes only (the audit logs)
        expected["paths"].update(audit_log["openapi_paths"])
        expected["components"]["schemas"].update(audit_log["openapi_schemas"])
        settings_page = additions["clinic_settings"]  # reviewed 2026-12-03: new routes only (the settings page)
        expected["paths"].update(settings_page["openapi_paths"])
        expected["components"]["schemas"].update(settings_page["openapi_schemas"])
        emr = additions["emr_choice"]  # reviewed 2026-12-06: the registration form says which dental system
        expected["components"]["schemas"].update(emr["openapi_schemas"])
        practice = additions["practice_webhook"]  # reviewed 2026-12-08: one new route (the dental system's webhook)
        expected["paths"].update(practice["openapi_paths"])
        expected["components"]["schemas"].update(practice["openapi_schemas"])
        changes = additions["practice_changes"]  # reviewed 2026-12-08: the computer that sends the dental system's changes
        expected["paths"].update(changes["openapi_paths"])
        expected["components"]["schemas"].update(changes["openapi_schemas"])
        emails = additions["account_emails"]  # reviewed 2026-12-08: sign-up codes, password reset, full_name
        expected["paths"].update(emails["openapi_paths"])
        expected["components"]["schemas"].update(emails["openapi_schemas"])
        for name in emails["openapi_removed_schemas"]:
            expected["components"]["schemas"].pop(name)
        shared = additions["shared_practice_database"]  # reviewed 2026-12-08: one database for a DSO's clinics
        expected["paths"].update(shared["openapi_paths"])
        expected["components"]["schemas"].update(shared["openapi_schemas"])
        notices = additions["clinic_switched_off_notices"]  # reviewed 2026-12-09: the bell's notices about a clinic
        expected["components"]["schemas"].update(notices["openapi_schemas"])
        first_load = additions["first_load"]  # reviewed 2026-12-09: the settings page shows the clinic's start
        expected["components"]["schemas"].update(first_load["openapi_schemas"])
        team = additions["team_changes"]  # reviewed 2026-12-09: change a member's role, remove a member
        expected["paths"].update(team["openapi_paths"])
        expected["components"]["schemas"].update(team["openapi_schemas"])
        transfers = additions["transfer_confirmation"]  # reviewed 2026-12-09: a transfer being confirmed (202)
        assert not transfers["openapi_paths"]
        expected["components"]["schemas"].update(transfers["openapi_schemas"])
        fee = additions["funding_fee"]  # reviewed 2026-12-09: a top-up's fee, shown before it starts
        expected["paths"].update(fee["openapi_paths"])
        expected["components"]["schemas"].update(fee["openapi_schemas"])
        three = additions["switch_on_profile_bell"]  # reviewed 2026-12-09: clinic back on, my name, clear the bell
        expected["paths"].update(three["openapi_paths"])
        expected["components"]["schemas"].update(three["openapi_schemas"])
        receipts = additions["funding_receipts"]  # reviewed 2026-12-10: a top-up's receipt; bell notices without a clinic
        assert not receipts["openapi_paths"]
        expected["components"]["schemas"].update(receipts["openapi_schemas"])
        expiry = additions["top_up_expiry"]  # reviewed 2026-12-10: an unpaid top-up expires; its bell notice
        assert not expiry["openapi_paths"]
        expected["components"]["schemas"].update(expiry["openapi_schemas"])
        cancel = additions["top_up_cancel"]  # reviewed 2026-12-10: the payer cancels a top-up from ToroForge's page
        expected["paths"].update(cancel["openapi_paths"])
        expected["components"]["schemas"].update(cancel["openapi_schemas"])
        wallets = additions["virtual_wallets"]  # reviewed 2026-12-10: wallets are FumiSync's own; no KYC
        for path in wallets["openapi_removed_paths"]:
            expected["paths"].pop(path)
        expected["paths"].update(wallets["openapi_paths"])
        expected["components"]["schemas"].update(wallets["openapi_schemas"])
        for name in wallets["openapi_removed_schemas"]:
            expected["components"]["schemas"].pop(name)
        outcomes = additions["first_load_outcomes"]  # reviewed 2026-12-11: a first load says what reached the CRM
        assert not outcomes["openapi_paths"]
        expected["components"]["schemas"].update(outcomes["openapi_schemas"])
        link = additions["top_up_cancel_link"]  # reviewed 2026-12-12: the cancel page cancels with its link's key
        expected["paths"].update(link["openapi_paths"])
        expected["components"]["schemas"].update(link["openapi_schemas"])
        dashboard = additions["dashboard"]  # reviewed 2026-12-15: the Overview's numbers, a clinic's and a DSO's
        expected["paths"].update(dashboard["openapi_paths"])
        expected["components"]["schemas"].update(dashboard["openapi_schemas"])
        agreements = additions["agreements"]  # reviewed 2026-12-15: Terms, Privacy and each business's BAA
        expected["paths"].update(agreements["openapi_paths"])
        expected["components"]["schemas"].update(agreements["openapi_schemas"])
        installed = additions["installed_dental_systems"]  # reviewed 2026-12-16: systems installed on the clinic's server
        expected["paths"].update(installed["openapi_paths"])
        expected["components"]["schemas"].update(installed["openapi_schemas"])
        mine = additions["my_password"]  # reviewed 2026-12-16: the signed-in account changes its own password
        expected["paths"].update(mine["openapi_paths"])
        expected["components"]["schemas"].update(mine["openapi_schemas"])
        unconfirmed = additions["unconfirmed_writes"]  # reviewed 2026-12-16: the bell's booking_unconfirmed kind
        assert not unconfirmed["openapi_paths"]
        expected["components"]["schemas"].update(unconfirmed["openapi_schemas"])
        asked = additions["top_up_cancel_unconfirmed"]  # reviewed 2026-12-17: a cancel ToroForge could not confirm
        assert not asked["openapi_paths"]
        expected["components"]["schemas"].update(asked["openapi_schemas"])
        eligibility = additions["eligibility_settings"]  # reviewed 2026-12-17: Settings > Eligibility, and its bell kind
        expected["paths"].update(eligibility["openapi_paths"])
        expected["components"]["schemas"].update(eligibility["openapi_schemas"])
        page = additions["eligibility_page"]  # reviewed 2026-12-17: the Eligibility page and its Quick checks
        expected["paths"].update(page["openapi_paths"])
        expected["components"]["schemas"].update(page["openapi_schemas"])
        self.assertEqual(expected, self.app.openapi())

    def test_my_password_routes_take_the_signed_in_account_never_an_email(self):
        # Owner, 2026-12-16: the Security page sent a code to any email typed in it.
        from app.services.auth import password_reset
        sent = {"message": "We sent a 6-digit code to e•••••ra@clinic.com.", "sent_to": "e•••••ra@clinic.com"}
        with patch.object(password_reset, "send_my_code", AsyncMock(return_value=sent)) as send, \
                patch.object(password_reset, "change_my_password", AsyncMock(return_value={"message": "Changed"})) as change:
            answer = self.client.post("/me/password/code", json={"email": "someone@else.com"})
            self.assertEqual((answer.status_code, answer.json()), (202, sent))
            send.assert_awaited_once_with(self.db, user_id=self.user.id)
            answer = self.client.post("/me/password", json={"code": "123 456", "new_password": "new-password",
                                                             "email": "someone@else.com"})
            self.assertEqual(answer.status_code, 200)
            change.assert_awaited_once_with(self.db, user_id=self.user.id, code="123456", new_password="new-password")

    def test_disabled_webhook_does_not_enqueue(self):
        row = clinic(is_disabled=True, crm_type="ghl")
        self.db.scalar.return_value = row
        payload = dict(event_id="event", contact_id="contact", commslog="", status="Scheduled",
                       Date="2026-10-17", start_time="09:00", end_time="09:30", first_name="Test",
                       last_name="Patient", BirthDate="2000-01-01", Gender="Male", calendar_id="calendar",
                       Note="", WirelessPhone="000", Email="patient@example.com", PriProv="1")
        with patch("app.infrastructure.queue.appointments_queue.enqueue") as enqueue:
            # The real secret check, through GoHighLevel's adapter.
            response = self.client.post(f"/webhook/ghl/{row.id}", json=payload,
                                        headers={"X-Webhook-Secret": "webhook-secret"})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()["detail"], "Clinic is disabled")
        enqueue.assert_not_called()

    def test_malformed_bearer_header_keeps_health_route_available(self):
        response = self.client.get("/", headers={"Authorization": "Bearer"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("x-request-id", response.headers)

    def test_refresh_keeps_response_keys_and_cookie_settings(self):
        from core.models import Users
        from auth.login import router
        from fastapi import FastAPI
        from core.database import get_db
        app = FastAPI()
        app.include_router(router)
        user = Users(id=uuid4(), full_name="Test", email="test@example.com", password="unused",
                     is_active=True, token_version=1, refresh_jti="old")
        app.dependency_overrides[get_db] = lambda: self.db
        with TestClient(app, base_url="https://backend.invalid") as client, \
             patch("auth.login.validate_refresh_token", return_value=user):
            client.cookies.set("refresh_token", "old-token", path="/login/refresh")
            client.cookies.set("csrf_token", "csrf", path="/")
            response = client.post("/login/refresh", headers={"X-CSRF-Token": "csrf"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(set(response.json()), {"access_token", "csrf_token"})
        headers = response.headers.get_list("set-cookie")
        self.assertEqual(len(headers), 3)
        for cookie in headers:
            self.assertIn("SameSite=none", cookie)
            self.assertIn("Secure", cookie)
        refresh = next(cookie for cookie in headers if cookie.startswith("refresh_token="))
        self.assertIn("Path=/login/refresh", refresh)
        self.assertIn("HttpOnly", refresh)
