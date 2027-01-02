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
        owed = patch.object(EVENT_LOOP.messages, "owed", return_value=[])  # not those of the checkout
        owed.start()
        self.addCleanup(owed.stop)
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
        idle = patch.object(EVENT_LOOP.os, "getloadavg", return_value=(0.0, 0.0, 0.0))
        idle.start()
        self.addCleanup(idle.stop)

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

    def test_a_tick_as_the_service_starts_it_checks_the_health_and_sends_the_mail(self):
        """The service names no log folder; on 27 December every tick of an hour and a half ended there, after reading the mail."""
        with patch.object(EVENT_LOOP.mailbus, "poll_and_apply", return_value={"ok": True}), patch.object(EVENT_LOOP.mailbus, "send_digest", return_value={"ok": True}) as mail:
            out = EVENT_LOOP.run_tick(skip_publish=True)
            self.assertNotIn(EVENT_LOOP.CHECKS_FAILED, out["incidents"])
            with patch.object(EVENT_LOOP, "check_health", side_effect=TypeError("no folder")):
                out = EVENT_LOOP.run_tick(skip_publish=True)
        self.assertEqual((out["ok"], out["incidents"], mail.call_count), (True, [EVENT_LOOP.CHECKS_FAILED], 2))
        self.assertIn(EVENT_LOOP.CHECKS_FAILED, EVENT_LOOP.mailbus.open_incidents())

    def test_a_broken_health_check_closes_no_open_incident(self):
        start = dt.datetime(2026, 12, 15, 14, 0, tzinfo=dt.timezone.utc)

        def tick(minutes, **health):
            with patch.object(EVENT_LOOP, "now", return_value=start + dt.timedelta(minutes=minutes)), patch.object(EVENT_LOOP, "check_health", **health):
                EVENT_LOOP.run_tick(skip_publish=True, mail_poller=lambda: {"ok": True}, check_systemd=lambda: {"checked": True, "active": True})
            return sorted(EVENT_LOOP.mailbus.open_incidents())

        radar = {"key": "radar-silent", "title": "雷达没有在扫描", "body": "x"}
        self.assertEqual(tick(0, return_value=[radar]), ["radar-silent"])
        self.assertEqual(tick(15, side_effect=TypeError("no folder")), ["health-check-failed", "radar-silent"])
        self.assertEqual(tick(30, return_value=[]), [])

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

    def test_the_owner_is_asked_for_a_login_or_a_long_standstill_and_the_shifts_see_the_rest(self):
        start, mails = dt.datetime(2026, 12, 15, 14, 0, tzinfo=dt.timezone.utc), []
        mailbus, saved = EVENT_LOOP.mailbus, self.state_dir / EVENT_LOOP.mailbus.INCIDENTS
        failed = {"key": "consecutive-shift-failures", "title": "连续 2 个班次未正常结束", "body": "x"}
        radar = {"key": "radar-silent", "title": "雷达没有在扫描", "body": "x"}
        lease = {"key": "stale-worker-lease", "title": "租约", "body": "y"}
        login = {"key": "oauth-expired", "title": "登录失效", "body": "z", "owner_step": "重新登录。"}
        pathlib.Path(os.environ["FACTORY_MAIL_CONFIG"]).write_text(json.dumps({"address": "owner@example.com", "app_password": "x"}))

        def tick(hours, incidents, mail=None, publish=None, checked=True):
            before = set(steps())
            with patch.object(EVENT_LOOP, "now", return_value=start + dt.timedelta(hours=hours)), patch.object(mailbus, "_default_smtp_send", lambda c, m: mails.append(m.get_content())), \
                    patch.object(EVENT_LOOP, "check_health", return_value=[dict(inc) for inc in incidents]), \
                    patch.object(EVENT_LOOP, "maybe_trigger_publish", return_value=publish or {"ran": False}):
                EVENT_LOOP.run_tick(logs_dir=self.logs_dir, mail_poller=lambda: mail or {"ok": True}, check_systemd=lambda: {"checked": checked, "active": True})
            return [steps()[key]["title"] for key in steps() if key not in before], sorted(json.loads(saved.read_text())) if saved.exists() else []

        def steps():
            path = self.state_dir / "mail-pending.json"
            return json.loads(path.read_text())["items"] if path.exists() else {}

        self.assertEqual(tick(0, []), ([], []))
        self.assertEqual(tick(0, [failed, lease], publish={"ran": True, "ok": False, "error": "timed out"}),
                         ([], ["consecutive-shift-failures", "public-publish-failed", "stale-worker-lease"]))
        self.assertEqual(tick(11.9, [failed, radar, lease])[0], [])
        self.assertEqual(tick(12, [failed, radar, lease])[0], ["连续 2 个班次未正常结束"], "nobody but the owner can look now")
        self.assertIn("2026-12-15 14:00", steps()["S1"]["text"])
        self.assertEqual(tick(13, [failed, radar, lease])[0], [], "said once")
        self.assertEqual(tick(14, [lease]), ([], ["public-publish-failed", "stale-worker-lease"]))
        self.assertEqual(steps()["S1"]["status"], "withdrawn", "it runs again before any mail went out")
        self.assertEqual(tick(15, [failed], publish={"ran": True, "ok": True}), ([], ["consecutive-shift-failures"]), "a new failure starts its own half day")
        self.assertEqual(tick(16, [login, failed]), (["登录失效"], ["consecutive-shift-failures", "oauth-expired"]))
        self.assertEqual(mails, [])
        tick(23, [login, failed])  # 13:00 UTC
        self.assertEqual(len(mails), 1)
        self.assertIn("要做的事：重新登录。", mails[0])
        self.assertEqual((tick(35, [login, failed])[0], len(mails)), ([], 1))
        self.assertEqual(tick(36, [], mail={"ok": False, "error": "login refused"}), ([], ["mail-unread"]))
        # A check that could not run says nothing about the scheduler, so its clock goes on.
        down = {"key": "scheduler-down", "title": "调度停了", "body": "x"}
        tick(40, [down])
        self.assertEqual(tick(45, [], checked=False)[1], ["scheduler-down"])
        self.assertEqual(tick(52, [down])[0], ["调度停了"])
        self.assertEqual(tick(53, [])[1], [])

    def test_an_item_to_review_is_asked_while_it_waits_and_never_keeps_the_mail_back(self):
        mailbus, mails, rows = EVENT_LOOP.mailbus, [], [{"action": "submit", "slug": "x", "repo": "o/r", "item": "runs/x", "head_sha": "a" * 40}]
        pathlib.Path(os.environ["FACTORY_MAIL_CONFIG"]).write_text(json.dumps({"address": "owner@example.com", "app_password": "x"}))

        def tick(clock, found):
            hour, minute = clock
            with patch.object(EVENT_LOOP, "now", return_value=dt.datetime(2026, 12, 15, hour, minute, tzinfo=dt.timezone.utc)), \
                    patch.object(mailbus, "_default_smtp_send", lambda c, m: mails.append(m.get_content())), patch.object(EVENT_LOOP, "check_health", return_value=[]), \
                    patch.object(EVENT_LOOP.prereview, "is_required", return_value=True), patch.object(EVENT_LOOP.prereview, "pending_items", side_effect=[found]):
                out = EVENT_LOOP.run_tick(skip_publish=True, logs_dir=self.logs_dir, mail_poller=lambda: {"ok": True}, check_systemd=lambda: {"checked": True, "active": True})
            items = json.loads((self.state_dir / "mail-pending.json").read_text())["items"]
            return [(sid, entry["status"]) for sid, entry in items.items()], out["incidents"]

        self.assertEqual(tick((9, 0), rows), ([("S1", "pending")], []))
        rows = [{**rows[0], "head_sha": "b" * 40}]
        self.assertEqual(tick((9, 15), rows), ([("S1", "withdrawn"), ("S2", "pending")], []), "a new head replaces the old question")
        self.assertEqual(tick((13, 0), ValueError("review.json is broken")), ([("S1", "withdrawn"), ("S2", "asked")], ["mail-unsent"]))
        self.assertEqual(len(mails), 1, "the mail goes out all the same")
        self.assertEqual(tick((13, 15), []), ([("S1", "withdrawn"), ("S2", "asked")], []))
        self.assertEqual(mailbus.open_incidents(), {})

    def test_an_odd_incident_file_stops_nothing(self):
        saved = self.state_dir / EVENT_LOOP.mailbus.INCIDENTS
        saved.parent.mkdir(parents=True, exist_ok=True)
        for text in ("", "[1]", '{"a": 1}', '{"a": {"since": 5, "title": "x"}}', '{"a": {"since": "soon", "title": "x"}}', '{"a": {"title": "x"}}'):
            with self.subTest(text=text):
                saved.write_text(text)
                self.assertEqual(EVENT_LOOP.mailbus.open_incidents(), {})
                lease = {"key": "stale-worker-lease", "title": "租约", "body": "y"}
                self.assertEqual([inc["key"] for inc in EVENT_LOOP.note_incidents([lease], checked=lambda key: True, at=EVENT_LOOP.now())], ["stale-worker-lease"])

    def test_unconfigured_mail_and_publish(self):
        published = []
        out = EVENT_LOOP.run_tick(
            skip_publish=True,
            logs_dir=self.logs_dir,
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
            (root / "factory/core").mkdir(parents=True)
            (root / "factory/core/metrics_site.py").write_text("another page")
            self.assertNotEqual(digest(), first)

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
        self.assertNotIn("digest", json.loads((self.state_dir / "publish-stamp.json").read_text()), "nothing counts as published")


    def test_after_a_timeout_the_page_waits_an_hour_and_then_two(self):
        """While the machine was busy the publish was cut off after 600 s and began again every 15 minutes (27 December)."""
        import subprocess

        start, tries = dt.datetime(2026, 12, 27, 8, 0, tzinfo=dt.timezone.utc), []
        slow = subprocess.TimeoutExpired(cmd=["bin/factory"], timeout=600)
        failed = {"key": EVENT_LOOP.PUBLISH_FAILED}

        def tick(minutes, answer):
            with patch.object(EVENT_LOOP, "now", return_value=start + dt.timedelta(minutes=minutes)), patch.object(EVENT_LOOP, "check_health", return_value=[]), \
                    patch.object(EVENT_LOOP, "run_group", side_effect=lambda *args, **more: tries.append(minutes) or answer()), \
                    patch.dict(EVENT_LOOP.CONFIG, {"public": {"clone": str(self.root / "pub")}}):
                EVENT_LOOP.run_tick(logs_dir=self.logs_dir, mail_poller=lambda: {"ok": True})
            return failed["key"] in EVENT_LOOP.mailbus.open_incidents()

        def cut_off():
            raise slow

        for minutes in range(0, 60 + 120 + 120, 15):
            self.assertTrue(tick(minutes, cut_off), "the incident stays while nothing is published")
        self.assertEqual(tries, [0, 60, 180])
        self.assertFalse(tick(300, lambda: subprocess.CompletedProcess([], 0, "", "")))
        (self.logs_dir / "suite.json").write_text("{}")
        with patch.object(EVENT_LOOP, "compute_publish_digest", return_value="new"):
            tick(315, cut_off)
            tick(360, cut_off)
            tick(375, cut_off)
        self.assertEqual(tries, [0, 60, 180, 300, 315, 375], "after a success it begins with an hour again")

    def test_a_busy_machine_does_not_get_the_public_page_too(self):
        with patch.dict(EVENT_LOOP.CONFIG, {"public": {"clone": str(self.root / "pub")}}), patch.object(EVENT_LOOP.os, "cpu_count", return_value=8), \
                patch.object(EVENT_LOOP, "run_group", side_effect=AssertionError("not started")), patch.object(EVENT_LOOP.os, "getloadavg", return_value=(3.0, 8.5, 9.0)):
            self.assertEqual(EVENT_LOOP.maybe_trigger_publish(logs_dir=self.logs_dir)["reason"], "machine-busy")

    def test_only_a_run_that_reaches_its_end_counts_as_one(self):
        """What the scheduler looks at: on 27 December every run read the mail and then died."""
        stamp = self.state_dir / EVENT_LOOP.mailbus.EVENT_LOOP_RUN
        with patch.object(EVENT_LOOP, "note_incidents", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            EVENT_LOOP.run_tick(skip_publish=True, mail_poller=lambda: {"ok": True})
        EVENT_LOOP.run_tick(dry_run=True, skip_publish=True, mail_poller=lambda: {"ok": True})
        self.assertFalse(stamp.exists())
        EVENT_LOOP.run_tick(skip_publish=True, mail_poller=lambda: {"ok": True})
        self.assertTrue(EVENT_LOOP.parse_iso(json.loads(stamp.read_text())["at"]))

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
