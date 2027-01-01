"""The owner's mail: what only the owner can do goes out in one mail every half day, and the answers come back.

A request waits in workspace/state/mail-pending.json until the next mail; one answer can hold the words for several of
them. No reports, receipts or notices go out. The mails of an ISO week form one RFC 5322 thread. Credentials live strictly
outside the repository at ~/.config/software-factory/mail.json (overridable via FACTORY_MAIL_CONFIG). When unconfigured,
every operation degrades cleanly without failing shifts.
"""
import contextlib
import datetime as dt
import email
from email.message import EmailMessage
from email.header import decode_header, make_header
from email.utils import formatdate, parseaddr
import fcntl
import hashlib
import imaplib
import json
import os
import pathlib
import re
import smtplib
import ssl

from factory.core import ledger, mailtext, privacy
from factory.core.metrics import PR_URL
from factory.util import CONFIG, GITHUB_URL, ROOT, CommandError, Item, git, iso, now, parse_iso, read_json, split_ref, write_json

DEFAULT_CONFIG_PATH = pathlib.Path(os.path.expanduser("~")) / ".config" / "software-factory" / "mail.json"
MAX_REFERENCES = 12
INCIDENTS = "incidents.json"  # in the state folder: what the watchdog in schedule/event-loop.py finds wrong with the factory
EVENT_LOOP_RUN = "event-loop.json"  # there too: when the event loop last came to the end of a run
ORIGIN_HEADER = "X-OSS-Factory-Origin"
ORIGIN_VALUE = "outbound"
# Folder label poll_and_apply passes to verify_sender for the account's own Sent mailbox, whatever Gmail calls it.
SENT_LABEL = "[Gmail]/Sent Mail"
RECEIVED_LABEL = "All Mail"
SENT_FALLBACK_MAILBOX = f'"{SENT_LABEL}"'
LIST_LINE_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$', re.I)

REPLY_TRIES = 8  # ticks of 15 minutes, about two hours of a GitHub outage
# One mail every half day (owner, 2026-12-24): 09:00 and 21:00 in Singapore, in hours of UTC.
MAIL_HOURS = (1, 13)
VERBATIM = "你写的字会原样发到 GitHub。"
MERGED_IS_OVER = "合并了就不用回了 (2026-12-24)"
COMMANDS = "APPROVE|SKIP|DROP"
LEADING_CMD_RE = re.compile(rf"\s*({COMMANDS})\b(?!-\w)", re.I)
# A line with nothing but a command and the requests it is for: "SKIP #P1 and #R2", "APPROVE W1".
COMMAND_LINE_RE = re.compile(rf"^[ \t]*({COMMANDS})[ \t:：]*((?:#?[PRW]\d+\b(?:[ \t,，、&]|and\b|和)*)+)[.。!！]*[ \t]*$", re.I | re.M)
# The number that begins the answer to one request, also as a list entry or in bold.
SECTION_RE = re.compile(rf"^[ \t]*(?:[-*•][ \t]+)?(?:\*\*)?(?:({COMMANDS})[ \t]+)?#([PRW]\d+)\b(?:\*\*)?[ \t:：,，]*", re.I | re.M)
# "SKIP P1, not needed": with a command the "#" may be missing.
BARE_NUMBER_RE = re.compile(rf"^([ \t]*(?:{COMMANDS})[ \t]+)([PRW]\d+)(?=[ \t]*(?:[,，.。:：]|$))", re.I | re.M)
GREETING_RE = re.compile(r"(?:(?:hi|hello|hey|dear|thanks|thank you|ok|okay|there|all|team|你好|您好|嗨|谢谢|好的?)[\s,，.。!！]*)+", re.I)
ATTRIBUTIONS = (
    re.compile(r"\s*On\s.*\d.*\swrote:\s*", re.I),
    re.compile(r"\s*在\s.*\d.*写道\s*[：:]\s*"),
    # Gmail zh-CN: "<owner@example.com> 于2026年12月18日周五 06:06写道："
    re.compile(r"(?=.*@)(?=.*\d{4}年\d{1,2}月\d{1,2}日)(?=.*\d{1,2}:\d{2}).*写道\s*[：:]\s*"),
    re.compile(r"\s*-{2,}\s*Original Message\s*-{2,}\s*", re.I),
)
MAIL_HEADER_RE = re.compile(r"\s*(?:\*\*)?(?:From|Sent|To|Cc|Date|Subject|发件人|发送时间|收件人|抄送|日期|主题)\s*[：:]\s*\S", re.I)
SIGNATURE_PATTERNS = (
    re.compile(r"^\s*--\s*$"),
    re.compile(r"^\s*Sent from my (?:iPhone|iPad|Android|Galaxy|Pixel|mobile)", re.I),
    re.compile(r"^\s*Get Outlook for ", re.I),
    re.compile(r"^\s*发自我的\s*(?:iPhone|iPad|手机)"),
)
SIGNATURE_TAIL = 5  # lines of a mail signature below its first one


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
    owner_set = sorted({a.strip().lower() for a in owners if isinstance(a, str) and a.strip()})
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


def _read_pending(folder):
    data = read_json(_pending_path(folder))
    data = data if isinstance(data, dict) else {}
    seq = data.get("seq") if isinstance(data.get("seq"), dict) else {}
    items = data.get("items") if isinstance(data.get("items"), dict) else {}
    return {"seq": {prefix: int(seq.get(prefix, 0)) for prefix in "PRWS"}, "items": items}


@contextlib.contextmanager
def _pending_changes():
    """The requests, saved again when the block ends."""
    with _state_lock() as folder:
        pending = _read_pending(folder)
        yield pending
        write_json(_pending_path(folder), pending)


def _add(pending, prefix, kind, title, text, when, **about):
    """Put a request into the next mail: P for the words of a PR, R for a reply, W for a merge, S for a step to take."""
    pending["seq"][prefix] += 1
    short_id = f"{prefix}{pending['seq'][prefix]}"
    pending["items"][short_id] = {"short_id": short_id, "kind": kind, "status": "pending", "title": title, "text": text.strip(),
                                  "created_at": iso(when), "queued_at": iso(when), **about}
    return {"ok": True, "configured": True, "queued": True, "short_id": short_id}


def open_incidents():
    """What the watchdog found wrong and is still wrong, by key; an unreadable file or entry counts as none."""
    try:
        found = json.loads((state_dir() / INCIDENTS).read_text(encoding="utf-8"))
        return {key: incident for key, incident in found.items() if parse_iso(incident["since"]) and incident["title"]}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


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
        msg["To"] = cfg["owner_addresses"][0]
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


