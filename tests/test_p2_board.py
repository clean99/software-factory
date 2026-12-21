"""Unit tests for P2 rolling 30d metrics, milestones, dual-view board, and abandoned_upstream skip."""
import datetime as dt
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from factory.core import metrics, metrics_site
from factory.oss import followup
from factory.util import CONFIG


def make_pr(url, repo, outcome, opened_at, merged_at=None, closed_at=None):
    row = {
        "url": url,
        "repo": repo,
        "status": "submitted" if outcome == "open" else outcome,
        "submitted_at": opened_at,
    }
    if merged_at:
        row["merged_at"] = merged_at
    if closed_at:
        row["closed_at"] = closed_at
    return row


class P2MetricsAndBoardTests(unittest.TestCase):
    def test_rolling_30d_and_milestones_and_board_rendering(self):
        as_of = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.timezone.utc)
        prs = [
            # Old pre-window PR (still in all-time cohort, excluded from 30d/45d rolling)
            make_pr("https://github.com/org/a/pull/1", "org/a", "merged", "2026-10-25T10:00:00Z", merged_at="2026-10-26T10:00:00Z"),
            # Within 45d matured window (2026-11-01..2026-12-01) AND within 30d window
            make_pr("https://github.com/org/a/pull/2", "org/a", "merged", "2026-11-25T10:00:00Z", merged_at="2026-11-26T10:00:00Z"),
            make_pr("https://github.com/org/b/pull/3", "org/b", "open", "2026-11-25T12:00:00Z"),
            # Recent (<14d, inside 30d rolling, excluded from 14d matured)
            make_pr("https://github.com/org/a/pull/4", "org/a", "merged", "2026-12-10T10:00:00Z", merged_at="2026-12-11T10:00:00Z"),
            make_pr("https://github.com/org/a/pull/5", "org/a", "closed", "2026-12-11T10:00:00Z", closed_at="2026-12-12T10:00:00Z"),
        ]
        pr_history = {
            "schema_version": 1,
            "prs": {
                r["url"]: {
                    "status": "available",
                    "state": "open" if r["status"] == "submitted" else r["status"],
                    "created_at": r["submitted_at"],
                    "merged_at": r.get("merged_at"),
                    "closed_at": r.get("closed_at"),
                    "reviews": [],
                    "commits": [],
                    "force_pushes": [],
                }
                for r in prs
            },
        }
        snapshot = {
            "prs": prs,
            "items": [],
            "shifts": [
                {"name": "s1", "status": "exited 0", "ended_at": "2026-12-10T12:00:00Z"},
                {"name": "s2", "status": "stopped at the time limit", "ended_at": "2026-12-11T12:00:00Z"},
            ],
            "pr_history": pr_history,
            "outcomes": {"schema": 2, "closures": {}, "maintainer_edits": {}, "replacements": []},
            "suite": {"success": True, "tests": 2150, "wall_seconds": 320.0, "modules": [{"tests": 2150, "seconds": 320.0, "exit_code": 0}]},
            "improvements": [],
            "errors": {},
        }
        data = metrics.compute(snapshot, CONFIG, generated_at=as_of)

        rolling = data["rolling_30d"]
        self.assertEqual(rolling["opened"], 4)
        self.assertEqual(rolling["merged"], 2)
        self.assertEqual(rolling["closed"], 1)
        self.assertEqual(rolling["open"], 1)
        self.assertAlmostEqual(rolling["decided_merge_rate"], 2 / 3, places=3)
        self.assertEqual(rolling["matured_n"], 2)
        self.assertEqual(rolling["matured_merged"], 1)
        self.assertAlmostEqual(rolling["matured_merge_rate"], 0.5, places=3)

        self.assertTrue(len(data["milestones"]) >= 3)
        w_dec = [r for r in data["weekly"]["rows"] if r["week"] == "2026-12-07"][0]
        self.assertAlmostEqual(w_dec["weekly_merge_share"], 0.5, places=3)
        self.assertAlmostEqual(w_dec["weekly_shift_completion_share"], 0.5, places=3)

        html = metrics_site.render_board(data, CONFIG)
        self.assertIn("Last 30d opened", html)
        self.assertIn("Milestones:", html)
        self.assertIn("2026-12-15", html)
        self.assertIn("2150", html)

    def test_abandoned_upstream_repos_skip_followup_polling(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "ledger").mkdir()
            (root / "ledger" / "pr-outcomes.json").write_text(json.dumps({
                "schema": 2,
                "closures": {},
                "maintainer_edits": {},
                "replacements": [],
                "abandoned_upstream": {"iarna/iarna-toml": {"last_upstream_merge": "2022-08-03"}},
            }))
            abandoned = followup.abandoned_upstream_repos(root)
            self.assertEqual(abandoned, {"iarna/iarna-toml"})

        rows = [
            {"url": "https://github.com/iarna/iarna-toml/pull/1", "repo": "iarna/iarna-toml", "status": "submitted", "submitted_at": "2026-11-24T00:00:00Z"},
            {"url": "https://github.com/Effect-TS/effect/pull/2", "repo": "Effect-TS/effect", "status": "submitted", "submitted_at": "2026-12-10T00:00:00Z"},
        ]
        checked_urls = []
        with patch.object(followup, "abandoned_upstream_repos", return_value={"iarna/iarna-toml"}), \
                patch.object(followup, "check_pr", side_effect=lambda r, me, actions: checked_urls.append(r["url"])):
            followup.observe_repository(rows, "factory-owner", set(), None)
        self.assertEqual(checked_urls, ["https://github.com/Effect-TS/effect/pull/2"])


if __name__ == "__main__":
    unittest.main()
