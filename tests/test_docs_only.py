"""A branch that changes only documentation records a docs-only red→green exemption the gate recomputes."""
import json
import pathlib
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from support import setup_module
from factory.core import checks, gate, receipts, redgreen, review, verdicts
from factory.util import Item, read_json


TEST_CMD = f"{shlex.quote(sys.executable)} tests/test_lib.py"


def setUpModule():
    setup_module(unittest)


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=Contributor", "-c", "user.email=contributor@users.noreply.github.com",
                           *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name).resolve()
        self.clone = root / "clone"
        files = {"src/lib.py": "VALUE = 'broken'\n", "README.md": "# Library\n", "docs/guide.md": "Guide.\n",
                 "requirements.txt": "click\n", "tests/test_lib.py": "assert open('src/lib.py').read() == \"VALUE = 'fixed'\\n\"\n"}
        for name, text in files.items():
            self.edit(name, text)
        git(self.clone, "init", "-q", "-b", "main")
        git(self.clone, "add", ".")
        git(self.clone, "commit", "-q", "-m", "base")
        git(self.clone, "checkout", "-q", "-b", "contrib/docs")
        self.item_dir = root / "item"
        self.item_dir.mkdir()
        self.meta = {"schema": 2, "repo": "example/repo", "clone": str(self.clone), "branch": "contrib/docs",
                     "stacked_on": "main", "implementer": "builder"}
        self.save()

    def edit(self, name, text):
        path = self.clone / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, **files):
        for name, text in files.items():
            self.edit(name, text)
        git(self.clone, "add", ".")
        git(self.clone, "commit", "-q", "-m", "change")
        return git(self.clone, "rev-parse", "HEAD")

    def save(self):
        (self.item_dir / "item.json").write_text(json.dumps(self.meta))

    @property
    def item(self):
        return Item(self.item_dir)

    def gate_row(self):
        rep = gate.Report()
        item = self.item
        gate.redgreen_checks(item, rep, item.head_sha())
        return next(row for row in rep.rows if row["check"] == "red→green")

    def forge(self, head):
        (self.item_dir / "redgreen.json").write_text(json.dumps(
            {"state": "complete", "kind": "docs-only", "head_sha": head, "docs": ["README.md"], "ok": True}))