def ask_owner(key, what, step, *, remind_hours=None, at=None, cfg=None):
    """Put one step that only the owner can take into the next mail. The same key is asked again only after remind_hours, or
    never without."""
    if not (cfg if cfg is not None else load_mail_config()):
        return {"ok": True, "configured": False, "queued": False}
    when = at or now()
    with _pending_changes() as pending:
        earlier = next((entry for entry in reversed(pending["items"].values()) if entry.get("key") == key and entry["status"] != "withdrawn"), None)
        if earlier and (earlier["status"] == "pending" or remind_hours is None
                        or when - parse_iso(earlier["created_at"]) < dt.timedelta(hours=remind_hours)):
            return {"ok": True, "configured": True, "queued": False, "already_asked": earlier["created_at"], "earlier": earlier["text"]}
        return _add(pending, "S", "step", what.strip(), f"要做的事：{step.strip()}", when, key=key)


def withdraw_steps(prefixes, keep):
    """Take back the steps under these key prefixes that were not mailed yet and are no longer needed."""
    def needless(entry):
        return entry.get("kind") == "step" and entry["status"] == "pending" and str(entry.get("key")).startswith(prefixes) and entry["key"] not in keep

    if not any(needless(entry) for entry in _read_pending(state_dir())["items"].values()):
        return
    with _pending_changes() as pending:
        for entry in pending["items"].values():
            if needless(entry):
                entry.update(status="withdrawn", resolved_at=iso())


