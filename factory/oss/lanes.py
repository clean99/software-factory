"""Read lane membership, states and tie-breaking order for scouting, and make a lane stricter at a maintainer's word."""
import datetime as dt
import fcntl
import json
import os

from factory.core import origins
from factory.core.repos import NAME, canonical
from factory.util import ROOT, now, read_json, write_json


# Dormant lanes get no new scouting; their open PRs and items keep every follow-up (2026-12-15).
STATES = {"active", "paused", "stopped", "dormant"}
# email-hitl: the owner types the PR description and follow-up replies, so nothing here is submitted without them.
PROSE_MODES = {"email-hitl"}
# A session may move a lane only to a higher number; the way back is a release (owner, 2026-12-27).
STRICTNESS = {"active": 0, "dormant": 1, "paused": 1, "stopped": 2}


def path_of_lanes():
    return ROOT / "lines" / "oss" / "lanes.json"


def load():
    path = path_of_lanes()
    data = read_json(path)
    if not isinstance(data, dict) or set(data) != {"depth", "explore"}:
        raise ValueError("lines/oss/lanes.json needs depth and explore arrays; restore the lane data")
    seen = set()
    for lane in ("depth", "explore"):
        if not isinstance(data[lane], list):
            raise ValueError(f"lines/oss/lanes.json {lane} must be an array; fix the lane data")
        for entry in data[lane]:
            if (not isinstance(entry, dict) or not isinstance(entry.get("repo"), str)
                    or not NAME.fullmatch(entry["repo"]) or not isinstance(entry.get("state"), str) or entry["state"] not in STATES
                    or not isinstance(entry.get("reason"), str) or not entry["reason"].strip()):
                raise ValueError(f"lines/oss/lanes.json {lane} needs repo, state, reason and since for each entry")
            if "prose_mode" in entry and (not isinstance(entry["prose_mode"], str) or entry["prose_mode"] not in PROSE_MODES):
                raise ValueError(f"lines/oss/lanes.json {entry['repo']} prose_mode must be one of {', '.join(sorted(PROSE_MODES))}; "
                                 "remove the field for the default route")
            try:
                dt.date.fromisoformat(entry["since"])
            except (KeyError, TypeError, ValueError):
                raise ValueError(f"lines/oss/lanes.json {entry['repo']} needs since in YYYY-MM-DD format") from None
            name = canonical(entry["repo"])
            if name.lower() in seen:
                raise ValueError(f"lines/oss/lanes.json lists {name} twice; keep one canonical entry")
            seen.add(name.lower())
            entry["repo"] = name
    return data


def order(lane=None):
    data = load()
    selected = (lane,) if lane is not None else ("depth", "explore")
    return [entry["repo"] for name in selected for entry in data[name] if entry["state"] == "active"]


def find(repo):
    name = canonical(repo).lower()
    for entries in load().values():
        for found in entries:
            if found["repo"].lower() == name:
                return found
    return None


def state(repo):
    found = find(repo)
    return found["state"] if found else None


def prose_mode(repo):
    """The lane's prose route, such as email-hitl, or None for the default route."""
    return (find(repo) or {}).get("prose_mode")


def leads_only(repo):
    """Why nobody looks for work in this lane, or None. A checked lead there is still taken (owner, 2026-12-28)."""
    return (find(repo) or {}).get("leads_only")


def reports_closed(repo):
    """Why no reported issue is taken up there, or None: a lane for what we find ourselves (2026-12-25) or for checked leads."""
    entry = find(repo) or {}
    return entry.get("issues_closed") or entry.get("leads_only")


def closed(change):
    """Why no new item starts in the lane of this change, or None (owner, 2026-12-28). `change` is what item.json will say. A
    repository without a lane is no matter of this rule, and what a maintainer asked for may start unless the lane is stopped."""
    entry = find(change["repo"])
    if entry is None or (entry["state"] != "stopped" and origins.read(change)["kind"] == "maintainer"):
        return None
    if entry["state"] != "active":
        return (f"{entry['repo']} is {entry['state']} in lines/oss/lanes.json, so nothing new starts there; what a maintainer asked for may "
                "start with --origin maintainer=<link>, unless the lane is stopped")
    if entry.get("issues_closed") and not change.get("lead") and origins.read(change)["kind"] == "report":
        return f"{entry['repo']} takes no reported issue unless its maintainer asked for it (--origin maintainer=<link>): {entry['issues_closed']}"
    if entry.get("leads_only") and not change.get("lead"):
        return f"{entry['repo']} takes only a checked lead (--lead \"<title>\") or what a maintainer asked for (--origin maintainer=<link>)"
    return None


