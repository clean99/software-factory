"""Shared PR outcomes and owner records, with locked field-level updates for concurrent writers."""
import contextlib
import fcntl
import os
import re

from factory.util import CONFIG, iso, parse_iso, path_from_config, read_json, write_json, wrote

DONE = {"merged", "closed", "abandoned"}
STATUSES = ("submitted", "in-review", "community-review", "changes-requested", "ci-failing", "awaiting-cla", "silent", "merged", "closed", "abandoned")
OBSERVED_FIELDS = frozenset({"status", "last_check", "feedback_since", "checks", "responded", "maintainer_answered_at",
                             "maintainer_first_answered_at", "merged_at",
                             "closed_at", "adopted_in", "silent", "cla_state", "head_sha", "inline_pending", "bot_pending", "waiting_on", "mergeable"})
# The follow-up event log only grows; sealed segments keep every file well under the 2 MiB limit on committed files.
EVENTS_SEGMENT_BYTES = 1 << 20


def events_path():
    return path_from_config("ledger_file").with_name("followup-events.jsonl")


def sealed_segments(path):
    """(number, path) of each sealed segment `followup-events.NNNN.jsonl`, in order."""
    pattern = re.compile(re.escape(path.stem) + r"\.(\d+)\.jsonl")
    matches = ((pattern.fullmatch(p.name), p) for p in path.parent.glob(f"{path.stem}.*.jsonl"))
    return sorted((int(m.group(1)), p) for m, p in matches if m)


def event_files(path=None):
    """Sealed segments in order, then the live file: together they are the event log."""
    path = path or events_path()
    return [p for _, p in sealed_segments(path)] + ([path] if path.exists() else [])


def event_lines(path=None):
    for part in event_files(path):
        yield from part.read_text(encoding="utf-8").splitlines()


def seal_events(path=None, limit=None):
    """Move a live file over `limit` into new sealed segments of whole lines, each at most `limit` bytes unless one line is
    longer, and leave the live file empty. Callers hold `locked()`. A crash after writing segments only repeats events,
    and every reader keys events, so a repeat is harmless."""
    path = path or events_path()
    limit = limit or EVENTS_SEGMENT_BYTES
    if not path.exists() or path.stat().st_size <= limit:
        return []
    number = max((n for n, _ in sealed_segments(path)), default=0)
    chunks, chunk = [], b""
    for line in path.read_bytes().splitlines(keepends=True):
        if chunk and len(chunk) + len(line) > limit:
            chunks.append(chunk)
            chunk = b""
        chunk += line if line.endswith(b"\n") else line + b"\n"
    chunks.append(chunk)
    written = []
    for chunk in chunks:
        number += 1
        segment = path.with_name(f"{path.stem}.{number:04d}.jsonl")
        temporary = segment.with_name(segment.name + ".tmp")
        temporary.write_bytes(chunk)
        os.replace(temporary, segment)
        written.append(segment)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(b"")
    os.replace(temporary, path)
    return written


def load():
    return read_json(path_from_config("ledger_file"), [])


def save(rows):
    rows.sort(key=lambda r: r.get("submitted_at") or "", reverse=True)
    write_json(path_from_config("ledger_file"), rows)
    render(rows)


def adopted(row):
    """Whether the project has the change: it was merged, or a maintainer carried it over in a commit of their own, which
    `adopted_in` names, and closed the pull request (owner, 2027-01-02). It counts as a merge wherever work is judged."""
    return row.get("status") == "merged" or row.get("status") == "closed" and bool(row.get("adopted_in"))


def counted(row):
    """The row as it counts: a change that was carried over was merged when its pull request closed."""
    return {**row, "status": "merged", "merged_at": row.get("closed_at")} if row.get("status") == "closed" and adopted(row) else row


def ended_at(row):
    """When a pull request that is no longer open was merged or closed; old closings have only the time of the last look."""
    return row.get("merged_at") or row.get("closed_at") or row.get("last_check")


