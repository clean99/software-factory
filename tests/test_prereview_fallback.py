"""Unit tests for fallback-model time-window routing and external pre-submit review gate."""
import datetime as dt
import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import Mock, patch

from factory.core import prereview
from factory.oss import submit
from factory.util import CommandError

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("agent_shift_mod", ROOT / "schedule" / "agent-shift.py")
SHIFT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SHIFT)


class FallbackRoutingTests(unittest.TestCase):
    def setUp(self):
        self.spec = {
            "main_model": "opus",
            "subagent_model": "sonnet",
            "zone": "Asia/Singapore",
        }
        # Keep the live shift logs' model hold out of the time-window routing test.
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        holder = patch.object(SHIFT, "logs_dir", return_value=pathlib.Path(temporary.name))
        holder.start()
        self.addCleanup(holder.stop)

    def test_fallback_active_before_deadline_and_reverts_after(self):
        before = dt.datetime(2026, 12, 17, 10, 0, tzinfo=dt.timezone.utc)
        after = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.timezone.utc)
        env_vars = {
            "FACTORY_FALLBACK_MAIN_MODEL": "auto_model/fallback_max",
            "FACTORY_FALLBACK_SMALL_MODEL": "auto_model/fallback_small",
            "FACTORY_FALLBACK_SUBAGENT_MODEL": "auto_model/fallback_sub",
            "FACTORY_FALLBACK_EFFORT": "high",
            "FACTORY_FALLBACK_UNTIL": "2026-12-18T11:00:00Z",
            "FACTORY_ATTRIBUTION_HEADER": "0",
        }
        with patch.dict(os.environ, env_vars, clear=False):
            os.environ.pop("FACTORY_MAIN_MODEL", None)
            # A shift runner exports FACTORY_PRE_SUBMIT_REVIEW; the default under fallback is what is tested here.
            os.environ.pop("FACTORY_PRE_SUBMIT_REVIEW", None)
            m_before = SHIFT.effective_models(self.spec, at=before)
            self.assertTrue(m_before["fallback"])
            self.assertEqual(m_before["main"], "auto_model/fallback_max")
            self.assertEqual(m_before["subagent"], "auto_model/fallback_sub")
            self.assertEqual(m_before["small"], "auto_model/fallback_small")
            self.assertEqual(m_before["effort"], "high")

            with patch.object(SHIFT, "utcnow", return_value=before):
                settings, env = SHIFT.routing(self.spec, 18790)
            self.assertEqual(settings["model"], "auto_model/fallback_max")
            self.assertEqual(settings["effortLevel"], "high")
            self.assertIn("auto_model/fallback_small", settings["availableModels"])
            self.assertEqual(env["ANTHROPIC_MODEL"], "auto_model/fallback_max")
            self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "auto_model/fallback_small")
            self.assertEqual(env["CLAUDE_CODE_ATTRIBUTION_HEADER"], "0")
            self.assertEqual(env["FACTORY_PRE_SUBMIT_REVIEW"], "1")
            self.assertEqual(env["FACTORY_AUTOMATED_SHIFT"], "1")

            # Explicit FACTORY_PRE_SUBMIT_REVIEW=0 lifts the external gate during fallback while keeping fallback routing.
            with patch.dict(os.environ, {"FACTORY_PRE_SUBMIT_REVIEW": "0"}, clear=False):
                _, env_off = SHIFT.routing(self.spec, 19999)
                self.assertEqual(env_off["FACTORY_PRE_SUBMIT_REVIEW"], "0")
                self.assertNotIn("FACTORY_PRE_SUBMIT_REVIEW_UNTIL", env_off)

            m_after = SHIFT.effective_models(self.spec, at=after)
            self.assertFalse(m_after["fallback"])
            self.assertEqual(m_after["subagent"], "sonnet")

            with patch.dict(os.environ, {"FACTORY_SUBAGENT_MODEL": "auto_model/persistent_sub"}, clear=False):
                m_sub = SHIFT.effective_models(self.spec, at=after)
                self.assertFalse(m_sub["fallback"])
                self.assertEqual(m_sub["main"], "opus")
                self.assertEqual(m_sub["subagent"], "auto_model/persistent_sub")
            self.assertEqual(m_after["main"], "opus")
            self.assertEqual(m_after["small"], "haiku")


