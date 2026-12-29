"""A locked database may delay a passage but never lose it."""
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import local_poller

SQL = "INSERT OR IGNORE INTO p(id, name) VALUES (?, ?)"


class OutboxTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "test.db")
        self.conn = sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("CREATE TABLE p(id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
        self.stats = {"passages": 0}
        self.outbox = local_poller.Outbox(self.conn, self.stats)

    def saved(self):
        with closing(sqlite3.connect(self.path)) as c:
            return [r[0] for r in c.execute("SELECT id FROM p ORDER BY id")]

    def test_rows_wait_for_a_locked_database(self):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")
            for i in range(3):
                self.outbox.add(SQL, (i, "a"), counted=True)
                self.assertFalse(self.outbox.flush())
            self.assertEqual(self.stats["waiting"], 3)
            other.execute("ROLLBACK")
        self.assertTrue(self.outbox.flush())
        self.assertEqual(self.saved(), [0, 1, 2])
        self.assertEqual((self.stats["passages"], self.stats["dropped"]), (3, 0))

    def test_a_known_row_counts_once_and_a_bad_row_does_not_stop_the_rest(self):
        for params in ((1, "a"), (1, "a"), (2, "b")):
            self.outbox.add(SQL, params, counted=True)
        self.outbox.add("INSERT INTO p(id, name) VALUES (?, ?)", (1, "again"))
        self.outbox.add(SQL, (3, "c"), counted=True)
        with self.assertLogs(local_poller.log, "ERROR"):
            self.assertTrue(self.outbox.flush())
        self.assertEqual(self.saved(), [1, 2, 3])
        self.assertEqual((self.stats["passages"], self.stats["dropped"]), (3, 1))

    def test_a_full_outbox_counts_what_it_refuses(self):
        self.outbox.max_rows = 1
        self.outbox.add(SQL, (1, "a"))
        self.outbox.add(SQL, (2, "b"))
        self.assertEqual(self.stats["dropped"], 1)


if __name__ == "__main__":
    unittest.main()