class DocsOnly(Fixture):
    def test_pure_docs_diff_records_the_exemption_and_passes_the_gate(self):
        head = self.commit(**{"README.md": "# Library\n\nUsage.\n", "docs/guide.md": "Better guide.\n"})
        for test_cmd in (None, TEST_CMD):
            with self.subTest(test_cmd=test_cmd):
                self.meta["test_cmd"] = test_cmd
                self.save()
                result = redgreen.run(self.item, timeout=60)
                self.assertEqual(result["kind"], "docs-only")
                self.assertTrue(result["ok"])
                self.assertEqual((result["head_sha"], sorted(result["docs"])), (head, ["README.md", "docs/guide.md"]))
                self.assertNotIn("red_exit", result)
                self.assertEqual(read_json(self.item_dir / "redgreen.json"), result)
                row = self.gate_row()
                self.assertTrue(row["ok"], row)
                self.assertIn("docs-only exemption", row["detail"])

    def test_test_files_may_change_alongside_the_docs(self):
        self.commit(**{"README.md": "# Library\n\nUsage.\n", "tests/test_lib.py": "assert True\n"})
        self.assertEqual(redgreen.run(self.item, timeout=60)["kind"], "docs-only")
        self.assertTrue(self.gate_row()["ok"])

    def test_runtime_source_in_the_diff_refuses_a_docs_only_exemption(self):
        head = self.commit(**{"README.md": "# Library\n\nUsage.\n", "src/lib.py": "VALUE = 'fixed'\n"})
        self.forge(head)
        row = self.gate_row()
        self.assertFalse(row["ok"], row)
        self.assertIn("also changes src/lib.py", row["detail"])

    def test_a_build_input_with_a_doc_extension_is_not_documentation(self):
        head = self.commit(**{"README.md": "# Library\n\nUsage.\n", "requirements.txt": "click>=8\n"})
        self.meta["test_cmd"] = TEST_CMD
        self.save()
        with self.assertRaisesRegex(SystemExit, "no non-test source changes"):
            redgreen.run(self.item, timeout=60)
        self.forge(head)
        row = self.gate_row()
        self.assertFalse(row["ok"], row)
        self.assertIn("requirements.txt", row["detail"])
        self.commit(**{"requirements.txt": "click\n", "docs/requirements.txt": "sphinx\n"})
        self.assertEqual(redgreen.run(self.item, timeout=60)["kind"], "docs-only")

    def test_code_under_a_docs_directory_is_not_documentation(self):
        for name in ("src/go/doc/reader.go", "docs/conf.py", "packages/docs/src/server.ts", "docs/package.json",
                     ".changeset/config.json", "docs/Makefile"):
            with self.subTest(name=name):
                head = self.commit(**{"README.md": f"# Library {name}\n", name: f"// {name}\n"})
                self.meta["test_cmd"] = None
                self.save()
                with self.assertRaisesRegex(SystemExit, "needs test_cmd"):
                    redgreen.run(self.item, timeout=60)
                self.forge(head)
                row = self.gate_row()
                self.assertFalse(row["ok"], row)
                self.assertIn(name, row["detail"])
                git(self.clone, "rm", "-q", name)
                git(self.clone, "commit", "-q", "-m", "drop")
        self.commit(**{"docs/img/flow.PNG": "png\n", "docs/guide.adoc": "Guide.\n", ".changeset/quiet-fox.md": "Note.\n"})
        self.assertEqual(redgreen.run(self.item, timeout=60)["kind"], "docs-only")
        self.assertTrue(self.gate_row()["ok"])

    def test_code_under_a_docs_directory_keeps_normal_red_to_green(self):
        head = self.commit(**{"README.md": "# Library\n\nUsage.\n", "apps/docs/lib/check.py": "VALUE = 'fixed'\n"})
        code = "import pathlib; assert pathlib.Path('apps/docs/lib/check.py').read_text() == \"VALUE = 'fixed'\\n\""
        self.meta["test_cmd"] = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
        self.save()
        result = redgreen.run(self.item, timeout=60)
        self.assertNotIn("kind", result)
        self.assertEqual((result["ok"], result["red_exit"], result["green_exit"], result["head_sha"]), (True, 1, 0, head))
        row = self.gate_row()
        self.assertTrue(row["ok"], row)
        self.assertIn("red_exit=1 green_exit=0", row["detail"])

    def test_a_source_file_declared_as_a_test_does_not_make_a_change_docs_only(self):
        head = self.commit(**{"README.md": "# Library\n\nUsage.\n", "src/lib.py": "VALUE = 'fixed'\n"})
        self.meta["test_files"] = ["src/lib.py"]
        for test_cmd, refusal in ((None, "needs test_cmd"), (TEST_CMD, "no non-test source changes")):
            with self.subTest(test_cmd=test_cmd):
                self.meta["test_cmd"] = test_cmd
                self.save()
                with self.assertRaisesRegex(SystemExit, refusal):
                    redgreen.run(self.item, timeout=60)
        self.forge(head)
        row = self.gate_row()
        self.assertFalse(row["ok"], row)
        self.assertIn("also changes src/lib.py", row["detail"])

    def test_exemption_needs_a_full_head_and_a_readable_head(self):
        head = self.commit(**{"README.md": "# Library\n\nUsage.\n"})
        self.forge(head[:1])
        self.assertIn("incomplete", self.gate_row()["detail"])
        self.forge(head)
        self.assertTrue(self.gate_row()["ok"])
        problems = redgreen.exemption_problems(self.item, read_json(self.item_dir / "redgreen.json"), "")
        self.assertEqual(problems, ["cannot recompute the item's diff: its head commit is unavailable"])

    def test_exemption_recorded_before_a_source_commit_stops_passing(self):
        self.commit(**{"README.md": "# Library\n\nUsage.\n"})
        redgreen.run(self.item, timeout=60)
        self.commit(**{"src/lib.py": "VALUE = 'fixed'\n"})
        row = self.gate_row()
        self.assertFalse(row["ok"], row)
        self.assertIn("src/lib.py", row["detail"])

    def test_exemption_is_bound_to_the_head_it_was_recorded_at(self):
        self.commit(**{"README.md": "# Library\n\nUsage.\n"})
        redgreen.run(self.item, timeout=60)
        self.commit(**{"docs/guide.md": "Another guide.\n"})
        row = self.gate_row()
        self.assertFalse(row["ok"], row)
        self.assertIn("not the current head", row["detail"])
        redgreen.run(self.item, timeout=60)
        self.assertTrue(self.gate_row()["ok"])

    def test_incomplete_exemption_or_empty_docs_diff_fails(self):
        head = self.commit(**{"README.md": "# Library\n\nUsage.\n"})
        (self.item_dir / "redgreen.json").write_text(json.dumps({"kind": "docs-only", "head_sha": head, "ok": False}))
        self.assertIn("incomplete", self.gate_row()["detail"])
        self.commit(**{"README.md": "# Library\n"})
        self.forge(git(self.clone, "rev-parse", "HEAD"))
        row = self.gate_row()
        self.assertFalse(row["ok"], row)
        self.assertIn("changes none", row["detail"])

    def test_normal_red_to_green_is_unchanged(self):
        head = self.commit(**{"src/lib.py": "VALUE = 'fixed'\n"})
        self.meta.update(test_cmd=TEST_CMD, test_files=["tests/test_lib.py"])
        self.save()
        result = redgreen.run(self.item, timeout=60)
        self.assertNotIn("kind", result)
        self.assertEqual((result["ok"], result["red_exit"], result["green_exit"], result["head_sha"]), (True, 1, 0, head))
        row = self.gate_row()
        self.assertTrue(row["ok"], row)
        self.assertIn("red_exit=1 green_exit=0", row["detail"])

    def test_branches_without_a_docs_change_still_refuse(self):
        self.commit(**{"tests/test_lib.py": "assert True\n"})
        self.meta["test_cmd"] = TEST_CMD
        self.save()
        with self.assertRaisesRegex(SystemExit, "no non-test source changes"):
            redgreen.run(self.item, timeout=60)
        self.meta["test_cmd"] = None
        self.save()
        with self.assertRaisesRegex(SystemExit, "needs test_cmd"):
            redgreen.run(self.item, timeout=60)
        self.commit(**{"src/lib.py": "VALUE = 'fixed'\n"})
        with self.assertRaisesRegex(SystemExit, "needs test_cmd"):
            redgreen.run(self.item, timeout=60)
        self.assertFalse((self.item_dir / "redgreen.json").exists())

    def test_a_repair_of_the_tests_themselves_reverts_the_test_edits(self):
        head = self.commit(**{"tests/test_lib.py": "assert open('src/lib.py').read() == \"VALUE = 'broken'\\n\"\n"})
        self.meta["test_cmd"] = TEST_CMD
        self.save()
        with self.assertRaisesRegex(SystemExit, "no_test_reason"):
            redgreen.run(self.item)
        self.meta["no_test_reason"] = "the defect is in the test"
        self.save()
        result = redgreen.run(self.item)
        self.assertEqual((result["ok"], result["kind"], result["reverted"], result["head_sha"]),
                         (True, "tests-only", ["tests/test_lib.py"], head))
        self.assertGreater(result["red_exit"], 0)
        self.assertEqual(git(self.clone, "status", "--porcelain"), "")
        self.assertEqual(receipts.redgreen_command(self.item)[0], receipts.scrub_home(TEST_CMD))

    def test_test_edits_that_pass_on_the_base_prove_nothing(self):
        git(self.clone, "checkout", "-q", "main")
        self.commit(**{"tests/test_lib.py": "assert True\n"})
        git(self.clone, "checkout", "-q", "-B", "contrib/docs")
        self.commit(**{"tests/test_lib.py": "assert 1\n"})
        self.meta.update(test_cmd=TEST_CMD, no_test_reason="the defect is in the test")
        self.save()
        result = redgreen.run(self.item)
        self.assertEqual((result["ok"], result["red_exit"], result["reverted"]), (False, 0, ["tests/test_lib.py"]))

    def test_only_edits_of_existing_tests_repair_the_tests(self):
        self.meta.update(test_cmd=TEST_CMD, no_test_reason="the defect is in the test",
                         test_files=["src/lib.py", "tests/test_lib.py"])
        self.save()
        repair = {"tests/test_lib.py": "assert True\n"}
        for name, files in {"added test": {**repair, "tests/test_new.py": "assert True\n"},
                            "source declared as a test": {**repair, "src/lib.py": "VALUE = 'fixed'\n"},
                            "build input": {**repair, "requirements.txt": "click>=8\n"}}.items():
            with self.subTest(name):
                git(self.clone, "reset", "-q", "--hard", "main")
                self.commit(**files)
                with self.assertRaisesRegex(SystemExit, "no non-test source changes"):
                    redgreen.run(self.item)
        with self.subTest("removed test"):
            git(self.clone, "reset", "-q", "--hard", "main")
            git(self.clone, "rm", "-q", "tests/test_lib.py")
            git(self.clone, "commit", "-q", "-m", "remove")
            with self.assertRaisesRegex(SystemExit, "no non-test source changes"):
                redgreen.run(self.item)

    def test_no_test_reason_and_missing_proof_keep_their_rows(self):
        self.commit(**{"src/lib.py": "VALUE = 'fixed'\n"})
        row = self.gate_row()
        self.assertEqual((row["ok"], row["detail"]), (False, "never run"))
        self.meta["no_test_reason"] = "Only a default value changes."
        self.save()
        row = self.gate_row()
        self.assertTrue(row.get("warn"), row)


