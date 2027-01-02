"""The review by another model: only its recorded session counts (owner, 2026-12-27)."""
import argparse
import contextlib
import io
import json
import os
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from support import recorded_review, setup_module
from test_findings import Case
from factory import cli
from factory.core import clones, gate, leases, nextaction, provenance, receipts, review, reviewer, reviewrun, verdicts
from factory.util import read_json

SOL, OPUS, DEEPSEEK = "claude-gpt-6-2-sol-ap-max[1m]", "opus", "claude-deepseek-v4-1-flash-1214-ap-max[1m]"
VALID = receipts.valid
# A stand-in for the program: it answers as MODEL and does what the next step of the plan says.
CLAUDE = """#!/usr/bin/env python3
import json, os, pathlib, sys
folder = pathlib.Path(os.environ["FAKE"])
prompt = sys.stdin.read()
runs = len(list(folder.glob("prompt-*")))
(folder / f"prompt-{runs + 1}").write_text(prompt)
(folder / "environment").write_text(json.dumps(dict(os.environ)))
(folder / "arguments").write_text(json.dumps(sys.argv))
step = json.loads((folder / "plan.json").read_text())[runs]
if step.get("model"):
    print(json.dumps({"type": "assistant", "session_id": f"session-{runs + 1}", "message": {"role": "assistant", "model": step["model"], "content": []}}))
for name, text in step.get("write", {}).items():
    pathlib.Path(name).write_text(text)
sys.exit(step.get("exit", 0))
"""


def setUpModule():
    setup_module(unittest)


class RunCase(Case):
    def setUp(self):
        super().setUp()
        for mocker in (patch.object(reviewrun, "missing", recorded_review.missing), patch.object(reviewrun, "problem", recorded_review.problem),
                       patch.object(receipts, "valid", side_effect=lambda row: VALID(row) if isinstance(row, dict) and "part" in row else bool(row)),
                       patch.object(clones, "ensure"), patch.object(reviewrun.timeline, "mark"), patch.object(reviewer, "answers", return_value=False),
                       patch("factory.core.briefs.compose", return_value="BRIEF of the reviewer")):
            mocker.start()
            self.addCleanup(mocker.stop)
        self.addCleanup(reviewer.path().unlink, missing_ok=True)
        self.fake = self.root / "fake"
        self.fake.mkdir()
        (self.fake / "claude").write_text(CLAUDE)
        (self.fake / "claude").chmod(0o755)
        environment = patch.dict(os.environ, FAKE=str(self.fake), PATH=f"{self.fake}:{os.environ['PATH']}", ANTHROPIC_BASE_URL="http://router.example")
        environment.start()
        self.addCleanup(environment.stop)
        self.review.pop("protocol")
        self.review["pr_sha256"] = verdicts.pr_text_sha256(self.item)
        self.authors((OPUS, "implement"))

    def authors(self, *rows):
        self.write("provenance.json", [{"role": role, "agent": f"agent-{role}", "model": model, "wrote": [self.head]} for model, role in rows])

    def plan(self, *steps):
        (self.fake / "plan.json").write_text(json.dumps(steps))

    def writes(self, data=None, name="review.json"):
        return {str(self.item.file(name)): json.dumps(data or self.review)}

    def prompts(self):
        return [path.read_text() for path in sorted(self.fake.glob("prompt-*"))]

    def run_review(self, *options):
        """The command, with the detached half run at once in this process."""
        def start(item, part, kind, holder, note):
            args = argparse.Namespace(supervise=str(self.item.dir / "artifacts/review-test"), lease=holder, task=note)
            reviewrun._supervised(args, item, part, kind)

        parser = argparse.ArgumentParser()
        reviewrun.register(parser.add_subparsers())
        args = parser.parse_args(["run", "--item", str(self.item.dir), *options])
        with patch.object(reviewrun, "_start", side_effect=start), contextlib.redirect_stdout(io.StringIO()) as out:
            code = args.fn(args)
        return code, json.loads(out.getvalue())


