#!/usr/bin/env python3
"""Search for contributions outside the shifts, once a day (owner, 2026-12-25).

Two kinds of search, each checked by a second session that tries to refute it. `tail` looks next to what maintainers just merged,
where nine of ten of our PRs are merged. `ideas` looks for an improvement nobody asked for and builds a prototype, so that the factory
brings proposals of its own instead of only answering issues. What survives goes to ledger/leads, where the scouts start.

A search reads GitHub and never writes there. It works in clones of its own beside the shifts' checkouts and holds no repository lease,
so it is in nobody's way.
The scheduler starts it at `search.time` of schedule.json; `--show` prints what it would do."""
import argparse
import concurrent.futures
import datetime as dt
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from factory.core import commit, ledger, memguard, nextaction  # noqa: E402
from factory.core.repos import canonical  # noqa: E402
from factory.oss import lanes, plan  # noqa: E402
from factory.util import iso, now, parse_iso, path_from_config, read_json, write_json  # noqa: E402

SPEC = importlib.util.spec_from_file_location("agent_shift", ROOT / "schedule" / "agent-shift.py")
agent_shift = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(agent_shift)

PROMPTS = ROOT / "schedule" / "search"
FOLDER = path_from_config("repos_dir").parent / "search"
STATE = ROOT / "workspace" / "state" / "search.json"
KINDS = {"tail": dt.timedelta(days=3), "ideas": dt.timedelta(days=14)}  # how long a repository rests after a search of this kind
SESSION_MINUTES = 90
TRIES = 3
LEAST_CHANCE = 40  # below this the second reader's own estimate says it would cost the maintainer more than it gives
SYSTEM = "You search for one repository in an unattended run. Nobody answers questions; the JSON file is the only result."
LOCAL_PATH = re.compile(r"(?:/private|/data\d+)?/(?:Users|home|tmp|var)/[^\s'\"`)]*")
LOCK = threading.Lock()


def key_of(repo):
    return repo.replace("/", "__")


def due(kind, at, state, rows):
    """Open lanes that rested long enough: those that merged our work first, then the longest unsearched. Lanes with finds that
    no scout has taken wait, and where the owner types every word the factory proposes nothing of its own. A lane that takes
    checked leads only comes last and gets no ideas (owner, 2026-12-28)."""
    found = []
    for repo in lanes.order():
        mine = [row for row in rows if canonical(row["repo"]).lower() == canonical(repo).lower()]
        standing = plan.lane_standing(repo, mine)
        searched = (state.get(key_of(repo)) or {}).get(kind)
        if standing["reasons"] or (searched and at - parse_iso(searched) < KINDS[kind]):
            continue
        if kind == "tail" and any(lead.get("kind") != "proposal" for lead in nextaction.untaken_leads(repo, at)):
            continue
        leads_only = bool(lanes.leads_only(repo))
        if kind == "ideas" and (lanes.prose_mode(repo) or leads_only):
            continue
        found.append((leads_only, standing["merged"] == 0, searched or "", repo))
    return [entry[-1] for entry in sorted(found, key=lambda entry: entry[:-1])]


def jobs(config, at, state, rows):
    """[(kind, repo)] of this run, the ideas first since they take longest."""
    return [(kind, repo) for kind in ("ideas", "tail") for repo in due(kind, at, state, rows)[:config[kind]]]


def prompt(kind, repo, folder, result, found=None):
    lane = lanes.find(repo) or {}
    words = {"rules": (PROMPTS / "rules.md").read_text(), "repo": repo, "key": key_of(repo), "folder": str(folder), "result": str(result),
             "found": str(found), "factory": str(ROOT), "note": lane.get("issues_closed") or ""}
    text = (PROMPTS / f"{kind}.md").read_text()
    for name, value in words.items():
        text = text.replace(f"<<{name}>>", value)
    return text


