"""Single-thread Gmail control bus for alerts and owner-typed prose approvals.

All outbound messages within an ISO week attach to one RFC 5322 thread via
Subject, Message-ID, In-Reply-To, and References headers so Gmail stays below
its per-thread message split ceiling while keeping alerts and approvals in one
conversation. Credentials live strictly outside the repository at
~/.config/software-factory/mail.json (overridable via FACTORY_MAIL_CONFIG).
When unconfigured, every operation degrades cleanly without failing shifts.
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
import subprocess
import sys

from factory.util import CONFIG, ROOT, CommandError, Item, git, iso, now, parse_iso, read_json, write_json

DEFAULT_CONFIG_PATH = pathlib.Path(os.path.expanduser("~")) / ".config" / "software-factory" / "mail.json"
DEFAULT_COOLDOWN_HOURS = 6
MAX_REFERENCES = 12
ORIGIN_HEADER = "X-OSS-Factory-Origin"
ORIGIN_VALUE = "outbound"

SHORT_ID_RE = re.compile(r"(?:^|\s)#([PRW]\d+)\b", re.I)
LEADING_CMD_RE = re.compile(r"^\s*(APPROVE|SKIP|DROP|PAUSE|RESUME)\b(?:\s+#?([PRW]\d+))?\b", re.I)
QUOTED_HEADER_PATTERNS = (
    re.compile(r"^\s*On\s+.+\s+wrote:\s*$", re.I),
    re.compile(r"^\s*在\s+.+\s*写道[：:]\s*$"),
    re.compile(r"^\s*-{2,}\s*Original Message\s*-{2,}\s*$", re.I),
    re.compile(r"^\s*From:\s+.+$", re.I),
    re.compile(r"^\s*发件人[：:]\s+.+$"),
)
SIGNATURE_PATTERNS = (
    re.compile(r"^\s*--\s*$"),
    re.compile(r"^\s*Sent from my (?:iPhone|iPad|Android|Galaxy|Pixel|mobile)", re.I),
    re.compile(r"^\s*Get Outlook for ", re.I),
    re.compile(r"^\s*发自我的\s*(?:iPhone|iPad|手机)"),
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
    owner_set = sorted({str(a).strip().lower() for a in owners if isinstance(a, str) and a.strip()})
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


def send_in_thread(body, *, tag="msg", recipient=None, at=None, smtp_send=None, cfg=None):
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
        msg["To"] = recipient or cfg["owner_addresses"][0]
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


def send_alert(incident_key, title, body, *, cooldown_hours=DEFAULT_COOLDOWN_HOURS, at=None, smtp_send=None, cfg=None):
    """Send a deduplicated alert into the weekly thread, respecting per-key cooldown."""
    cfg = cfg if cfg is not None else load_mail_config()
    if not cfg:
        return {"ok": True, "configured": False, "sent": False}
    when = at or now()
    key = str(incident_key or title).strip() or "alert"
    with _state_lock() as folder:
        cpath = _cooldown_path(folder)
        cooldowns = read_json(cpath)
        if not isinstance(cooldowns, dict):
            cooldowns = {}
        raw_last = cooldowns.get(key)
        last = parse_iso(raw_last) if isinstance(raw_last, str) and raw_last else None
        if last and (when - last) < dt.timedelta(hours=cooldown_hours):
            return {"ok": True, "configured": True, "sent": False, "suppressed": "cooldown", "key": key}
    text = f"[ALERT | {key}] {title}\n\n{body.strip()}"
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


def request_reply(item_dir, maintainer_quote, *, notes="", comment_id=None, at=None, smtp_send=None, cfg=None):
    """Send a #R{n} request when a maintainer commented on an email-hitl PR."""
    cfg = cfg if cfg is not None else load_mail_config()
    if not cfg:
        return {"ok": True, "configured": False, "sent": False}
    item = Item(item_dir)
    repo = item.meta["repo"]
    pr_url = item.meta.get("pr_url") or ""
    head = item.head_sha()
    target = _item_target_str(item.dir)
    when = at or now()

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


