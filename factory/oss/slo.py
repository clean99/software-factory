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
import re
import statistics

from factory.core import leases, ledger
from factory.core.metrics import ACTIVITY_ZONE
from factory.core.repos import canonical
from factory.oss import lanes, plan, radar
from factory.oss import messages as store
from factory.util import CONFIG, ROOT, Item, iso, now, parse_iso, path_from_config, read_json

SINCE = "2026-12-22T08:00:00+00:00"


def _hours(start, end):
    return round((end - start).total_seconds() / 3600, 2)


def _minutes(start, end):
    return round((end - start).total_seconds() / 60, 1)


def go_aheads():
    """{thread: times a maintainer answered our proposal or issue there}."""
    return {radar.thread_key(url): times for url, times in plan.maintainer_replies().items()}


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
    if not replies:
        return start, basis
    decision = meta.get("answer") or {}
    if decision.get("decision") == "build":
        # After a question and an answer or two, the clock starts at the answer we decided to build on.
        replies = [max([when for when in replies if when <= parse_iso(decision["at"])] or replies)]
    # Otherwise the first answer, though it may only be a question: a later "any news?" must not restart the clock.
    return min(replies), "go-ahead"


def held_by_check(folder, start):
    """Whether the independent review of this item was running when the two hours ended. Its signed record names the log, and that name
    says when the run began, so start and end are of one attempt; an attempt without a record is not guessed at (2026-12-27). A check
    is never cut short for the time; such a PR is late like any other and only named (owner, 2026-12-27)."""
    end = start + radar.PR_WITHIN
    for row in read_json(folder / "review-runs.json", []) or []:
        began = re.search(r"-(\d{8}T\d{6})Z-\d+\.jsonl$", str(row.get("log")))
        if row.get("part") == "review" and row.get("at") and began and start <= parse_iso(began[1] + "+00:00") <= end < parse_iso(row["at"]):
            return True
    return False


def pull_requests(since, at):
    """Every PR opened since `since` and every started item that is past its two hours without one."""
    answered, done, late = go_aheads(), [], []
    unsettled = {entry["item"] for entries in plan.proposals().values() for entry in plan.undecided(entries)}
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
        entry["late_by_check"] = entry["hours"] > limit and held_by_check(path.parent, start)
        if row:
            done.append({**entry, "pr": row["url"]})
        elif entry["hours"] > limit and (plan.rel(path.parent) in unsettled or (
                meta.get("status") not in plan.INACTIVE and not plan._proposal_posted(Item(path.parent)))):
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
    """When each feedback run reached a session, and which thread it was for (None for a general run)."""
    from factory.core import nextaction

    starts = []
    for path in (directory / "runs").glob("feedback-*.json"):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or not record.get("started_at"):
            continue
        issue = record.get("issue") or None
        name = nextaction.session_run_name(issue, record.get("run_key"), "feedback") if record.get("run_key") else None
        starts.append({"at": parse_iso(record["started_at"]), "issue": issue, "name": name})
    return starts


def feedback_workers(runs):
    """When a feedback run put a worker on a repository, and which thread it belonged to (None for a general run)."""
    issues = {run["name"]: run["issue"] for run in runs if run["name"]}
    found = []
    for line in ledger.event_lines(leases.events_path()):
        if '"lease"' in line and '"feedback-' in line:
            entry = json.loads(line)
            if entry.get("event") == "lease" and entry.get("repo") and entry.get("at"):
                run = str(entry.get("holder") or "").split(":", 1)[0]
                found.append({"repo": entry["repo"], "at": parse_iso(entry["at"]), "issue": issues.get(run)})
    return found


def _name(url):
    key = radar.thread_key(url)
    return f"{key[0]}#{key[1]}" if key else url


def waits_in(group):
    """One maintainer's wait after another in a thread, as (first message, answer time or None, whether it asked for something):
    all that one answer of ours settled is one wait. What asked for nothing, was sorted before the store began, or was to stay
    without an answer by the owner's decision, is none."""
    found, opened = [], None
    for message in sorted(group, key=lambda message: parse_iso(message["at"])):
        settled = message.get("settled") or {}
        if settled.get("how") in {"judged", "historic", "resolved", "owner"}:
            continue
        answer = parse_iso(settled["at"]) if settled else None
        asked = message.get("review") == "CHANGES_REQUESTED" or (message.get("judged") or {}).get("kind", "unsure") != "unsure"
        if opened and opened[1] == answer:
            opened[2] = opened[2] or asked
        else:
            opened = [parse_iso(message["at"]), answer, asked]
            found.append(opened)
    return found


