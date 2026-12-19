from contextlib import ExitStack
from datetime import date, datetime, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
from fastapi import HTTPException, FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from runtime_support import configure_test_environment, guarded_local_services
configure_test_environment()

from sqlalchemy import func, select, text
from local_database import close_local_session, local_session, local_sync_session
from app.models.entities import RegisteredClinics, Patients, Dso, RoleAssignment, Audit_logs, ExternalOperation, Users
from app.schemas.api import patient_model, AppointmentRequest, usercreate, cliniccreate, Webhook_requests
from app.services.patient_creation import PatientService
from app.services.appointment_service import AppointmentService
from app.services.external_operations import ReconciliationRequired
from app.security.encryption import encrypt_secret, decode_secret, decode_json_secret
from app.infrastructure.providers.opendental import OpenDentalRequestError
from app.integrations.practice.opendental.adapter import OpenDentalPractice
from app.services.patient_creation import PatientMatchError
from clinic_rows import connections

_guard = None
def setUpModule():
    global _guard
    _guard = guarded_local_services();_guard.__enter__()
def tearDownModule():
    _guard.__exit__(None,None,None)


def clinic_row():
    return RegisteredClinics(id=uuid4(),crm_type="ghl",clinic_name="Test",clinic_number=1,clinic_timezone="UTC",
        integrations=connections(), owner_id=uuid4())


class PatientMatchingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db,self.engine=await local_session();self.clinic=clinic_row();self.db.add(self.clinic);await self.db.commit()
        self.patient=patient_model(FName="Test",LName="Patient",Birthdate="2000-01-01",Gender="Unknown")
        self.provider=SimpleNamespace(search_patients=AsyncMock(return_value=[]),create_patient=AsyncMock(return_value={"PatNum":12}))
        self.service=PatientService(self.db,OpenDentalPractice(self.provider),self.clinic.id)
    async def asyncTearDown(self):await close_local_session(self.db,self.engine)

    async def test_missing_birthdate_does_not_search_or_create(self):
        self.patient.Birthdate=None
        with self.assertRaises(PatientMatchError):await self.service.resolve_patnum(self.patient,"contact")
        self.provider.search_patients.assert_not_awaited();self.provider.create_patient.assert_not_awaited()

    async def test_multiple_identity_matches_require_manual_resolution(self):
        record={"PatNum":12,"FName":"Test","LName":"Patient","Birthdate":"2000-01-01"}
        self.provider.search_patients.return_value=[record,record|{"PatNum":13}]
        with self.assertRaises(PatientMatchError):await self.service.resolve_patnum(self.patient,"contact")
        self.provider.create_patient.assert_not_awaited()

    def same_name_and_birthday(self,first,count):
        """Other patients with this last name and birth date: OpenDental's search returns them too."""
        return [{"PatNum":n,"FName":"Other","LName":"Patient","Birthdate":"2000-01-01"} for n in range(first,first+count)]

    async def test_a_second_match_on_a_later_page_requires_manual_resolution(self):
        record={"PatNum":12,"FName":"Test","LName":"Patient","Birthdate":"2000-01-01"}
        self.provider.search_patients.side_effect=[[record,*self.same_name_and_birthday(200,99)],[record|{"PatNum":13}]]
        with self.assertRaises(PatientMatchError):await self.service.resolve_patnum(self.patient,"contact")
        self.provider.create_patient.assert_not_awaited()
        self.assertIsNone((await self.db.scalars(select(Patients))).one().pat_num)  # linked to neither

    async def test_the_one_match_on_a_later_page_is_linked(self):
        record={"PatNum":12,"FName":"Test","LName":"Patient","Birthdate":"2000-01-01"}
        self.provider.search_patients.side_effect=[self.same_name_and_birthday(200,100),[record]]
        self.assertEqual((await self.service.resolve_patnum(self.patient,"contact"))[1],12)
        self.provider.create_patient.assert_not_awaited()

    async def test_a_search_too_long_to_read_requires_manual_resolution(self):
        self.provider.search_patients.side_effect=lambda **search:self.same_name_and_birthday(200,100)  # Offset ignored
        with self.assertRaisesRegex(PatientMatchError,"more patients"):await self.service.resolve_patnum(self.patient,"contact")
        self.provider.create_patient.assert_not_awaited()

    async def test_a_partial_name_match_is_not_silently_selected(self):
        self.provider.search_patients.return_value=[{"PatNum":12,"LName":"Patient"}]
        with self.assertRaises(PatientMatchError):await self.service.resolve_patnum(self.patient,"contact")
        self.provider.create_patient.assert_not_awaited()

    async def test_created_patient_is_reused_and_demographics_are_encrypted(self):
        first=await self.service.resolve_patnum(self.patient,"contact")
        second=await self.service.resolve_patnum(self.patient,"contact")
        self.assertEqual(first,second);self.provider.create_patient.assert_awaited_once()
        row=(await self.db.scalars(select(Patients))).one()
        self.assertNotIn("Patient",row.LName);self.assertEqual(decode_secret(row.Gender),"Unknown")

    async def test_unknown_creation_never_blindly_creates_again(self):
        self.provider.create_patient.side_effect=TimeoutError("unknown")
        with self.assertRaises(TimeoutError):await self.service.resolve_patnum(self.patient,"contact")
        with self.assertRaises(ReconciliationRequired):await self.service.resolve_patnum(self.patient,"contact")
        self.provider.create_patient.assert_awaited_once()


class AppointmentJournalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db,self.engine=await local_session();self.clinic=clinic_row();self.db.add(self.clinic);await self.db.commit()
        self.provider=SimpleNamespace(create_appointments=AsyncMock(return_value={"AptNum":42}),
            create_commslog=AsyncMock(return_value={}),create_pops=AsyncMock(return_value={}))
        self.service=AppointmentService(self.db,self.clinic,OpenDentalPractice(self.provider))
        self.req=AppointmentRequest(date_str="2026-10-17",start_str="09:00",end_str="09:30",status="Scheduled",
            calendar_id="calendar",event_id="event",contact_id="contact",pat_id=uuid4(),pat_Num=12,clinic_timezone="UTC",
            commslog="called",pop_up="note")
    async def asyncTearDown(self):await close_local_session(self.db,self.engine)

    async def create(self):
        return await self.service.create_appointment(self.req,chair=1,start_dt=datetime(2026,10,17,9),end_dt=datetime(2026,10,17,9,30))

    async def test_creation_result_can_resume_without_duplicate_appointment(self):
        self.assertEqual(await self.create(),{"AptNum":42})
        self.assertEqual(await self.create(),{"AptNum":42})
        self.provider.create_appointments.assert_awaited_once()

    async def test_popup_and_commlog_receipts_survive_local_flag_failure(self):
        await self.service.handle_commslog(self.req);await self.service.handle_popups(self.req)
        await self.service.handle_commslog(self.req);await self.service.handle_popups(self.req)
        self.provider.create_commslog.assert_awaited_once();self.provider.create_pops.assert_awaited_once()

    async def test_booking_availability_can_bypass_a_stale_cache(self):
        self.provider.get_appointments_in_operatory=AsyncMock(return_value=[])
        # Booking reads a chair's day from the dental system every time, never the cached copy.
        with patch("app.infrastructure.cache.operatory_cache.get_operatory_day_appointments_cached") as cache, \
             patch("app.services.appointment_service.set_operatory_day_appointments_cached"):
            await self.service.chair_day(1,date(2026,10,17))
        cache.assert_not_called();self.provider.get_appointments_in_operatory.assert_awaited_once()


class DataPrivacyTests(unittest.TestCase):
    def test_blind_name_index_supports_prefix_without_plaintext(self):
        from app.security.search_index import name_index,name_search_token
        index=name_index("Test Patient")
        self.assertNotIn("patient",index.lower());self.assertIn(name_search_token("pati"),index)
        self.assertNotIn(name_search_token("unrelated"),index)

    def test_cache_ciphertext_is_not_plain_json(self):
        from app.infrastructure.cache.resilience import encode_cache_payload,decode_cache_payload
        value={"patient_name":"Test Patient"};stored=encode_cache_payload(value)
        self.assertNotIn("Test Patient",stored);self.assertEqual(decode_cache_payload(stored),value)

    def test_change_key_includes_event_and_payload_changes(self):
        from app.services.appointment_sync_log_helper import AppointmentSyncLogService,SyncLogInput
        data=SyncLogInput(clinic_id=uuid4(),inbound_event_id=None,pat_id=None,appointment_id=None,contact_id="contact",
            event_id="one",apt_num=None,patient_name=None,date_str="2026-10-17",start_str="09:00",end_str="09:30",
            appointment_status="Scheduled",direction=__import__('app.models.entities',fromlist=['SyncDirection']).SyncDirection.CRM_TO_OD,payload={"note":"first"})
        service=AppointmentSyncLogService(MagicMock());first=service.build_change_key(data)
        data.event_id="two";self.assertNotEqual(first,service.build_change_key(data))
        data.event_id="one";data.payload={"note":"updated"};self.assertNotEqual(first,service.build_change_key(data))

    def test_backfill_encrypts_a_clinic_key_left_in_plain_text(self):
        from tools.backfill_private_data import plan
        db,engine=local_sync_session()
        try:
            c=clinic_row();db.add(c);db.commit()
            practice=c.connection("practice")
            practice.credentials={**practice.credentials,"developer_key":"typed in plain"};db.commit()
            changes,counts=plan(db)
            self.assertEqual(counts.get("clinic_integrations"),1)
            [(row,updates)]=[change for change in changes if change[0] is practice]
            self.assertEqual(decode_secret(updates["credentials"]["developer_key"]),"typed in plain")
            self.assertEqual(updates["credentials"]["customer_key"],practice.credentials["customer_key"])  # already encrypted: kept
        finally:db.close();engine.dispose()

    def test_backfill_dry_run_is_non_mutating_then_idempotent(self):
        from tools.backfill_private_data import plan
        db,engine=local_sync_session()
        try:
            c=clinic_row();db.add(c);db.commit()
            row=Patients(id=uuid4(),FName="Test",LName="Patient",Gender="Unknown",phone="123",email="x@example.com",
                contact_id="contact",contact_id_hash=None,clinic_id=c.id,pat_num=12)
            db.add(row);db.commit();changes,counts=plan(db)
            self.assertEqual(row.FName,"Test");self.assertFalse(db.dirty);self.assertEqual(counts["patients"],1)
            for entity,updates in changes:
                for name,value in updates.items():setattr(entity,name,value)
            db.commit();self.assertEqual(plan(db)[0],[])
            self.assertEqual(decode_secret(row.FName),"Test")
        finally:db.close();engine.dispose()


