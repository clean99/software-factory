"""Single-thread mail control bus for what only the owner can do. No reports, receipts or notices go out.

All outbound messages within an ISO week attach to one RFC 5322 thread via
Subject, Message-ID, In-Reply-To, and References headers so Gmail stays below
its per-thread message split ceiling while keeping requests and answers in one
conversation. Credentials live strictly outside the repository at
~/.config/software-factory/mail.json (overridable via FACTORY_MAIL_CONFIG),
which also names the mailbox the owner reads (send_to) when it is another one.
When unconfigured, every operation degrades cleanly without failing shifts.
"""
import contextlib
import datetime as dt
import email
from email.message import EmailMessage
from email.header import decode_header, make_header
from email.utils import formatdate, parseaddr, parsedate_to_datetime
import fcntl
import hashlib
import imaplib
import json
import os
import pathlib
import re
import smtplib
import ssl
import subprocess
import sys

from factory.core import ledger, mailtext, privacy
from factory.util import CONFIG, GITHUB_URL, ROOT, CommandError, Item, git, iso, now, parse_iso, read_json, write_json

DEFAULT_CONFIG_PATH = pathlib.Path(os.path.expanduser("~")) / ".config" / "software-factory" / "mail.json"
MAX_REFERENCES = 12
INCIDENTS = "incidents.json"  # in the state folder: what the watchdog in schedule/event-loop.py finds wrong with the factory
ORIGIN_HEADER = "X-OSS-Factory-Origin"
ORIGIN_VALUE = "outbound"
# Folder label poll_and_apply passes to verify_sender for the account's own Sent mailbox, whatever Gmail calls it.
SENT_LABEL = "[Gmail]/Sent Mail"
RECEIVED_LABEL = "All Mail"
SENT_FALLBACK_MAILBOX = f'"{SENT_LABEL}"'
LIST_LINE_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$', re.I)

SHORT_ID_RE = re.compile(r"(?:^|\s)#([PRW]\d+)\b", re.I)
REPLY_TRIES = 8  # ticks of 15 minutes, about two hours of a GitHub outage
# What became of the owner's reply is mailed only when it asks something of the owner again (2026-12-23).
ASKS_AGAIN = {"unclear", "empty", "prose_refused", "reply_failed", "need_approve", "dirty_worktree"}
LEADING_CMD_RE = re.compile(r"^\s*(APPROVE|SKIP|DROP|PAUSE|RESUME)\b(?:\s+#?([PRW]\d+))?\b", re.I)
QUOTED_HEADER_PATTERNS = (
    re.compile(r"^\s*On\s+.+\s+wrote:\s*$", re.I),
    re.compile(r"^\s*在\s+.+\s*写道[：:]\s*$"),
    # A line with an address, a date and a time, such as Gmail's "<owner@example.com> 于2026年12月18日周五 06:06写道："
    re.compile(r"^(?=.*@)(?=.*\d{4}年\d{1,2}月\d{1,2}日)(?=.*\d{1,2}:\d{2}).*写道\s*[：:]\s*$"),
    # QQ Mail writes "------------------ 原始邮件 ------------------", its app "---Original---", its new page the bare words.
    re.compile(r"^\s*-{2,}\s*(?:Original(?: Message)?|原始邮件|原邮件|转发邮件)\s*-{2,}\s*$", re.I),
    re.compile(r"^\s*(?:原始邮件|原邮件)\s*[：:]?\s*$"),
    re.compile(r"^\s*From:\s+.+$", re.I),
    re.compile(r"^\s*(?:发件人|发件时间|发送时间|收件人)\s*[：:].*$"),
)
SIGNATURE_PATTERNS = (
    re.compile(r"^\s*--\s*$"),
    re.compile(r"^\s*Sent from my (?:iPhone|iPad|Android|Galaxy|Pixel|mobile)", re.I),
    re.compile(r"^\s*Get Outlook for ", re.I),
    re.compile(r"^\s*(?:发自|来自)\s*(?:我的|QQ|手机|iPhone|iPad).{0,30}$"),
)


def config_path():
    override = os.environ.get("FACTORY_MAIL_CONFIG")
    if override:
        return pathlib.Path(override).expanduser()
    return pathlib.Path(os.path.expanduser("~")) / ".config" / "software-factory" / "mail.json"


def state_dir():
    override = os.environ.get("FACTORY_MAIL_STATE_DIR")
    return pathlib.Path(override).expanduser() if override else ROOT / "workspace" / "state"


def load_mail_config():
    """Return validated mail configuration dict, or None when unconfigured or invalid."""
    path = config_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    address = (data.get("address") or "").strip()
    password = (data.get("app_password") or "").strip()
    if not address or not password:
        return None
    owners = data.get("owner_addresses")
    if not isinstance(owners, list) or not owners:
        owners = [address]
    send_to = str(data.get("send_to") or "").strip().lower()
    owner_set = sorted({a.strip().lower() for a in [*owners, send_to] if isinstance(a, str) and a.strip()})
    if not owner_set:
        return None
    return {
        "address": address,
        "app_password": password,
        "smtp_host": str(data.get("smtp_host") or "smtp.gmail.com").strip(),
        "smtp_port": int(data.get("smtp_port") or 465),
        "imap_host": str(data.get("imap_host") or "imap.gmail.com").strip(),
        "imap_port": int(data.get("imap_port") or 993),
        "owner_addresses": owner_set,
        "send_to": send_to or owner_set[0],
    }


def is_configured():
    return load_mail_config() is not None


