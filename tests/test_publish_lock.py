"""One public snapshot publication at a time under publish.lock, and never while a run still holds its locks: the
post-shift refresh starts after the run released active.lock and runner.lock, and skips at once when another
publication holds publish.lock."""
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from support import setup_module
from factory import cli
from factory.core import leases, public, shiftlock

SPEC = importlib.util.spec_from_file_location("agent_shift_publish_lock", ROOT / "schedule" / "agent-shift.py")
agent_shift = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(agent_shift)


def setUpModule():
    setup_module(unittest)


class Isolated(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = pathlib.Path(temporary.name)
        self.lock = self.root / "leases" / "publish.lock"
        environment = patch.dict(os.environ, {"FACTORY_PUBLISH_LOCK": str(self.lock)})
        environment.start()
        self.addCleanup(environment.stop)

    def assert_free(self):
        with public.publish_lock():
            pass


class PublishLock(Isolated):
    def test_the_lock_lives_with_the_leases_unless_overridden(self):
        self.assertEqual(public.publish_lock_path(), self.lock)
        with patch.dict(os.environ, {"FACTORY_LEASE_DIR": str(self.root / "elsewhere")}):
            os.environ.pop("FACTORY_PUBLISH_LOCK")
            self.assertEqual(public.publish_lock_path(), self.root / "elsewhere" / "publish.lock")
            self.assertEqual(public.publish_lock_path(), leases.directory() / "publish.lock")

    def test_a_held_lock_refuses_a_second_holder_at_once_and_is_released_on_exit(self):
        with public.publish_lock():
            started = time.monotonic()
            with self.assertRaises(BlockingIOError), public.publish_lock():
                pass
            self.assertLess(time.monotonic() - started, 5)
        self.assert_free()

    def cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.main(["public", *args])
        return code, json.loads(output.getvalue())

    def test_cli_publish_holds_the_lock_for_the_whole_publication(self):
        def publish(clone, **options):
            with self.assertRaises(BlockingIOError), public.publish_lock():
                pass
            return {"ok": True, "changed": False, "commit": None, "pushed": False, "findings": []}

        with patch.object(public, "publish", side_effect=publish) as run:
            self.assertEqual(self.cli("publish", "--clone", str(self.root / "clone"))[0], 0)
        run.assert_called_once()
        self.assert_free()

    def test_cli_publish_refuses_without_waiting_while_another_publication_runs(self):
        with patch.object(public, "publish") as run, public.publish_lock():
            started = time.monotonic()
            code, result = self.cli("publish", "--clone", str(self.root / "clone"))
            self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(code, public.BUSY)
        self.assertEqual(result, {"ok": False, "busy": True, "findings": ["another public publish holds publish.lock"]})
        run.assert_not_called()

    def test_dry_run_and_export_write_nothing_public_and_do_not_need_the_lock(self):
        with patch.object(public, "build", return_value={"ok": True}), \
                patch.object(public, "snapshot_plan", return_value={"ok": True}), public.publish_lock():
            self.assertEqual(self.cli("publish", "--dry-run")[0], 0)
            self.assertEqual(self.cli("export", "--out", str(self.root / "export"))[0], 0)


class PostShiftRefresh(Isolated):
    def setUp(self):
        super().setUp()
        self.logs = self.root / "logs"
        self.logs.mkdir()
        self.now = dt.datetime.fromisoformat("2026-12-15T13:50:00+08:00")
        self.config = agent_shift.load_schedule(environ={})
        self.published = []
        for mocker in (patch.object(shiftlock, "ROOT", self.root),
                       patch.object(shiftlock, "now", side_effect=lambda: self.now),
                       patch.object(agent_shift, "ROOT", self.root),
                       patch.object(agent_shift, "utcnow", side_effect=lambda: self.now),
                       patch.object(agent_shift, "logs_dir", return_value=self.logs),
                       patch.object(agent_shift, "load_schedule", side_effect=lambda *a, **k: self.config),
                       patch.object(agent_shift, "load_config", return_value={"public": {"clone": "public-clone"}}),
                       patch.object(agent_shift, "github_paused_until", return_value=None),
                       patch.object(agent_shift, "radar_pass", __name__="radar_pass", return_value={"ok": True, "owed": {}}),
                       patch.object(agent_shift, "later_pass", __name__="later_pass", return_value={"ok": True, "owed": {}}),
                       patch.object(agent_shift, "notify")):
            mocker.start()
            self.addCleanup(mocker.stop)

    def run_shift(self, name, minutes, spec, kind, key, slot, **extra):
        """Holds runner.lock like the real runner and saves a summary that owes the public refresh."""
        out = self.logs / name
        out.mkdir(parents=True, exist_ok=True)
        with agent_shift.file_lock(out / "runner.lock"):
            with self.assertRaises(BlockingIOError), agent_shift.file_lock(agent_shift.active_lock(self.logs, kind)):
                pass
            summary = {"name": name, "kind": kind, "run_key": key, "status": "exited 0", "reason": "", "attempts": [0],
                       "final": "", "public_refresh": dict(agent_shift.PUBLISH_OWED)}
            agent_shift.write_json(out / "summary.json", summary)
        return summary

    def publish(self, command, **options):
        """The publish command, observed while it runs: the run has ended and released both of its locks."""
        self.assertIn("publish", command)
        name = next(path.parent.name for path in self.logs.glob("*/summary.json"))
        for path in (self.logs / "active.lock", self.logs / name / "runner.lock"):
            with agent_shift.file_lock(path):
                pass
        self.assertIsNone(agent_shift.busy_reason(self.logs, kind="daily"))
        record, = agent_shift.read_records(self.logs)
        self.assertEqual(record["status"], "finished")
        self.published.append(command)
        return Mock(returncode=0, stdout=json.dumps({"ok": True, "changed": True, "commit": "a" * 40, "pushed": True}))

    def summary(self, name):
        return json.loads((self.logs / name / "summary.json").read_text())

    def test_run_command_publishes_after_the_run_released_active_and_runner_locks(self):
        with patch.object(agent_shift, "run_shift", side_effect=self.run_shift), \
                patch.object(agent_shift, "run_group", side_effect=self.publish), \
                patch.object(sys, "argv", ["agent-shift.py", "run", "--kind", "daily"]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(agent_shift.main(), 0)
        self.assertEqual(len(self.published), 1)
        refreshed = {"ok": True, "changed": True, "commit": "a" * 40, "pushed": True}
        self.assertEqual(json.loads(output.getvalue())["public_refresh"], refreshed)
        self.assertEqual(self.summary("auto-daily-2026-12-15-1343")["public_refresh"], refreshed)
        self.assert_free()

    def test_daemon_publishes_on_its_own_worker_so_the_group_is_free_for_the_next_run(self):
        agent_shift.atomic_json(self.logs / "scheduler-state.json", {"daily": "2026-12-15T13:40:00+08:00",
                                                                      "weekly": self.now.isoformat(),
                                                                      "feedback": "2026-12-15T13:40:00+08:00"})
        pools, submitted = [], []

        class EndLoop(Exception):
            pass

        class ImmediatePool:
            def __init__(self, **kwargs):
                pools.append(self)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def submit(self, function, *args):
                submitted.append((pools.index(self), function.__name__))
                result = agent_shift.concurrent.futures.Future()
                result.set_result(function(*args))
                return result

        with patch.object(agent_shift, "run_shift", side_effect=self.run_shift), \
                patch.object(agent_shift, "run_group", side_effect=self.publish), \
                patch.object(agent_shift.concurrent.futures, "ThreadPoolExecutor", ImmediatePool), \
                patch.object(agent_shift.time, "sleep", side_effect=[None, EndLoop]):
            with self.assertRaises(EndLoop):
                agent_shift.daemon()
        self.assertEqual(submitted, [(0, "execute_claim"), (2, "radar_pass"), (1, "publish_after"), (2, "later_pass")])
        self.assertEqual(len(self.published), 1)
        self.assertTrue(self.summary("auto-daily-2026-12-15-1343")["public_refresh"]["pushed"])

    def test_a_held_publish_lock_skips_the_refresh_without_waiting(self):
        record = agent_shift.claim(self.logs, "daily", agent_shift.slot_at(self.now, self.config["kinds"]["daily"]), self.now)
        with patch.object(agent_shift, "run_shift", side_effect=self.run_shift), \
                patch.object(agent_shift, "run_group") as command:
            summary = agent_shift.execute_claim(self.logs, record, self.config)
            with public.publish_lock():
                started = time.monotonic()
                summary = agent_shift.publish_after(self.logs, summary)
                self.assertLess(time.monotonic() - started, 5)
        command.assert_not_called()
        skipped = {"ok": True, "skipped": "publish in progress"}
        self.assertEqual(summary["public_refresh"], skipped)
        self.assertEqual(self.summary(record["name"])["public_refresh"], skipped)
        agent_shift.notify.assert_not_called()

    def test_a_publication_that_lost_the_race_for_the_lock_is_a_skip_not_a_failure(self):
        busy = Mock(returncode=public.BUSY, stdout=json.dumps({"ok": False, "busy": True}), stderr="")
        with patch.object(agent_shift, "run_group", return_value=busy):
            self.assertEqual(agent_shift.refresh_public(self.logs / "current"), {"ok": True, "skipped": "publish in progress"})

    def test_summaries_that_owe_nothing_are_left_alone(self):
        with patch.object(agent_shift, "refresh_public") as refresh:
            for summary in ({"status": "already claimed"}, {"public_refresh": {"ok": True, "skipped": "no session launched"}}):
                self.assertIs(agent_shift.publish_after(self.logs, summary), summary)
        refresh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
