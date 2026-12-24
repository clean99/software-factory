"""Unit tests for schedule/event-loop.py lightweight 15-minute event loop."""
import datetime as dt
import fcntl
import importlib.util
import json
import os
import pathlib
import subprocess
import tempfile
import sys
import time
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
                out = EVENT_LOOP.run_tick(skip_publish=True)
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
        self.assertIn("oauth-expired", keys)
        worked = self.logs_dir / "auto-express" / "summary.json"
        worked.parent.mkdir()
        worked.write_text(json.dumps({"name": "auto-express", "status": "exited 0"}))
        os.utime(worked, (now_dt.timestamp(), now_dt.timestamp()))
        later = {inc["key"] for inc in EVENT_LOOP.check_health(logs_dir=self.logs_dir, check_systemd=lambda: {"checked": False}, at=now_dt)}
        self.assertFalse(later & {"oauth-expired", "consecutive-shift-failures"}, "a session has worked since")

    def test_the_owner_is_mailed_for_a_login_or_a_long_standstill_and_the_shifts_see_the_rest(self):
        start, asked = dt.datetime(2026, 12, 15, 14, 0, tzinfo=dt.timezone.utc), []
        saved = self.state_dir / EVENT_LOOP.mailbus.INCIDENTS
        failed = {"key": "consecutive-shift-failures", "title": "连续 2 个班次未正常结束", "body": "x"}
        lease = {"key": "stale-worker-lease", "title": "租约", "body": "y"}
        login = {"key": "oauth-expired", "title": "登录失效", "body": "z", "owner_step": "重新登录。"}

        def tick(hours, incidents, mail=None, publish=None):
            asked.clear()
            with patch.object(EVENT_LOOP, "now", return_value=start + dt.timedelta(hours=hours)), \
                    patch.object(EVENT_LOOP, "check_health", return_value=[dict(inc) for inc in incidents]), \
                    patch.object(EVENT_LOOP, "maybe_trigger_publish", return_value=publish or {"ran": False}):
                EVENT_LOOP.run_tick(logs_dir=self.logs_dir, mail_poller=lambda: mail or {"ok": True},
                                    owner_asker=lambda key, what, step, cooldown_hours: asked.append((key, step, cooldown_hours)) or {"ok": True})
            return [key for key, *_ in asked], sorted(json.loads(saved.read_text())) if saved.exists() else []

        self.assertEqual(tick(0, []), ([], []))
        self.assertEqual(tick(0, [failed, lease], publish={"ran": True, "ok": False, "error": "timed out"}),
                         ([], ["consecutive-shift-failures", "public-publish-failed", "stale-worker-lease"]))
        self.assertEqual(tick(11.9, [failed, lease])[0], [])
        self.assertEqual(tick(12, [failed, lease])[0], ["consecutive-shift-failures"], "nobody but the owner can look now")
        self.assertIn("2026-12-15 14:00", asked[0][1])
        self.assertEqual(asked[0][2], 24)
        self.assertEqual(tick(13, [lease]), ([], ["public-publish-failed", "stale-worker-lease"]))
        self.assertEqual(tick(14, [failed], publish={"ran": True, "ok": True}), ([], ["consecutive-shift-failures"]), "a new failure starts its own half day")
        self.assertEqual(tick(15, [login]), (["oauth-expired"], ["oauth-expired"]))
        self.assertEqual(tick(16, [], mail={"ok": False, "error": "login refused"}), ([], ["mail-unread"]))

    def test_unconfigured_mail_and_publish(self):
        asked = []
        published = []
        out = EVENT_LOOP.run_tick(
            skip_publish=True,
            logs_dir=self.logs_dir,
            owner_asker=lambda key, what, step, cooldown_hours: asked.append(key) or {"ok": True, "sent": False},
            check_systemd=lambda: {"checked": True, "active": True, "state": "active"},
            publish_runner=lambda cmd: published.append(cmd) or {"returncode": 0},
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["mail"]["configured"], False)
        self.assertNotIn("feedback", out, "the scheduler's radar starts feedback runs")
        # Publish ran only if public.clone is configured; test explicit publish helper directly too
        with patch.dict(EVENT_LOOP.CONFIG, {"public": {"clone": str(self.root / "pub")}}):
            p1 = EVENT_LOOP.maybe_trigger_publish(logs_dir=self.logs_dir, runner=lambda cmd: published.append(cmd) or {"returncode": 0})
            p2 = EVENT_LOOP.maybe_trigger_publish(logs_dir=self.logs_dir, runner=lambda cmd: published.append(cmd) or {"returncode": 0})
        self.assertTrue(p1["ran"])
        self.assertEqual(p2["reason"], "unchanged")

    def test_the_public_page_is_published_for_a_new_outcome_and_not_for_a_new_reading(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "ledger").mkdir()
        row = {"url": "https://github.com/o/r/pull/1", "status": "submitted", "last_check": "2026-12-22T08:00:00+00:00"}

        def digest(**changes):
            (root / "ledger/prs.json").write_text(json.dumps([{**row, **changes}]))
            return EVENT_LOOP.compute_publish_digest(self.logs_dir)

        with patch.object(EVENT_LOOP, "ROOT", root):
            first = digest()
            self.assertEqual(digest(last_check="2026-12-22T08:04:00+00:00", head_sha="b" * 40), first)
            seen = digest(checks={"total": 3, "failing": [], "pending": ["build"]})
            self.assertEqual(digest(checks={"total": 4, "failing": [], "pending": []}), seen)
            self.assertEqual(len({first, seen, digest(checks={"total": 4, "failing": ["build"]}), digest(responded=True)}), 4)
            self.assertNotEqual(digest(status="merged", merged_at="2026-12-22T08:05:00+00:00"), first)

    def test_a_radar_that_stopped_or_keeps_failing_is_reported(self):
        at = EVENT_LOOP.now()
        old = (at - EVENT_LOOP.RADAR_SILENCE * 2).isoformat()
        for saved, reported in (({"at": at.isoformat(), "failing_since": None}, False), ({"at": old}, True),
                                ({"at": at.isoformat(), "failing_since": old, "errors": ["search refused"]}, True)):
            with self.subTest(saved=saved):
                (self.logs_dir / "radar.json").write_text(json.dumps(saved))
                found = EVENT_LOOP.check_health(logs_dir=self.logs_dir, check_systemd=lambda: {"checked": True, "active": True}, at=at)
                self.assertEqual("radar-silent" in [entry["key"] for entry in found], reported)

    def test_slow_subprocesses_fail_the_step_not_the_tick(self):
        import subprocess

        slow = subprocess.TimeoutExpired(cmd=["bin/factory"], timeout=1)
        with patch.object(EVENT_LOOP, "run_group", side_effect=slow), \
                patch.dict(EVENT_LOOP.CONFIG, {"public": {"clone": str(self.root / "pub")}}):
            published = EVENT_LOOP.maybe_trigger_publish(logs_dir=self.logs_dir)
        self.assertEqual((published["ran"], published["ok"]), (True, False))
        self.assertIn("timed out", published["error"])
        self.assertFalse((self.state_dir / "publish-stamp.json").exists())


    def test_a_publish_past_its_limit_takes_its_scanned_push_with_it(self):
        root = self.root / "fake-root"
        (root / "bin").mkdir(parents=True)
        marker = self.root / "pushed"
        (root / "bin" / "factory").write_text(
            "import subprocess, sys, time\n"
            "push = 'import pathlib, sys, time; time.sleep(1.5); pathlib.Path(sys.argv[1]).write_text(\"pushed\")'\n"
            f"subprocess.Popen([sys.executable, '-c', push, {str(marker)!r}])\n"
            "time.sleep(30)\n")
        with patch.object(EVENT_LOOP, "ROOT", root), patch.object(EVENT_LOOP, "PUBLISH_TIMEOUT", 0.5), \
                patch.dict(EVENT_LOOP.CONFIG, {"public": {"clone": str(self.root / "pub")}}):
            published = EVENT_LOOP.maybe_trigger_publish(logs_dir=self.logs_dir)
        self.assertEqual((published["ran"], published["ok"]), (True, False))
        time.sleep(2.5)
        self.assertFalse(marker.exists())