@contextlib.contextmanager
def _state_lock():
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    lock_path = folder / "mailbus.lock"
    with open(lock_path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield folder
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def iso_week(at=None):
    current = at or now()
    year, week_num, _ = current.isocalendar()
    return f"{year}-W{week_num:02d}"


def week_subject(week_key):
    return f"[OSS Factory] Ops Thread — {week_key}"


def _thread_path(folder=None):
    return (folder or state_dir()) / "email-thread.json"


def _pending_path(folder=None):
    return (folder or state_dir()) / "mail-pending.json"


def _processed_path(folder=None):
    return (folder or state_dir()) / "processed-emails.jsonl"


def _cooldown_path(folder=None):
    return (folder or state_dir()) / "alert-cooldown.json"


def _paused_path(folder=None):
    return (folder or state_dir()) / "factory-paused.json"


def is_paused():
    data = read_json(_paused_path(), {})
    return isinstance(data, dict) and data.get("paused") is True


def set_paused(paused, reason="", source="email"):
    with _state_lock() as folder:
        payload = {"paused": bool(paused), "reason": reason, "source": source, "updated_at": iso()}
        write_json(_paused_path(folder), payload)
        return payload


def _read_pending(folder):
    data = read_json(_pending_path(folder))
    if not isinstance(data, dict):
        return {"seq": {"P": 0, "R": 0, "W": 0}, "items": {}}
    seq = data.get("seq") if isinstance(data.get("seq"), dict) else {}
    items = data.get("items") if isinstance(data.get("items"), dict) else {}
    return {"seq": {"P": int(seq.get("P", 0)), "R": int(seq.get("R", 0)), "W": int(seq.get("W", 0))}, "items": items}


def _next_short_id(pending, prefix):
    pending["seq"][prefix] = int(pending["seq"].get(prefix, 0)) + 1
    return f"{prefix}{pending['seq'][prefix]}"


def _load_processed_ids(folder):
    path = _processed_path(folder)
    if not path.is_file():
        return set()
    ids = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
            if isinstance(row, dict) and isinstance(row.get("message_id"), str):
                ids.add(row["message_id"])
        except ValueError:
            continue
    return ids


def _record_processed(folder, message_id, outcome, target=None):
    path = _processed_path(folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"at": iso(), "message_id": message_id, "outcome": outcome}
    if target:
        row["target"] = target
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _make_message_id(tag, at=None):
    stamp = (at or now()).strftime("%Y%m%dT%H%M%SZ")
    clean_tag = re.sub(r"[^A-Za-z0-9._-]+", "-", str(tag)).strip("-") or "msg"
    nonce = hashlib.sha256(f"{clean_tag}:{stamp}:{os.getpid()}".encode()).hexdigest()[:8]
    domain = os.environ.get("FACTORY_MAIL_DOMAIN", "software-factory.invalid")
    return f"<oss-factory-{clean_tag}-{stamp}-{nonce}@{domain}>"


def _default_smtp_send(cfg, msg):
    context = ssl.create_default_context()
    if int(cfg["smtp_port"]) == 465:
        with smtplib.SMTP_SSL(cfg["smtp_host"], int(cfg["smtp_port"]), timeout=30, context=context) as client:
            client.login(cfg["address"], cfg["app_password"])
            client.send_message(msg)
    else:
        with smtplib.SMTP(cfg["smtp_host"], int(cfg["smtp_port"]), timeout=30) as client:
            client.starttls(context=context)
            client.login(cfg["address"], cfg["app_password"])
            client.send_message(msg)


def send_in_thread(body, *, tag="msg", at=None, smtp_send=None, cfg=None):
    """Send a plain-text message attached to the current ISO week's single thread."""
    cfg = cfg if cfg is not None else load_mail_config()
    if not cfg:
        return {"ok": True, "configured": False, "sent": False}
    when = at or now()
    week_key = iso_week(when)
    subject_base = week_subject(week_key)
    sender = smtp_send or _default_smtp_send

    with _state_lock() as folder:
        tpath = _thread_path(folder)
        thread = read_json(tpath)
        if not isinstance(thread, dict) or thread.get("week") != week_key or not thread.get("root_message_id"):
            thread = {"week": week_key, "subject": subject_base, "root_message_id": None, "references": [], "last_message_id": None}

        message_id = _make_message_id(tag, when)
        msg = EmailMessage()
        msg["From"] = cfg["address"]
        msg["To"] = cfg["send_to"]
        msg["Date"] = formatdate(when.timestamp(), usegmt=True)
        msg["Message-ID"] = message_id
        msg[ORIGIN_HEADER] = ORIGIN_VALUE

        if thread["root_message_id"] is None:
            msg["Subject"] = subject_base
        else:
            msg["Subject"] = f"Re: {subject_base}"
            parent_id = thread.get("last_message_id") or thread["root_message_id"]
            msg["In-Reply-To"] = parent_id
            refs = list(thread.get("references") or [])
            if thread["root_message_id"] not in refs:
                refs.insert(0, thread["root_message_id"])
            if parent_id not in refs:
                refs.append(parent_id)
            if len(refs) > MAX_REFERENCES:
                refs = [refs[0]] + refs[-(MAX_REFERENCES - 1):]
            msg["References"] = " ".join(refs)

        msg.set_content(body.rstrip() + "\n", subtype="plain", charset="utf-8")
        sender(cfg, msg)

        if thread["root_message_id"] is None:
            thread["root_message_id"] = message_id
            thread["references"] = [message_id]
        else:
            refs = list(thread.get("references") or [])
            if message_id not in refs:
                refs.append(message_id)
            if len(refs) > MAX_REFERENCES:
                refs = [refs[0]] + refs[-(MAX_REFERENCES - 1):]
            thread["references"] = refs
        thread["last_message_id"] = message_id
        thread["updated_at"] = iso(when)
        write_json(tpath, thread)
        return {"ok": True, "configured": True, "sent": True, "week": week_key, "subject": msg["Subject"], "message_id": message_id}


def ask_owner(key, what, step, *, cooldown_hours=None, at=None, smtp_send=None, cfg=None):
    """Mail one step that only the owner can take. The same key is mailed again only after the cooldown, or never without one."""
    cfg = cfg if cfg is not None else load_mail_config()
    if not cfg:
        return {"ok": True, "configured": False, "sent": False}
    when = at or now()
    with _state_lock() as folder:
        cpath = _cooldown_path(folder)
        cooldowns = read_json(cpath)
        if not isinstance(cooldowns, dict):
            cooldowns = {}
        raw_last = cooldowns.get(key)
        last = parse_iso(raw_last) if isinstance(raw_last, str) and raw_last else None
        if last and (cooldown_hours is None or when - last < dt.timedelta(hours=cooldown_hours)):
            return {"ok": True, "configured": True, "sent": False, "already_asked": raw_last, "key": key}
    text = f"[需要你处理] {what.strip()}\n\n要做的事：{step.strip()}"
    result = send_in_thread(text, tag=f"alert-{key[:24]}", at=when, smtp_send=smtp_send, cfg=cfg)
    if result.get("sent"):
        with _state_lock() as folder:
            cpath = _cooldown_path(folder)
            cooldowns = read_json(cpath)
            if not isinstance(cooldowns, dict):
                cooldowns = {}
            cooldowns[key] = iso(when)
            write_json(cpath, cooldowns)
    return result


def has_pending_for(item_target, head_sha, kind="hitl_pr"):
    pending = _read_pending(state_dir())
    for entry in pending["items"].values():
        if (entry.get("status") == "pending" and entry.get("kind") == kind
                and entry.get("item_target") == item_target and entry.get("expected_head_sha") == head_sha):
            return entry.get("short_id")
    return None


def _item_target_str(item_dir):
    path = pathlib.Path(item_dir).resolve()
    try:
        return str(path.relative_to(ROOT.resolve()))
    except ValueError:
        return str(path)


def _pr_brief_summary(item):
    title = item.meta.get("slug") or item.dir.name
    summary_lines = []
    pr_path = item.file("pr.md")
    if pr_path.is_file():
        lines = [line.strip() for line in pr_path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
        if lines and lines[0].startswith("#"):
            title = lines[0].lstrip("#").strip()
            lines = lines[1:]
        summary_lines = lines[:2]
    diff_stat = ""
    try:
        base = item.meta.get("base") or "main"
        diff_stat = git(item.clone, "diff", "--shortstat", f"{base}...HEAD", check=False).strip()
    except Exception:
        pass
    return title, " ".join(summary_lines)[:260], diff_stat


def request_pr(item_dir, *, push_branch=True, at=None, smtp_send=None, cfg=None, pusher=None):
    """Prepare a fork diff and send a #P{n} owner-typed prose request in the weekly thread."""
    cfg = cfg if cfg is not None else load_mail_config()
    if not cfg:
        return {"ok": True, "configured": False, "sent": False}
    item = Item(item_dir)
    repo = item.meta["repo"]
    branch = item.meta["branch"]
    base = item.meta.get("base") or "main"
    head = item.head_sha()
    target = _item_target_str(item.dir)

    existing = has_pending_for(target, head, kind="hitl_pr")
    if existing:
        return {"ok": True, "configured": True, "sent": False, "already_pending": existing}

    me = CONFIG["github_user"]
    fork = f"{me}/{repo.split('/')[-1]}"
    if push_branch:
        if pusher is not None:
            fork = pusher(item, head) or fork
        else:
            from factory.oss import submit as oss_submit
            public = []
            found = oss_submit.target_privacy(item, public, head=head)
            if found:
                return {"ok": False, "reason": "target privacy scan failed", "findings": found}
            fork = oss_submit.ensure_fork(repo, me)
            remotes = git(item.clone, "remote").split()
            url = f"https://github.com/{fork}.git"
            if "fork" not in remotes:
                git(item.clone, "remote", "add", "fork", url)
            elif not git(item.clone, "remote", "get-url", "fork").strip().lower().removesuffix(".git").endswith(fork.lower()):
                git(item.clone, "remote", "set-url", "fork", url)
            args = ["fork", f"{head}:refs/heads/{branch}"]
            found = oss_submit.push_privacy(item, args, public)
            if found:
                return {"ok": False, "reason": "push privacy scan failed", "findings": found}
            git(item.clone, "push", *args)

    fork_owner = fork.split("/")[0]
    diff_url = f"https://github.com/{repo}/compare/{base}...{fork_owner}:{branch}"
    title, brief, stat = _pr_brief_summary(item)
    when = at or now()

    with _state_lock() as folder:
        pending = _read_pending(folder)
        short_id = _next_short_id(pending, "P")

    body_lines = [
        f"[待手写 PR 描述 | #{short_id}] {repo} — {title}",
        f"- 摘要：{brief or '(见 Diff 链接)'}" + (f" ({stat})" if stat else ""),
        f"- Diff 预览：{diff_url}",
        f"- 条目：{target}",
        f"- 绑定 Commit：{head[:12]}",
        "",
        f"直接回复本邮件输入你的 PR 说明即可（多条挂起时开头写 #{short_id}）；你手打的文字会原样作为 PR 正文提交。回复 SKIP #{short_id} 跳过。",
    ]
    sent = send_in_thread("\n".join(body_lines), tag=f"{short_id}-{head[:8]}", at=when, smtp_send=smtp_send, cfg=cfg)
    if not sent.get("sent"):
        return sent

    with _state_lock() as folder:
        pending = _read_pending(folder)
        # Keep sequence synchronized with the allocated short_id
        num = int(short_id[1:])
        if num > pending["seq"]["P"]:
            pending["seq"]["P"] = num
        pending["items"][short_id] = {
            "short_id": short_id,
            "kind": "hitl_pr",
            "status": "pending",
            "message_id": sent["message_id"],
            "item_target": target,
            "item_dir": str(item.dir),
            "repo": repo,
            "branch": branch,
            "expected_head_sha": head,
            "diff_url": diff_url,
            "created_at": iso(when),
        }
        write_json(_pending_path(folder), pending)
    return {"ok": True, "configured": True, "sent": True, "short_id": short_id, "message_id": sent["message_id"], "diff_url": diff_url}


def thread_messages(url):
    """What people said to us in this issue thread after our last comment there, oldest first, from the saved events:
    [(login, when, body)]. An acknowledged event is included, since acknowledging is not answering."""
    said = {}
    for line in ledger.event_lines(ledger.events_path()):
        if ('"proposal-' not in line and '"issue-confirmed"' not in line) or url.lower() not in line.lower():
            continue
        event = json.loads(line)
        found = event.get("detail") or {}
        if str(event.get("url")).lower() == url.lower() and event.get("kind") in {"proposal-maintainer-reply", "proposal-community-reply", "issue-confirmed"}:
            said[event["key"]] = (found.get("author_login") or "[deleted]", parse_iso(found.get("created_at") or event["at"]), found.get("body") or "")
    return sorted(said.values(), key=lambda entry: entry[1])


def text_sha256(text):
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def received(short_id, item_dir, text):
    """Whether the owner answered this item's #R request with exactly these words. Requests settled before 2026-12-23 carry
    no digest of the words; for them the settled request has to do."""
    entry = _read_pending(state_dir())["items"].get(short_id) or {}
    if entry.get("kind") != "hitl_reply" or pathlib.Path(entry.get("item_dir") or "/").resolve() != pathlib.Path(item_dir).resolve():
        return False
    if entry.get("reply_sha256"):
        return entry["reply_sha256"] == text_sha256(text)
    return bool(entry.get("resolved_by_message_id"))


def _save_owner_reply(item, short_id, body):
    """Write the owner's words into the item and note their digest with the request."""
    path = item.file(f"owner-reply-{short_id.lower()}.md")
    path.write_text(body.strip() + "\n", encoding="utf-8")
    with _state_lock() as folder:
        pending = _read_pending(folder)
        if short_id in pending["items"]:
            pending["items"][short_id]["reply_sha256"] = text_sha256(body)
            write_json(_pending_path(folder), pending)
    return path


def asked_owner(url, since):
    """The #R of a request for the owner's words in this thread or PR that was sent after `since`, whatever came of it: a
    request the owner skipped is an answer too, and a pending one must not be sent twice. Only an answer to code that had
    changed meanwhile was not used, so the owner is asked again."""
    for short_id, entry in _read_pending(state_dir())["items"].items():
        if entry.get("kind") == "hitl_reply" and entry.get("status") != "stale_sha" and str(entry.get("thread") or entry.get("pr_url")).lower() == url.lower() \
                and parse_iso(entry["created_at"]) >= since:
            return short_id
    return None


def request_reply(item_dir, maintainer_quote=None, *, notes="", comment_id=None, thread=None, at=None, smtp_send=None, cfg=None):
    """Send a #R{n} request for the owner's own words: on an email-hitl PR, or, with thread, in an issue thread where
    people want to hear from a person. A thread request quotes in full what they said after our last comment there."""
    cfg = cfg if cfg is not None else load_mail_config()
    if not cfg:
        return {"ok": True, "configured": False, "sent": False}
    item = Item(item_dir)
    repo = item.meta["repo"]
    pr_url = item.meta.get("pr_url") or ""
    target = _item_target_str(item.dir)
    when = at or now()
    if thread:
        return _request_thread_reply(item, thread, maintainer_quote, notes, when, smtp_send, cfg)
    if not maintainer_quote:
        return {"ok": False, "sent": False, "reason": "a PR reply request needs --quote"}
    head = item.head_sha()

    with _state_lock() as folder:
        pending = _read_pending(folder)
        short_id = _next_short_id(pending, "R")

    quote_clean = " ".join(str(maintainer_quote or "").split())[:600]
    notes_clean = " ".join(str(notes or "").split())[:400]
    body_lines = [
        f"[待手写维护者回复 | #{short_id}] {repo}",
        f"- PR 链接：{pr_url or target}",
        f"- 维护者原话：{quote_clean}",
    ]
    if notes_clean:
        body_lines.append(f"- 代码事实参考：{notes_clean}")
    body_lines += [
        f"- 绑定 Commit：{head[:12]}",
        "",
        f"直接回复本邮件输入你的回复正文即可（多条挂起时开头写 #{short_id}）；回复 SKIP #{short_id} 跳过。",
    ]
    sent = send_in_thread("\n".join(body_lines), tag=f"{short_id}-{head[:8]}", at=when, smtp_send=smtp_send, cfg=cfg)
    if not sent.get("sent"):
        return sent

    with _state_lock() as folder:
        pending = _read_pending(folder)
        num = int(short_id[1:])
        if num > pending["seq"]["R"]:
            pending["seq"]["R"] = num
        pending["items"][short_id] = {
            "short_id": short_id,
            "kind": "hitl_reply",
            "status": "pending",
            "message_id": sent["message_id"],
            "item_target": target,
            "item_dir": str(item.dir),
            "repo": repo,
            "pr_url": pr_url,
            "comment_id": comment_id,
            "expected_head_sha": head,
            "created_at": iso(when),
        }
        write_json(_pending_path(folder), pending)
    return {"ok": True, "configured": True, "sent": True, "short_id": short_id, "message_id": sent["message_id"]}


def _request_thread_reply(item, thread, quote, notes, when, smtp_send, cfg):
    from factory.oss import thread_reply

    if match := GITHUB_URL.match(thread):  # the browser's address may end in #issuecomment-5 or a slash
        thread = f"https://github.com/{match[1]}/{'discussions' if '/discussions/' in thread else 'issues'}/{match[2]}"
    where = thread_reply.spoken_in(item, thread)
    if not where:
        return {"ok": False, "sent": False, "reason": f"{thread} carries no comment of this item"}
    repo, number = where
    ours = [parse_iso(c["at"]) for c in item.meta.get("issue_comments") or [] if c.get("at") and str(c.get("url")).startswith(thread + "#")]
    said = [entry for entry in thread_messages(thread) if not ours or entry[1] > max(ours)]
    if not said and not quote:
        return {"ok": False, "sent": False, "reason": f"nobody has written in {thread} since our last comment; pass --quote for what the owner should answer"}
    # Without a saved message only a request that still waits tells that this one was asked already.
    earlier = asked_owner(thread, said[-1][1]) if said else next(
        (sid for sid, entry in _read_pending(state_dir())["items"].items()
         if entry.get("status") == "pending" and str(entry.get("thread")).lower() == thread.lower()), None)
    if earlier:
        return {"ok": True, "configured": True, "sent": False, "already_asked": earlier}
    with _state_lock() as folder:
        short_id = _next_short_id(_read_pending(folder), "R")
    lines = [f"[请你亲自回复 | #{short_id}] {repo}#{number}", f"- 讨论：{thread}",
             "- 对方希望由真人回复，工厂不会在这里发任何自动写的内容。", "", "对方原话："]
    lines += [f"{login}（{moment.astimezone(dt.timezone.utc):%Y-%m-%d %H:%M} UTC）：\n{body.strip()}\n" for login, moment, body in said] or [str(quote).strip(), ""]
    if notes:
        lines += [f"事实参考：{' '.join(str(notes).split())[:600]}", ""]
    if "/discussions/" in thread:
        lines.append(f"这是 GitHub 讨论区，工厂不能代发，请你直接在网页上回复。回复完了，或者不想回，都请给本邮件回一句 SKIP #{short_id}，这条待办才会消掉。")
    else:
        lines.append(f"直接回复本邮件，你写的文字会原样发到这个讨论里（多条挂起时开头写 #{short_id}）；不想回就回复 SKIP #{short_id}。")
    sent = send_in_thread("\n".join(lines), tag=f"{short_id}-thread", at=when, smtp_send=smtp_send, cfg=cfg)
    if not sent.get("sent"):
        return sent
    with _state_lock() as folder:
        pending = _read_pending(folder)
        pending["seq"]["R"] = max(pending["seq"]["R"], int(short_id[1:]))
        pending["items"][short_id] = {
            "short_id": short_id, "kind": "hitl_reply", "status": "pending", "message_id": sent["message_id"], "thread": thread,
            "item_target": _item_target_str(item.dir), "item_dir": str(item.dir), "repo": repo, "created_at": iso(when)}
        write_json(_pending_path(folder), pending)
    return {"ok": True, "configured": True, "sent": True, "short_id": short_id, "message_id": sent["message_id"]}


def _not_posted(short_id, reason):
    return f"[没有发出去 | #{short_id}] 原因：{reason[:240]}\n请改好后以 #{short_id} 开头再回一次；不想回了就回 SKIP #{short_id}。"


def _post_thread_reply(entry, body):
    """The owner's words go into the issue thread. A finished item is watched again, so the next answer reaches the owner."""
    from factory.oss import plan, thread_reply

    item, short_id = Item(entry["item_dir"]), entry["short_id"]
    name = _save_owner_reply(item, short_id, body).name
    try:
        url = thread_reply.on_issue(item, name, body.strip(), entry["thread"])
    except (SystemExit, Exception) as error:
        # A refusal of the text needs the owner; anything else, such as a GitHub outage, is tried again by the next ticks.
        reason = str(error) or type(error).__name__
        return {"ok": False, "status": "reply_failed", "reason": reason, "retry": not isinstance(error, SystemExit), "reply": _not_posted(short_id, reason)}
    if item.meta.get("status") in plan.INACTIVE - plan.PARKED - {"merged"}:
        # The conversation is watched again, but the question itself stays ended and takes no place in the proposal window.
        ended = item.meta.get("dropped_at") or item.meta.get("closed_at") or item.meta.get("updated_at") or iso()
        item.meta.update(status="parked", parked_reason=f"the owner is talking with the maintainer on {entry['thread']} (#{short_id})",
                         question_ended_at=ended, updated_at=iso())
        item.save()
    return {"ok": True, "status": "replied", "url": url, "reply": f"[已回复维护者 | #{short_id}] {url}"}


def request_merge(branch, summary, *, expected_head_sha=None, suite_summary="", at=None, smtp_send=None, cfg=None, repo_root=None):
    """Send a #W{n} approval request for a verified self-improvement or own-repo branch."""
    cfg = cfg if cfg is not None else load_mail_config()
    if not cfg:
        return {"ok": True, "configured": False, "sent": False}
    root = pathlib.Path(repo_root or ROOT)
    head = expected_head_sha or git(root, "rev-parse", "--verify", f"{branch}^{{commit}}")
    when = at or now()

    with _state_lock() as folder:
        pending = _read_pending(folder)
        for entry in pending["items"].values():
            if (entry.get("status") == "pending" and entry.get("kind") == "weekly_merge"
                    and entry.get("branch_ref") == branch and entry.get("expected_head_sha") == head):
                return {"ok": True, "configured": True, "sent": False, "already_pending": entry["short_id"]}
        short_id = _next_short_id(pending, "W")

    body_lines = [
        f"[待审批合入分支 | #{short_id}] {branch}",
        f"- 改动摘要：{summary.strip()}",
        f"- 绑定 Commit：{head[:12]}",
    ]
    if suite_summary:
        body_lines.append(f"- 测试结果：{suite_summary.strip()}")
    body_lines += [
        "",
        f"回复 APPROVE #{short_id} 自动合入主干；回复 SKIP #{short_id} 放弃。",
    ]
    sent = send_in_thread("\n".join(body_lines), tag=f"{short_id}-{head[:8]}", at=when, smtp_send=smtp_send, cfg=cfg)
    if not sent.get("sent"):
        return sent

    with _state_lock() as folder:
        pending = _read_pending(folder)
        num = int(short_id[1:])
        if num > pending["seq"]["W"]:
            pending["seq"]["W"] = num
        pending["items"][short_id] = {
            "short_id": short_id,
            "kind": "weekly_merge",
            "status": "pending",
            "message_id": sent["message_id"],
            "branch_ref": branch,
            "repo_root": str(root),
            "expected_head_sha": head,
            "created_at": iso(when),
        }
        write_json(_pending_path(folder), pending)
    return {"ok": True, "configured": True, "sent": True, "short_id": short_id, "message_id": sent["message_id"]}


def _drop_card(text, addresses):
    """QQ Mail can end a mail with a card: the writer's nickname and, right below it, the address."""
    lines = text.splitlines()
    if not lines or lines[-1].strip(" <>").lower() not in addresses:
        return text
    lines.pop()
    if len(lines) > 1 and lines[-1].strip() and not lines[-2].strip() and len(lines[-1].strip()) <= 30:
        lines.pop()
    return "\n".join(lines).rstrip()


def strip_quoted_reply(text, addresses=()):
    """Extract only the owner's freshly typed top reply, stripping quoted thread text and signatures."""
    if not text:
        return ""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    kept = []
    for line in lines:
        if line.lstrip().startswith(">"):
            break
        if any(pat.match(line) for pat in QUOTED_HEADER_PATTERNS):
            break
        if any(pat.match(line) for pat in SIGNATURE_PATTERNS):
            break
        kept.append(line)
    # Trim trailing blank lines and quote-attribution lead-ins wrapped across two lines
    while kept and not kept[-1].strip():
        kept.pop()
    return drop_signature(_drop_card("\n".join(kept).strip(), addresses))


SIGN_OFF = re.compile(
    r"(?i)yours truly|yours sincerely|many thanks|thank you|thanks|cheers|best regards|kind regards|warm regards|"
    r"regards|best wishes|all the best|best|sincerely|谢谢|感谢|多谢|此致|敬礼|祝好")
SIGNATURE_MAX_LINES = 3


def _signature_line(line, names):
    """'name' for a line holding only an owner name and sign-off words, 'sign-off' for sign-off words alone, else None."""
    rest = line.strip().casefold()
    if not rest or len(rest) > 60:
        return None
    named = False
    for name in names:
        if name in rest:
            named, rest = True, rest.replace(name, " ")
    if re.sub(r"[\W_]+", "", SIGN_OFF.sub(" ", rest)):
        return None
    return "name" if named else "sign-off"


def drop_signature(text):
    """Drop closing lines that hold only the owner's name and sign-off words: a mail signature, not prose.

    Gmail adds no '-- ' line before a typed sign-off, and UnoCSS #5598 went out ending in one (2026-12-20). The names
    are the private_terms of the local config. At most three closing lines go, and only when one of them names the
    owner; a sentence that merely mentions a name stays, and the publication scan then refuses the text instead of the
    factory editing the owner's words. Saved prose is cleaned again when it is read, so a later config change applies."""
    names = sorted({v.casefold() for term in CONFIG.get("private_terms", []) for v in privacy.name_variants(term) if v.strip()},
                   key=len, reverse=True)
    if not names or not text:
        return text
    lines = text.rstrip().splitlines()
    cut, taken, named = len(lines), 0, False
    while cut and taken < SIGNATURE_MAX_LINES:
        if not lines[cut - 1].strip():
            cut -= 1
            continue
        kind = _signature_line(lines[cut - 1], names)
        if kind is None:
            break
        named = named or kind == "name"
        taken += 1
        cut -= 1
    body = "\n".join(lines[:cut]).rstrip()
    return body if named and body else text


def _vouched_for(msg, domain):
    """Whether the receiving server found that this domain sent the mail. Only its own result counts, the topmost one: a pass
    of another domain proves nothing about the From line, and a sender can add result headers of its own below."""
    top = str((msg.get_all("Authentication-Results") or [""])[0]).lower()
    top = re.sub(r"\([^()]*\)", " ", re.sub(r'"[^"]*"', '""', top))
    own = re.escape(domain) + r"(?=\s|$)"
    return any(re.search(rf"\bdmarc=pass\b.*\bheader\.from={own}|\bdkim=pass\b.*\bheader\.(?:i=[\w.+-]*@|d=){own}", clause, re.S)
               for clause in top.split(";"))


def verify_sender(msg, cfg, folder_name="INBOX"):
    """Accept only verified replies from owner_addresses, rejecting factory echoes and spoofed From headers."""
    if (msg.get(ORIGIN_HEADER) or "").strip().lower() == ORIGIN_VALUE:
        return False, "outbound-echo"
    mid = (msg.get("Message-ID") or "").strip()
    if mid.startswith("<oss-factory-"):
        return False, "outbound-message-id"
    _, sender_addr = parseaddr(msg.get("From") or "")
    sender_addr = sender_addr.strip().lower()
    if not sender_addr or sender_addr not in set(cfg["owner_addresses"]):
        return False, f"untrusted-sender:{sender_addr or 'empty'}"
    if "sent" in str(folder_name or "").lower():
        return True, "sent-folder"
    if _vouched_for(msg, sender_addr.rpartition("@")[2]):
        return True, "auth-results-pass"
    return False, "sender-not-authenticated"


def _alone(text, match):
    """Whether nothing else stands on the line of this command."""
    return not text[match.end():].split("\n", 1)[0].strip(" .!。！")


def _read_reply(text, entry):
    """(verb, body) of a reply to this request. Where we asked for the owner's own words, a command stands alone on its line
    or before a comma ("SKIP, not needed"). A longer text that begins with such a word is the answer ("Skip the workaround
    and fix the cause"); a short one, one in capitals or one in Chinese could be either ("Drop the flag."), so nothing is
    posted or parked and the owner is asked (UNCLEAR). Naming the request first settles it."""
    tag = re.match(rf"\s*#{re.escape(entry['short_id'])}\b[\s:：,，]*", text, re.I)
    text = text[tag.end():] if tag else text
    match = LEADING_CMD_RE.match(text)
    words_wanted = entry.get("kind") in {"hitl_pr", "hitl_reply"}
    if not match:
        # The words go out to an English thread: a Chinese line ("跳过这个") is rather meant for the factory.
        chinese = re.search(r"[\u4e00-\u9fff]", re.sub(r"`[^`]*`", "", text))
        return "UNCLEAR" if words_wanted and chinese and not tag else "PROSE", text.strip()
    verb, rest = match.group(1).upper(), text[match.end():].strip()
    loud = match.group(1).isupper()
    ends_there = bool(re.match(r"[,，.。;；:：!！(（—–-]", rest)) and verb not in {"PAUSE", "RESUME"}
    if not words_wanted or _alone(text, match) or ends_there or tag and loud:
        return verb, rest
    if tag:
        return "PROSE", text.strip()
    return "UNCLEAR" if loud or len(rest.split()) <= 3 else "PROSE", text.strip()


def resolve_target(in_reply_to, clean_text, pending_items, sent_at=None):
    """Resolve which pending request a reply addresses.

    The single-pending fallback never matches a reply to another factory message, such as an alert, or a reply whose
    Date (sent_at) is earlier than the request: neither is PR prose for it.

    Returns (status, value):
      - ("global", ("PAUSE"|"RESUME", ""))
      - ("matched", (entry, stripped_text, command))
      - ("ambiguous", [short_ids...])
      - ("none", reason)
    """
    active = {sid: entry for sid, entry in pending_items.items() if entry.get("status") == "pending"}
    reply_id = (in_reply_to or "").strip()
    replied = next((entry for entry in active.values() if reply_id and entry.get("message_id") == reply_id), None)
    cmd_match = LEADING_CMD_RE.match(clean_text or "")
    if cmd_match:
        verb, alone = cmd_match.group(1).upper(), _alone(clean_text, cmd_match)
        explicit_id = (cmd_match.group(2) or "").upper()
        words_wanted = replied and replied.get("kind") in {"hitl_pr", "hitl_reply"}
        if verb in {"PAUSE", "RESUME"} and (alone or not words_wanted):
            return "global", (verb, clean_text[cmd_match.end():].strip())
        # "Drop R2 support" names no request, unless it answers the mail of #R2 or no mail at all.
        named = explicit_id in active and (not replied or replied["short_id"].upper() == explicit_id)
        if explicit_id and (alone or named or "#" in cmd_match[0]):
            if explicit_id in active:
                return "matched", (active[explicit_id], clean_text[cmd_match.end():].strip(), verb)
            return "none", f"unknown-or-closed-id:{explicit_id}"

    # 1. Exact In-Reply-To header match
    if replied:
        verb, body = _read_reply(clean_text, replied)
        return "matched", (replied, body, verb)

    # 2. Explicit #ID tag anywhere in the reply
    tag_match = SHORT_ID_RE.search(clean_text or "")
    if tag_match:
        short_id = tag_match.group(1).upper()
        if short_id in active:
            leads = not clean_text[:tag_match.start()].strip()
            named = clean_text if leads else re.sub(rf"\s#{re.escape(short_id)}\b\s*", " ", clean_text, count=1, flags=re.I).strip()
            verb, body = _read_reply(named, active[short_id])
            return "matched", (active[short_id], body, verb)
        return "none", f"unknown-or-closed-id:{short_id}"

    # 3. Single unambiguous active pending item, only for a reply written after that request was sent
    if len(active) == 1:
        entry = next(iter(active.values()))
        short_id = entry["short_id"]
        if reply_id.startswith("<oss-factory-") and not re.match(
                rf"<oss-factory-(?:ack-)?{re.escape(short_id)}-", reply_id, re.I):
            return "none", f"reply-to-other-message:{short_id}"
        try:
            created = _aware(parse_iso(entry["created_at"])) if entry.get("created_at") else None
        except (TypeError, ValueError):
            created = None
        if sent_at is not None and created is not None and _aware(sent_at) < created:
            return "none", f"reply-predates-request:{short_id}"
        if entry.get("thread"):
            # These words would go public in somebody's issue: the owner names the request, or answers its mail directly.
            return "ambiguous", [short_id]
        verb, body = _read_reply(clean_text, entry)
        return "matched", (entry, body, verb)

    if len(active) > 1:
        return "ambiguous", sorted(active.keys())
    return "none", "no-pending-items"


def _imap_subject_criteria(subject):
    """Build ASCII-safe IMAP SEARCH SUBJECT criteria for subjects containing Unicode."""
    parts = [part.strip().replace('"', "") for part in re.split(r"[^\x20-\x7e]+", str(subject or ""))]
    parts = [part for part in parts if part]
    if not parts:
        return []
    criteria = []
    for part in parts:
        criteria.extend(["SUBJECT", f'"{part}"'])
    return criteria


def _decode_subject(msg):
    raw = msg.get("Subject") or ""
    try:
        return str(make_header(decode_header(raw)))
    except Exception:
        return str(raw)


def _mailbox(client, flag, fallback):
    """The quoted name of the account's mailbox with this IMAP special-use flag, such as \\Sent.

    Gmail localizes the names (zh-CN Sent: "[Gmail]/&XfJT0ZCuTvY-"), so the English ones only serve as the fallback."""
    try:
        typ, data = client.list()
    except imaplib.IMAP4.error:
        return fallback
    def text(value):
        return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value or "")

    if typ == "OK":
        for line in data or []:
            literal = None
            if isinstance(line, tuple) and len(line) >= 2:  # name sent as an IMAP literal: (b'(...) "/" {N}', b'name')
                line, literal = line[0], line[1]
            match = LIST_LINE_RE.match(text(line).strip())
            if match and flag.lower() in match.group("flags").lower().split():
                if literal is not None:
                    return '"' + text(literal).replace("\\", "\\\\").replace('"', '\\"') + '"'
                name = match.group("name").strip()
                return name if name.startswith('"') else f'"{name}"'
    return fallback


def _default_imap_fetch(cfg, subjects):
    """Fetch raw RFC822 messages matching our weekly thread subjects: from Sent what the owner wrote in this account, and
    from all received mail, archived or not, what the owner wrote from another address.

    A reply from this same account counts only by its Sent copy, which proves its sender: Gmail adds no
    Authentication-Results to the received copy of a message to oneself."""
    results = []
    seen = set()
    context = ssl.create_default_context()
    with imaplib.IMAP4_SSL(cfg["imap_host"], int(cfg["imap_port"]), ssl_context=context) as client:
        client.login(cfg["address"], cfg["app_password"])
        places = [(SENT_LABEL, _mailbox(client, "\\Sent", SENT_FALLBACK_MAILBOX), [])]
        places += [(RECEIVED_LABEL, _mailbox(client, "\\All", "INBOX"), ["FROM", f'"{address}"'])
                   for address in cfg["owner_addresses"] if address != cfg["address"].lower()]
        for label, mailbox, sender in places:
            typ, _ = client.select(mailbox, readonly=True)
            if typ != "OK":
                continue
            for subj in subjects:
                criteria = _imap_subject_criteria(subj)
                if not criteria:
                    continue
                typ, data = client.search(None, *sender, *criteria)
                if typ != "OK" or not data or not data[0]:
                    continue
                for num in data[0].split():
                    ftyp, msg_data = client.fetch(num, "(RFC822)")
                    if ftyp != "OK" or not msg_data:
                        continue
                    for part in msg_data:
                        if isinstance(part, tuple) and len(part) >= 2:
                            raw = part[1]
                            msg = email.message_from_bytes(raw)
                            decoded_subj = _decode_subject(msg)
                            if subj.lower() not in decoded_subj.lower():
                                continue
                            mid = (msg.get("Message-ID") or "").strip()
                            if mid and mid in seen:
                                continue
                            if mid:
                                seen.add(mid)
                            results.append((label, msg))
    return results


def ship_owner_prose(item, short_id, runner=None):
    """Publish an item whose owner-typed prose just arrived, through the ship procedure every shift uses.

    ship records the standing approval and runs the release gate, which accepts the owner's prose for this head; a
    bare submit lacks the approval and so always failed (#P1, #P2, 2026-12-20/21). A refused item keeps its prose bound
    to the head and its request pending, so a later contribution shift ships it, or a new reply replaces the prose."""
    from factory.oss import plan
    held = plan.no_room(item.meta, plan.repo_rows(item.meta["repo"]))
    if held:
        return {"ok": False, "status": "submit_failed", "step": "window", "reason": held,
                "reply": (f"[已保存，等待提交 | #{short_id}] 这个仓库还有我们的 PR 没人回复，先不提新的。"
                          "说明已绑定当前代码版本，等维护者回复后，贡献班次会自动提交，不用再回复。")}
    if runner is None:
        from factory.oss import ship
        runner = ship.run
    try:
        result = runner(str(item.dir))
    except Exception as error:
        # Escaping here would leave the email unprocessed and rerun ship on every tick; the shift retries instead.
        result = {"steps": [{"name": "ship", "ok": False, "detail": f"{type(error).__name__}: {error}"}]}
    url = result.get("pr_url")
    if url:
        warnings = "; ".join(result.get("warnings") or [])
        return {"ok": True, "status": "submitted", "url": url,
                "reply": f"[已提交 PR | #{short_id}] {url}" + (f"\n提交后检查有提醒：{warnings[:600]}" if warnings else "")}
    stopped = next((step for step in result.get("steps", []) if not step.get("ok")), None)
    step = stopped["name"] if stopped else "ship"
    detail = (stopped or {}).get("detail") or "ship finished without opening a PR"
    if "PR body scan failed" in detail:
        # The text itself cannot go out, so no shift will ever ship it; the finding is not echoed back by mail.
        return {"ok": False, "status": "prose_refused", "step": step, "reason": "PR body scan failed",
                "reply": (f"[未提交 | #{short_id}] 这段说明里有不能公开的内容（名字、邮箱、公司或内部链接一类），"
                          f"工厂没有发出，也不会自动重试。请回复 #{short_id} 重写一版。")}
    return {"ok": False, "status": "submit_failed", "step": step, "reason": detail,
            "reply": (f"[提交失败 | #{short_id}] 停在 {step}：{detail[:900]}\n"
                      "说明已保存并绑定当前代码版本，之后的贡献班次会接着提交，除非另行通知不用再回复；"
                      "代码有改动时工厂会重新发 Diff 请你确认。")}


def _seq(short_id):
    digits = re.sub(r"\D", "", short_id or "")
    return int(digits) if digits else 0


def reconcile_submitted(*, at=None, dry_run=False):
    """Settle #P requests whose outcome a shift decided.

    A request refused in the mail path stays pending while its prose waits for the next shift. Without this it stayed
    pending after the PR opened (#P1), and requests for parked, removed or re-built items never closed, which made
    later unnumbered replies ambiguous."""
    from factory.oss.ship import STOPPED

    when = at or now()
    submitted, closed = {}, []
    with _state_lock() as folder:
        pending = _read_pending(folder)
        open_requests = {sid: e for sid, e in pending["items"].items()
                         if e.get("status") == "pending" and e.get("kind") == "hitl_pr" and e.get("item_dir")}
        newest = {}
        for sid, e in open_requests.items():
            key = e.get("item_target") or e["item_dir"]
            if _seq(sid) > _seq(newest.get(key)):
                newest[key] = sid
        for sid, e in sorted(open_requests.items(), key=lambda pair: _seq(pair[0])):
            meta = read_json(pathlib.Path(e["item_dir"]) / "item.json")
            newer = newest[e.get("item_target") or e["item_dir"]]
            if not isinstance(meta, dict):
                closed.append((sid, "withdrawn", "item removed"))
            elif meta.get("pr_url"):
                submitted.setdefault(meta["pr_url"], []).append(sid)
            elif meta.get("status") in STOPPED:
                closed.append((sid, "withdrawn", f"item {meta['status']}"))
            elif newer != sid:
                closed.append((sid, "superseded", f"newer request #{newer}"))
        if (closed or submitted) and not dry_run:
            for sid, status, why in closed:
                pending["items"][sid].update(status=status, resolved_at=iso(when), resolved_by="reconcile", resolution=why)
            for url, sids in submitted.items():
                for sid in sids:
                    pending["items"][sid].update(status="submitted", resolved_at=iso(when), resolved_by="shift", url=url)
            write_json(_pending_path(folder), pending)
    return {"submitted": [{"short_ids": sids, "url": url} for url, sids in submitted.items()],
            "closed": [{"short_id": s, "status": st, "why": w} for s, st, w in closed]}


def _no_words(short_id):
    return f"[没读到正文 | #{short_id}] 这封回信里没有读到你写的字（写在引用下面的读不到）。请把正文写在最上面，以 #{short_id} 开头再回一次。"


def _default_apply_action(entry, verb, body, message_id):
    """Execute one whitelisted state-machine action for a verified owner reply."""
    kind = entry["kind"]
    short_id = entry["short_id"]
    if kind in {"hitl_pr", "hitl_reply"} and not (pathlib.Path(entry.get("item_dir") or "/nonexistent") / "item.json").is_file():
        # Item() raises SystemExit for a missing item, which no caller catches: the tick would die on this mail forever.
        return {"ok": False, "status": "item_missing", "reply": f"[未处理 | #{short_id}] 这条请求对应的条目已经不在了，回复已忽略。"}

    if verb == "UNCLEAR":
        return {"ok": False, "status": "unclear",
                "reply": (f"[没有执行 | #{short_id}] 分不清「{body[:80]}」是命令还是要发出去的正文，所以什么都没做。"
                          f"要跳过请只回 SKIP #{short_id}；要原样发出去，请在开头加上 #{short_id} 再发一次。")}
    if verb in {"SKIP", "DROP"}:
        if entry.get("thread"):
            return {"ok": True, "status": "skipped", "reply": f"[已跳过 | #{short_id}] 这个讨论不回复。"}
        if kind in {"hitl_pr", "hitl_reply"} and entry.get("item_dir"):
            item = Item(entry["item_dir"])
            item.meta.update(status="parked", parked_reason=f"owner skipped via email (#{short_id})", updated_at=iso())
            item.save()
        return {"ok": True, "status": "skipped", "reply": f"[已跳过 | #{short_id}] 已记录跳过，不再跟进该条目。"}

    if kind == "hitl_pr":
        if not body.strip():
            return {"ok": False, "status": "empty", "reply": _no_words(short_id)}
        item = Item(entry["item_dir"])
        if item.meta.get("pr_url"):
            return {"ok": True, "status": "already_submitted", "url": item.meta["pr_url"],
                    "reply": f"[已提交过 | #{short_id}] {item.meta['pr_url']}\n这次的说明没有用上：PR 已经开了，工厂不改已发出的 PR 正文。"}
        live_head = item.head_sha()
        if live_head != entry["expected_head_sha"]:
            return {
                "ok": False,
                "status": "stale_sha",
                "reply": f"[SHA 已变更，拒绝旧版提交 | #{short_id}] 预期 {entry['expected_head_sha'][:12]}，当前为 {live_head[:12]}；请待工厂重发最新 Diff 后确认。",
            }
        item.file("owner-prose.md").write_text(body.strip() + "\n", encoding="utf-8")
        write_json(item.file("owner-prose.json"), {
            "head_sha": live_head,
            "email_message_id": message_id,
            "short_id": short_id,
            "received_at": iso(),
        })
        return ship_owner_prose(item, short_id)

    if kind == "hitl_reply":
        if not body.strip():
            return {"ok": False, "status": "empty", "reply": _no_words(short_id)}
        if entry.get("thread"):
            return _post_thread_reply(entry, body)
        item = Item(entry["item_dir"])
        live_head = item.head_sha()
        if live_head != entry["expected_head_sha"]:
            return {
                "ok": False,
                "status": "stale_sha",
                "reply": f"[SHA 已变更，拒绝发送回复 | #{short_id}] 预期 {entry['expected_head_sha'][:12]}，当前 {live_head[:12]}。",
            }
        reply_file = _save_owner_reply(item, short_id, body)
        comment_id = entry.get("comment_id")
        from factory.oss import thread_reply
        # Both return the reply URL and refuse with SystemExit. Escaping here left the email unprocessed, so every
        # tick re-ran the (idempotent) post and blocked later replies in the same poll (#R1, 2026-12-21).
        try:
            if comment_id is None:
                url = thread_reply.comment(item, reply_file.name, body.strip())
            else:
                url = thread_reply.run(item, reply_file.name, body.strip(), int(comment_id))
        except (SystemExit, Exception) as error:
            reason = str(error) or type(error).__name__
            return {"ok": False, "status": "reply_failed", "reason": reason, "retry": not isinstance(error, SystemExit), "reply": _not_posted(short_id, reason)}
        return {"ok": True, "status": "replied", "url": url, "reply": f"[已回复维护者 | #{short_id}] {url}"}

    if kind == "weekly_merge":
        if verb != "APPROVE":
            return {"ok": False, "status": "need_approve", "reply": f"[未合入 | #{short_id}] 合并分支请明确回复 APPROVE #{short_id} 或 SKIP #{short_id}。"}
        root = pathlib.Path(entry.get("repo_root") or ROOT)
        branch = entry["branch_ref"]
        live_head = git(root, "rev-parse", "--verify", f"{branch}^{{commit}}", check=False).strip()
        if live_head != entry["expected_head_sha"]:
            return {
                "ok": False,
                "status": "stale_sha",
                "reply": f"[分支 SHA 已变更，拒绝合入 | #{short_id}] 预期 {entry['expected_head_sha'][:12]}，当前 {live_head[:12] or 'missing'}。",
            }
        dirty = git(root, "status", "--porcelain", "--untracked-files=no", check=False).strip()
        if dirty:
            return {"ok": False, "status": "dirty_worktree", "reply": f"[没有合入 | #{short_id}] 工厂目录里有没提交的改动。请稍后再回一次 APPROVE #{short_id}。"}
        git(root, "merge", "--no-edit", branch)
        return {"ok": True, "status": "merged", "reply": f"[已合入主干 | #{short_id}] 分支 {branch} ({live_head[:12]}) 已合入 main。"}

    return {"ok": False, "status": "unsupported", "reply": f"[不支持的操作 | #{short_id}]"}


def _aware(when):
    """when with UTC assumed for a naive value."""
    return when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)


