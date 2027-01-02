import contextlib
import copy
import json
import os
import pathlib
import tempfile
from unittest.mock import patch


ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULTS = json.loads((ROOT / "factory.config.json").read_text())
DEFAULTS.update(github_user="fixture-owner", git_name="Contributor",
                git_email="contributor@users.noreply.github.com", git_email_previous=[],
                private_terms=[], private_repos=[], standing_approval_note="Synthetic fixture approval.",
                public={"repository": "example/factory", "dashboard_url": "https://example.github.io/factory/",
                        "disclosure_since": "2026-11-20"})
DEFAULTS["limits"].update(test_repeats=1, test_repeats_quick=1)  # test_proof.py sets the real numbers
_read_text = pathlib.Path.read_text


def config_text(path, *args, **kwargs):
    if path == ROOT / ".factory.local.json":
        return "{}"
    return _read_text(path, *args, **kwargs)


with patch.object(pathlib.Path, "read_text", config_text):
    from factory.util import CONFIG


def active_repository(repo, at=None, refresh=False):
    """The merge-recency record of a repository that merges outside work; tests of the record call
    active_repository.read, the real reader, with their own GitHub answers."""
    return {"repo": repo, "idle": False, "archived": False, "coverage": "full", "outside_merges_in_window": 1,
            "reason": "fixture: an outside contributor's PR merged this week"}


def questions_left_open(at, state):
    """A radar pass in a test closes nothing: the runs directory of the checkout holds the real records. Tests of the closing
    call questions_left_open.real with records of their own."""
    return []


def rules_as_released(item):
    """A test's checkout has no release of its own; tests of the lock call rules_as_released.real."""
    return None


def nothing_changed(blame):
    """The scheduler's comparison in a test that is not about it; tests of the lock call nothing_changed.real."""
    return None


def messages_just_read(at=None):
    """A gate in a test does not read GitHub for people's messages; tests of the store call messages_just_read.real."""
    return None


def no_lane_record():
    """Lanes in a test are as their data says: the ledger of the checkout is the real record. Tests of what it changes call
    no_lane_record.real."""
    return {}, {}


def no_messages(only=None):
    """A radar pass in a test neither reads people's messages nor asks the judge; tests of the store call no_messages.real."""
    return {"threads": 0, "new": [], "owed": 0}


def person_message(url, at, body="A question", who="keeper", role="maintainer", **extra):
    """One person's message as the store keeps it."""
    from factory.util import iso, parse_iso

    repo, kind, number = url.removeprefix("https://github.com/").rsplit("/", 2)
    at = iso(parse_iso(at) if isinstance(at, str) else at)
    name = extra.pop("id", None) or "issuecomment-" + "".join(filter(str.isdigit, at))
    return {"id": name, "url": f"{url}#{name}", "thread": url, "repo": repo, "number": int(number), "mine": False, "state": "OPEN",
            "type": {"pull": "PullRequest", "issues": "Issue", "discussions": "Discussion"}[kind], "title": "A title", "who": who,
            "role": role, "at": at, "body": body, "ours": None, "seen": at, **extra}


def person_wrote(url, at, *args, **extra):
    """Save one person's message in the store, as a read of GitHub would."""
    from factory.oss import messages
    from factory.util import write_json

    store, message = messages.load(), person_message(url, at, *args, **extra)
    store["messages"][message["id"]] = message
    write_json(messages.path(), store)
    return message


def no_test_norm(repo, refresh=False):
    """A gate in a test does not read what a repository merges; few pull requests to compare with leave the floor. Tests of the record
    call no_test_norm.real."""
    return {"at": "2026-12-01T00:00:00+00:00", "prs": []}


def recorded_review(item, part="review"):
    """Every review of a fixture counts as the work of a session of the reviewer model. Tests of that record call
    recorded_review.missing and recorded_review.problem, the real functions."""
    return ""


def owners_model(item, reply=False):
    """Every author of a fixture may write. Tests of that rule call owners_model.real, the real function."""
    return ""


# What a value review names beside its answers before it says build.
NAMED_CASE = {"kind": "report", "url": "https://github.com/example/repo/issues/1", "quote": "My supported input fails."}


def answered(review, receipt, base="d" * 40):
    """Add to a review what every review of code answers: where the expected value comes from and three ordinary uses with
    their receipts on both revisions. receipt(id, argv, **fields) saves a receipt at the reviewed head."""
    uses = []
    for number in range(1, 4):
        argv = ["python", f"use-{number}.py"]
        receipt(f"use-{number}-base", argv, cwd_head=base, head_before=base, head_after=base, log_sha256="same")
        receipt(f"use-{number}", argv, log_sha256="same")
        uses.append({"use": f"Parse ordinary input {number}.", "base": f"use-{number}-base", "head": f"use-{number}", "differs": False})
    review.update(ordinary_uses=uses, repository_checks=[],
                  regression_expected={"from": "reporter", "source": "https://github.com/example/repo/issues/1", "says": "The input is accepted."})
    return review


def answers(review, coordinator):
    """The coordinator's part for a review without open findings: the counterexample aims at the first obligation."""
    coordinator.update(outcomes=[], not_run=[], probes_not_run=[])
    coordinator["counterexample"]["attacks"] = "obligation:" + review["obligations"][0]["class"]
    return coordinator


