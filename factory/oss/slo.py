"""How fast the factory was, against the owner's three limits of 2026-12-22.

  1. A pull request within two hours. For other people's issues the clock starts when we found the issue; for an issue
     we opened, when it was opened. Where we had to ask first, it starts at the go-ahead.
  2. A maintainer's message is picked up within fifteen minutes and answered (a push, a reply) within the hour.
  3. Three pull requests a day are the least, not the most.

Only events after SINCE count: earlier work was scheduled under other rules. Everything is read from saved records.
"""
import json
import os
import pathlib
import statistics

from factory.core import leases, ledger
from factory.core.metrics import ACTIVITY_ZONE
from factory.core.repos import canonical
from factory.oss import lanes, plan, radar
from factory.util import CONFIG, Item, iso, now, parse_iso, path_from_config, read_json

SINCE = "2026-12-22T08:00:00+00:00"
GO_AHEAD = {"issue-confirmed", "proposal-maintainer-reply"}  # event kinds, as followup.py saves them


def _hours(start, end):
    return round((end - start).total_seconds() / 3600, 2)


def go_aheads():
    """{thread: times a maintainer answered our proposal or issue there}, from the saved follow-up events."""
    found = {}
    for line in ledger.event_lines(ledger.events_path()):
        if any(f'"{kind}"' in line for kind in GO_AHEAD):
            entry = json.loads(line)
            if entry.get("kind") in GO_AHEAD:
                found.setdefault(radar.thread_key(entry.get("url")), []).append(parse_iso(entry["at"]))
    return found


def clock(meta, end, answered):
    """(start, what it is) of an item's two hours."""
    begin, basis = meta.get("discovered_at") or meta.get("created_at"), "found"
    if meta.get("tracking_issue_at"):
        begin, basis = meta["tracking_issue_at"], "our issue"
    if not begin:
        return None, None
    start = parse_iso(begin)
    urls = [f"https://github.com/{meta['repo']}/issues/{ref}" if isinstance(ref, int) else ref
            for ref in (meta.get("tracking_issue"), meta.get("proposal_url"))]  # early items saved only the issue number
    threads = [radar.thread_key(url) for url in urls]
    replies = [at for thread in threads if thread for at in answered.get(thread, []) if start < at <= end]
    # The first answer, though it may only be a question: a later "any news?" must not restart the clock.
    return (min(replies), "go-ahead") if replies else (start, basis)


def pull_requests(since, at):
    """Every PR opened since `since` and every started item that is past its two hours without one."""
    answered, done, late = go_aheads(), [], []
    submitted = {row["url"]: row for row in ledger.load()}
    limit = radar.PR_WITHIN.total_seconds() / 3600
    for path in sorted(path_from_config("runs_dir").glob("*/*/item.json")):
        meta = read_json(path)
        if not isinstance(meta, dict) or not meta.get("repo"):
            continue
        row = submitted.get(meta.get("pr_url"))
        end = parse_iso(row["submitted_at"]) if row and row.get("submitted_at") else at
        start, basis = clock(meta, end, answered)
        if start is None or (end < since if row else start < since):
            continue
        entry = {"item": path.parent.name, "from": basis, "hours": _hours(start, end)}
        # The owner writes the PR text in these repositories, so our clock cannot finish them.
        entry["owner_text"] = lanes.prose_mode(meta["repo"]) == "email-hitl"
        if row:
            done.append({**entry, "pr": row["url"]})
        elif meta.get("status") not in plan.INACTIVE and not plan._proposal_posted(Item(path.parent)) and entry["hours"] > limit:
            late.append(entry)
    return done, late


def never_scouted(since, at):
    """New issues the triage chose that are past their two hours with neither an item nor a scout's answer, unless
    somebody else had taken them within those two hours."""
    from factory.core import nextaction

    started, acks = set(), nextaction.read_acks()
    for path in path_from_config("runs_dir").glob("*/*/item.json"):
        if meta := nextaction.saved_meta(path.parent):
            started.add(nextaction.issue_key(meta))
    def lost(entry):
        return bool(entry.get("taken")) and parse_iso(entry["taken_at"]) - parse_iso(entry["seen_at"]) <= radar.PR_WITHIN

    chosen = {**radar.express_issues(at), **radar.express_issues(at, late=True)}
    return [entry["url"] for key, entry in chosen.items() if key not in started and entry["key"] not in acks and not lost(entry)
            and parse_iso(entry["seen_at"]) >= since and at - parse_iso(entry["seen_at"]) > radar.PR_WITHIN]


def feedback_runs(directory):
    """When each feedback run reached a session."""
    starts = []
    for path in (directory / "runs").glob("feedback-*.json"):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if record.get("started_at"):
            starts.append(parse_iso(record["started_at"]))
    return starts


def feedback_workers():
    """{repository: when a feedback run put a worker on it}."""
    found = {}
    for line in ledger.event_lines(leases.events_path()):
        if '"lease"' in line and '"feedback-' in line:
            entry = json.loads(line)
            if entry.get("event") == "lease" and entry.get("repo"):
                found.setdefault(entry["repo"], []).append(parse_iso(entry["at"]))
    return found


