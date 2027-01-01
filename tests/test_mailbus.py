"""Unit tests for factory.core.mailbus single-thread Gmail control bus and email-hitl gating."""
import datetime as dt
import email
from email.message import EmailMessage
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import Mock, patch

from factory import cli
from factory.core import mailbus, mailtext
from factory.oss import lanes, messages, plan, policy, submit
from factory.util import write_json
from support import person_wrote


def make_cfg():
    return {
        "address": "owner@example.com",
        "app_password": "abcd efgh ijkl mnop",
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "owner_addresses": ["owner@example.com"],
    }


ALIGNED = "mx.google.com; dkim=pass header.i=@{0} header.s=s1 header.b=pWg9AeUn; spf=pass (google.com: domain of x@{0} designates 192.0.2.1 as permitted sender) smtp.mailfrom=x@{0}; dmarc=pass (p=NONE sp=NONE dis=NONE) header.from={0}"


MORNING = dt.datetime(2026, 12, 24, 1, 5, tzinfo=dt.timezone.utc)  # just after the mail time of 01:00 UTC
EARLIER = MORNING - dt.timedelta(hours=3)


def gmail_reply(typed, *, message_id="<g@mail.example.com>", in_reply_to="<oss-factory-digest-1@x>", plain="broken\nlines"):
    """A reply as Gmail writes it: the typed lines, then the mail that is answered in a box of its own."""
    msg = make_inbound(message_id=message_id, in_reply_to=in_reply_to, body=plain)
    msg.add_alternative(f'<div dir="ltr">{typed}</div><br><div class="gmail_quote gmail_quote_container"><div dir="ltr" class="gmail_attr">'
                        f'&lt;<a href="mailto:owner@example.com">owner@example.com</a>&gt; 于2026年12月24日周四 09:05写道：<br></div>'
                        f'<blockquote class="gmail_quote">有 2 件事要你处理。{mailbus.VERBATIM}<br>#P7 x<br></blockquote></div>', subtype="html")
    return msg


def make_inbound(*, sender="owner@example.com", subject="[OSS Factory] Ops Thread — 2026-W51",
                 body="Fixed cache invalidation.", message_id="<in-1@mail.example.com>",
                 in_reply_to=None, auth_results=ALIGNED.format("example.com"),
                 origin_header=None):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "owner@example.com"
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if auth_results is not None:
        msg["Authentication-Results"] = auth_results
    if origin_header:
        msg[mailbus.ORIGIN_HEADER] = origin_header
    msg.set_content(body)
    return msg


class MailbusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.state = self.root / "state"
        self.cfg_file = self.root / "missing-mail.json"
        self.env_patch = patch.dict(os.environ, {
            "FACTORY_MAIL_CONFIG": str(self.cfg_file),
            "FACTORY_MAIL_STATE_DIR": str(self.state),
        })
        self.env_patch.start()
        store = patch.object(messages, "path", return_value=self.root / "messages.json")
        store.start()
        self.addCleanup(store.stop)
        self.taken_check = patch.object(mailbus, "_taken", return_value="")
        self.taken = self.taken_check.start()

    def tearDown(self):
        self.taken_check.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_unconfigured_degrades_gracefully(self):
        self.assertFalse(mailbus.is_configured())
        snap = mailbus.status_snapshot()
        self.assertTrue(snap["ok"])
        self.assertFalse(snap["configured"])
        res = mailbus.send_in_thread("hello")
        self.assertEqual(res, {"ok": True, "configured": False, "sent": False})
        poll = mailbus.poll_and_apply()
        self.assertEqual(poll, {"ok": True, "configured": False, "processed": [], "rejected": []})

    def test_weekly_single_thread_headers_and_rollover(self):
        sent = []
        w51_mon = dt.datetime(2026, 12, 15, 10, 0, tzinfo=dt.timezone.utc)
        w51_tue = dt.datetime(2026, 12, 16, 10, 0, tzinfo=dt.timezone.utc)
        w52_mon = dt.datetime(2026, 12, 22, 10, 0, tzinfo=dt.timezone.utc)

        r1 = mailbus.send_in_thread("first", tag="one", at=w51_mon, smtp_send=lambda c, m: sent.append(m), cfg=make_cfg())
        r2 = mailbus.send_in_thread("second", tag="two", at=w51_tue, smtp_send=lambda c, m: sent.append(m), cfg=make_cfg())
        r3 = mailbus.send_in_thread("next week", tag="three", at=w52_mon, smtp_send=lambda c, m: sent.append(m), cfg=make_cfg())

        self.assertEqual(sent[0]["Subject"], "[OSS Factory] Ops Thread — 2026-W51")
        self.assertIsNone(sent[0]["In-Reply-To"])
        self.assertEqual(sent[1]["Subject"], "Re: [OSS Factory] Ops Thread — 2026-W51")
        self.assertEqual(sent[1]["In-Reply-To"], r1["message_id"])
        self.assertIn(r1["message_id"], sent[1]["References"])
        # New ISO week rolls over to a fresh root thread
        self.assertEqual(sent[2]["Subject"], "[OSS Factory] Ops Thread — 2026-W52")
        self.assertIsNone(sent[2]["In-Reply-To"])
        self.assertEqual(r3["week"], "2026-W52")

    def test_a_notice_is_never_mailed_and_a_step_waits_for_the_next_mail_once(self):
        from factory.core import notify
        self.cfg_file.write_text(json.dumps({"address": "owner@example.com", "app_password": "x"}))
        with patch.object(notify.subprocess, "run"), patch("sys.stdout", new_callable=io.StringIO) as shown:
            for text in ("shift auto-daily-2026-12-23: exited 0", "今日合入 1 个、今日提交 3 个"):
                cli.main(["notify", text])
            self.assertEqual(self.requests(), {})
            step = "Sign the CLA at https://cla.example/o/r?pr=1"
            for words in (step, "Please sign https://cla.example/o/r?pr=1.", "签 CLA：https://cla.example/o/r?pr=1（请今天完成）", "Sign the CLA at https://cla.example/o/other"):
                self.assertIn(cli.main(["notify", "o/r #1 waits for a CLA", "--owner-step", words]), (0, None))
            self.assertEqual(shown.getvalue().count("Not queued"), 2, "the same link is the same step")
            self.assertIn(step, shown.getvalue().split("Not queued")[1], "the shift sees what was asked")
            cli.main(["notify", "o/r #1 needs an answer", "--owner-step", "Answer in your words at https://cla.example/o/r?pr=1", "--another-step"])
        self.assertEqual([entry["kind"] for entry in self.requests().values()], ["step"] * 3)
        self.assertEqual((self.requests()["S1"]["title"], self.requests()["S1"]["text"]), ("o/r #1 waits for a CLA", "要做的事：" + step))

    def test_a_step_is_asked_again_only_after_its_time_or_when_it_was_taken_back(self):
        def ask(hours, **more):
            return mailbus.ask_owner("incident:login", "Expired", "Log in again.", remind_hours=6, at=EARLIER + dt.timedelta(hours=hours), cfg=make_cfg())["queued"]
        self.assertEqual((ask(0), ask(1), ask(7)), (True, False, False), "one that still waits is not asked twice")
        mailbus.withdraw_steps("incident:", {"incident:login"})
        self.assertEqual(self.requests()["S1"]["status"], "pending")
        mailbus.withdraw_steps("incident:", set())
        self.assertEqual(self.requests()["S1"]["status"], "withdrawn")
        self.assertEqual(self.digest(), [], "nothing is left to say")
        self.assertTrue(ask(1), "the trouble came back before any mail")
        self.assertEqual(len(self.digest()), 1)
        self.assertEqual((ask(6.5), ask(7.5)), (False, True))

    def test_strip_quoted_reply_removes_quotes_and_mobile_signatures(self):
        raw = (
            "Fixes stale tsconfig cache when extending parent configs.\n"
            "\n"
            "Sent from my iPhone\n"
            "\n"
            "On Tue, Dec 15, 2026 at 8:00 PM Factory wrote:\n"
            "> [待手写 PR 描述 | #P1] webpro-nl/knip\n"
        )
        self.assertEqual(mailbus.strip_quoted_reply(raw), "Fixes stale tsconfig cache when extending parent configs.")

        zh = "把缓存失效路径补上了。\n\n在 2026年12月15日，Factory 写道：\n> 原文"
        self.assertEqual(mailbus.strip_quoted_reply(zh), "把缓存失效路径补上了。")

        gmail_zh = "可以推进\n\n<owner@example.com> 于2026年12月18日周五 06:06写道：\n\n> [工厂告警]"
        self.assertEqual(mailbus.strip_quoted_reply(gmail_zh), "可以推进")
        for prose in ("该 API 于 2026年12月18日 引入，changelog 写道：\n兼容旧版本。",
                      "兼容 <react@18.2.0> 于2026年12月18日引入的行为，changelog 写道：\n- 保持原有签名"):
            self.assertEqual(mailbus.strip_quoted_reply(prose), prose)

    def requests(self):
        path = self.state / "mail-pending.json"
        return json.loads(path.read_text())["items"] if path.exists() else {}

    def waiting(self, **entries):
        """Save open requests, each {kind, ...}; those with queued_at wait for a mail, the others were in the mail <oss-factory-digest-1@x>."""
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "processed-emails.jsonl").unlink(missing_ok=True)
        folder = self.root / "item"
        folder.mkdir(exist_ok=True)
        (folder / "item.json").write_text(json.dumps({"repo": "o/r", "status": "ready"}))
        items = {sid: {"short_id": sid, "status": "pending", "title": f"请求 {sid}", "text": "x", "item_dir": str(folder), "created_at": EARLIER.isoformat(),
                       **({} if "queued_at" in entry else {"message_ids": ["<oss-factory-digest-1@x>"]}), **entry} for sid, entry in entries.items()}
        if len(items) == 1 and "message_ids" in items[next(iter(items))]:
            items[next(iter(items))].setdefault("message_id", "<oss-factory-digest-1@x>")  # alone in its mail
        (self.state / "mail-pending.json").write_text(json.dumps({"seq": {"P": 9, "R": 9, "W": 9, "S": 9}, "items": items}))

    def digest(self, at=MORNING, **more):
        sent = []
        mailbus.send_digest(at=at, smtp_send=lambda c, m: sent.append(m), cfg=make_cfg(), **more)
        return sent

    def poll(self, *mails, outcome=None, at=MORNING):
        """(what was carried out, what the poll says) with a fixed outcome, or one by request number."""
        done = []
        def apply(entry, verb, body, mid):
            done.append((entry["short_id"], verb, body))
            result = outcome.get(entry["short_id"]) if isinstance(outcome, dict) and "status" not in outcome else outcome
            return result or {"ok": True, "status": "submitted"}
        return done, mailbus.poll_and_apply(at=at, cfg=make_cfg(), imap_fetch=lambda c, s: [("INBOX", mail) for mail in mails], apply_action=apply)

    def test_everything_of_half_a_day_goes_out_in_one_mail(self):
        def ask(name, at):
            return mailbus.ask_owner(name, name, "Do it.", at=at, cfg=make_cfg())
        ask("early", MORNING - dt.timedelta(hours=3))
        ask("later", MORNING - dt.timedelta(minutes=30))
        self.assertEqual(self.digest(at=MORNING - dt.timedelta(minutes=10)), [], "before the mail time nothing goes out")
        ask("last minute", MORNING - dt.timedelta(minutes=1))
        sent = self.digest()
        self.assertEqual(len(sent), 1)
        for name in ("early", "later", "last minute"):
            self.assertIn(name, sent[0].get_content())
        self.assertNotIn("SKIP", sent[0].get_content(), "steps need no answer")
        self.assertIn("办完就行，不用回信", sent[0].get_content())
        self.assertEqual(self.poll(gmail_reply("Done, I signed it.", in_reply_to=sent[0]["Message-ID"]))[0], [])
        self.assertEqual({entry["status"] for entry in self.requests().values()}, {"asked"})
        ask("afternoon", MORNING + dt.timedelta(hours=2))
        self.assertEqual([len(self.digest(at=MORNING + dt.timedelta(hours=hours))) for hours in (0.25, 3, 11, 12, 12.5)], [0, 0, 0, 1, 0])
        self.assertEqual(self.digest(at=MORNING + dt.timedelta(days=3)), [], "no news, no mail")

    def test_the_mail_says_how_to_answer_and_what_is_still_open(self):
        queued = {"queued_at": EARLIER.isoformat()}
        self.waiting(P1={"kind": "hitl_pr", **queued})
        with patch.object(mailbus, "_pr_over", return_value=False):
            one = self.digest()[0].get_content()
            self.assertIn("直接回复这封信就行", one)
            self.assertIn(mailbus.VERBATIM, one)
            self.waiting(P1={"kind": "hitl_pr"}, P2={"kind": "hitl_pr", "answered_at": EARLIER.isoformat()}, R3={"kind": "hitl_reply", **queued, "note": "没有发出去"})
            preview = mailbus.send_digest(at=MORNING, cfg=make_cfg(), dry_run=True)["text"]
            both = self.digest()[0].get_content()
        self.assertEqual(preview.split(), both.split())
        self.assertIn("以编号开头写", both)
        self.assertIn("#R3 请求 R3\n上次没有办成：没有发出去", both.replace("\r\n", "\n"))
        self.assertIn("之前的信里还等你回的，也可以在这封里以编号开头写：#P1 请求 P1", both)
        self.assertNotIn("P2", both, "the owner answered it; a shift goes on from there")
        # A step in the same mail: "Done" could be meant for it, so an answer without a number goes nowhere.
        for others in ({"S4": {"kind": "step", "key": "cla", **queued}}, {"R5": {"kind": "hitl_reply"}}):
            self.waiting(R3={"kind": "hitl_reply", **queued}, **others)
            with patch.object(mailbus, "_pr_over", return_value=False):
                mail, = self.digest()
            self.assertNotIn("不用写编号", mail.get_content())
            done, said = self.poll(gmail_reply("Done, I signed the CLA.", in_reply_to=mail["Message-ID"]))
            self.assertEqual((done, said["processed"][0]["candidates"]), ([], ["R3"]))
            self.assertEqual(self.poll(gmail_reply("#R3 Thanks!", in_reply_to=mail["Message-ID"], message_id="<2@x>"))[0], [("R3", "PROSE", "Thanks!")])
        # A step alone does not turn the old request into one that takes any answer.
        self.waiting(R5={"kind": "hitl_reply", "message_id": "<oss-factory-R5@x>"}, S4={"kind": "step", "key": "cla", **queued})
        with patch.object(mailbus, "_pr_over", return_value=False):
            mail, = self.digest()
        self.assertEqual(self.poll(gmail_reply("Done, I signed the CLA.", in_reply_to=mail["Message-ID"]))[0], [])

    def test_a_request_from_before_the_half_day_mail_can_be_asked_again(self):
        self.waiting(P1={"kind": "hitl_pr", "repo": "o/r", "diff_url": "https://github.com/o/r/compare/main...me:x", "message_id": "<oss-factory-P1@x>"})
        saved = json.loads((self.state / "mail-pending.json").read_text())
        for field in ("title", "text", "message_ids"):
            del saved["items"]["P1"][field]
        (self.state / "mail-pending.json").write_text(json.dumps(saved))
        done, _ = self.poll(gmail_reply("Drop the flag.", in_reply_to="<oss-factory-P1@x>"), outcome={"ok": False, "status": "unclear", "ask_again": "分不清"})
        self.assertEqual(done, [("P1", "UNCLEAR", "Drop the flag.")])
        text = self.digest(at=MORNING + dt.timedelta(hours=12))[0].get_content()
        self.assertIn("#P1 请写 PR 描述：o/r", text)
        self.assertIn("https://github.com/o/r/compare/main...me:x", text)

    def test_what_comes_in_while_the_mail_goes_out_is_not_lost_and_a_failed_mail_is_sent_again(self):
        item = Mock(dir=self.root / "runs" / "x", meta={"repo": "o/r", "pr_url": "https://github.com/o/r/pull/5"})
        item.head_sha.return_value = "abc"
        def ask(quote, at=EARLIER):
            with patch.object(mailbus, "Item", return_value=item):
                return mailbus.request_reply("x", quote, at=at, cfg=make_cfg())["short_id"]
        ask("First.")
        with patch.object(mailbus, "_pr_over", return_value=False):
            with self.assertRaises(OSError):
                mailbus.send_digest(at=MORNING, cfg=make_cfg(), smtp_send=Mock(side_effect=OSError("smtp down")))
            self.assertEqual(self.requests()["R1"]["queued_at"], mailbus.iso(EARLIER), "it waits for the next tick")
            real, during = mailbus.send_in_thread, []
            def slow(*args, **kwargs):
                during.append(ask("Second.", MORNING))
                return real(*args, **kwargs)
            with patch.object(mailbus, "send_in_thread", side_effect=slow):
                mail, = self.digest()
            self.assertEqual((during, "Second." in mail.get_content()), (["R2"], False))
            self.assertIn("Second.", self.digest(at=MORNING + dt.timedelta(hours=12))[0].get_content())

    def test_a_request_for_a_pr_description_shows_the_change_and_the_words_of_last_time(self):
        folder = self.root / "item-pr"
        folder.mkdir()
        (folder / "pr.md").write_text("# fix(core): reset the state\n\nThe state stayed.\n")
        item = Mock(dir=folder, clone=self.root / "clone", meta={"repo": "o/r", "branch": "fix"})
        item.file.side_effect = lambda name: folder / name
        item.head_sha.return_value, item.merge_base.return_value = "b" * 40, "a" * 40
        with patch.object(mailbus, "Item", return_value=item), patch.object(mailbus, "git", return_value=" 2 files changed") as git:
            def ask():
                return mailbus.request_pr("x", pusher=lambda item, head: "me/r", at=EARLIER, cfg=make_cfg())
            first, again = ask(), ask()
            self.assertEqual((first["short_id"], again["already_pending"]), ("P1", "P1"))
            self.assertEqual(git.call_args.args[-2:], ("a" * 40, "b" * 40), "counted from where the branch began, not from a stale main")
            (folder / "owner-prose.md").write_text("My words.\n")
            item.head_sha.return_value = "c" * 40
            ask()
        one, two = (self.requests()[sid]["text"] for sid in ("P1", "P2"))
        self.assertEqual(one, "fix(core): reset the state\nThe state stayed.\n改动：2 files changed, https://github.com/o/r/compare/main...me:fix")
        self.assertEqual(two, one + "\n代码后来又改过，你上次写的没有用上。还合适就原样再发一次：\nMy words.")

    def test_a_merge_ends_what_waits_there_for_the_owners_words(self):
        # The owner on 2026-12-24, after four typed answers for the merged knip #2681: 『合并了就不用回了』. Until 2026-12-27 this test
        # said that a merge settles nothing. That holds for what a session can answer; the request and its messages end together, or
        # the messages stay owed where nobody sees them (grpc-gateway #7933).
        from factory.oss import thread_reply
        url, hour = "https://github.com/o/r/pull/5", dt.timedelta(hours=1)
        before = person_wrote(url, EARLIER - hour, "Why this way?")
        bound = person_wrote(url, EARLIER - hour / 2, "Please add a test.", item="runs/x")
        other = person_wrote("https://github.com/o/r/pull/6", EARLIER - 2 * hour, "And here?")
        step = {"kind": "step", "text": "Sign the CLA", "queued_at": EARLIER.isoformat()}
        def settled(message):
            return (messages.load()["messages"][message["id"]].get("settled") or {}).get("words")
        fresh = messages.load()
        merged = {"state": "MERGED", "mergedAt": (EARLIER + hour).isoformat()}
        row = {"url": url, "status": "merged", "merged_at": merged["mergedAt"]}
        for name, look in (("the ledger knows it", lambda: mailbus.reconcile_submitted(at=MORNING)), ("only GitHub does", lambda: self.digest())):
            write_json(messages.path(), fresh)
            self.waiting(R1={"kind": "hitl_reply", "pr_url": url, "queued_at": EARLIER.isoformat()}, S2=step)
            with self.subTest(name), patch.object(mailbus.ledger, "load", return_value=[row] if "ledger" in name else []), \
                    patch.object(thread_reply, "live_pr", return_value=merged), patch.object(messages, "handed", side_effect=lambda message: "item" in message):
                look()
                self.assertEqual(self.requests()["R1"]["status"], "withdrawn")
                self.assertEqual((settled(before), settled(bound), settled(other)), (mailbus.MERGED_IS_OVER, None, None))
                self.assertIsNone(mailbus.asked_owner(url, EARLIER - hour), "what is left there is not hidden by a request that is gone")
                self.assertFalse(any("R1" in mail.get_content() for mail in self.digest(at=MORNING + 12 * hour)), "it does not ride along either")

    def test_what_somebody_writes_after_the_merge_causes_a_mail(self):
        from factory.oss import thread_reply
        url, hour = "https://github.com/o/r/pull/5", dt.timedelta(hours=1)
        before = person_wrote(url, EARLIER - 3 * hour, "Why this way?")
        after = person_wrote(url, EARLIER - hour, "Could you write the release note yourself?")
        row = {"url": url, "status": "merged", "merged_at": (EARLIER - 2 * hour).isoformat()}
        self.waiting(R1={"kind": "hitl_reply", "pr_url": url, "queued_at": EARLIER.isoformat()})
        with patch.object(mailbus.ledger, "load", return_value=[row]), patch.object(thread_reply, "live_pr", side_effect=AssertionError("the ledger knows it")):
            mailbus.reconcile_submitted(at=MORNING)
            self.assertEqual(self.requests()["R1"]["status"], "pending")
            self.assertEqual([message["id"] for message in messages.on_thread(url)], [after["id"]])
            self.assertEqual(messages.load()["messages"][before["id"]]["settled"]["words"], mailbus.MERGED_IS_OVER)
            self.assertEqual(len(self.digest()), 1)

    def test_a_pr_that_was_closed_causes_no_mail_and_settles_no_message(self):
        from factory.oss import thread_reply
        url = "https://github.com/o/r/pull/5"
        person_wrote(url, EARLIER - dt.timedelta(hours=1), "Why this way?")
        def setup(**more):
            self.waiting(R1={"kind": "hitl_reply", "pr_url": url, "expected_head_sha": "abc", **more})
        for state, mails in (("CLOSED", 0), ("OPEN", 1), (SystemExit("502"), 1)):
            setup(queued_at=EARLIER.isoformat())
            answer = {"side_effect": state} if isinstance(state, SystemExit) else {"return_value": {"state": state}}
            with self.subTest(state=state), patch.object(thread_reply, "live_pr", **answer):
                self.assertEqual((len(self.digest()), self.requests()["R1"]["status"]), (mails, "pending"))
        with patch.object(mailbus.ledger, "load", return_value=[{"url": url, "status": "closed"}]):
            setup()
            mailbus.reconcile_submitted(at=MORNING)
            self.assertEqual((self.requests()["R1"]["status"], len(messages.on_thread(url))), ("pending", 1), "the message is still owed")
            setup(queued_at=EARLIER.isoformat())
            self.waiting(R1=self.requests()["R1"], S2={"kind": "step", "text": "Sign the CLA", "queued_at": EARLIER.isoformat()})
            self.assertEqual(len(self.digest()), 1)
            self.assertNotIn("queued_at", self.requests()["R1"], "it goes with the next mail that something else causes")
            setup()
            with patch.object(thread_reply, "live_pr", return_value={"state": "CLOSED"}), patch.object(thread_reply, "comment", return_value=url + "#x") as posted:
                self.assertEqual(mailbus._default_apply_action({**self.requests()["R1"], "pr_url": url}, "APPROVE", "Because of X.", "<m@ex>")["status"], "replied")
            posted.assert_called_once()
        messages.path().unlink()
        setup()
        with patch.object(thread_reply, "live_pr", return_value={"state": "CLOSED"}), patch.object(thread_reply, "comment") as posted:
            mailbus.poll_and_apply(at=MORNING, cfg=make_cfg(), imap_fetch=lambda c, s: [("INBOX", gmail_reply("Thanks, done."))])
        posted.assert_not_called()
        self.assertEqual((self.requests()["R1"]["status"], self.digest(at=MORNING + dt.timedelta(hours=13))), ("withdrawn", []))

    def test_the_owner_is_not_asked_to_decide_about_a_pr_that_is_over(self):
        # rollup-plugin-dts #424, 2026-12-24: the maintainer closed it, the lane was stopped, and the mail still asked for a decision.
        from factory.core import notify
        from factory.oss import thread_reply
        step = "Decide whether to resubmit it yourself: https://github.com/o/r/pull/5#issuecomment-7"
        def states(*answers):
            return patch.object(thread_reply, "live_pr", side_effect=answers)
        def ask(*answers, words=step):
            with patch.object(mailbus, "load_mail_config", return_value=make_cfg()), states(*answers):
                return notify.ask_owner("o/r #5 needs a decision", words)
        for state in ("CLOSED", "MERGED"):
            self.assertEqual(ask({"state": state}), {"ok": True, "queued": False, "pr_over": True})
        self.assertEqual(self.requests(), {})
        self.assertTrue(ask({"state": "CLOSED"}, {"state": "OPEN"}, words=step + " and https://github.com/o/r/pull/6")["queued"])
        self.assertTrue(ask(words="Sign the CLA at https://cla.example/o/r?pr=9")["queued"], "a signature page is no PR link")
        self.assertTrue(ask(SystemExit("502"), words=step.replace("/5#", "/7#"))["queued"], "unreadable: the mail looks again")
        with states({"state": "CLOSED"}, {"state": "OPEN"}, {"state": "CLOSED"}):
            (mail,) = self.digest(at=MORNING + dt.timedelta(days=30))
        self.assertEqual([entry["status"] for entry in self.requests().values()], ["asked", "asked", "withdrawn"])
        self.assertIn("cla.example", mail.get_content())

    def test_the_owner_is_not_asked_to_describe_a_pr_whose_issue_is_taken(self):
        # knip #2707: another PR was open since the evening, and the morning mail still asked for the words.
        taken = "open PR https://github.com/o/r/pull/8 claims this fix"
        item = Mock(dir=self.root / "item", meta={"repo": "o/r", "branch": "fix"})
        item.head_sha.return_value = "b" * 40
        with patch.object(mailbus, "Item", return_value=item):
            self.taken.return_value = taken
            refused = mailbus.request_pr("x", pusher=Mock(side_effect=AssertionError("nothing is pushed")), cfg=make_cfg())
            self.assertEqual((refused["ok"], taken in refused["reason"], self.requests()), (False, True, {}))
            for answer, mails, status in ((taken, 0, "withdrawn"), ("", 1, "pending"), (SystemExit("502"), 1, "pending")):
                self.waiting(P1={"kind": "hitl_pr", "queued_at": EARLIER.isoformat()})
                self.taken.side_effect = [answer]
                with self.subTest(answer=answer):
                    self.assertEqual((len(self.digest()), self.requests()["P1"]["status"]), (mails, status))
        self.taken_check.stop()
        from factory.oss import qualify
        for found, reason in (({"verdict": "skip", "skip": [taken]}, taken), ({"verdict": "ok", "skip": []}, "")):
            with patch.object(qualify, "run", return_value=found) as run:
                self.assertEqual(mailbus._taken(Mock(meta={"repo": "o/r", "issue": 7})), reason)
            run.assert_called_once_with("o/r", 7, [], "issue", None)
        self.taken_check.start()

    def test_the_owner_is_not_asked_to_describe_a_pr_that_was_set_aside(self):
        self.taken_check.stop()
        self.assertEqual(mailbus._taken(Mock(meta={"repo": "o/r", "issue": 7, "status": "parked"})), "the item is parked")
        self.taken_check.start()

    def test_an_answer_that_was_not_used_is_told_once(self):
        # assistant-ui #11647, 2026-12-25: a description sent as an answer to a step went nowhere and nobody said so.
        self.waiting(S1={"kind": "step", "status": "asked"})
        words = make_inbound(message_id="<words@x>", in_reply_to="<oss-factory-digest-1@x>", body="Follow-up to #5.\n\n" + "Releases the state. " * 8)
        short = make_inbound(message_id="<short@x>", in_reply_to="<oss-factory-digest-1@x>", body="Done, I signed it.")
        for _ in range(2):
            done, _ = self.poll(words, short)
            self.assertEqual(done, [])
        told = [entry for entry in self.requests().values() if entry["status"] == "pending"]
        self.assertEqual(len(told), 1)
        self.assertIn("Follow-up to #5. Releases the state.", told[0]["text"])

    def test_all_comments_on_one_pr_are_one_request_with_one_answer(self):
        item = Mock(dir=self.root / "runs" / "x", meta={"repo": "o/r", "pr_url": "https://github.com/o/r/pull/5"})
        item.head_sha.return_value = "abc"
        def ask(quote, comment, at=EARLIER):
            with patch.object(mailbus, "Item", return_value=item):
                return mailbus.request_reply("x", quote, notes="fixed in abc", comment_id=comment, at=at, cfg=make_cfg())["short_id"]
        self.assertEqual(ask("Please fold the cases.", 11), "R1")
        self.assertEqual(self.requests()["R1"]["comment_id"], 11, "a single comment is answered in its thread")
        self.assertEqual([ask("Drop the scan.", 12), ask("Drop the scan.", 12), ask("Why?", None, EARLIER + dt.timedelta(hours=1))], ["R1"] * 3)
        entry = self.requests()["R1"]
        self.assertEqual(([said["quote"] for said in entry["quotes"]], entry["comment_id"]), (["Please fold the cases.", "Drop the scan.", "Why?"], None))
        self.assertEqual(mailbus.asked_owner("https://github.com/o/r/pull/5", EARLIER + dt.timedelta(minutes=50)), "R1")
        with patch.object(mailbus, "_pr_over", return_value=False):
            text = self.digest()[0].get_content()
        self.assertEqual((text.count("#R1"), text.count("https://github.com/o/r/pull/5")), (1, 1))
        for part in ("1. 维护者：Please fold the cases.", "3. 维护者：Why?", "已做：fixed in abc", "直接回复这封信就行"):
            self.assertIn(part, text)
        self.assertEqual(ask("One more thing.", 13), "R2", "what comes after the mail waits for the next one")

    def test_one_answer_can_hold_the_words_for_several_requests(self):
        def setup():
            self.waiting(P1={"kind": "hitl_pr"}, R2={"kind": "hitl_reply", "pr_url": "u"}, R3={"kind": "hitl_reply", "pr_url": "v"})
        skip = lambda *names: [(name, "SKIP", "") for name in names]
        for typed, expected, again in (
                ("#P1 Reads `--config`.<br><br>Follow-up to #12.<br><br>#R2<br>Done, thanks.<br>SKIP #R3",
                 [("P1", "PROSE", "Reads `--config`.\n\nFollow-up to #12."), ("R2", "PROSE", "Done, thanks."), *skip("R3")], []),
                ("SKIP", skip("P1", "R2", "R3"), []), ("skip.", skip("P1", "R2", "R3"), []),
                ("SKIP #R2, R3<br>#P1 Text.", [*skip("R2", "R3"), ("P1", "PROSE", "Text.")], []),
                ("SKIP #R2 and #R3!", skip("R2", "R3"), []), ("SKIP: #R2, #R3", skip("R2", "R3"), []), ("SKIP R2<br>#P1 Text.", [*skip("R2"), ("P1", "PROSE", "Text.")], []),
                ("SKIP R2, not needed", [("R2", "SKIP", "not needed")], []),
                ("- #P1 One.<br>- **#R2** Two.<br><b>#R3</b> Three.", [("P1", "PROSE", "One."), ("R2", "PROSE", "Two."), ("R3", "PROSE", "Three.")], []),
                ("你好，<br>#R2 已经改好了。", [("R2", "PROSE", "已经改好了。")], []), ("Hi,<br><br>#R2 Done.", [("R2", "PROSE", "Done.")], []),
                ("Thanks, skip R2.<br><br>#P1 Text.", [("P1", "PROSE", "Text.")], ["R2", "R3"]), ("Hi, I fixed R2 too.<br>#P1 Text.", [("P1", "PROSE", "Text.")], ["R2", "R3"]),
                ("#R2 First half.<br>#R2 Second half.", [("R2", "PROSE", "First half.\n\nSecond half.")], []),
                # Words without a number are never guessed to belong to a request.
                ("Fixes the loader.<br>#R2 Done.", [("R2", "PROSE", "Done.")], ["P1", "R3"]), ("Fixes the loader.<br>SKIP #R2", skip("R2"), ["P1", "R3"]),
                ("Fixes the parser, see #R3 for context.<br><br>#P1 Adds tests.", [("P1", "PROSE", "Adds tests.")], ["R2", "R3"]),
                ("About #R2: I fixed the parser.", [], ["P1", "R2", "R3"]), ("Which one is this for?", [], ["P1", "R2", "R3"]),
                ("#R2 Only this one.", [("R2", "PROSE", "Only this one.")], []), ("#R9 For a closed one.", [], [])):
            with self.subTest(typed=typed):
                setup()
                done, said = self.poll(gmail_reply(typed))
                self.assertEqual(done, expected)
                self.assertEqual([sid for row in said["processed"] if row["status"] == "ambiguous" for sid in row["candidates"]], again)
                self.assertEqual(self.poll(gmail_reply(typed))[0], [], "each answer counts once")
        setup()
        self.poll(gmail_reply("Which one is this for?"))
        with patch.object(mailbus, "_pr_over", return_value=False):
            text = self.digest(at=MORNING + dt.timedelta(hours=12))[0].get_content()
        self.assertEqual(text.count("「Which one is this for?」"), 1)

    def test_an_answer_that_waits_for_github_does_not_undo_or_hold_up_the_others(self):
        self.waiting(R1={"kind": "hitl_reply"}, R2={"kind": "hitl_reply"})
        mail = gmail_reply("#R1 First.<br>#R2 Second.")
        down = {"R1": {"ok": False, "status": "reply_failed", "retry": True, "reason": "502"}, "R2": {"ok": True, "status": "replied"}}
        self.assertEqual([name for name, *_ in self.poll(mail, outcome=down)[0]], ["R1", "R2"])
        self.assertEqual(self.poll(mail, outcome=down)[0], [("R1", "PROSE", "First.")])
        self.assertEqual({sid: entry["status"] for sid, entry in self.requests().items()}, {"R1": "pending", "R2": "replied"})
        for _ in range(mailbus.REPLY_TRIES):
            self.poll(mail, outcome=down)
        self.assertEqual(self.poll(mail, outcome=down)[0], [], "the owner is asked instead")
        # A greeting above the numbers never takes the place of an answer that has to wait.
        self.waiting(P1={"kind": "hitl_pr"}, P2={"kind": "hitl_pr"})
        full = {"P1": {"ok": False, "status": "submit_failed", "reason": "window full"}}
        self.assertEqual([body for _, _, body in self.poll(gmail_reply("Hi there,<br><br>#P1<br>My description.<br><br>#P2<br>Second."), outcome=full)[0]], ["My description.", "Second."])
        self.waiting(R1={"kind": "hitl_reply"}, R2={"kind": "hitl_reply"})
        for _ in range(mailbus.REPLY_TRIES):
            self.poll(mail, outcome=down)
        self.assertIn("请原样再回一次", self.requests()["R1"]["note"])
        # What a shift goes on with stays open; it is not started again while the other part waits.
        self.waiting(R1={"kind": "hitl_reply"}, P2={"kind": "hitl_pr"})
        mail, down["P2"] = gmail_reply("#R1 First.<br>#P2 Second."), {"ok": False, "status": "submit_failed", "reason": "gate"}
        self.assertEqual([[name for name, *_ in self.poll(mail, outcome=down)[0]] for _ in range(2)], [["R1", "P2"], ["R1"]])
        self.assertEqual(mailbus.asked_in(self.requests(), "<oss-factory-digest-1@x>"), ["R1"])

        def crash(*args):
            raise RuntimeError("no such checkout")
        mail = gmail_reply("#R1 First.<br>#R2 Second.")
        self.waiting(R1={"kind": "hitl_reply"}, R2={"kind": "hitl_reply"})
        out = mailbus.poll_and_apply(at=MORNING, cfg=make_cfg(), imap_fetch=lambda c, s: [("INBOX", mail)], apply_action=crash)
        self.assertEqual([(row["short_id"], row["status"], row["retry"]) for row in out["processed"]], [("R1", "failed", True), ("R2", "failed", True)])

    def test_a_gmail_reply_is_read_with_the_lines_the_owner_typed(self):
        for typed, text in (
                ("Good call!<br><br>- Plugins with patterns now resolve the shared config so Vitest uses its `test.include`.<br>- One <b>more</b><b></b>",
                 "Good call!\n\n- Plugins with patterns now resolve the shared config so Vitest uses its `test.include`.\n- One **more**"),
                ('See [the review](<a href="https://x.example/r">https://x.example/r</a>) and <a href="http://foo.md">foo.md</a>, <a href="https://x.example/doc">the docs</a>.',
                 "See [the review](https://x.example/r) and foo.md, [the docs](https://x.example/doc)."),
                ("<div>Adds `Map&lt;T&gt;` &amp;&amp; more</div><div><br></div><div>&gt; Existing behavior: skip.</div><div><br></div><div>From: the benchmark, p99 fell.</div>",
                 "Adds `Map<T>` && more\n\n> Existing behavior: skip.\n\nFrom: the benchmark, p99 fell."),
                ("<ol><li>one</li><li>two</li></ol><blockquote class='gmail_quote'>said<br>before</blockquote>Yes.", "1. one\n1. two\n> said\n> before\nYes."),
                ("```<br>if a:<br>&nbsp; &nbsp; b<br>--<br>```<br><br>After.", "```\nif a:\n    b\n--\n```\n\nAfter."),
                ("Text.<div class='gmail_signature'>Owner<br>Example Ltd</div>", "Text.")):
            with self.subTest(typed=typed):
                self.assertEqual(mailtext.typed(gmail_reply(typed)), (text, True, ""))
        plain = make_inbound(body="Only plain.")
        self.assertEqual(mailtext.typed(plain), ("Only plain.\n", False, ""))
        for signature in ('<div class="gmail_signature_prefix">-- </div><div class="gmail_signature">Owner</div>', "<div>Sent from my iPhone</div>", "<div>-- </div><div>Owner</div>"):
            self.waiting(P7={"kind": "hitl_pr"})
            self.assertEqual(self.poll(gmail_reply("Text." + signature))[0], [("P7", "PROSE", "Text.")])

    def test_an_answer_between_the_lines_of_our_mail_is_asked_for_again(self):
        def between(text):
            msg = make_inbound(message_id="<b@x>", in_reply_to="<oss-factory-digest-1@x>", body="x")
            msg.add_alternative(f'<div dir="ltr">Hi,</div><br><div class="gmail_quote"><div class="gmail_attr">On Thu, Dec 24, 2026 at 9:05 AM factory wrote:<br></div>'
                                f'<blockquote class="gmail_quote"><div>有 1 件事要你处理。</div></blockquote>{text}<blockquote class="gmail_quote">#P7 x</blockquote></div>', subtype="html")
            return msg
        for text, answered, status in (("<div>Reads the config.</div>", [], "empty"), ("<div><br></div>", [("P7", "PROSE", "Hi,")], "submitted")):
            self.waiting(P7={"kind": "hitl_pr"})
            done, said = self.poll(between(text))
            self.assertEqual((done, said["processed"][0]["status"]), (answered, status))
        old = make_inbound(message_id="<o@x>", in_reply_to="<oss-factory-digest-1@x>", body="x")
        old.add_alternative('<div>Text.</div><div class="gmail_quote">On Thu, Dec 24, 2026 at 9:05 AM factory &lt;a@example.com&gt; wrote:<br><blockquote class="gmail_quote">x</blockquote></div>', subtype="html")
        self.waiting(P7={"kind": "hitl_pr"})
        self.assertEqual(self.poll(old)[0], [("P7", "PROSE", "Text.")], "the attribution is not an answer")
        both = make_inbound(message_id="<i@x>", in_reply_to="<oss-factory-digest-1@x>", body="x")
        both.add_alternative('<div>Hi,</div><div class="gmail_quote">On Thu, Dec 24, 2026 at 9:05 AM factory &lt;a@example.com&gt; wrote:<br><blockquote>q1</blockquote>'
                             '<div>Reads the config.</div><blockquote>q2</blockquote></div>', subtype="html")
        self.waiting(P7={"kind": "hitl_pr"})
        done, said = self.poll(both)
        self.assertEqual((done, said["processed"][0]["status"]), ([], "empty"))

    def test_a_reply_from_another_mail_program_is_read_too(self):
        def html(body):
            msg = make_inbound(message_id="<h@x>", in_reply_to="<oss-factory-digest-1@x>", body="x")
            msg.add_alternative(body, subtype="html")
            return msg
        for body, text in (
                ("<div>My answer.</div><hr><div><b>From:</b> factory<br><b>Sent:</b> Thursday<br><b>To:</b> x<br><b>Subject:</b> y</div><div>#P7 old mail</div>", "My answer."),
                ('<div>My answer.</div><blockquote><a href="https://github.com/o/r/issues/1">the old comment</a> says this</blockquote>', "My answer."),
                ("<div>Adds an example:</div><pre>```text\nFrom: parser\nTo: renderer\n```</pre><div>Done.</div>", "Adds an example:\n```text\nFrom: parser\nTo: renderer\n```\nDone.")):
            with self.subTest(body=body):
                self.waiting(P7={"kind": "hitl_pr"})
                self.assertEqual(self.poll(html(body))[0], [("P7", "PROSE", text)])

    def test_a_quote_or_a_header_word_among_the_owners_own_lines_is_kept(self):
        keep = "Fix.\n\n> Existing: skip.\n\nFrom: the benchmark, p99 fell.\n\n```\n--\na\n```\n\nOn 2 of 3 machines it was slow."
        for quote in ("", "\n\nOn Dec 23, 2026, at 17:37, factory <owner@example.com>\nwrote:\n\n> x\n> y", "\n\n> x\n>\n> y",
                      "\n\nFrom: factory <owner@example.com>\nSent: Wednesday\nTo: x\nSubject: y\n\nold text",
                      "\n\n<owner@example.com> 于2026年12月18日周五 06:06写道：\n> x", "\n\nSent from my iPhone"):
            with self.subTest(quote=quote):
                self.assertEqual(mailbus.strip_quoted_reply(keep + quote), keep)

    def test_the_owner_is_asked_again_only_in_the_next_mail_and_only_when_needed(self):
        for outcome, status, waits in (
                ({"ok": True, "status": "submitted"}, "submitted", False), ({"ok": True, "status": "skipped"}, "skipped", False),
                ({"ok": False, "status": "submit_failed", "reason": "gate"}, "pending", False), ({"ok": False, "status": "item_missing"}, "item_missing", False),
                ({"ok": False, "status": "stale_sha", "unused": "words"}, "stale_sha", False),
                ({"ok": False, "status": "unclear", "ask_again": "分不清"}, "pending", True)):
            with self.subTest(outcome=outcome):
                self.waiting(P7={"kind": "hitl_pr"})
                done, _ = self.poll(gmail_reply("Reads `--config`."), outcome=outcome)
                self.assertEqual(done, [("P7", "PROSE", "Reads `--config`.")])
                entry = self.requests()["P7"]
                self.assertEqual((entry["status"], "queued_at" in entry), (status, waits))
                self.assertEqual(len(self.digest(at=MORNING + dt.timedelta(minutes=30))), 0)
                self.assertEqual(len(self.digest(at=MORNING + dt.timedelta(hours=12))), int(waits))

    def test_an_answer_without_readable_words_is_asked_again(self):
        for typed in ("", f"{mailbus.VERBATIM}<br>#P7 mixed with the old mail"):
            self.waiting(P7={"kind": "hitl_pr"})
            done, said = self.poll(gmail_reply(typed))
            self.assertEqual((done, said["processed"][0]["status"], self.requests()["P7"]["note"]), ([], "empty", mailbus.NO_WORDS))
        self.waiting(P7={"kind": "hitl_pr"})
        self.assertEqual(self.poll(gmail_reply("", in_reply_to="<other@x>"))[1]["processed"], [], "not an answer to a request")

    def test_words_for_a_request_that_a_newer_one_replaced_are_quoted_in_the_newer_one(self):
        folder = self.root / "item"
        item = Mock(dir=folder, meta={"repo": "o/r"})
        item.file.side_effect = lambda name: folder / name
        item.head_sha.return_value = "new"
        def answer(typed, newer, becomes="stale_sha"):
            self.waiting(P1={"kind": "hitl_pr", "item_target": "runs/x", "expected_head_sha": "old", "message_id": "<oss-factory-digest-1@x>"},
                         P2={"kind": "hitl_pr", "item_target": "runs/x", "expected_head_sha": "new", **newer})
            (folder / "owner-prose.md").write_text("Newer words.\n")
            (folder / "owner-prose.json").write_text('{"head_sha": "new"}')
            with patch.object(mailbus, "Item", return_value=item), patch.object(mailbus, "ship_owner_prose") as shipped:
                mailbus.poll_and_apply(at=MORNING, cfg=make_cfg(), imap_fetch=lambda c, s: [("INBOX", gmail_reply(typed))])
            shipped.assert_not_called()
            self.assertEqual((self.requests()["P1"]["status"], self.requests()["P1"]["superseded_by"]), (becomes, "P2"))
            self.assertEqual((folder / "owner-prose.md").read_text(), "Newer words.\n", "what is bound to the new code stays")
            return self.requests()["P2"]
        for typed in ("Reads `--config`.", "#P1 Reads `--config`."):
            for newer in ({"queued_at": EARLIER.isoformat()}, {"message_ids": ["<oss-factory-digest-2@x>"]}):
                with self.subTest(typed=typed, newer=newer):
                    entry = answer(typed, newer)
                    self.assertTrue(entry["text"].endswith("还合适就原样再发一次：\nReads `--config`."))
                    self.assertIn("queued_at", entry, "one that was mailed already is mailed again")
        self.assertNotIn("queued_at", answer("Late.", {"message_ids": [], "answered_at": EARLIER.isoformat()}), "the owner answered the newer one")
        self.assertEqual(self.poll(gmail_reply("Anything.", message_id="<later@x>"))[0], [], "once settled it takes no more answers")
        # An answer to the old mail that cannot be used is asked for again under the number that counts now.
        for typed in ("Drop the flag.", ""):
            entry = answer(typed, {"message_ids": ["<oss-factory-digest-2@x>"]}, "superseded")
            self.assertTrue(entry["note"] and entry["queued_at"])

    def test_a_request_answered_before_comes_back_when_the_next_answer_is_unclear(self):
        self.waiting(P7={"kind": "hitl_pr", "answered_at": EARLIER.isoformat()})
        self.poll(gmail_reply("A new text."), outcome={"ok": False, "status": "prose_refused", "ask_again": "请重写一版"})
        self.assertIn("请重写一版", self.digest(at=MORNING + dt.timedelta(hours=12))[0].get_content())

    def test_an_answer_to_code_that_changed_meanwhile_is_asked_for_again(self):
        self.state.mkdir(parents=True, exist_ok=True)
        entry = {"short_id": "R1", "kind": "hitl_reply", "pr_url": "https://github.com/o/r/pull/5", "created_at": "2026-12-23T10:00:00+00:00"}
        since = dt.datetime(2026, 12, 23, 9, tzinfo=dt.timezone.utc)
        for status, asked in (("pending", "R1"), ("skipped", "R1"), ("replied", "R1"), ("stale_sha", None)):
            (self.state / "mail-pending.json").write_text(json.dumps({"seq": {"P": 0, "R": 1, "W": 0}, "items": {"R1": {**entry, "status": status}}}))
            self.assertEqual(mailbus.asked_owner("https://github.com/o/r/pull/5", since), asked, status)

    def test_sender_verification_rejects_spoofing_and_factory_echoes(self):
        cfg = make_cfg()
        echo = make_inbound(origin_header=mailbus.ORIGIN_VALUE)
        self.assertEqual(mailbus.verify_sender(echo, cfg, "INBOX")[0], False)

        spoof_addr = make_inbound(sender="attacker@evil.example")
        self.assertEqual(mailbus.verify_sender(spoof_addr, cfg, "INBOX")[0], False)

        no_auth = make_inbound(sender="owner@example.com", auth_results="")
        self.assertEqual(mailbus.verify_sender(no_auth, cfg, "INBOX")[0], False)
        # Sent folder from authenticated IMAP account is accepted even without Authentication-Results
        self.assertEqual(mailbus.verify_sender(no_auth, cfg, "[Gmail]/Sent Mail")[0], True)

        for results, accepted in (
                (ALIGNED.format("example.com"), True), ("mx.google.com; dkim=pass header.i=@example.com header.s=a", True),
                ("mx.google.com;       dkim=pass\theader.d=example.com; spf=fail", True), ("mx.google.com; dmarc=pass (p=NONE) header.from=example.com", True),
                # somebody else's server signed it, whatever the From line says
                (ALIGNED.format("evil.example"), False), ("mx.google.com; dkim=pass; spf=pass", False),
                (ALIGNED.format("evil.example").replace("header.from=evil.example", "header.from=example.com").replace("dmarc=pass", "dmarc=fail"), False),
                ("mx.google.com; dkim=pass header.i=@example.com.evil.example", False), ("mx.google.com; dkim=pass header.i=@myexample.com.test", False), ("mx.google.com; dkim=pass header.i=@not{}".format("example.com"), False),
                ('mx.google.com; dkim=pass header.i="a@example.com b"@evil.example', False),
                ("mx.google.com; dkim=pass (header.i=@example.com ) header.i=@evil.example", False),
                ("mx.google.com; spf=pass (google.com: domain of a)dkim=pass header.i=@example.com (b@evil.example designates 192.0.2.1) smtp.mailfrom=x", False),
                ("mx.google.com; dkim=fail header.i=@example.com; spf=pass smtp.mailfrom=x@evil.example", False)):
            with self.subTest(results=results):
                self.assertEqual(mailbus.verify_sender(make_inbound(sender="Owner <owner@example.com>", auth_results=results), cfg, "INBOX")[0], accepted)
        forged = make_inbound(auth_results=ALIGNED.format("evil.example"))
        forged["Authentication-Results"] = ALIGNED.format("example.com")
        self.assertFalse(mailbus.verify_sender(forged, cfg, "INBOX")[0], "a header below the server's own is the sender's")
        away = make_inbound(body="I am away.")
        away["Auto-Submitted"] = "auto-replied"
        self.assertEqual(mailbus.verify_sender(away, cfg, "INBOX"), (False, "automatic-reply"))

    def test_demux_precedence_ambiguity_and_idempotency(self):
        cfg = make_cfg()
        when = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.timezone.utc)
        self.state.mkdir(parents=True, exist_ok=True)
        pending = {
            "seq": {"P": 2, "R": 0, "W": 0},
            "items": {
                "P1": {"short_id": "P1", "kind": "hitl_pr", "status": "pending", "message_id": "<oss-factory-P1@software-factory.invalid>",
                       "item_dir": str(self.root / "item1"), "expected_head_sha": "aaa111"},
                "P2": {"short_id": "P2", "kind": "hitl_pr", "status": "pending", "message_id": "<oss-factory-P2@software-factory.invalid>",
                       "item_dir": str(self.root / "item2"), "expected_head_sha": "bbb222"},
            },
        }
        for name in ("item1", "item2"):
            (self.root / name).mkdir()
            (self.root / name / "item.json").write_text(json.dumps({"repo": "webpro-nl/knip", "status": "preparing"}))
        (self.state / "mail-pending.json").write_text(json.dumps(pending))

        # Ambiguous reply (2 pending, no In-Reply-To, no #ID) must refuse and request clarification
        amb = make_inbound(message_id="<m-amb@ex>", body="Looks good, fix cache.")
        applied = []
        res1 = mailbus.poll_and_apply(
            at=when, cfg=cfg,
            imap_fetch=lambda c, s: [("INBOX", amb)],
            apply_action=lambda e, v, b, mid: applied.append((e["short_id"], v, b)) or {"ok": True, "status": "submitted"},
        )
        self.assertEqual(applied, [])
        self.assertEqual((res1["processed"][0]["status"], res1["processed"][0]["candidates"]), ("ambiguous", ["P1", "P2"]))
        self.assertIn("Looks good, fix cache.", self.requests()["P1"]["note"])

        # Explicit #P2 routes cleanly even without In-Reply-To
        tagged = make_inbound(message_id="<m-p2@ex>", body="#P2 Handle nested extends cleanly.")
        res2 = mailbus.poll_and_apply(
            at=when, cfg=cfg,
            imap_fetch=lambda c, s: [("INBOX", tagged)],
            apply_action=lambda e, v, b, mid: applied.append((e["short_id"], v, b)) or {"ok": True, "status": "submitted", "reply": "ok"},
        )
        self.assertEqual(applied, [("P2", "PROSE", "Handle nested extends cleanly.")])
        self.assertEqual(res2["processed"][0]["short_id"], "P2")

        # Polling the exact same message again is an idempotent no-op
        res3 = mailbus.poll_and_apply(
            at=when, cfg=cfg,
            imap_fetch=lambda c, s: [("INBOX", tagged)],
            apply_action=lambda e, v, b, mid: applied.append(("DUPLICATE",)) or {"ok": True},
        )
        self.assertEqual(res3["processed"], [])
        self.assertEqual(len(applied), 1)

    def test_sha_mismatch_refuses_stale_pr_submission(self):
        item_dir = self.root / "item-stale"
        item_dir.mkdir()
        (item_dir / "item.json").write_text(json.dumps({"repo": "webpro-nl/knip", "branch": "fix-x"}))
        fake_item = Mock(dir=item_dir, meta={"repo": "webpro-nl/knip", "branch": "fix-x"})
        fake_item.head_sha.return_value = "newsha999999"
        entry = {"short_id": "P1", "kind": "hitl_pr", "item_dir": str(item_dir), "expected_head_sha": "oldsha111111"}
        with patch.object(mailbus, "Item", return_value=fake_item):
            out = mailbus._default_apply_action(entry, "PROSE", "Human description", "<m1@ex>")
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "stale_sha")

    def test_policy_and_submit_email_hitl_unlock_with_matching_owner_prose(self):
        lane_data = {"depth": [{"repo": "webpro-nl/knip", "state": "active", "reason": "Core pool", "since": "2026-12-15", "prose_mode": "email-hitl"}], "explore": []}
        rules = {"repo": "webpro-nl/knip", "flags": {"human_prose": ["AI_POLICY.md:11: write descriptions yourself"]}}
        with patch.object(lanes, "read_json", return_value=lane_data):
            # Preparation is allowed when human_prose is the only flag on an email-hitl lane
            self.assertEqual(policy.blockers(rules), [])
            # But ai_ban is still strictly blocked
            banned = {"repo": "webpro-nl/knip", "flags": {"ai_ban": ["CONTRIBUTING.md:1: no AI PRs"]}}
            self.assertEqual(policy.blockers(banned), ["CONTRIBUTING.md:1: no AI PRs"])

            # Submit stays blocked without owner-prose.md matching HEAD, and unblocks once matching owner-prose exists
            item_dir = self.root / "knip-item"
            item_dir.mkdir()
            fake_item = Mock(dir=item_dir, meta={"repo": "webpro-nl/knip"})
            fake_item.file.side_effect = lambda name: item_dir / name
            fake_item.head_sha.return_value = "deadbeef1234"
            self.assertIsNotNone(submit.email_hitl_block("webpro-nl/knip", fake_item))

            (item_dir / "owner-prose.md").write_text("Fix stale extends cache.\n", encoding="utf-8")
            (item_dir / "owner-prose.json").write_text(json.dumps({"head_sha": "deadbeef1234", "email_message_id": "<m@ex>"}))
            self.assertIsNone(submit.email_hitl_block("webpro-nl/knip", fake_item))
            self.assertEqual(submit.owner_prose(fake_item), "Fix stale extends cache.")

            # Changing HEAD invalidates old owner prose
            fake_item.head_sha.return_value = "cafebabe5678"
            self.assertIsNone(submit.owner_prose(fake_item))
            self.assertIsNotNone(submit.email_hitl_block("webpro-nl/knip", fake_item))



    def test_fetch_reads_the_localized_sent_mailbox_and_what_the_owners_other_address_sent(self):
        # zh-CN Gmail names Sent "[Gmail]/&XfJT0ZCuTvY-"; a reply to oneself has an unauthenticated received copy.
        subject = mailbus.week_subject("2026-W51")
        own = make_inbound(subject="Re: " + subject, message_id="<own@mail.example.com>", auth_results=None,
                           body="Owner prose.")
        qq = make_inbound(sender="10001@qq.example", subject="回复：Re: " + subject, message_id="<tencent_1@qq.example>",
                          auth_results=ALIGNED.format("qq.example"), body="#P1 Prose.")
        spoof = make_inbound(sender="10001@qq.example", subject="Re: " + subject, message_id="<spoof@evil>", auth_results=None, body="x")
        boxes = {'"[Gmail]/&XfJT0ZCuTvY-"': [own], '"[Gmail]/&YkBnCZCuTvY-"': [own, qq, spoof], "INBOX": [own, spoof]}

        class FakeIMAP:
            def __init__(self, *args, **kwargs):
                self.box = None
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def login(self, *args):
                return "OK", []
            def list(self):
                return "OK", [b'(\\HasNoChildren) "/" "INBOX"',
                              b'(\\HasChildren \\Noselect) "/" "[Gmail]"',
                              b'(\\HasNoChildren \\Sent) "/" "[Gmail]/&XfJT0ZCuTvY-"',
                              b'(\\All \\HasNoChildren) "/" "[Gmail]/&YkBnCZCuTvY-"']
            def select(self, name, readonly=False):
                if name not in boxes:
                    return "NO", [b"unknown mailbox"]
                self.box = name
                return "OK", [b"1"]
            def search(self, charset, *criteria):
                sender = criteria[1].strip('"') if criteria[0] == "FROM" else ""
                return "OK", [" ".join(str(i + 1) for i, m in enumerate(boxes[self.box]) if sender in m["From"]).encode()]
            def fetch(self, num, spec):
                return "OK", [(b"1 (RFC822)", boxes[self.box][int(num) - 1].as_bytes())]

        cfg = {**make_cfg(), "owner_addresses": ["10001@qq.example", "owner@example.com"]}
        with patch.object(mailbus.imaplib, "IMAP4_SSL", FakeIMAP):
            fetched = mailbus._default_imap_fetch(cfg, [subject])
        self.assertEqual([(label, m["Message-ID"]) for label, m in fetched],
                         [(mailbus.SENT_LABEL, "<own@mail.example.com>"), (mailbus.RECEIVED_LABEL, "<tencent_1@qq.example>"),
                          (mailbus.RECEIVED_LABEL, "<spoof@evil>")])
        self.assertEqual([mailbus.verify_sender(m, cfg, label)[0] for label, m in fetched], [True, True, False])

        boxes.pop('"[Gmail]/&YkBnCZCuTvY-"')
        with patch.object(mailbus.imaplib, "IMAP4_SSL", FakeIMAP), self.assertRaisesRegex(mailbus.CommandError, "All Mail cannot be opened"):
            mailbus._default_imap_fetch(cfg, [subject])

        class NoSpecialUse(FakeIMAP):
            def list(self):
                return "OK", [b'(\\HasNoChildren) "/" "INBOX"']
        self.assertEqual(mailbus._mailbox(NoSpecialUse(), "\\Sent", mailbus.SENT_FALLBACK_MAILBOX), mailbus.SENT_FALLBACK_MAILBOX)
        self.assertEqual(mailbus._mailbox(NoSpecialUse(), "\\All", "INBOX"), "INBOX")

        class LiteralName(FakeIMAP):
            def list(self):
                return "OK", [(b'(\\HasNoChildren \\Sent) "/" {11}', b'Sent "Box"')]
        self.assertEqual(mailbus._mailbox(LiteralName(), "\\Sent", "INBOX"), '"Sent \\"Box\\""')

    def test_words_that_answer_no_request_go_nowhere(self):
        mail = "<oss-factory-digest-1@x>"
        pending = {"P1": {"short_id": "P1", "kind": "hitl_pr", "status": "pending", "message_id": mail}}
        self.assertEqual(mailbus.route("Owner prose.", mail, pending), ([(pending["P1"], "PROSE", "Owner prose.")], []))
        # An answer to a mail without a request, such as an old alert (2026-12-18), and a new mail that names none.
        self.assertEqual(mailbus.route("可以推进", "<oss-factory-alert-1@x>", pending), ([], []))
        self.assertEqual(mailbus.route("Owner prose.", "", pending), ([], ["P1"]))
        self.assertEqual(mailbus.route("#P1 Owner prose.", "", pending)[0], [(pending["P1"], "PROSE", "Owner prose.")])

    def test_imap_subject_criteria_splits_unicode_em_dash(self):
        subj = mailbus.week_subject("2026-W51")
        criteria = mailbus._imap_subject_criteria(subj)
        self.assertEqual(
            criteria,
            ["SUBJECT", '"[OSS Factory] Ops Thread"', "SUBJECT", '"2026-W51"'],
        )
        for token in criteria:
            token.encode("ascii")

    def test_owner_signature_is_dropped_from_typed_prose(self):
        with patch.dict(mailbus.CONFIG, {"private_terms": ["张三", "Jane Doe"]}):
            body = "Adds a plugin.\n\n- one\n- two\n\n\n张三"
            self.assertEqual(mailbus.strip_quoted_reply(body), "Adds a plugin.\n\n- one\n- two")
            quoted = "Fix the cache.\n\n张三\n> On Mon the factory wrote:\n> quoted diff"
            self.assertEqual(mailbus.strip_quoted_reply(quoted), "Fix the cache.")
            for signed in ("Adds a plugin.\n\nThanks,\nJane Doe", "Adds a plugin.\n  \nDoe Jane", "Adds a plugin.\n\n— 张三",
                           "Adds a plugin.\n\nThanks, Jane Doe", "Adds a plugin.\nThanks,\nJane Doe",
                           "Adds a plugin.\n\nKind regards,\nJane Doe", "Adds a plugin.\n\nBest wishes, Jane Doe.",
                           "Adds a plugin.\n\n谢谢\n张三"):
                self.assertEqual(mailbus.drop_signature(signed), "Adds a plugin.", signed)
            # Prose that names nobody, a lone name, and sentences that only mention a name are left alone.
            for keep in ("Adds a plugin.\n\nCloses #12.", "张三", "Adds a plugin.\n\nThanks!",
                         "Adds a plugin.\n\nTested by Jane Doe", "Adds a plugin.\n\nThanks,\nTested by Jane Doe",
                         "Adds a plugin.\n\nJane Doe reported this in the forum thread last week, with a repro."):
                self.assertEqual(mailbus.drop_signature(keep), keep)
        with patch.dict(mailbus.CONFIG, {"private_terms": []}):
            self.assertEqual(mailbus.drop_signature("Adds a plugin.\n\n张三"), "Adds a plugin.\n\n张三")

    def test_saved_prose_is_cleaned_when_read_for_submit(self):
        # P2 was saved with its signature before names were configured; the PR body must still go out without it.
        item_dir = self.root / "saved"
        item_dir.mkdir()
        (item_dir / "owner-prose.md").write_text("Adds a plugin.\n\n- one\n\n\n张三\n", encoding="utf-8")
        (item_dir / "owner-prose.json").write_text(json.dumps({"head_sha": "abc"}))
        fake_item = Mock(dir=item_dir, meta={"repo": "webpro-nl/knip"})
        fake_item.file.side_effect = lambda name: item_dir / name
        fake_item.head_sha.return_value = "abc"
        with patch.dict(mailbus.CONFIG, {"private_terms": ["张三"]}):
            self.assertEqual(submit.owner_prose(fake_item), "Adds a plugin.\n\n- one")

    def test_owner_prose_waits_quietly_while_the_repository_window_is_full(self):
        from factory.oss import plan

        item, runner = Mock(dir=self.root / "item", meta={"repo": "o/r"}), Mock()
        with patch.object(plan, "repo_rows", return_value=[]), patch.object(plan, "window_full", return_value="window full"):
            out = mailbus.ship_owner_prose(item, runner=runner)
        runner.assert_not_called()
        self.assertEqual((out["ok"], out["status"], out["step"]), (False, "submit_failed", "window"))
        self.assertNotIn("ask_again", out)

    def test_owner_prose_ships_through_the_ship_procedure_and_names_the_stopping_step(self):
        from factory.oss import plan

        room = patch.object(plan, "repo_rows", return_value=[])
        room.start()
        self.addCleanup(room.stop)
        item = Mock(dir=self.root / "item", meta={"repo": "o/r"})
        calls = []

        def stopped(ref):
            calls.append(ref)
            return {"ok": False, "pr_url": None, "warnings": [], "steps": [
                {"name": "item", "ok": True, "detail": "runs/x"},
                {"name": "preconditions", "ok": False, "detail": "3 new PRs today reach the day cap of 3"}]}

        out = mailbus.ship_owner_prose(item, runner=stopped)
        self.assertEqual(calls, [str(self.root / "item")])
        self.assertEqual((out["ok"], out["status"], out["step"]), (False, "submit_failed", "preconditions"))
        self.assertEqual((out["reason"], "ask_again" in out), ("3 new PRs today reach the day cap of 3", False))

        shipped = mailbus.ship_owner_prose(item, runner=lambda ref: {
            "ok": True, "pr_url": "https://github.com/o/r/pull/7", "warnings": [], "steps": []})
        self.assertEqual((shipped["ok"], shipped["status"]), (True, "submitted"))

        # The PR opened but a later step failed: it is submitted, and the warning stays in the log.
        opened = mailbus.ship_owner_prose(item, runner=lambda ref: {
            "ok": False, "pr_url": "https://github.com/o/r/pull/8", "warnings": ["verify failed after the PR was opened"],
            "steps": [{"name": "verify", "ok": False, "detail": "gh timed out"}]})
        self.assertEqual(opened["status"], "submitted")
        self.assertEqual(opened["warnings"], ["verify failed after the PR was opened"])

        empty = mailbus.ship_owner_prose(item, runner=lambda ref: {"ok": True, "pr_url": None, "steps": []})
        self.assertEqual(empty["status"], "submit_failed")

        def crashes(ref):
            raise TypeError("unexpected None")

        crashed = mailbus.ship_owner_prose(item, runner=crashes)
        self.assertEqual((crashed["status"], crashed["step"]), ("submit_failed", "ship"))
        self.assertIn("TypeError: unexpected None", crashed["reason"])

        # Text the publication scan refuses never ships: it goes, the owner is asked to rewrite, findings stay local.
        folder = self.root / "item"
        folder.mkdir()
        item.file.side_effect = lambda name: folder / name
        for name in ("owner-prose.md", "owner-prose.json"):
            (folder / name).write_text("{}")
        refused = mailbus.ship_owner_prose(item, runner=lambda ref: {"ok": False, "pr_url": None, "steps": [
            {"name": "submit", "ok": False, "detail": "PR body scan failed; PR body: private term #3 'Secret Corp'"}]})
        self.assertEqual(refused["status"], "prose_refused")
        self.assertIn("请重写一版", refused["ask_again"])
        self.assertNotIn("Secret Corp", refused["ask_again"])
        self.assertEqual(list(folder.iterdir()), [], "no shift offers the refused text again")

    def test_prose_reply_saves_the_text_then_ships(self):
        item_dir = self.root / "item-ship"
        item_dir.mkdir()
        (item_dir / "item.json").write_text(json.dumps({"repo": "webpro-nl/knip"}))
        fake_item = Mock(dir=item_dir, meta={"repo": "webpro-nl/knip"})
        fake_item.file.side_effect = lambda name: item_dir / name
        fake_item.head_sha.return_value = "abc123abc123"
        entry = {"short_id": "P2", "kind": "hitl_pr", "item_dir": str(item_dir), "expected_head_sha": "abc123abc123"}
        with patch.object(mailbus, "Item", return_value=fake_item), \
                patch.object(mailbus, "ship_owner_prose", return_value={"ok": True, "status": "submitted"}) as shipped:
            out = mailbus._default_apply_action(entry, "PROSE", "Owner text.", "<m2@ex>")
        self.assertEqual(out["status"], "submitted")
        shipped.assert_called_once_with(fake_item)
        self.assertEqual((item_dir / "owner-prose.md").read_text(encoding="utf-8"), "Owner text.\n")
        self.assertEqual(json.loads((item_dir / "owner-prose.json").read_text())["head_sha"], "abc123abc123")

    def test_inline_owner_reply_settles_on_the_returned_url_and_a_refusal_is_reported(self):
        # #R1 (2026-12-21): thread_reply.run returns the URL; treating it as a dict raised, the email stayed unprocessed
        # and every tick re-ran the post.
        from factory.oss import thread_reply
        item_dir = self.root / "item-reply"
        item_dir.mkdir()
        (item_dir / "item.json").write_text(json.dumps({"repo": "unocss/unocss"}))
        fake_item = Mock(dir=item_dir, meta={"repo": "unocss/unocss"})
        fake_item.file.side_effect = lambda name: item_dir / name
        fake_item.head_sha.return_value = "abc123abc123"
        entry = {"short_id": "R1", "kind": "hitl_reply", "item_dir": str(item_dir), "expected_head_sha": "abc123abc123",
                 "comment_id": 42, "pr_url": "https://github.com/o/r/pull/5"}
        url = "https://github.com/o/r/pull/5#discussion_r7"
        still_open = patch.object(mailbus, "_pr_over", return_value=False)
        still_open.start()
        self.addCleanup(still_open.stop)
        with patch.object(mailbus, "Item", return_value=fake_item), \
                patch.object(thread_reply, "run", return_value=url) as posted:
            out = mailbus._default_apply_action(entry, "REPLY", "Owner text.", "<m6@ex>")
        posted.assert_called_once_with(fake_item, "owner-reply-r1.md", "Owner text.", 42)
        self.assertEqual((out["ok"], out["status"], out["url"]), (True, "replied", url))
        with patch.object(mailbus, "Item", return_value=fake_item), \
                patch.object(thread_reply, "run", side_effect=SystemExit("thread reply refused: PR is CLOSED")):
            refused = mailbus._default_apply_action(entry, "REPLY", "Owner text.", "<m7@ex>")
        self.assertEqual((refused["ok"], refused["status"], "retry" in refused), (False, "reply_failed", False))
        self.assertIn("PR is CLOSED", refused["ask_again"])

    def test_owner_reply_in_the_conversation_uses_the_reply_path_not_the_refused_generic_command(self):
        from factory.oss import thread_reply
        item_dir = self.root / "item-conversation"
        item_dir.mkdir()
        (item_dir / "item.json").write_text(json.dumps({"repo": "webpro-nl/knip"}))
        fake_item = Mock(dir=item_dir, meta={"repo": "webpro-nl/knip"})
        fake_item.file.side_effect = lambda name: item_dir / name
        fake_item.head_sha.return_value = "abc123abc123"
        entry = {"short_id": "R4", "kind": "hitl_reply", "item_dir": str(item_dir), "expected_head_sha": "abc123abc123",
                 "pr_url": "https://github.com/o/r/pull/5"}
        url = "https://github.com/o/r/pull/5#issuecomment-7"
        still_open = patch.object(mailbus, "_pr_over", return_value=False)
        still_open.start()
        self.addCleanup(still_open.stop)
        with patch.object(mailbus, "Item", return_value=fake_item), patch.object(thread_reply, "comment", return_value=url) as posted:
            out = mailbus._default_apply_action(entry, "REPLY", "Owner text.", "<m8@ex>")
        posted.assert_called_once_with(fake_item, "owner-reply-r4.md", "Owner text.")
        self.assertEqual((out["ok"], out["status"], out["url"]), (True, "replied", url))
        for error, retry in ((SystemExit("refused"), False), (OSError("502"), True)):
            with patch.object(mailbus, "Item", return_value=fake_item), patch.object(thread_reply, "comment", side_effect=error):
                self.assertEqual(mailbus._default_apply_action(entry, "REPLY", "Owner text.", "<m8@ex>").get("retry", False), retry)

    def test_a_thread_request_quotes_every_message_in_full_and_posts_the_owner_text_there(self):
        from factory.oss import thread_reply
        from factory.util import read_json, write_json
        url = "https://github.com/o/r/issues/7"
        folder = self.root / "item-thread"
        folder.mkdir()
        write_json(folder / "item.json", {"repo": "o/r", "status": "dropped", "proposal_url": url + "#issuecomment-1",
                                          "issue_comments": [{"file": "reply.md", "url": url + "#issuecomment-2", "at": "2026-12-22T16:33:00+00:00"}]})
        def said(number, at, body, kind="proposal-maintainer-reply", where=url):
            return json.dumps({"key": f"{where}#{kind}#{number}", "kind": kind, "url": where, "at": at,
                               "detail": {"author_login": "keeper", "body": body, "created_at": at}})
        events = self.root / "events.jsonl"
        long = "I am drowning in AI PRs. " + "word " * 200 + "END"
        events.write_text("\n".join([said(3, "2026-12-22T16:15:00+00:00", "answered already"), said(5, "2026-12-22T18:17:00+00:00", "Write it yourself."),
                                     said(4, "2026-12-22T18:16:00+00:00", long), said(6, "2026-12-22T19:00:00+00:00", "elsewhere", where=url + "0")]) + "\n")
        at = dt.datetime(2026, 12, 23, 2, 0, tzinfo=dt.timezone.utc)
        def ask(**extra):
            return mailbus.request_reply(folder, thread=url, at=at, cfg=make_cfg(), **extra)
        with patch.object(mailbus.ledger, "events_path", return_value=events):
            first, again = ask(), ask()
            for spelled in (url + "/", url + "#issuecomment-5"):
                self.assertEqual(mailbus.request_reply(folder, thread=spelled, at=at, cfg=make_cfg())["already_asked"], "R1")
            self.assertFalse(mailbus.request_reply(folder, thread="not a thread", at=at, cfg=make_cfg())["ok"])
            self.assertFalse(mailbus.request_reply(folder, thread=url + "9", at=at, cfg=make_cfg())["ok"])
            self.assertEqual(mailbus.asked_owner(url, dt.datetime(2026, 12, 22, 18, 17, tzinfo=dt.timezone.utc)), "R1")
            self.assertIsNone(mailbus.asked_owner(url, at + dt.timedelta(hours=1)), "a later message asks again")
        self.assertEqual((first["short_id"], again["queued"], again["already_asked"]), ("R1", False, "R1"))
        text = self.digest()[0].get_content()
        self.assertIn(long, text.replace("\r\n", "\n"))
        self.assertLess(text.index("drowning"), text.index("Write it yourself."))
        self.assertNotIn("answered already", text)
        self.assertNotIn("elsewhere", text)
        entry = json.loads((self.state / "mail-pending.json").read_text())["items"]["R1"]
        # They write again: before the mail it is the same request, after it a new one that quotes both.
        with patch.object(mailbus.ledger, "events_path", return_value=events):
            for at, number, expected in ((MORNING, 7, "R2"), (MORNING + dt.timedelta(hours=1), 8, "R2"), (MORNING + dt.timedelta(hours=13), 9, "R3")):
                with events.open("a") as more:
                    more.write(said(number, (at - dt.timedelta(minutes=5)).isoformat(), f"Message {number}.") + "\n")
                self.assertEqual(ask()["short_id"], expected)
                if number == 8:
                    text = self.digest(at=MORNING + dt.timedelta(hours=12))[0].get_content()
                    self.assertTrue(all(part in text for part in ("drowning", "Message 7.", "Message 8.")))
                    self.assertNotIn("#R1", text, "it is part of the newer request")
        self.assertEqual({sid: e["status"] for sid, e in self.requests().items()}, {"R1": "superseded", "R2": "superseded", "R3": "pending"})
        self.assertEqual(mailbus._default_apply_action(entry, "SKIP", "", "<t1@ex>")["status"], "skipped")
        self.assertEqual(read_json(folder / "item.json")["status"], "dropped")
        with patch.object(thread_reply, "gh_paginate", return_value=[]), \
                patch.object(thread_reply, "execute", return_value=Mock(stdout=url + "#issuecomment-8\n")) as posted:
            out = mailbus._default_apply_action(entry, "PROSE", "Sorry, my mistake. I will slow down.", "<t2@ex>")
        self.assertEqual((out["ok"], out["url"]), (True, url + "#issuecomment-8"))
        self.assertIn("repos/o/r/issues/7/comments", posted.call_args.args[0])
        self.assertIn("body=Sorry, my mistake. I will slow down.", posted.call_args.args[0])
        saved = read_json(folder / "item.json")
        # The thread is watched again, so the maintainer's next message reaches the owner too.
        self.assertEqual((saved["status"], saved["issue_comments"][-1]["file"]), ("parked", "owner-reply-r1.md"))
        # The dropped question stays ended: the conversation takes no place in the proposal window.
        self.assertIsNotNone(plan.proposal(folder, {**saved, "created_at": "2026-12-20T00:00:00+00:00"}, {})["ended"])
        # A refusal of the text is final; an outage is not.
        for error, retry in ((SystemExit("reply not posted: private term"), False), (OSError("502"), True)):
            with patch.object(thread_reply, "on_issue", side_effect=error):
                self.assertEqual(mailbus._default_apply_action(entry, "PROSE", "Text.", "<t3@ex>").get("retry", False), retry)

    def test_a_quoted_request_is_sent_once_while_it_waits(self):
        from factory.util import write_json
        folder, url = self.root / "item-quoted", "https://github.com/o/r/issues/8"
        folder.mkdir()
        write_json(folder / "item.json", {"repo": "o/r", "status": "parked", "proposal_url": url + "#issuecomment-1"})
        (self.root / "none.jsonl").write_text("")
        at = dt.datetime(2026, 12, 23, tzinfo=dt.timezone.utc)
        ask = lambda: mailbus.request_reply(folder, "Please reply yourself.", thread=url, at=at, cfg=make_cfg())
        with patch.object(mailbus.ledger, "events_path", return_value=self.root / "none.jsonl"):
            self.assertTrue(ask()["queued"])
            self.assertEqual(ask().get("already_asked"), "R1")
            for status in ("skipped", "replied"):
                saved = json.loads((self.state / "mail-pending.json").read_text())
                saved["items"]["R1"]["status"] = status
                (self.state / "mail-pending.json").write_text(json.dumps(saved))
                self.assertEqual(ask().get("already_asked"), "R1", "the same words are not asked about twice")

    def test_the_same_comment_and_the_same_branch_are_asked_about_once(self):
        item = Mock(dir=self.root / "runs" / "x", meta={"repo": "o/r", "pr_url": "https://github.com/o/r/pull/5"})
        item.head_sha.return_value = "abc"
        def ask(quote):
            with patch.object(mailbus, "Item", return_value=item):
                return mailbus.request_reply("x", quote, at=EARLIER, cfg=make_cfg())
        self.assertEqual(ask("Please fold the cases.")["short_id"], "R1")
        with patch.object(mailbus, "_pr_over", return_value=False):
            self.digest()
        self.assertEqual((ask("Please fold the cases.")["already_asked"], ask("One more thing.")["short_id"]), ("R1", "R2"))
        merge = lambda head: mailbus.request_merge("self-improve/x", f"Change {head}", expected_head_sha=head, at=EARLIER, cfg=make_cfg(), repo_root=self.root)
        self.assertEqual((merge("a")["short_id"], merge("b")["short_id"]), ("W1", "W2"))
        self.assertEqual((self.requests()["W1"]["status"], self.requests()["W1"]["superseded_by"]), ("superseded", "W2"))

    def test_in_a_discussion_the_owner_gets_a_step_since_nothing_can_be_posted_there(self):
        from factory.util import write_json
        folder, url = self.root / "item-talk", "https://github.com/o/r/discussions/7"
        folder.mkdir()
        write_json(folder / "item.json", {"repo": "o/r", "status": "parked", "proposal_url": url + "#discussioncomment-1"})
        (self.root / "none.jsonl").write_text("")
        with patch.object(mailbus.ledger, "events_path", return_value=self.root / "none.jsonl"):
            self.assertEqual(mailbus.request_reply(folder, "Write it yourself.", thread=url, at=EARLIER, cfg=make_cfg())["short_id"], "S1")
        mail, = self.digest()
        self.assertIn("请直接在网页上回复", mail.get_content())
        with patch.object(mailbus.ledger, "events_path", return_value=self.root / "none.jsonl"):
            self.assertEqual(mailbus.request_reply(folder, "Write it yourself.", thread=url, at=MORNING, cfg=make_cfg())["already_asked"], "S1")
        self.assertNotIn(mailbus.VERBATIM, mail.get_content())
        self.assertEqual(mailbus.asked_owner(url, EARLIER - dt.timedelta(hours=1)), "S1")
        self.assertEqual(self.poll(gmail_reply("Sorry!", in_reply_to=mail["Message-ID"]))[0], [])

    def test_what_the_owner_means_with_a_command_word_or_with_chinese(self):
        def request(name, kind):
            return {"short_id": name, "kind": kind, "status": "pending", "message_id": f"<{name.lower()}@ex>"}
        active = {"P1": request("P1", "hitl_pr"), "R2": request("R2", "hitl_reply"), "R5": request("R5", "hitl_reply")}
        for to, text, name, verb in (
                ("P1", "SKIP P1, not needed anymore.", "P1", "SKIP"), ("P1", "SKIP, not needed anymore, thanks", "P1", "SKIP"), ("P1", "SKIP - not needed", "P1", "SKIP"),
                ("P1", "#P1 SKIP not needed", "P1", "SKIP"), ("", "SKIP #R2 not now", "R2", "SKIP"), ("P1", "DROP #R2 because", "R2", "DROP"),
                ("P1", "SKIP not needed anymore for now", "P1", "UNCLEAR"), ("P1", "Drop the flag.", "P1", "UNCLEAR"), ("R5", "Drop R2 support", "R5", "UNCLEAR"),
                ("P1", "跳过这个", "P1", "UNCLEAR"), ("R5", "不用回了", "R5", "UNCLEAR"), ("P1", "#P1 修复空值", "P1", "PROSE"),
                ("P1", "#P1 Drop the flag.", "P1", "PROSE"), ("P1", "Skip the workaround and fix the cause", "P1", "PROSE"),
                ("P1", "Drop-in replacement for the old parser.", "P1", "PROSE"), ("P1", "#P1 Drop-in replacement", "P1", "PROSE"), ("P1", "Skip-list parsing fix.", "P1", "PROSE"),
                ("P1", "#P1 Drop (optional) the flag.", "P1", "PROSE"), ("P1", "Drop: support for Node 18 ends", "P1", "PROSE"),
                ("R5", "Drop R2 support from the build matrix", "R5", "PROSE"), ("P1", "Shows `标签` in the list.", "P1", "PROSE")):
            with self.subTest(text=text, to=to):
                (entry, said, _), = mailbus.route(text, f"<{to.lower()}@ex>" if to else "", active)[0]
                self.assertEqual((entry["short_id"], said), (name, verb))

    def test_an_unclear_answer_does_nothing_and_asks_the_owner(self):
        folder = self.root / "item-unclear"
        folder.mkdir()
        (folder / "item.json").write_text(json.dumps({"repo": "o/r", "status": "ready"}))
        entry = {"short_id": "P1", "kind": "hitl_pr", "item_dir": str(folder), "expected_head_sha": "abc"}
        out = mailbus._default_apply_action(entry, "UNCLEAR", "Drop the flag.", "<u@ex>")
        self.assertEqual((out["ok"], out["status"]), (False, "unclear"))
        self.assertIn("SKIP #P1", out["ask_again"])
        asked = mailbus._default_apply_action(entry, "UNCLEAR", "Fix the null check.\n以后不再给他们提", "<u@ex>")["ask_again"]
        self.assertIn("以后不再给他们提", asked)
        self.assertNotIn("Fix the null check", asked, "it names the sentence that looks out of place")
        self.assertEqual(json.loads((folder / "item.json").read_text())["status"], "ready")

    def test_an_answer_held_back_holds_the_earlier_description_too(self):
        folder = self.root / "item-corrected"
        folder.mkdir()
        (folder / "item.json").write_text(json.dumps({"repo": "webpro-nl/knip", "status": "ready"}))
        (folder / "owner-prose.md").write_text("Fix the null check.\n")
        (folder / "owner-prose.json").write_text(json.dumps({"head_sha": "abc"}))
        entry = {"short_id": "P1", "kind": "hitl_pr", "item_dir": str(folder), "expected_head_sha": "abc"}
        out = mailbus._default_apply_action(entry, "UNCLEAR", "Fix the empty name.\n以后不再给他们提", "<u@ex>")
        self.assertIn("上一版", out["ask_again"])
        item = Mock(dir=folder, meta=json.loads((folder / "item.json").read_text()))
        item.file.side_effect, item.head_sha.return_value = (lambda name: folder / name), "abc"
        self.assertIsNone(submit.owner_prose(item), "the description it may correct must not go out meanwhile")
        self.assertEqual((folder / "owner-prose-held.md").read_text(), "Fix the null check.\n")
        self.assertIn("answer of the owner", submit.words_block(item), "nor does the text of the factory in its place")
        self.assertNotIn("上一版", mailbus._default_apply_action(entry, "UNCLEAR", "Drop the flag.", "<v@ex>")["ask_again"])
        with patch.object(mailbus, "Item", return_value=item), patch.object(mailbus, "ship_owner_prose", return_value={"ok": True}):
            mailbus._default_apply_action(entry, "PROSE", "Fix the empty name.", "<w@ex>")
        self.assertIsNone(submit.words_block(item))
        self.assertEqual(submit.owner_prose(item), "Fix the empty name.")
        item.save.assert_called_once()

    def test_a_sentence_that_starts_like_a_command_is_the_owners_answer(self):
        request = {"short_id": "R1", "kind": "hitl_reply", "status": "pending", "message_id": "<r1@ex>", "thread": "https://github.com/o/r/issues/7"}
        def read(text):
            (entry, verb, words), = mailbus.route(text, "<r1@ex>", {"R1": request})[0]
            return verb, words
        for text in ("Skip the workaround and fix the root cause.", "Approve the direction, but here is my concern.",
                     "Drop support for Node 18\n\nIt reached its end of life."):
            with self.subTest(text=text):
                self.assertEqual((read(text), read("#R1 " + text)), (("PROSE", text), ("PROSE", text)))
        # Too short to tell: nothing is posted and nothing is parked until the owner says which it is.
        for text in ("Drop the flag.", "Skip it", "Approve the fix."):
            with self.subTest(text=text):
                self.assertEqual((read(text), read("#R1 " + text)), (("UNCLEAR", text), ("PROSE", text)), "with the number in front it is the answer")
        self.assertEqual(read("SKIP 这个不用回了")[0], "UNCLEAR")
        # knip #2748: a sentence for the factory below the description went out with it, because the number stood in front.
        for text in ("Reads the config file of size-limit.\n\n以后不再给他们提", "Fix the null check. 以后不再给他们提", "Skip the workaround.\n以后不再给他们提"):
            for number in ("", "#R1 "):
                self.assertEqual(read(number + text), ("UNCLEAR", text), "Chinese among English is asked about, also with the number")
        self.assertEqual(read("#R1 The label reads `日志` now.")[0], "PROSE", "code may hold Chinese")
        self.assertEqual(read("#R1 SKIP 这个不用回了"), ("SKIP", "这个不用回了"))
        self.assertEqual(read("Drop R2 support, please.")[0], "UNCLEAR", "R2 is no request here")
        for text in ("SKIP", "skip.", "SKIP #R1", "#R1 skip", "SKIP\n\nSent from my new phone today"):
            with self.subTest(text=text):
                self.assertEqual(read(text)[0], "SKIP")
        self.assertEqual(mailbus.route("#R2 For another one.", "<r1@ex>", {"R1": request}), ([], []))

    def test_an_owner_reply_survives_a_github_outage(self):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "mail-pending.json").write_text(json.dumps({"seq": {"P": 0, "R": 1, "W": 0}, "items": {
            "R1": {"short_id": "R1", "kind": "hitl_reply", "status": "pending", "message_id": "<r1@ex>", "thread": "https://github.com/o/r/issues/7"}}}))
        mail, outcomes = make_inbound(message_id="<m@ex>", body="#R1 My answer."), []
        def tick():
            return mailbus.poll_and_apply(at=MORNING, cfg=make_cfg(), imap_fetch=lambda c, s: [("INBOX", mail)], apply_action=lambda *a: outcomes.pop(0))["processed"]
        outcomes += [{"ok": False, "status": "reply_failed", "retry": True, "reason": "502"}, {"ok": True, "status": "replied"}]
        self.assertEqual([tick()[0]["status"], self.requests()["R1"].get("note"), tick()[0]["status"], tick()], ["reply_failed", None, "replied", []])

    def test_reply_to_a_submitted_or_removed_item_does_not_ship(self):
        item_dir = self.root / "item-done"
        item_dir.mkdir()
        (item_dir / "item.json").write_text(json.dumps({"repo": "unocss/unocss", "pr_url": "https://github.com/o/r/pull/5"}))
        entry = {"short_id": "P1", "kind": "hitl_pr", "item_dir": str(item_dir), "expected_head_sha": "abc"}
        with patch.object(mailbus, "ship_owner_prose") as shipped:
            done = mailbus._default_apply_action(entry, "PROSE", "New text.", "<m3@ex>")
        shipped.assert_not_called()
        self.assertEqual((done["ok"], done["status"]), (True, "already_submitted"))
        self.assertFalse((item_dir / "owner-prose.md").exists())
        gone = dict(entry, item_dir=str(self.root / "deleted-item"))
        out = mailbus._default_apply_action(gone, "PROSE", "New text.", "<m4@ex>")
        self.assertEqual((out["ok"], out["status"]), (False, "item_missing"))
        self.assertEqual(mailbus._default_apply_action(gone, "SKIP", "", "<m5@ex>")["status"], "item_missing")

    def test_requests_a_shift_settled_are_closed_without_mail(self):
        dirs = {}
        for name, meta in (("shipped", {"pr_url": "https://github.com/o/r/pull/9"}), ("waiting", {"status": "preparing"}),
                           ("parked", {"status": "parked"}), ("rebuilt", {"status": "preparing"})):
            dirs[name] = self.root / name
            dirs[name].mkdir()
            (dirs[name] / "item.json").write_text(json.dumps(meta))

        def req(sid, name, status="pending"):
            return {"short_id": sid, "kind": "hitl_pr", "status": status, "item_dir": str(self.root / name),
                    "item_target": f"runs/{name}"}

        self.state.mkdir(parents=True)
        (self.state / "mail-pending.json").write_text(json.dumps({"seq": {"P": 10, "R": 0, "W": 0}, "items": {
            "P1": req("P1", "shipped"), "P4": req("P4", "shipped"), "P3": req("P3", "shipped", "submitted"),
            "P2": req("P2", "waiting"), "P5": req("P5", "parked"), "P6": req("P6", "gone"),
            "P7": req("P7", "rebuilt"), "P10": req("P10", "rebuilt")}}))
        at = dt.datetime(2026, 12, 21, 2, 0, tzinfo=dt.timezone.utc)

        def items():
            return json.loads((self.state / "mail-pending.json").read_text())["items"]

        dry = mailbus.reconcile_submitted(at=at, dry_run=True)
        self.assertEqual(dry["submitted"], [{"short_ids": ["P1", "P4"], "url": "https://github.com/o/r/pull/9"}])
        self.assertEqual({c["short_id"]: c["status"] for c in dry["closed"]},
                         {"P5": "withdrawn", "P6": "withdrawn", "P7": "superseded"})
        self.assertEqual(items()["P1"]["status"], "pending")
        with patch.object(mailbus, "send_in_thread") as mailed:
            self.assertEqual(mailbus.reconcile_submitted(at=at), dry)
            again = mailbus.reconcile_submitted(at=at)
        mailed.assert_not_called()
        self.assertEqual((again["submitted"], again["closed"]), ([], []))
        state = items()
        self.assertEqual({k: state[k]["status"] for k in state},
                         {"P1": "submitted", "P4": "submitted", "P3": "submitted", "P5": "withdrawn", "P6": "withdrawn", "P7": "superseded",
                          "P10": "pending", "P2": "pending"})
        self.assertEqual((state["P1"]["resolved_by"], state["P1"]["url"]), ("shift", "https://github.com/o/r/pull/9"))
        self.assertEqual(state["P7"]["superseded_by"], "P10")

    def test_gate_accepts_owner_prose_for_this_head(self):
        from factory.core import gate

        lane = {"depth": [{"repo": "webpro-nl/knip", "state": "active", "reason": "Core pool", "since": "2026-12-15",
                           "prose_mode": "email-hitl"}], "explore": []}
        item_dir = self.root / "gate-item"
        item_dir.mkdir()
        fake_item = Mock(dir=item_dir, meta={"repo": "webpro-nl/knip"})
        fake_item.file.side_effect = lambda name: item_dir / name
        fake_item.head_sha.return_value = "deadbeef1234"
        with patch.object(lanes, "read_json", return_value=lane):
            self.assertEqual(gate.owner_typed(fake_item), "")
            (item_dir / "owner-prose.md").write_text("Owner text.\n", encoding="utf-8")
            (item_dir / "owner-prose.json").write_text(json.dumps({
                "head_sha": "deadbeef1234", "short_id": "P2", "received_at": "2026-12-21T00:32:11+00:00"}))
            self.assertIn("#P2", gate.owner_typed(fake_item))
            fake_item.head_sha.return_value = "cafebabe5678"
            self.assertEqual(gate.owner_typed(fake_item), "")
            # knip #2672, 2026-12-22: more commits on the PR the owner described do not need the same description typed again.
            fake_item.meta["pr_url"] = "https://github.com/webpro-nl/knip/pull/2672"
            self.assertIn("#P2", gate.owner_typed(fake_item))
            (item_dir / "owner-prose.md").unlink()
            self.assertEqual(gate.owner_typed(fake_item), "")
            (item_dir / "owner-prose.md").write_text("Owner text.\n", encoding="utf-8")
        fake_item.head_sha.return_value = "deadbeef1234"
        with patch.object(lanes, "read_json", return_value={"depth": [], "explore": []}):
            self.assertIn("#P2", gate.owner_typed(fake_item), "submit posts it on every lane")


if __name__ == "__main__":
    unittest.main()