def messages(since, at, directory):
    """Every time a maintainer waited on us since `since`, from the message store: hours to pickup and to our answer. A push is no
    answer. A session or worker counts for a thread only when it is that thread's, or a general run's (2026-12-22)."""
    runs = feedback_runs(directory)
    all_workers, found, threads = feedback_workers(runs), [], {}
    for message in store.load()["messages"].values():
        if message["role"] == "maintainer" and parse_iso(message["at"]) >= since:
            threads.setdefault(message["thread"], []).append(message)
    for url, group in threads.items():
        name, repo = _name(url), canonical(group[0]["repo"]).lower()
        starts = [run["at"] for run in runs if run["issue"] is None or run["issue"] == name]
        workers = [worker["at"] for worker in all_workers if worker["repo"] == repo and (worker["issue"] is None or worker["issue"] == name)]
        for said, answer, asked in waits_in(group):
            # Picked up when a feedback run for this thread started after the message, put a worker on it, or answered. A run
            # that was merely active proves nothing.
            seen = [moment for moment in (*starts, *workers, answer) if moment and moment >= said]
            began = min(seen, default=None)
            found.append({"pr": url, "name": name, "at": iso(said), "asked": asked,
                          "pickup_minutes": round(_hours(said, began) * 60) if began else None,
                          "answer_hours": _hours(said, answer or at), "answered": answer is not None,
                          "owner_text": lanes.prose_mode(group[0]["repo"]) == "email-hitl"})
    return found


def chosen_waits(since, at):
    """Chosen issues seen since `since`: how long from triage until the first worker lease on the issue's fresh task or
    item (2026-12-22). A lease taken before triage counts as no wait; an issue somebody else took, or whose item is
    closed, is not still waiting."""
    from factory.core import nextaction

    runs = path_from_config("runs_dir").resolve()
    item_issues, inactive = {}, set()
    for path in runs.glob("*/*/item.json"):
        try:
            meta = read_json(path)
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict) or not meta.get("repo"):
            continue
        key = nextaction.issue_key(meta)
        if key is None:
            continue
        item_issues[str(path.parent.resolve())] = key
        item_issues[f"{path.parent.parent.name}/{path.parent.name}"] = key
        if meta.get("status") in plan.INACTIVE:
            inactive.add(key)
    first = {}
    for event in leases.read_events():
        if event.get("event") != "lease" or not isinstance(event.get("holder"), str) or not event.get("at"):
            continue
        try:
            moment = parse_iso(event["at"])
        except (TypeError, ValueError):
            continue
        tail = event["holder"].rsplit(":", 1)[-1]
        key = tail if tail.startswith("fresh-") else None
        item = event.get("item")
        if key is None and isinstance(item, str) and item:
            path = pathlib.Path(item)
            resolved = (path if path.is_absolute() else ROOT / path).resolve()
            key = item_issues.get(str(resolved))
            if key is None and len(path.parts) >= 2:
                key = item_issues.get("/".join(path.parts[-2:]))
        if key is not None and (key not in first or moment < first[key]):
            first[key] = moment
    waited, waiting = [], []
    for entry in radar.load_state().get("fresh") or []:
        key = entry.get("key")
        if entry.get("status") != "go" or not key or not entry.get("triaged_at") or not entry.get("seen_at"):
            continue
        try:
            seen, triaged = parse_iso(entry["seen_at"]), parse_iso(entry["triaged_at"])
        except (TypeError, ValueError):
            continue
        if seen < since:
            continue
        repo, number = entry.get("repo"), entry.get("number")
        issue = (canonical(repo).lower(), int(number)) if repo and str(number or "").isdigit() else None
        moment = min((m for k, m in first.items() if k == key or (issue is not None and k == issue)), default=None)
        row = {"key": key, "url": entry.get("url")}
        if moment is None:
            if entry.get("taken") or (issue is not None and issue in inactive):
                continue
            waiting.append({**row, "waiting_minutes": _minutes(triaged, at)})
        else:
            waited.append({**row, "minutes": max(0.0, _minutes(triaged, moment)), "first_worker_at": iso(moment)})
    return waited, waiting