class LocalDatabaseTests(unittest.TestCase):
    """The SQLite stand-in keeps an id as an id, whatever characters it happens to be made of."""

    def test_an_id_that_reads_as_a_number_comes_back_as_the_same_id(self):
        from uuid import UUID
        # A random id is 32 characters, each one of 0-9 or a-f. About one id in a million is
        # all digits, or digits around a single "e" (which reads as "times ten to the power
        # of"). SQLite kept such an id as a number, and the test that drew it failed reading
        # it back: one failing test, now and then, in a full run.
        all_digits = UUID("12345678-9012-4345-8789-012345678901")
        digits_around_an_e = UUID("12345678-9012-4345-8789-0123456789e1")
        db, engine = local_sync_session()
        try:
            clinic = clinic_row()
            clinic.id, clinic.owner_id = all_digits, digits_around_an_e
            db.add(clinic)
            db.commit()
            db.expire_all()

            back = db.scalars(select(RegisteredClinics)).one()
            self.assertEqual((back.id, back.owner_id), (all_digits, digits_around_an_e))
            kept_as = db.execute(text("select typeof(id), typeof(owner_id) from registered_clinics")).one()
            self.assertEqual(tuple(kept_as), ("text", "text"))
        finally:
            db.close()
            engine.dispose()


class RegistrationAndValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_dso_and_admin_role_commit_together_and_rollback_together(self):
        from app.services.registration import create_dso
        db,engine=await local_session()
        count=lambda model: db.scalar(select(func.count()).select_from(model))
        try:
            founder=Users(id=uuid4(),full_name="tola",email="tola@example.com",password="x")
            db.add(founder);await db.commit();user=founder.id
            with patch.object(db,"commit",side_effect=RuntimeError("failure")), self.assertRaises(RuntimeError):
                await create_dso(db,user_id=user,name="Test")
            self.assertEqual(await count(Dso),0);self.assertEqual(await count(RoleAssignment),0)
            await create_dso(db,user_id=user,name="Test")
            self.assertEqual(await count(Dso),1);self.assertEqual(await count(RoleAssignment),1)
            dso=(await db.scalars(select(Dso))).one();audit=(await db.scalars(select(Audit_logs))).one()
            # One row, in the new DSO's own log, naming who founded it.
            self.assertEqual((audit.action,audit.dso_id,audit.shown,audit.actor_user_id,audit.actor_name,audit.summary),
                             ("dso_created",dso.id,True,user,"tola","Created the DSO Test"))
        finally:await close_local_session(db,engine)

    def test_password_bcrypt_limit_uses_bytes_and_names_cannot_be_blank(self):
        for data in ({"full_name":" ","password":"password"},{"full_name":"name","password":" "},
                     {"full_name":"name","password":"é"*37}):
            with self.assertRaises(ValidationError):usercreate(email="x@example.com",**data)

    def test_a_full_name_is_2_to_80_characters_with_no_link_or_email_inside(self):
        # Names go into emails to other people ("{name} invited you"): no link may ride along.
        for name in ("A", "x"*81, "Claim your refund at evil.com", "www.evil", "https://evil", "ade@gmail.com",
                     "<b>Ade</b>", "Visit Evil.Co today"):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                usercreate(email="x@example.com", full_name=name, password="password")
        for typed, kept in (("  Oluwaseun   Adebayo-Ogunleye ", "Oluwaseun Adebayo-Ogunleye"), ("Dr. Ada O'Neil", "Dr. Ada O'Neil"),
                            ("J. R. Smith", "J. R. Smith"), ("Adébáyọ̀ Ọlá", "Adébáyọ̀ Ọlá"), ("Li", "Li")):
            with self.subTest(name=typed):
                self.assertEqual(usercreate(email="x@example.com", full_name=typed, password="password").full_name, kept)


def lock_session(lock_free=True):
    # An AsyncSession whose bind hands out one mocked async connection. Its calls are
    # recorded in order on `calls`, so a test can see when the transaction ends.
    calls=[]
    connection=MagicMock(name="AsyncConnection")
    async def execute(statement,params=None):
        calls.append(str(statement));return SimpleNamespace(scalar_one=lambda:lock_free)
    connection.execute=AsyncMock(side_effect=execute)
    for name in ("commit","rollback","invalidate","close"):
        setattr(connection,name,AsyncMock(name=name,side_effect=lambda *a,name=name:calls.append(name)))
    db=MagicMock(name="AsyncSession");db.bind.dialect.name="postgresql"
    db.bind.connect=AsyncMock(return_value=connection)
    return db,connection,calls


class ClinicLockTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_lock_lives_in_one_open_transaction_for_the_whole_workflow(self):
        # Through a transaction pooler a connection keeps its PostgreSQL session only while a
        # transaction is open, so the lock must be a transaction lock and nothing may commit
        # until the workflow is over.
        from app.infrastructure.clinic_lock import clinic_sync_lock
        db,connection,calls=lock_session()
        async with clinic_sync_lock(db,uuid4()):
            self.assertEqual(len(calls),2)
            self.assertIn("SET LOCAL idle_in_transaction_session_timeout = '20min'",calls[0])
            self.assertIn("pg_try_advisory_xact_lock(",calls[1])
            calls.append("workflow")
        self.assertEqual(calls[2:],["workflow","rollback","close"])
        connection.commit.assert_not_awaited()
        self.assertFalse(any("pg_advisory_lock" in call or "unlock" in call for call in calls))

    async def test_the_lock_outlasts_the_longest_job(self):
        from app.infrastructure import clinic_lock,line_queue
        self.assertGreater(int(clinic_lock.HOLD_AT_MOST.removesuffix("min"))*60,line_queue.JOB_TIMEOUT)

    async def test_busy_lock_never_enters_workflow_and_closes_connection(self):
        from app.infrastructure.clinic_lock import clinic_sync_lock,ClinicBusyError
        db,connection,calls=lock_session(lock_free=False)
        with self.assertRaises(ClinicBusyError):
            async with clinic_sync_lock(db,uuid4()):self.fail("busy workflow entered")
        self.assertEqual(calls[-2:],["rollback","close"])

    async def test_a_failed_workflow_still_ends_the_transaction(self):
        from app.infrastructure.clinic_lock import clinic_sync_lock
        db,connection,calls=lock_session()
        with self.assertRaises(ValueError):
            async with clinic_sync_lock(db,uuid4()):raise ValueError("booking failed")
        self.assertEqual(calls[-2:],["rollback","close"])

    async def test_unlock_failure_invalidates_connection_before_pool_return(self):
        from app.infrastructure.clinic_lock import clinic_sync_lock
        db,connection,calls=lock_session()
        connection.rollback.side_effect=RuntimeError("rollback failed")
        with self.assertRaises(RuntimeError):
            async with clinic_sync_lock(db,uuid4()):pass
        connection.invalidate.assert_awaited_once();connection.close.assert_awaited_once()
        self.assertEqual(calls[-2:],["invalidate","close"])


class ReadinessAndStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_readiness_reports_dependency_outage_as_503(self):
        from app.controllers.health import readiness
        with patch("app.controllers.health.ping_db",return_value=(False,"failure")), \
             patch("app.controllers.health.ops_redis",SimpleNamespace(ping=AsyncMock(return_value=True))), \
             patch("app.controllers.health.cache_redis",SimpleNamespace(ping=AsyncMock(return_value=True))):
            response=await readiness()
        self.assertEqual(response.status_code,503);self.assertFalse(json.loads(response.body)["database"])

    async def test_revoked_stream_sends_no_waiting_event_and_closes_pubsub(self):
        # Access is granted when the stream opens, then revoked while it waits for an event.
        from app.controllers.sync_logs import sync_log_clinic as module
        from app.controllers.sync_logs import streaming
        from app.security import stream_access
        request=SimpleNamespace(headers={"Authorization":"Bearer token"},cookies={},is_disconnected=AsyncMock(return_value=False))
        pubsub=SimpleNamespace(subscribe=AsyncMock(),get_message=AsyncMock(return_value={"type":"message","data":"private event"}),
            unsubscribe=AsyncMock(),aclose=AsyncMock())
        # Each permission check opens `async with AsyncSessionLocal() as db`.
        session=MagicMock(name="session context")
        session.__aenter__=AsyncMock(return_value=MagicMock(name="AsyncSession"))
        session.__aexit__=AsyncMock(return_value=False)
        with patch.object(stream_access,"AsyncSessionLocal",return_value=session), \
             patch.object(stream_access,"get_current_user",return_value=SimpleNamespace(id=uuid4())), \
             patch.object(stream_access,"require_clinic_access",side_effect=[None,HTTPException(403)]) as access, \
             patch.object(streaming,"cache_redis",SimpleNamespace(pubsub=lambda:pubsub)):
            response=await module.stream_clinic_sync_logs_events(uuid4(),request)
            body="".join([part async for part in response.body_iterator])
        self.assertIn("access_revoked",body);self.assertNotIn("private event",body)
        self.assertEqual(access.call_count,2)
        # Every permission check opens its own session and must close it.
        pubsub.aclose.assert_awaited_once();self.assertEqual(session.__aexit__.await_count,2)

    async def test_stream_without_token_is_rejected_before_subscribing(self):
        from app.controllers.sync_logs import sync_log_dso as module
        from app.controllers.sync_logs import streaming
        request=SimpleNamespace(headers={},cookies={},url=SimpleNamespace(path="/dsos/x/sync-logs/stream"))
        pubsub=MagicMock()
        with patch.object(streaming,"cache_redis",SimpleNamespace(pubsub=lambda:pubsub)), \
             self.assertRaises(HTTPException) as caught:
            await module.stream_dso_sync_logs_page(uuid4(),request)
        self.assertEqual(caught.exception.status_code,401)
        pubsub.subscribe.assert_not_called()


    async def test_a_sync_log_change_reaches_the_browser_named_the_same_in_both_places(self):
        # Codex, 2026-12-07: the published payload said "sync_logs_chnaged" while the SSE event is
        # "sync_logs_changed", so a page checking data.type ignored every live update.
        from app.controllers.sync_logs import streaming
        from app.services import sync_log_events
        clinic_id, dso_id, log_id = uuid4(), uuid4(), uuid4()
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
            first=lambda: SimpleNamespace(id=clinic_id, dso_id=dso_id))))
        redis = SimpleNamespace(publish=AsyncMock())
        with patch.object(sync_log_events, "cache_redis", redis), \
             patch.object(sync_log_events, "invalidate_hot_sync_log_cache", AsyncMock()):
            await sync_log_events.publish_sync_log_changed(db, clinic_id=clinic_id, sync_log_id=log_id)

        channels = [call.args[0] for call in redis.publish.await_args_list]
        self.assertEqual(channels, [f"sync_logs:dso:{dso_id}", f"sync_logs:clinic:{clinic_id}"])
        published = redis.publish.await_args_list[1].args[1]
        self.assertEqual(json.loads(published), {"type": "sync_logs_changed", "clinic_id": str(clinic_id),
                                                 "sync_log_id": str(log_id), "dso_id": str(dso_id)})

        # What the browser receives: the event's name and the type inside it agree.
        request = SimpleNamespace(is_disconnected=AsyncMock(side_effect=[False, True]))
        pubsub = SimpleNamespace(subscribe=AsyncMock(), unsubscribe=AsyncMock(), aclose=AsyncMock(),
                                 get_message=AsyncMock(return_value={"type": "message", "data": published}))
        with patch.object(streaming, "cache_redis", SimpleNamespace(pubsub=lambda: pubsub)), \
             patch.object(streaming, "THROTTLE_SECONDS", 0):
            frames = [frame async for frame in streaming._sync_log_events(request, channel="c", revalidate=AsyncMock())]
        [update] = [frame for frame in frames if frame.startswith("event: sync_logs_changed")]
        name, data = update.strip().split("\n")
        self.assertEqual(name, "event: sync_logs_changed")
        self.assertEqual(json.loads(data.removeprefix("data: "))["type"], "sync_logs_changed")


class ProviderBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_ghl_decodes_json_and_never_retries_unknown_writes(self):
        import httpx
        from app.infrastructure.providers.ghl import GHL
        service=GHL("test","location","test")
        service.cb=MagicMock()
        response=httpx.Response(200,json={"contact":{"id":"123"}},request=httpx.Request("GET","https://example.com"))
        from app.domain.errors import ProviderUnavailable
        with patch("app.infrastructure.http_client.shared_client") as client, \
             patch("app.infrastructure.http_client.retry_with_backoff",new_callable=AsyncMock) as retry:
            request=client.return_value.request=AsyncMock(return_value=response)
            result=await service._request("POST","/contacts",json={"firstName":"Test"})
            self.assertEqual(result,{"contact":{"id":"123"}})
            retry.assert_not_awaited()
            request.side_effect=httpx.ReadTimeout("unknown")
            # Reviewed: GoHighLevel failures are now the shared kinds, like OpenDental's.
            with self.assertRaises(ProviderUnavailable):await service._request("POST","/contacts",json={})
            self.assertEqual(request.await_count,2)
            retry.assert_not_awaited()
    async def test_only_failures_before_sending_are_marked_not_sent(self):
        import httpx
        from app.domain.operations import RequestNotSent
        from app.infrastructure.circuit_breaker import CircuitBreakerOpenError
        from app.infrastructure.http_client import call_provider
        from app.integrations.practice.opendental.client import OPENDENTAL_ERRORS, OpenDentalUnavailableError

        async def post(breaker):
            return await call_provider(method="POST", url="https://opendental.test/appointments", headers={},
                                       breaker=breaker, errors=OPENDENTAL_ERRORS)
        for error, not_sent in ((httpx.ConnectError("refused"), True), (httpx.ConnectTimeout("slow"), True),
                                (httpx.PoolTimeout("busy"), True), (httpx.ReadTimeout("no answer"), False),
                                (httpx.RemoteProtocolError("dropped"), False)):
            with self.subTest(error=type(error).__name__), \
                    patch("app.infrastructure.http_client.shared_client") as client:
                client.return_value.request = AsyncMock(side_effect=error)
                with self.assertRaises(OpenDentalUnavailableError) as raised:
                    await post(MagicMock())
                self.assertEqual(isinstance(raised.exception, RequestNotSent), not_sent)

        with patch("app.infrastructure.http_client.shared_client") as client:
            with self.assertRaises(CircuitBreakerOpenError) as raised:
                await post(MagicMock(allow_request=MagicMock(return_value=False)))
        self.assertIsInstance(raised.exception, RequestNotSent)
        client.assert_not_called()  # blocked before anything was sent

    async def test_reads_are_tried_five_times_unless_someone_is_waiting(self):
        import httpx
        from app.domain.errors import ProviderUnavailable
        from app.infrastructure.http_client import ProviderErrors, call_provider
        for read_tries, expected in ((None, 5), (1, 1)):
            with self.subTest(read_tries=read_tries), \
                    patch("app.infrastructure.http_client.shared_client") as client, \
                    patch("app.infrastructure.http_client.asyncio.sleep", new_callable=AsyncMock):
                request = client.return_value.request = AsyncMock(side_effect=httpx.ConnectTimeout("slow"))
                options = {} if read_tries is None else {"read_tries": read_tries}
                with self.assertRaises(ProviderUnavailable):
                    await call_provider(method="GET", url="https://example.com/x", headers={}, breaker=MagicMock(),
                                        errors=ProviderErrors(name="Vendor"), **options)
                self.assertEqual(request.await_count, expected)
    def test_login_key_does_not_contain_email_or_address(self):
        from app.services.auth.login_attempts import login_attempts
        key=login_attempts("Person@example.com","127.0.0.1")
        self.assertNotIn("Person",key);self.assertNotIn("example.com",key);self.assertNotIn("127.0.0.1",key)
        self.assertEqual(key,login_attempts(" person@example.com ","127.0.0.1"))