def _sent_at(msg):
    """The message's Date as an aware datetime, or None when absent or unparsable."""
    try:
        when = parsedate_to_datetime(str(msg.get("Date") or ""))
    except (TypeError, ValueError, IndexError, OverflowError, AttributeError):
        return None
    return _aware(when) if when is not None else None


def poll_and_apply(*, dry_run=False, at=None, imap_fetch=None, smtp_send=None, apply_action=None, cfg=None):
    """Poll the weekly threads for verified owner replies and apply whitelisted actions once."""
    cfg = cfg if cfg is not None else load_mail_config()
    if not cfg:
        return {"ok": True, "configured": False, "processed": [], "rejected": []}
    when = at or now()
    cur_week = iso_week(when)
    prev_week = iso_week(when - dt.timedelta(days=7))
    subjects = list(dict.fromkeys([week_subject(cur_week), week_subject(prev_week)]))
    fetcher = imap_fetch or _default_imap_fetch
    applier = apply_action or _default_apply_action

    messages = fetcher(cfg, subjects)
    processed, rejected = [], []

    for folder_name, msg in messages:
        mid = (msg.get("Message-ID") or "").strip()
        if not mid:
            mid = "<no-id-" + hashlib.sha256(str(msg).encode("utf-8", errors="replace")).hexdigest()[:16] + ">"
        with _state_lock() as folder:
            if mid in _load_processed_ids(folder):
                continue
        ok_sender, sender_reason = verify_sender(msg, cfg, folder_name)
        if not ok_sender:
            if sender_reason not in {"outbound-echo", "outbound-message-id"}:
                rejected.append({"message_id": mid, "reason": sender_reason})
            continue

        clean_text = strip_quoted_reply(mailtext.body(msg), cfg["owner_addresses"])
        with _state_lock() as folder:
            pending = _read_pending(folder)
        if clean_text:
            status, payload = resolve_target(msg.get("In-Reply-To"), clean_text, pending["items"], _sent_at(msg))
        else:
            # An answer without a word we can read is told to its writer; anything else empty says nothing.
            asked = next((e for e in pending["items"].values() if e.get("status") == "pending" and e.get("message_id") == (msg.get("In-Reply-To") or "").strip()), None)
            if not asked:
                continue
            status, payload = "matched", (asked, "", "PROSE")

        if status == "global":
            verb, reason = payload
            if not dry_run:
                set_paused(verb == "PAUSE", reason=reason, source="email")
                with _state_lock() as folder:
                    _record_processed(folder, mid, f"global:{verb}")
            processed.append({"message_id": mid, "action": verb, "dry_run": dry_run})
            continue

        if status == "ambiguous":
            ids = payload
            if not dry_run:
                with _state_lock() as folder:
                    _record_processed(folder, mid, "ambiguous")
                id_list = ", ".join(f"#{sid}" for sid in ids)
                send_in_thread(
                    f"[请标明编号] 当前有多条待确认事项（{id_list}），无法确定这条回复对应哪一项。请在回复开头写上对应编号（例如 #{ids[0]} ...）。",
                    tag="ambiguous",
                    at=when,
                    smtp_send=smtp_send,
                    cfg=cfg,
                )
            processed.append({"message_id": mid, "action": "ambiguous", "candidates": ids, "dry_run": dry_run})
            continue

        if status != "matched":
            if not dry_run:
                with _state_lock() as folder:
                    _record_processed(folder, mid, f"ignored:{payload}")
            rejected.append({"message_id": mid, "reason": payload})
            continue

        entry, body, verb = payload
        short_id = entry["short_id"]
        if dry_run:
            processed.append({"message_id": mid, "short_id": short_id, "verb": verb, "body_preview": body[:120], "dry_run": True})
            continue

        outcome = applier(entry, verb, body, mid)
        failures = entry.get("failures", 0) + 1
        if outcome.get("retry") and failures < REPLY_TRIES:
            with _state_lock() as folder:
                pending = _read_pending(folder)
                pending["items"][short_id]["failures"] = failures
                write_json(_pending_path(folder), pending)
            processed.append({"message_id": mid, "short_id": short_id, "verb": verb, **outcome})
            continue
        with _state_lock() as folder:
            pending = _read_pending(folder)
            if short_id in pending["items"]:
                if outcome.get("ok") or outcome.get("status") in {"skipped", "stale_sha", "item_missing"}:
                    pending["items"][short_id]["status"] = outcome.get("status") or "done"
                    pending["items"][short_id]["resolved_at"] = iso(when)
                    pending["items"][short_id]["resolved_by_message_id"] = mid
                    write_json(_pending_path(folder), pending)
            _record_processed(folder, mid, outcome.get("status") or "done", target=short_id)

        if outcome.get("reply") and outcome.get("status") in ASKS_AGAIN:
            send_in_thread(outcome["reply"], tag=f"ack-{short_id}", at=when, smtp_send=smtp_send, cfg=cfg)
        processed.append({"message_id": mid, "short_id": short_id, "verb": verb, **outcome})

    reconciled = reconcile_submitted(at=when, dry_run=dry_run)
    return {"ok": True, "configured": True, "processed": processed, "rejected": rejected, "reconciled": reconciled}


