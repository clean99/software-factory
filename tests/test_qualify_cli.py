"""bin/factory qualify accepts an issue reference or a repository with collision keywords."""
import contextlib
import io
import json
import pathlib
import re
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from support import setup_module
from factory import cli
from factory.oss import qualify
from factory.util import read_json, write_json


def setUpModule():
    # Isolated config keeps repository records and the GitHub pause file out of the checkout.
    setup_module(unittest)


class QualifyCommand(unittest.TestCase):
    def setUp(self):
        policy = patch("factory.oss.policy.run", return_value={"flags": {}})
        self.policy = policy.start()
        self.addCleanup(policy.stop)

    def test_automation_restriction_blocks_with_quoted_policy(self):
        quote = "CONTRIBUTING.md:3: AI contributions require prior permission."
        self.policy.return_value = {"flags": {"ai_restriction": [quote]}}
        with patch.object(qualify, "run_keywords", return_value={"verdict": "ok", "skip": []}):
            code, text = self.call("o/r", "--keyword", "parser")
        self.assertEqual(code, 2)
        self.assertIn(quote, json.loads(text)["skip"])

    def call(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            try:
                code = cli.main(["qualify", *args])
            except SystemExit as error:
                code = error.code
        return code, output.getvalue()

    def test_repository_with_keywords_runs_the_keyword_collision_check(self):
        result = {"verdict": "ok", "repo": "o/r", "issue": None, "target": "none", "skip": [], "warn": []}
        with patch.object(qualify, "run_keywords", return_value=result) as keywords:
            code, text = self.call("o/r", "--keyword", "ExactSymbol", "--keyword", "other phrase")
        self.assertEqual(code, 0)
        keywords.assert_called_once_with("o/r", ["ExactSymbol", "other phrase"], {})
        self.assertEqual(json.loads(text)["target"], "none")

    def test_repository_collision_exits_two(self):
        result = {"verdict": "skip", "repo": "o/r", "issue": None, "target": "none", "skip": ["open PR matches"], "warn": []}
        with patch.object(qualify, "run_keywords", return_value=result):
            code, _ = self.call("o/r", "--keyword", "ExactSymbol")
        self.assertEqual(code, 2)

    def test_repository_without_keywords_says_what_to_add(self):
        with patch.object(qualify, "run_keywords", side_effect=AssertionError("no lookup without keywords")):
            code, _ = self.call("o/r")
        self.assertIn("--keyword", str(code))

    def test_issue_reference_still_uses_the_issue_check(self):
        result = {"verdict": "ok", "repo": "o/r", "issue": 7, "target": "issue"}
        with patch.object(qualify, "run", return_value=result) as run:
            code, _ = self.call("o/r#7", "--keyword", "phrase")
        self.assertEqual(code, 0)
        run.assert_called_once_with("o/r", 7, ["phrase"], "issue", {})

    def test_an_open_pr_read_as_other_work_no_longer_stops_the_item_until_it_changes(self):
        """mongoose #16512 matched two loose keywords and held a finished repair of another function (2026-12-25)."""
        why = "it adds a hook option to findOneAndUpdate() and leaves castUpdate alone"
        pr = {"number": 512, "title": "Add a hook option", "author": {"login": "someone"}, "url": "https://github.com/o/r/pull/512",
              "body": "", "createdAt": "2026-09-01T00:00:00Z", "headRefOid": "a" * 40}

        def lookup(*args):
            return [pr] if args[0] == "pr" and "open" in args else []

        with tempfile.TemporaryDirectory() as folder, patch.object(qualify, "gh_json", side_effect=lookup), \
                patch.object(qualify, "standing", return_value=[]):
            item = pathlib.Path(folder)
            write_json(item / "item.json", {"repo": "o/r", "keywords": ["castUpdate"]})
            command = ("o/r", "--keyword", "castUpdate", "--item", folder)
            code, text = self.call(*command)
            self.assertEqual(code, 2)
            self.assertIn("--read 512=", " ".join(json.loads(text)["skip"]))
            self.assertIn("what that PR changes instead", str(self.call(*command, "--read", "512=not ours")[0]))
            self.assertEqual(self.call(*command, "--read", f"512={why}")[0], 0)
            self.assertEqual(read_json(item / "item.json")["other_work"]["512"]["head"], "a" * 40)
            self.assertEqual(self.call(*command)[0], 0, "the reading is kept with the item")
            pr["headRefOid"] = "b" * 40
            code, text = self.call(*command)
            self.assertEqual(code, 2)
            self.assertIn("changed after it was read", " ".join(json.loads(text)["skip"]))

    def test_a_further_reading_keeps_the_others_and_notes_the_head_of_each(self):
        result = {"verdict": "ok", "skip": [], "warn": [], "read": {}}
        with tempfile.TemporaryDirectory() as folder, patch.object(qualify, "run", return_value=result), \
                patch.object(qualify, "standing", return_value=[]), patch.object(cli, "gh_json", return_value={"head": {"sha": "c" * 40}}):
            path = pathlib.Path(folder) / "item.json"
            write_json(path, {"repo": "o/r", "keywords": [], "other_work": {"9": {"reason": "it renames a flag", "head": "a" * 40}}})
            self.call("o/r", "--keyword", "flag", "--item", folder, "--read", "512=it adds a hook option and leaves the parser alone")
            self.assertEqual({number: reading["head"] for number, reading in read_json(path)["other_work"].items()}, {"9": "a" * 40, "512": "c" * 40})

    def test_a_reading_is_kept_for_an_item_with_an_issue_and_never_covers_a_pr_about_that_issue(self):
        """openchamber #9603 shared the words session-drafts with a finished repair of #9599 (2026-12-26)."""
        why = "it refuses typed secrets over plain HTTP and leaves the draft store alone"
        issue = {"number": 7, "title": "Bug", "body": "", "state": "open", "labels": [], "assignees": [], "user": {"login": "reporter"},
                 "author_association": "NONE", "created_at": "2026-11-01T00:00:00Z", "updated_at": "2026-11-01T00:00:00Z",
                 "html_url": "https://github.com/o/r/issues/7", "comments": 0}
        pr = {"number": 512, "title": "Refuse a secret", "author": {"login": "someone"}, "url": "https://github.com/o/r/pull/512",
              "body": "", "createdAt": "2026-12-25T00:00:00Z", "headRefOid": "a" * 40}
        thread, late = [], []

        def lookup(*args):
            """`late` holds the searches that do not show the PR yet."""
            return issue if args[0] == "api" else [] if args[args.index("--search") + 1] in late else [pr]

        with tempfile.TemporaryDirectory() as folder, patch.object(qualify, "gh_json", side_effect=lookup), \
                patch.object(qualify, "gh_paginate", side_effect=lambda endpoint: thread), patch.object(qualify, "standing", return_value=[]):
            path = pathlib.Path(folder) / "item.json"
            write_json(path, {"repo": "o/r", "issue": 7, "keywords": ["session-drafts"]})
            command = ("o/r#7", "--keyword", "session-drafts", "--item", folder)
            self.assertEqual(json.loads(self.call(*command)[1])["read"], {})
            code, text = self.call(*command, "--read", f"512={why}")
            self.assertEqual(code, 0)
            self.assertIn("read, other work", " ".join(json.loads(text)["warn"]))
            self.assertEqual(read_json(path)["other_work"]["512"]["head"], "a" * 40)
            pr["headRefOid"] = "b" * 40
            result = json.loads(self.call(*command)[1])
            self.assertEqual(result["read"], {})
            self.assertIn("changed after it was read", " ".join(result["warn"]))
            pr["headRefOid"] = "a" * 40
            self.assertIn("512", json.loads(self.call(*command)[1])["read"])
            for words, counts in (("#512 should resolve this.", False), ("https://github.com/o/r/pull/512 addresses this", False),
                                  ("Seen in other/repo#512 too.", True), ("#5120 is unrelated.", True)):
                thread[:] = [{"event": "commented", "body": words, "user": {"login": "member"}, "author_association": "NONE",
                              "created_at": "2026-12-25T00:00:00Z"}]
                with self.subTest(words), patch.object(qualify, "linked_fixes", return_value=[]):
                    result = json.loads(self.call(*command)[1])
                    self.assertEqual("512" in result["read"], counts)
                    self.assertEqual("reading does not count" in " ".join(result["warn"]), not counts)
            thread.clear()
            issue["body"] = "Related: #512"
            self.assertEqual(json.loads(self.call(*command)[1])["read"], {})
            issue["body"] = ""
            pr["body"] = "Fixes #7"
            code, text = self.call(*command)
            self.assertEqual((code, json.loads(text)["read"]), (2, {}))
            late.append("7")
            result = json.loads(self.call(*command)[1])
            self.assertEqual(result["read"], {}, "the search for the issue number lags behind the PR's text")
            self.assertIn("reading does not count", " ".join(result["warn"]))

    def qualify_issue(self, body="", comments=(), reporter="reporter", days=2):
        issue = {"number": 7, "title": "Reproducible bug", "body": body, "state": "open", "labels": [],
                 "assignees": [], "user": {"login": reporter}, "author_association": "NONE",
                 "created_at": "2026-11-01T00:00:00Z", "updated_at": "2026-11-01T00:00:00Z",
                 "html_url": "https://github.com/o/r/issues/7", "comments": len(comments)}
        timeline = [{"event": "commented", "body": text, "user": {"login": author},
                     "author_association": association, "created_at": issue["created_at"]}
                    for author, association, text in comments]

        def fake_gh(*args):
            if args == ("api", "repos/o/r/issues/7"):
                return issue
            if args[:2] == ("pr", "list"):
                return []
            self.fail(f"Unexpected lookup: {args}")

        with patch.object(qualify, "gh_json", side_effect=fake_gh), \
                patch.object(qualify, "gh_paginate", return_value=timeline) as paginate, \
                patch.object(qualify, "hours_since", return_value=days * 24), \
                patch.dict(qualify.CONFIG, {"github_user": "factory-user"}):
            code, text = self.call("o/r#7")
        paginate.assert_called_once_with("repos/o/r/issues/7/timeline")
        return code, json.loads(text)

    def test_reporter_contribution_intent_blocks_body_and_comments_with_quote(self):
        sentences = ("I'd like to submit a PR.", "I can open a PR.", "happy to work on this!",
                     "I'll send a fix.", "I am willing to submit a PR.", "I’d like to open a pull request.",
                     "I have a fix with tests and will open a pull request.", "I’ve got a working patch.",
                     # wordings from the Core Pool's reports of November and December 2026 that slipped through
                     "I have a small fix with tests ready.", "I have a PR ready for this.", "I have a small PR ready if it sounds good.",
                     "I have the patch ready and can open the PR once this is ok.", "If a maintainer confirms, I'll open the PR.",
                     "If you want it, I can send a small PR.", "We're happy to open a PR with tests.", "Happy to send this as a PR if you want this shape.",
                     "I would be willing to implement a fix for this issue.", "I am opening a PR with a fix and tests.")
        for sentence in sentences:
            for source in ("body", "comment"):
                with self.subTest(sentence=sentence, source=source):
                    code, result = self.qualify_issue(
                        body="Description of the bug. " + sentence if source == "body" else "",
                        comments=[("reporter", "NONE", sentence)] if source == "comment" else [], days=60)
                    self.assertEqual(code, 2)
                    self.assertEqual(result["verdict"], "skip")
                    self.assertIn(repr(sentence), "\n".join(result["skip"]))
                    self.assertIn(source, "\n".join(result["skip"]))

    def test_checked_willingness_option_blocks_but_unchecked_does_not(self):
        for mark in ("x", "X", " "):
            for source in ("body", "comment"):
                with self.subTest(mark=mark, source=source):
                    sentence = "I am willing to submit a PR."
                    body = f"### Contribution\n- [{mark}] {sentence}"
                    code, result = self.qualify_issue(body=body if source == "body" else "",
                        comments=[("reporter", "NONE", body)] if source == "comment" else [])
                    self.assertEqual(code, 0 if mark == " " else 2)
                    if mark != " ":
                        self.assertIn(repr(sentence), result["skip"][0])

    def test_yes_to_the_forms_question_blocks(self):
        for answer in ("Yes, once a maintainer confirms the direction", "yes", "- [x] Yes"):  # assistant-ui #11564
            with self.subTest(answer=answer):
                code, result = self.qualify_issue(body=f"It breaks.\n\n### Would you send a pull request?\n\n{answer}\n\n<!-- badge -->")
                self.assertEqual(code, 2, result)
                self.assertIn("intends to contribute", result["skip"][0])

    def test_invitations_quotes_examples_and_negations_are_not_claims(self):
        bodies = ("I am not willing to submit a PR.", "Can someone open a PR?",
                  "> I can open a PR.\nThat was the old report.",
                  "```text\nI'll send a fix.\n```", 'The template says "I can open a PR".',
                  "If you are happy to work on this, PRs are welcome.", "I have a fixture that shows it.",
                  "I will not open an implementation PR unless you ask for one.", "I haven’t written a patch.", "Happy to test a fix.",
                  "I want to see its open issues and pull requests together.", "We run this as a local patch.", "I did not test the fix.",
                  "### Would you send a pull request?\n\nNo", "### Would you send a pull request?\n\n_No response_")
        for body in bodies:
            with self.subTest(body=body):
                code, result = self.qualify_issue(body=body, comments=[
                    ("maintainer", "MEMBER", "PRs welcome. Feel free to open a PR."),
                    ("maintainer", "MEMBER", "If you'd like to submit a PR, that would be welcome.")])
                self.assertEqual(code, 0, result)
                self.assertEqual(result["skip"], [])
        code, result = self.qualify_issue(body="I can open a PR.", reporter="factory-user",
                                        comments=[("factory-user", "NONE", "I'll send a fix.")])
        self.assertEqual(code, 0, result)

    def test_maintainer_personal_commitment_stays_blocking_when_old(self):
        code, result = self.qualify_issue(comments=[("maintainer", "MEMBER", "I'll fix this.")], days=60)
        self.assertEqual(code, 2, result)
        self.assertIn(repr("I'll fix this."), result["skip"][0])

    def test_other_contributor_claims_keep_the_existing_staleness_window(self):
        for days in (2, 60):
            with self.subTest(days=days):
                code, result = self.qualify_issue(comments=[("helper", "NONE", "I'll send a fix.")], days=days)
                self.assertEqual(code, 2 if days == 2 else 0)
                self.assertIn(repr("I'll send a fix."), "\n".join(result["skip"] + result["warn"]))

    def test_a_third_persons_offer_on_our_own_issue_blocks(self):
        """DeepTutor #3973 (2026-12-27): a session whose PR was refused for this offer made it a warning and sent the PR 39 seconds later."""
        for offer in ("I'd like to work on this, unless you were planning to send the PR yourself.", "I'll fix this."):
            with self.subTest(offer=offer):
                code, result = self.qualify_issue(reporter="factory-user", comments=[
                    ("helper", "NONE", offer),
                    ("maintainer", "COLLABORATOR", "Please check with the issue author before starting a PR, since they also offered to send one.")])
                self.assertEqual(code, 2, result)
                self.assertIn("helper", result["skip"][0])

    def test_malformed_reference_is_refused_with_the_accepted_forms(self):
        with patch.object(qualify, "run", side_effect=AssertionError("no lookup")):
            code, _ = self.call("not a reference", "--keyword", "phrase")
        self.assertIn("owner/repo", str(code))


class Rulings(unittest.TestCase):
    """MoneyPrinterTurbo #1792 (2026-12-27): the maintainer asked us for the change, and an offer of November held it."""
    OFFER, CLAIM = "reporter ann intends to contribute (issue body): 'I can send a PR, 3d ago.'", "bob claimed the work (comment, 3d ago): 'I am on it.'"
    RULING = {"item": "runs/2026-12-26/ours", "at": "2026-12-27", "head": "a" * 40, "said": "s1", "heads": {"9": "b"}, "why": "it is over",
              "reasons": [OFFER, "bob claimed the work (comment): 'I am on it.'"]}

    def decide(self, *skip, head="a" * 40, said="s1", other="b", folder="runs/2026-12-26/ours", ruling=None, verdict="skip", **meta):
        item = types.SimpleNamespace(dir=qualify.rulelock.primary() / folder, meta=meta, head_sha=lambda: head)
        found = {"verdict": verdict, "skip": list(skip), "warn": [], "said": said, "read": {"9": {"reason": "other work", "head": other}}}
        with patch.object(qualify, "rulings", return_value=[{**self.RULING, **(ruling or {})}]):
            return qualify.ruled(item, found)

    def test_what_the_owners_session_ruled_wrong_becomes_a_warning(self):
        result = self.decide(self.OFFER, self.CLAIM)
        self.assertEqual((result["verdict"], result["skip"], result["ruled"]), ("ok", [], {"9": "b"}))
        self.assertIn("the owner's session: it is over", result["warn"][0])

    def test_a_ruling_ends_with_the_state_it_was_about(self):
        for name, skip, given, count in (
                ("our next commit", [self.OFFER], {"head": "c" * 40}, 2), ("a new comment or an edited one", [self.OFFER], {"said": "s2"}, 2),
                ("the next commit of the other pull request", [self.OFFER], {"other": "c"}, 2), ("one more reason", [self.OFFER, "assigned to 'eve'"], {}, 3),
                ("other words with an age in them", [self.OFFER.replace(", 3d ago", "")], {}, 2), ("nothing refuses, but the state changed", [], {"said": "s2", "verdict": "ok"}, 1),
                ("another item", [self.OFFER], {"folder": "copy/runs/2026-12-26/ours"}, 1), ("our pull request is open", [self.OFFER], {"pr_url": "u"}, 1)):
            with self.subTest(name):
                result = self.decide(*skip, **given)
                self.assertEqual((result["verdict"], len(result["skip"])), ("skip", count))

    def test_only_the_released_rulings_count_where_sessions_run(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(qualify, "ROOT", pathlib.Path(folder)):
            path = pathlib.Path(folder) / qualify.RULINGS
            path.parent.mkdir(parents=True)
            write_json(path, [{"item": "written by a session"}])
            with patch.object(qualify.rulelock, "primary", return_value=pathlib.Path(folder)), \
                    patch.object(qualify.rulelock, "in_force", side_effect=['[{"item": "released"}]', None]):
                self.assertEqual([qualify.rulings(), qualify.rulings()], [[{"item": "released"}], []])
            with patch.object(qualify.rulelock, "primary", return_value=pathlib.Path("/elsewhere")):
                self.assertEqual(qualify.rulings(), [{"item": "written by a session"}], "a worktree of the owner's session prepares one")
                path.unlink()
                self.assertEqual(qualify.rulings(), [], "an export has none")

    def test_what_others_said_has_one_print_and_our_words_do_not_count(self):
        QualifyCommand.setUp(self)
        ask = lambda *comments: QualifyCommand.qualify_issue(self, comments=comments)[1]["said"]
        self.call = lambda *args: QualifyCommand.call(self, *args)
        before = ask(("ann", "NONE", "Hello."))
        self.assertEqual(ask(("ann", "NONE", "Hello."), ("factory-user", "NONE", "May I?")), before)
        self.assertEqual(len({before, ask(("ann", "NONE", "Hello!")), ask(("eve", "NONE", "Hello.")), ask(("ann", "NONE", "Hello."), ("bob", "NONE", "Hello."))}), 4)

    def test_the_rulings_of_this_repository_are_complete(self):
        for row in qualify.rulings():
            with self.subTest(row["item"]):
                self.assertEqual(set(row), set(self.RULING))
                self.assertEqual(row["reasons"], [qualify.AGE.sub("", reason) for reason in row["reasons"]], "the age changes every day")
                self.assertEqual(set(re.findall(r"open PR #(\d+)", " ".join(row["reasons"]))) - set(row["heads"]), set(), "bound to the head that was read")


if __name__ == "__main__":
    unittest.main()
