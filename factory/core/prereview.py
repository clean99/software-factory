"""Pre-submit external review gate for temporary fallback-model shifts.

When a shift runs under a fallback coordinator model (or while
FACTORY_PRE_SUBMIT_REVIEW / FACTORY_PRE_SUBMIT_REVIEW_UNTIL is active), every
public GitHub write (new PR, PR follow-up push, proposal comment, PR reply,
inline thread reply, or tracking issue) is blocked unless an external reviewer
writes a SHA-bound approval artifact (`pre-submit-review.json`) from outside
the automated shift session.
"""
import hashlib
import json
import os
import pathlib

from factory.util import CONFIG, ROOT, CommandError, Item, iso, now, parse_iso, read_json, write_json

FILENAME = "pre-submit-review.json"
VALID_ACTIONS = ("submit", "update_pr", "propose", "reply", "open-issue")


def _file_sha256(path):
    if path is None:
        return None
    p = pathlib.Path(path)
    if not p.is_file():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()


def until_timestamp():
    raw = (os.environ.get("FACTORY_PRE_SUBMIT_REVIEW_UNTIL") or "").strip()
    if not raw:
        raw = str((CONFIG.get("limits") or {}).get("pre_submit_review_until") or "").strip()
    if not raw:
        return None
    try:
        return parse_iso(raw)
    except ValueError:
        return None


def is_required(at=None):
    """True when external pre-submit review is currently enforced."""
    flag = (os.environ.get("FACTORY_PRE_SUBMIT_REVIEW") or "").strip().lower()
    if flag in {"0", "false", "off"}:
        return False
    if flag in {"1", "true", "on"}:
        return True
    until = until_timestamp()
    if until is None:
        return False
    return (at or now()) < until


def record_path(item):
    return item.file(FILENAME)


def load_approvals(item):
    data = read_json(record_path(item))
    if not isinstance(data, dict):
        return {}
    # Support both single-action dict (legacy/simple) and multi-action {"actions": {...}} map.
    if isinstance(data.get("actions"), dict):
        return data["actions"]
    if isinstance(data.get("action"), str):
        return {data["action"]: data}
    return {}


def is_approved(item, action_kind, *, text_file=None, head_sha=None):
    """Return True only when an external approval matches action, current HEAD, and exact text hash."""
    if item is None:
        return False
    entry = load_approvals(item).get(action_kind)
    if not isinstance(entry, dict) or entry.get("verdict") != "approved":
        return False
    if head_sha is None and action_kind in {"submit", "update_pr", "open-issue"}:
        try:
            head_sha = item.head_sha()
        except Exception:
            head_sha = None
    if head_sha and entry.get("head_sha") != head_sha:
        return False
    if text_file is not None:
        want = _file_sha256(text_file)
        if not want or entry.get("text_sha256") != want:
            return False
    return True


def block_reason(item, action_kind, *, text_file=None, head_sha=None, at=None):
    """Return refusal message when external pre-submit review is required and missing/stale; None if allowed."""
    if not is_required(at=at):
        return None
    if is_approved(item, action_kind, text_file=text_file, head_sha=head_sha):
        return None
    target = str(item.dir) if item is not None else "(unknown)"
    return (
        f"pre-submit external review required before `{action_kind}` while fallback model window is active "
        f"(item: {target}). Leave the artifact built and verified; do not post publicly or forge {FILENAME}. "
        f"External reviewer must inspect diff/receipts and run `bin/factory prereview approve --item {target} --action {action_kind}`."
    )


def approve(item_dir, action_kind, *, text_file=None, note="", reviewer="external-review", at=None):
    """Record a SHA-bound external review approval for one item action. Refuses inside automated shifts."""
    if action_kind not in VALID_ACTIONS:
        raise CommandError(f"invalid prereview action: {action_kind}; expected one of {', '.join(VALID_ACTIONS)}")
    if os.environ.get("FACTORY_AUTOMATED_SHIFT") == "1":
        raise CommandError("prereview approve cannot run inside an automated shift session")
    item = Item(item_dir)
    if text_file is None:
        if action_kind == "submit":
            text_file = item.file("pr.md")
        elif action_kind == "propose":
            text_file = item.file("proposal.md")
    head = None
    if action_kind in {"submit", "update_pr", "open-issue"}:
        head = item.head_sha()
    text_hash = _file_sha256(text_file) if text_file is not None else None
    if text_file is not None and not text_hash:
        raise CommandError(f"text file not found for prereview approval: {text_file}")

    existing = read_json(record_path(item))
    actions = dict(existing.get("actions") or {}) if isinstance(existing, dict) and isinstance(existing.get("actions"), dict) else {}
    if isinstance(existing, dict) and isinstance(existing.get("action"), str) and existing["action"] not in actions:
        actions[existing["action"]] = existing

    entry = {
        "action": action_kind,
        "verdict": "approved",
        "head_sha": head,
        "text_file": pathlib.Path(text_file).name if text_file is not None else None,
        "text_sha256": text_hash,
        "reviewer": reviewer,
        "note": str(note or "").strip(),
        "at": iso(at),
    }
    actions[action_kind] = entry
    write_json(record_path(item), {"schema": 1, "actions": actions, "updated_at": iso(at)})
    return entry