def find(rows, url):
    return next((r for r in rows if r.get("url") == url), None)


def pr_key(repo, url):
    """One identity per pull request, across repository renames and URL spellings."""
    from factory.core.repos import canonical

    tail = url.rstrip("/").rsplit("/", 1)[-1]
    number = int(tail) if tail.isdigit() else url
    return canonical(repo).lower(), number


def opened_on(day, rows=None):
    """Pull requests in other people's repositories first submitted on this Asia/Singapore day, each counted once."""
    from zoneinfo import ZoneInfo

    from factory.core.metrics import ACTIVITY_ZONE

    zone = ZoneInfo(ACTIVITY_ZONE)
    own = CONFIG["github_user"].lower() + "/"
    found = set()
    for row in load() if rows is None else rows:
        url, repo, at = row.get("url"), row.get("repo"), row.get("submitted_at")
        if url and repo and at and not repo.lower().startswith(own) and parse_iso(at).astimezone(zone).date() == day:
            found.add(pr_key(repo, url))
    return found


def opened(rows=None):
    """Pull requests in other people's repositories with their first submission time, each counted once."""
    own = CONFIG["github_user"].lower() + "/"
    found = {}
    for row in load() if rows is None else rows:
        url, repo, at = row.get("url"), row.get("repo"), row.get("submitted_at")
        if url and repo and at and not repo.lower().startswith(own):
            found.setdefault(pr_key(repo, url), parse_iso(at))
    return found


def day_limit(at, rows=None):
    """Today's new-PR count and the day's target, as (count, target); target is None when none is configured.

    One count per Asia/Singapore calendar day, shared by every shift and ad hoc submit of that day (owner,
    2026-11-26). Since 2026-12-22 the target is the day's floor to aim for, never a ceiling: 『我们不用设置上限，
    但是可以考虑设置下限，agent能找到越多当然越好』."""
    from factory.core import shiftlock

    target = CONFIG.get("limits", {}).get("new_prs_per_day_target")
    return len(opened_since(shiftlock.day_start(at), rows)), target


def day_cap(at, rows=None):
    """Today's new-PR count against the configured hard cap, as (count, cap); cap is None when none is set.
    No cap is configured since 2026-12-22; setting limits.new_prs_per_day_cap explicitly restores the hard cap."""
    from factory.core import shiftlock

    cap = CONFIG.get("limits", {}).get("new_prs_per_day_cap")
    return len(opened_since(shiftlock.day_start(at), rows)), cap


def day_limit_reason(at, rows=None):
    """Why no further new PR is opened today; None while the day's count is under its cap or no cap is configured."""
    count, cap = day_cap(at, rows)
    if cap and count >= cap:
        return (f"{count} new PRs were opened today (Asia/Singapore), which reaches the day's limit of {cap} "
                "shared by all shifts; built work ships after the next Asia/Singapore midnight")
    return None


def opened_since(start, rows=None):
    """Pull requests in other people's repositories first submitted at or after start, each once, with that time."""
    return {key: at for key, at in opened(rows).items() if at >= start}