def needs_owner(repo):
    """Whether each PR there waits for something only the owner can do. Work that runs without them is chosen first (2026-12-24)."""
    return prose_mode(repo) == "email-hitl"


def one_way(before, after):
    """`after` where it only makes the lane stricter, else `before`: state and prose mode may tighten, with the words that say why."""
    own = {"state", "prose_mode", "reason", "since"}
    if {key: value for key, value in before.items() if key not in own} != {key: value for key, value in after.items() if key not in own}:
        return before
    if after.get("state") not in STRICTNESS or not isinstance(after.get("reason"), str) or not after["reason"].strip():
        return before
    closer = STRICTNESS[after["state"]] - STRICTNESS[before["state"]]
    kept, new = before.get("prose_mode"), after.get("prose_mode")
    if closer < 0 or (closer == 0 and after["state"] != before["state"]) or (kept and new != kept) or (new and new not in PROSE_MODES):
        return before
    return after if closer or new != kept else before


def tightened(before, after):
    """The lane data `before` with every step of `after` that a session may take: a lane becomes stricter, or a repository
    that is not listed is closed. No lane is opened, removed or moved forward."""
    def rows(data):
        listed = data if isinstance(data, dict) else {}
        return [(lane, {**entry, "repo": canonical(entry["repo"])}) for lane in ("depth", "explore") for entry in listed.get(lane) or []
                if isinstance(entry, dict) and isinstance(entry.get("repo"), str)]

    old, new = rows(before), rows(after)
    wanted = {entry["repo"].lower(): (lane, entry) for lane, entry in new}
    result, moved = {"depth": [], "explore": []}, {}
    for lane, entry in old:
        there, other = wanted.get(entry["repo"].lower(), (lane, entry))
        taken = one_way(entry, other)
        if there != lane and lane == "depth" and taken is not entry:
            moved[entry["repo"].lower()] = taken  # reconcile puts a demoted Core Pool lane at the end of the exploration lanes
        else:
            result[lane].append(taken)
    listed = {entry["repo"].lower() for _, entry in old}
    for lane, entry in new:
        name = entry["repo"].lower()
        if name in moved:
            result["explore"].append(moved.pop(name))
        elif name not in listed and entry.get("state") in STRICTNESS and entry["state"] != "active" and str(entry.get("reason") or "").strip():
            listed.add(name)
            result[lane].append(entry)
    return result


def tighten(repo, state=None, prose=None, reason="", link="", at=None):
    """Close a lane, or give it to the owner's own words, because its maintainer said so. Returns the new entry."""
    reason, link = " ".join(reason.split()), link.strip()
    if not NAME.fullmatch(repo):
        raise SystemExit("--repo takes owner/name")
    if state == "active":
        raise SystemExit("a session only makes a lane stricter; the owner opens one by a release (bin/factory rule-request)")
    if not state and not prose:
        raise SystemExit("say what changes: --state paused, --state stopped or --prose email-hitl")
    if len(reason) < 20 or not link.startswith("https://"):
        raise SystemExit("--reason quotes the maintainer's words and --link is the address where they stand")
    name, today = canonical(repo), (at or now()).date().isoformat()
    folder = os.open(str(path_of_lanes().parent), os.O_RDONLY)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX)
        data = load()
        found = next((entry for entries in data.values() for entry in entries if entry["repo"].lower() == name.lower()), None)
        entry = dict(found or {"repo": name, "state": "paused"})
        entry.update(state=state or entry["state"], since=today,
                     reason=f"{today}: {reason} ({link})." + (f" Earlier: {found['reason']}" if found else ""))
        if prose:
            entry["prose_mode"] = prose
        if found and STRICTNESS[entry["state"]] < STRICTNESS[found["state"]]:
            raise SystemExit(f"{name} is {found['state']} already, which is stricter")
        if found and one_way(found, entry) is found:
            return found  # it is as strict already
        if found:
            found.clear()
            found.update(entry)
        else:
            data["explore"].append(entry)
        write_json(path_of_lanes(), data)
        return entry
    finally:
        os.close(folder)