class MigrationPreparationTests(unittest.TestCase):
    def migration(self):
        import importlib.util
        from pathlib import Path
        path=Path(__file__).resolve().parents[1]/"alembic/versions/f4a100000001_external_operations_and_wallet_scope.py"
        spec=importlib.util.spec_from_file_location("phase4_revision",path)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        return module
    def test_revision_is_single_head_and_existing_chain_is_preserved(self):
        from alembic.config import Config
        from alembic.script import ScriptDirectory
        script=ScriptDirectory.from_config(Config("alembic.ini"))
        self.assertEqual(script.get_heads(),["f4a100000029"])
        self.assertEqual(script.get_revision("f4a100000029").down_revision,"f4a100000028")
        self.assertEqual(script.get_revision("f4a100000028").down_revision,"f4a100000027")
        self.assertEqual(script.get_revision("f4a100000027").down_revision,"f4a100000026")
        self.assertEqual(script.get_revision("f4a100000026").down_revision,"f4a100000025")
        self.assertEqual(script.get_revision("f4a100000025").down_revision,"f4a100000024")
        self.assertEqual(script.get_revision("f4a100000024").down_revision,"f4a100000023")
        self.assertEqual(script.get_revision("f4a100000023").down_revision,"f4a100000022")
        self.assertEqual(script.get_revision("f4a100000022").down_revision,"f4a100000021")
        self.assertEqual(script.get_revision("f4a100000021").down_revision,"f4a100000020")
        self.assertEqual(script.get_revision("f4a100000020").down_revision,"f4a100000019")
        self.assertEqual(script.get_revision("f4a100000019").down_revision,"f4a100000018")
        self.assertEqual(script.get_revision("f4a100000018").down_revision,"f4a100000017")
        self.assertEqual(script.get_revision("f4a100000017").down_revision,"f4a100000016")
        self.assertEqual(script.get_revision("f4a100000016").down_revision,"f4a100000015")
        self.assertEqual(script.get_revision("f4a100000015").down_revision,"f4a100000014")
        self.assertEqual(script.get_revision("f4a100000014").down_revision,"f4a100000013")
        self.assertEqual(script.get_revision("f4a100000013").down_revision,"f4a100000012")
        self.assertEqual(script.get_revision("f4a100000012").down_revision,"f4a100000011")
        self.assertEqual(script.get_revision("f4a100000011").down_revision,"f4a100000010")
        self.assertEqual(script.get_revision("f4a100000010").down_revision,"f4a100000009")
        self.assertEqual(script.get_revision("f4a100000009").down_revision,"f4a100000008")
        self.assertEqual(script.get_revision("f4a100000008").down_revision,"f4a100000007")
        self.assertEqual(script.get_revision("f4a100000007").down_revision,"f4a100000006")
        self.assertEqual(script.get_revision("f4a100000006").down_revision,"f4a100000005")
        self.assertEqual(script.get_revision("f4a100000005").down_revision,"f4a100000004")
        self.assertEqual(script.get_revision("f4a100000004").down_revision,"f4a100000003")
        self.assertEqual(script.get_revision("f4a100000003").down_revision,"f4a100000002")
        self.assertEqual(script.get_revision("f4a100000002").down_revision,"f4a100000001")
        self.assertEqual(script.get_revision("f4a100000001").down_revision,"d64762c7874a")
    def test_audit_log_migration_adds_what_the_model_declares_and_makes_rows_final(self):
        import importlib.util
        from sqlalchemy.dialects import postgresql
        from app.models.entities import Base
        spec=importlib.util.spec_from_file_location("audit_rows","alembic/versions/f4a100000006_audit_log_rows.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        model=Base.metadata.tables["audit_logs"];dialect=postgresql.dialect()
        def shape(column):
            default=column.server_default.arg if column.server_default is not None else None
            return (column.name,column.type.compile(dialect),column.nullable,str(getattr(default,"text",default)))
        added=[]
        for call in fake.add_column.call_args_list:
            table,column=call.args;self.assertEqual(table,"audit_logs");added.append(shape(column))
        # Every column the model has that the table did not, in the model's order (added at the end;
        # the id comes from the Autoid mixin, listed last).
        new=[shape(column) for column in model.columns if column.name!="id"][-len(added):]
        self.assertEqual(added,new)
        self.assertEqual([column[0] for column in new][0],"dso_id")
        indexes={index.name:([column.name for column in index.columns],str(index.dialect_options["postgresql"]["where"]))
                 for index in model.indexes if index.dialect_options["postgresql"]["where"] is not None}
        self.assertEqual(sorted(indexes),["ix_audit_logs_clinic_log","ix_audit_logs_dso_log"])
        made={call.args[0]:(call.args[2],str(call.kwargs["postgresql_where"])) for call in fake.create_index.call_args_list}
        self.assertEqual(made,indexes)
        sql=" ".join(str(call.args[0]) for call in fake.execute.call_args_list)
        self.assertIn("BEFORE UPDATE OR DELETE ON audit_logs",sql)
        self.assertIn("RAISE EXCEPTION",sql)
        # Downgrade undoes all of it.
        fake=MagicMock()
        with patch.object(module,"op",fake):module.downgrade()
        self.assertEqual(sorted(call.args[1] for call in fake.drop_column.call_args_list),sorted(c[0] for c in added))
        self.assertEqual(sorted(call.args[0] for call in fake.drop_index.call_args_list),sorted(indexes))
        self.assertIn("DROP TRIGGER IF EXISTS audit_logs_are_final",
                      " ".join(str(call.args[0]) for call in fake.execute.call_args_list))
    def test_alert_email_migration_creates_the_table_the_model_declares(self):
        import importlib.util
        from sqlalchemy.dialects import postgresql
        from app.models.entities import Base
        spec=importlib.util.spec_from_file_location("alert_emails","alembic/versions/f4a100000005_alert_emails.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        [call]=fake.create_table.call_args_list
        name,*items=call.args
        dialect=postgresql.dialect()
        def shape(column):
            default=column.server_default.arg if column.server_default is not None else None
            return (column.type.compile(dialect),column.nullable,str(getattr(default,"text",default)),
                    sorted((key.target_fullname,key.ondelete) for key in column.foreign_keys))
        columns={item.name:shape(item) for item in items if hasattr(item,"type")}
        model=Base.metadata.tables["alert_emails"]
        self.assertEqual(name,"alert_emails")
        self.assertEqual(columns,{column.name:shape(column) for column in model.columns})
        [unique]=[item for item in items if not hasattr(item,"type")]
        self.assertEqual((unique.name,[column for column in unique._pending_colargs]),("uq_alert_email_recipient",["alert_id","user_id"]))
        [index]=fake.create_index.call_args_list
        self.assertEqual((index.args,str(index.kwargs["postgresql_where"])),
                         (("ix_alert_emails_due","alert_emails",["next_attempt_at"]),"next_attempt_at IS NOT NULL"))
    def test_key_check_migration_adds_the_counter_the_model_declares(self):
        import importlib.util
        from sqlalchemy.dialects import postgresql
        from app.models.entities import Base
        spec=importlib.util.spec_from_file_location("key_checks","alembic/versions/f4a100000003_practice_key_checks.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        [call]=fake.add_column.call_args_list
        table,column=call.args
        model=Base.metadata.tables["registered_clinics"].c["practice_key_checks"]
        dialect=postgresql.dialect()
        self.assertEqual((table,column.name,column.type.compile(dialect),column.nullable,str(column.server_default.arg)),
                         ("registered_clinics","practice_key_checks",model.type.compile(dialect),model.nullable,
                          str(model.server_default.arg)))
    def uniqueness_migration(self):
        import importlib.util
        spec=importlib.util.spec_from_file_location("uniqueness","alembic/versions/f4a100000004_unique_registrations_and_invites.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        return module
    def test_uniqueness_migration_creates_exactly_the_indexes_the_models_declare(self):
        from app.models.entities import Base
        module=self.uniqueness_migration();fake=MagicMock()
        fake.get_bind.return_value.execute.return_value.scalar_one.return_value=0
        with patch.object(module,"op",fake):module.upgrade()
        created={call.args[0]:call for call in fake.create_index.call_args_list}
        self.assertEqual(set(created),{"uq_dso_clinic_number","uq_standalone_clinic_name",
                                       "uq_pending_dso_invite","uq_pending_clinic_invite"})
        for name,call in created.items():
            model_index=next(i for i in Base.metadata.tables[call.args[1]].indexes if i.name==name)
            self.assertEqual((call.args[2],call.kwargs["unique"]),([c.name for c in model_index.columns],True),name)
            self.assertEqual(str(call.kwargs["postgresql_where"]),str(model_index.dialect_options["postgresql"]["where"]),name)
        with patch.object(module,"op",fake):module.downgrade()
        self.assertEqual({call.args[0] for call in fake.drop_index.call_args_list},set(created))
    def test_uniqueness_migration_stops_before_any_index_when_duplicates_exist(self):
        module=self.uniqueness_migration();fake=MagicMock()
        fake.get_bind.return_value.execute.return_value.scalar_one.side_effect=[0,0,2,0]  # two pending DSO invites
        with patch.object(module,"op",fake),self.assertRaisesRegex(RuntimeError,"uq_pending_dso_invite: 2"):module.upgrade()
        fake.create_index.assert_not_called()
    def test_line_migration_adds_exactly_what_the_models_declare(self):
        import importlib.util
        from sqlalchemy.dialects import postgresql
        from app.models.entities import Base
        spec=importlib.util.spec_from_file_location("line_migration","alembic/versions/f4a100000002_clinic_event_line.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        added={(call.args[0],call.args[1].name):call.args[1] for call in fake.add_column.call_args_list}
        self.assertEqual(set(added),{("appointments","last_event_received_at"),("appointments","note_hash"),
                                     ("inbound_events","sync_log_id"),("inbound_events","next_attempt_at"),
                                     ("inbound_events","alert_id"),("registered_clinics","sync_paused_until")})
        dialect=postgresql.dialect()
        for (table,name),column in added.items():
            model=Base.metadata.tables[table].c[name]
            self.assertEqual((column.type.compile(dialect),column.nullable),(model.type.compile(dialect),model.nullable),name)
        import sqlalchemy as sa
        from sqlalchemy.schema import CreateTable
        # The bell's notices came later (f4a100000012): its columns, and alert_id made optional.
        # And what a notice is about (f4a100000028: subject_key).
        later={"user_notifications":{"kind","clinic_id","dso_id","message","subject_key"}}
        made_optional={("user_notifications","alert_id")}
        for call in fake.create_table.call_args_list:  # the two new tables, column for column
            table=sa.Table(call.args[0],sa.MetaData(),*call.args[1:])
            model=Base.metadata.tables[call.args[0]]
            self.assertEqual({c.name:(c.type.compile(dialect),c.nullable) for c in table.columns},
                             {c.name:(c.type.compile(dialect),c.nullable and (call.args[0],c.name) not in made_optional)
                              for c in model.columns if c.name not in later.get(call.args[0],())},call.args[0])
        self.assertEqual(sorted(call.args[0] for call in fake.create_table.call_args_list),["sync_alerts","user_notifications"])
        for index in fake.create_index.call_args_list:
            model_index=next(i for i in Base.metadata.tables[index.args[1]].indexes if i.name==index.args[0])
            self.assertEqual(index.args[2],[c.name for c in model_index.columns],index.args[0])
            self.assertEqual(index.kwargs.get("unique",False),bool(model_index.unique),index.args[0])
            where=model_index.dialect_options["postgresql"]["where"]
            self.assertEqual(str(index.kwargs.get("postgresql_where")),str(where) if where is not None else "None",index.args[0])
    def test_ghl_name_migration_uses_the_apps_lock_and_statuses(self):
        # f4a100000018 (owner, 2026-12-10): GoHighLevel renamed "ghl", the name its adapter answers to;
        # the old open events retired under the clinic's own lock. Its copies must match the app's.
        import importlib.util
        from app.infrastructure.clinic_lock import lock_key
        from app.integrations.crm.registry import crm_adapter_for
        from app.services import clinic_line
        spec=importlib.util.spec_from_file_location("ghl_name_migration","alembic/versions/f4a100000018_ghl_name.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        clinic=uuid4()
        self.assertEqual(module.lock_key(clinic),lock_key(clinic))
        self.assertEqual((module.RETIRED,set(module.CLOSED)),(clinic_line.RETIRED,set(clinic_line.DONE)))
        self.assertIsNotNone(crm_adapter_for(module.NEW))  # the new name has an adapter ...
        self.assertIsNone(crm_adapter_for(module.OLD))  # ... the old one none
    def test_funding_receipts_migration_adds_what_the_model_declares(self):
        # f4a100000017: who started a top-up (they get its receipt), ToroForge's fee, and notices about a DSO's wallet.
        import importlib.util
        from sqlalchemy import CheckConstraint
        from sqlalchemy.dialects import postgresql
        from app.models.entities import PaymentTransaction, UserNotification
        spec=importlib.util.spec_from_file_location("funding_receipts_migration","alembic/versions/f4a100000017_funding_receipts.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        dialect=postgresql.dialect()
        for call in fake.add_column.call_args_list:
            table,column=call.args;model=PaymentTransaction.__table__.c[column.name]
            self.assertEqual(table,"payment_transactions")
            self.assertEqual((column.type.compile(dialect),column.nullable,column.server_default),
                             (model.type.compile(dialect),model.nullable,model.server_default),column.name)
            self.assertEqual({(fk.target_fullname,fk.ondelete) for fk in column.foreign_keys},
                             {(fk.target_fullname,fk.ondelete) for fk in model.foreign_keys},column.name)
        self.assertEqual(sorted(call.args[1].name for call in fake.add_column.call_args_list),
                         ["provider_fee_minor","started_by_user_id"])
        fake.drop_constraint.assert_called_once_with("ck_user_notification_about","user_notifications",type_="check")
        [check]=[c for c in UserNotification.__table__.constraints
                 if isinstance(c,CheckConstraint) and c.name=="ck_user_notification_about"]
        fake.create_check_constraint.assert_called_once_with("ck_user_notification_about","user_notifications",
                                                             str(check.sqltext))
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        self.assertEqual([c.args for c in down.drop_column.call_args_list],
                         [("payment_transactions","provider_fee_minor"),("payment_transactions","started_by_user_id")])
        self.assertIn("clinic_id IS NULL",down.execute.call_args.args[0])  # notices about a DSO's wallet go first
    def test_switch_back_on_migration_adds_what_the_model_declares(self):
        # f4a100000016: a clinic switched back on sends its changes again from its switch-off (clinic_switch_on).
        import importlib.util
        from sqlalchemy.dialects import postgresql
        from app.models.entities import ClinicIntegrations
        spec=importlib.util.spec_from_file_location("switch_back_on_migration","alembic/versions/f4a100000016_switch_back_on.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        [call]=fake.add_column.call_args_list
        table,column=call.args;model=ClinicIntegrations.__table__.c.changes_resend_from;dialect=postgresql.dialect()
        self.assertEqual((table,column.name),("clinic_integrations","changes_resend_from"))
        self.assertEqual((column.type.compile(dialect),column.nullable,column.server_default),
                         (model.type.compile(dialect),model.nullable,model.server_default))
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        down.drop_column.assert_called_once_with("clinic_integrations","changes_resend_from")
    def test_funding_fee_migration_adds_what_the_model_declares(self):
        # f4a100000015: FumiSync's fee on a wallet top-up (billing.funding_fees); old rows read 0.
        import importlib.util
        from sqlalchemy.dialects import postgresql
        from app.models.entities import PaymentTransaction
        spec=importlib.util.spec_from_file_location("funding_fee_migration","alembic/versions/f4a100000015_funding_fee.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        [call]=fake.add_column.call_args_list
        table,column=call.args;model=PaymentTransaction.__table__.c.fee_minor;dialect=postgresql.dialect()
        self.assertEqual((table,column.name),("payment_transactions","fee_minor"))
        self.assertEqual((column.type.compile(dialect),column.nullable,column.server_default.arg),
                         (model.type.compile(dialect),model.nullable,model.server_default.arg))
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        down.drop_column.assert_called_once_with("payment_transactions","fee_minor")
    def test_transfer_confirmation_migration_adds_its_two_columns(self):
        # f4a100000014: a treasury transfer ToroForge never answered. Both columns are gone since
        # f4a100000019 (a transfer is a move in FumiSync's ledger), so this checks the revision alone.
        import importlib.util
        spec=importlib.util.spec_from_file_location("transfer_confirmation_migration",
                                                    "alembic/versions/f4a100000014_transfer_confirmation.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        added={call.args[1].name:call.args[1] for call in fake.add_column.call_args_list}
        self.assertEqual({call.args[0] for call in fake.add_column.call_args_list},{"wallet_transfers"})
        self.assertEqual(set(added),{"next_check_at","person_told_at"})
        self.assertTrue(all(column.nullable for column in added.values()))
        fake.create_index.assert_called_once_with("ix_wallet_transfers_next_check_at","wallet_transfers",["next_check_at"])
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        down.drop_index.assert_called_once_with("ix_wallet_transfers_next_check_at",table_name="wallet_transfers")
        self.assertEqual({call.args for call in down.drop_column.call_args_list},
                         {("wallet_transfers","next_check_at"),("wallet_transfers","person_told_at")})
    def virtual_wallets_migration(self, pending=0):
        import importlib.util
        spec=importlib.util.spec_from_file_location("virtual_wallets_migration",
                                                    "alembic/versions/f4a100000019_virtual_wallets.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        fake.get_bind.return_value.execute.return_value.scalar.return_value=pending  # transfers still pending
        with patch.object(module,"op",fake):module.upgrade()
        return fake
    def test_virtual_wallets_migration_leaves_what_the_model_declares(self):
        # f4a100000019: wallets are FumiSync's own, a name, an address and a balance (owner, 2026-12-10).
        from sqlalchemy.dialects import postgresql
        from app.models.entities import Base, Wallet, WalletTransfer
        fake=self.virtual_wallets_migration()
        dialect=postgresql.dialect()
        added=[call.args for call in fake.add_column.call_args_list]
        self.assertEqual([(table,column.name) for table,column in added],[("wallets","name"),("wallets","address")])
        for table,column in added:
            model=Wallet.__table__.c[column.name]
            self.assertEqual(column.type.compile(dialect),model.type.compile(dialect),column.name)
            fake.alter_column.assert_any_call("wallets",column.name,nullable=False)  # once every wallet has one
            self.assertFalse(model.nullable)
        # The address is unique; the name is not (owner, 2026-12-10).
        [index]=[call for call in fake.create_index.call_args_list]
        self.assertEqual((index.args,index.kwargs),(("uq_wallet_address","wallets",["address"]),{"unique":True}))
        [model_index]=[i for i in Wallet.__table__.indexes if i.name=="uq_wallet_address"]
        self.assertTrue(model_index.unique)
        self.assertEqual([i.name for i in Wallet.__table__.indexes if "name" in {c.name for c in i.columns}],[])
        fake.alter_column.assert_any_call("wallets","status",server_default="ACTIVE")
        self.assertEqual(Wallet.__table__.c["status"].server_default.arg,"ACTIVE")
        dropped={call.args for call in fake.drop_column.call_args_list}
        self.assertEqual({column for table,column in dropped if table=="wallets"},
                         {"external_wallet_username","external_wallet_password_encrypted","external_wallet_address",
                          "last_balance_sync_at","kyc_verified","failure_reason","external_wallet_id"})
        self.assertEqual({column for table,column in dropped if table=="wallet_transfers"},
                         {"next_check_at","person_told_at","external_transaction_id","failure_reason"})
        for table,column in dropped:
            self.assertNotIn(column,{"wallets":Wallet,"wallet_transfers":WalletTransfer}[table].__table__.c,column)
        fake.drop_table.assert_called_once_with("wallet_creation_requests")
        self.assertNotIn("wallet_creation_requests",Base.metadata.tables)
        executed=" ".join(str(call.args[0]) for call in fake.execute.call_args_list)
        for words in ("wallet_creation_request_status_enum","DELETE FROM external_operations",
                      "DELETE FROM outbound_emails","status = 'ACTIVE' WHERE status IN ('PENDING', 'FAILED')"):
            self.assertIn(words,executed)
    def test_virtual_wallets_migration_gives_addresses_the_app_accepts(self):
        # The migration keeps its own copy of the address maker (a migration never imports the app,
        # which changes after it): the copy's addresses must read as the app's.
        import importlib.util
        from app.domain.wallet_address import normalize_address
        spec=importlib.util.spec_from_file_location("virtual_wallets_migration",
                                                    "alembic/versions/f4a100000019_virtual_wallets.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        made={module.new_address() for _ in range(500)}
        self.assertEqual(len(made),500)
        for address in made:
            self.assertEqual(normalize_address(address),address)
    def test_virtual_wallets_migration_refuses_while_a_transfer_is_pending_at_toroforge(self):
        with self.assertRaisesRegex(RuntimeError,"2 transfer\\(s\\) are still pending at ToroForge"):
            self.virtual_wallets_migration(pending=2)
    def test_dashboard_migration_adds_what_the_model_declares(self):
        # f4a100000020: who booked each visit, when, how often it moved, first visits (owner, 2026-12-15).
        import importlib.util
        from sqlalchemy.dialects import postgresql
        from app.models.entities import Appointments
        spec=importlib.util.spec_from_file_location("dashboard_migration","alembic/versions/f4a100000020_dashboard.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        dialect=postgresql.dialect()
        def described(column):
            default=column.server_default.arg if column.server_default is not None else None
            return (column.type.compile(dialect),column.nullable,str(default) if default is not None else None)
        added={call.args[1].name:call.args[1] for call in fake.add_column.call_args_list}
        self.assertEqual({call.args[0] for call in fake.add_column.call_args_list},{"appointments"})
        self.assertEqual(set(added),{"booked_by","booked_at","times_moved","new_patient"})
        model=Appointments.__table__
        for name,column in added.items():
            self.assertEqual(described(column),described(model.c[name]),name)
        made={call.args[0]:tuple(call.args[2]) for call in fake.create_index.call_args_list}
        self.assertEqual(made,{i.name:tuple(c.name for c in i.columns) for i in model.indexes if i.name in made})
        self.assertEqual(set(made),{"ix_appointments_clinic_date","ix_appointments_clinic_booked_at"})
        # Saved rows learn who booked them from their first sync; the first load's rows stay unknown.
        [backfill]=[str(call.args[0]) for call in fake.execute.call_args_list]
        for words in ("lower(logs.direction::text)","WHEN 'crm_to_od' THEN 'crm' ELSE 'practice'",
                      "events.first_load","appointments.booked_by IS NULL"):
            self.assertIn(words,backfill)
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        self.assertEqual({call.args[0] for call in down.drop_index.call_args_list},set(made))
        self.assertEqual({call.args for call in down.drop_column.call_args_list},
                         {("appointments",name) for name in added})
    def test_installed_systems_migration_adds_what_the_model_declares(self):
        # f4a100000022: Dentrix, Eaglesoft and Dentrix Enterprise through a program on the clinic's
        # server (owner, 2026-12-16): dental ids as BIGINT, each calendar's dentist, each install,
        # and each booking or change sent to them until it is written (Pending, then Synced).
        import importlib.util
        import sqlalchemy as sa
        from sqlalchemy.dialects import postgresql
        from app.models.entities import AppointmentSyncLog, ClinicIntegrations, PracticeInstall, PracticeWrite
        spec=importlib.util.spec_from_file_location("installed_migration","alembic/versions/f4a100000022_installed_dental_systems.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        dialect=postgresql.dialect()
        def described(column):
            return (column.type.compile(dialect),column.nullable,
                    str(column.server_default.arg) if column.server_default is not None else None,
                    bool(column.foreign_keys))
        checks=lambda t:{c.name:str(c.sqltext) for c in t.constraints if isinstance(c,sa.CheckConstraint)}
        uniques=lambda t:{tuple(col.name for col in c.columns) for c in t.constraints if isinstance(c,sa.UniqueConstraint)}
        created={call.args[0]:sa.Table(call.args[0],sa.MetaData(),*call.args[1:]) for call in fake.create_table.call_args_list}
        self.assertEqual(set(created),{"practice_installs","practice_writes"})
        later={"answered_at","older_unanswered","turn_at","doubt_until"}  # added by f4a100000023 and f4a100000025
        for model in (PracticeInstall.__table__,PracticeWrite.__table__):
            table=created[model.name]
            self.assertEqual({c.name:described(c) for c in table.columns},
                             {c.name:described(c) for c in model.columns if c.name not in later})
            expected=checks(model)
            if model.name=="practice_writes":  # f4a100000025 adds 'check' (its own test checks it)
                expected["ck_practice_write_state"]="state IN ('pending', 'resend', 'written', 'failed')"
            self.assertEqual(checks(table),expected)
            self.assertEqual(uniques(table),uniques(model))
        self.assertEqual(uniques(created["practice_installs"]),{("clinic_id",),("subdomain","location_id")})  # one install per clinic, one clinic per location
        indexes={c.args[0]:(c.args[1],tuple(c.args[2]),c.kwargs.get("unique",False)) for c in fake.create_index.call_args_list}
        declared={i.name:(i.table.name,tuple(col.name for col in i.columns),bool(i.unique))
                  for model in (PracticeInstall.__table__,PracticeWrite.__table__) for i in model.indexes}
        self.assertEqual(indexes,declared)
        [open_writes]=[c for c in fake.create_index.call_args_list if c.args[0]=="ix_practice_writes_open"]
        [model_open]=[i for i in PracticeWrite.__table__.indexes if i.name=="ix_practice_writes_open"]
        self.assertEqual(str(open_writes.kwargs["postgresql_where"]),str(model_open.dialect_options["postgresql"]["where"]))  # only the open writes
        added={(c.args[0],c.args[1].name):described(c.args[1]) for c in fake.add_column.call_args_list}
        self.assertEqual(added,{("clinic_integrations","dentists"):described(ClinicIntegrations.__table__.c.dentists),
                                ("appointment_sync_logs","write_state"):described(AppointmentSyncLog.__table__.c.write_state)})
        widened={(c.args[0],c.args[1]):c.kwargs["type_"].compile(dialect) for c in fake.alter_column.call_args_list}
        self.assertEqual(widened,{("appointments","AptNum"):"BIGINT",("patients","pat_num"):"BIGINT",
                                  ("appointment_sync_logs","apt_num"):"BIGINT"})
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        self.assertEqual([c.args[0] for c in down.drop_table.call_args_list],["practice_writes","practice_installs"])
        self.assertEqual({c.args for c in down.drop_column.call_args_list},
                         {("clinic_integrations","dentists"),("appointment_sync_logs","write_state")})
        self.assertEqual({c.args[0] for c in down.drop_index.call_args_list},set(declared))
    def test_early_word_migration_adds_what_the_model_declares(self):
        # f4a100000023: the system's word on a write that came before FumiSync saved it, kept for
        # it; and how many rows a first load could not read (review, 2026-12-16).
        import importlib.util
        import sqlalchemy as sa
        from sqlalchemy.dialects import postgresql
        from app.models.entities import ClinicFirstLoad, PracticeWrite, PracticeWriteAnswer
        spec=importlib.util.spec_from_file_location("early_words","alembic/versions/f4a100000023_practice_write_answers.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        dialect=postgresql.dialect();model=PracticeWriteAnswer.__table__
        def described(column):
            return (column.type.compile(dialect),column.nullable,
                    str(column.server_default.arg) if column.server_default is not None else None,
                    bool(column.foreign_keys))
        [call]=fake.create_table.call_args_list
        table=sa.Table(call.args[0],sa.MetaData(),*call.args[1:])
        self.assertEqual(table.name,model.name)
        self.assertEqual({c.name:described(c) for c in table.columns},{c.name:described(c) for c in model.columns})
        checks=lambda t:{c.name:str(c.sqltext) for c in t.constraints if isinstance(c,sa.CheckConstraint)}
        self.assertEqual(checks(table),checks(model))
        indexes={c.args[0]:(c.args[1],tuple(c.args[2]),c.kwargs.get("unique",False)) for c in fake.create_index.call_args_list}
        self.assertEqual(indexes,{i.name:(model.name,tuple(col.name for col in i.columns),bool(i.unique)) for i in model.indexes})
        added={(c.args[0],c.args[1].name):described(c.args[1]) for c in fake.add_column.call_args_list}
        self.assertEqual(added,{("clinic_first_loads","unreadable"):described(ClinicFirstLoad.__table__.c.unreadable),
                                ("practice_writes","answered_at"):described(PracticeWrite.__table__.c.answered_at)})
        self.assertFalse(fake.alter_column.called)  # nothing else changes
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        self.assertEqual([c.args[0] for c in down.drop_table.call_args_list],["practice_write_answers"])
        self.assertEqual([c.args for c in down.drop_column.call_args_list],
                         [("clinic_first_loads","unreadable"),("practice_writes","answered_at")])
    def test_quarantine_migration_adds_what_the_model_declares(self):
        # f4a100000024: rows a dental system sent that FumiSync could not read, held for our team
        # (owner, 2026-12-16). Its own migration: nothing else changes.
        import importlib.util
        import sqlalchemy as sa
        from sqlalchemy.dialects import postgresql
        from app.models.entities import QuarantinedRow
        spec=importlib.util.spec_from_file_location("quarantine_migration","alembic/versions/f4a100000024_quarantined_rows.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        self.assertEqual((module.revision,module.down_revision),("f4a100000024","f4a100000023"))
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        dialect=postgresql.dialect();model=QuarantinedRow.__table__
        def described(column):
            return (column.type.compile(dialect),column.nullable,
                    str(column.server_default.arg) if column.server_default is not None else None,
                    tuple(sorted((fk.target_fullname,fk.ondelete) for fk in column.foreign_keys)))
        [call]=fake.create_table.call_args_list
        table=sa.Table(call.args[0],sa.MetaData(),*call.args[1:])
        self.assertEqual(table.name,model.name)
        self.assertEqual({c.name:described(c) for c in table.columns},{c.name:described(c) for c in model.columns})
        checks=lambda t:{c.name:str(c.sqltext) for c in t.constraints if isinstance(c,sa.CheckConstraint)}
        self.assertEqual(checks(table),checks(model))
        where=lambda condition:str(condition) if condition is not None else None
        indexes={c.args[0]:(c.args[1],tuple(c.args[2]),c.kwargs.get("unique",False),where(c.kwargs.get("postgresql_where")))
                 for c in fake.create_index.call_args_list}
        self.assertEqual(indexes,{i.name:(model.name,tuple(col.name for col in i.columns),bool(i.unique),
                                          where(i.dialect_options["postgresql"].get("where"))) for i in model.indexes})
        self.assertEqual(indexes["uq_quarantined_rows_open_fingerprint"][3],"state IN ('held', 'replaying')")
        self.assertFalse(fake.add_column.called or fake.alter_column.called)  # nothing else changes
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        self.assertEqual([c.args[0] for c in down.drop_table.call_args_list],["quarantined_rows"])
        self.assertEqual({c.args[0] for c in down.drop_index.call_args_list},{i.name for i in model.indexes})
    def test_clinic_insurers_migration_adds_what_the_model_declares(self):
        # f4a100000026: each clinic's insurers, matched once to the clearinghouse's (eligibility step 2,
        # owner 2026-12-17). Its own migration: one new table, nothing else changes.
        import importlib.util
        import sqlalchemy as sa
        from sqlalchemy.dialects import postgresql
        from app.models.entities import ClinicInsurer
        spec=importlib.util.spec_from_file_location("clinic_insurers_migration","alembic/versions/f4a100000026_clinic_insurers.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        self.assertEqual((module.revision,module.down_revision),("f4a100000026","f4a100000025"))
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        dialect=postgresql.dialect();model=ClinicInsurer.__table__
        def described(column):
            return (column.type.compile(dialect),column.nullable,
                    str(column.server_default.arg) if column.server_default is not None else None,
                    tuple(sorted((fk.target_fullname,fk.ondelete) for fk in column.foreign_keys)))
        [call]=fake.create_table.call_args_list
        table=sa.Table(call.args[0],sa.MetaData(),*call.args[1:])
        self.assertEqual(table.name,model.name)
        self.assertEqual({c.name:described(c) for c in table.columns},{c.name:described(c) for c in model.columns})
        checks=lambda t:{c.name:str(c.sqltext) for c in t.constraints if isinstance(c,sa.CheckConstraint)}
        self.assertEqual(checks(table),checks(model))
        self.assertEqual(set(checks(model)),{"ck_clinic_insurer_state","ck_clinic_insurer_matched"})
        # One row per clinic and carrier: two workers placing the same carrier keep one.
        uniques=lambda t:{c.name:tuple(col.name for col in c.columns) for c in t.constraints
                          if isinstance(c,sa.UniqueConstraint)}
        self.assertEqual(uniques(table),uniques(model))
        self.assertEqual(uniques(model),{"uq_clinic_insurer_carrier":("clinic_id","carrier_ref")})
        indexes={c.args[0]:(c.args[1],tuple(c.args[2]),c.kwargs.get("unique",False)) for c in fake.create_index.call_args_list}
        self.assertEqual(indexes,{i.name:(model.name,tuple(col.name for col in i.columns),bool(i.unique)) for i in model.indexes})
        self.assertFalse(fake.add_column.called or fake.alter_column.called)  # nothing else changes
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        self.assertEqual([c.args[0] for c in down.drop_table.call_args_list],["clinic_insurers"])
        self.assertEqual({c.args[0] for c in down.drop_index.call_args_list},{i.name for i in model.indexes})
    def test_eligibility_checks_migration_adds_what_the_models_declare(self):
        # f4a100000027: each clinic's eligibility switch, and one row per check (eligibility step 3,
        # owner 2026-12-15 and 2026-12-17). Its own migration: two new tables, nothing else changes.
        import importlib.util
        import sqlalchemy as sa
        from sqlalchemy.dialects import postgresql
        from app.models.entities import ClinicEligibility, EligibilityCheck
        spec=importlib.util.spec_from_file_location("eligibility_checks_migration","alembic/versions/f4a100000027_eligibility_checks.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        self.assertEqual((module.revision,module.down_revision),("f4a100000027","f4a100000026"))
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        dialect=postgresql.dialect()
        models={model.__table__.name:model.__table__ for model in (ClinicEligibility,EligibilityCheck)}
        def described(column):
            return (column.type.compile(dialect),column.nullable,
                    str(column.server_default.arg) if column.server_default is not None else None,
                    tuple(sorted((fk.target_fullname,fk.ondelete) for fk in column.foreign_keys)))
        metadata=sa.MetaData()
        tables={call.args[0]:sa.Table(call.args[0],metadata,*call.args[1:]) for call in fake.create_table.call_args_list}
        self.assertEqual(list(tables),["clinic_eligibility","eligibility_checks"])
        checks=lambda t:{c.name:str(c.sqltext) for c in t.constraints if isinstance(c,sa.CheckConstraint)}
        uniques=lambda t:{c.name:tuple(col.name for col in c.columns) for c in t.constraints
                          if isinstance(c,sa.UniqueConstraint)}
        # The settings page's (f4a100000028), and the day owed to the dental system (f4a100000029).
        later={"write_back","bell","morning_email","emailed_on","coverage_ref","write_due_at","write_tries","written_at"}
        later_rules={"ck_eligibility_check_write_back","ck_eligibility_check_write_owed","ix_eligibility_checks_write_due"}
        for name,model in models.items():
            self.assertEqual({c.name:described(c) for c in tables[name].columns},
                             {c.name:described(c) for c in model.columns if c.name not in later})
            self.assertEqual(checks(tables[name]),{n:rule for n,rule in checks(model).items() if n not in later_rules})
            self.assertEqual(uniques(tables[name]),uniques(model))
        # One row per clinic; on only with the NPI every question is asked under.
        self.assertEqual(uniques(models["clinic_eligibility"]),{"uq_clinic_eligibility_clinic":("clinic_id",)})
        self.assertEqual(set(checks(models["clinic_eligibility"])),{"ck_clinic_eligibility_npi","ck_clinic_eligibility_hour"})
        self.assertEqual(set(checks(models["eligibility_checks"]))-later_rules,
                         {"ck_eligibility_check_kind","ck_eligibility_check_state","ck_eligibility_check_outcome",
                          "ck_eligibility_check_due","ck_eligibility_check_done"})
        where=lambda condition:str(condition) if condition is not None else None
        indexes={c.args[0]:(c.args[1],tuple(c.args[2]),c.kwargs.get("unique",False),where(c.kwargs.get("postgresql_where")))
                 for c in fake.create_index.call_args_list}
        self.assertEqual(indexes,{i.name:(model.name,tuple(col.name for col in i.columns),bool(i.unique),
                                          where(i.dialect_options["postgresql"].get("where")))
                                  for model in models.values() for i in model.indexes if i.name not in later_rules})
        # One check waits per visit, and FumiSync's own check of a visit is one per day it is on
        # and patient it is for (a visit given to another patient owes that one a check too).
        self.assertEqual(indexes["uq_eligibility_checks_waiting"],("eligibility_checks",("appointment_id",),True,"state = 'due'"))
        self.assertEqual(indexes["uq_eligibility_checks_own"],
                         ("eligibility_checks",("appointment_id","visit_on","patient_id","own_turn"),True,
                          "asked_by IS NULL AND state <> 'dropped'"))
        # A check keeps who it was about when the patient's row goes: the history still lists it.
        [about]=[fk for fk in tables["eligibility_checks"].foreign_keys if fk.parent.name=="patient_id"]
        self.assertEqual((about.target_fullname,about.ondelete,tables["eligibility_checks"].c.patient_id.nullable),
                         ("patients.id","SET NULL",True))
        self.assertFalse(fake.add_column.called or fake.alter_column.called)  # nothing else changes
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        # The checks go first: they point at nothing the other table holds, but the order is the reverse of the upgrade's.
        self.assertEqual([c.args[0] for c in down.drop_table.call_args_list],["eligibility_checks","clinic_eligibility"])
        self.assertEqual({c.args[0] for c in down.drop_index.call_args_list},
                         {i.name for model in models.values() for i in model.indexes if i.name not in later_rules})
    def test_eligibility_write_back_migration_adds_what_the_models_declare(self):
        # f4a100000029: the day a coverage was verified, owed to the clinic's dental system
        # (eligibility step 6, the owner's approved settings design of 2026-12-15).
        import importlib.util
        from sqlalchemy.dialects import postgresql
        from app.models.entities import EligibilityCheck
        spec=importlib.util.spec_from_file_location("eligibility_write_back_migration","alembic/versions/f4a100000029_eligibility_write_back.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        self.assertEqual((module.revision,module.down_revision),("f4a100000029","f4a100000028"))
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        dialect=postgresql.dialect()
        check=EligibilityCheck.__table__
        def described(column):
            return (column.type.compile(dialect),column.nullable,
                    str(column.server_default.arg) if column.server_default is not None else None)
        added={(c.args[0],c.args[1].name):described(c.args[1]) for c in fake.add_column.call_args_list}
        names=("coverage_ref","write_back","write_due_at","write_tries","written_at")
        self.assertEqual(added,{("eligibility_checks",name):described(check.c[name]) for name in names})
        # Every check there is owes nothing: empty, and no try counted.
        self.assertEqual([added[("eligibility_checks",name)] for name in names],
                         [("BIGINT",True,None),("VARCHAR(12)",True,None),("TIMESTAMP WITH TIME ZONE",True,None),
                          ("INTEGER",False,"0"),("TIMESTAMP WITH TIME ZONE",True,None)])
        rules={c.name:str(c.sqltext) for c in check.constraints if getattr(c,"sqltext",None) is not None}
        self.assertEqual({c.args[0]:(c.args[1],c.args[2]) for c in fake.create_check_constraint.call_args_list},
                         {name:("eligibility_checks",rules[name])
                          for name in ("ck_eligibility_check_write_back","ck_eligibility_check_write_owed")})
        # An owed day always says when it is written next, and to which plan.
        self.assertEqual(rules["ck_eligibility_check_write_owed"],
                         "write_back IS NULL OR write_back <> 'owed' OR (write_due_at IS NOT NULL AND coverage_ref IS NOT NULL)")
        where=lambda condition:str(condition) if condition is not None else None
        due=next(i for i in check.indexes if i.name=="ix_eligibility_checks_write_due")
        self.assertEqual([(c.args[0],c.args[1],tuple(c.args[2]),c.kwargs.get("unique",False),where(c.kwargs.get("postgresql_where")))
                          for c in fake.create_index.call_args_list],
                         [(due.name,"eligibility_checks",("write_due_at",),False,"write_back = 'owed'")])
        self.assertEqual(where(due.dialect_options["postgresql"].get("where")),"write_back = 'owed'")
        self.assertFalse(fake.create_table.called or fake.alter_column.called or fake.drop_column.called)  # nothing else changes
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        self.assertEqual([c.args for c in down.drop_column.call_args_list],
                         [("eligibility_checks",name) for name in reversed(names)])
        self.assertEqual([c.args[0] for c in down.drop_constraint.call_args_list],
                         ["ck_eligibility_check_write_owed","ck_eligibility_check_write_back"])
        self.assertEqual([c.args[0] for c in down.drop_index.call_args_list],["ix_eligibility_checks_write_due"])
    def test_eligibility_settings_migration_adds_what_the_models_declare(self):
        # f4a100000028: the settings page's switches, the admin's permission, and what a bell notice
        # is about (eligibility step 4, the owner's approved settings design of 2026-12-15).
        import importlib.util
        import sqlalchemy as sa
        from sqlalchemy.dialects import postgresql
        from app.models.entities import ClinicEligibility, EligibilityPermission, UserNotification
        spec=importlib.util.spec_from_file_location("eligibility_settings_migration","alembic/versions/f4a100000028_eligibility_settings.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        self.assertEqual((module.revision,module.down_revision),("f4a100000028","f4a100000027"))
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        dialect=postgresql.dialect()
        settings=ClinicEligibility.__table__;permission=EligibilityPermission.__table__;notice=UserNotification.__table__
        def described(column):
            return (column.type.compile(dialect),column.nullable,
                    str(column.server_default.arg) if column.server_default is not None else None,
                    tuple(sorted((fk.target_fullname,fk.ondelete) for fk in column.foreign_keys)))
        added={(c.args[0],c.args[1].name):described(c.args[1]) for c in fake.add_column.call_args_list}
        self.assertEqual(added,{("clinic_eligibility","write_back"):described(settings.c.write_back),
                                ("clinic_eligibility","bell"):described(settings.c.bell),
                                ("clinic_eligibility","morning_email"):described(settings.c.morning_email),
                                ("clinic_eligibility","emailed_on"):described(settings.c.emailed_on),
                                ("user_notifications","subject_key"):described(notice.c.subject_key)})
        # A clinic that is on already keeps the bell and the write-back, and gets no email it did not ask for.
        self.assertEqual([added[("clinic_eligibility",name)][:3] for name in ("write_back","bell","morning_email")],
                         [("BOOLEAN",False,"true"),("BOOLEAN",False,"true"),("BOOLEAN",False,"false")])
        self.assertEqual(added[("user_notifications","subject_key")][:3],("VARCHAR(64)",True,None))  # empty for every notice so far
        [call]=fake.create_table.call_args_list
        table=sa.Table(call.args[0],sa.MetaData(),*call.args[1:])
        self.assertEqual(table.name,"eligibility_permissions")
        self.assertEqual({c.name:described(c) for c in table.columns},{c.name:described(c) for c in permission.columns})
        checks=lambda t:{c.name:str(c.sqltext) for c in t.constraints if isinstance(c,sa.CheckConstraint)}
        uniques=lambda t:{c.name:tuple(col.name for col in c.columns) for c in t.constraints
                          if isinstance(c,sa.UniqueConstraint)}
        self.assertEqual(checks(table),checks(permission))
        self.assertEqual(uniques(table),uniques(permission))
        # One permission per clinic, number and version of the terms: switching off and on asks nothing new.
        self.assertEqual(uniques(permission),{"uq_eligibility_permission":("clinic_id","npi","terms_version")})
        # The proof outlives a removed person or clinic: its ids point at nothing.
        self.assertFalse(any(column.foreign_keys for column in permission.columns))
        where=lambda condition:str(condition) if condition is not None else None
        indexes={c.args[0]:(c.args[1],tuple(c.args[2]),c.kwargs.get("unique",False),where(c.kwargs.get("postgresql_where")))
                 for c in fake.create_index.call_args_list}
        subject=next(i for i in notice.indexes if i.name=="ix_user_notifications_subject")
        self.assertEqual(indexes,{"ix_eligibility_permissions_id":("eligibility_permissions",("id",),True,None),
                                  subject.name:("user_notifications",tuple(c.name for c in subject.columns),False,
                                                where(subject.dialect_options["postgresql"].get("where")))})
        self.assertEqual(indexes[subject.name][1:],(("clinic_id","kind","subject_key"),False,"subject_key IS NOT NULL"))
        # Rows are final in the database too: a trigger refuses any change or deletion.
        function,trigger=[c.args[0] for c in fake.execute.call_args_list]
        self.assertIn("RAISE EXCEPTION 'eligibility_permissions rows are final",function)
        self.assertIn("BEFORE UPDATE OR DELETE ON eligibility_permissions",trigger)
        self.assertFalse(fake.alter_column.called or fake.drop_column.called)  # nothing else changes
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        self.assertEqual([c.args[0] for c in down.drop_table.call_args_list],["eligibility_permissions"])
        self.assertEqual([c.args for c in down.drop_column.call_args_list],
                         [("user_notifications","subject_key"),("clinic_eligibility","emailed_on"),
                          ("clinic_eligibility","morning_email"),("clinic_eligibility","bell"),
                          ("clinic_eligibility","write_back")])
        self.assertEqual([c.args[0] for c in down.execute.call_args_list],
                         ["DROP TRIGGER IF EXISTS eligibility_permissions_are_final ON eligibility_permissions",
                          "DROP FUNCTION IF EXISTS eligibility_permissions_are_final()"])
        self.assertEqual({c.args[0] for c in down.drop_index.call_args_list},
                         {"ix_user_notifications_subject","ix_eligibility_permissions_id"})
    def test_write_turns_migration_adds_what_the_model_declares(self):
        # f4a100000025: older writes whose word may still come (and until when, once sent again), a
        # write's last turn at being sent again, and when a stuck action or a top-up is asked about
        # again (review, 2026-12-16). Three columns on practice_writes, two on external_operations,
        # two on payment_transactions; nothing else changes.
        import importlib.util
        from sqlalchemy.dialects import postgresql
        from app.models.entities import ExternalOperation, PaymentTransaction, PracticeWrite
        spec=importlib.util.spec_from_file_location("write_turns","alembic/versions/f4a100000025_practice_write_turns.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        self.assertEqual((module.revision,module.down_revision),("f4a100000025","f4a100000024"))
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        dialect=postgresql.dialect();model=PracticeWrite.__table__;stuck=ExternalOperation.__table__
        payments=PaymentTransaction.__table__
        def described(column):
            return (column.type.compile(dialect),column.nullable,
                    str(column.server_default.arg) if column.server_default is not None else None,
                    bool(column.foreign_keys))
        added={(c.args[0],c.args[1].name):described(c.args[1]) for c in fake.add_column.call_args_list}
        self.assertEqual(added,{("practice_writes","older_unanswered"):described(model.c.older_unanswered),
                                ("practice_writes","turn_at"):described(model.c.turn_at),
                                ("practice_writes","doubt_until"):described(model.c.doubt_until),
                                ("external_operations","checked_at"):described(stuck.c.checked_at),
                                ("external_operations","next_check_at"):described(stuck.c.next_check_at),
                                ("payment_transactions","checked_at"):described(payments.c.checked_at),
                                ("payment_transactions","next_check_at"):described(payments.c.next_check_at)})
        self.assertEqual(described(model.c.older_unanswered),("INTEGER",False,"0",False))  # saved writes: 0
        import sqlalchemy as sa
        [state]=[c for c in model.constraints if isinstance(c,sa.CheckConstraint) and c.name=="ck_practice_write_state"]
        fake.drop_constraint.assert_called_once_with("ck_practice_write_state","practice_writes",type_="check")
        fake.create_check_constraint.assert_called_once_with("ck_practice_write_state","practice_writes",
                                                             str(state.sqltext))
        self.assertIn("'check'",str(state.sqltext))
        self.assertIn("'review'",str(state.sqltext))
        self.assertFalse(fake.create_table.called or fake.create_index.called or fake.alter_column.called)
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        self.assertEqual(down.execute.call_args.args,("UPDATE practice_writes SET state = 'pending' WHERE state IN ('check', 'review')",))
        down.create_check_constraint.assert_called_once_with("ck_practice_write_state","practice_writes",
                                                             "state IN ('pending', 'resend', 'written', 'failed')")
        self.assertEqual([c.args for c in down.drop_column.call_args_list],
                         [("payment_transactions","next_check_at"),("payment_transactions","checked_at"),
                          ("practice_writes","doubt_until"),
                          ("external_operations","next_check_at"),("external_operations","checked_at"),
                          ("practice_writes","turn_at"),("practice_writes","older_unanswered")])
    def test_agreements_migration_adds_what_the_model_declares(self):
        # f4a100000021: who accepted which version of FumiSync's agreements (owner, 2026-12-15).
        import importlib.util
        import sqlalchemy as sa
        from sqlalchemy.dialects import postgresql
        from app.models.entities import AgreementAcceptance
        spec=importlib.util.spec_from_file_location("agreements_migration","alembic/versions/f4a100000021_agreements.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        dialect=postgresql.dialect()
        def described(column):
            return (column.type.compile(dialect),column.nullable,
                    str(column.server_default.arg) if column.server_default is not None else None,
                    bool(column.foreign_keys))
        [call]=fake.create_table.call_args_list
        table=sa.Table(call.args[0],sa.MetaData(),*call.args[1:])
        model=AgreementAcceptance.__table__
        self.assertEqual(table.name,model.name)
        self.assertEqual({c.name:described(c) for c in table.columns},{c.name:described(c) for c in model.columns})
        self.assertFalse(any(c.foreign_keys for c in table.columns))  # the proof outlives a removed person
        checks=lambda t:{c.name:str(c.sqltext) for c in t.constraints if isinstance(c,sa.CheckConstraint)}
        self.assertEqual(checks(table),checks(model))
        made={call.args[0]:(tuple(call.args[2]),call.kwargs.get("unique",False),
                            str(call.kwargs["postgresql_where"]) if "postgresql_where" in call.kwargs else None)
              for call in fake.create_index.call_args_list}
        declared={i.name:(tuple(c.name for c in i.columns),bool(i.unique),
                          str(i.dialect_options["postgresql"]["where"]) if i.dialect_options["postgresql"]["where"] is not None else None)
                  for i in model.indexes}
        self.assertEqual(made,declared)
        # Rows are final in the database too, as audit_logs.
        executed=" ".join(str(call.args[0]) for call in fake.execute.call_args_list)
        for words in ("RAISE EXCEPTION","BEFORE UPDATE OR DELETE ON agreement_acceptances"):
            self.assertIn(words,executed)
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        self.assertEqual({call.args[0] for call in down.drop_index.call_args_list},set(made))
        self.assertEqual([call.args[0] for call in down.drop_table.call_args_list],["agreement_acceptances"])
    def test_first_load_migration_adds_what_the_model_declares(self):
        # f4a100000013: each clinic's start (services.first_load), and the first load's mark on line events.
        import importlib.util
        import sqlalchemy as sa
        from sqlalchemy.dialects import postgresql
        from app.models.entities import ClinicFirstLoad, InboundEvent
        spec=importlib.util.spec_from_file_location("first_load_migration","alembic/versions/f4a100000013_first_load.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        dialect=postgresql.dialect()
        def described(column):
            return (column.type.compile(dialect),column.nullable,
                    str(column.server_default.arg) if column.server_default is not None else None,
                    {(fk.target_fullname,fk.ondelete) for fk in column.foreign_keys})
        [call]=fake.create_table.call_args_list
        table=sa.Table(call.args[0],sa.MetaData(),*call.args[1:])
        model=ClinicFirstLoad.__table__
        self.assertEqual(table.name,model.name)
        later={"id","unreadable"}  # unreadable: added by f4a100000023
        self.assertEqual({c.name:described(c) for c in table.columns if c.name not in later},
                         {c.name:described(c) for c in model.columns if c.name not in later})
        self.assertEqual({tuple(c.name for c in u.columns) for u in table.constraints if isinstance(u,sa.UniqueConstraint)},
                         {tuple(c.name for c in u.columns) for u in model.constraints if isinstance(u,sa.UniqueConstraint)}
                         |{(c.name,) for c in model.columns if c.unique and c.name!="id"})  # id: its own unique index
        self.assertEqual(fake.create_index.call_args.args,("ix_clinic_first_loads_id","clinic_first_loads",["id"]))
        [added]=fake.add_column.call_args_list
        self.assertEqual(added.args[0],"inbound_events")
        self.assertEqual(described(added.args[1]),described(InboundEvent.__table__.c.first_load))
        with patch.object(module,"op",MagicMock()) as down:module.downgrade()
        down.drop_table.assert_called_once_with("clinic_first_loads")
        down.drop_column.assert_called_once_with("inbound_events","first_load")
    def test_notice_migration_adds_what_the_model_declares(self):
        import importlib.util
        import sqlalchemy as sa
        from sqlalchemy.dialects import postgresql
        from app.models.entities import UserNotification
        spec=importlib.util.spec_from_file_location("notice_migration","alembic/versions/f4a100000012_clinic_notices.py")
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        fake=MagicMock()
        with patch.object(module,"op",fake):module.upgrade()
        model=UserNotification.__table__;dialect=postgresql.dialect()
        added={call.args[1].name:call.args[1] for call in fake.add_column.call_args_list}
        self.assertTrue(all(call.args[0]=="user_notifications" for call in fake.add_column.call_args_list))
        self.assertEqual(set(added),{"kind","clinic_id","dso_id","message"})
        for name,column in added.items():
            self.assertEqual((column.type.compile(dialect),column.nullable,str(column.server_default.arg) if column.server_default else None),
                             (model.c[name].type.compile(dialect),model.c[name].nullable,
                              str(model.c[name].server_default.arg) if model.c[name].server_default else None),name)
            self.assertEqual({(fk.target_fullname,fk.ondelete) for fk in column.foreign_keys},
                             {(fk.target_fullname,fk.ondelete) for fk in model.c[name].foreign_keys},name)
        fake.alter_column.assert_called_once()
        self.assertEqual(fake.alter_column.call_args.args,("user_notifications","alert_id"))
        self.assertIs(fake.alter_column.call_args.kwargs["nullable"],model.c.alert_id.nullable)
        indexes={call.args[0]:call.args[2] for call in fake.create_index.call_args_list}
        self.assertEqual(indexes,{i.name:[c.name for c in i.columns] for i in model.indexes
                                  if i.name in ("ix_user_notifications_clinic_id","ix_user_notifications_dso_id")})
        self.assertEqual(len(indexes),2)
        # Its rule is the one f4a100000017 replaces (a notice may now be about a DSO's wallet, with no
        # clinic); that migration's test checks the replacement against the model.
        check=next(c for c in model.constraints if isinstance(c,sa.CheckConstraint))
        later=importlib.util.spec_from_file_location("funding_receipts_migration","alembic/versions/f4a100000017_funding_receipts.py")
        receipts=importlib.util.module_from_spec(later);later.loader.exec_module(receipts)
        self.assertEqual(fake.create_check_constraint.call_args.args,(check.name,"user_notifications",receipts.ABOUT_BEFORE))
    def test_migration_declares_journal_columns_and_partial_indexes(self):
        import sqlalchemy as sa
        from app.models.entities import ExternalOperation
        module=self.migration();fake=MagicMock()
        fake.get_bind.return_value.execute.return_value.scalar_one.return_value=0
        with patch.object(module,"op",fake):module.upgrade()
        args=fake.create_table.call_args.args
        table=sa.Table(args[0],sa.MetaData(),*args[1:])
        expected=ExternalOperation.__table__
        later={"checked_at","next_check_at"}  # added by f4a100000025 (its own test checks them)
        self.assertEqual(set(table.columns.keys()),set(expected.columns.keys())-later)
        for column in table.columns:
            self.assertEqual(column.nullable,expected.c[column.name].nullable,column.name)
            self.assertEqual(type(column.type),type(expected.c[column.name].type),column.name)
        names={call.args[0] for call in fake.create_index.call_args_list}
        self.assertTrue({"uq_external_operation_active_resource","uq_wallet_dso_treasury",
                         "uq_active_dso_membership","uq_active_clinic_membership"}.issubset(names))
        fake.drop_constraint.assert_called_once_with("up_wallet_dso_type","wallets",type_="unique")
    def test_invalid_ownership_aborts_before_schema_changes(self):
        module=self.migration();fake=MagicMock()
        fake.get_bind.return_value.execute.return_value.scalar_one.return_value=1
        with patch.object(module,"op",fake),self.assertRaises(RuntimeError):module.upgrade()
        fake.drop_constraint.assert_not_called();fake.create_table.assert_not_called()
    def test_duplicate_membership_aborts_and_journal_downgrade_is_blocked(self):
        module=self.migration();fake=MagicMock()
        fake.get_bind.return_value.execute.return_value.scalar_one.side_effect=[0,1]
        with patch.object(module,"op",fake),self.assertRaises(RuntimeError):module.upgrade()
        fake.execute.assert_not_called()
        with self.assertRaises(RuntimeError):module.downgrade()