class CoordinatorDocsOnly(Fixture):
    """The coordinator owes no red-to-green rerun for a docs-only exemption that holds."""

    def coordinator(self):
        item = self.item
        item.file("pr.md").write_text("Document the supported input.\n")
        item.file("coordinator-review.json").write_text(json.dumps({
            "head": item.head_sha(), "pr_sha256": verdicts.pr_sha256(item), "reruns": [],
            "read": dict.fromkeys(("diff", "tests", "pr_text", "demand"), True),
            "counterexample": {"what": "Render the guide's example.", "receipt": "counter"}, "verdict": "ship"}))
        counter = {"id": "counter", "argv": ["python", "render.py"], "cwd": str(self.clone), "cwd_head": item.head_sha(),
                   "head_before": item.head_sha(), "head_after": item.head_sha(), "tracked_dirty_before": False,
                   "tracked_dirty_after": False, "clean": True, "exit": 0}
        with patch.object(review, "validate_review", return_value=[]), \
                patch.object(review.receipts, "get", side_effect=lambda item, rid: counter if rid == "counter" else None), \
                patch.object(review.receipts, "valid", return_value=True), \
                patch.object(review.receipts, "load", return_value=[counter]):
            return review.validate_coordinator(item)

    def test_valid_exemption_replaces_the_red_to_green_rerun(self):
        self.commit(**{"README.md": "# Library\n\nUsage.\n"})
        problems = self.coordinator()
        self.assertTrue(any("red-to-green test command" in problem for problem in problems), problems)
        redgreen.run(self.item, timeout=60)
        self.assertEqual(self.coordinator(), [])

    def test_exemption_on_a_runtime_diff_is_a_coordinator_problem(self):
        head = self.commit(**{"README.md": "# Library\n\nUsage.\n", "src/lib.py": "VALUE = 'fixed'\n"})
        self.forge(head)
        problems = self.coordinator()
        self.assertTrue(any("Repair redgreen.json" in problem and "src/lib.py" in problem for problem in problems), problems)


