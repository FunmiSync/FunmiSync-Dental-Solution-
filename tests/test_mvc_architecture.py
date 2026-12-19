"""Verify the risks introduced by package moves, without live service access."""
import ast
import hashlib
import importlib
import json
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from runtime_support import configure_test_environment
from tools.api_contract import ROOT, capture_contract

configure_test_environment()

MODULES = json.loads((ROOT / "docs/mvc_module_map.json").read_text())
FINGERPRINTS = json.loads((ROOT / "docs/mvc_implementation_baseline.json").read_text())
PHASE_4_CHANGES = json.loads((ROOT / "docs/phase_4_changed_modules.json").read_text())
PHASE_5_CHANGES = json.loads((ROOT / "docs/phase_5_changed_modules.json").read_text())
INTENTIONAL_CHANGES = {**PHASE_4_CHANGES, **PHASE_5_CHANGES}
LEGACY_ROOTS = {"core", "auth", "api", "infra", "billing", "caches", "workers", "sdk", "config"}
SESSION_METHODS = {"query", "add", "add_all", "commit", "flush", "rollback", "refresh", "execute", "delete", "merge"}
_guards = []


def ast_shape(node) -> str:
    """ast.dump as Python 3.13+ prints it, on every Python version.

    Older versions also print empty fields (None, [], and 3.12's type_params=[]),
    which changed every fingerprint without any code changing. Skipping empty
    fields gives the stored fingerprints on 3.11 too. Constant(value=None) keeps
    its value, as ast.dump does, so None stays distinct.
    """
    if isinstance(node, ast.AST):
        parts = []
        for name, value in ast.iter_fields(node):
            keeps_none = isinstance(node, (ast.Constant, ast.MatchSingleton)) and name == "value"
            if (value is None and not keeps_none) or (isinstance(value, list) and not value):
                continue
            parts.append(f"{name}={ast_shape(value)}")
        return f"{type(node).__name__}({', '.join(parts)})"
    if isinstance(node, list):
        return "[" + ", ".join(ast_shape(item) for item in node) + "]"
    return repr(node)


def setUpModule():
    for target in ("sqlalchemy.engine.Engine.connect", "redis.Redis.execute_command",
                   "redis.asyncio.Redis.execute_command", "httpx.AsyncClient.send"):
        guard = patch(target, side_effect=AssertionError("Live service access is forbidden in MVC tests"))
        guard.start()
        _guards.append(guard)


def tearDownModule():
    for guard in reversed(_guards):
        guard.stop()


