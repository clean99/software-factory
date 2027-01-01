"""rerun-adjudication.json kinds beyond env isolation: base-flaky and workspace-hygiene."""
import hashlib
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from support import answered, answers, setup_module
from factory.core import review, verdicts
from factory.util import CommandError, Item


OTHER = "d" * 40
TEST = "tests.test_parser.ParserTest.test_truncated"
SUITE = ["python", "-m", "unittest", "discover", "-s", "tests"]


def setUpModule():
    setup_module(unittest)


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=Contributor", "-c", "user.email=contributor@users.noreply.github.com",
                           *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Adjudication(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name).resolve()
        self.clone = self.root / "clone"
        self.clone.mkdir()
        git(self.clone, "init", "-q", "-b", "main")
        (self.clone / "src").mkdir()
        (self.clone / "src" / "parser.py").write_text("def parse(text):\n    return text\n")
        (self.clone / ".gitignore").write_text("dist/\n")
        git(self.clone, "add", ".")
        git(self.clone, "commit", "-q", "-m", "base")
        self.base = git(self.clone, "rev-parse", "HEAD")
        git(self.clone, "checkout", "-q", "-b", "contrib/fix")
        (self.clone / "src" / "parser.py").write_text("def parse(text):\n    return text.strip()\n")
        git(self.clone, "commit", "-q", "-am", "fix")
        self.head = git(self.clone, "rev-parse", "HEAD")
        (self.clone / "dist").mkdir()
        (self.clone / "dist" / "parser.js").write_text("stale build\n")

        self.item_dir = self.root / "item"
        self.item_dir.mkdir()
        self.write("item.json", {"schema": 2, "repo": "example/repo", "clone": str(self.clone), "branch": "contrib/fix",
                                 "implementer": "builder", "test_cmd": "python -m unittest tests.test_parser"})
        self.item = Item(self.item_dir)
        self.item.file("pr.md").write_text("Fix supported parser input.\n\nFixes #1\n")
        self.store = {}
        self.receipt("test", ["python", "-m", "unittest", "tests.test_parser"])
        self.receipt("test-rerun", self.store["test"]["argv"], rerun_of="test", match={"exit": True, "output": True})
        self.receipt("suite", SUITE)
        self.receipt("suite-rerun", SUITE, rerun_of="suite", exit=1, match={"exit": False, "output": False},
                     log_tail=[f"FAIL: test_truncated ({TEST})", "FAILED (failures=1)"])
        self.receipt("suite-pass", SUITE, rerun_of="suite", match={"exit": True, "output": False})
        self.receipt("counter", ["python", "probe-truncated.py"])
        self.item.meta["required_checks"] = [{"label": "regression", "argv": self.store["test"]["argv"], "cwd": "."},
                                             {"label": "suite", "argv": SUITE, "cwd": "."}]
        self.write("item.json", self.item.meta)
        self.write("redgreen.json", {"cmd": self.item.meta["test_cmd"], "cwd": ".", "head_sha": self.head, "ok": True})
        pr_sha = verdicts.pr_sha256(self.item)
        self.review = {"reviewer": "independent-reader", "head": self.head, "pr_sha256": pr_sha,
                       "obligations": [{"class": row["id"], "applies": False, "why": "The parser change does not reach it.",
                                        "receipts": []} for row in review.classes()], "findings": [], "verdict": "ship"}
        self.coordinator = {"head": self.head, "pr_sha256": pr_sha, "reviewer": "coordinator lead",
                            "read": dict.fromkeys(("diff", "tests", "pr_text", "demand"), True),
                            "reruns": ["test-rerun", "suite-rerun", "suite-pass"],
                            "counterexample": {"what": "Check a truncated token at the input boundary.", "receipt": "counter"},
                            "verdict": "ship"}
        answered(self.review, lambda rid, argv, **fields: self.receipt(rid, argv, at=fields.pop("cwd_head", None), **fields), self.base)
        answers(self.review, self.coordinator)
        self.addCleanup(patch.stopall)
        patch("factory.core.clones.ensure").start()
        patch.object(Item, "head_sha", return_value=self.head).start()
        self.merge_base = patch.object(Item, "merge_base", return_value=self.base).start()
        patch.object(verdicts, "bound", side_effect=lambda item, head, sha: head.startswith(sha)).start()
        patch.object(review.receipts, "load", side_effect=lambda item: list(self.store.values())).start()
        patch.object(review.receipts, "get", side_effect=lambda item, rid: self.store.get(rid)).start()
        patch.object(review.receipts, "valid", side_effect=lambda row: row.get("valid") is True).start()

    def write(self, name, data):
        (self.item_dir / name).write_text(json.dumps(data))

    def receipt(self, rid, argv, *, at=None, **fields):
        at = at or self.head
        self.store[rid] = {"id": rid, "argv": argv, "cwd": str(self.clone), "cwd_head": at, "item_head": self.head,
                           "head_before": at, "head_after": at, "tracked_dirty_before": False,
                           "tracked_dirty_after": False, "clean": True, "exit": 0, "valid": True, **fields}
        return self.store[rid]

    def adjudicate(self, **fields):
        self.adjudication = {"reviewer": "fresh diagnosis reviewer", "head": self.head, "verdict": "independent-of-change",
                             "cause": "The parser suite fails on the base commit too.", "reruns": ["suite-rerun"], **fields}

    def flaky(self, **fields):
        self.receipt("base-failure", SUITE, at=self.base, exit=1, log_tail=[f"FAIL: test_truncated ({TEST})"])
        self.receipt("isolated-pass", ["python", "-m", "unittest", TEST])
        self.receipt("full-pass", SUITE)
        self.adjudicate(**{"kind": "base-flaky", "test": TEST, "base_failure": "base-failure", "isolated_pass": "isolated-pass",
                                         "full_pass": "full-pass", **fields})

    def hygiene(self, **fields):
        self.receipt("clean-pass", SUITE)
        self.adjudicate(**{"kind": "workspace-hygiene", "cleaned": ["dist/", "node_modules/.cache"], "clean_pass": "clean-pass",
                                                **fields})

    def problems(self):
        self.write("review.json", self.review)
        self.write("coordinator-review.json", self.coordinator)
        self.write(review.ADJUDICATION, self.adjudication)
        return review.validate_coordinator(self.item)

    def assertRefused(self, text):
        problems = self.problems()
        self.assertTrue(any(text in problem for problem in problems), problems)
        # A refused adjudication excuses nothing: the failed rerun still forces fix-needed.
        self.assertTrue(any("verdict: fix-needed" in problem for problem in problems), problems)