class SubscriptionTests(unittest.TestCase):
    def test_a_refusal_holds_the_main_model_for_a_while_and_a_newer_notice_counts(self):
        now = SHIFT.utcnow()
        def notice(at, status, hours=100):
            info = {"status": status, "resetsAt": (now + dt.timedelta(hours=hours)).timestamp()}
            return json.dumps({"type": "rate_limit_event", "rate_limit_info": info, "written_at": f"2026-12-25T{at}Z"})
        other = json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}, "written_at": "2026-12-25T09:00:00Z"})
        with tempfile.TemporaryDirectory() as folder, patch.object(SHIFT, "logs_dir", return_value=pathlib.Path(folder)):
            logs = pathlib.Path(folder)
            def held(name, *lines):
                (logs / name).mkdir()
                (logs / name / "transcript.jsonl").write_text("\n".join(["not json rate_limit_event", *lines]) + "\n")
                SHIFT.note_quota(logs, now)
                return [SHIFT.main_model_held(now + dt.timedelta(minutes=minutes)) for minutes in (0, 14, 16)]
            self.assertEqual(held("a", notice("01:00:00", "allowed_warning"), other), [False] * 3, "room is left")
            self.assertEqual(held("b", notice("02:00:00", "rejected", hours=-1)), [False] * 3, "that window is over")
            self.assertEqual(held("c", notice("03:00:00", "rejected"), other), [True, True, False])
            (logs / SHIFT.HOLD_FILE).unlink()
            self.assertEqual(held("d", notice("04:00:00", "allowed")), [False] * 3, "the owner had it reset")

    def test_a_login_ends_the_hold_for_want_of_one(self):
        now = SHIFT.utcnow()
        with tempfile.TemporaryDirectory() as folder, patch.object(SHIFT, "logs_dir", return_value=pathlib.Path(folder)), \
                patch.object(SHIFT, "HOME", pathlib.Path(folder)):
            login = pathlib.Path(folder) / ".claude" / ".credentials.json"
            login.parent.mkdir()
            login.write_text("{}")
            os.utime(login, (now.timestamp() - 60,) * 2)
            SHIFT.hold_main_model(pathlib.Path(folder), now + SHIFT.LOGIN_HOLD, SHIFT.NO_LOGIN)
            self.assertTrue(SHIFT.main_model_held(now), "this login was refused")
            os.utime(login, (now.timestamp() + 60,) * 2)
            self.assertFalse(SHIFT.main_model_held(now))
            SHIFT.hold_main_model(pathlib.Path(folder), now + SHIFT.QUOTA_RETRY, "the subscription's allowance is used up")
            os.utime(login, (now.timestamp() + 120,) * 2)
            self.assertTrue(SHIFT.main_model_held(now), "a new login does not bring the allowance back")


class PreSubmitReviewGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.item_dir = pathlib.Path(self.tmp.name) / "item-1"
        self.item_dir.mkdir(parents=True)
        (self.item_dir / "item.json").write_text(json.dumps({"repo": "org/repo", "branch": "fix-1"}))
        (self.item_dir / "pr.md").write_text("# Fix bug\n\nBody.\n")
        self.fake_item = Mock(dir=self.item_dir, meta={"repo": "org/repo", "branch": "fix-1"})
        self.fake_item.file.side_effect = lambda name: self.item_dir / name
        self.fake_item.head_sha.return_value = "abc123def456"

    def tearDown(self):
        self.tmp.cleanup()

    def test_gate_blocks_until_sha_and_text_bound_approval_exists(self):
        with patch.dict(os.environ, {"FACTORY_PRE_SUBMIT_REVIEW": "1"}, clear=False):
            os.environ.pop("FACTORY_AUTOMATED_SHIFT", None)
            self.assertIsNotNone(prereview.block_reason(self.fake_item, "submit", text_file=self.item_dir / "pr.md"))

            with patch.object(prereview, "Item", return_value=self.fake_item):
                prereview.approve(self.item_dir, "submit", note="reviewed diff and tests")

            self.assertIsNone(prereview.block_reason(self.fake_item, "submit", text_file=self.item_dir / "pr.md"))

            # Modifying pr.md invalidates approval
            (self.item_dir / "pr.md").write_text("# Fix bug\n\nEdited body.\n")
            self.assertIsNotNone(prereview.block_reason(self.fake_item, "submit", text_file=self.item_dir / "pr.md"))

            # Re-approve then move HEAD -> invalidates approval
            with patch.object(prereview, "Item", return_value=self.fake_item):
                prereview.approve(self.item_dir, "submit", note="re-reviewed")
            self.assertIsNone(prereview.block_reason(self.fake_item, "submit", text_file=self.item_dir / "pr.md"))
            self.fake_item.head_sha.return_value = "999888777666"
            self.assertIsNotNone(prereview.block_reason(self.fake_item, "submit", text_file=self.item_dir / "pr.md"))

    def test_automated_shift_cannot_self_approve(self):
        with patch.dict(os.environ, {"FACTORY_AUTOMATED_SHIFT": "1"}, clear=False):
            with self.assertRaises(CommandError):
                prereview.approve(self.item_dir, "submit", note="self-approve attempt")

    def test_time_window_expires_cleanly(self):
        before = dt.datetime(2026, 12, 17, 10, 0, tzinfo=dt.timezone.utc)
        after = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.timezone.utc)
        with patch.dict(os.environ, {"FACTORY_PRE_SUBMIT_REVIEW_UNTIL": "2026-12-18T11:00:00Z"}, clear=False):
            os.environ.pop("FACTORY_PRE_SUBMIT_REVIEW", None)
            self.assertTrue(prereview.is_required(at=before))
            self.assertFalse(prereview.is_required(at=after))

    def test_submit_preconditions_enforce_prereview_gate(self):
        with patch.dict(os.environ, {"FACTORY_PRE_SUBMIT_REVIEW": "1"}, clear=False), \
                patch.object(submit.messages, "held", return_value=None), patch.object(submit, "email_hitl_block", return_value=None):
            # A feedback run exports FACTORY_SCOPE=feedback, which refuses a new PR before the review gate is reached.
            os.environ.pop("FACTORY_SCOPE", None)
            reason = submit.preconditions(self.fake_item)
        self.assertIsNotNone(reason)
        self.assertIn("pre-submit external review required", reason)


if __name__ == "__main__":
    unittest.main()
