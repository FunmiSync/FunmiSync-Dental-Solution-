"""Codex, 2026-12-06: migration f4a100000007 copied each clinic's keys into clinic_integrations
once, and could not run again. Migrations run by hand before the deploy, so a clinic the
previous code registered in between had no connections under the new code: its webhooks got
500 and its line waited for keys. The copy now skips clinics that have their connections, and
tools.copy_clinic_connections runs it again right after the deploy.

The copy's SQL is run here on SQLite, with the few PostgreSQL functions it calls supplied.
PostgreSQL itself is not run offline.
"""
import json
import sqlite3
import unittest
from unittest.mock import MagicMock
from uuid import uuid4

from runtime_support import configure_test_environment
configure_test_environment()

from tools import copy_clinic_connections as tool

# registered_clinics' old key columns, and clinic_integrations as the migration creates it.
TABLES = """
CREATE TABLE registered_clinics (id TEXT PRIMARY KEY, crm_type TEXT, od_developer_key TEXT, od_customer_key TEXT,
    crm_api_key TEXT, location_id TEXT, calendar_id TEXT, webhook_secret TEXT, created_at TEXT);
CREATE TABLE clinic_integrations (id TEXT PRIMARY KEY, clinic_id TEXT NOT NULL, kind TEXT NOT NULL,
    provider TEXT NOT NULL, credentials TEXT NOT NULL, account_ref TEXT, webhook_secret TEXT,
    keys_changed_at TEXT, secret_changed_at TEXT, created_at TEXT, UNIQUE (clinic_id, kind));
"""


class CopyClinicConnectionsTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.create_function("gen_random_uuid", 0, lambda: str(uuid4()))
        self.db.create_function("now", 0, lambda: "2026-12-06T12:00:00")
        self.db.create_function("json_build_object", -1,
                                lambda *pairs: json.dumps(dict(zip(pairs[::2], pairs[1::2]))))
        self.db.executescript(TABLES)
        self.practice_sql, self.crm_sql = tool.migration_copy()

    def register_with_previous_code(self, clinic_id):
        self.db.execute("INSERT INTO registered_clinics VALUES (?, 'GHL', 'dev', 'cust', 'key', 'loc', 'cal', "
                        "'secret', '2026-12-01')", (clinic_id,))

    def copy(self):
        return [self.db.execute(sql).rowcount for sql in (self.practice_sql, self.crm_sql)]

    def test_running_again_copies_only_clinics_registered_since(self):
        self.register_with_previous_code("before")
        self.assertEqual(self.copy(), [1, 1])            # the migration
        self.register_with_previous_code("in-between")   # the previous code, before the deploy
        self.assertEqual(self.copy(), [1, 1])            # the tool, after the deploy: only that one
        self.assertEqual(self.copy(), [0, 0])            # and again: nothing left, no clash
        rows = self.db.execute("SELECT clinic_id, kind, provider, credentials, account_ref, webhook_secret "
                               "FROM clinic_integrations WHERE clinic_id = 'in-between' ORDER BY kind").fetchall()
        self.assertEqual(rows, [
            ("in-between", "crm", "ghl", json.dumps({"api_key": "key", "calendar_id": "cal"}), "loc", "secret"),
            ("in-between", "practice", "opendental", json.dumps({"developer_key": "dev", "customer_key": "cust"}),
             None, None)])

    def test_a_clinic_with_only_one_connection_gets_the_other(self):
        self.register_with_previous_code("half")
        self.db.execute(self.practice_sql)
        self.assertEqual(self.copy(), [0, 1])

    def test_the_tool_runs_the_migrations_own_copy_and_says_how_many(self):
        db = MagicMock()
        db.execute.side_effect = [MagicMock(rowcount=2), MagicMock(rowcount=3)]
        self.assertEqual(tool.copy_connections(db), {"practice": 2, "crm": 3})
        self.assertEqual([str(call.args[0]) for call in db.execute.call_args_list], [self.practice_sql, self.crm_sql])


if __name__ == "__main__":
    unittest.main()