def answer(path, field):
    """The list a session saved, or None when the file is missing or damaged."""
    try:
        data = json.loads(path.read_text())
        return data[field] if isinstance(data[field], list) and all(entry.get("title") for entry in data[field]) else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def session(spec, kind, repo, folder, text):
    """Run one session to its end; the fallback models take over when the subscription refuses, as in a shift."""
    if fault := agent_shift.rules_fault(agent_shift.logs_dir()):
        raise ValueError(fault)
    logs = agent_shift.logs_dir() / f"search-{now():%Y%m%d-%H%M%S}-{kind}-{key_of(repo)}"
    logs.mkdir(parents=True, exist_ok=True)
    router, port = agent_shift.start_router(spec)
    try:
        memguard.wait_for_room()
        command, env = agent_shift.session_command(spec, port, text, SYSTEM, ultracode=False)
        transcript = logs / "transcript.jsonl"
        with transcript.open("a") as out:
            process = subprocess.Popen(command, cwd=folder, env={**env, "FACTORY_SCOPE": "search"}, stdin=subprocess.DEVNULL, stdout=out,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            code = agent_shift.watch(process, transcript, time.time() + SESSION_MINUTES * 60)
        agent_shift.note_quota(agent_shift.logs_dir(), now())
        return code
    finally:
        agent_shift.close_router(router)


def ask(spec, kind, repo, folder, field, found=None):
    """The list one search or check returns. What a session had saved when its time ran out counts; one that ends otherwise
    before its work is done is started again."""
    result = folder / f"{kind}.json"
    for _ in range(TRIES):
        code = session(spec, kind, repo, folder, prompt(kind, repo, folder, result, found))
        entries = answer(result, field)
        finished = code == 0 and entries is not None
        cut_short = code == "stopped at the time limit" and bool(entries)
        if finished or cut_short:
            return entries
    return None


def survivors(candidates, verdicts):
    """The candidates the second reader would take and gives a fair chance, best first, each with what that reader said."""
    def plain(title):
        return re.sub(r"\W+", "", title.lower())

    said = {plain(verdict["title"]): {key: value for key, value in verdict.items() if key not in ("title", "verdict")}
            for verdict in verdicts if verdict.get("verdict") == "take" and (verdict.get("merge_chance") or 0) >= LEAST_CHANCE}
    taken = [{**candidate, "checked": said[plain(candidate["title"])]} for candidate in candidates if plain(candidate["title"]) in said]
    return sorted(taken, key=lambda lead: -lead["checked"]["merge_chance"])


def without_paths(value):
    if isinstance(value, str):
        return LOCAL_PATH.sub("<path>", value)
    if isinstance(value, list):
        return [without_paths(entry) for entry in value]
    if isinstance(value, dict):
        return {key: without_paths(entry) for key, entry in value.items()}
    return value


def run(spec, kind, repo):
    """One search with its check. Only a finished one counts, so what broke off is searched again the next day."""
    folder = FOLDER / f"{key_of(repo)}-{kind}"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    candidates = ask(spec, kind, repo, folder, "candidates")
    verdicts = ask(spec, f"{kind}-check", repo, folder, "verdicts", folder / f"{kind}.json") if candidates else []
    if candidates is None or verdicts is None:
        return {"kind": kind, "repo": repo, "ok": False}
    leads = without_paths(survivors(candidates, verdicts))
    with LOCK:
        if leads:
            nextaction.add_leads(repo, leads, now())
            saved = commit.run_commit("Record checked leads for the scouts", [str(ROOT / "ledger" / "leads")])
            if not saved["ok"]:
                print(iso(), "leads not committed:", saved["refused_reason"], flush=True)
        state = read_json(STATE, {})
        state.setdefault(key_of(repo), {})[kind] = iso()
        write_json(STATE, state)
    shutil.rmtree(folder, ignore_errors=True)
    return {"kind": kind, "repo": repo, "ok": True, "found": len(candidates), "kept": [lead["title"] for lead in leads]}


def make_way():
    """Leave the shifts half of the processors and the first claim on the rest."""
    os.nice(10)
    if hasattr(os, "sched_setaffinity"):
        own = sorted(os.sched_getaffinity(0))
        os.sched_setaffinity(0, own[len(own) // 2:])


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--show", action="store_true", help="print the searches that are due and start nothing")
    args = parser.parse_args()
    config = agent_shift.load_schedule()
    chosen = jobs(config["search"], now(), read_json(STATE, {}), ledger.load())
    if args.show:
        print("\n".join(f"{kind} {repo}" for kind, repo in chosen) or "nothing is due")
        return 0
    make_way()
    spec, failed = config["kinds"]["daily"], 0
    with concurrent.futures.ThreadPoolExecutor(config["search"]["sessions"]) as pool:
        started = {pool.submit(run, spec, *job): job for job in chosen}
        for future in concurrent.futures.as_completed(started):
            if future.exception():  # one repository's trouble does not end the others' searches
                kind, repo = started[future]
                report = {"kind": kind, "repo": repo, "ok": False, "error": str(future.exception())[-300:]}
            else:
                report = future.result()
            failed += not report["ok"]
            print(iso(), json.dumps(report, ensure_ascii=False), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
