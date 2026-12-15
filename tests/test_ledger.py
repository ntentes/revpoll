import dataclasses
import gc
import json
import pathlib
import sqlite3
import tempfile
import threading
import time
import unittest
import warnings

from revpoll.ledger import Ledger
from revpoll.ops import scored_reviews, sync
from revpoll.roborev import ExportPage

from tests.helpers import ALL, R205, SOLO, FakeRoborev, V, clone, early, rows


class LedgerCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = pathlib.Path(self._tmp.name) / "sub" / "ledger.db"
        self.led = Ledger(self.path, now=early)
        self.addCleanup(self.led.close)


class LedgerTests(LedgerCase):
    def test_review_round_trip(self):
        self.led.upsert_review(R205)
        self.assertEqual(self.led.get_review(R205.uuid), R205)
        self.assertIsNone(self.led.get_review("nope"))

    def test_upsert_replaces(self):
        self.led.upsert_review(R205)
        self.led.upsert_review(dataclasses.replace(R205, closed=True))
        self.assertTrue(self.led.get_review(R205.uuid).closed)
        self.assertEqual(len(self.led.reviews()), 1)

    def test_window_and_project_filters(self):
        for r in ALL:
            self.led.upsert_review(r)
        self.assertEqual(self.led.reviews(since="2099-01-01"), [])
        self.assertEqual(len(self.led.reviews(until="2099-01-01")), len(ALL))
        self.assertEqual(self.led.reviews(project="nope"), [])
        self.assertEqual(len(self.led.reviews(project="panel-sample")), len(ALL))

    def test_latest_verdict_wins_and_history_is_kept(self):
        self.led.add_verdicts([V(R205, 1, "ask", None, "checking")], {})
        self.led.add_verdicts([V(R205, 1, "fix", "high", "bound the pattern")], {1: '{"severity": "high"}'})
        self.assertEqual(self.led.latest_verdicts(R205.uuid)[(R205.uuid, 1)].verdict, "fix")
        self.assertEqual([v.verdict for v in self.led.verdict_history(R205.uuid, 1)], ["ask", "fix"])
        self.assertEqual(self.led.latest_verdicts()[(R205.uuid, 1)].impact, "high")

    def test_two_connections_write_without_loss(self):  # Review Focus 5
        a, b = Ledger(self.path), Ledger(self.path)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        threads = [
            threading.Thread(target=x.add_verdicts, args=([V(R205, n, "invalid", None, "x")], {}))
            for x, n in ((a, 1), (b, 2), (a, 3), (b, 4))
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        fresh = Ledger(self.path)
        self.addCleanup(fresh.close)
        self.assertEqual(len(fresh.latest_verdicts(R205.uuid)), 4)

    def test_why_round_trips_and_defaults_to_none(self):
        self.led.upsert_review(R205)
        with_why = dataclasses.replace(V(R205, 4, "invalid", None, "fixed later"), why="stale")
        without = V(R205, 5, "decline", "low", "later")
        self.led.add_verdicts([with_why, without], {})
        latest = self.led.latest_verdicts(R205.uuid)
        self.assertEqual(latest[(R205.uuid, 4)].why, "stale")
        self.assertIsNone(latest[(R205.uuid, 5)].why)

    @unittest.skipUnless(sqlite3.sqlite_version_info >= (3, 35), "needs SQLite 3.35+")
    def test_a_ledger_without_the_why_column_is_migrated_and_keeps_its_verdicts(self):
        self.led.upsert_review(R205)
        self.led.add_verdicts([V(R205, 4, "invalid", None, "by design")], {})
        self.led.close()
        db = sqlite3.connect(self.path)
        db.execute("ALTER TABLE verdicts DROP COLUMN why")  # as an older revpoll left it
        db.commit()
        db.close()
        reopened = Ledger(self.path, now=early)
        self.addCleanup(reopened.close)
        latest = reopened.latest_verdicts(R205.uuid)
        self.assertEqual((latest[(R205.uuid, 4)].reason, latest[(R205.uuid, 4)].why), ("by design", None))
        check = sqlite3.connect(self.path)
        self.addCleanup(check.close)
        cols = {row[1] for row in check.execute("PRAGMA table_info(verdicts)")}
        self.assertIn("why", cols)


class JobFactsTests(LedgerCase):
    """roborev's export omits the review type of a single-reviewer review; the job lookup has it."""

    def test_review_type_learned_from_a_job_is_applied_and_survives_a_refresh(self):
        self.led.upsert_review(SOLO)
        self.assertEqual(self.led.get_review(SOLO.uuid).reviewers[0].review_type, "")
        self.led.note_job(SOLO.uuid, 215, "design")
        self.assertEqual(self.led.get_review(SOLO.uuid).reviewers[0].review_type, "design")
        self.led.upsert_review(dataclasses.replace(SOLO, closed=True))  # what a later sync does
        self.assertEqual(self.led.get_review(SOLO.uuid).reviewers[0].review_type, "design")
        self.assertEqual([r.reviewers[0].review_type for r in self.led.reviews()], ["design"])
        self.assertEqual(self.led.find_reviews(SOLO.uuid[:8])[0].reviewers[0].review_type, "design")
        self.assertEqual(self.led.job_ids(), {SOLO.uuid: 215})

    def test_an_unknown_type_does_not_erase_a_known_one(self):
        self.led.upsert_review(SOLO)
        self.led.note_job(SOLO.uuid, 215, "design")
        self.led.note_job(SOLO.uuid, 215, "")
        self.assertEqual(self.led.get_review(SOLO.uuid).reviewers[0].review_type, "design")

    def test_panel_members_keep_the_types_the_export_gave(self):
        self.led.upsert_review(R205)
        self.led.note_job(R205.uuid, 205, "design")
        self.assertEqual([r.review_type for r in self.led.get_review(R205.uuid).reviewers], ["default", "default"])


class JournalModeTests(unittest.TestCase):
    """The ledger may live on a network home shared by several hosts, where SQLite's WAL mode
    is unsafe: it needs shared memory, which hosts do not share. The rollback journal needs
    only file locks."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = pathlib.Path(self._tmp.name) / "ledger.db"

    def mode(self):
        db = sqlite3.connect(self.path)
        try:
            return db.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            db.close()

    def test_a_new_ledger_uses_the_rollback_journal(self):
        Ledger(self.path, now=early).close()
        self.assertEqual(self.mode(), "delete")
        self.assertFalse(self.path.with_name("ledger.db-wal").exists())
        self.assertFalse(self.path.with_name("ledger.db-shm").exists())

    def test_a_wal_ledger_from_an_earlier_version_is_converted_and_keeps_its_data(self):
        old = sqlite3.connect(self.path)
        old.execute("PRAGMA journal_mode=WAL")
        old.execute("CREATE TABLE verdicts (id INTEGER PRIMARY KEY AUTOINCREMENT, review_uuid TEXT NOT NULL, "
                    "job_id INTEGER, finding INTEGER NOT NULL, fingerprint TEXT NOT NULL, verdict TEXT NOT NULL, "
                    "impact TEXT, reason TEXT NOT NULL, recorded_at TEXT NOT NULL, snapshot TEXT)")
        old.execute("INSERT INTO verdicts (review_uuid, finding, fingerprint, verdict, reason, recorded_at) "
                    "VALUES ('u-1', 1, 'f', 'invalid', 'r', '2026-11-24T12:00:00Z')")
        old.commit()
        old.close()
        self.assertEqual(self.mode(), "wal")
        led = Ledger(self.path, now=early)
        self.addCleanup(led.close)
        self.assertEqual(self.mode(), "delete")
        self.assertEqual(led.latest_verdicts("u-1")[("u-1", 1)].verdict, "invalid")


class BusyLedgerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = pathlib.Path(self._tmp.name) / "ledger.db"

    def make_wal(self):
        old = sqlite3.connect(self.path)
        old.execute("PRAGMA journal_mode=WAL")
        old.execute("CREATE TABLE marker (x)")
        old.commit()
        old.close()

    def test_a_wal_ledger_in_use_is_refused_until_it_can_be_converted(self):
        # Writing to a WAL ledger that another host has open is the unsafe case, so it is never
        # used in WAL: this open fails, briefly, and a later one converts it.
        self.make_wal()
        reader = sqlite3.connect(self.path)
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM marker").fetchall()  # holds the ledger open for reading
        started = time.monotonic()
        with self.assertRaisesRegex(sqlite3.OperationalError, "in use"):
            Ledger(self.path, now=early, convert_wait=0.3)
        self.assertLess(time.monotonic() - started, 5)
        # Refused means untouched: nothing was written to the ledger while it was still in WAL.
        # (Looked at through a fresh connection: the reader's own snapshot predates any write.)
        fresh = sqlite3.connect(self.path)
        tables = {name for (name,) in fresh.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        fresh.close()
        self.assertEqual(tables, {"marker"})
        reader.close()
        led = Ledger(self.path, now=early)  # nobody else has it now: converted
        self.addCleanup(led.close)
        led.set_meta("k", "v")
        check = sqlite3.connect(self.path)
        self.addCleanup(check.close)
        self.assertEqual(check.execute("PRAGMA journal_mode").fetchone()[0], "delete")

    def test_a_failed_open_does_not_leave_a_connection_behind(self):
        self.make_wal()
        reader = sqlite3.connect(self.path)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM marker").fetchall()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with self.assertRaises(sqlite3.OperationalError):
                Ledger(self.path, now=early, convert_wait=0.2)
            gc.collect()
        self.assertEqual([w for w in caught if issubclass(w.category, ResourceWarning)], [])

    def test_busy_timeout_bounds_how_long_a_locked_ledger_is_waited_for(self):
        Ledger(self.path, now=early).close()
        holder = sqlite3.connect(self.path)
        self.addCleanup(holder.close)
        holder.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        with self.assertRaises(sqlite3.OperationalError):
            Ledger(self.path, now=early, busy_timeout=0.3, init_wait=0.3).get_meta("k")
        self.assertLess(time.monotonic() - started, 5)


class FirstOpenTests(unittest.TestCase):
    def test_sessions_opening_a_new_ledger_together_all_succeed(self):
        for _ in range(15):
            with tempfile.TemporaryDirectory() as tmp:
                path = pathlib.Path(tmp) / "ledger.db"
                errors, barrier = [], threading.Barrier(4)

                def open_it():
                    barrier.wait()
                    try:
                        Ledger(path).close()
                    except Exception as exc:  # noqa: BLE001 - the test reports whatever went wrong
                        errors.append(repr(exc))

                threads = [threading.Thread(target=open_it) for _ in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(errors, [])


class BrokenStore(Ledger):
    def upsert_review(self, review):
        raise sqlite3.OperationalError("disk I/O error")


class BrokenCheckpoint(Ledger):
    def set_meta_many(self, values):
        raise sqlite3.OperationalError("disk I/O error")


class SyncFailureTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = pathlib.Path(self._tmp.name) / "ledger.db"

    def test_unread_row_survives_a_failed_store(self):
        good = rows("export_panel_sample.json")
        led = BrokenStore(self.path)
        self.addCleanup(led.close)
        led.save_unread(good[0]["review_id"], json.dumps(good[0]), "retry")
        with self.assertRaises(sqlite3.OperationalError):
            sync(led, FakeRoborev())
        self.assertEqual(len(led.unread()), 1)

    def test_cursor_and_boundary_are_saved_together(self):
        led = BrokenCheckpoint(self.path)
        self.addCleanup(led.close)
        with self.assertRaises(sqlite3.OperationalError):
            sync(led, FakeRoborev(pages=[ExportPage(rows("export_panel_sample.json"), "cur1")]))
        self.assertIsNone(led.get_meta("export_cursor"))
        self.assertIsNone(led.get_meta("last_sync"))


class SyncTests(LedgerCase):
    def test_sync_stores_scorable_reviews_and_cursor(self):
        fake = FakeRoborev(pages=[ExportPage(rows("export_panel_sample.json"), "cur1")])
        result = sync(self.led, fake)
        self.assertEqual((result.stored, result.skipped), (5, []))
        self.assertEqual(self.led.get_meta("export_cursor"), "cur1")
        self.assertEqual(fake.calls, [{"cursor": None, "updated_since": None}])

    def test_second_sync_resumes_and_refreshes_closed_state(self):
        sync(self.led, FakeRoborev(pages=[ExportPage(rows("export_panel_sample.json"), "cur1")]))
        # roborev v0.75 returns next_cursor = null when a cursor resume finds nothing new
        fake = FakeRoborev(pages=[ExportPage([], None), ExportPage([], None)])
        sync(self.led, fake)
        self.assertEqual(fake.calls[0]["cursor"], "cur1")
        self.assertIsNotNone(fake.calls[1]["updated_since"])
        self.assertEqual(self.led.get_meta("export_cursor"), "cur1")  # an empty resume keeps the cursor
        third = FakeRoborev(pages=[ExportPage([], None), ExportPage([], None)])
        sync(self.led, third)
        self.assertEqual(third.calls[0]["cursor"], "cur1")

    def test_updated_rows_refresh_closed_state(self):
        sync(self.led, FakeRoborev(pages=[ExportPage(rows("export_panel_sample.json"), "cur1")]))
        reopened = clone(rows("export_panel_sample.json")[1])
        reopened["closed"] = not reopened["closed"]
        sync(self.led, FakeRoborev(pages=[ExportPage([], None), ExportPage([reopened], "ignored")]))
        self.assertEqual(self.led.get_review(R205.uuid).closed, reopened["closed"])
        self.assertEqual(self.led.get_meta("export_cursor"), "cur1")  # the updated-since cursor is never stored

    def test_sync_reports_malformed_review_and_keeps_going(self):
        bad = clone(rows("export_panel_sample.json"))
        del bad[0]["document"]["findings"][0]["severity"]
        result = sync(self.led, FakeRoborev(pages=[ExportPage(bad, "c")]))
        self.assertEqual((result.stored, len(result.skipped)), (4, 1))
        self.assertIn("severity", result.skipped[0])

    def test_unread_review_is_kept_and_read_on_a_later_sync(self):
        good = rows("export_panel_sample.json")
        bad = clone(good)
        del bad[0]["document"]["findings"][0]["severity"]
        sync(self.led, FakeRoborev(pages=[ExportPage(bad, "c")]))
        self.assertEqual(len(self.led.unread()), 1)
        # roborev returns nothing new; the stored raw row is still unreadable, so it stays listed
        again = sync(self.led, FakeRoborev())
        self.assertEqual(len(again.skipped), 1)
        # once the stored row can be read (here: replaced by a good one), it is stored and cleared
        self.led.save_unread(good[0]["review_id"], json.dumps(good[0]), "retry")
        fixed = sync(self.led, FakeRoborev())
        self.assertEqual((fixed.skipped, self.led.unread()), ([], []))
        self.assertEqual(len(self.led.reviews()), 5)

    def test_reviews_older_than_the_last_legacy_review_are_not_scored(self):
        # Before roborev v0.75 a failing review has no structured findings ("legacy"), while a
        # passing one looks like any other. Counting the old passes without the old failures
        # would skew every per-review number, so nothing up to the newest legacy review counts.
        old_pass = clone(rows("export_panel_sample.json")[3])
        old_pass.update(review_id="old-pass", completed_at="2026-06-01T10:00:00Z")
        legacy = clone(old_pass)
        legacy.update(review_id="old-fail", completed_at="2026-07-01T10:00:00Z",
                      document={"schema_version": 0, "legacy": {"markdown": "x", "recorded_verdict": False}})
        page = [old_pass, legacy] + rows("export_panel_sample.json")
        sync(self.led, FakeRoborev(pages=[ExportPage(page, "c")]))
        self.assertEqual(self.led.get_meta("scored_since"), "2026-07-01T10:00:00Z")
        self.assertEqual(len(self.led.reviews()), 6)  # the old pass is kept in the ledger
        self.assertEqual(len(scored_reviews(self.led)), 5)  # but it is not scored
        self.assertEqual(scored_reviews(self.led, project="nope"), [])
        # an older legacy review seen later does not move the line back
        earlier = dict(legacy, review_id="older-fail", completed_at="2026-05-01T10:00:00Z")
        sync(self.led, FakeRoborev(pages=[ExportPage([earlier], "c2")]))
        self.assertEqual(self.led.get_meta("scored_since"), "2026-07-01T10:00:00Z")

    def test_sync_boundary_is_taken_before_the_export(self):
        clock = iter(["2026-11-24T10:00:00Z", "2026-11-24T11:00:00Z"])
        sync(self.led, FakeRoborev(), now=lambda: next(clock))
        self.assertEqual(self.led.get_meta("last_sync"), "2026-11-24T10:00:00Z")
        fake = FakeRoborev()
        sync(self.led, fake, now=lambda: next(clock))
        self.assertEqual(fake.calls[1]["updated_since"], "2026-11-24T09:55:00Z")  # five-minute overlap
        self.assertEqual(self.led.get_meta("last_sync"), "2026-11-24T11:00:00Z")


if __name__ == "__main__":
    unittest.main()