def strip_quoted_reply(text):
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
    return "\n".join(kept).strip()


def _extract_plain_body(msg):
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition") or "").lower():
                payload = part.get_payload(decode=True)
                if payload is not None:
                    charset = part.get_content_charset() or "utf-8"
                    return payload.decode(charset, errors="replace")
        return ""
    payload = msg.get_payload(decode=True)
    if payload is None:
        raw = msg.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = msg.get_content_charset() or "utf-8"
    return payload.decode(charset, errors="replace")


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
    auth_headers = " ".join(str(v) for v in (msg.get_all("Authentication-Results") or []))
    auth_lower = auth_headers.lower()
    if "dkim=pass" in auth_lower or "spf=pass" in auth_lower:
        return True, "auth-results-pass"
    return False, "missing-spf-dkim-pass"


def resolve_target(in_reply_to, clean_text, pending_items):
    """Resolve which pending request a reply addresses.

    Returns (status, value):
      - ("global", ("PAUSE"|"RESUME", ""))
      - ("matched", (entry, stripped_text, command))
      - ("ambiguous", [short_ids...])
      - ("none", reason)
    """
    active = {sid: entry for sid, entry in pending_items.items() if entry.get("status") == "pending"}
    cmd_match = LEADING_CMD_RE.match(clean_text or "")
    if cmd_match:
        verb = cmd_match.group(1).upper()
        explicit_id = (cmd_match.group(2) or "").upper()
        if verb in {"PAUSE", "RESUME"}:
            return "global", (verb, clean_text[cmd_match.end():].strip())
        if explicit_id:
            if explicit_id in active:
                return "matched", (active[explicit_id], clean_text[cmd_match.end():].strip(), verb)
            return "none", f"unknown-or-closed-id:{explicit_id}"

    # 1. Exact In-Reply-To header match
    reply_id = (in_reply_to or "").strip()
    if reply_id:
        for entry in active.values():
            if entry.get("message_id") == reply_id:
                verb = cmd_match.group(1).upper() if cmd_match else "PROSE"
                body = clean_text[cmd_match.end():].strip() if cmd_match else clean_text
                return "matched", (entry, body, verb)

    # 2. Explicit #ID tag anywhere in the reply
    tag_match = SHORT_ID_RE.search(clean_text or "")
    if tag_match:
        short_id = tag_match.group(1).upper()
        if short_id in active:
            stripped = re.sub(rf"(?:^|\s)#{re.escape(short_id)}\b\s*", " ", clean_text, count=1, flags=re.I).strip()
            inner_cmd = LEADING_CMD_RE.match(stripped)
            verb = inner_cmd.group(1).upper() if inner_cmd else (cmd_match.group(1).upper() if cmd_match else "PROSE")
            if inner_cmd:
                stripped = stripped[inner_cmd.end():].strip()
            return "matched", (active[short_id], stripped, verb)
        return "none", f"unknown-or-closed-id:{short_id}"

    # 3. Single unambiguous active pending item
    if len(active) == 1:
        entry = next(iter(active.values()))
        verb = cmd_match.group(1).upper() if cmd_match else "PROSE"
        body = clean_text[cmd_match.end():].strip() if cmd_match else clean_text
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


def _default_imap_fetch(cfg, subjects):
    """Fetch raw RFC822 messages matching our weekly thread subjects from INBOX and Sent Mail."""
    results = []
    seen = set()
    context = ssl.create_default_context()
    with imaplib.IMAP4_SSL(cfg["imap_host"], int(cfg["imap_port"]), ssl_context=context) as client:
        client.login(cfg["address"], cfg["app_password"])
        for folder_name in ("INBOX", '"[Gmail]/Sent Mail"'):
            typ, _ = client.select(folder_name, readonly=True)
            if typ != "OK":
                continue
            for subj in subjects:
                criteria = _imap_subject_criteria(subj)
                if not criteria:
                    continue
                typ, data = client.search(None, *criteria)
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
                            results.append((folder_name.strip('"'), msg))
    return results