@contextlib.contextmanager
def isolated_config():
    from factory.core import memguard, privacy, provenance, reviewrun, rulelock, slop
    from factory.oss import health, lanes, messages, radar, records, testnorm

    if lanes.evidence is not no_lane_record:
        no_lane_record.real = lanes.evidence
    if messages.fresh is not messages_just_read:
        messages_just_read.real, no_messages.real, no_messages.path = messages.fresh, messages.run, messages.path

    if testnorm.read is not no_test_norm:
        no_test_norm.real = testnorm.read

    if radar.close_unanswered is not questions_left_open:
        questions_left_open.real = radar.close_unanswered

    if health.merge_recency is not active_repository:
        active_repository.read = health.merge_recency

    if rulelock.refusal is not rules_as_released:
        rules_as_released.real, nothing_changed.real = rulelock.refusal, rulelock.enforce
    if reviewrun.problem is not recorded_review:
        recorded_review.missing, recorded_review.problem = reviewrun.missing, reviewrun.problem
    if provenance.not_ours is not owners_model:
        owners_model.real = provenance.not_ours

    # A test run inside a shift inherits the scheduler's run start, scope, drain time and API priority; tests that need
    # one set it themselves.
    inherited = {"FACTORY_RUN_STARTED_AT", "FACTORY_SCOPE", "FACTORY_ISSUE", "FACTORY_SEAT", "FACTORY_RUN_NAME", "FACTORY_RUN_KEY",
                 "FACTORY_DRAIN_AT", "FACTORY_FINISH_ONLY", "FACTORY_GH_PRIORITY",
                 "FACTORY_MAIN_MODEL", "FACTORY_FALLBACK_MAIN_MODEL", "FACTORY_FALLBACK_SMALL_MODEL",
                 "FACTORY_FALLBACK_EFFORT", "FACTORY_FALLBACK_UNTIL", "FACTORY_ATTRIBUTION_HEADER",
                 "FACTORY_ROUTER_URL", "FACTORY_PRE_SUBMIT_REVIEW", "FACTORY_PRE_SUBMIT_REVIEW_UNTIL",
                 "FACTORY_AUTOMATED_SHIFT", "FACTORY_SHIFT_LOGS", "FACTORY_SHIFT_ONLY",
                 "FACTORY_REVIEW_SESSION", "FACTORY_ROLE", "ANTHROPIC_BASE_URL"}
    environment = {k: v for k, v in os.environ.items()
                   if not k.startswith(("GIT_", "GH_")) and k not in inherited}
    with tempfile.TemporaryDirectory() as home:
        # Keep workstation Git settings out without weakening publication's GIT_CONFIG_* guard.
        environment.update(HOME=home, XDG_CONFIG_HOME=str(pathlib.Path(home) / ".config"), GIT_TERMINAL_PROMPT="0",
                           FACTORY_GH_PAUSE=str(pathlib.Path(home) / "github-pause.json"),
                           FACTORY_LEASE_DIR=str(pathlib.Path(home) / "leases"),
                           FACTORY_RUN_EVENTS=str(pathlib.Path(home) / "run-events.jsonl"),
                           FACTORY_RADAR_STATE=str(pathlib.Path(home) / "radar.json"),
                           # A stubbed scan must neither read nor write the workspace gitleaks cache.
                           FACTORY_GITLEAKS_CACHE="off")
        def messages_path():
            """The store of the checkout holds what real people wrote; a test without a ledger of its own starts empty."""
            path = no_messages.path()
            return pathlib.Path(home) / "messages.json" if path.is_relative_to(ROOT) else path

        with patch.dict(CONFIG, copy.deepcopy(DEFAULTS), clear=True), \
                patch.object(messages, "fresh", messages_just_read), \
                patch.object(messages, "run", no_messages), \
                patch.object(messages, "path", messages_path), \
                patch.object(privacy, "identity_markers", return_value=[]), \
                patch.object(slop, "identity_markers", return_value=[]), \
                patch.object(records, "ROOT", pathlib.Path(home)), \
                patch.object(health, "merge_recency", active_repository), \
                patch.object(lanes, "evidence", no_lane_record), \
                patch.object(radar, "close_unanswered", questions_left_open), \
                patch.object(testnorm, "read", no_test_norm), \
                patch.object(memguard, "start"), \
                patch.object(rulelock, "RELEASE", pathlib.Path(home) / "release"), \
                patch.object(rulelock, "refusal", rules_as_released), \
                patch.object(rulelock, "enforce", nothing_changed), \
                patch.object(reviewrun, "missing", recorded_review), patch.object(reviewrun, "problem", recorded_review), \
                patch.object(provenance, "not_ours", owners_model), \
                patch.dict(os.environ, environment, clear=True):
            yield


def setup_module(unittest):
    isolation = isolated_config()
    isolation.__enter__()
    unittest.addModuleCleanup(isolation.__exit__, None, None, None)


def is_pulls_read(args):
    """A GitHub REST read of a repository's pull request list (gh api -X GET repos/<owner>/<name>/pulls ...)."""
    return len(args) > 3 and args[0] == "api" and str(args[3]).endswith("/pulls")


def rest_pulls(prs, login="fixture-owner"):
    """REST pulls-list entries for fixtures written in gh pr list's shape (url, state, createdAt, mergedAt)."""
    rows = []
    for pr in prs:
        merged = pr.get("mergedAt") or ("2026-11-01T00:00:00Z" if pr.get("state") == "MERGED" else None)
        rows.append({"html_url": pr["url"], "state": "open" if pr.get("state", "OPEN") == "OPEN" else "closed",
                     "merged_at": merged, "created_at": pr.get("createdAt", "2026-11-01T00:00:00Z"), "user": {"login": login}})
    return rows
