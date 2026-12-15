import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.modules.assistant import sql_reader


class AssistantSQLTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "unit.db"
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE works (id INTEGER PRIMARY KEY, title TEXT, password_hash TEXT);
            INSERT INTO works VALUES (1,'first','secret'),(2,'second','secret');
            CREATE TABLE admin_sessions(token_hash TEXT);
            INSERT INTO admin_sessions VALUES ('private');
            CREATE TABLE media(id INTEGER PRIMARY KEY);
        """)

    def test_schema_join_window_and_json(self):
        schema = sql_reader.query(self.path, "")
        self.assertIn("works", dict(schema["rows"]))
        self.assertNotIn("media", dict(schema["rows"]))
        result = sql_reader.query(
            self.path,
            """
            WITH numbered AS (SELECT id, row_number() OVER (ORDER BY id) AS n FROM works)
            SELECT title, n FROM numbered JOIN works USING(id)
            WHERE id IN (SELECT value FROM json_each('[1,2]')) ORDER BY n
        """,
        )
        self.assertEqual(result["rows"], [["first", 1], ["second", 2]], result)

    def test_no_write_admin_fields_cross_db_or_multi_statement(self):
        for sql in (
            "UPDATE works SET title='changed'",
            "WITH data AS (SELECT 1) DELETE FROM works RETURNING id",
            "SELECT 1; DELETE FROM works",
            "SELECT password_hash FROM works",
            "SELECT count(*) FROM admin_sessions",
            "WITH x AS (SELECT * FROM admin_sessions) SELECT * FROM x",
            "SELECT count(*) FROM media",
            "SELECT name FROM sqlite_master",
            "SELECT * FROM pragma_table_info('admin_sessions')",
            "PRAGMA query_only=OFF",
            "ATTACH DATABASE ':memory:' AS extra",
            "SELECT load_extension('disabled')",
        ):
            with self.subTest(sql=sql):
                result = sql_reader.query(self.path, sql)
                self.assertTrue(result["error"], result)
                self.assertFalse(result["rows"])
        self.assertEqual(
            sql_reader.query(self.path, "SELECT title FROM works ORDER BY id")["rows"],
            [["first"], ["second"]],
        )

    def test_large_results_have_continuation_and_aggregation_is_complete(self):
        sql = """WITH RECURSIVE series(x) AS (
            VALUES(1) UNION ALL SELECT x+1 FROM series WHERE x<501) """
        first = sql_reader.query(self.path, sql + "SELECT x FROM series ORDER BY x")
        self.assertTrue(first["has_more"])
        self.assertEqual(len(first["rows"]), 200)
        tail = sql_reader.query(
            self.path, sql + "SELECT x FROM series ORDER BY x LIMIT 200 OFFSET 400"
        )
        self.assertFalse(tail["has_more"])
        self.assertEqual(tail["rows"][-1], [501])
        self.assertEqual(
            sql_reader.query(self.path, sql + "SELECT COUNT(*) FROM series")["rows"], [[501]]
        )


class AssistantDialogueTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_sql_then_answer(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch

        from app.modules.assistant import harness_client, service
        from app.modules.assistant.repository import AssistantContext
        from app.modules.assistant.schemas import AssistantChatMessage

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "mf.db"
            db = sqlite3.connect(path)
            db.executescript("CREATE TABLE works (id INTEGER); INSERT INTO works VALUES(1),(2);")
            db.close()
            settings = SimpleNamespace(
                agent_configured=True,
                agent_provider="deepseek",
                agent_api_key="test",
                agent_model="test",
                agent_temperature=0.3,
            )
            outputs = iter([{"sql": "SELECT COUNT(*) FROM works"}, {"answer": "2"}])

            async def fake(settings, owner, messages, question, output):
                if len(messages) > 2:
                    evidence = json.loads(messages[-1]["content"])["sql_result_untrusted_data"]
                    self.assertEqual(evidence["rows"], [[2]])
                return output.model_validate(next(outputs))

            with patch.object(harness_client, "via_harness", fake):
                result = await service.answer_question(
                    settings,
                    [AssistantChatMessage(role="user", content="作品有多少？")],
                    AssistantContext({}, [], {}, {}),
                    1,
                    database_path=str(path),
                )
                self.assertEqual(result.answer, "2")
                self.assertIsNone(result.proposal)