def _default_apply_action(entry, verb, body, message_id):
    """Execute one whitelisted state-machine action for a verified owner reply."""
    kind = entry["kind"]
    short_id = entry["short_id"]

    if verb in {"SKIP", "DROP"}:
        if kind in {"hitl_pr", "hitl_reply"} and entry.get("item_dir"):
            item = Item(entry["item_dir"])
            item.meta.update(status="parked", parked_reason=f"owner skipped via email (#{short_id})", updated_at=iso())
            item.save()
        return {"ok": True, "status": "skipped", "reply": f"[已跳过 | #{short_id}] 已记录跳过，不再跟进该条目。"}

    if kind == "hitl_pr":
        if not body.strip():
            return {"ok": False, "status": "empty", "reply": f"[未提交 | #{short_id}] 回复正文为空，请直接回复 1-3 句 PR 说明。"}
        item = Item(entry["item_dir"])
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
        from factory.oss import submit as oss_submit
        result = oss_submit.run(item)
        if result.get("ok"):
            return {"ok": True, "status": "submitted", "url": result.get("url"),
                    "reply": f"[已提交 PR | #{short_id}] {result.get('url', '(submitted)')}"}
        return {"ok": False, "status": "submit_failed", "reason": result.get("reason"),
                "reply": f"[提交失败 | #{short_id}] {result.get('reason', 'unknown error')}"}

    if kind == "hitl_reply":
        if not body.strip():
            return {"ok": False, "status": "empty", "reply": f"[未发送 | #{short_id}] 回复正文为空。"}
        item = Item(entry["item_dir"])
        live_head = item.head_sha()
        if live_head != entry["expected_head_sha"]:
            return {
                "ok": False,
                "status": "stale_sha",
                "reply": f"[SHA 已变更，拒绝发送回复 | #{short_id}] 预期 {entry['expected_head_sha'][:12]}，当前 {live_head[:12]}。",
            }
        reply_file = item.file(f"owner-reply-{short_id.lower()}.md")
        reply_file.write_text(body.strip() + "\n", encoding="utf-8")
        comment_id = entry.get("comment_id")
        if comment_id is not None:
            from factory.oss import thread_reply
            result = thread_reply.run(item, reply_file.name, body.strip(), int(comment_id))
            if result.get("ok"):
                return {"ok": True, "status": "replied", "reply": f"[已发送行内回复 | #{short_id}] {entry.get('pr_url', '')}"}
            return {"ok": False, "status": "reply_failed", "reason": result.get("reason"),
                    "reply": f"[发送回复失败 | #{short_id}] {result.get('reason', 'unknown error')}"}
        pr_url = entry.get("pr_url") or item.meta.get("pr_url")
        proc = subprocess.run(
            [str(ROOT / "bin/factory"), "gh", "--", "pr", "comment", pr_url, "--body-file", str(reply_file)],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        if proc.returncode == 0:
            return {"ok": True, "status": "replied", "reply": f"[已回复维护者 | #{short_id}] {pr_url}"}
        return {"ok": False, "status": "reply_failed", "reason": (proc.stderr or proc.stdout).strip()[:300],
                "reply": f"[回复失败 | #{short_id}] {(proc.stderr or proc.stdout).strip()[:240]}"}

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
            return {"ok": False, "status": "dirty_worktree", "reply": f"[工作区非干净，暂缓合入 | #{short_id}] 请先清理未提交修改。"}
        git(root, "merge", "--no-edit", branch)
        return {"ok": True, "status": "merged", "reply": f"[已合入主干 | #{short_id}] 分支 {branch} ({live_head[:12]}) 已合入 main。"}

    return {"ok": False, "status": "unsupported", "reply": f"[不支持的操作 | #{short_id}]"}


def poll_and_apply(*, dry_run=False, at=None, imap_fetch=None, smtp_send=None, apply_action=None, cfg=None):
    """Poll weekly Gmail threads for verified owner replies and apply whitelisted actions once."""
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

        clean_text = strip_quoted_reply(_extract_plain_body(msg))
        if not clean_text:
            continue

        with _state_lock() as folder:
            pending = _read_pending(folder)
            status, payload = resolve_target(msg.get("In-Reply-To"), clean_text, pending["items"])

        if status == "global":
            verb, reason = payload
            if not dry_run:
                set_paused(verb == "PAUSE", reason=reason, source="email")
                with _state_lock() as folder:
                    _record_processed(folder, mid, f"global:{verb}")
                send_in_thread(f"[工厂状态更新] 已执行 {verb}。", tag=f"cmd-{verb.lower()}", at=when, smtp_send=smtp_send, cfg=cfg)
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
        with _state_lock() as folder:
            pending = _read_pending(folder)
            if short_id in pending["items"]:
                if outcome.get("ok") or outcome.get("status") in {"skipped", "stale_sha"}:
                    pending["items"][short_id]["status"] = outcome.get("status") or "done"
                    pending["items"][short_id]["resolved_at"] = iso(when)
                    pending["items"][short_id]["resolved_by_message_id"] = mid
                    write_json(_pending_path(folder), pending)
            _record_processed(folder, mid, outcome.get("status") or "done", target=short_id)

        if outcome.get("reply"):
            send_in_thread(outcome["reply"], tag=f"ack-{short_id}", at=when, smtp_send=smtp_send, cfg=cfg)
        processed.append({"message_id": mid, "short_id": short_id, "verb": verb, **outcome})

    return {"ok": True, "configured": True, "processed": processed, "rejected": rejected}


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
        res = send_in_thread("[连通性测试] Gmail 单线程控制总线已就绪，告警与待审请求将统一归入本周线程。", tag="test")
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
        res = request_reply(args.item, args.quote, notes=args.notes or "", comment_id=args.comment_id)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if action == "request-merge":
        res = request_merge(args.branch, args.summary, suite_summary=args.suite or "")
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if action == "weekly-digest":
        digest = format_weekly_digest()
        res = send_in_thread(digest, tag="weekly-digest")
        print(json.dumps({**res, "preview": digest}, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    raise CommandError(f"unknown mail action: {action}")


def register(sub):
    p = sub.add_parser("mail", help="single-thread Gmail control bus for alerts and owner-typed prose approvals")
    ms = p.add_subparsers(dest="mail_action", required=True)
    ms.add_parser("status", help="show mailbus configuration, current weekly thread, and pending queue")
    ms.add_parser("test", help="send a connectivity test message into the current weekly thread")
    s = ms.add_parser("poll", help="poll weekly Gmail threads and apply verified owner replies")
    s.add_argument("--dry-run", action="store_true", help="parse and route replies without executing or sending confirmations")
    s = ms.add_parser("request-pr", help="push fork branch and request owner-typed PR prose in the weekly thread")
    s.add_argument("--item", required=True, help="path to item directory under runs/")
    s.add_argument("--no-push", action="store_true", help="skip pushing fork branch (use when already pushed)")
    s = ms.add_parser("request-reply", help="request owner-typed maintainer reply for an email-hitl PR")
    s.add_argument("--item", required=True)
    s.add_argument("--quote", required=True, help="maintainer comment excerpt")
    s.add_argument("--notes", default="", help="factual code notes for the owner")
    s.add_argument("--comment-id", type=int, default=None, help="inline review thread root comment id")
    s = ms.add_parser("request-merge", help="request owner approval to merge a verified branch into main")
    s.add_argument("--branch", required=True)
    s.add_argument("--summary", required=True)
    s.add_argument("--suite", default="", help="test suite verification summary")
    ms.add_parser("weekly-digest", help="send a plain-text weekly Ops summary into the weekly thread")
    p.set_defaults(fn=cmd_mail)