def format_weekly_digest(data=None):
    """Build a concise plain-text weekly Ops digest from metrics data and pending mail queue."""
    if data is None:
        from factory.core import metrics
        snapshot = metrics.read_snapshot(ROOT, CONFIG)
        data = metrics.compute(snapshot, CONFIG)
    cohort = data.get("cohort") or {}
    rolling = data.get("rolling_30d") or {}
    m = data.get("metrics") or {}
    pending = _read_pending(state_dir())
    open_pending = [e for e in pending["items"].values() if e.get("status") == "pending"]

    lines = [
        f"[周度运维简报 | {iso_week()}] Software Factory Ops Digest",
        f"- 全量成熟样本（>=14d）：{cohort.get('merged', 0)}/{cohort.get('n', 0)} 合入，无返工 {cohort.get('merged_no_rework', 0)}/{cohort.get('merged', 0)}",
    ]
    if rolling:
        lines.append(
            f"- 近 30 天滚动窗口：新开 {rolling.get('opened', 0)}，合入 {rolling.get('merged', 0)}，关闭 {rolling.get('closed', 0)}，开放 {rolling.get('open', 0)}"
        )
    sc = (m.get("shift_completion_rate") or {}).get("value")
    tc = (m.get("factory_test_count") or {}).get("value")
    if sc is not None:
        lines.append(f"- 班次正常完结率：{round(sc * 100, 1)}% | 工厂测试数：{tc}")
    if open_pending:
        lines.append("- 待你回复队列：" + ", ".join(f"#{e['short_id']}({e.get('repo') or e.get('branch_ref')})" for e in open_pending))
    else:
        lines.append("- 待你回复队列：无")
    return "\n".join(lines)