def messages(since, at, directory):
    """Every time a maintainer waited on us since `since`: hours to pickup and to our answer."""
    starts, workers, found = feedback_runs(directory), feedback_workers(), []
    for row in ledger.load():
        for wait in row.get("maintainer_waits") or []:
            said = parse_iso(wait["at"])
            if said < since:
                continue
            answer = parse_iso(wait["answered_at"]) if wait.get("answered_at") else None
            # Picked up when a feedback run started after the message, put a worker on the repository, or answered. A run
            # that was merely active proves nothing.
            seen = [moment for moment in (*starts, *workers.get(canonical(row["repo"]).lower(), []), answer) if moment and moment >= said]
            began = min(seen, default=None)
            found.append({"pr": row["url"], "at": wait["at"], "asked": bool(wait.get("asked")),
                          "pickup_minutes": round(_hours(said, began) * 60) if began else None,
                          "answer_hours": _hours(said, answer or at), "answered": answer is not None,
                          "owner_text": lanes.prose_mode(row["repo"]) == "email-hitl"})
    return found


def report(since=None, at=None, directory=None):
    since, at = parse_iso(since or SINCE), at or now()
    directory = pathlib.Path(directory or os.environ.get("FACTORY_SHIFT_LOGS") or path_from_config("repos_dir").parent / "shift-logs")
    done, late = pull_requests(since, at)
    waits = messages(since, at, directory)
    ours = [entry for entry in done if not entry["owner_text"]]
    # Every message counts for the pickup. Whether an unanswered comment that requested no change needed an answer cannot
    # be told from the records, so those are reported apart. A message still inside its limit is neither met nor missed.
    pr_limit, answer_limit = (limit.total_seconds() / 3600 for limit in (radar.PR_WITHIN, radar.ANSWER_WITHIN))
    pickup_limit = radar.PICKUP_WITHIN.total_seconds() / 60
    counted = [entry for entry in waits if not entry["owner_text"]]
    notes = [entry for entry in counted if not entry["answered"] and not entry["asked"]]
    settled = [entry for entry in counted if entry["answered"] or (entry["asked"] and entry["answer_hours"] > answer_limit)]
    noticed = [entry for entry in counted if entry["pickup_minutes"] is not None or entry["answer_hours"] * 60 > pickup_limit]
    days = {}
    for row in ledger.load():
        if row.get("submitted_at") and parse_iso(row["submitted_at"]) >= since:
            day = parse_iso(row["submitted_at"]).astimezone(_zone()).date().isoformat()
            days[day] = days.get(day, 0) + 1
    return {
        "since": iso(since), "at": iso(at),
        "pull_requests": {"limit_hours": pr_limit, "met": sum(entry["hours"] <= pr_limit for entry in ours), "of": len(ours),
                          "median_hours": statistics.median(entry["hours"] for entry in ours) if ours else None,
                          "overdue_now": [entry for entry in late if not entry["owner_text"]],
                          "never_scouted": never_scouted(since, at), "opened": done},
        "messages": {"pickup_limit_minutes": pickup_limit, "answer_limit_hours": answer_limit,
                     "picked_up": sum(entry["pickup_minutes"] is not None and entry["pickup_minutes"] <= pickup_limit for entry in noticed),
                     "picked_up_of": len(noticed),
                     "answered": sum(entry["answered"] and entry["answer_hours"] <= answer_limit for entry in settled),
                     "answered_of": len(settled),
                     "unanswered_notes": len(notes), "all": waits},
        "per_day": {"least": CONFIG["limits"].get("new_prs_per_day_target"), "opened": dict(sorted(days.items()))},
    }


def _zone():
    from zoneinfo import ZoneInfo

    return ZoneInfo(ACTIVITY_ZONE)


def line(data):
    """One sentence for the closing report and the owner's digest."""
    prs, notes = data["pull_requests"], data["messages"]
    return (f"PR within {prs['limit_hours']:g} h of discovery: {prs['met']}/{prs['of']}"
            + (f" (median {prs['median_hours']:g} h)" if prs["of"] else "")
            + (f", {len(prs['overdue_now'])} started and overdue" if prs["overdue_now"] else "")
            + (f", {len(prs['never_scouted'])} chosen issues never scouted" if prs["never_scouted"] else "")
            + f"; maintainer messages picked up within {notes['pickup_limit_minutes']:g} min: {notes['picked_up']}/{notes['picked_up_of']}"
            + f", answered within {notes['answer_limit_hours']:g} h: {notes['answered']}/{notes['answered_of']}"
            + (f"; {notes['unanswered_notes']} comments without a change request are unanswered" if notes["unanswered_notes"] else "") + ".")


def cmd_slo(args):
    data = report(args.since)
    print(json.dumps(data, ensure_ascii=False, indent=2) if args.json else line(data))
    return 0


def register(sub):
    parser = sub.add_parser("slo", help="how fast PRs and answers were against the owner's limits, from saved records")
    parser.add_argument("--since", help="ISO time with a zone offset; default: when the limits took effect")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(fn=cmd_slo)
