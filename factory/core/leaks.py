import contextlib
import copy
import hashlib
import json
import os
import pathlib
import shutil
import re
import subprocess
import tempfile
import time

from factory.core.privacy import redact
from factory.util import ROOT, iso

try:
    import sqlite3
except ImportError:
    # An interpreter built without sqlite3 keeps reports in one file per key instead.
    sqlite3 = None


CONFIG_FILE = pathlib.Path(__file__).with_name("gitleaks.toml")
# A small scan takes one or two seconds and passed eight on a loaded machine (2026-12-22); an unfinished scan still blocks publishing.
SCAN_SECONDS = 30
CACHE_FILE = ROOT / "workspace" / "cache" / "gitleaks-cache.sqlite"
CACHE_DIR = ROOT / "workspace" / "cache" / "gitleaks-cache.d"
REPORT_FIELDS = ("Fingerprint", "RuleID", "StartLine")
# Raw reports of successful text scans, kept only while a reuse() block is open.
_reuse = {"depth": 0, "reports": {}, "runs": 0}


@contextlib.contextmanager
def reuse():
    """Within one operation, scan identical bytes once per scanner binary and rule file.

    Only a complete report is kept; waivers, carried findings and labels are applied on every call."""
    _reuse["depth"] += 1
    try:
        yield
    finally:
        _reuse["depth"] -= 1
        if not _reuse["depth"]:
            _reuse["reports"].clear()


def scanner_identity(executable):
    binary = pathlib.Path(executable).resolve()
    info = binary.stat()
    rules = hashlib.sha256(CONFIG_FILE.read_bytes()).hexdigest()
    return (str(binary), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, rules)


def report_key(executable, text):
    if not _reuse["depth"]:
        return None
    try:
        return scanner_identity(executable) + (hashlib.sha256(text.encode()).hexdigest(),)
    except OSError:
        return None


def backend():
    """The persistent store: "sqlite" when this interpreter has sqlite3, otherwise "files"."""
    return "sqlite" if sqlite3 is not None else "files"


def cache_path():
    """The SQLite file or the report directory of the current backend; None when FACTORY_GITLEAKS_CACHE is off.
    Without sqlite3 a configured path keeps its reports in the directory <path>.d."""
    value = os.environ.get("FACTORY_GITLEAKS_CACHE")
    if value == "off":
        return None
    if backend() == "sqlite":
        return pathlib.Path(value) if value else CACHE_FILE
    return pathlib.Path(str(pathlib.Path(value)) + ".d") if value else CACHE_DIR


def store_errors():
    """What a broken or unwritable store can raise; each reads as a miss or a skipped write."""
    return (OSError, ValueError, TypeError, RecursionError) + ((sqlite3.Error,) if sqlite3 is not None else ())


def content_digest(text, repo, revisions, env):
    """What gitleaks reads: the text itself, or the patch stream `gitleaks git` asks git for (`log -p -U0`
    with its log options split on spaces), which names every commit and carries every scanned line."""
    if text is not None:
        return "text", hashlib.sha256(text.encode()).hexdigest()
    command = ["git", "-C", os.path.normpath(str(repo)), "log", "-p", "-U0", *revisions.split(" ")]
    result = subprocess.run(command, capture_output=True, cwd=CONFIG_FILE.parent, env=env, timeout=10)
    if result.returncode:
        return None
    return "git", hashlib.sha256(revisions.encode() + b"\0" + result.stdout).hexdigest()


def cache_key(command, text, repo, revisions, env):
    """The persistent cache key, or None when the cache is off or the scanner or its input cannot be identified.
    The scanner's options are part of the key, so a changed flag never reuses a report made without it."""
    if cache_path() is None:
        return None
    try:
        identity = scanner_identity(command[0])
        content = content_digest(text, repo, revisions, env)
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        return None
    if content is None:
        return None
    return hashlib.sha256(json.dumps([*identity, command[1:], *content]).encode()).hexdigest()


def connect(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=5)
    try:
        db.execute("PRAGMA busy_timeout = 5000")
        # Connections that switch a new file to WAL together are refused without the busy wait; retry briefly.
        for delay in (0.01, 0.05, 0.2, 0.5, None):
            try:
                db.execute("PRAGMA journal_mode = WAL")
                break
            except sqlite3.OperationalError as error:
                if delay is None or not (getattr(error, "sqlite_errorname", None) or "").startswith("SQLITE_BUSY"):
                    raise
                time.sleep(delay)
        db.execute("CREATE TABLE IF NOT EXISTS reports (key TEXT PRIMARY KEY, report TEXT NOT NULL, created TEXT NOT NULL)")
    except sqlite3.Error:
        db.close()
        raise
    return db


