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
from factory.oss import lanes, plan, policy, submit


def make_cfg():
    return {
        "address": "owner@example.com",
        "app_password": "abcd efgh ijkl mnop",
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "owner_addresses": ["10001@qq.example", "owner@example.com"],
        "send_to": "10001@qq.example",
    }


ALIGNED = "mx.google.com; dkim=pass header.i=@{0} header.s=s1 header.b=pWg9AeUn; spf=pass (google.com: domain of x@{0} designates 192.0.2.1 as permitted sender) smtp.mailfrom=x@{0}; dmarc=pass (p=NONE sp=NONE dis=NONE) header.from={0}"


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

    def tearDown(self):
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

    def test_mail_goes_to_the_mailbox_the_owner_reads_and_answers_from_it_count(self):
        settings = {"address": "Owner@example.com", "app_password": "x", "owner_addresses": ["owner@example.com"], "send_to": "10001@QQ.example"}
        self.cfg_file.write_text(json.dumps(settings))
        cfg = mailbus.load_mail_config()
        self.assertEqual((cfg["send_to"], cfg["owner_addresses"]), ("10001@qq.example", ["10001@qq.example", "owner@example.com"]))
        sent = []
        mailbus.send_in_thread("x", smtp_send=lambda c, m: sent.append(m), cfg=cfg)
        self.assertEqual((sent[0]["To"], sent[0]["Cc"], sent[0]["Bcc"]), ("10001@qq.example", None, None))
        settings.pop("send_to")
        self.cfg_file.write_text(json.dumps(settings))
        self.assertEqual(mailbus.load_mail_config()["send_to"], "owner@example.com")

    def test_a_notice_is_never_mailed_and_a_step_for_the_owner_once(self):
        from factory.core import notify
        self.cfg_file.write_text(json.dumps({"address": "owner@example.com", "app_password": "x", "send_to": "10001@qq.example"}))
        sent = []
        with patch.object(mailbus, "_default_smtp_send", lambda c, m: sent.append(m)), patch.object(notify.subprocess, "run"), \
                patch("sys.stdout", new_callable=io.StringIO):
            for text in ("shift auto-daily-2026-12-23: exited 0", "今日合入 1 个、今日提交 3 个"):
                cli.main(["notify", text])
            self.assertEqual(sent, [])
            step = "Sign the CLA at https://cla.example/o/r?pr=1"
            for words in (step, "Please sign https://cla.example/o/r?pr=1", "Sign the CLA at https://cla.example/o/other"):
                self.assertIn(cli.main(["notify", "o/r #1 waits for a CLA", "--owner-step", words]), (0, None))
        self.assertEqual(len(sent), 2, "the same link is the same step")
        self.assertEqual(sent[0].get_content().strip(), "[需要你处理] o/r #1 waits for a CLA\n\n要做的事：" + step)

    def test_alert_cooldown_deduplicates(self):
        sent = []
        t0 = dt.datetime(2026, 12, 15, 10, 0, tzinfo=dt.timezone.utc)
        t1 = t0 + dt.timedelta(hours=2)
        t2 = t0 + dt.timedelta(hours=7)
        r0 = mailbus.ask_owner("oauth", "Expired", "Log in again.", cooldown_hours=6, at=t0, smtp_send=lambda c, m: sent.append(m), cfg=make_cfg())
        r1 = mailbus.ask_owner("oauth", "Expired", "Log in again.", cooldown_hours=6, at=t1, smtp_send=lambda c, m: sent.append(m), cfg=make_cfg())
        r2 = mailbus.ask_owner("oauth", "Expired", "Log in again.", cooldown_hours=6, at=t2, smtp_send=lambda c, m: sent.append(m), cfg=make_cfg())
        self.assertTrue(r0["sent"])
        self.assertFalse(r1["sent"])
        self.assertEqual(r1["already_asked"], t0.isoformat())
        self.assertTrue(r2["sent"])
        self.assertEqual(len(sent), 2)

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

    def qq(self, *, plain=None, html=None, charset="utf-8", **fields):
        """A reply as QQ Mail sends it: subject and text encoded, an X-QQ header, a plain part only sometimes."""
        msg = EmailMessage()
        for name, value in {"From": '"nick" <10001@qq.example>', "Subject": "回复： " + mailbus.week_subject("2026-W52"), "Message-ID": "<tencent_1@qq.example>",
                            "In-Reply-To": "<p7@ex>", "X-QQ-mid": "webmail1", "Authentication-Results": ALIGNED.format("qq.example"), **fields}.items():
            if value is not None:
                msg[name] = value
        if plain is not None:
            msg.set_content(plain, charset=charset, cte="base64")
        if html is not None:
            (msg.add_alternative if plain is not None else msg.set_content)(html, subtype="html", charset=charset, cte="base64")
        return email.message_from_bytes(msg.as_bytes())

    def test_a_reply_from_qq_mail_reads_as_the_owner_typed_it(self):
        words = "When a script runs `svgo --config <path>`, Knip reports the config as unused.\n\nThis PR reads `--config`, so A && B are kept."
        escaped = words.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        web_quote = ("\n\n\n\n\n------------------&nbsp;原始邮件&nbsp;------------------\n发件人: &nbsp; &nbsp;\"owner\" <owner@example.com&gt;;\n"
                     "发送时间:&nbsp;2026年12月23日(星期三) 下午5:37\n收件人:&nbsp;\"nick\"<10001@qq.example&gt;;\n\n主题:&nbsp;Re: x\n\n\n\n[待手写 PR 描述 | #P7]")
        lines = "".join(f"<div>{line or '<br>'}</div>" for line in escaped.split("\n"))
        card = "<div><includetail><div style='x'><br></div><div><a>nick</a></div><div>10001@qq.example</div></includetail></div>"
        original = ("<div><div style='font-size: 12px'>------------------&nbsp;原始邮件&nbsp;------------------</div><div><div><b>发件人:</b>&nbsp;\"owner\"</div></div></div>"
                    "<div>[待手写 PR 描述 | #P7]</div>")
        for name, mail in (
                ("web, plain part", self.qq(plain=escaped + web_quote)),
                ("card above the quote", self.qq(plain=escaped + "\n\n\n\nnick\n10001@qq.example" + web_quote)),
                ("gb18030", self.qq(plain=escaped + web_quote.replace("&nbsp;", " "), charset="gb18030")),
                ("app", self.qq(plain=escaped + "\n\n\n---Original---\nFrom: \"owner\"<owner@example.com&gt;\nDate: Wed, Dec 23, 2026 17:37 PM\n")),
                ("English page", self.qq(plain=escaped + "\n\n------------------&nbsp;Original&nbsp;------------------\nFrom: x")),
                ("new page", self.qq(plain=escaped + "\n\n\n原始邮件\n\n发件人：owner <owner@example.com>\n发件时间：2026年12月23日 17:37\n")),
                ("phone", self.qq(plain=escaped + "\n\n发自我的iPhone" + web_quote)),
                ("HTML only", self.qq(html="<html><head><style>div{color:red}</style></head><body>" + lines + card + original + "</body></html>")),
                ("HTML with an empty plain part", self.qq(plain="\n", html=lines + "<div><br></div><blockquote>[待手写 PR 描述 | #P7]</blockquote>")),
                ("Apple Mail", self.qq(plain=words + "\n\n> 2026年12月23日 17:37，owner@example.com 写道：\n> \n> x", **{"X-QQ-mid": None, "X-Mailer": "iPhone Mail"})),
                ("Outlook-like line", self.qq(plain=escaped + "\n\n2026年12月23日 17:37，owner <owner@example.com&gt; 写道：\nx"))):
            with self.subTest(name=name):
                self.assertEqual(mailbus.strip_quoted_reply(mailtext.body(mail), make_cfg()["owner_addresses"]), words)

    def test_the_words_around_a_card_or_a_time_are_kept(self):
        addresses = make_cfg()["owner_addresses"]
        for text, kept in (("Fixes it.\n\nCloses #12\n\n10001@qq.example", "Fixes it.\n\nCloses #12"), ("Fixes it.\nCloses #12\n10001@qq.example", "Fixes it.\nCloses #12"),
                           ("10001@qq.example", ""), ("Mail 10001@qq.example for help.", "Mail 10001@qq.example for help."),
                           ("The log says 17:37 and the changelog wrote it down.", "The log says 17:37 and the changelog wrote it down.")):
            with self.subTest(text=text):
                self.assertEqual(mailbus.strip_quoted_reply(text, addresses), kept)
        self.assertEqual(mailtext.from_html("<p>One <b>two</b>\n three</p><p>Four</p><ul><li>a</li><li>b</li></ul><pre>x\n  y</pre>z<br>&lt;T&gt;&nbsp;v"),
                         "One two three\n\nFour\n\n- a\n- b\nx\n  y\nz\n<T> v")
        self.assertEqual(mailtext.body(self.qq(plain="a &amp;&nbsp;b", **{"X-QQ-mid": None})), "a &amp;&nbsp;b\n", "only QQ Mail escapes its plain part")
        odd = email.message_from_bytes(b"Content-Type: text/plain; charset=unknown-8bit\n\nplain words")
        self.assertEqual(mailtext.body(odd), "plain words")

    def poll(self, mail, outcome=None, entry=None):
        """What one tick does with this mail: (applied actions, mailed texts, the request afterwards)."""
        request = {"short_id": "P7", "kind": "hitl_pr", "status": "pending", "message_id": "<p7@ex>", "item_dir": str(self.root), "item_target": "runs/x",
                   "expected_head_sha": "a" * 40, **(entry or {})}
        (self.root / "item.json").write_text(json.dumps({"repo": "o/r", "status": "preparing"}))
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "mail-pending.json").write_text(json.dumps({"seq": {"P": 7, "R": 0, "W": 0}, "items": {"P7": request}}))
        (self.state / "processed-emails.jsonl").unlink(missing_ok=True)
        applied, sent = [], []

        def apply(entry, verb, body, mid):
            applied.append((verb, body))
            return dict(outcome) if outcome else mailbus._default_apply_action(entry, verb, body, mid)
        for _ in range(2):
            mailbus.poll_and_apply(at=dt.datetime(2026, 12, 23, 12, tzinfo=dt.timezone.utc), cfg=make_cfg(), imap_fetch=lambda c, s: [(mailbus.RECEIVED_LABEL, mail)],
                                   smtp_send=lambda c, m: sent.append(m.get_content()), apply_action=apply)
        return applied, sent, json.loads((self.state / "mail-pending.json").read_text())["items"]["P7"]["status"]

    def test_the_owner_hears_back_only_when_something_is_asked_again(self):
        mail = self.qq(plain="Reads `--config`.")
        for status, ok, mailed in (("submitted", True, 0), ("skipped", True, 0), ("replied", True, 0), ("already_submitted", True, 0), ("merged", True, 0),
                                   ("submit_failed", False, 0), ("stale_sha", False, 0), ("item_missing", False, 0), ("unclear", False, 1), ("empty", False, 1),
                                   ("prose_refused", False, 1), ("reply_failed", False, 1), ("need_approve", False, 1), ("dirty_worktree", False, 1)):
            with self.subTest(status=status):
                applied, sent, _ = self.poll(mail, {"ok": ok, "status": status, "reply": "text"})
                self.assertEqual((applied, len(sent)), ([("PROSE", "Reads `--config`.")], mailed))
        _, sent, status = self.poll(self.qq(plain="SKIP #P7"))
        self.assertEqual((sent, status), ([], "skipped"))
        for word in ("PAUSE", "RESUME"):
            self.assertEqual(self.poll(self.qq(plain=word))[1], [])
        self.assertFalse(mailbus.is_paused())

    def test_an_answer_without_readable_words_is_told_once(self):
        below = "------------------ 原始邮件 ------------------\n发件人: x\n\nMy words below the quote."
        applied, sent, status = self.poll(self.qq(plain=below))
        self.assertEqual((applied, status), ([("PROSE", "")], "pending"))
        self.assertEqual(len(sent), 1)
        self.assertIn("#P7", sent[0])
        self.assertEqual(self.poll(self.qq(plain=below, **{"In-Reply-To": "<other@ex>"}))[:2], ([], []), "not an answer to a request")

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
                ("mx.google.com; dkim=fail header.i=@example.com; spf=pass smtp.mailfrom=x@evil.example", False)):
            with self.subTest(results=results):
                self.assertEqual(mailbus.verify_sender(make_inbound(sender="Owner <owner@example.com>", auth_results=results), cfg, "INBOX")[0], accepted)
        forged = make_inbound(auth_results=ALIGNED.format("evil.example"))
        forged["Authentication-Results"] = ALIGNED.format("example.com")
        self.assertFalse(mailbus.verify_sender(forged, cfg, "INBOX")[0], "a header below the server's own is the sender's")

    def test_demux_precedence_ambiguity_and_idempotency(self):
        cfg = make_cfg()
        sent = []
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
            smtp_send=lambda c, m: sent.append(m),
            apply_action=lambda e, v, b, mid: applied.append((e["short_id"], v, b)) or {"ok": True, "status": "submitted"},
        )
        self.assertEqual(applied, [])
        self.assertEqual(res1["processed"][0]["action"], "ambiguous")
        self.assertIn("#P1", sent[-1].get_content())

        # Explicit #P2 routes cleanly even without In-Reply-To
        tagged = make_inbound(message_id="<m-p2@ex>", body="#P2 Handle nested extends cleanly.")
        res2 = mailbus.poll_and_apply(
            at=when, cfg=cfg,
            imap_fetch=lambda c, s: [("INBOX", tagged)],
            smtp_send=lambda c, m: sent.append(m),
            apply_action=lambda e, v, b, mid: applied.append((e["short_id"], v, b)) or {"ok": True, "status": "submitted", "reply": "ok"},
        )
        self.assertEqual(applied, [("P2", "PROSE", "Handle nested extends cleanly.")])
        self.assertEqual(res2["processed"][0]["short_id"], "P2")

        # Polling the exact same message again is an idempotent no-op
        res3 = mailbus.poll_and_apply(
            at=when, cfg=cfg,
            imap_fetch=lambda c, s: [("INBOX", tagged)],
            smtp_send=lambda c, m: sent.append(m),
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

        cfg = make_cfg()
        with patch.object(mailbus.imaplib, "IMAP4_SSL", FakeIMAP):
            fetched = mailbus._default_imap_fetch(cfg, [subject])
        self.assertEqual([(label, m["Message-ID"]) for label, m in fetched],
                         [(mailbus.SENT_LABEL, "<own@mail.example.com>"), (mailbus.RECEIVED_LABEL, "<tencent_1@qq.example>"),
                          (mailbus.RECEIVED_LABEL, "<spoof@evil>")])
        self.assertEqual([mailbus.verify_sender(m, cfg, label)[0] for label, m in fetched], [True, True, False])

        class NoSpecialUse(FakeIMAP):
            def list(self):
                return "OK", [b'(\\HasNoChildren) "/" "INBOX"']
        self.assertEqual(mailbus._mailbox(NoSpecialUse(), "\\Sent", mailbus.SENT_FALLBACK_MAILBOX), mailbus.SENT_FALLBACK_MAILBOX)
        self.assertEqual(mailbus._mailbox(NoSpecialUse(), "\\All", "INBOX"), "INBOX")

        class LiteralName(FakeIMAP):
            def list(self):
                return "OK", [(b'(\\HasNoChildren \\Sent) "/" {11}', b'Sent "Box"')]
        self.assertEqual(mailbus._mailbox(LiteralName(), "\\Sent", "INBOX"), '"Sent \\"Box\\""')

    def test_single_pending_fallback_ignores_reply_written_before_the_request(self):
        pending = {"P1": {"short_id": "P1", "kind": "hitl_pr", "status": "pending",
                          "message_id": "<oss-factory-P1@software-factory.invalid>",
                          "created_at": "2026-12-19T00:47:40+00:00"}}
        earlier = make_inbound(body="可以推进")
        earlier["Date"] = "Fri, 18 Dec 2026 10:04:46 +0800"
        self.assertEqual(mailbus.resolve_target(None, "可以推进", pending, mailbus._sent_at(earlier)),
                         ("none", "reply-predates-request:P1"))
        self.assertEqual(mailbus.resolve_target("<oss-factory-alert-x@software-factory.invalid>", "可以推进", pending,
                                                mailbus._sent_at(earlier))[0], "none")
        later = dt.datetime(2026, 12, 19, 1, 0, tzinfo=dt.timezone.utc)
        status, (entry, body, verb) = mailbus.resolve_target(None, "Owner prose.", pending, later)
        self.assertEqual((status, entry["short_id"], body, verb), ("matched", "P1", "Owner prose.", "PROSE"))
        # Without a Date the fallback keeps its previous behaviour; an In-Reply-To match is never time-filtered.
        self.assertEqual(mailbus.resolve_target(None, "x", pending)[0], "matched")
        self.assertEqual(mailbus.resolve_target("<oss-factory-P1@software-factory.invalid>", "x", pending,
                                                dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc))[0], "matched")
        self.assertIsNone(mailbus._sent_at(make_inbound()))
        for raw in (b"Date: \xff\xfe\n\nx", b"Date: Fri, 18 Dec 2026 10:04:46 +99999999999999999999\n\nx"):
            self.assertIsNone(mailbus._sent_at(email.message_from_bytes(raw)))
        # A later reply to an alert is not prose for P1; a reply to P1's own ack still is.
        self.assertEqual(mailbus.resolve_target("<oss-factory-alert-OSS-factory-20261220T050028Z-5270a966@x.invalid>",
                                                "可以推进", pending, later),
                         ("none", "reply-to-other-message:P1"))
        self.assertEqual(mailbus.resolve_target("<oss-factory-ack-P1-20261220T140102Z-ab12cd34@x.invalid>",
                                                "New prose.", pending, later)[0], "matched")
        self.assertEqual(mailbus.resolve_target("<CAPe_owner-earlier@mail.example.com>", "x", pending, later)[0],
                         "matched")
        naive = {"P1": dict(pending["P1"], created_at="2026-12-19T00:47:40")}
        self.assertEqual(mailbus.resolve_target(None, "x", naive, dt.datetime(2026, 12, 18))[0], "none")
        corrupt = {"P1": dict(pending["P1"], created_at="2026-12-19T00:47:40 UTC")}
        self.assertEqual(mailbus.resolve_target(None, "x", corrupt, later)[0], "matched")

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
            out = mailbus.ship_owner_prose(item, "P2", runner=runner)
        runner.assert_not_called()
        self.assertEqual((out["ok"], out["status"], out["step"]), (False, "submit_failed", "window"))
        self.assertIn("[已保存，等待提交 | #P2]", out["reply"])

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

        out = mailbus.ship_owner_prose(item, "P2", runner=stopped)
        self.assertEqual(calls, [str(self.root / "item")])
        self.assertEqual((out["ok"], out["status"], out["step"]), (False, "submit_failed", "preconditions"))
        self.assertIn("停在 preconditions：3 new PRs today reach the day cap of 3", out["reply"])
        self.assertIn("之后的贡献班次", out["reply"])

        shipped = mailbus.ship_owner_prose(item, "P2", runner=lambda ref: {
            "ok": True, "pr_url": "https://github.com/o/r/pull/7", "warnings": [], "steps": []})
        self.assertEqual((shipped["ok"], shipped["status"]), (True, "submitted"))
        self.assertEqual(shipped["reply"], "[已提交 PR | #P2] https://github.com/o/r/pull/7")

        # The PR opened but a later step failed: it is submitted, and the warning travels to the owner.
        opened = mailbus.ship_owner_prose(item, "P2", runner=lambda ref: {
            "ok": False, "pr_url": "https://github.com/o/r/pull/8", "warnings": ["verify failed after the PR was opened"],
            "steps": [{"name": "verify", "ok": False, "detail": "gh timed out"}]})
        self.assertEqual(opened["status"], "submitted")
        self.assertIn("verify failed after the PR was opened", opened["reply"])

        empty = mailbus.ship_owner_prose(item, "P2", runner=lambda ref: {"ok": True, "pr_url": None, "steps": []})
        self.assertEqual(empty["status"], "submit_failed")

        def crashes(ref):
            raise TypeError("unexpected None")

        crashed = mailbus.ship_owner_prose(item, "P2", runner=crashes)
        self.assertEqual((crashed["status"], crashed["step"]), ("submit_failed", "ship"))
        self.assertIn("TypeError: unexpected None", crashed["reply"])

        # Text the publication scan refuses never ships by itself: the owner is asked to rewrite, findings stay local.
        refused = mailbus.ship_owner_prose(item, "P2", runner=lambda ref: {"ok": False, "pr_url": None, "steps": [
            {"name": "submit", "ok": False, "detail": "PR body scan failed; PR body: private term #3 'Secret Corp'"}]})
        self.assertEqual(refused["status"], "prose_refused")
        self.assertIn("请回复 #P2 重写", refused["reply"])
        self.assertNotIn("Secret Corp", refused["reply"])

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
        shipped.assert_called_once_with(fake_item, "P2")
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
        with patch.object(mailbus, "Item", return_value=fake_item), \
                patch.object(thread_reply, "run", return_value=url) as posted:
            out = mailbus._default_apply_action(entry, "REPLY", "Owner text.", "<m6@ex>")
        posted.assert_called_once_with(fake_item, "owner-reply-r1.md", "Owner text.", 42)
        self.assertEqual((out["ok"], out["status"], out["url"]), (True, "replied", url))
        self.assertIn(url, out["reply"])
        with patch.object(mailbus, "Item", return_value=fake_item), \
                patch.object(thread_reply, "run", side_effect=SystemExit("thread reply refused: PR is CLOSED")):
            refused = mailbus._default_apply_action(entry, "REPLY", "Owner text.", "<m7@ex>")
        self.assertEqual((refused["ok"], refused["status"]), (False, "reply_failed"))
        self.assertIn("PR is CLOSED", refused["reply"])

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
        with patch.object(mailbus, "Item", return_value=fake_item), patch.object(thread_reply, "comment", return_value=url) as posted:
            out = mailbus._default_apply_action(entry, "REPLY", "Owner text.", "<m8@ex>")
        posted.assert_called_once_with(fake_item, "owner-reply-r4.md", "Owner text.")
        self.assertEqual((out["ok"], out["status"], out["url"]), (True, "replied", url))
        for error, retry in ((SystemExit("refused"), False), (OSError("502"), True)):
            with patch.object(mailbus, "Item", return_value=fake_item), patch.object(thread_reply, "comment", side_effect=error):
                self.assertEqual(mailbus._default_apply_action(entry, "REPLY", "Owner text.", "<m8@ex>")["retry"], retry)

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
        sent, at = [], dt.datetime(2026, 12, 23, 2, 0, tzinfo=dt.timezone.utc)
        ask = lambda **extra: mailbus.request_reply(folder, thread=url, at=at, smtp_send=lambda c, m: sent.append(m), cfg=make_cfg(), **extra)
        with patch.object(mailbus.ledger, "events_path", return_value=events):
            first, again = ask(), ask()
            for spelled in (url + "/", url + "#issuecomment-5"):
                self.assertEqual(mailbus.request_reply(folder, thread=spelled, at=at, cfg=make_cfg())["already_asked"], "R1")
            self.assertFalse(mailbus.request_reply(folder, thread="not a thread", at=at, cfg=make_cfg())["ok"])
            self.assertFalse(mailbus.request_reply(folder, thread=url + "9", at=at, cfg=make_cfg())["ok"])
            self.assertEqual(mailbus.asked_owner(url, dt.datetime(2026, 12, 22, 18, 17, tzinfo=dt.timezone.utc)), "R1")
            self.assertIsNone(mailbus.asked_owner(url, at + dt.timedelta(hours=1)), "a later message asks again")
        self.assertEqual((first["short_id"], again["sent"], again["already_asked"], len(sent)), ("R1", False, "R1", 1))
        text = sent[0].get_content()
        self.assertIn(long, text.replace("\r\n", "\n"))
        self.assertLess(text.index("drowning"), text.index("Write it yourself."))
        self.assertNotIn("answered already", text)
        self.assertNotIn("elsewhere", text)
        entry = json.loads((self.state / "mail-pending.json").read_text())["items"]["R1"]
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
                self.assertEqual(mailbus._default_apply_action(entry, "PROSE", "Text.", "<t3@ex>")["retry"], retry)

    def test_a_quoted_request_is_sent_once_while_it_waits(self):
        from factory.util import write_json
        folder, url = self.root / "item-quoted", "https://github.com/o/r/issues/8"
        folder.mkdir()
        write_json(folder / "item.json", {"repo": "o/r", "status": "parked", "proposal_url": url + "#issuecomment-1"})
        (self.root / "none.jsonl").write_text("")
        at = dt.datetime(2026, 12, 23, tzinfo=dt.timezone.utc)
        ask = lambda: mailbus.request_reply(folder, "Please reply yourself.", thread=url, at=at, smtp_send=lambda c, m: None, cfg=make_cfg())
        with patch.object(mailbus.ledger, "events_path", return_value=self.root / "none.jsonl"):
            self.assertTrue(ask()["sent"])
            self.assertEqual(ask().get("already_asked"), "R1")

    def test_what_the_owner_means_with_a_command_word_or_with_chinese(self):
        def request(name, kind):
            return {"short_id": name, "kind": kind, "status": "pending", "message_id": f"<{name.lower()}@ex>"}
        active = {"P1": request("P1", "hitl_pr"), "R2": request("R2", "hitl_reply"), "R5": request("R5", "hitl_reply")}
        for to, text, name, verb in (
                ("P1", "SKIP P1, not needed anymore.", "P1", "SKIP"), ("P1", "SKIP, not needed anymore, thanks", "P1", "SKIP"),
                ("P1", "#P1 SKIP not needed", "P1", "SKIP"), ("", "SKIP R2 not now", "R2", "SKIP"), ("P1", "DROP #R2 because", "R2", "DROP"),
                ("P1", "SKIP not needed anymore for now", "P1", "UNCLEAR"), ("P1", "Drop the flag.", "P1", "UNCLEAR"), ("R5", "Drop R2 support", "R5", "UNCLEAR"),
                ("P1", "跳过这个", "P1", "UNCLEAR"), ("R5", "不用回了", "R5", "UNCLEAR"), ("P1", "#P1 修复空值", "P1", "PROSE"),
                ("P1", "#P1 Drop the flag.", "P1", "PROSE"), ("P1", "Skip the workaround and fix the cause", "P1", "PROSE"),
                ("R5", "Drop R2 support from the build matrix", "R5", "PROSE"), ("P1", "Shows `标签` in the list.", "P1", "PROSE")):
            with self.subTest(text=text, to=to):
                status, value = mailbus.resolve_target(f"<{to.lower()}@ex>" if to else "", text, active)
                self.assertEqual((status, value[0]["short_id"], value[2]), ("matched", name, verb))

    def test_an_unclear_answer_does_nothing_and_asks_the_owner(self):
        folder = self.root / "item-unclear"
        folder.mkdir()
        (folder / "item.json").write_text(json.dumps({"repo": "o/r", "status": "ready"}))
        entry = {"short_id": "P1", "kind": "hitl_pr", "item_dir": str(folder), "expected_head_sha": "abc"}
        out = mailbus._default_apply_action(entry, "UNCLEAR", "Drop the flag.", "<u@ex>")
        self.assertEqual((out["ok"], out["status"]), (False, "unclear"))
        self.assertIn("SKIP #P1", out["reply"])
        self.assertEqual(json.loads((folder / "item.json").read_text())["status"], "ready")

    def test_a_sentence_that_starts_like_a_command_is_the_owners_answer(self):
        request = {"short_id": "R1", "kind": "hitl_reply", "status": "pending", "message_id": "<r1@ex>", "thread": "https://github.com/o/r/issues/7"}
        pending = {"R1": request}
        for text in ("Skip the workaround and fix the root cause.", "Approve the direction, but here is my concern.",
                     "Pause and think about the tradeoff first.", "Drop support for Node 18\n\nIt reached its end of life."):
            with self.subTest(text=text):
                self.assertEqual(mailbus.resolve_target("<r1@ex>", text, pending), ("matched", (request, text, "PROSE")))
                self.assertEqual(mailbus.resolve_target(None, "#R1 " + text, pending)[1][2], "PROSE")
        # Too short to tell: nothing is posted and nothing is parked until the owner says which it is.
        for text in ("Drop the flag.", "Skip it", "Approve the fix.", "Pause the timer."):
            with self.subTest(text=text):
                self.assertEqual(mailbus.resolve_target("<r1@ex>", text, pending)[1][1:], (text, "UNCLEAR"))
                self.assertEqual(mailbus.resolve_target("<r1@ex>", "#R1 " + text, pending)[1][1:], (text, "PROSE"), "named first, it is the answer")
        self.assertEqual(mailbus.resolve_target("<r1@ex>", "SKIP 这个不用回了", pending)[1][2], "UNCLEAR")
        self.assertEqual(mailbus.resolve_target("<r1@ex>", "#R1 SKIP 这个不用回了", pending)[1][1:], ("这个不用回了", "SKIP"))
        self.assertEqual(mailbus.resolve_target("<r1@ex>", "Drop R2 support, please.", pending)[1][2], "UNCLEAR", "R2 is no request here")
        for text in ("SKIP", "skip.", "SKIP #R1", "#R1 skip", "SKIP\n\nSent from my new phone today"):
            with self.subTest(text=text):
                self.assertEqual(mailbus.resolve_target("<r1@ex>", text, pending)[1][2], "SKIP")
        self.assertEqual(mailbus.resolve_target("<r1@ex>", "PAUSE", pending)[0], "global")
        self.assertEqual(mailbus.resolve_target(None, "PAUSE until I am back on Monday", pending)[0], "global")
        # A new mail that names no request never goes public in somebody's issue.
        self.assertEqual(mailbus.resolve_target(None, "This was meant for another thread.", pending), ("ambiguous", ["R1"]))

    def test_an_owner_reply_survives_a_github_outage(self):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "mail-pending.json").write_text(json.dumps({"seq": {"P": 0, "R": 1, "W": 0}, "items": {
            "R1": {"short_id": "R1", "kind": "hitl_reply", "status": "pending", "message_id": "<r1@ex>", "thread": "https://github.com/o/r/issues/7"}}}))
        mail, sent, outcomes = make_inbound(message_id="<m@ex>", body="#R1 My answer."), [], []
        def tick():
            return mailbus.poll_and_apply(at=dt.datetime(2026, 12, 23, tzinfo=dt.timezone.utc), cfg=make_cfg(), imap_fetch=lambda c, s: [("INBOX", mail)],
                                          smtp_send=lambda c, m: sent.append(m), apply_action=lambda *a: outcomes.pop(0))["processed"]
        down = {"ok": False, "status": "reply_failed", "retry": True, "reply": "failed"}
        outcomes += [down, {"ok": True, "status": "replied", "reply": "posted"}]
        tick()
        self.assertEqual(sent, [], "the next tick tries again before the owner hears of it")
        self.assertEqual(tick()[0]["status"], "replied")
        self.assertEqual((tick(), sent), ([], []), "a posted reply needs no receipt")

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