def status_snapshot():
    cfg = load_mail_config()
    folder = state_dir()
    thread = read_json(_thread_path(folder), {})
    pending = _read_pending(folder)
    active = [e for e in pending["items"].values() if e.get("status") == "pending"]
    return {
        "ok": True,
        "configured": bool(cfg),
        "config_path": str(config_path()),
        "address": cfg["address"] if cfg else None,
        "paused": is_paused(),
        "thread": thread if isinstance(thread, dict) else {},
        "pending_count": len(active),
        "pending": active,
    }


def cmd_mail(args):
    action = args.mail_action
    if action == "status":
        print(json.dumps(status_snapshot(), indent=2, ensure_ascii=False))
        return 0
    if action == "test":
        res = send_in_thread("[连通性测试] 能收到这封信就说明邮件通道是通的，不用处理。", tag="test")
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if action == "poll":
        res = poll_and_apply(dry_run=bool(getattr(args, "dry_run", False)))
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if action == "request-pr":
        res = request_pr(args.item, push_branch=not bool(getattr(args, "no_push", False)))
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if action == "request-reply":
        res = request_reply(args.item, args.quote, notes=args.notes or "", comment_id=args.comment_id, thread=args.thread)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if action == "request-merge":
        res = request_merge(args.branch, args.summary, suite_summary=args.suite or "")
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if action == "weekly-digest":
        print(format_weekly_digest())
        return 0
    raise CommandError(f"unknown mail action: {action}")