def reconcile(*, apply=False, at=None, rows=None, data=None):
    """Evaluate active Core Pool depth lanes and demote unresponsive, probation-expired, idle or too small repos to dormant."""
    from factory.core import ledger
    from factory.oss import health, plan

    when = at or now()
    lane_data = load() if data is None else data
    ledger_rows = ledger.load() if rows is None else rows
    grouped = plan.by_repo(ledger_rows)

    demote = []
    keep_depth = []
    demoted_explore = []
    today = when.date().isoformat()
    for entry in lane_data["depth"]:
        if entry.get("state") != "active":
            keep_depth.append(entry)
            continue
        repo = entry["repo"]
        group = grouped.get(repo.lower(), [])
        reasons = []
        reasons.extend(plan.unresponsive(group, at=when))
        probation = plan.first_contact_probation_expired(group, at=when)
        if probation:
            reasons.append(probation)
        record = health.saved_recency(repo)
        idle = plan.idle_reason(repo, group, record, at=when)
        if idle:
            reasons.append(idle)
        too_small = plan.min_stars_reason(repo, record)
        if too_small:
            reasons.append(too_small)
        if reasons:
            demote.append({"repo": repo, "reasons": reasons})
            demoted_explore.append({**entry, "state": "dormant", "since": today,
                                    "reason": f"{today} Auto-demoted from Core Pool: {'; '.join(reasons)}"})
        else:
            keep_depth.append(entry)

    active_after = sum(1 for e in keep_depth if e.get("state") == "active")
    applied = False
    if apply and demote:
        updated = {"depth": keep_depth, "explore": list(lane_data["explore"]) + demoted_explore}
        write_json(path_of_lanes(), updated)
        applied = True
    return {
        "checked": sum(1 for e in lane_data["depth"] if e.get("state") == "active"),
        "demote": demote,
        "applied": applied,
        "active_depth_after": active_after,
    }


def cmd_lanes(args):
    if args.repo:
        from factory.core import commit

        entry = tighten(args.repo, args.state, args.prose, args.reason or "", args.link or "")
        what = " and ".join(filter(None, [args.state and f"set {entry['state']}", args.prose and "give the text to the owner"]))
        saved = commit.run_commit(f"Lane {entry['repo']}: {what} at the maintainer's word", [str(path_of_lanes())])
        print(json.dumps({"lane": entry, "commit": saved}, indent=2, ensure_ascii=False))
        return 0 if saved["ok"] else 1
    if getattr(args, "reconcile", False):
        report = reconcile(apply=bool(getattr(args, "apply", False)))
        if getattr(args, "json", False):
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(f"Checked {report['checked']} active Core Pool lanes; demote={len(report['demote'])}; "
                  f"active_after={report['active_depth_after']}; applied={report['applied']}")
            for item in report["demote"]:
                print(f"  - {item['repo']}: {'; '.join(item['reasons'])}")
        return 0
    rows = [("Lane", "Repo", "State", "Prose", "Since", "Reason")]
    for lane, entries in load().items():
        rows.extend((lane, e["repo"], e["state"], e.get("prose_mode", "-"), e["since"], e["reason"]) for e in entries)
    widths = [max(len(row[index]) for row in rows) for index in range(5)]
    for row in rows:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)) + "  " + row[-1])
    return 0


def register(sub):
    parser = sub.add_parser("lanes", help="show depth order and active, paused, stopped or dormant repo states and prose modes")
    parser.add_argument("--reconcile", action="store_true", help="evaluate active Core Pool lanes for unresponsive/idle auto-demotion")
    parser.add_argument("--apply", action="store_true", help="with --reconcile: demote flagged Core Pool lanes to dormant in lines/oss/lanes.json")
    parser.add_argument("--repo", help="make this repository's lane stricter at once and commit only that; opening a lane takes a release")
    parser.add_argument("--state", choices=("active", "paused", "stopped"), help="with --repo")
    parser.add_argument("--prose", choices=sorted(PROSE_MODES), help="with --repo: the owner types the PR text and the replies there")
    parser.add_argument("--reason", help="with --repo: the maintainer's words")
    parser.add_argument("--link", help="with --repo: where they stand")
    parser.add_argument("--json", action="store_true", help="with --reconcile: print machine-readable JSON")
    parser.set_defaults(fn=cmd_lanes)
