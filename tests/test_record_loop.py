"""Generated destination bytes close their own pending record actions."""
import datetime as dt
import hashlib
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from support import setup_module
from factory import cli
from factory.core import ledger, nextaction, shiftlock
from factory.oss import sync
from factory.util import CONFIG, write_json

AT = dt.datetime(2026, 11, 10, 12, tzinfo=dt.timezone.utc)
RECEIPT = {"at": AT.isoformat(), "ref": "existing", "sha256": "a" * 64}


def setUpModule():
    setup_module(unittest)


class RecordLoop(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = pathlib.Path(temporary.name).resolve()
        self.ledger = self.root / "ledger/prs.json"
        self.ledger.parent.mkdir()
        (self.root / "runs").mkdir()
        write_json(self.ledger, [])
        # A saved history attempt at the fixed clock keeps the close-of-session refresh out of these merge-record tests.
        write_json(self.ledger.with_name("pr-history.json"), {"schema_version": 1, "prs": {}, "reconciliation": {"checked_at": AT.isoformat()}})
        plan = {key: [] for key in ("ship_ready", "needs_coordinator_review", "fix_round", "stale_reviews",
                                    "held", "unreviewed", "missing_clone", "errors", "repo_slots")}
        patches = [patch.dict(CONFIG, {"ledger_file": str(self.ledger), "runs_dir": str(self.root / "runs"),
                                       "repos_dir": str(self.root / "repos")}),
                   patch.object(nextaction, "ROOT", self.root), patch.object(shiftlock, "ROOT", self.root),
                   patch.object(nextaction.clean, "ROOT", self.root),
                   patch.object(sync, "ROOT", self.root),
                   patch.object(nextaction, "now", return_value=AT), patch.object(sync, "now", return_value=AT),
                   patch.object(nextaction.plan, "run", return_value=plan),
                   patch.object(nextaction.shutil, "disk_usage", return_value=SimpleNamespace(free=20 * 1024 ** 3)),
                   patch.object(nextaction.lanes, "order", return_value=[]),
                   patch.object(nextaction.lessons, "lint", return_value=[]),
                   patch.object(nextaction.followup, "events", return_value=[]),
                   patch.object(nextaction.followup, "run", side_effect=AssertionError("no remote refresh")),
                   patch.object(nextaction.followup, "waiting_issues", side_effect=AssertionError("no remote issues")),
                   patch.object(nextaction, "run", return_value=SimpleNamespace(stdout="")),
                   patch.object(subprocess, "Popen", side_effect=AssertionError("no subprocesses"))]
        for mocker in patches:
            mocker.start()
            self.addCleanup(mocker.stop)

    def row(self, number, repo="alpha/core", destination="teach", **extra):
        return {"repo": repo, "number": number, "url": f"https://github.com/{repo}/pull/{number}",
                "status": "merged", "submitted_at": "2026-11-01T00:00:00Z", "merged_at": "2026-11-09T00:00:00Z",
                "records": {d: RECEIPT for d in sync.DESTINATIONS if d != destination}, **extra}

    def run_cli(self, *args, expected_code=0):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = cli.main(list(args))
        self.assertEqual(code, expected_code, errors.getvalue())
        return output.getvalue()

    def pending_records(self, destination):
        return [a for a in nextaction.actions(observe=False) if a["kind"] == "records" and a["target"] == destination]

    def generate(self, destination, rows):
        if destination == "teach":
            self.run_cli("sync", "interview", "--write")
            path = self.root / "docs/interview/CONTRIBUTIONS.md"
        else:
            directory = self.root / "outbox"
            self.run_cli("sync", "notebook", "--out", str(directory))
            path = directory / "status.md"
        return path

    def assert_closes(self, destination, rows):
        write_json(self.ledger, rows)
        owed = {r["url"] for r in rows if r["status"] == "merged" and not sync.real_receipt(sync.records(r).get(destination))}
        self.assertTrue(owed)
        self.assertEqual(len(self.pending_records(destination)), 1)
        first = json.loads(self.run_cli("next", "--json"))
        self.assertEqual((first["kind"], first["target"]), ("records", destination))
        path = self.generate(destination, rows)
        content = path.read_bytes()
        result = json.loads(self.run_cli("sync", "mark", destination, "--file", str(path)))
        self.assertEqual(result["missing"], [])
        self.assertEqual({r["url"] for r in result["marked"]}, owed)
        digest = hashlib.sha256(content).hexdigest()
        for saved in ledger.load():
            if saved["url"] in owed:
                self.assertEqual(saved["records"][destination]["sha256"], digest)
                self.assertEqual(saved["records"][destination]["ref"], path.name)
                self.assertTrue(sync.real_receipt(saved["records"][destination]))
                self.assertTrue(sync.complete(saved))
        self.assertEqual(self.pending_records(destination), [])
        self.assertEqual(sync.status()[destination], [])
        second = json.loads(self.run_cli("next", "--json"))
        self.assertNotEqual((second["kind"], second["target"]), ("records", destination))
        before = self.ledger.read_bytes()
        self.assertEqual(json.loads(self.run_cli("sync", "mark", destination, "--file", str(path))),
                         {"marked": [], "missing": []})
        self.assertEqual(self.ledger.read_bytes(), before)
        return path.read_text()

    def test_a_merge_owes_the_profile_page_no_record(self):
        write_json(self.ledger, [self.row(7, records={d: RECEIPT for d in sync.DESTINATIONS})])
        self.assertNotIn("profile", sync.DESTINATIONS)
        self.assertEqual(sync.status(), {d: [] for d in sync.DESTINATIONS})
        self.assertEqual(self.pending_records("profile"), [])

    def test_interview_contribution_table_closes_the_record_loop(self):
        rows = [self.row(7), self.row(8),
                self.row(21, "beta/kit")]
        text = self.assert_closes("teach", rows)
        for row in rows:
            self.assertTrue(sync.mentioned(text, row))
            self.assertIn(f"[PR]({row['url']})", text)

    def test_notebook_status_closes_the_record_loop(self):
        rows = [self.row(7, destination="notebook"), self.row(8, destination="notebook")]
        text = self.assert_closes("notebook", rows)
        self.assertIn("2026-11-09 alpha/core merged: #7, #8", text)

    def test_bounded_notebook_status_keeps_every_owed_merge(self):
        recorded = [self.row(n, repo=f"owner/project-{n:03d}", records={d: RECEIPT for d in sync.DESTINATIONS})
                    for n in range(160)]
        owed = [self.row(7, destination="notebook"), self.row(8, destination="notebook"),
                self.row(9, "pending/old", destination="notebook", merged_at="2026-09-01T00:00:00Z"),
                self.row(10, "pending/undated", destination="notebook", merged_at=None)]
        text = self.assert_closes("notebook", [*recorded, *owed])
        self.assertLessEqual(len(text), 6000)
        self.assertIn("omitted", text)
        for row in owed:
            self.assertTrue(sync.mentioned(text, row))

    def test_unrelated_references_never_close_explicit_or_batch_records(self):
        texts = ["Recorded: beta/kit #7; alpha/core #8.",
                 "https://github.com/beta/kit/pull/7; https://github.com/alpha/core/pull/8",
                 "https://github.com/alpha/core/issues/7", "xalpha/core #7", "alpha/core #70",
                 "https://github.com/alpha/core/pull/70", "#7 alpha/core"]
        path = self.root / "read-back.txt"
        for destination in sync.DESTINATIONS:
            for text in texts:
                with self.subTest(destination=destination, text=text):
                    current = self.row(7, destination=destination)
                    write_json(self.ledger, [current])
                    path.write_text(text)
                    before = self.ledger.read_bytes()
                    with self.assertRaisesRegex(SystemExit, "does not mention"):
                        self.run_cli("sync", "mark", destination, current["url"], "--file", str(path))
                    self.assertEqual(self.ledger.read_bytes(), before)
                    result = json.loads(self.run_cli("sync", "mark", destination, "--file", str(path), expected_code=1))
                    self.assertEqual(result, {"marked": [], "missing": [current["url"]]})
                    self.assertEqual(self.ledger.read_bytes(), before)
                    self.assertEqual(len(self.pending_records(destination)), 1)
                    self.assertFalse(sync.complete(ledger.load()[0]))


if __name__ == "__main__":
    unittest.main()