class Independence(RunCase):
    def record(self, model=SOL):
        self.plan({"model": model, "write": self.writes()})
        return self.run_review()

    def test_a_review_that_a_session_typed_does_not_count(self):
        self.write("review.json", self.review)
        self.assertIn("not the work of a recorded session", reviewrun.problem(self.item))
        rep = gate.Report()
        gate.independent_review_checks(self.item, rep, self.head)
        row = next(row for row in rep.rows if row["check"] == "independent review")
        self.assertFalse(row["ok"])
        self.assertIn("bin/factory review run --item", row["fix"])

    def test_a_recorded_review_by_another_family_counts_until_something_changes(self):
        code, shown = self.record()
        self.assertEqual((code, shown["state"], shown["verdict"], shown["model"]), (0, "done", "ship", SOL))
        self.assertEqual(reviewrun.problem(self.item), "")
        self.assertIn({"role": "review", "agent": "session-1", "model": SOL}, read_json(self.item.file("provenance.json")))
        self.assertEqual(self.run_review()[1]["state"], "done", "a review that stands is not made twice")
        self.write("review.json", {**self.review, "findings": [], "reviewer": "somebody else"})
        self.assertIn("not the work of a recorded session", reviewrun.problem(self.item))
        self.write("review.json", self.review)
        rows = read_json(self.item.file("review-runs.json"))
        self.write("review-runs.json", [{**rows[0], "model": DEEPSEEK}])
        self.assertIn("not the work of a recorded session", reviewrun.problem(self.item), "an edited record is not signed")

    def test_an_ark_author_is_reviewed_by_another_family(self):
        """ark/coze-2.2-turbo runs the shifts (owner, 2026-12-30): it is a family of its own, so only another family may review it."""
        self.assertEqual(reviewrun.family("ark/coze-2.2-turbo"), "ark")
        self.record()
        self.authors(("ark/coze-2.2-turbo", "implement"))
        self.assertEqual(reviewrun.problem(self.item), "")
        with patch.object(reviewrun, "recorded", return_value={"model": "ark/coze-2.2-turbo"}):
            self.assertIn("the same family", reviewrun.problem(self.item))

    def test_the_same_family_or_an_unknown_author_does_not_count(self):
        self.record()
        for rows, text in ((((DEEPSEEK, "scout"),), "names no author of the last change"),
                           (((SOL, "implement"),), "the same family"),
                           (((OPUS, "implement"), ("claude-gpt-6-2-luna", "fix")), "the same family"),
                           ((("route-a", "implement"),), "unknown family")):
            with self.subTest(rows=rows):
                self.authors(*rows)
                self.assertIn(text, reviewrun.problem(self.item))
        self.authors((OPUS, "follow"))
        self.assertIn("names no model for the implementer", reviewrun.problem(self.item))
        self.item.meta.update(pr_url="https://github.com/example/repo/pull/2", pushed_head=self.base)
        self.assertEqual(reviewrun.problem(self.item), "", "an open PR whose first record is lost names who wrote the follow-up")
        self.item.file("provenance.json").unlink()
        self.assertIn("names no author of the last change", reviewrun.problem(self.item))
        self.item.meta["pushed_head"] = self.head
        self.assertEqual(reviewrun.problem(self.item), "", "who wrote what is public already stops nothing")

    def test_who_wrote_what_is_public_already_does_not_stop_the_review_of_a_repair(self):
        """grpc-gateway #7933: after the repair by Opus an old follow-up by a GPT model refused each review by Sol."""
        self.record()
        self.item.meta.update(pr_url="https://github.com/example/repo/pull/2", pushed_head=self.base, submitted_at="2026-12-26T12:00:00Z")
        rows = [{"role": "implement", "agent": "a", "model": DEEPSEEK}, {"role": "follow", "agent": "b", "model": SOL, "at": "2026-12-26T11:00:00Z"},
                {"role": "fix", "agent": "c", "model": OPUS, "at": "2026-12-27T11:00:00Z", "wrote": [self.head]}]
        self.write("provenance.json", rows)
        self.assertEqual(reviewrun.problem(self.item), "")
        self.assertEqual(provenance.rows(self.item), rows, "the history stays")
        self.write("provenance.json", [*rows, {"role": "follow", "agent": "d", "model": SOL, "at": "2026-12-27T12:00:00Z"}])
        self.assertIn("the same family", reviewrun.problem(self.item))

    def test_the_gate_names_the_recorded_reviewer(self):
        """laravel-debugbar #2135: Sol had reviewed, and the gate named DeepSeek from the first round's row."""
        self.record()
        self.write("provenance.json", [{"role": "implement", "agent": "a", "model": OPUS, "wrote": [self.head]}, {"role": "review", "agent": "b", "model": DEEPSEEK}])
        rep = gate.Report()
        gate.independent_review_checks(self.item, rep, self.head)
        row = next(row for row in rep.rows if row["check"] == "independent review")
        self.assertTrue(row["ok"])
        self.assertIn(f"reviewer={SOL}", row["detail"])

    def test_every_case_of_december_had_author_and_reviewer_of_one_family(self):
        self.assertEqual(reviewrun.family(DEEPSEEK), "deepseek")
        self.assertEqual(reviewrun.family(SOL), "gpt")
        self.assertEqual(reviewrun.family(OPUS), reviewrun.family("claude-sonnet-5-6"))
        self.assertIsNone(reviewrun.family("route-a"))

    def test_the_value_review_is_bound_to_the_demand(self):
        self.write("demand.json", {"claim": "The parser drops a title."})
        value = {"reviewer": "reader", "verdict": "drop"}
        self.plan({"model": SOL, "write": self.writes(value, "value-review.json")})
        self.authors((DEEPSEEK, "scout"))
        with patch.object(review, "problems", return_value=[]):
            self.assertEqual(self.run_review("--value")[0], 0)
        self.assertEqual(reviewrun.problem(self.item, "value"), "")
        self.write("demand.json", {"claim": "The parser drops two titles."})
        self.assertIn("review run --item", reviewrun.problem(self.item, "value"))
        self.item.meta["pr_url"] = "https://github.com/example/repo/pull/2"
        self.assertEqual(reviewrun.problem(self.item, "value"), "", "an open PR had its value review before")


