"""Read lane membership, states and tie-breaking order for scouting."""
import datetime as dt
import json

from factory.core.repos import NAME, canonical
from factory.util import ROOT, now, read_json, write_json


# Dormant lanes get no new scouting; their open PRs and items keep every follow-up (2026-12-15).
STATES = {"active", "paused", "stopped", "dormant"}
# email-hitl: the owner types the PR description and follow-up replies, so nothing here is submitted without them.
PROSE_MODES = {"email-hitl"}


def load():
    path = ROOT / "lines" / "oss" / "lanes.json"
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


def needs_owner(repo):
    """Whether each PR there waits for something only the owner can do. Work that runs without them is chosen first (2026-12-24)."""
    return prose_mode(repo) == "email-hitl"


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
            moved = {
                "repo": repo,
                "state": "dormant",
                "since": today,
                "reason": f"{today} Auto-demoted from Core Pool: {'; '.join(reasons)}",
            }
            if entry.get("prose_mode"):
                moved["prose_mode"] = entry["prose_mode"]
            demoted_explore.append(moved)
        else:
            keep_depth.append(entry)

    active_after = sum(1 for e in keep_depth if e.get("state") == "active")
    applied = False
    if apply and demote:
        updated = {"depth": keep_depth, "explore": list(lane_data["explore"]) + demoted_explore}
        write_json(ROOT / "lines" / "oss" / "lanes.json", updated)
        applied = True
    return {
        "checked": sum(1 for e in lane_data["depth"] if e.get("state") == "active"),
        "demote": demote,
        "applied": applied,
        "active_depth_after": active_after,
    }


def cmd_lanes(args):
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
    parser.add_argument("--json", action="store_true", help="with --reconcile: print machine-readable JSON")
    parser.set_defaults(fn=cmd_lanes)