def _mail_time(at):
    """The latest of the daily mail times that has passed."""
    today = at.astimezone(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    times = [(today - dt.timedelta(days=back)).replace(hour=hour) for back in (0, 1) for hour in MAIL_HOURS]
    return max(moment for moment in times if moment <= at)


def _is_over(pr):
    from factory.oss import thread_reply

    return thread_reply.live_pr(*split_ref(pr))["state"] != "OPEN"


def prs_over(text):
    """Whether the text names PRs and none of them is open any more."""
    links = sorted(set(PR_URL.findall(text)))
    return bool(links) and all(_is_over(link) for link in links)


def _taken(item):
    """Why this PR that is not open yet needs no words any more, or "": its item was set aside, or somebody else has the issue.
    On 2026-12-25 the owner typed a description for knip #2707, for which another PR had been open since the evening before."""
    from factory.oss import plan, qualify

    meta = item.meta
    if meta.get("status") in plan.PARKED | ledger.DONE | {"dropped"}:
        return f"the item is {meta['status']}"
    found = qualify.run(meta["repo"], meta.get("issue"), meta.get("keywords", []), meta.get("target", "issue"), meta.get("other_work"))
    return "; ".join(found.get("skip", [])) if found["verdict"] != "ok" else ""


def _pr_over(entry):
    """Whether the PR this request is about is no longer open. A question about it is over then; what a person wrote there is not."""
    if entry.get("kind") == "step":
        return prs_over(entry.get("text") or "")
    if entry.get("kind") != "hitl_reply" or entry.get("thread") or not entry.get("pr_url"):
        return False
    url = entry["pr_url"].lower()
    return any(str(row.get("url")).lower() == url and row.get("status") in ledger.DONE for row in ledger.load()) or _is_over(url)


def _message_settled(entry):
    """Whether what this request wants answered is settled in the store of people's messages. Taking back the request alone settles
    nothing: the message stayed owed, and nobody saw it any more (2026-12-27)."""
    from factory.oss import messages

    where = str(entry.get("thread") or entry.get("pr_url") or "").lower()
    at = entry.get("updated_at") or entry.get("created_at")
    if entry.get("kind") != "hitl_reply" or not where or not at:
        return False
    until = parse_iso(at)
    asked = [message for message in messages.load()["messages"].values() if message["thread"].lower() == where and parse_iso(message["at"]) <= until]
    return bool(asked) and all(message.get("settled") for message in asked)


def _merged_at(url, look=False):
    """When this PR was merged, or None. The ledger hears of it some minutes late; `look` asks GitHub then."""
    from factory.oss import thread_reply

    row = next((row for row in ledger.load() if str(row.get("url")).lower() == url.lower()), {})
    at = row.get("merged_at") or (thread_reply.live_pr(*split_ref(url)).get("mergedAt") if look else None)
    return parse_iso(at) if at else None


def _end_with_merge(entry, look=False):
    """Settle what waited on a PR for the owner's own words when it was merged, and say whether the request is over with that.
    The owner on 2026-12-24: 『合并了就不用回了』. What an item of ours takes care of stays owed, and what somebody wrote after the
    merge keeps the request. The messages are settled first: a request that is gone must not hide one that is owed."""
    from factory.oss import messages

    if entry.get("kind") != "hitl_reply" or entry.get("thread") or not entry.get("pr_url"):
        return False
    merged, until = _merged_at(entry["pr_url"], look), parse_iso(entry.get("updated_at") or entry["created_at"])
    if not merged:
        return False
    messages.owner_skipped(entry["pr_url"], min(until, merged), MERGED_IS_OVER, spare=messages.handed)
    return until <= merged or _message_settled(entry)


def _needless(entry):
    """Why the owner has nothing to do about this request any more, or ""."""
    if entry["kind"] == "hitl_pr":
        return _taken(Item(entry["item_dir"]))
    if entry["kind"] == "hitl_reply":
        if _message_settled(entry):
            return "the message is settled"
        return "the PR is merged" if _pr_over(entry) and _end_with_merge(entry, look=True) else ""
    return "the PR is no longer open" if _pr_over(entry) else ""


TITLES = {"hitl_pr": "请写 PR 描述", "hitl_reply": "请回复维护者", "weekly_merge": "请批准合入分支"}


def _title(entry):
    """Requests from before 2026-12-24 were mailed one by one and carry neither title nor text."""
    return entry.get("title") or f"{TITLES.get(entry['kind'], entry['kind'])}：{entry.get('repo') or entry.get('branch_ref') or ''}"


def _text(entry):
    return entry.get("text") or entry.get("thread") or entry.get("pr_url") or entry.get("diff_url") or ""


def _digest(new, old):
    """The text of one mail about everything new; what earlier mails asked and nobody answered is one line at the end. Only
    a request that is alone in its mail can be answered without its number."""
    answers = [entry for entry in new if entry["kind"] != "step"]
    lines = [f"有 {len(new)} 件事要你处理。" + (VERBATIM if any(entry["kind"].startswith("hitl_") for entry in answers) else "")]
    if not answers:
        lines.append("办完就行，不用回信。")
    elif len(new) + len(old) == 1:
        lines.append("直接回复这封信就行，不用写编号；不想回就写 SKIP。")
    else:
        lines.append("回这一封就行：每件事另起一行，以编号开头写；不想回的写 SKIP 加编号；全都不想回就只写 SKIP。")
    for entry in new:
        lines += ["", "", ("" if entry["kind"] == "step" else f"#{entry['short_id']} ") + _title(entry)]
        lines += [f"上次没有办成：{entry['note']}"] if entry.get("note") else []
        lines += [_text(entry)]
    if old:
        lines += ["", "", "之前的信里还等你回的，也可以在这封里以编号开头写：" + "；".join(f"#{entry['short_id']} {_title(entry)}" for entry in old)]
    return "\n".join(lines)


def _waiting(entries):
    """(what goes into the next mail, what earlier mails asked and nobody answered)"""
    entries = [entry for entry in entries.values() if entry.get("status") == "pending" and not entry.get("answered_at")]
    return [entry for entry in entries if entry.get("queued_at")], [entry for entry in entries if not entry.get("queued_at")]


def _causes_mail(entry):
    try:
        # What still waits on a merged PR was written after the merge.
        return entry["kind"] != "hitl_reply" or not _pr_over(entry) or bool(_merged_at(entry["pr_url"], look=True))
    except (SystemExit, Exception):
        return True  # unreadable now: better asked for nothing than not asked


def send_digest(*, at=None, smtp_send=None, cfg=None, dry_run=False):
    """Mail everything that waits for the owner as one mail, at the first chance after a daily mail time. What came up after
    that time waits for the next one, unless a mail goes out anyway. So does a reply on a PR that was closed without a merge: it
    causes no mail of its own. dry_run returns the text of the next mail."""
    cfg = cfg if cfg is not None else load_mail_config()
    if not cfg:
        return {"ok": True, "configured": False, "sent": False}
    when = at or now()
    new, old = _waiting(_read_pending(state_dir())["items"])
    due = any(parse_iso(entry["queued_at"]) <= _mail_time(when) for entry in new)
    if dry_run or not due:
        text = {"text": _digest(new, old)} if dry_run and new else {}
        return {"ok": True, "configured": True, "sent": False, "due": due, "waiting": [entry["short_id"] for entry in new], **text}
    for entry in [*new, *old]:
        try:
            needless = _needless(entry)
        except (SystemExit, Exception):
            needless = ""  # unreadable now: better asked for nothing than not asked
        if needless:
            with _pending_changes() as pending:
                pending["items"][entry["short_id"]].update(status="withdrawn", resolved_at=iso(when), resolution=needless)
    new, _ = _waiting(_read_pending(state_dir())["items"])
    if not any(_causes_mail(entry) for entry in new if parse_iso(entry["queued_at"]) <= _mail_time(when)):
        return {"ok": True, "configured": True, "sent": False, "waiting": [entry["short_id"] for entry in new]}
    # Taken off the queue before the mail goes out, so that a comment that comes in meanwhile starts a request of its own.
    with _pending_changes() as pending:
        new, old = _waiting(pending["items"])
        if not new:
            return {"ok": True, "configured": True, "sent": False, "waiting": []}
        text, taken = _digest(new, old), {entry["short_id"]: entry.pop("queued_at") for entry in new}
    try:
        sent = send_in_thread(text, tag="digest", at=when, smtp_send=smtp_send, cfg=cfg)
    except BaseException:
        with _pending_changes() as pending:
            for short_id, queued_at in taken.items():
                pending["items"][short_id].setdefault("queued_at", queued_at)
        raise
    with _pending_changes() as pending:
        for short_id in taken:
            entry = pending["items"][short_id]
            entry["message_ids"] = [*(entry.get("message_ids") or []), sent["message_id"]]
            if entry["kind"] == "step":
                entry["status"] = "asked"
            elif len(new) + len(old) == 1:
                entry["message_id"] = sent["message_id"]
    return {**sent, "asked": list(taken)}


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
        diff_stat = git(item.clone, "diff", "--shortstat", item.merge_base(), item.head_sha(), check=False).strip()
    except Exception:
        pass
    return title, " ".join(summary_lines)[:260], diff_stat


def _unused_words(words):
    """What the owner wrote before the code changed again, so that it need not be typed a second time."""
    return f"\n代码后来又改过，你上次写的没有用上。还合适就原样再发一次：\n{words.strip()}"


def request_pr(item_dir, *, push_branch=True, at=None, cfg=None, pusher=None):
    """Push the branch to the fork and ask the owner, in the next mail, to type the PR description (#P)."""
    cfg = cfg if cfg is not None else load_mail_config()
    if not cfg:
        return {"ok": True, "configured": False, "queued": False}
    item = Item(item_dir)
    repo = item.meta["repo"]
    branch = item.meta["branch"]
    base = item.meta.get("base") or "main"
    head = item.head_sha()
    target = _item_target_str(item.dir)

    existing = has_pending_for(target, head, kind="hitl_pr")
    if existing:
        return {"ok": True, "configured": True, "queued": False, "already_pending": existing}
    try:
        taken = _taken(item)
    except (SystemExit, CommandError):
        taken = ""  # unreadable now: the mail looks again before it goes out
    if taken:
        return {"ok": False, "reason": f"the owner is not asked, the issue is no longer free: {taken}. Drop or park the item"}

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
    changed = "改动：" + ", ".join(part for part in (stat, diff_url) if part)
    text = "\n".join(line for line in (title, brief, changed) if line)
    prose = item.file("owner-prose.md")
    with _pending_changes() as pending:
        unused = next((entry["unused"] for entry in reversed(pending["items"].values()) if entry.get("item_target") == target and entry.get("unused")), None)
        if prose.is_file():
            text += _unused_words(prose.read_text(encoding="utf-8"))
        elif unused:
            text += _unused_words(unused)
        added = _add(pending, "P", "hitl_pr", f"请写 PR 描述：{repo}", text, at or now(), item_target=target, item_dir=str(item.dir), repo=repo,
                     branch=branch, expected_head_sha=head, diff_url=diff_url)
    return {"diff_url": diff_url, **added}


def thread_messages(url):
    """What people said to us in this thread, oldest first: [(login, when, body)], from the message store and from the events
    that were saved before it (2026-12-27)."""
    from factory.oss import messages

    said = {f"{url}#{name}": (message["who"], parse_iso(message["at"]), message["body"])
            for name, message in messages.load()["messages"].items() if message["thread"].lower() == url.lower()}
    for line in ledger.event_lines(ledger.events_path()):
        if ('"proposal-' not in line and '"issue-confirmed"' not in line) or url.lower() not in line.lower():
            continue
        event = json.loads(line)
        found = event.get("detail") or {}
        if str(event.get("url")).lower() == url.lower() and event.get("kind") in {"proposal-maintainer-reply", "proposal-community-reply", "issue-confirmed"}:
            said[event["key"]] = (found.get("author_login") or "[deleted]", parse_iso(found.get("created_at") or event["at"]), found.get("body") or "")
    return sorted(set(said.values()), key=lambda entry: entry[1])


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
    with _pending_changes() as pending:
        if short_id in pending["items"]:
            pending["items"][short_id]["reply_sha256"] = text_sha256(body)
    return path


def asked_owner(url, since, status=None):
    """The #R of a request for the owner's words in this thread or PR that was sent after `since`, whatever came of it: a
    request the owner skipped is an answer too, and a pending one must not be sent twice. Only one that was taken back does not
    count, nor an answer to code that had changed meanwhile: it was not used, so the owner is asked again. In a discussion it is
    a step (#S). With `status` only a request that ended that way counts."""
    for short_id, entry in _read_pending(state_dir())["items"].items():
        ended = entry.get("status")
        if not (entry.get("kind") == "hitl_reply" or entry.get("thread")) or ended in {"stale_sha", "withdrawn"} or status not in {None, ended}:
            continue
        where = str(entry.get("thread") or entry.get("pr_url")).lower()
        if where == url.lower() and parse_iso(entry.get("updated_at") or entry["created_at"]) >= since:
            return short_id
    return None


def _quotes_text(pr_url, quotes):
    lines = [pr_url]
    for number, said in enumerate(quotes, 1):
        lines += ["", (f"{number}. " if len(quotes) > 1 else "") + f"维护者：{said['quote']}"]
        lines += [f"已做：{said['notes']}"] if said["notes"] else []
    return "\n".join(lines)


def request_reply(item_dir, maintainer_quote=None, *, notes="", comment_id=None, thread=None, at=None, cfg=None):
    """Ask the owner, in the next mail, for a reply in their own words (#R): on an email-hitl PR, or, with thread, in an issue
    thread where people want to hear from a person. All comments on one PR that come up before that mail are one request with
    one answer. A thread request quotes in full what they said after our last comment there."""
    if not (cfg if cfg is not None else load_mail_config()):
        return {"ok": True, "configured": False, "queued": False}
    item = Item(item_dir)
    repo = item.meta["repo"]
    when = at or now()
    if thread:
        return _request_thread_reply(item, thread, maintainer_quote, notes, when)
    pr_url = item.meta.get("pr_url")
    if not maintainer_quote or not pr_url:
        return {"ok": False, "queued": False, "reason": "a PR reply request needs --quote and an item with a PR"}
    said = {"quote": " ".join(str(maintainer_quote).split())[:600], "notes": " ".join(str(notes or "").split())[:400], "comment_id": comment_id}
    head, target = item.head_sha(), _item_target_str(item.dir)
    with _pending_changes() as pending:
        for short_id, entry in pending["items"].items():
            if entry.get("pr_url") == pr_url and said["quote"] in [other["quote"] for other in entry.get("quotes") or []] and not entry.get("queued_at"):
                return {"ok": True, "configured": True, "queued": False, "already_asked": short_id}
        entry = next((entry for entry in pending["items"].values() if entry.get("status") == "pending" and entry.get("kind") == "hitl_reply"
                      and entry.get("pr_url") == pr_url and entry.get("quotes") and entry.get("queued_at")), None)
        if not entry:
            return _add(pending, "R", "hitl_reply", f"请回复维护者：{repo}", _quotes_text(pr_url, [said]), when,
                        item_target=target, item_dir=str(item.dir), repo=repo, pr_url=pr_url, comment_id=comment_id, expected_head_sha=head, quotes=[said])
        if said["quote"] not in [other["quote"] for other in entry["quotes"]]:
            entry["quotes"].append(said)
        # One answer to several comments goes into the conversation of the PR.
        entry.update(text=_quotes_text(pr_url, entry["quotes"]), comment_id=comment_id if len(entry["quotes"]) == 1 else None,
                     expected_head_sha=head, updated_at=iso(when))
        return {"ok": True, "configured": True, "queued": True, "short_id": entry["short_id"], "comments": len(entry["quotes"])}


def _request_thread_reply(item, thread, quote, notes, when):
    from factory.oss import thread_reply

    if match := GITHUB_URL.match(thread):  # the browser's address may end in #issuecomment-5 or a slash
        thread = f"https://github.com/{match[1]}/{'discussions' if '/discussions/' in thread else 'issues'}/{match[2]}"
    where = thread_reply.spoken_in(item, thread)
    if not where:
        return {"ok": False, "queued": False, "reason": f"{thread} carries no comment of this item"}
    repo, number = where
    ours = [parse_iso(c["at"]) for c in item.meta.get("issue_comments") or [] if c.get("at") and str(c.get("url")).startswith(thread + "#")]
    said = [entry for entry in thread_messages(thread) if not ours or entry[1] > max(ours)]
    if not said and not quote:
        return {"ok": False, "queued": False, "reason": f"nobody has written in {thread} since our last comment; pass --quote for what the owner should answer"}
    # Without a saved message, a request that still waits or that quotes the same words tells that it was asked already.
    earlier = asked_owner(thread, said[-1][1]) if said else next(
        (sid for sid, entry in _read_pending(state_dir())["items"].items()
         if str(entry.get("thread")).lower() == thread.lower()
         and (entry.get("status") in {"pending", "asked"} or str(quote).strip() in entry.get("text", ""))), None)
    if earlier:
        return {"ok": True, "configured": True, "queued": False, "already_asked": earlier}
    lines = [thread, "对方希望由真人回复，工厂不会在这里发任何自动写的内容。", "", "对方原话："]
    lines += [f"{login}（{moment.astimezone(dt.timezone.utc):%Y-%m-%d %H:%M} UTC）：\n{body.strip()}\n" for login, moment, body in said] or [str(quote).strip(), ""]
    if notes:
        lines += [f"事实参考：{' '.join(str(notes).split())[:600]}"]
    discussion = "/discussions/" in thread
    if discussion:
        lines.append("要做的事：这是 GitHub 讨论区，工厂不能代发。想回的话，请直接在网页上回复。")
    text = "\n".join(lines).strip()
    with _pending_changes() as pending:
        earlier = [entry for entry in pending["items"].values() if entry.get("status") == "pending" and str(entry.get("thread")).lower() == thread.lower()]
        for entry in earlier:
            if entry.get("queued_at"):  # not mailed yet: the one request quotes all they said
                entry.update(text=text, updated_at=iso(when))
                return {"ok": True, "configured": True, "queued": True, "short_id": entry["short_id"]}
        added = _add(pending, "S" if discussion else "R", "step" if discussion else "hitl_reply", f"请你亲自回复：{repo}#{number}", text, when,
                     thread=thread, item_target=_item_target_str(item.dir), item_dir=str(item.dir), repo=repo)
        for entry in earlier:  # the new request quotes its messages too; an answer to the earlier mail still counts
            entry.update(status="superseded", superseded_by=added["short_id"], resolved_at=iso(when))
        return added


def _reply_failed(error):
    """A refusal of the text needs the owner; anything else, such as a GitHub outage, is tried again by the next ticks."""
    reason = str(error) or type(error).__name__
    if isinstance(error, SystemExit):
        return {"ok": False, "status": "reply_failed", "reason": reason, "ask_again": f"这段话没有发出去，原因是 {reason[:240]}。请改好再回一次。"}
    return {"ok": False, "status": "reply_failed", "reason": reason, "retry": True}


def _post_thread_reply(entry, body):
    """The owner's words go into the issue thread. A finished item is watched again, so the next answer reaches the owner."""
    from factory.oss import plan, thread_reply

    item, short_id = Item(entry["item_dir"]), entry["short_id"]
    name = _save_owner_reply(item, short_id, body).name
    try:
        url = thread_reply.on_issue(item, name, body.strip(), entry["thread"])
    except (SystemExit, Exception) as error:
        return _reply_failed(error)
    if item.meta.get("status") in plan.INACTIVE - plan.PARKED - {"merged"}:
        # The conversation is watched again, but the question itself stays ended and takes no place in the proposal window.
        ended = item.meta.get("dropped_at") or item.meta.get("closed_at") or item.meta.get("updated_at") or iso()
        item.meta.update(status="parked", parked_reason=f"the owner is talking with the maintainer on {entry['thread']} (#{short_id})",
                         question_ended_at=ended, updated_at=iso())
        item.save()
    return {"ok": True, "status": "replied", "url": url}


def _merge_text(summary, suite, head):
    return f"{summary.strip()}\n" + (f"测试：{suite.strip()}\n" if suite else "") + f"绑定 Commit：{head[:12]}\n同意就写 APPROVE 加编号，下一次发布时合入主干；不要就写 SKIP 加编号。"


def request_merge(branch, summary, *, expected_head_sha=None, suite_summary="", at=None, cfg=None, repo_root=None):
    """Ask the owner, in the next mail, to approve a verified self-improvement or own-repo branch (#W)."""
    if not (cfg if cfg is not None else load_mail_config()):
        return {"ok": True, "configured": False, "queued": False}
    root = pathlib.Path(repo_root or ROOT)
    head = expected_head_sha or git(root, "rev-parse", "--verify", f"{branch}^{{commit}}")
    with _pending_changes() as pending:
        for entry in pending["items"].values():
            if (entry.get("status") == "pending" and entry.get("kind") == "weekly_merge"
                    and entry.get("branch_ref") == branch and entry.get("expected_head_sha") == head):
                return {"ok": True, "configured": True, "queued": False, "already_pending": entry["short_id"]}
        earlier = [entry for entry in pending["items"].values()
                   if entry.get("status") == "pending" and entry.get("kind") == "weekly_merge" and entry.get("branch_ref") == branch]
        when = at or now()
        added = _add(pending, "W", "weekly_merge", f"请批准合入分支：{branch}", _merge_text(summary, suite_summary, head), when,
                     branch_ref=branch, repo_root=str(root), expected_head_sha=head, summary=summary)
        for entry in earlier:
            entry.update(status="superseded", superseded_by=added["short_id"], resolved_at=iso(when))
        return added


def _attribution(lines, at, count):
    """Whether these lines together say who wrote the quoted mail, and no line before the attribution is among them."""
    def says(first):
        return any(pattern.fullmatch(" ".join(lines[first:at + count])) for pattern in ATTRIBUTIONS)

    return says(at) and not any(says(first) for first in range(at + 1, at + count))


def _quoted_mail_begins(lines, at):
    """Whether the mail that is answered begins on this line. A ">" or "From:" among the owner's own words is not one: a
    quote runs to the end of the mail, a header has several lines. An attribution may be wrapped over three lines."""
    if any(_attribution(lines, at, count) for count in (1, 2, 3)):
        return True
    if MAIL_HEADER_RE.match(lines[at]):
        return sum(bool(MAIL_HEADER_RE.match(line)) for line in lines[at:at + 6]) > 1
    return lines[at].lstrip().startswith(">") and all(not line.strip() or line.lstrip().startswith(">") for line in lines[at:])


def _between_quotes(text):
    """What the owner typed between the quotes of the answered mail, without the "On … wrote:" line above them."""
    lines = text.splitlines()
    for at in range(len(lines)):
        for count in (1, 2, 3):
            if _attribution(lines, at, count):
                return "\n".join(lines[:at] + lines[at + count:]).strip()
    return text.strip()


def _outside_code(lines):
    """The numbers of the lines that stand in no ``` block."""
    outside, fences = [], 0
    for at, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            fences += 1
        elif fences % 2 == 0:
            outside.append(at)
    return outside


def strip_quoted_reply(text):
    """Only what the owner typed above the mail that is answered, without a mail signature."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    return drop_mail_signature("\n".join(lines[:next((at for at in _outside_code(lines) if _quoted_mail_begins(lines, at)), len(lines))]))


def drop_mail_signature(text):
    """The text without the signature a mail program adds below it, and without a closing name."""
    lines = text.strip().splitlines()
    for at in _outside_code(lines):
        below = sum(bool(line.strip()) for line in lines[at + 1:])
        if below <= SIGNATURE_TAIL and any(pattern.match(lines[at]) for pattern in SIGNATURE_PATTERNS):
            lines = lines[:at]
            break
    return drop_signature("\n".join(lines).strip())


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
    return any(re.match(rf"\s*(?:dmarc=pass\b.*\bheader\.from={own}|dkim=pass\b.*\bheader\.(?:i=[\w.+-]*@|d=){own})", clause, re.S)
               for clause in top.split(";"))


def verify_sender(msg, cfg, folder_name="INBOX"):
    """Accept only verified replies from owner_addresses, rejecting factory echoes and spoofed From headers."""
    if (msg.get(ORIGIN_HEADER) or "").strip().lower() == ORIGIN_VALUE:
        return False, "outbound-echo"
    mid = (msg.get("Message-ID") or "").strip()
    if mid.startswith("<oss-factory-"):
        return False, "outbound-message-id"
    if (msg.get("Auto-Submitted") or "no").strip().lower() != "no":
        return False, "automatic-reply"
    _, sender_addr = parseaddr(msg.get("From") or "")
    sender_addr = sender_addr.strip().lower()
    if not sender_addr or sender_addr not in set(cfg["owner_addresses"]):
        return False, f"untrusted-sender:{sender_addr or 'empty'}"
    if "sent" in str(folder_name or "").lower():
        return True, "sent-folder"
    if _vouched_for(msg, sender_addr.rpartition("@")[2]):
        return True, "auth-results-pass"
    return False, "sender-not-authenticated"


CHINESE = re.compile(r"[\u4e00-\u9fff]")


def _aside(text):
    """The first Chinese sentence of an answer that is otherwise in another language, or None. Code may hold Chinese."""
    prose = re.sub(r"```.*?```|`[^`]*`", "", text, flags=re.S)
    sentences = [part.strip() for part in re.split(r"\n|(?<=[.!?])\s+|(?<=[。！？])", prose) if re.search(r"\w", part)]
    chinese = [sentence for sentence in sentences if CHINESE.search(sentence)]
    return chinese[0] if chinese and len(chinese) < len(sentences) else None


def _read_reply(text, entry, named):
    """(verb, body) of what the owner wrote for this request; `named` when its number stands before the text. Where we asked
    for the owner's own words, a command stands alone on its line or before a comma ("SKIP, not needed"). A longer text that
    begins with such a word is the answer ("Skip the workaround and fix the cause"); a short one, one in capitals or one in
    Chinese could be either ("Drop the flag."), so nothing is posted or parked and the owner is asked (UNCLEAR). The number
    in front settles it. A Chinese sentence among English ones is asked about with the number too: the last line of the answer
    to #P13 was meant for the factory and went out with the description of knip #2748 (2026-12-27)."""
    verb, words = _command_or_words(text, entry["kind"] in {"hitl_pr", "hitl_reply"}, named)
    return "UNCLEAR" if verb == "PROSE" and _aside(words) else verb, words


def _command_or_words(text, words_wanted, named):
    match = LEADING_CMD_RE.match(text)
    if not match:
        # The words go out to an English thread: a Chinese line ("跳过这个") is rather meant for the factory.
        chinese = CHINESE.search(re.sub(r"`[^`]*`", "", text))
        return "UNCLEAR" if words_wanted and chinese and not named else "PROSE", text
    verb, rest = match[1].upper(), text[match.end():].strip()
    loud = match[1].isupper()
    alone = not text[match.end():].split("\n", 1)[0].strip(" .!。！")
    ends_there = re.match(r"[,，.。;；!！]" + (r"|[:：—–]|-\s" if loud else ""), rest)
    if not words_wanted or alone or ends_there or named and loud:
        return verb, rest
    if named:
        return "PROSE", text
    return "UNCLEAR" if loud or len(rest.split()) <= 3 else "PROSE", text


def _newest(entries, entry):
    """The request that replaced this one in the end; the entry itself when none did."""
    while entry.get("status") == "superseded" and entry.get("superseded_by") in entries:
        entry = entries[entry["superseded_by"]]
    return entry


def _answerable(entries):
    """The requests an answer can belong to: the open ones, and an earlier one that a newer one replaced, while that waits."""
    return {short_id: entry for short_id, entry in entries.items() if entry["kind"] != "step" and _newest(entries, entry).get("status") == "pending"}


def asked_in(entries, message_id):
    """The numbers of the requests in this mail of ours that wait for an answer, less those answered already unless all are."""
    asked = [short_id for short_id, entry in _answerable(entries).items()
             if message_id and message_id in {entry.get("message_id"), *(entry.get("message_ids") or [])}]
    return sorted([short_id for short_id in asked if not entries[short_id].get("answered_at")] or asked)


def answers_in(text):
    """(what stands before the first number, {number: (command or "", words)}) of an answer. Only a number that begins a
    line begins an answer; one inside a sentence is part of it."""
    text = COMMAND_LINE_RE.sub(lambda line: "\n".join(f"{line[1]} #{short_id}" for short_id in re.findall(r"[PRW]\d+", line[2], re.I)), text)
    text = BARE_NUMBER_RE.sub(r"\1#\2", text)
    heads = list(SECTION_RE.finditer(text))
    ends = [head.start() for head in heads[1:]] + [len(text)]
    parts = {}
    for head, end in zip(heads, ends):
        short_id, command, words = head[2].upper(), (head[1] or "").upper(), text[head.end():end].strip()
        if short_id in parts:  # named twice: its words belong together
            before = parts[short_id]
            command, words = command if command == before[0] else "UNCLEAR", f"{before[1]}\n\n{words}".strip()
        parts[short_id] = command, words
    return (text[:heads[0].start()] if heads else text).strip(), parts


def route(text, reply_id, entries):
    """What an answer to this mail of ours is for: ([(request, verb, words)], [numbers to ask for again]).

    Text without a number belongs to a request only when that was alone in the mail that is answered. Nothing is guessed:
    what could be for one of several goes nowhere, and the owner is asked again."""
    open_requests, asked = _answerable(entries), asked_in(entries, reply_id)
    lead, parts = answers_in(text)
    if parts:
        answers = [(open_requests[short_id], *((command, words) if command else _read_reply(words, open_requests[short_id], True)))
                   for short_id, (command, words) in parts.items() if short_id in open_requests]
        return answers, [] if not lead or GREETING_RE.fullmatch(lead) else [short_id for short_id in asked if short_id not in parts]
    alone = [open_requests[short_id] for short_id in asked if open_requests[short_id].get("message_id") == reply_id]
    if alone:
        return [(alone[0], *_read_reply(lead, alone[0], False))], []
    if re.fullmatch(r"(?:SKIP|DROP)\s*[.!。！]?", lead, re.I):
        return [(open_requests[short_id], "SKIP", "") for short_id in asked], []
    if not reply_id:
        asked = sorted(short_id for short_id, entry in open_requests.items() if entry["status"] == "pending")
    return [], asked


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
                raise CommandError(f"the mailbox {label} cannot be opened")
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


def ship_owner_prose(item, runner=None):
    """Publish an item whose owner-typed prose just arrived, through the ship procedure every shift uses.

    ship records the standing approval and runs the release gate, which accepts the owner's prose for this head; a
    bare submit lacks the approval and so always failed (#P1, #P2, 2026-12-20/21). A refused item keeps its prose bound
    to the head and its request pending, so a later contribution shift ships it, or a new reply replaces the prose."""
    from factory.oss import plan
    held = plan.no_room(item.meta, plan.repo_rows(item.meta["repo"]))
    if held:
        return {"ok": False, "status": "submit_failed", "step": "window", "reason": held}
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
        return {"ok": True, "status": "submitted", "url": url, "warnings": result.get("warnings") or []}
    stopped = next((step for step in result.get("steps", []) if not step.get("ok")), None)
    step = stopped["name"] if stopped else "ship"
    detail = (stopped or {}).get("detail") or "ship finished without opening a PR"
    if "PR body scan failed" in detail:
        # The text itself cannot go out: without it the item waits for the owner again. The finding is not echoed by mail.
        for name in ("owner-prose.md", "owner-prose.json"):
            item.file(name).unlink(missing_ok=True)
        return {"ok": False, "status": "prose_refused", "step": step, "reason": "PR body scan failed",
                "ask_again": "这段说明里有不能公开的内容（名字、邮箱、公司或内部链接一类），没有发出。请重写一版。"}
    return {"ok": False, "status": "submit_failed", "step": step, "reason": detail}


def _seq(short_id):
    digits = re.sub(r"\D", "", short_id or "")
    return int(digits) if digits else 0


def reconcile_submitted(*, at=None, dry_run=False):
    """Settle #P requests whose outcome a shift decided, and #R requests whose message is settled or whose PR is merged.

    A request refused in the mail path stays pending while its prose waits for the next shift. Without this it stayed
    pending after the PR opened (#P1), and requests for parked, removed or re-built items never closed, which made
    later unnumbered replies ambiguous."""
    from factory.oss.ship import STOPPED

    when = at or now()
    submitted, closed = {}, []
    waiting = [e for e in _read_pending(state_dir())["items"].values() if e.get("status") == "pending" and not dry_run]
    merged = [e for e in waiting if _end_with_merge(e)]
    with _state_lock() as folder:
        pending = _read_pending(folder)
        for sid, e in pending["items"].items():
            if e.get("status") == "pending" and _message_settled(e):
                closed.append((sid, "withdrawn", "the message is settled"))
            elif e in merged:  # unless it took up another message meanwhile
                closed.append((sid, "withdrawn", "the PR is merged"))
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
                closed.append((sid, "superseded", newer))
        if (closed or submitted) and not dry_run:
            for sid, status, why in closed:
                pending["items"][sid].update({"status": status, "resolved_at": iso(when), "resolved_by": "reconcile",
                                              "superseded_by" if status == "superseded" else "resolution": why})
            for url, sids in submitted.items():
                for sid in sids:
                    pending["items"][sid].update(status="submitted", resolved_at=iso(when), resolved_by="shift", url=url)
            write_json(_pending_path(folder), pending)
    return {"submitted": [{"short_ids": sids, "url": url} for url, sids in submitted.items()],
            "closed": [{"short_id": s, "status": st, "why": w} for s, st, w in closed]}


NO_WORDS = "回信里没有读到你写的字，或者分不清哪些是你写的、哪些是引用的旧邮件，所以什么都没发。请写在回信的最上面。"


def _hold_prose(item, head):
    """A later answer that is held back may correct the description that came before for the same code, so that one does not go out
    meanwhile. Returns whether there was one; it stays with the item as owner-prose-held.md."""
    prose = item.file("owner-prose.md")
    about = read_json(item.file("owner-prose.json"), None) or {}
    if item.meta.get("pr_url") or not prose.exists() or about.get("head_sha") != head:
        return False
    prose.replace(item.file("owner-prose-held.md"))
    item.file("owner-prose.json").unlink(missing_ok=True)
    item.meta["words_held"] = True
    item.save()
    return True


def _default_apply_action(entry, verb, body, message_id):
    """Execute one whitelisted state-machine action for a verified owner reply. An outcome with ask_again needs the owner once more."""
    from factory.oss import messages

    kind = entry["kind"]
    short_id = entry["short_id"]
    if kind in {"hitl_pr", "hitl_reply"} and not (pathlib.Path(entry.get("item_dir") or "/nonexistent") / "item.json").is_file():
        # Item() raises SystemExit for a missing item, which would be tried again on every tick.
        return {"ok": False, "status": "item_missing"}

    if verb == "UNCLEAR":
        aside = _aside(body)
        if aside:
            question = (f"正文里夹着一句中文「{aside[:80]}」，像是写给工厂的，所以整封都没有发出去。请只回要公开的正文；"
                        "这句如果真要公开，就放进反引号里。")
        else:
            question = f"分不清「{body[:80]}」是命令还是要发出去的正文，所以什么都没做。要跳过就只写 SKIP #{short_id}；要原样发出去，就在前面写上 #{short_id}。"
        if kind == "hitl_pr" and _hold_prose(Item(entry["item_dir"]), entry["expected_head_sha"]):
            question += "你上一版正文也先不发，等你这次的回复。"
        return {"ok": False, "status": "unclear", "ask_again": question}
    if verb in {"SKIP", "DROP"}:
        item = Item(entry["item_dir"]) if kind == "hitl_pr" else None
        if item and not item.meta.get("pr_url"):  # without words the PR is not opened; one that is out stays as it is
            item.meta.update(status="parked", parked_reason=f"owner skipped via email (#{short_id})", updated_at=iso())
            item.save()
        if kind == "hitl_reply" and (entry.get("thread") or entry.get("pr_url")):
            messages.owner_skipped(entry.get("thread") or entry["pr_url"], parse_iso(entry.get("updated_at") or entry["created_at"]))
        return {"ok": True, "status": "skipped"}
    if kind in {"hitl_pr", "hitl_reply"} and not body.strip():
        return {"ok": False, "status": "empty", "ask_again": NO_WORDS}

    if kind == "hitl_pr":
        item = Item(entry["item_dir"])
        if item.meta.get("pr_url"):
            return {"ok": True, "status": "already_submitted", "url": item.meta["pr_url"]}
        live_head = item.head_sha()
        if live_head != entry["expected_head_sha"]:
            return {"ok": False, "status": "stale_sha", "unused": body.strip()}
        item.file("owner-prose.md").write_text(body.strip() + "\n", encoding="utf-8")
        write_json(item.file("owner-prose.json"), {
            "head_sha": live_head,
            "email_message_id": message_id,
            "short_id": short_id,
            "received_at": iso(),
        })
        if item.meta.pop("words_held", None):
            item.save()
        return ship_owner_prose(item)

    if kind == "hitl_reply":
        if entry.get("thread"):
            return _post_thread_reply(entry, body)
        try:
            if _pr_over(entry) and not messages.on_thread(entry["pr_url"]):
                return {"ok": True, "status": "withdrawn", "reason": "the PR is no longer open"}
        except (SystemExit, Exception) as error:
            return {"ok": False, "status": "reply_failed", "reason": f"the state of the PR cannot be read: {error}", "retry": True}
        item = Item(entry["item_dir"])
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
            return _reply_failed(error)
        return {"ok": True, "status": "replied", "url": url}

    if kind == "weekly_merge":
        if verb != "APPROVE":
            return {"ok": False, "status": "need_approve", "ask_again": f"合入要写明 APPROVE #{short_id}，不要就写 SKIP #{short_id}。"}
        root = pathlib.Path(entry.get("repo_root") or ROOT)
        branch = entry["branch_ref"]
        live_head = git(root, "rev-parse", "--verify", f"{branch}^{{commit}}", check=False).strip()
        if not live_head:
            return {"ok": False, "status": "item_missing"}
        if live_head != entry["expected_head_sha"]:
            text = _merge_text(entry.get("summary") or "", "", live_head)
            return {"ok": False, "status": "stale_sha", "ask_again": "你批准之后分支又有新提交，没有合入，请看过再批一次。",
                    "changes": {"expected_head_sha": live_head, "text": text}}
        # The approval is saved, and the release merges the branch: nothing else brings rules to main (owner, 2026-12-27).
        return {"ok": True, "status": "approved"}

    return {"ok": False, "status": "unsupported"}


def _wait_again(entry, note, when):
    """Put a request that was mailed before into the next mail, with the reason."""
    entry.update(note=note, queued_at=iso(when))
    entry.pop("answered_at", None)


def _settle(entry, verb, body, message_id, applier, when):
    """Carry out one answer and note what became of the request. Returns its outcome; with "retry" the next tick tries again."""
    try:
        outcome = applier(entry, verb, body, message_id)
    except (SystemExit, Exception) as error:  # one answer that cannot be carried out must not hold up the others
        outcome = {"ok": False, "status": "failed", "reason": f"{type(error).__name__}: {error}", "retry": True}
    failures = entry.get("failures", 0) + 1
    if outcome.get("retry") and failures >= REPLY_TRIES:
        outcome = {**outcome, "retry": False, "ask_again": f"试了 {failures} 次都没有办成（{str(outcome.get('reason') or '')[:200]}）。你写的内容没有问题，请原样再回一次。"}
    with _pending_changes() as pending:
        saved = pending["items"].get(entry["short_id"])
        if saved is None:
            return outcome
        newest = _newest(pending["items"], saved)
        if outcome.get("retry"):
            saved["failures"] = failures
        elif outcome.get("ask_again"):
            if newest is saved:
                saved.update(outcome.get("changes") or {}, failures=0)
            _wait_again(newest, outcome["ask_again"], when)
        elif outcome.get("ok") or outcome.get("status") in {"stale_sha", "item_missing"}:
            saved.update(status=outcome.get("status") or "done", resolved_at=iso(when), resolved_by_message_id=message_id)
            if outcome.get("unused"):
                saved["unused"] = outcome["unused"]
                if newest.get("status") == "pending" and not newest.get("answered_at"):
                    newest["text"] = _text(newest) + _unused_words(outcome["unused"])
                    newest.setdefault("queued_at", iso(when))
        else:
            saved["answered_at"] = iso(when)  # the words are saved; a shift goes on from there
    return outcome


def _ask_again(short_ids, note, status, when, dry_run):
    """Ask for these requests once more in the next mail; the first one says why."""
    if not dry_run:
        with _pending_changes() as pending:
            for number, short_id in enumerate(short_ids):
                _wait_again(_newest(pending["items"], pending["items"][short_id]), note if number == 0 else None, when)
    return {"status": status, "candidates": short_ids}


def _apply_mail(msg, mid, settled, applier, when, dry_run, cfg):
    """Carry out what one mail of the owner answers, and ask again for what it leaves open. Returns one outcome for each
    request; none when the mail holds no words and answers no request."""
    text, quote_gone, among_quotes = mailtext.typed(msg)
    clean_text = drop_mail_signature(text) if quote_gone else strip_quoted_reply(text)
    reply_id, entries = (msg.get("In-Reply-To") or "").strip(), _read_pending(state_dir())["items"]
    if not clean_text or VERBATIM in clean_text or _between_quotes(among_quotes):
        asked = asked_in(entries, reply_id)
        return [_ask_again(asked, NO_WORDS, "empty", when, dry_run)] if asked else []

    results = []
    answers, unclear = route(clean_text, reply_id, entries)
    for entry, verb, body in answers:
        if f"{mid}/{entry['short_id']}" in settled:
            continue
        about = {"short_id": entry["short_id"], "verb": verb}
        if dry_run:
            results.append({**about, "body_preview": body[:120], "dry_run": True})
        else:
            results.append({**about, **_settle(entry, verb, body, mid, applier, when)})
    if unclear and f"{mid}/unclear" not in settled:
        note = f"你的回信里有一段没写编号，不知道是回哪一件的，所以没有发：「{answers_in(clean_text)[0][:300]}」"
        results.append({"short_id": "unclear", **_ask_again(unclear, note, "ambiguous", when, dry_run)})
    if not answers and not unclear:
        results.append({"status": "ignored:no open request"})
        if not dry_run and len(clean_text) > 150:  # words for GitHub, not a "Done, I signed it."
            ask_owner(f"unused:{mid}", "你的一封回信没有用上：那件事已经结束，或者只能你自己在网页上办",
                      f"还需要的话请直接在网页上改，不需要就不用管。你写的开头是「{' '.join(clean_text.split())[:150]}」", at=when, cfg=cfg)
    return results


def poll_and_apply(*, dry_run=False, at=None, imap_fetch=None, apply_action=None, cfg=None):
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
    reconciled = reconcile_submitted(at=when, dry_run=dry_run)  # first, so that an answer finds the request that counts now

    for folder_name, msg in messages:
        mid = (msg.get("Message-ID") or "").strip()
        if not mid:
            mid = "<no-id-" + hashlib.sha256(str(msg).encode("utf-8", errors="replace")).hexdigest()[:16] + ">"
        with _state_lock() as folder:
            settled = _load_processed_ids(folder)
        if mid in settled:
            continue
        ok_sender, sender_reason = verify_sender(msg, cfg, folder_name)
        if not ok_sender:
            if sender_reason not in {"outbound-echo", "outbound-message-id"}:
                rejected.append({"message_id": mid, "reason": sender_reason})
            continue

        results = _apply_mail(msg, mid, settled, applier, when, dry_run, cfg)
        if not results:
            continue
        if not dry_run:
            # While one part waits for the next tick, the parts that are done are noted by their own number.
            again = any(result.get("retry") for result in results)
            with _state_lock() as folder:
                for result in results:
                    if not again or not result.get("retry") and result.get("short_id"):
                        _record_processed(folder, f"{mid}/{result['short_id']}" if again else mid, result.get("status") or "done", target=result.get("short_id"))
        for result in results:
            if str(result.get("status")).startswith("ignored:"):
                rejected.append({"message_id": mid, "reason": result["status"].partition(":")[2]})
            else:
                processed.append({"message_id": mid, **result})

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
    if action == "next":
        res = send_digest(dry_run=True)
        print(res.get("text") or json.dumps(res, ensure_ascii=False))
        return 0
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
    s = ms.add_parser("request-pr", help="push fork branch and ask the owner, in the next mail, for the PR prose")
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
    ms.add_parser("next", help="print the next mail to the owner as it stands now; nothing is sent")
    ms.add_parser("weekly-digest", help="print a plain-text weekly Ops summary; it is not mailed")
    p.set_defaults(fn=cmd_mail)
