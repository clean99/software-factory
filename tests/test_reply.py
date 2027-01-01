import hashlib
import io
import itertools
import json
import os
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from support import setup_module

from factory import cli  # noqa: E402
from factory.core import mailbus  # noqa: E402
from factory.oss import followup, submit, thread_reply  # noqa: E402
from factory.util import CommandError, read_json, write_json  # noqa: E402

LIVE_PR = thread_reply.live_pr


def setUpModule():
    setup_module(unittest)


class ReplyGuard(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = pathlib.Path(temporary.name)
        self.meta = {"repo": "o/r", "pr_url": "https://github.com/o/r/pull/1", "pushed_head": "a" * 40}
        write_json(self.directory / "item.json", self.meta)
        reply = self.directory / "reply.md"
        reply.write_text("Thanks for the review.\n")
        write_json(self.directory / "approval-reply.json", {"sha256": hashlib.sha256(reply.read_bytes()).hexdigest()})
        self.pr = {"state": "OPEN", "headRefOid": "a" * 40}
        self.comments = []
        self.out, self.err = io.StringIO(), io.StringIO()
        for mocker in (patch.object(thread_reply, "live_pr", return_value=self.pr),
                       patch.object(thread_reply, "gh_paginate", side_effect=lambda endpoint: list(self.comments)),
                       patch.object(thread_reply, "execute", return_value=Mock(stdout="https://github.com/o/r/pull/1#issuecomment-2\n"))):
            mock = mocker.start()
            self.addCleanup(mocker.stop)
            setattr(self, {"live_pr": "fetch", "gh_paginate": "page", "execute": "post"}[mocker.attribute], mock)

    def reply(self, force=False):
        with redirect_stdout(self.out), redirect_stderr(self.err):
            return cli.main(["reply", str(self.directory)] + (["--force"] if force else []))

    def test_open_matching_head_reads_immediately_before_post(self):
        calls = []
        self.fetch.side_effect = lambda *a, **kw: calls.append("read") or self.pr
        self.post.side_effect = lambda *a, **kw: calls.append("post") or Mock(stdout="comment-url")
        self.assertEqual(self.reply(), 0)
        self.assertEqual(calls, ["read", "post"])
        self.fetch.assert_called_once_with("o/r", 1)
        self.page.assert_called_once_with("repos/o/r/issues/1/comments?per_page=100")
        self.post.assert_called_once_with(["gh", "api", "-X", "POST", "repos/o/r/issues/1/comments", "-f", "body=Thanks for the review.",
                                           "--jq", ".html_url"])
        receipt, = read_json(self.directory / "item.json")["replies"]
        self.assertEqual((receipt["url"], receipt["text_sha256"]), ("comment-url", thread_reply.text_sha256("Thanks for the review.")))

    def test_state_and_head_are_read_through_rest(self):
        pull = {"state": "open", "merged_at": None, "head": {"sha": "a" * 40}}
        for change, state in (({}, "OPEN"), ({"state": "closed"}, "CLOSED"), ({"state": "closed", "merged_at": "2026-12-22T00:00:00Z"}, "MERGED")):
            with patch.object(thread_reply, "gh_json", return_value={**pull, **change}) as read:
                self.assertEqual(LIVE_PR("o/r", 1), {"state": state, "headRefOid": "a" * 40, "mergedAt": change.get("merged_at")})
            read.assert_called_once_with("api", "repos/o/r/pulls/1", timeout=120)

    def test_withdrawn_reply_is_never_reposted_even_with_force(self):
        sha = hashlib.sha256((self.directory / "reply.md").read_bytes()).hexdigest()
        for record in ({"file": "reply.md"}, {"file": "older.md", "sha256": sha}):
            with self.subTest(record=record):
                write_json(self.directory / "item.json", {**self.meta, "replies": [
                    {**record, "url": "https://github.com/o/r/pull/1#issuecomment-1", "at": "2026-11-25T02:37:00Z",
                     "withdrawn_at": "2026-11-25T02:44:00Z", "withdrawn_reason": "owner: no CI-status replies"}]})
                for force in (False, True):
                    with self.assertRaisesRegex(SystemExit, "withdrawn .* do not repost"):
                        self.reply(force=force)
        self.post.assert_not_called()

    def test_closed_or_merged_pr_is_refused_without_mutation(self):
        before = (self.directory / "item.json").read_bytes()
        for state in ("CLOSED", "MERGED"):
            self.pr["state"] = state
            with self.subTest(state=state), self.assertRaisesRegex(SystemExit, f"PR is {state}"):
                self.reply()
        self.post.assert_not_called()
        self.assertEqual((self.directory / "item.json").read_bytes(), before)

    def test_changed_head_is_refused_and_both_shas_are_shown(self):
        self.pr["headRefOid"] = "b" * 40
        with self.assertRaises(SystemExit) as error:
            self.reply()
        self.assertIn("a" * 40, str(error.exception))
        self.assertIn("b" * 40, str(error.exception))
        self.assertIn("--force", str(error.exception))
        self.post.assert_not_called()

    def test_force_overrides_both_changes_but_prints_them(self):
        self.pr.update(state="MERGED", headRefOid="b" * 40)
        self.assertEqual(self.reply(force=True), 0)
        self.post.assert_called_once()
        self.assertIn("PR is MERGED", self.err.getvalue())
        self.assertIn("head changed", self.err.getvalue())

    def test_missing_recorded_head_fails_closed(self):
        del self.meta["pushed_head"]
        write_json(self.directory / "item.json", self.meta)
        with self.assertRaisesRegex(SystemExit, "no recorded"):
            self.reply()
        self.post.assert_not_called()
        self.assertEqual(self.reply(force=True), 0)

    def test_legacy_head_sha_is_supported_but_pushed_head_takes_precedence(self):
        self.meta.update(head_sha=self.meta.pop("pushed_head"))
        write_json(self.directory / "item.json", self.meta)
        self.assertEqual(self.reply(), 0)
        self.meta["pushed_head"] = "c" * 40
        write_json(self.directory / "item.json", self.meta)
        with self.assertRaisesRegex(SystemExit, "head changed"):
            self.reply()
        self.assertEqual(self.post.call_count, 1)

    def test_the_publication_scan_reads_the_text_once_more(self):
        with patch.object(thread_reply.publication, "check_gh", return_value=["private term"]) as scan, \
                self.assertRaisesRegex(SystemExit, "not posted: private term"):
            self.reply()
        self.assertIn("body=Thanks for the review.", scan.call_args.args[0])
        self.post.assert_not_called()
        self.assertNotIn("replies", read_json(self.directory / "item.json"))

    def test_force_does_not_bypass_approval(self):
        (self.directory / "reply.md").write_text("Different reply.\n")
        with self.assertRaisesRegex(SystemExit, "not approved"):
            self.reply(force=True)
        self.fetch.assert_not_called()
        self.post.assert_not_called()

    def test_a_long_reply_is_not_approved(self):
        reply = self.directory / "reply.md"
        reply.write_text("word " * 81 + "\n```\n" + "code " * 200 + "\n```\n")
        with self.assertRaisesRegex(SystemExit, "reply.md has 81 words, over the 80 allowed"):
            cli.main(["approve-reply", str(self.directory), "--note", "ok"])
        reply.write_text("word " * 80 + "\n```\n" + "code " * 200 + "\n```\n")
        self.assertIn(cli.main(["approve-reply", str(self.directory), "--note", "ok"]), (0, None))

    def test_where_a_maintainer_asked_for_a_person_only_the_owner_text_is_approved(self):
        events = self.directory / "events.jsonl"
        said = {"key": "k", "kind": "maintainer-comment", "url": self.meta["pr_url"], "at": "2026-12-22T18:17:00+00:00",
                "detail": {"author_login": "keeper", "body": "Please answer in your own words."}}
        events.write_text(json.dumps(said) + "\n")
        with patch.object(followup.ledger, "events_path", return_value=events):
            for command in (["approve-reply", str(self.directory), "--note", "ok"], ["approve-proposal", str(self.directory), "--file", "reply.md", "--note", "ok"]):
                with self.subTest(command=command[0]), self.assertRaisesRegex(SystemExit, "keeper asked for a person in https://github.com/o/r/pull/1"):
                    cli.main(command)
            # Neither does an approval from before the maintainer's message let the text out.
            with self.assertRaisesRegex(SystemExit, "keeper asked for a person"):
                self.reply()
            self.post.assert_not_called()
            (self.directory / "owner-reply-r1.md").write_text("word " * 200)
            approve = ["approve-reply", str(self.directory), "--file", "owner-reply-r1.md", "--note", "ok"]
            with patch.dict(os.environ, {"FACTORY_MAIL_STATE_DIR": str(self.directory / "state")}):
                (self.directory / "state").mkdir()
                def request(**fields):
                    write_json(self.directory / "state/mail-pending.json", {"seq": {"R": 1}, "items": {"R1": {
                        "short_id": "R1", "kind": "hitl_reply", "status": "pending", "item_dir": str(self.directory), **fields}}})
                words = mailbus.text_sha256("word " * 200)
                for fields in ({}, {"reply_sha256": mailbus.text_sha256("other words")}, {"reply_sha256": words, "item_dir": "/elsewhere"}):
                    request(**fields)
                    with self.subTest(fields=fields), self.assertRaises(SystemExit):
                        cli.main(approve)
                request(reply_sha256=words)
                self.assertIn(cli.main(approve), (0, None))

    def test_a_request_for_a_person_is_found_in_every_thread_of_the_item(self):
        issue = "https://github.com/o/r/issues/7"
        write_json(self.directory / "item.json", {**self.meta, "pr_url": None, "tracking_issue": issue, "issue": 7})
        (self.directory / "reply.md").write_text("Both forms are affected.\n")
        events = self.directory / "events.jsonl"
        said = {"key": "k", "kind": "issue-confirmed", "url": issue, "at": "2026-12-22T18:17:00+00:00",
                "detail": {"author_login": "keeper", "body": "Please answer in your own words."}}
        inline = {"key": "i", "kind": "maintainer-inline", "url": "https://github.com/o/r/pull/1", "at": "2026-12-22T18:17:00+00:00",
                  "detail": {"author_login": "keeper", "body": "ping", "thread_body": "Is this written by AI? Write it yourself.\n\nping"}}
        events.write_text(json.dumps(said) + "\n" + json.dumps(inline) + "\n")
        with patch.object(followup.ledger, "events_path", return_value=events):
            with self.assertRaisesRegex(SystemExit, "asked for a person in " + issue):
                cli.main(["approve-proposal", str(self.directory), "--file", "reply.md", "--note", "ok"])
            self.assertIn("keeper asked for a person", submit.person_block(cli.Item(self.directory)))
            self.assertEqual(followup.person_asked(["https://github.com/o/r/pull/1"])["by"], "keeper")
        self.assertEqual(thread_reply.spoken_in(cli.Item(self.directory), issue), ("o/r", 7), "the owner can answer there")

    def test_the_first_words_in_a_thread_are_a_question_whatever_the_file_is_called(self):
        write_json(self.directory / "item.json", {"repo": "o/r", "issue": 7, "status": "preparing", "created_at": "2026-12-22T00:00:00+00:00"})
        text = "The title is lost.\n\n**Reproduce:** parse `a`.\n\n**Fix:** keep the title.\n\nWould you take a PR?\n"
        posted = itertools.count(11)
        def propose(name, body=text):
            (self.directory / name).write_text(body)
            with redirect_stdout(self.out):
                cli.main(["approve-proposal", str(self.directory), "--file", name, "--note", "ok"])
                cli.main(["propose", str(self.directory), "--file", name])
            return read_json(self.directory / "item.json")
        with patch.object(cli, "gh_json", return_value=[]), patch.object(cli, "iso", side_effect=lambda *a: f"2026-12-23T00:00:{next(posted)}+00:00"), \
                patch.object(cli, "run", side_effect=lambda *a, **k: Mock(stdout=f"https://github.com/o/r/issues/7#issuecomment-{next(posted)}\n")):
            with patch.object(cli, "new_question", return_value="open questions of ours fill its window"), self.assertRaisesRegex(SystemExit, "fill its window"):
                propose("question.md")
            with patch.object(cli, "new_question", return_value=None) as window:
                first = propose("question.md")
                self.assertEqual((first["status"], window.call_count), ("awaiting-maintainer", 1))
                self.assertIn("#issuecomment-", first["proposal_url"])
                answer = propose("reply.md", "Yes, both forms.\n")
                self.assertEqual((answer["proposal_url"], len(answer["issue_comments"]), window.call_count), (first["proposal_url"], 1, 1))
                again = propose("proposal.md", text.replace("lost", "gone"))
                self.assertEqual(again["proposal_at"], first["proposal_at"], "answers to the first wording still count")

    def test_force_does_not_post_if_live_fetch_fails(self):
        self.fetch.side_effect = CommandError("read timed out after 120s")
        self.assertEqual(self.reply(force=True), 3)
        self.post.assert_not_called()
        self.assertIn("timed out", self.err.getvalue())

    def test_force_still_dedupes_and_handles_deleted_authors(self):
        self.pr.update(state="MERGED")
        self.comments = [{"user": None, "body": "Thanks for the review.", "html_url": "old"},
                         {"user": {"login": cli.CONFIG["github_user"]}, "body": "Thanks for the review.", "html_url": "existing"}]
        self.assertEqual(self.reply(force=True), 0)
        self.post.assert_not_called()
        self.assertIn("existing", self.out.getvalue())


if __name__ == "__main__":
    unittest.main()
