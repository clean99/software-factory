"""Unit tests for schedule/event-loop.py lightweight 15-minute event loop."""
import datetime as dt
import fcntl
import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("event_loop_mod", ROOT / "schedule" / "event-loop.py")
EVENT_LOOP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(EVENT_LOOP)


class EventLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.lock_file = self.root / "event-loop.lock"
        self.state_dir = self.root / "state"
        self.logs_dir = self.root / "shift-logs"
        self.lease_dir = self.root / "leases"
        self.logs_dir.mkdir(parents=True)
        self.lease_dir.mkdir(parents=True)
        self.env_patch = patch.dict(os.environ, {
            "FACTORY_EVENT_LOOP_LOCK": str(self.lock_file),
            "FACTORY_MAIL_CONFIG": str(self.root / "missing-mail.json"),
            "FACTORY_MAIL_STATE_DIR": str(self.state_dir),
            "FACTORY_SHIFT_LOGS": str(self.logs_dir),
            "FACTORY_LEASE_DIR": str(self.lease_dir),
            "FACTORY_PUBLISH_STAMP": str(self.state_dir / "publish-stamp.json"),
            "FACTORY_EVENT_LOOP_CHECK_SYSTEMD": "0",
        })
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_lock_exclusivity_skips_overlapping_tick(self):
        with open(self.lock_file, "a+") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                out = EVENT_LOOP.run_tick(skip_feedback=True, skip_publish=True)
                self.assertEqual(out, {"ok": True, "skipped": "event-loop-lock-busy"})
            finally:
                fcntl.flock(holder, fcntl.LOCK_UN)

    def test_health_watchdog_detects_scheduler_down_oauth_and_consecutive_failures(self):
        now_dt = dt.datetime(2026, 12, 15, 14, 0, tzinfo=dt.timezone.utc)
        for idx, (name, status) in enumerate([
            ("auto-daily-2026-12-15-0543", "blocked: Failed to authenticate: OAuth session expired"),
            ("auto-daily-2026-12-15-1343", "stopped at the time limit"),
        ]):
            d = self.logs_dir / name
            d.mkdir()
            p = d / "summary.json"
            p.write_text(json.dumps({"name": name, "run_key": name, "status": status}))
            ts = now_dt.timestamp() - (100 - idx * 10)
            os.utime(p, (ts, ts))

        (self.lease_dir / "leases.json").write_text(json.dumps({
            "holders": {"stale-worker": {"acquired_at": "2026-12-15T08:00:00+00:00"}}
        }))

        incidents = EVENT_LOOP.check_health(
            logs_dir=self.logs_dir,
            check_systemd=lambda: {"checked": True, "active": False, "state": "inactive"},
            at=now_dt,
        )
        keys = {inc["key"] for inc in incidents}
        self.assertIn("scheduler-down", keys)
        self.assertIn("consecutive-shift-failures", keys)
        self.assertIn("stale-worker-lease", keys)
        self.assertTrue(any(k.startswith("oauth-expired-") for k in keys))

    def test_unconfigured_mail_and_triggered_feedback_and_publish(self):
        sent_alerts = []
        launched = []
        published = []
        out = EVENT_LOOP.run_tick(
            skip_publish=True,
            logs_dir=self.logs_dir,
            alert_sender=lambda k, t, b: sent_alerts.append((k, t)) or {"ok": True, "sent": False},
            check_systemd=lambda: {"checked": True, "active": True, "state": "active"},
            feedback_checker=lambda: True,
            feedback_launcher=lambda cmd: launched.append(cmd) or {"triggered": True, "pid": 1234},
            publish_runner=lambda cmd: published.append(cmd) or {"returncode": 0},
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["mail"]["configured"], False)
        self.assertTrue(out["feedback"]["triggered"])
        self.assertEqual(len(launched), 1)
        # Publish ran only if public.clone is configured; test explicit publish helper directly too
        with patch.dict(EVENT_LOOP.CONFIG, {"public": {"clone": str(self.root / "pub")}}):
            p1 = EVENT_LOOP.maybe_trigger_publish(logs_dir=self.logs_dir, runner=lambda cmd: published.append(cmd) or {"returncode": 0})
            p2 = EVENT_LOOP.maybe_trigger_publish(logs_dir=self.logs_dir, runner=lambda cmd: published.append(cmd) or {"returncode": 0})
        self.assertTrue(p1["ran"])
        self.assertEqual(p2["reason"], "unchanged")


    def test_feedback_checker_handles_null_actions_json(self):
        with patch.object(EVENT_LOOP.subprocess, "run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = json.dumps({"actions": None})
            res = EVENT_LOOP.maybe_trigger_feedback(dry_run=True)
        self.assertEqual(res, {"triggered": False, "reason": "no-feedback-owed"})


if __name__ == "__main__":
    unittest.main()