class ImportCompatibilityTests(unittest.TestCase):
    def test_every_legacy_module_is_the_canonical_module(self):
        for old, new in MODULES.items():
            with self.subTest(old=old, new=new):
                self.assertIs(importlib.import_module(old), importlib.import_module(new))

    def test_old_patch_path_changes_the_globals_used_by_new_controller(self):
        from app.controllers.auth import login
        replacement = MagicMock(name="replacement_session")
        with patch("auth.login.start_login_session", replacement):
            self.assertIs(login.start_login_session, replacement)
            self.assertIs(login.login.__globals__["start_login_session"], replacement)

    def test_cold_import_orders_have_single_model_and_worker_identities(self):
        # Test in fresh interpreters: an already populated sys.modules can hide cycles.
        script = '''
import importlib, json, sys
from unittest.mock import patch
sys.path.insert(0, "tests")
from runtime_support import configure_test_environment
configure_test_environment()
pairs = json.loads(sys.argv[1])
with patch("sqlalchemy.engine.Engine.connect", side_effect=AssertionError("No database")):
    for first, second in pairs:
        a = importlib.import_module(first)
        b = importlib.import_module(second)
        assert a is b, (first, second)
    from sqlalchemy.orm import configure_mappers
    configure_mappers()
    from main import app
    assert len(app.openapi()["paths"]) == 91  # 38 + 3 reviewed notification routes - the wallet password rotate route + 2 audit log routes + 5 settings paths (2026-12-03; 2026-12-06 removed webhook-secret/old) + the dental system's webhook + its computer on the settings page (2026-12-08) + sign-up code and password reset (4, 2026-12-08) + a DSO's shared database: its webhook and the DSO's dental-system settings (2026-12-08) + a DSO's and a clinic's team member (2026-12-09) + a top-up's fee (2026-12-09) + switch a clinic back on, change my name, clear one notice (2026-12-09) + cancel a top-up from ToroForge's page (2026-12-10) - KYC and its status (2026-12-10: wallets are FumiSync's own) + cancel a top-up with its link's key, no login (2026-12-12) + a clinic's and a DSO's Overview (2026-12-15) + accept the agreements (2026-12-15) + an installed dental system's 5 settings paths (2026-12-16) + NexHealth's webhook (2026-12-16) + your own password, signed in: its code and the change (2026-12-16) + a clinic's Settings > Eligibility: 8 paths (2026-12-17) + its Eligibility page: 10 paths (2026-12-17) + the count of visits to fix, for the menu (2026-12-18)
'''
        pairs = [("core.models", "app.models.entities"), ("auth.login", "app.controllers.auth.login"),
                 ("workers.workers", "app.infrastructure.workers.appointments")]
        for order in (pairs, [(new, old) for old, new in reversed(pairs)]):
            result = subprocess.run([sys.executable, "-B", "-c", script, json.dumps(order)],
                                    cwd=ROOT, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_legacy_and_new_rq_job_references_resolve_without_redis(self):
        from rq.job import Job
        from rq.utils import import_attribute
        from app.infrastructure.workers.appointments import process_crm_load_job
        connection = MagicMock()
        connection.execute_command.side_effect = AssertionError("No Redis commands")
        for module in ("workers.workers", "app.infrastructure.workers.appointments"):
            path = module + ".process_crm_load_job"
            self.assertIs(import_attribute(path), process_crm_load_job)
            original = Job.create(path, args=(uuid4(), "ghl", {}, uuid4()), connection=connection)
            restored = Job(connection=connection)
            restored.data = original.data
            self.assertIs(restored.func, process_crm_load_job)
            self.assertEqual(restored.args, original.args)
        connection.execute_command.assert_not_called()


class ArchitectureBoundaryTests(unittest.TestCase):
    def test_canonical_app_never_imports_legacy_packages(self):
        for path in (ROOT / "app").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn(node.module.split(".")[0], LEGACY_ROOTS, str(path))
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name.split(".")[0], LEGACY_ROOTS, str(path))

    def test_non_controller_layers_do_not_import_controllers(self):
        for path in (ROOT / "app").rglob("*.py"):
            if "controllers" in path.parts:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(node.module.startswith("app.controllers"), str(path))

    def test_the_core_reaches_vendors_only_through_ports_and_registries(self):
        # Services, the worker and controllers speak the core's language. A vendor's own
        # folder (or its old provider path) is imported only by app/integrations itself,
        # so adding a vendor never means editing the core.
        vendor_modules = ("app.integrations.practice.opendental", "app.integrations.crm.ghl",
                          "app.integrations.eligibility.stedi", "app.integrations.npi.nppes",
                          "app.infrastructure.providers.opendental", "app.infrastructure.providers.ghl",
                          "app.infrastructure.providers.payloads")
        core = [ROOT / "app" / part for part in ("services", "controllers", "infrastructure/workers")]
        for folder in core:
            for path in folder.rglob("*.py"):
                for node in ast.walk(ast.parse(path.read_text())):
                    modules = [node.module] if isinstance(node, ast.ImportFrom) and node.module else \
                        [alias.name for alias in node.names] if isinstance(node, ast.Import) else []
                    for module in modules:
                        self.assertFalse(module.startswith(vendor_modules),
                                         f"{path.relative_to(ROOT)} imports {module}; use the port and registry")

    def test_moved_implementations_preserve_non_import_ast(self):
        # Separate source relocation from workflow edits. Later phases can deliberately
        # replace this migration-only invariant with focused behavior tests.
        class RemoveImports(ast.NodeTransformer):
            def visit_Import(self, node):
                return None

            def visit_ImportFrom(self, node):
                return None

        for new, expected in FINGERPRINTS["non_import_ast_sha256"].items():
            if new in INTENTIONAL_CHANGES:
                self.assertGreater(len(INTENTIONAL_CHANGES[new]), 20)
                continue
            with self.subTest(module=new):
                after = ast.parse((ROOT / (new.replace(".", "/") + ".py")).read_text())
                actual = hashlib.sha256(ast_shape(RemoveImports().visit(after)).encode()).hexdigest()
                self.assertEqual(expected, actual)

    def test_recorded_changes_name_real_modules(self):
        # A misspelled entry would silently switch off a fingerprint check.
        for name in INTENTIONAL_CHANGES:
            self.assertTrue((ROOT / (name.replace(".", "/") + ".py")).exists(), name)

    def test_original_offline_contract_inspection_follows_aliases(self):
        captured = capture_contract()
        # 38 + 3 reviewed notification routes - the wallet password rotate route + 2 audit log routes
        # + 6 settings routes (2026-12-03; 2026-12-06 removed DELETE webhook-secret/old)
        # + the dental system's webhook, with or without a word added to its address, and its
        # computer on the settings page (2026-12-08)
        # + /register/verify, /register/resend-code, /password/forgot, /password/reset (2026-12-08)
        # + a DSO's shared database: its webhook (with or without a word added) and GET/PUT the
        # DSO's dental-system settings (2026-12-08)
        # + PATCH and DELETE a DSO's and a clinic's team member (2026-12-09)
        # + GET a top-up's fee before it starts (2026-12-09)
        # + PATCH switch a clinic back on, PATCH my name, DELETE one notice and DELETE all (2026-12-09)
        # + POST cancel a top-up from ToroForge's checkout page (2026-12-10)
        # - POST /kyc and GET /kyc-status (2026-12-10: wallets are FumiSync's own, no KYC)
        # + POST cancel a top-up with its link's key, no login (2026-12-12)
        # + GET a clinic's and a DSO's Overview numbers (2026-12-15)
        # + POST accept the Terms of Service, Privacy Policy and a business's BAA (2026-12-15)
        # + 6 routes of a dental system installed on the clinic's server, on its settings (2026-12-16)
        # + POST /me/password/code and POST /me/password: your own password, signed in (2026-12-16)
        # + 9 routes of a clinic's Settings > Eligibility: the page, its switches, the NPI and its
        #   registry lookup, on and off, and the clinic's insurers (list, search, choose) (2026-12-17)
        # + 10 routes of a clinic's Eligibility page: the page, Check, Paying themselves, Check all, the
        #   people and insurers a Quick check searches, the two Quick checks, one read again, and
        #   every check (2026-12-17)
        # + GET the count of a clinic's visits to fix, for the menu (2026-12-18)
        self.assertEqual(len(captured["routes"]), 100)
        # 61 + 3 notification shapes - 8 vendor payloads moved to their adapters + 2 audit log shapes
        # + 10 settings shapes (all reviewed; 2026-12-06 removed webhook_secret_rotate_in and _stopped_out)
        # + practice_webhook_response + dental_changes_out, dental_computer_in, dental_computer_saved_out (2026-12-08)
        # + signup_started_out, signup_verify_request, email_request, password_reset_request, message_out
        # - userout (sign-up answers 202, no account yet) (2026-12-08)
        # + shared_practice_webhook_response, dso_dental_system_in, _out, _saved_out (2026-12-08)
        # + first_load_out, the settings page's view of the clinic's start (2026-12-09)
        # + change_team_member_role_request (2026-12-09)
        # + toroforge_funding_fee_out, a top-up's amount and FumiSync's fee (2026-12-09)
        # + dso_clinic_enabled_out, change_full_name_request, my_profile_out, notifications_cleared_out (2026-12-09)
        # + toroforge_wallet_funding_cancel_response (2026-12-10)
        # - the 4 KYC shapes (2026-12-10: wallets are FumiSync's own, no KYC)
        # + toroforge_wallet_funding_cancel_by_link_request, the cancel link's key (2026-12-12)
        # + the 13 Overview shapes: clinic_dashboard_out, dso_dashboard_out and their parts (2026-12-15)
        # + the 8 agreements shapes: agreement_in, baa_signature_in, baa_for_business_in,
        #   accept_agreements_request, agreement_ref_out, agreement_accepted_out, my_agreements_out,
        #   business_baa_out (2026-12-15)
        # + the 10 shapes of a dental system installed on the clinic's server: install_settings_out,
        #   it_contact_in/_out, install_ask_in, installed_chair_in/_out, installed_chairs_in/_out,
        #   installed_chairs_saved_out, installed_named_out (2026-12-16)
        # + my_password_code_out, my_password_change_request (2026-12-16)
        # + the 13 shapes of Settings > Eligibility: eligibility_settings_in/_out, eligibility_switch_on_in,
        #   eligibility_npi_in, eligibility_permission_out, npi_registered_out, npi_lookup_out,
        #   clinic_insurer_out, clinic_insurers_out, insurer_choice_in/_out, insurer_choices_out,
        #   insurer_chosen_out (2026-12-17)
        # + the 13 shapes of the Eligibility page: eligibility_page_out, eligibility_day_out,
        #   eligibility_result_out, eligibility_visit_out, eligibility_quick_check_in/_out,
        #   eligibility_card_person_in, eligibility_day_checked_out, eligibility_person_out,
        #   eligibility_people_out, eligibility_history_out, eligibility_history_item_out,
        #   eligibility_history_next_out (2026-12-17)
        # + eligibility_to_fix_out: the count beside the page's name in the menu (2026-12-18)
        self.assertEqual(len(captured["schemas"]), 146)
        self.assertEqual(len(captured["cookies"]), 3)


