"""Offline compatibility guardrails, using only Python's standard library."""
import ast
import json
from pathlib import Path
import unittest

from tools.api_contract import ROOT, capture_contract, inspect_routes


class ApiContractTests(unittest.TestCase):
    def test_existing_public_contract_is_preserved(self):
        expected = json.loads((ROOT / "docs/api_contract_baseline.json").read_text())
        # Reviewed Phase 2 exception: the original None limit crashed on limit + 1.
        # Retain the original snapshot and constrain this exception to one field.
        route = next(item for item in expected["routes"]
                     if item["method"] == "GET" and item["path"] == "/dsos/{dso_id}/sync-logs")
        limit = next(item for item in route["parameters"] if item["name"] == "limit")
        self.assertEqual(limit["default"], "Query(default=None)")
        limit["default"] = "Query(default=50, ge=1, le=200)"
        expected["routes"].append({"method":"GET","path":"/health/ready","options":{},"parameters":[]})
        # Reviewed 2026-11-13: new routes only (in-app notifications); existing routes unchanged.
        additions = json.loads((ROOT / "docs/api_reviewed_additions.json").read_text())
        expected["routes"] += additions["contract_routes"]
        expected["schemas"].update(additions["contract_schemas"])
        expected["schemas"].update(additions["contract_schema_changes"])  # internal, optional Note
        for name in additions["vendor_schemas_moved"]["names"]:  # reviewed: they live with their adapters
            expected["schemas"].pop(name)
        webhook = additions["webhook_route"]  # reviewed: each CRM adapter reads its own body
        expected["routes"] = [webhook["contract_route"] if (r["method"], r["path"]) == ("POST", webhook["contract_route"]["path"])
                              else r for r in expected["routes"]]
        custody = additions["wallet_custody"]  # reviewed 2026-12-03: customers never hold a wallet's password
        removed = {(r["method"], r["path"]) for r in custody["removed_routes"]}
        changed = (custody["contract_route"]["method"], custody["contract_route"]["path"])
        expected["routes"] = [custody["contract_route"] if (r["method"], r["path"]) == changed else r
                              for r in expected["routes"] if (r["method"], r["path"]) not in removed]
        expected["schemas"].update(custody["contract_schemas"])
        audit_log = additions["audit_log"]  # reviewed 2026-12-03: new routes only (the audit logs)
        expected["routes"] += audit_log["contract_routes"]
        expected["schemas"].update(audit_log["contract_schemas"])
        settings_page = additions["clinic_settings"]  # reviewed 2026-12-03: new routes only (the clinic settings page)
        expected["routes"] += settings_page["contract_routes"]
        expected["schemas"].update(settings_page["contract_schemas"])
        emr = additions["emr_choice"]  # reviewed 2026-12-06: the registration form says which dental system
        expected["schemas"].update(emr["contract_schemas"])
        practice = additions["practice_webhook"]  # reviewed 2026-12-08: one new route (the dental system's webhook)
        expected["routes"] += practice["contract_routes"]
        expected["schemas"].update(practice["contract_schemas"])
        changes = additions["practice_changes"]  # reviewed 2026-12-08: the computer that sends the dental system's changes
        expected["routes"] += changes["contract_routes"]
        expected["schemas"].update(changes["contract_schemas"])
        emails = additions["account_emails"]  # reviewed 2026-12-08: sign-up codes, password reset, full_name
        replaced = {(r["method"], r["path"]): r for r in emails["changed_routes"]}
        expected["routes"] = [replaced.get((r["method"], r["path"]), r) for r in expected["routes"]]
        expected["routes"] += emails["contract_routes"]
        expected["schemas"].update(emails["contract_schemas"])
        for name in emails["removed_schemas"]:
            expected["schemas"].pop(name)
        shared = additions["shared_practice_database"]  # reviewed 2026-12-08: one database for a DSO's clinics
        expected["routes"] += shared["contract_routes"]
        expected["schemas"].update(shared["contract_schemas"])
        notices = additions["clinic_switched_off_notices"]  # reviewed 2026-12-09: the bell's notices about a clinic
        expected["schemas"].update(notices["contract_schemas"])
        break_reason = additions["crm_break_reason"]  # reviewed 2026-12-09: an internal model only, no route
        expected["schemas"].update(break_reason["contract_schemas"])
        first_load = additions["first_load"]  # reviewed 2026-12-09: the settings page shows the clinic's start
        expected["schemas"].update(first_load["contract_schemas"])
        team = additions["team_changes"]  # reviewed 2026-12-09: change a member's role, remove a member
        expected["routes"].extend(team["contract_routes"])
        expected["schemas"].update(team["contract_schemas"])
        transfers = additions["transfer_confirmation"]  # reviewed 2026-12-09: a transfer being confirmed (202)
        assert not transfers["contract_routes"]
        expected["schemas"].update(transfers["contract_schemas"])
        fee = additions["funding_fee"]  # reviewed 2026-12-09: a top-up's fee, shown before it starts
        expected["routes"].extend(fee["contract_routes"])
        expected["schemas"].update(fee["contract_schemas"])
        three = additions["switch_on_profile_bell"]  # reviewed 2026-12-09: clinic back on, my name, clear the bell
        expected["routes"].extend(three["contract_routes"])
        expected["schemas"].update(three["contract_schemas"])
        receipts = additions["funding_receipts"]  # reviewed 2026-12-10: a top-up's receipt; bell notices without a clinic
        assert not receipts["contract_routes"]
        expected["schemas"].update(receipts["contract_schemas"])
        expiry = additions["top_up_expiry"]  # reviewed 2026-12-10: an unpaid top-up expires; its bell notice
        assert not expiry["contract_routes"]
        expected["schemas"].update(expiry["contract_schemas"])
        cancel = additions["top_up_cancel"]  # reviewed 2026-12-10: the payer cancels a top-up from ToroForge's page
        expected["routes"].extend(cancel["contract_routes"])
        expected["schemas"].update(cancel["contract_schemas"])
        wallets = additions["virtual_wallets"]  # reviewed 2026-12-10: wallets are FumiSync's own; no KYC
        removed = {(r["method"], r["path"]) for r in wallets["removed_routes"]}
        changed = {(r["method"], r["path"]): r for r in wallets["contract_routes"]}
        expected["routes"] = [changed.get((r["method"], r["path"]), r) for r in expected["routes"]
                              if (r["method"], r["path"]) not in removed]
        expected["schemas"].update(wallets["contract_schemas"])
        for name in wallets["contract_removed_schemas"]:
            expected["schemas"].pop(name)
        outcomes = additions["first_load_outcomes"]  # reviewed 2026-12-11: a first load says what reached the CRM
        assert not outcomes["contract_routes"]
        expected["schemas"].update(outcomes["contract_schemas"])
        link = additions["top_up_cancel_link"]  # reviewed 2026-12-12: the cancel page cancels with its link's key
        expected["routes"].extend(link["contract_routes"])
        expected["schemas"].update(link["contract_schemas"])
        dashboard = additions["dashboard"]  # reviewed 2026-12-15: the Overview's numbers, a clinic's and a DSO's
        expected["routes"].extend(dashboard["contract_routes"])
        expected["schemas"].update(dashboard["contract_schemas"])
        agreements = additions["agreements"]  # reviewed 2026-12-15: Terms, Privacy and each business's BAA
        expected["routes"].extend(agreements["contract_routes"])
        expected["schemas"].update(agreements["contract_schemas"])
        installed = additions["installed_dental_systems"]  # reviewed 2026-12-16: systems installed on the clinic's server
        expected["routes"].extend(installed["contract_routes"])
        expected["schemas"].update(installed["contract_schemas"])
        mine = additions["my_password"]  # reviewed 2026-12-16: the signed-in account changes its own password
        expected["routes"].extend(mine["contract_routes"])
        expected["schemas"].update(mine["contract_schemas"])
        unconfirmed = additions["unconfirmed_writes"]  # reviewed 2026-12-16: the bell's booking_unconfirmed kind
        assert not unconfirmed["contract_routes"]
        expected["schemas"].update(unconfirmed["contract_schemas"])
        eligibility = additions["eligibility_settings"]  # reviewed 2026-12-17: Settings > Eligibility, and its bell kind
        expected["routes"].extend(eligibility["contract_routes"])
        expected["schemas"].update(eligibility["contract_schemas"])
        page = additions["eligibility_page"]  # reviewed 2026-12-17: the Eligibility page and its Quick checks
        expected["routes"].extend(page["contract_routes"])
        expected["schemas"].update(page["contract_schemas"])
        expected["routes"].sort(key=lambda item:(item["path"],item["method"]))
        self.assertEqual(expected, capture_contract(),
                         "API surface changed. Review frontend compatibility; do not blindly replace the baseline.")

    def test_no_duplicate_method_path_pairs(self):
        routes = capture_contract()["routes"]
        keys = [(route["method"], route["path"]) for route in routes]
        self.assertEqual(len(keys), len(set(keys)))

    def test_all_python_sources_parse(self):
        for directory in ("app", "api", "auth", "billing", "caches", "core", "infra", "sdk", "sdk for crms", "workers", "alembic", "tools", "tests"):
            for path in (ROOT / directory).rglob("*.py"):
                with self.subTest(file=str(path.relative_to(ROOT))):
                    ast.parse(path.read_text(), filename=str(path))
        for name in ("main.py", "config.py"):
            ast.parse((ROOT / name).read_text())

    def test_inspector_detects_contract_changes(self):
        original = '''
@router.post("/wallet", status_code=201, response_model=WalletOut)
async def create(payload: WalletIn, key: str = Header(..., alias="Idempotency-Key")):
    pass
'''
        variants = (
            original.replace('"/wallet"', '"/wallets"'),
            original.replace("status_code=201", "status_code=200"),
            original.replace("WalletOut", "ChangedOut"),
            original.replace("WalletIn", "ChangedIn"),
            original.replace("Idempotency-Key", "Other-Key"),
        )
        baseline = inspect_routes(original, "router", "/toroforge")
        for variant in variants:
            self.assertNotEqual(baseline, inspect_routes(variant, "router", "/toroforge"))

    def test_inspector_ignores_handler_rename(self):
        original = '@router.get("/health")\ndef old_name():\n    pass\n'
        renamed = original.replace("old_name", "new_name")
        self.assertEqual(inspect_routes(original, "router"), inspect_routes(renamed, "router"))


if __name__ == "__main__":
    unittest.main()