@contextlib.contextmanager
def locked():
    with open(path_from_config("ledger_file").with_suffix(".lock"), "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def upsert(row):
    with locked():
        rows = load()
        existing = find(rows, row["url"])
        if existing:
            existing.update(row)
        else:
            rows.append(row)
        save(rows)
    return row


def update_fields(url, **fields):
    """Patch one row without changing its observation revision."""
    with locked():
        rows = load()
        row = find(rows, url)
        if row is None:
            raise ValueError(f"PR {url} is not in the ledger; repair its row with upsert before updating fields")
        row.update({key: value for key, value in fields.items() if key != "rev"})
        save(rows)
        return row


def merge(checked):
    """Apply observed fields, preserving owner data; equal timestamps require the current row revision."""
    with locked():
        current = load()
        by_url = {r["url"]: r for r in current}
        for observed in checked:
            row = by_url.get(observed["url"])
            if row is None:
                row = {**observed, "rev": 1}
                current.append(row)
                by_url[row["url"]] = row
                continue
            if row.get("status") == "merged" or (row.get("status") == "abandoned" and observed.get("status") not in DONE):
                continue
            stored_at = parse_iso(row["last_check"]) if row.get("last_check") else None
            observed_at = parse_iso(observed["last_check"]) if observed.get("last_check") else None
            if stored_at is not None and (observed_at is None or observed_at < stored_at):
                continue
            if observed_at == stored_at and observed.get("rev", 0) != row.get("rev", 0):
                continue
            row.update({key: value for key, value in observed.items() if key in OBSERVED_FIELDS})
            row["rev"] = row.get("rev", 0) + 1
        save(current)


def render(rows):
    lines = [
        "# PR ledger",
        "",
        "Generated by `bin/factory ledger` from `prs.json`; edit the JSON, not this file.",
        "",
        "| Submitted | Repo | PR | Kind | Status | Responded | Last check | Lesson | Notes |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        responded = ", ".join(kind for kind in ("maintainer", "community", "bot") if (r.get("responded") or {}).get(kind))
        if "responded" not in r:
            responded = "not checked"
        lines.append(
            f"| {(r.get('submitted_at') or '')[:10]} | {r['repo']} | [#{r.get('number', '?')}]({r['url']}) "
            f"| {r.get('kind', 'small')} | {r['status']} | {responded or 'none'} | {(r.get('last_check') or '')[:16]} "
            f"| {r.get('lesson') or ''} | {(r.get('notes') or '').replace('|', '/')[:80]} |"
        )
    page = path_from_config("ledger_file").with_name("README.md")
    page.write_text("\n".join(lines) + "\n")
    wrote(page)


def lesson_ids():
    path = path_from_config("lessons_file")
    if not path.exists():
        return set()
    return set(re.findall(r"^## (L-\d{3,})", path.read_text(), re.M))


def lesson_covers_close(row, text):
    """A silence lesson predating the close is not a review of the closing feedback."""
    closed = row.get("closed_at")
    if not closed:
        return True
    if row.get("lesson_closed_at") == closed:
        return True
    section = re.search(r"^## " + re.escape(row.get("lesson") or "") + r"\b.*?(?=^## |\Z)", text, re.M | re.S)
    source = re.search(r"^- source: (.+)$", section[0], re.M) if section else None
    # A date shared by several citations is ambiguous; require an explicit closing binding instead.
    dates = re.findall(re.escape(row["url"]) + r"\s+\((\d{4}-\d{2}-\d{2})\)", source[1]) if source else []
    return any(date > closed[:10] for date in dates)


def missing_lessons(rows=None):
    ids = lesson_ids()
    path = path_from_config("lessons_file")
    text = path.read_text() if path.exists() else ""
    return [r for r in (load() if rows is None else rows)
            if (r["status"] == "closed" or r.get("silent")) and not adopted(r) and
            (r.get("lesson") not in ids or (r["status"] == "closed" and not lesson_covers_close(r, text)))]


def add_lesson(title, rule, scope, source, enforced_by, status="active", pr=None):
    path = path_from_config("lessons_file")
    text = path.read_text() if path.exists() else "# Lessons\n"
    nums = [int(n) for n in re.findall(r"^## L-(\d+)", text, re.M)]
    lid = f"L-{(max(nums) + 1 if nums else 1):03d}"
    entry = (
        f"\n## {lid} · {title}\n\n"
        f"- status: {status}\n- scope: {scope}\n- source: {source} ({iso()[:10]})\n"
        f"- rule: {rule}\n- enforced-by: {enforced_by}\n"
    )
    path.write_text(text.rstrip("\n") + "\n" + entry)
    row = find(load(), pr) if pr else None
    if row:
        fields = {"lesson": lid}
        if row.get("status") == "closed" and row.get("closed_at"):
            fields["lesson_closed_at"] = row["closed_at"]
        update_fields(pr, **fields)
    return lid
