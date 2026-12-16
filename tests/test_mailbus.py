"""Unit tests for factory.core.mailbus single-thread Gmail control bus and email-hitl gating."""
import datetime as dt
from email.message import EmailMessage
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import Mock, patch

from factory.core import mailbus
from factory.oss import lanes, policy, submit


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


def make_inbound(*, sender="owner@example.com", subject="[OSS Factory] Ops Thread — 2026-W51",
                 body="Fixed cache invalidation.", message_id="<in-1@mail.example.com>",
                 in_reply_to=None, auth_results="mx.google.com; dkim=pass; spf=pass",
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

    def test_alert_cooldown_deduplicates(self):
        sent = []
        t0 = dt.datetime(2026, 12, 15, 10, 0, tzinfo=dt.timezone.utc)
        t1 = t0 + dt.timedelta(hours=2)
        t2 = t0 + dt.timedelta(hours=7)
        r0 = mailbus.send_alert("oauth", "Expired", "relogin", at=t0, smtp_send=lambda c, m: sent.append(m), cfg=make_cfg())
        r1 = mailbus.send_alert("oauth", "Expired", "relogin", at=t1, smtp_send=lambda c, m: sent.append(m), cfg=make_cfg())
        r2 = mailbus.send_alert("oauth", "Expired", "relogin", at=t2, smtp_send=lambda c, m: sent.append(m), cfg=make_cfg())
        self.assertTrue(r0["sent"])
        self.assertFalse(r1["sent"])
        self.assertEqual(r1["suppressed"], "cooldown")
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

        valid = make_inbound(sender="Owner <owner@example.com>", auth_results="mx.google.com; dkim=pass")
        self.assertEqual(mailbus.verify_sender(valid, cfg, "INBOX")[0], True)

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



    def test_imap_subject_criteria_splits_unicode_em_dash(self):
        subj = mailbus.week_subject("2026-W51")
        criteria = mailbus._imap_subject_criteria(subj)
        self.assertEqual(
            criteria,
            ["SUBJECT", '"[OSS Factory] Ops Thread"', "SUBJECT", '"2026-W51"'],
        )
        for token in criteria:
            token.encode("ascii")


if __name__ == "__main__":
    unittest.main()