def _own_nodes(function):
    # The function's own body, excluding nested functions and classes.
    stack = list(function.body)
    while stack:
        node = stack.pop()
        yield node
        stack.extend(child for child in ast.iter_child_nodes(node)
                     if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)))


def _defines_router(path):
    return any(isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "router" for t in node.targets)
               for node in ast.parse(path.read_text()).body)


class LayerRuleTests(unittest.TestCase):
    """Controllers handle HTTP, services own rules and transactions."""

    def test_controllers_leave_database_work_to_services(self):
        for path in (ROOT / "app/controllers").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name) and node.func.value.id == "db"
                        and node.func.attr in SESSION_METHODS):
                    self.fail(f"{path.relative_to(ROOT)}:{node.lineno} calls db.{node.func.attr}(); move it into a service")

    def test_services_raise_domain_errors_not_http_errors(self):
        for path in (ROOT / "app/services").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith(("fastapi", "starlette")):
                    names = {alias.name for alias in node.names}
                    self.assertNotIn("HTTPException", names, f"{path.relative_to(ROOT)}: raise app.services.errors instead")

    def test_async_functions_actually_wait_on_something(self):
        # An `async def` that never awaits runs on the shared event loop, so its database and
        # cache calls freeze every other request. Write plain `def`: FastAPI runs those routes
        # in a thread pool, and callers no longer `await` something that cannot pause.
        allowed = {("app/controllers/errors.py", "service_error_handler"),  # builds a response, no I/O
                   # PracticeSystem's add_comm_log, awaited by the core: NexHealth has no log to write to
                   ("app/integrations/practice/nexhealth/adapter.py", "add_comm_log")}
        for path in (ROOT / "app").rglob("*.py"):
            relative = str(path.relative_to(ROOT))
            tree = ast.parse(path.read_text())
            # A port (a typing.Protocol) only declares what adapters must offer; its methods never run.
            declared = {id(item) for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
                        and any(getattr(base, "id", getattr(base, "attr", None)) == "Protocol" for base in node.bases)
                        for item in node.body}
            for node in ast.walk(tree):
                if not isinstance(node, ast.AsyncFunctionDef) or (relative, node.name) in allowed or id(node) in declared:
                    continue
                waits = any(isinstance(n, (ast.Await, ast.AsyncWith, ast.AsyncFor)) for n in _own_nodes(node))
                self.assertTrue(waits, f"{relative}:{node.lineno} {node.name} is async but never awaits; make it def")

    def test_app_code_uses_only_the_async_session(self):
        # The API and worker run on AsyncSession (asyncpg). Only alembic/ and tools/ keep a sync session.
        for path in (ROOT / "app").rglob("*.py"):
            relative = str(path.relative_to(ROOT))
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ImportFrom) and node.module == "sqlalchemy.orm":
                    self.assertNotIn("Session", {alias.name for alias in node.names}, f"{relative}: use AsyncSession")
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "query":
                    self.fail(f"{relative}:{node.lineno} uses the legacy Query API; use select() with the async session")

    def test_session_calls_are_awaited(self):
        # A missing await on commit()/execute() silently does nothing; this catches it statically.
        for path in (ROOT / "app").rglob("*.py"):
            tree = ast.parse(path.read_text())
            awaited = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Await)}
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in SESSION_METHODS - {"add", "add_all", "query"}
                        and ast.unparse(node.func.value).split(".")[-1] == "db"):
                    self.assertIn(id(node), awaited, f"{path.relative_to(ROOT)}:{node.lineno} {ast.unparse(node)} is not awaited")

    def test_controllers_import_shared_helpers_not_other_routers(self):
        for path in (ROOT / "app/controllers").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if not (isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app.controllers")):
                    continue
                base = ROOT / node.module.replace(".", "/")
                targets = [base.with_suffix(".py")] if base.with_suffix(".py").exists() else \
                          [base / f"{alias.name}.py" for alias in node.names]
                for target in targets:
                    self.assertFalse(_defines_router(target),
                                     f"{path.relative_to(ROOT)} imports router module {target.relative_to(ROOT)}")


class ServiceErrorTranslationTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_domain_error_keeps_its_status_and_detail_shape(self):
        from app.controllers.errors import service_error_handler
        from app.services import errors
        from app.services.registration import RegistrationConflict
        expected = {errors.InvalidRequest: 400, RegistrationConflict: 400, errors.AuthenticationFailed: 401,
                    errors.PermissionDenied: 403, errors.NotFound: 404, errors.Conflict: 409, errors.Gone: 410,
                    errors.TooManyRequests: 429, errors.OperationFailed: 500, errors.ServiceError: 500}
        for error_type, status_code in expected.items():
            with self.subTest(error=error_type.__name__):
                response = await service_error_handler(None, error_type("Readable message"))
                self.assertEqual(response.status_code, status_code)
                self.assertEqual(json.loads(response.body), {"detail": "Readable message"})

    def test_application_registers_the_translator(self):
        from main import app
        from app.services.errors import ServiceError
        from app.controllers.errors import service_error_handler
        self.assertIs(app.exception_handlers[ServiceError], service_error_handler)


class ModelMetadataTests(unittest.TestCase):
    def test_model_identity_and_metadata_are_shared(self):
        from app.models.entities import Base, Users
        from app.infrastructure.database import Base as DatabaseBase
        from core.models import Users as LegacyUsers
        from core.database import Base as LegacyBase
        from sqlalchemy.orm import configure_mappers
        configure_mappers()
        self.assertIs(Users, LegacyUsers)
        self.assertIs(Base, LegacyBase)
        self.assertIs(Base, DatabaseBase)
        self.assertIs(Users.__table__, Base.metadata.tables["users"])
        # + SyncAlert, UserNotification, AlertEmail, ClinicIntegrations, PendingSignup, EmailCode, OutboundEmail
        # + DsoPracticeFeed
        # + ClinicFirstLoad (f4a100000013) - WalletCreationRequest (f4a100000019: a wallet is made in one step)
        # + agreement_acceptances (f4a100000021), practice_installs and practice_writes (f4a100000022)
        # + practice_write_answers (f4a100000023)
        # + quarantined_rows (f4a100000024)
        # + clinic_insurers (f4a100000026), clinic_eligibility and eligibility_checks (f4a100000027)
        # + eligibility_permissions (f4a100000028)
        self.assertEqual(len(Base.registry.mappers), 37)

    def test_postgres_ddl_changes_are_limited_to_reviewed_phase_4_tables(self):
        from app.models.entities import Base
        from sqlalchemy.dialects import postgresql
        from sqlalchemy.schema import CreateTable, CreateIndex
        actual = {}
        for table in Base.metadata.sorted_tables:
            actual[table.name] = {
                "ddl": str(CreateTable(table).compile(dialect=postgresql.dialect())),
                "indexes": sorted(str(CreateIndex(index).compile(dialect=postgresql.dialect()))
                                  for index in table.indexes),
            }
        expected = json.loads((ROOT / "docs/database_metadata_baseline.json").read_text())
        changes = json.loads((ROOT / "docs/phase_4_metadata_changes.json").read_text())
        self.assertEqual(set(changes), {"wallets", "role_assignments", "audit_logs", "external_operations",
                                        "appointments", "inbound_events", "registered_clinics",
                                        "sync_alerts", "user_notifications",
                                        "member_invites",  # one pending invite per person (f4a100000004)
                                        "alert_emails",  # each person's alert email, tried on its own (f4a100000005)
                                        # each clinic's keys, one row per connection (f4a100000007); a clinic
                                        # switched back on sends its changes again from its switch-off (f4a100000016)
                                        "clinic_integrations",
                                        # username renamed full_name; sign-ups wait for their emailed code;
                                        # the account-email outbox (f4a100000009)
                                        "users", "pending_signups", "email_codes", "outbound_emails",
                                        # a DSO's clinics sharing one dental-system database (f4a100000010)
                                        "Dsos", "dso_practice_feeds",
                                        # old dental-system keys, kept until what they set up is stopped (f4a100000011)
                                        "practice_sending_cleanups",
                                        # each clinic's start: keys tested, then its first load (f4a100000013)
                                        "clinic_first_loads",
                                        # a transfer ToroForge never answered: its next look, who was told (f4a100000014);
                                        # then a move in FumiSync's ledger, those gone (f4a100000019)
                                        "wallet_transfers",
                                        # FumiSync's fee on a wallet top-up (f4a100000015)
                                        "payment_transactions",
                                        # who accepted which version of FumiSync's agreements (f4a100000021)
                                        "agreement_acceptances",
                                        # dental ids as BIGINT, each calendar's dentist, and the install of a
                                        # program on the clinic's server (f4a100000022)
                                        "patients", "appointment_sync_logs", "practice_installs",
                                        # each booking or change a server-installed system writes later (f4a100000022)
                                        "practice_writes",
                                        # the system's word on a write that came before it was saved (f4a100000023)
                                        "practice_write_answers",
                                        # rows a dental system sent that FumiSync could not read (f4a100000024)
                                        "quarantined_rows",
                                        # each clinic's insurers, matched once to the clearinghouse's
                                        # (f4a100000026; eligibility step 2)
                                        "clinic_insurers",
                                        # each clinic's eligibility switch, and one row per check
                                        # (f4a100000027; eligibility step 3)
                                        "clinic_eligibility", "eligibility_checks",
                                        # the admin's permission to check under the clinic's NPI; the settings
                                        # page's switches, and what a bell notice is about, are on
                                        # clinic_eligibility and user_notifications (f4a100000028; step 4)
                                        "eligibility_permissions"})
        # user_notifications also carries the bell's notices about a clinic (f4a100000012).
        # wallets: a name, FumiSync's own unique address, and no ToroForge wallet (f4a100000019).
        expected.pop("wallet_creation_requests")  # a wallet is made in one step (f4a100000019)
        expected.update(changes)
        self.assertEqual(expected, actual)

    def test_alembic_uses_canonical_metadata_without_changing_revisions(self):
        tree = ast.parse((ROOT / "alembic/env.py").read_text())
        self.assertTrue(any(isinstance(node, ast.ImportFrom) and node.module == "app.models.entities"
                            and any(alias.name == "Base" for alias in node.names) for node in tree.body))
        for name, expected in FINGERPRINTS["revision_sha256"].items():
            self.assertEqual(expected, hashlib.sha256((ROOT / name).read_bytes()).hexdigest())
