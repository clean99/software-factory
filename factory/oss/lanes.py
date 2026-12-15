"""Read lane membership, states and tie-breaking order for scouting."""
import datetime as dt

from factory.core.repos import NAME, canonical
from factory.util import ROOT, read_json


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


def cmd_lanes(args):
    rows = [("Lane", "Repo", "State", "Prose", "Since", "Reason")]
    for lane, entries in load().items():
        rows.extend((lane, e["repo"], e["state"], e.get("prose_mode", "-"), e["since"], e["reason"]) for e in entries)
    widths = [max(len(row[index]) for row in rows) for index in range(5)]
    for row in rows:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)) + "  " + row[-1])
    return 0


def register(sub):
    parser = sub.add_parser("lanes", help="show depth order and active, paused, stopped or dormant repo states and prose modes")
    parser.set_defaults(fn=cmd_lanes)