def pending_items(runs_dir=None):
    """List items that look ready for external pre-submit review (built PRs or drafted proposals lacking approval)."""
    base = pathlib.Path(runs_dir or (ROOT / CONFIG.get("runs_dir", "runs")))
    if not base.is_dir():
        return []
    found = []
    for meta_path in sorted(base.rglob("item.json")):
        item_dir = meta_path.parent
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        status = str(meta.get("status") or "")
        if status in {"merged", "closed", "parked", "dropped", "blocked", "submitted", "awaiting-maintainer"}:
            continue
        item = Item(item_dir)
        pr_path = item.file("pr.md")
        coord_path = item.file("coordinator-review.json")
        if pr_path.is_file() and coord_path.is_file() and not meta.get("pr_url"):
            coord = read_json(coord_path) or {}
            verdict = str(coord.get("verdict") or "")
            if verdict == "ship":
                try:
                    head = item.head_sha()
                except Exception:
                    head = None
                if head and not is_approved(item, "submit", text_file=pr_path, head_sha=head):
                    found.append({
                        "action": "submit",
                        "item": str(item_dir.relative_to(ROOT)) if item_dir.is_relative_to(ROOT) else str(item_dir),
                        "repo": meta.get("repo"),
                        "slug": meta.get("slug") or item_dir.name,
                        "head_sha": head,
                    })
        prop_path = item.file("proposal.md")
        prop_app = item.file("approval-proposal.json")
        already_posted_prop = bool(
            meta.get("proposal_url")
            or meta.get("proposals")
            or any(isinstance(e, dict) and e.get("file") == "proposal.md" for e in (meta.get("issues_opened") or []))
        )
        if prop_path.is_file() and prop_app.is_file() and not already_posted_prop:
            if not is_approved(item, "propose", text_file=prop_path):
                found.append({
                    "action": "propose",
                    "item": str(item_dir.relative_to(ROOT)) if item_dir.is_relative_to(ROOT) else str(item_dir),
                    "repo": meta.get("repo"),
                    "slug": meta.get("slug") or item_dir.name,
                    "head_sha": None,
                })
    return found


def cmd_prereview(args):
    sub = args.prereview_action
    if sub == "status":
        until = until_timestamp()
        print(json.dumps({
            "required": is_required(),
            "until": until.isoformat() if until else None,
            "pending": pending_items(),
        }, indent=2, ensure_ascii=False))
        return 0
    if sub == "list":
        print(json.dumps(pending_items(), indent=2, ensure_ascii=False))
        return 0
    if sub == "approve":
        text_file = pathlib.Path(args.item) / args.file if args.file else None
        entry = approve(args.item, args.action, text_file=text_file, note=args.note or "", reviewer=args.reviewer or "external-review")
        print(json.dumps(entry, indent=2, ensure_ascii=False))
        return 0
    raise CommandError(f"unknown prereview action: {sub}")


def register(sub):
    p = sub.add_parser("prereview", help="external pre-submit review gate for temporary fallback-model shifts")
    ps = p.add_subparsers(dest="prereview_action", required=True)
    ps.add_parser("status", help="show whether pre-submit external review is active and list pending items")
    ps.add_parser("list", help="list items waiting for external pre-submit review")
    s = ps.add_parser("approve", help="record a SHA-bound external review approval for one item action")
    s.add_argument("--item", required=True, help="item directory under runs/")
    s.add_argument("--action", required=True, choices=VALID_ACTIONS)
    s.add_argument("--file", default="", help="draft filename inside item dir (defaults to pr.md or proposal.md)")
    s.add_argument("--note", default="", help="short review note")
    s.add_argument("--reviewer", default="external-review")
    p.set_defaults(fn=cmd_prereview)