class BaseFlaky(Adjudication):
    def test_full_evidence_lets_the_failed_rerun_stand_without_fix_needed(self):
        self.flaky()
        self.assertEqual(self.problems(), [])
        self.assertIn("suite-rerun", self.coordinator["reruns"])
        self.item.file(review.ADJUDICATION).unlink()
        problems = review.validate_coordinator(self.item)
        self.assertTrue(any("verdict: fix-needed" in problem for problem in problems), problems)

    def test_unknown_or_malformed_kind_is_refused(self):
        for kind in ("network", "", ["base-flaky"], None):
            with self.subTest(kind=kind):
                self.flaky(kind=kind)
                self.assertRefused("is not a kind of adjudication")

    def test_the_named_test_must_be_what_failed(self):
        self.flaky(test="")
        self.assertRefused("rerun-adjudication.test: the identifier")
        self.flaky(test="tests.test_parser.ParserTest.test_other")
        self.assertRefused("adjudicate the failure that happened")

    def test_a_name_the_failed_command_itself_contains_is_refused(self):
        # A runner name or the failed command would let the isolated pass be the full suite again.
        for test in ("unittest", "tests", "discover"):
            with self.subTest(test=test):
                self.flaky(test=test)
                self.store["isolated-pass"]["argv"] = SUITE
                self.store["base-failure"]["log_tail"].append(test)
                self.store["suite-rerun"]["log_tail"].append(test)
                self.assertRefused("its command does not; adjudicate the failure that happened")
        self.flaky()
        self.store["suite-rerun"]["argv"] = self.store["suite"]["argv"] = SUITE + [TEST]
        self.store["full-pass"]["argv"] = SUITE + [TEST]
        self.assertRefused("its command does not; adjudicate the failure that happened")

    def test_test_named_only_in_the_full_log_counts_while_the_log_matches_its_hash(self):
        self.flaky()
        self.store["suite-rerun"]["log_tail"] = ["FAILED (failures=1)"]
        self.assertRefused("adjudicate the failure that happened")
        log = f"FAIL: test_truncated ({TEST})\nFAILED (failures=1)\n".encode()
        self.item.file("receipts").mkdir()
        self.item.file("receipts/suite-rerun.log").write_bytes(log)
        self.store["suite-rerun"]["log_sha256"] = hashlib.sha256(log).hexdigest()
        self.assertEqual(self.problems(), [])
        self.store["suite-rerun"]["log_sha256"] = hashlib.sha256(b"edited").hexdigest()
        self.assertRefused("adjudicate the failure that happened")

    def test_base_failure_must_fail_the_same_test_on_the_clean_base(self):
        cases = (
            ({"valid": False}, "valid receipt for rerun-adjudication.base_failure"),
            ({"exit": 0}, "base_failure: a failing receipt at the item's base commit"),
            ({"exit": "1"}, "base_failure: a failing receipt at the item's base commit"),
            ({"cwd_head": self.head, "head_before": self.head, "head_after": self.head}, "base_failure: a failing receipt"),
            ({"cwd_head": OTHER, "head_before": OTHER, "head_after": OTHER}, "base_failure: a failing receipt"),
            ({"log_tail": ["FAIL: test_other"]}, "base_failure: a failing receipt"),
            ({"clean": False, "tracked_dirty_after": True}, "For rerun-adjudication.base_failure, commit or revert"),
        )
        for fields, text in cases:
            with self.subTest(fields=fields):
                self.flaky()
                self.store["base-failure"].update(fields)
                self.assertRefused(text)
        self.flaky(base_failure="missing")
        self.assertRefused("valid receipt for rerun-adjudication.base_failure")

    def test_base_failure_naming_the_test_in_its_argv_is_enough(self):
        self.flaky()
        self.store["base-failure"].update(argv=["python", "-m", "unittest", TEST], log_tail=[])
        self.assertEqual(self.problems(), [])

    def test_an_unreadable_base_commit_refuses(self):
        self.flaky()
        self.merge_base.side_effect = CommandError("item branch is unavailable")
        self.assertRefused("Restore the item's clone")

    def test_isolated_pass_must_run_the_test_alone_and_pass_at_the_head(self):
        cases = (
            ({"exit": 1}, "isolated_pass: a receipt at the head whose argv runs"),
            ({"exit": False}, "isolated_pass: a receipt at the head whose argv runs"),
            ({"argv": SUITE}, "isolated_pass: a receipt at the head whose argv runs"),
            ({"cwd_head": OTHER, "head_before": OTHER, "head_after": OTHER}, "isolated_pass whose cwd_head matches"),
            ({"clean": False}, "For rerun-adjudication.isolated_pass, commit or revert"),
        )
        for fields, text in cases:
            with self.subTest(fields=fields):
                self.flaky()
                self.store["isolated-pass"].update(fields)
                self.assertRefused(text)
        self.flaky(isolated_pass="missing")
        self.assertRefused("valid receipt for rerun-adjudication.isolated_pass")

    def test_full_pass_must_be_the_unchanged_command_passing_on_the_clean_head(self):
        cases = (
            ({"exit": 1}, "full_pass: the unchanged command of suite-rerun"),
            ({"argv": SUITE[:-1] + ["tests/parser"]}, "full_pass: the unchanged command of suite-rerun"),
            ({"cwd": str(self.root / "elsewhere")}, "full_pass: the unchanged command of suite-rerun"),
            ({"cwd_head": OTHER, "head_before": OTHER, "head_after": OTHER}, "full_pass whose cwd_head matches"),
            ({"clean": False, "tracked_dirty_before": True}, "For rerun-adjudication.full_pass, commit or revert"),
            ({"head_after": OTHER}, "For rerun-adjudication.full_pass, commit or revert"),
        )
        for fields, text in cases:
            with self.subTest(fields=fields):
                self.flaky()
                self.store["full-pass"].update(fields)
                self.assertRefused(text)
        for value in ("missing", None, []):
            with self.subTest(full_pass=value):
                self.flaky(full_pass=value)
                self.assertRefused("valid receipt for rerun-adjudication.full_pass")

    def test_common_fields_still_apply(self):
        for fields, text in (({"head": OTHER}, "rerun-adjudication.head"),
                             ({"verdict": "not-established"}, "verdict is not independent-of-change"),
                             ({"reruns": []}, "Add suite-rerun to rerun-adjudication.reruns"),
                             ({"cause": ""}, "rerun-adjudication.cause"),
                             ({"reviewer": "Coordinator Lead"}, "cannot adjudicate its own reruns")):
            with self.subTest(fields=fields):
                self.flaky(**fields)
                self.assertRefused(text)