def entry_path(directory, key):
    """The report file of a key in the file store; a key that is not a sha256 digest has none."""
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise ValueError("cache key is not a sha256 digest")
    return directory / key[:2] / f"{key}.json"


def read_entry(directory, key):
    payload = json.loads(entry_path(directory, key).read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("key") != key:
        return None
    return payload.get("report")


def write_entry(directory, key, rows):
    """Write a whole report beside its final name, then rename it into place, so a reader or a concurrent
    writer only ever sees a complete file."""
    entry = entry_path(directory, key)
    entry.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=entry.parent, prefix=f".{key}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump({"key": key, "report": rows, "created": iso()}, stream)
        os.replace(temporary, entry)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def cached(key):
    """The raw report stored under key; an unreadable cache or a malformed entry reads as a miss."""
    path = cache_path()
    if key is None or path is None:
        return None
    try:
        if backend() == "sqlite":
            with contextlib.closing(connect(path)) as db:
                row = db.execute("SELECT report FROM reports WHERE key = ?", (key,)).fetchone()
            rows = json.loads(row[0]) if row else None
        else:
            rows = read_entry(path, key)
    except store_errors():
        return None
    if not isinstance(rows, list) or any(not isinstance(r, dict) or any(f not in r for f in REPORT_FIELDS) for r in rows):
        return None
    return rows


def store(key, rows):
    path = cache_path()
    if key is None or path is None:
        return
    try:
        if backend() == "sqlite":
            with contextlib.closing(connect(path)) as db, db:
                db.execute("INSERT OR REPLACE INTO reports (key, report, created) VALUES (?, ?, ?)",
                           (key, json.dumps(rows), iso()))
        else:
            write_entry(path, key, rows)
    except store_errors():
        pass


def waivers(item_dir):
    if item_dir is None:
        return set()
    path = pathlib.Path(item_dir) / "gitleaks-allow.json"
    if not path.exists():
        return set()
    rows = json.loads(path.read_text())
    if not isinstance(rows, list) or any(not isinstance(r, str) or not r.strip() for r in rows):
        raise ValueError("gitleaks-allow.json must be a list of exact fingerprints")
    return set(rows)


def scan(*, text=None, repo=None, revisions=None, item_dir=None, label="text", fingerprints=(), carried=None):
    executable = shutil.which("gitleaks")
    if not executable:
        return ["gitleaks is required; install gitleaks before publishing"]
    try:
        allowed = waivers(item_dir) | set(fingerprints)
    except (OSError, ValueError):
        return ["cannot read item gitleaks-allow.json; expected a fingerprint list"]
    key = report_key(executable, text) if text is not None else None
    reused = _reuse["reports"].get(key)
    command = [executable, "stdin"] if text is not None else [executable, "git", str(repo), "--log-opts", revisions]
    command += ["--config", str(CONFIG_FILE), "--gitleaks-ignore-path", os.devnull,
                "--ignore-gitleaks-allow", "--redact=100", "--no-banner", "--no-color",
                "--report-format", "json", "--report-path", "-", "--exit-code", "23", "--timeout", str(SCAN_SECONDS)]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GITLEAKS_", "GIT_"))}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        stored = cache_key(command, text, repo, revisions, env) if reused is None else None
        if stored is not None:
            reused = cached(stored)
        if reused is not None:
            rows = copy.deepcopy(reused)
        else:
            result = subprocess.run(command, input=text, text=True, capture_output=True,
                                    cwd=CONFIG_FILE.parent, env=env, timeout=SCAN_SECONDS + 5)
            _reuse["runs"] += 1
            if result.returncode not in (0, 23):
                return ["gitleaks scan failed; publishing blocked"]
            rows = json.loads(result.stdout or "[]")
            if not (result.stdout or "").strip():
                # gitleaks prints "[]" for a clean scan; an empty stdout is no report to keep.
                stored = None
            if not isinstance(rows, list) or (result.returncode == 23 and not rows):
                raise ValueError("incomplete report")
        report = copy.deepcopy(rows)
        found = []
        for row in rows:
            if carried and carried(row):
                continue
            fingerprint = row["Fingerprint"]
            if text is not None:
                fingerprint = hashlib.sha256(text.encode()).hexdigest() + fingerprint
            if fingerprint in allowed:
                continue
            found.append(redact(f"{label}: gitleaks {row['RuleID']} at line {row['StartLine']}; fingerprint {fingerprint}"))
        if key is not None:
            # Stored only after every row was readable, so a malformed report is never reused.
            _reuse["reports"][key] = report
        if reused is None:
            # The raw report of a scan that just ran and exited 0 or 23, before waivers and carried rows.
            store(stored, report)
        return found
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return ["gitleaks scan incomplete or timed out; publishing blocked"]
