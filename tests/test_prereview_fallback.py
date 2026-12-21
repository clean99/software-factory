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
                patch.object(submit, "email_hitl_block", return_value=None):
            # A feedback run exports FACTORY_SCOPE=feedback, which refuses a new PR before the review gate is reached.
            os.environ.pop("FACTORY_SCOPE", None)
            reason = submit.preconditions(self.fake_item)
        self.assertIsNotNone(reason)
        self.assertIn("pre-submit external review required", reason)


if __name__ == "__main__":
    unittest.main()