class WorkspaceHygiene(Adjudication):
    def test_cleaned_untracked_paths_and_a_clean_pass_are_accepted(self):
        self.hygiene()
        self.assertEqual(self.problems(), [])

    def test_cleaned_list_must_be_present_and_non_empty(self):
        for value in (None, [], "dist/", ["dist/", ""], [3]):
            with self.subTest(cleaned=value):
                self.hygiene(cleaned=value)
                self.assertRefused("rerun-adjudication.cleaned: the untracked or ignored generated paths")

    def test_paths_must_stay_inside_the_checkout(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.clone / "linked").symlink_to(outside)
        for path in ("/tmp/dist", "~/dist", "../dist", "dist/../../x", ".git/index", "./.git", ".", "./", "linked/out"):
            with self.subTest(path=path):
                self.hygiene(cleaned=["dist/", path])
                self.assertRefused("paths relative to the checkout, inside it and outside .git")

    def test_tracked_paths_are_refused(self):
        for path in ("src/parser.py", "src", ".gitignore"):
            with self.subTest(path=path):
                self.hygiene(cleaned=["dist/", path])
                self.assertRefused("names files the head tracks")

    def test_glob_characters_are_read_literally(self):
        self.hygiene(cleaned=["*"])
        self.assertEqual(self.problems(), [])

    def test_unreadable_checkout_refuses(self):
        self.hygiene()
        with patch.object(review, "run", side_effect=OSError("git missing")):
            self.assertRefused("Restore the item's clone so rerun-adjudication.cleaned can be checked")

    def test_clean_pass_must_be_the_unchanged_command_at_the_head(self):
        cases = (
            ({"exit": 2}, "clean_pass: the unchanged command of suite-rerun"),
            ({"argv": ["python", "-m", "pytest"]}, "clean_pass: the unchanged command of suite-rerun"),
            ({"cwd_head": OTHER, "head_before": OTHER, "head_after": OTHER}, "clean_pass whose cwd_head matches"),
            ({"clean": False, "tracked_dirty_after": True}, "For rerun-adjudication.clean_pass, commit or revert"),
            ({"valid": False}, "valid receipt for rerun-adjudication.clean_pass"),
        )
        for fields, text in cases:
            with self.subTest(fields=fields):
                self.hygiene()
                self.store["clean-pass"].update(fields)
                self.assertRefused(text)
        self.hygiene(clean_pass="missing")
        self.assertRefused("valid receipt for rerun-adjudication.clean_pass")

    def test_adjudication_bound_to_another_head_is_refused(self):
        self.hygiene(head=OTHER)
        self.assertRefused("rerun-adjudication.head bound to the current item head")


if __name__ == "__main__":
    unittest.main()
