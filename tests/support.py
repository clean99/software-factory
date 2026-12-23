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


@contextlib.contextmanager
def isolated_config():
    from factory.core import memguard, privacy, slop
    from factory.oss import health, radar, records

    if radar.close_unanswered is not questions_left_open:
        questions_left_open.real = radar.close_unanswered

    if health.merge_recency is not active_repository:
        active_repository.read = health.merge_recency

    # A test run inside a shift inherits the scheduler's run start, scope, drain time and API priority; tests that need
    # one set it themselves.
    inherited = {"FACTORY_RUN_STARTED_AT", "FACTORY_SCOPE", "FACTORY_ISSUE", "FACTORY_SEAT", "FACTORY_RUN_NAME", "FACTORY_RUN_KEY",
                 "FACTORY_DRAIN_AT", "FACTORY_FINISH_ONLY", "FACTORY_GH_PRIORITY",
                 "FACTORY_MAIN_MODEL", "FACTORY_FALLBACK_MAIN_MODEL", "FACTORY_FALLBACK_SMALL_MODEL",
                 "FACTORY_FALLBACK_EFFORT", "FACTORY_FALLBACK_UNTIL", "FACTORY_ATTRIBUTION_HEADER",
                 "FACTORY_ROUTER_URL", "FACTORY_PRE_SUBMIT_REVIEW", "FACTORY_PRE_SUBMIT_REVIEW_UNTIL",
                 "FACTORY_AUTOMATED_SHIFT", "FACTORY_SHIFT_LOGS"}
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
        with patch.dict(CONFIG, copy.deepcopy(DEFAULTS), clear=True), \
                patch.object(privacy, "identity_markers", return_value=[]), \
                patch.object(slop, "identity_markers", return_value=[]), \
                patch.object(records, "ROOT", pathlib.Path(home)), \
                patch.object(health, "merge_recency", active_repository), \
                patch.object(radar, "close_unanswered", questions_left_open), \
                patch.object(memguard, "start"), \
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
