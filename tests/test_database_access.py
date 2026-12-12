"""
Who may use the database: our server, with the secret key, and nobody else.

The SQL itself was run on a real Postgres when it was written. These tests catch the next
table that someone adds without closing it, or without letting the server in.

Run: python -m unittest discover -s tests
"""
import glob
import os
import re
import subprocess
import sys
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell import db  # noqa: E402

URL = "https://project.supabase.co"


def read_all(pattern):
    texts = []
    for path in sorted(glob.glob(os.path.join(ROOT, pattern), recursive=True)):
        with open(path, encoding="utf-8") as fh:
            texts.append(fh.read())
    return "\n".join(texts)


class ServerKeyTest(unittest.TestCase):
    def client_for(self, secret):
        with mock.patch.multiple(db, SUPABASE_URL=URL, SUPABASE_SERVICE_ROLE_KEY=secret, _supabase=None), \
                mock.patch.object(db, "create_client") as create:
            db.get_supabase()
        return create

    def test_history_uses_the_secret_key(self):
        self.client_for("sb_secret_test").assert_called_once_with(URL, "sb_secret_test")

    def test_without_the_secret_key_there_is_no_client(self):
        self.client_for("").assert_not_called()

    def start(self, **env):
        """Load the settings in a fresh process. Empty values stop .env from filling them in."""
        env = {**os.environ, "SUPABASE_URL": URL, "SUPABASE_KEY": "", "SUPABASE_SERVICE_ROLE_KEY": "", **env}
        return subprocess.run([sys.executable, "-c", "import retell.config"], cwd=ROOT, env=env,
                              capture_output=True, text=True, timeout=60).stderr

    def test_a_setup_with_only_the_old_key_is_told_what_to_do(self):
        log = self.start(SUPABASE_KEY="sb_publishable_test")
        self.assertIn("SUPABASE_SERVICE_ROLE_KEY is not", log)
        self.assertNotIn("sb_publishable_test", log)
        self.assertNotIn("SUPABASE_SERVICE_ROLE_KEY is not", self.start(SUPABASE_SERVICE_ROLE_KEY="sb_secret_test"))


class MigrationAccessTest(unittest.TestCase):
    def setUp(self):
        self.sql = re.sub(r"--.*", "", read_all("migrations/0*.sql")).lower()
        self.tables = set(re.findall(r"create table if not exists (\w+)", self.sql))

    def granted(self, table):
        rights = set()
        for what, names in re.findall(r"grant ([\w, ]+?)\s+on ([\w,\s]+?)\s+to service_role;", self.sql):
            if table in re.split(r"[,\s]+", names):
                rights.update(re.split(r",\s*", what))
        return rights

    def test_every_table_is_closed_to_browsers(self):
        self.assertGreaterEqual(len(self.tables), 12)
        self.assertNotIn("create policy", self.sql)
        for table in self.tables:
            with self.subTest(table=table):
                self.assertIn(f"alter table {table} enable row level security;", self.sql)
                self.assertRegex(self.sql, rf"revoke all on [^;]*\b{table}\b[^;]*from anon, authenticated;")

    def test_the_server_may_do_what_its_code_does(self):
        """Newer Supabase projects give a table no access by itself, not even to the server."""
        code = read_all("retell/**/*.py")
        needs = {}
        for table, rest in re.findall(r'\.table\("(\w+)"\)((?:(?!\.table\().){0,60})', code, re.S):
            verb = re.search(r"\.(select|insert|update|upsert|delete)\(", rest)
            if verb:  # tool_actions goes through a helper, so it is listed below
                needs.setdefault(table, {"select"}).update(
                    {"insert", "update"} if verb[1] == "upsert" else {verb[1]})
        needs["tool_actions"] = {"select", "insert", "update"}
        self.assertGreaterEqual(len(needs), 9)
        for table, verbs in needs.items():
            with self.subTest(table=table):
                self.assertLessEqual(verbs, self.granted(table))

    def test_the_server_may_use_the_counters_and_the_search(self):
        for table in re.findall(r"create table if not exists (\w+) \(\s*id\s+(?:big)?serial", self.sql):
            if "insert" in self.granted(table):
                with self.subTest(table=table):
                    self.assertRegex(self.sql, rf"grant usage on sequence [^;]*\b{table}_id_seq\b[^;]*to service_role;")
        self.assertIn("grant execute on function match_kb_chunks(vector, text, text, int) to service_role;", self.sql)


if __name__ == "__main__":
    unittest.main()