class Sessions(RunCase):
    def test_one_retry_goes_on_from_what_the_first_session_left(self):
        self.plan({"model": SOL, "exit": 1}, {"model": SOL, "write": self.writes()})
        self.assertEqual(self.run_review()[0], 0)
        self.assertIn("A first session ended without a complete review.json", self.prompts()[1])

    def test_a_session_that_forgot_the_stamp_is_not_wasted(self):
        unstamped = {key: value for key, value in self.review.items() if key not in ("head", "pr_sha256")}
        self.plan({"model": SOL, "write": self.writes(unstamped)})
        self.assertEqual(self.run_review()[0], 0)
        self.assertEqual(read_json(self.item.file("review.json"))["head"], self.head)

    def test_when_the_reviewer_model_is_unavailable_the_item_waits(self):
        self.plan({"exit": 1}, {"exit": 1})
        code, shown = self.run_review()
        self.assertEqual((code, shown["state"], shown["complete"]), (75, "waits", False))
        self.assertIn("goes on by itself", shown["summary"])
        self.assertEqual(len(self.prompts()), 1)

    def test_an_answer_by_another_model_does_not_count(self):
        self.plan({"model": OPUS, "write": self.writes()})
        code, shown = self.run_review()
        self.assertEqual((code, shown["state"], shown["complete"]), (1, "refused", False), "it would be the same again")
        self.assertIn(f"{OPUS} answered instead of {SOL}", shown["summary"])
        self.assertIn("not the work of a recorded session", reviewrun.problem(self.item))
        for path in self.fake.glob("prompt-*"):
            path.unlink()
        self.plan({"model": "claude-gpt-other", "write": self.writes({**self.review, "reviewer": "a cousin"})})
        self.assertIn("claude-gpt-other answered instead of", self.run_review()[1]["summary"], "one of the same family is another model")

    def test_an_unfinished_review_is_not_signed_and_goes_to_a_takeover(self):
        unfinished = {**self.review, "complete": False, "verdict": "fix-needed"}
        self.plan({"model": SOL, "write": self.writes(unfinished)}, {"model": SOL, "write": self.writes({**unfinished, "reviewer": "second try"})})
        code, shown = self.run_review()
        self.assertEqual((code, shown["state"], shown["complete"]), (1, "refused", False), shown)
        self.assertIn("complete: false", self.prompts()[1])
        self.assertFalse(self.item.file("review-runs.json").exists())
        self.assertTrue(review.needs_takeover(self.item))

    def test_a_reviewer_that_edits_the_public_text_does_not_count(self):
        self.plan({"model": SOL, "write": {**self.writes(), str(self.item.file("pr.md")): "# Another title\n"}})
        code, shown = self.run_review()
        self.assertEqual(code, 1)
        self.assertIn("the reviewer changed", shown["summary"])

    def test_without_a_router_nothing_starts(self):
        with patch.dict(os.environ, ANTHROPIC_BASE_URL=""):
            code, shown = self.run_review()
            self.assertEqual((code, shown["state"]), (75, "waits"))
            self.plan({"model": SOL, "write": self.writes()})
            with patch.dict(os.environ, FACTORY_ROUTER_URL="http://router.example/"):
                self.assertEqual(self.run_review()[0], 0)
        self.assertEqual(json.loads((self.fake / "environment").read_text())["ANTHROPIC_BASE_URL"], "http://router.example")

    def test_the_reviewer_answers_itself(self):
        """A closing review went to the code-review skill, and its worker searched the factory for the questions (2026-12-27)."""
        self.plan({"model": SOL, "write": self.writes()})
        self.run_review()
        arguments = json.loads((self.fake / "arguments").read_text())
        self.assertEqual(arguments[arguments.index("--disallowedTools") + 1:], ["Skill", "Agent", "Task"])

    def test_the_session_is_marked_and_may_not_publish_or_review_through_another(self):
        self.plan({"model": SOL, "write": self.writes()})
        with patch.dict(os.environ, CLAUDE_CODE_SESSION_ID="caller", ANTHROPIC_MODEL=OPUS):
            self.run_review()
        environment = json.loads((self.fake / "environment").read_text())
        self.assertEqual(environment["FACTORY_REVIEW_SESSION"], "1")
        self.assertEqual(environment["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1")
        self.assertNotIn("CLAUDE_CODE_SESSION_ID", environment)
        self.assertNotIn("ANTHROPIC_MODEL", environment)
        with patch.dict(os.environ, FACTORY_REVIEW_SESSION="1"), contextlib.redirect_stderr(io.StringIO()) as err:
            for command in (["ship", str(self.item.dir)], ["reply", str(self.item.dir)], ["commit", "-m", "x"]):
                with self.subTest(command=command), contextlib.suppress(SystemExit):
                    self.assertEqual(cli.main(command), 3)
            self.assertRaises(SystemExit, self.run_review)
        self.assertIn("belongs to the coordinator", err.getvalue())

    def test_a_busy_lease_is_a_wait_and_a_finished_review_leaves_it_to_its_wave(self):
        """The review of a value gave the lease back, and another session took the checkout before the implementation (2026-12-27)."""
        busy = {"ok": False, "reason": "example/repo is being written", "scope": "repo"}
        with patch.object(leases, "acquire", return_value=busy):
            code, shown = self.run_review("--lease", "wave:one")
        self.assertEqual((code, shown["verdict"]), (75, "deferred"))
        self.assertIn("lease busy", shown["summary"])
        self.plan(*[{"model": SOL, "write": self.writes()}] * 2)
        with patch.object(leases, "acquire", return_value={"ok": True}), patch.object(leases, "release") as release:
            self.assertEqual(self.run_review("--lease", "wave:one")[0], 0)
            release.assert_not_called()
            for name in ("review-runs.json", "review.json"):
                self.item.file(name).unlink()
            entry = {"item": str(self.item.dir), "repo": "example/repo", "given_back": True}
            with patch.object(leases, "status", return_value={"holders": {"wave:one": entry}}):
                self.assertEqual(self.run_review("--lease", "wave:one")[0], 0)
        release.assert_called_once_with("wave:one")  # nobody else is left to do it


class TextOnly(RunCase):
    """laravel-debugbar #2135, fastfetch #2907 and Filee #2605: a correct remark on the text was not applied, because "a
    text change would invalidate the review binding"."""

    def setUp(self):
        super().setUp()
        self.finding(severity="should-fix", where="pr.md:3", summary="The text leaves out what stays the same.")
        self.review["verdict"] = "fix-needed"
        self.plan({"model": SOL, "write": self.writes()})
        self.run_review()
        self.item.file("pr.md").write_text("# Fix the parser\n\nThe parser drops a second title.\n\nFixes #1\n")
        self.authors((OPUS, "implement"))
        for path in self.fake.glob("prompt-*"):
            path.unlink()

    def answer(self, **fields):
        return {"reviewer": "text reader", "complete": True, "checked": [{"sentence": "The parser drops a second title.", "how": "ran it"}],
                "settled": [1], "findings": [], "verdict": "ship", **fields}

    def test_a_corrected_text_gets_a_short_review_that_renews_the_binding(self):
        self.assertIn("not the work of a recorded session", reviewrun.problem(self.item))
        self.plan({"model": SOL, "write": self.writes(self.answer(), "text-review.json")})
        code, shown = self.run_review()
        self.assertEqual((code, shown["verdict"]), (0, "ship"), shown)
        self.assertEqual(reviewrun.problem(self.item), "")
        self.assertEqual(review.problems(self.item, "review"), [])
        prompt = self.prompts()[0]
        self.assertIn("Do not review the code again", prompt)
        self.assertIn("The parser drops a title.", prompt, "the reviewed text")
        self.assertIn("The parser drops a second title.", prompt, "the new text")
        self.assertNotIn("BRIEF of the reviewer", prompt)
        self.assertEqual(read_json(self.item.file("review-runs.json"))[-1]["kind"], "text")

    def test_a_text_finding_that_is_not_settled_stays_open(self):
        self.plan({"model": SOL, "write": self.writes(self.answer(settled=[]), "text-review.json")})
        self.assertEqual(self.run_review()[1]["verdict"], "fix-needed")

    def test_a_finding_on_the_new_text_is_owed_an_outcome(self):
        row = {"severity": "nit", "where": "pr.md:3", "summary": "Second is vague.", "relation": "ours", "false_sentence": ""}
        self.plan({"model": SOL, "write": self.writes(self.answer(findings=[row]), "text-review.json")})
        self.run_review()
        self.assertEqual(read_json(self.item.file("review.json"))["findings"][-1], row)

    def test_a_reply_that_goes_elsewhere_is_another_reply(self):
        """The queue read `destination`, the review only `reply_to`: a narrow answer moved into the conversation under the same review (2026-12-27)."""
        self.item.file("reply.md").write_text("It accepts the title now.\n")
        follow = {"reply_file": "reply.md", "reply_to": 922, "destination": "inline"}
        listed = {"replies": [{"file": "reply.md", "reply_to": 922}]}
        self.write("follow.json", follow)
        self.review.update(verdict="ship", findings=[], pr_sha256=verdicts.pr_text_sha256(self.item))
        self.item.file("review.json").unlink()
        self.plan({"model": SOL, "write": self.writes()})
        self.assertEqual(self.run_review()[0], 0)
        for data, place, stands in ((follow, 922, True), (listed, 922, True), ({**follow, "destination": "conversation"}, None, False),
                                    ({"replies": [{**listed["replies"][0], "destination": "conversation"}]}, None, False)):
            with self.subTest(data=data):
                self.write("follow.json", data)
                self.assertEqual(nextaction.reply_destinations(data), [("reply.md", place)])
                self.assertEqual(bool(reviewrun.recorded(self.item, "review")), stands)

    def test_a_changed_reply_gets_the_short_review_too(self):
        """The same signed record stood for "accepts" and for "rejects" in the reply."""
        self.review.update(verdict="ship", findings=[])
        self.write("follow.json", {"reply_file": "reply.md", "reply_to": 7, "destination": "inline"})
        self.item.file("reply.md").write_text("It accepts a second title.\n")
        self.review["pr_sha256"] = verdicts.pr_text_sha256(self.item)
        self.item.file("review.json").unlink()
        self.plan({"model": SOL, "write": self.writes()})
        self.run_review()
        self.assertEqual(reviewrun.problem(self.item), "")
        for path in self.fake.glob("prompt-*"):
            path.unlink()
        for change in (lambda: self.item.file("reply.md").write_text("It rejects a second title.\n"), lambda: self.write("follow.json", {"reply_file": "reply.md", "reply_to": 8, "destination": "inline"})):
            change()
            self.assertIn("not the work of a recorded session", reviewrun.problem(self.item))
            answer = self.answer(settled=[], checked=[{"sentence": "It rejects a second title.", "how": "ran it"}])
            self.plan(*[{"model": SOL, "write": self.writes(answer, "text-review.json")}] * 2)
            self.assertEqual(self.run_review()[1]["state"], "done")
            self.assertEqual(reviewrun.problem(self.item), "")
        self.assertEqual(len(self.prompts()), 2)
        self.assertIn("It rejects a second title.", self.prompts()[0])

    def test_changed_code_needs_the_whole_review(self):
        self.head = self.commit(self.PATH, "first = 2\n")
        self.plan({"exit": 1}, {"exit": 1})
        self.run_review()
        self.assertIn("BRIEF of the reviewer", self.prompts()[0])
        with self.assertRaisesRegex(SystemExit, "can have a text review"):
            self.run_review("--text-only")


if __name__ == "__main__":
    unittest.main()