def register(sub):
    p = sub.add_parser("mail", help="mail what only the owner can do and apply the replies")
    ms = p.add_subparsers(dest="mail_action", required=True)
    ms.add_parser("status", help="show mailbus configuration, current weekly thread, and pending queue")
    ms.add_parser("test", help="send a connectivity test message into the current weekly thread")
    s = ms.add_parser("poll", help="poll the weekly threads and apply verified owner replies")
    s.add_argument("--dry-run", action="store_true", help="parse and route replies without executing or mailing anything")
    s = ms.add_parser("request-pr", help="push fork branch and request owner-typed PR prose in the weekly thread")
    s.add_argument("--item", required=True, help="path to item directory under runs/")
    s.add_argument("--no-push", action="store_true", help="skip pushing fork branch (use when already pushed)")
    s = ms.add_parser("request-reply", help="ask the owner to type a reply, on an email-hitl PR or in an issue thread")
    s.add_argument("--item", required=True)
    s.add_argument("--quote", help="maintainer comment excerpt; optional with --thread, which quotes the saved messages in full")
    s.add_argument("--thread", help="issue URL where the item already commented; the owner's text is posted there")
    s.add_argument("--notes", default="", help="factual code notes for the owner")
    s.add_argument("--comment-id", type=int, default=None, help="inline review thread root comment id")
    s = ms.add_parser("request-merge", help="request owner approval to merge a verified branch into main")
    s.add_argument("--branch", required=True)
    s.add_argument("--summary", required=True)
    s.add_argument("--suite", default="", help="test suite verification summary")
    ms.add_parser("weekly-digest", help="print a plain-text weekly Ops summary; it is not mailed")
    p.set_defaults(fn=cmd_mail)