class ReceiptsDocsOnly(Fixture):
    """A docs-only exemption has no regression command, so the required checks need not carry one."""

    def verify(self):
        item = self.item
        rep = gate.Report()
        checks.verify_receipts(item, rep)
        return next(row for row in rep.rows if row["check"] == "verify-receipts")

    def require_lint(self):
        argv = [sys.executable, "-c", "import json"]
        self.meta["required_checks"] = [{"label": "lint", "argv": argv, "cwd": "."}]
        self.save()
        self.assertEqual(receipts.run_cmd(self.item, argv, cwd=".", label="lint")["exit"], 0)

    def test_docs_and_test_diff_passes_without_no_test_reason(self):
        self.commit(**{"README.md": "# Library\n\nUsage.\n", "tests/test_lib.py": "assert True\n"})
        self.assertEqual(redgreen.run(self.item, timeout=60)["kind"], "docs-only")
        self.require_lint()
        self.assertNotIn("no_test_reason", self.meta)
        row = self.verify()
        self.assertTrue(row["ok"], row)

    def test_forged_exemption_on_a_runtime_diff_still_needs_the_regression_command(self):
        head = self.commit(**{"README.md": "# Library\n\nUsage.\n", "src/lib.py": "VALUE = 'fixed'\n",
                              "tests/test_lib.py": "assert True\n"})
        self.forge(head)
        self.require_lint()
        row = self.verify()
        self.assertFalse(row["ok"], row)
        self.assertIn("Run bin/factory redgreen first", row["detail"])

    def test_exemption_recorded_before_a_source_commit_needs_the_regression_command(self):
        self.commit(**{"README.md": "# Library\n\nUsage.\n", "tests/test_lib.py": "assert True\n"})
        redgreen.run(self.item, timeout=60)
        self.commit(**{"src/lib.py": "VALUE = 'fixed'\n"})
        self.require_lint()
        row = self.verify()
        self.assertFalse(row["ok"], row)
        self.assertIn("Run bin/factory redgreen first", row["detail"])


if __name__ == "__main__":
    unittest.main()