class BoundedSteps(unittest.TestCase):
    """run_group: subprocess.run semantics, with the whole process group ending at the limit."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.marker = pathlib.Path(temporary.name) / "late"
        self.script = (
            "import subprocess, sys, time\n"
            "print('stage one started', file=sys.stderr, flush=True)\n"
            "subprocess.Popen([sys.executable, '-c', 'import pathlib, sys, time; time.sleep(1.5); "
            "pathlib.Path(sys.argv[1]).write_text(\"late\")', sys.argv[1]])\n"
            "time.sleep(30)\n")

    def test_the_limit_ends_the_step_and_its_children_and_keeps_the_output_so_far(self):
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired) as raised:
            EVENT_LOOP.run_group([sys.executable, "-c", self.script, str(self.marker)], timeout=0.5)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("stage one started", raised.exception.stderr)
        time.sleep(2.5)
        self.assertFalse(self.marker.exists())

    def test_any_other_exception_also_ends_the_group(self):
        real, calls = subprocess.Popen.communicate, []

        def interrupted(proc, *args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise KeyboardInterrupt
            return real(proc, *args, **kwargs)

        with patch.object(subprocess.Popen, "communicate", interrupted), self.assertRaises(KeyboardInterrupt):
            EVENT_LOOP.run_group([sys.executable, "-c", self.script, str(self.marker)], timeout=30)
        time.sleep(2.5)
        self.assertFalse(self.marker.exists())

    def test_a_finished_step_returns_its_code_and_output(self):
        done = EVENT_LOOP.run_group([sys.executable, "-c", "print('ok'); raise SystemExit(3)"], timeout=30)
        self.assertEqual((done.returncode, done.stdout.strip()), (3, "ok"))


if __name__ == "__main__":
    unittest.main()