def report(since=None, at=None, directory=None):
    since, at = parse_iso(since or SINCE), at or now()
    directory = pathlib.Path(directory or os.environ.get("FACTORY_SHIFT_LOGS") or path_from_config("repos_dir").parent / "shift-logs")
    done, late = pull_requests(since, at)
    waits = messages(since, at, directory)
    first_workers, waiting_workers = chosen_waits(since, at)
    first_minutes = [entry["minutes"] for entry in first_workers]
    ours = [entry for entry in done if not entry["owner_text"]]
    # Every message counts for the pickup. Whether an unanswered comment that requested no change needed an answer cannot
    # be told from the records, so those are reported apart. A message still inside its limit is neither met nor missed.
    pr_limit, answer_limit = (limit.total_seconds() / 3600 for limit in (radar.PR_WITHIN, radar.ANSWER_WITHIN))
    pickup_limit = radar.PICKUP_WITHIN.total_seconds() / 60
    counted = [entry for entry in waits if not entry["owner_text"]]
    notes = [entry for entry in counted if not entry["answered"] and not entry["asked"]]
    settled = [entry for entry in counted if entry["answered"] or (entry["asked"] and entry["answer_hours"] > answer_limit)]
    noticed = [entry for entry in counted if entry["pickup_minutes"] is not None or entry["answer_hours"] * 60 > pickup_limit]
    # Threads still waiting: the worst pickup so far, naming the threads, and the time a message never picked up has waited.
    waiting = [entry for entry in counted if not entry["answered"]]
    waited_minutes = lambda entry: round(entry["answer_hours"] * 60)
    elapsed = lambda entry: entry["pickup_minutes"] if entry["pickup_minutes"] is not None else waited_minutes(entry)
    worst = max((elapsed(entry) for entry in waiting), default=None)
    still_waiting = {"worst_pickup_minutes": worst,
                     "worst_threads": sorted({entry["name"] for entry in waiting if elapsed(entry) == worst}) if waiting else [],
                     "threads": [{"name": entry["name"], "pr": entry["pr"], "pickup_minutes": entry["pickup_minutes"],
                                  "waiting_minutes": waited_minutes(entry)} for entry in waiting]}
    days = {}
    for row in ledger.load():
        if row.get("submitted_at") and parse_iso(row["submitted_at"]) >= since:
            day = parse_iso(row["submitted_at"]).astimezone(_zone()).date().isoformat()
            days[day] = days.get(day, 0) + 1
    return {
        "since": iso(since), "at": iso(at),
        "pull_requests": {"limit_hours": pr_limit, "met": sum(entry["hours"] <= pr_limit for entry in ours), "of": len(ours),
                          "median_hours": statistics.median(entry["hours"] for entry in ours) if ours else None,
                          "late_by_check": sum(entry["late_by_check"] for entry in ours),
                          "overdue_now": [entry for entry in late if not entry["owner_text"]],
                          "never_scouted": never_scouted(since, at), "opened": done},
        "messages": {"pickup_limit_minutes": pickup_limit, "answer_limit_hours": answer_limit,
                     "picked_up": sum(entry["pickup_minutes"] is not None and entry["pickup_minutes"] <= pickup_limit for entry in noticed),
                     "picked_up_of": len(noticed),
                     "answered": sum(entry["answered"] and entry["answer_hours"] <= answer_limit for entry in settled),
                     "answered_of": len(settled),
                     "unanswered_notes": len(notes), "all": waits, "still_waiting": still_waiting},
        "chosen_wait": {"median_minutes": statistics.median(first_minutes) if first_minutes else None,
                        "worst_minutes": max(first_minutes) if first_minutes else None,
                        "waited": first_workers, "waiting": waiting_workers},
        "per_day": {"least": CONFIG["limits"].get("new_prs_per_day_target"), "opened": dict(sorted(days.items()))},
    }


def _zone():
    from zoneinfo import ZoneInfo

    return ZoneInfo(ACTIVITY_ZONE)


def line(data):
    """One sentence for the closing report and the owner's digest."""
    prs, notes, chosen = data["pull_requests"], data["messages"], data.get("chosen_wait") or {}
    waited = ("median {median_minutes:g} min, worst {worst_minutes:g} min".format(**chosen)
              if chosen.get("worst_minutes") is not None else "none yet")
    return (f"PR within {prs['limit_hours']:g} h of discovery: {prs['met']}/{prs['of']}"
            + (f" (median {prs['median_hours']:g} h)" if prs["of"] else "")
            + (f", {prs['late_by_check']} of these late only for a check" if prs["late_by_check"] else "")
            + (f", {len(prs['overdue_now'])} started and overdue" if prs["overdue_now"] else "")
            + (f", {len(prs['never_scouted'])} chosen issues never scouted" if prs["never_scouted"] else "")
            + f"; maintainer messages picked up within {notes['pickup_limit_minutes']:g} min: {notes['picked_up']}/{notes['picked_up_of']}"
            + f", answered within {notes['answer_limit_hours']:g} h: {notes['answered']}/{notes['answered_of']}"
            + (f"; {notes['unanswered_notes']} comments without a change request are unanswered" if notes["unanswered_notes"] else "") + "."
            + f" Chosen issues to first worker: {waited}"
            + (f"; {len(chosen['waiting'])} still waiting" if chosen.get("waiting") else "") + "."
            + (f" Threads still waiting: {len(notes['still_waiting']['threads'])}; worst pickup "
               f"{notes['still_waiting']['worst_pickup_minutes']:g} min ({', '.join(notes['still_waiting']['worst_threads'])}); "
               f"waiting: {', '.join(sorted({row['name'] for row in notes['still_waiting']['threads']}))}."
               if notes.get("still_waiting", {}).get("threads") else ""))


def cmd_slo(args):
    data = report(args.since)
    print(json.dumps(data, ensure_ascii=False, indent=2) if args.json else line(data))
    return 0


def register(sub):
    parser = sub.add_parser("slo", help="how fast PRs and answers were against the owner's limits, from saved records")
    parser.add_argument("--since", help="ISO time with a zone offset; default: when the limits took effect")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(fn=cmd_slo)
