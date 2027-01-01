import concurrent.futures
import contextlib
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from factory.core import leaks  # noqa: E402

SCANNER = """#!/bin/sh
echo run >> "{count}"
if [ "$1" = git ]; then echo '[]'; exit 0; fi
input=$(cat)
case "$input" in *FAIL-MARK*) exit 2;; esac
case "$input" in *SILENT-MARK*) exit 0;; esac
case "$input" in *BROKEN-MARK*) echo '[{{"RuleID": "synthetic"}}]'; exit 23;; esac
case "$input" in *MALFORMED-MARK*) echo '[{{"RuleID":'; exit 0;; esac
case "$input" in *EMPTY-MARK*) echo '[]'; exit 23;; esac
case "$input" in *OBJECT-MARK*) echo '{{}}'; exit 0;; esac
case "$input" in *SECRET-MARK*) echo '[{{"RuleID": "synthetic", "StartLine": 1, "Fingerprint": "fp"}}]'; exit 23;; esac
echo '[]'
"""


def git(path, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="Contributor", GIT_COMMITTER_NAME="Contributor",
               GIT_AUTHOR_EMAIL="contributor@users.noreply.github.com",
               GIT_COMMITTER_EMAIL="contributor@users.noreply.github.com")
    return subprocess.check_output(["git", "-C", str(path), *args], env=env, stderr=subprocess.DEVNULL).decode().strip()


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


WRITER = """
import json, sys
from unittest.mock import patch
from factory.core import leaks
backend, worker, shared = sys.argv[1], int(sys.argv[2]), sys.argv[3]
with patch.object(leaks, "backend", return_value=backend):
    for n in range(25):
        key = leaks.hashlib.sha256(f"{worker}-{n}".encode()).hexdigest()
        leaks.store(key, [{"RuleID": key, "StartLine": n, "Fingerprint": key}])
        leaks.store(shared, [{"RuleID": "shared", "StartLine": worker, "Fingerprint": "fp"}])
        rows = leaks.cached(shared)
        assert rows and rows[0]["RuleID"] == "shared", rows
"""


class CacheFixture(unittest.TestCase):
    """A counted stand-in scanner and a cache inside a temporary directory, kept by the BACKEND store."""

    BACKEND = "files"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = pathlib.Path(temporary.name)
        self.count = self.root / "count"
        self.scanner = self.root / "gitleaks"
        self.install_scanner()
        self.rules = self.root / "gitleaks.toml"
        self.rules.write_bytes(leaks.CONFIG_FILE.read_bytes())
        self.cache = self.root / "cache" / "gitleaks-cache.sqlite"
        mockers = [patch.object(leaks.shutil, "which", side_effect=lambda name: str(self.scanner)),
                   patch.object(leaks, "CONFIG_FILE", self.rules),
                   patch.dict(os.environ, {"FACTORY_GITLEAKS_CACHE": str(self.cache)})]
        if self.BACKEND:
            mockers.append(patch.object(leaks, "backend", return_value=self.BACKEND))
        for mocker in mockers:
            mocker.start()
            self.addCleanup(mocker.stop)

    def install_scanner(self, extra=""):
        self.scanner.write_text(SCANNER.format(count=self.count) + extra)
        self.scanner.chmod(0o755)

    def runs(self):
        return len(self.count.read_text().splitlines()) if self.count.exists() else 0

    @property
    def directory(self):
        return self.root / "cache" / "gitleaks-cache.sqlite.d"

    def entries(self):
        return sorted(self.directory.glob("*/*.json")) if self.directory.is_dir() else []

    def stored(self):
        if self.BACKEND == "sqlite":
            if not self.cache.exists():
                return []
            with contextlib.closing(leaks.sqlite3.connect(self.cache)) as db:
                return [json.loads(report) for report, in db.execute("SELECT report FROM reports")]
        return [json.loads(entry.read_text())["report"] for entry in self.entries()]

    def rewrite(self, rows):
        """Replace every stored report with rows, keeping the key."""
        if self.BACKEND == "sqlite":
            with contextlib.closing(leaks.sqlite3.connect(self.cache)) as db, db:
                db.execute("UPDATE reports SET report = ?", (json.dumps(rows),))
            return
        for entry in self.entries():
            payload = json.loads(entry.read_text())
            entry.write_text(json.dumps(dict(payload, report=rows)))

    def break_store(self):
        """Put something unusable where the store lives."""
        self.cache.parent.mkdir()
        target = self.cache if self.BACKEND == "sqlite" else self.directory
        target.write_bytes(b"not a database" * 100)


class Behaviour:
    """Every cache rule, run against each backend."""

    def test_a_cached_report_skips_the_scanner_outside_any_operation(self):
        first = leaks.scan(text="SECRET-MARK", label="first")
        with patch.object(leaks.subprocess, "run", side_effect=AssertionError("must not run")):
            second = leaks.scan(text="SECRET-MARK", label="first")
        self.assertEqual(self.runs(), 1)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, first)
        self.assertEqual(self.stored(), [[{"RuleID": "synthetic", "StartLine": 1, "Fingerprint": "fp"}]])
        with leaks.reuse():
            self.assertEqual(leaks.scan(text="SECRET-MARK", label="first"), first)
        self.assertEqual(self.runs(), 1, "an operation reads the persistent cache too")

    def test_concurrent_writers_and_readers_lose_nothing(self):
        def work(worker):
            for n in range(25):
                key = digest(f"{worker}-{n}")
                leaks.store(key, [{"RuleID": key, "StartLine": n, "Fingerprint": key}])
                leaks.cached(digest(f"{(worker + 1) % 8}-{n}"))
            return [leaks.cached(digest(f"{worker}-{n}")) for n in range(25)]

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(work, range(8)))
        self.assertEqual([[rows[0]["StartLine"] for rows in result] for result in results], [list(range(25))] * 8)
        self.assertEqual(len(self.stored()), 200)

    def test_concurrent_processes_writing_one_key_leave_a_whole_report(self):
        shared = digest("shared")
        environment = {**os.environ, "PYTHONPATH": str(leaks.ROOT)}
        writers = [subprocess.Popen([sys.executable, "-c", WRITER, self.BACKEND, str(worker), shared],
                                    env=environment, cwd=self.root, stderr=subprocess.PIPE, text=True)
                   for worker in range(4)]
        for writer in writers:
            self.assertEqual(writer.wait(timeout=60), 0, writer.stderr.read())
            writer.stderr.close()
        rows = leaks.cached(shared)
        self.assertEqual(len(rows), 1)
        self.assertIn(rows[0]["StartLine"], range(4))
        self.assertEqual(len(self.stored()), 101)
        self.assertEqual([path for path in self.root.joinpath("cache").rglob("*.tmp")], [])

    def test_changed_content_is_scanned_again(self):
        leaks.scan(text="plain text")
        leaks.scan(text="plain text ")
        self.assertEqual(self.runs(), 2)
        leaks.scan(text="plain text ")
        self.assertEqual(self.runs(), 2)

    def test_changed_rules_are_scanned_again(self):
        leaks.scan(text="plain text")
        self.rules.write_bytes(self.rules.read_bytes() + b"\n# changed\n")
        leaks.scan(text="plain text")
        self.assertEqual(self.runs(), 2)
        leaks.scan(text="plain text")
        self.assertEqual(self.runs(), 2)

    def test_changed_scanner_options_are_scanned_again(self):
        leaks.scan(text="plain text")
        moved = self.root / "rules" / "gitleaks.toml"
        moved.parent.mkdir()
        moved.write_bytes(self.rules.read_bytes())
        with patch.object(leaks, "CONFIG_FILE", moved):
            leaks.scan(text="plain text")
            self.assertEqual(self.runs(), 2, "same rule bytes passed as another --config argument")
            leaks.scan(text="plain text")
        self.assertEqual(self.runs(), 2)

    def test_changed_scanner_binary_is_scanned_again(self):
        leaks.scan(text="plain text")
        info = self.scanner.stat()
        os.utime(self.scanner, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        leaks.scan(text="plain text")
        self.assertEqual(self.runs(), 2, "same bytes, new mtime")
        self.install_scanner(extra="# replaced binary\n")
        leaks.scan(text="plain text")
        self.assertEqual(self.runs(), 3)
        replacement = self.root / "gitleaks-new"
        shutil.copy2(self.scanner, replacement)
        replacement.replace(self.scanner)
        leaks.scan(text="plain text")
        self.assertEqual(self.runs(), 4, "same bytes and mtime, new inode")
        leaks.scan(text="plain text")
        self.assertEqual(self.runs(), 4)

    def test_failed_incomplete_or_malformed_scans_are_never_cached(self):
        for text in ("FAIL-MARK", "BROKEN-MARK", "MALFORMED-MARK", "EMPTY-MARK", "OBJECT-MARK"):
            with self.subTest(text=text):
                before = self.runs()
                for _ in range(2):
                    self.assertIn("publishing blocked", leaks.scan(text=text)[0])
                self.assertEqual(self.runs(), before + 2)
        self.assertEqual(self.stored(), [])
        leaks.scan(text="plain text")
        leaks.scan(text="plain text")
        self.assertEqual(self.stored(), [[]], "a complete report in the same cache is kept")

    def test_a_timed_out_scan_is_never_cached(self):
        with patch.object(leaks.subprocess, "run", side_effect=subprocess.TimeoutExpired("gitleaks", 10)):
            self.assertIn("timed out", leaks.scan(text="plain text")[0])
        self.assertEqual(self.stored(), [])
        for _ in range(2):
            self.assertEqual(leaks.scan(text="plain text"), [])
        self.assertEqual(self.runs(), 1)

    def test_a_scan_that_printed_no_report_is_never_cached(self):
        for _ in range(2):
            self.assertEqual(leaks.scan(text="SILENT-MARK"), [])
        self.assertEqual(self.runs(), 2)
        for stdout in ("", None):
            completed = subprocess.CompletedProcess(["gitleaks"], 0, stdout=stdout, stderr="")
            with self.subTest(stdout=stdout), patch.object(leaks.subprocess, "run", return_value=completed):
                self.assertEqual(leaks.scan(text="plain text"), [])
        self.assertEqual(self.stored(), [])
        self.assertEqual(leaks.scan(text="plain text"), [])
        self.assertEqual(self.runs(), 3, "a stubbed clean result must not stand in for a real scan")

    def test_waivers_and_carried_rows_apply_on_every_cached_lookup(self):
        item = self.root / "item"
        item.mkdir()
        fingerprint = leaks.scan(text="SECRET-MARK")[0].rsplit(" ", 1)[1]
        (item / "gitleaks-allow.json").write_text(json.dumps([fingerprint]))
        self.assertEqual(leaks.scan(text="SECRET-MARK", item_dir=item), [])
        self.assertEqual(leaks.scan(text="SECRET-MARK", fingerprints=[fingerprint]), [])
        self.assertEqual(leaks.scan(text="SECRET-MARK", carried=lambda row: True), [])
        self.assertEqual(len(leaks.scan(text="SECRET-MARK")), 1)
        self.assertEqual(self.runs(), 1)

    def test_the_raw_report_is_cached_before_waivers(self):
        item = self.root / "item"
        item.mkdir()
        fingerprint = hashlib.sha256(b"SECRET-MARK").hexdigest() + "fp"
        (item / "gitleaks-allow.json").write_text(json.dumps([fingerprint]))
        self.assertEqual(leaks.scan(text="SECRET-MARK", item_dir=item, carried=lambda row: False), [])
        self.assertEqual(self.stored(), [[{"RuleID": "synthetic", "StartLine": 1, "Fingerprint": "fp"}]])
        found = leaks.scan(text="SECRET-MARK")
        self.assertEqual(self.runs(), 1)
        self.assertEqual(found, [f"text: gitleaks synthetic at line 1; fingerprint {fingerprint}"])

    def test_off_bypasses_the_cache(self):
        with patch.dict(os.environ, {"FACTORY_GITLEAKS_CACHE": "off"}):
            leaks.scan(text="plain text")
            leaks.scan(text="plain text")
        self.assertEqual(self.runs(), 2)
        self.assertFalse(self.cache.parent.exists())

    def test_default_path_is_under_the_workspace(self):
        name = {"sqlite": "gitleaks-cache.sqlite", "files": "gitleaks-cache.d"}[self.BACKEND]
        with patch.dict(os.environ, {"FACTORY_GITLEAKS_CACHE": ""}):
            self.assertEqual(leaks.cache_path(), leaks.ROOT / "workspace" / "cache" / name)
        with patch.dict(os.environ, {"FACTORY_GITLEAKS_CACHE": "off"}):
            self.assertIsNone(leaks.cache_path())

    def test_a_corrupt_store_degrades_to_scanning(self):
        self.break_store()
        for _ in range(2):
            self.assertEqual(len(leaks.scan(text="SECRET-MARK")), 1)
            self.assertEqual(leaks.scan(text="plain text"), [])
        self.assertEqual(self.runs(), 4)
        self.assertIn("blocked", leaks.scan(text="FAIL-MARK")[0])

    def test_an_unusable_cache_location_degrades_to_scanning(self):
        blocker = self.root / "blocker"
        blocker.write_text("a file where the cache directory would be")
        with patch.dict(os.environ, {"FACTORY_GITLEAKS_CACHE": str(blocker / "cache.sqlite")}):
            for _ in range(2):
                self.assertEqual(len(leaks.scan(text="SECRET-MARK")), 1)
        self.assertEqual(self.runs(), 2)

    def test_a_malformed_cached_row_reads_as_a_miss(self):
        leaks.scan(text="SECRET-MARK")
        self.rewrite([{"RuleID": "synthetic"}])
        self.assertEqual(len(leaks.scan(text="SECRET-MARK")), 1)
        self.assertEqual(self.runs(), 2)
        self.assertEqual(self.stored(), [[{"RuleID": "synthetic", "StartLine": 1, "Fingerprint": "fp"}]])


class GitRanges:
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "--initial-branch=main")
        self.commit("first\n")

    def commit(self, text):
        (self.repo / "README.md").write_text(text)
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-m", "change")
        return git(self.repo, "rev-parse", "HEAD")

    def scan(self, revisions):
        return leaks.scan(repo=self.repo, revisions=revisions + " -m --no-ext-diff --no-textconv --", label="commits")

    def test_the_same_commits_are_scanned_once(self):
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.scan(head), [])
        self.assertEqual(self.scan(head), [])
        self.assertEqual(self.runs(), 1)

    def test_new_commits_or_another_range_are_scanned_again(self):
        self.scan("HEAD")
        self.commit("second\n")
        self.scan("HEAD")
        self.assertEqual(self.runs(), 2, "the same ref names new content")
        self.scan("HEAD~1..HEAD")
        self.assertEqual(self.runs(), 3)
        self.scan("HEAD")
        self.assertEqual(self.runs(), 3)

    def test_an_unreadable_range_is_not_cached(self):
        for _ in range(2):
            self.scan("no-such-revision")
        self.assertEqual(self.runs(), 2)
        self.assertEqual(self.stored(), [])


class FileCache(Behaviour, CacheFixture):
    BACKEND = "files"

    def test_a_report_is_one_json_file_named_by_its_key(self):
        leaks.scan(text="SECRET-MARK")
        [entry] = self.entries()
        payload = json.loads(entry.read_text())
        self.assertEqual(entry.name, payload["key"] + ".json")
        self.assertEqual(entry.parent.name, payload["key"][:2])
        self.assertEqual(payload["report"], [{"RuleID": "synthetic", "StartLine": 1, "Fingerprint": "fp"}])
        self.assertRegex(payload["created"], r"^\d{4}-\d\d-\d\dT")
        self.assertFalse(self.cache.exists(), "no SQLite file is made")

    def test_unreadable_or_malformed_entries_read_as_misses(self):
        leaks.scan(text="SECRET-MARK")
        [entry] = self.entries()
        key = entry.stem
        report = [{"RuleID": "synthetic", "StartLine": 1, "Fingerprint": "fp"}]
        damaged = {"not json": b"not json", "truncated": json.dumps({"key": key, "report": report}).encode()[:-5],
                   "not utf-8": b"\xff\xfe\x00", "empty": b"", "a list": json.dumps([report]).encode(),
                   "another key": json.dumps({"key": digest("other"), "report": report}).encode(),
                   "no report": json.dumps({"key": key}).encode(),
                   "nested too deeply to parse": b"[" * 200_000,
                   "a report that is not a list": json.dumps({"key": key, "report": {"rows": report}}).encode()}
        for name, content in damaged.items():
            with self.subTest(name):
                before = self.runs()
                entry.write_bytes(content)
                self.assertEqual(len(leaks.scan(text="SECRET-MARK")), 1)
                self.assertEqual(self.runs(), before + 1)
                self.assertEqual(json.loads(entry.read_text())["report"], report, "the next scan replaces it")
                self.assertEqual(len(leaks.scan(text="SECRET-MARK")), 1)
                self.assertEqual(self.runs(), before + 1)

    def test_a_directory_in_place_of_an_entry_degrades_to_scanning(self):
        leaks.scan(text="SECRET-MARK")
        [entry] = self.entries()
        entry.unlink()
        entry.mkdir()
        for _ in range(2):
            self.assertEqual(len(leaks.scan(text="SECRET-MARK")), 1)
        self.assertEqual(self.runs(), 3)
        self.assertEqual(list(entry.parent.glob("*.tmp")), [], "a failed write leaves no temporary file")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory permissions")
    def test_a_read_only_store_still_serves_hits_and_scans_misses(self):
        leaks.scan(text="SECRET-MARK")
        for path in (self.directory, *self.directory.iterdir()):
            path.chmod(0o555)
            self.addCleanup(path.chmod, 0o755)
        self.assertEqual(len(leaks.scan(text="SECRET-MARK")), 1)
        self.assertEqual(self.runs(), 1)
        for _ in range(2):
            self.assertEqual(leaks.scan(text="plain text"), [])
        self.assertEqual(self.runs(), 3)

    def test_keys_that_are_not_digests_are_neither_stored_nor_read(self):
        for key in ("../escape", "ab", digest("x").upper()):
            with self.subTest(key=key):
                leaks.store(key, [])
                self.assertIsNone(leaks.cached(key))
        self.assertFalse(self.cache.parent.exists())

    def test_a_configured_path_keeps_reports_beside_it(self):
        with patch.dict(os.environ, {"FACTORY_GITLEAKS_CACHE": str(self.root / "elsewhere" / "cache.sqlite")}):
            self.assertEqual(leaks.cache_path(), self.root / "elsewhere" / "cache.sqlite.d")
            leaks.scan(text="plain text")
            leaks.scan(text="plain text")
        self.assertEqual(self.runs(), 1)
        self.assertEqual(len(list((self.root / "elsewhere" / "cache.sqlite.d").glob("*/*.json"))), 1)


class FileGitRanges(GitRanges, CacheFixture):
    BACKEND = "files"


@unittest.skipIf(leaks.sqlite3 is None, "this interpreter has no sqlite3")
class SqliteCache(Behaviour, CacheFixture):
    BACKEND = "sqlite"

    def test_the_cache_is_created_in_wal_mode(self):
        leaks.scan(text="plain text")
        with contextlib.closing(leaks.sqlite3.connect(self.cache)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertFalse(self.directory.exists(), "no file store is made")

    def test_a_busy_error_without_a_name_degrades_to_scanning(self):
        connect = leaks.sqlite3.connect

        class Nameless:
            def __init__(self, *args, **kwargs):
                self.db = connect(*args, **kwargs)

            def execute(self, sql, *args):
                if "journal_mode" in sql:
                    raise leaks.sqlite3.OperationalError("database is locked")
                return self.db.execute(sql, *args)

            def close(self):
                self.db.close()

        with patch.object(leaks.sqlite3, "connect", Nameless):
            for _ in range(2):
                self.assertEqual(len(leaks.scan(text="SECRET-MARK")), 1)
        self.assertEqual(self.runs(), 2)



@unittest.skipIf(leaks.sqlite3 is None, "this interpreter has no sqlite3")
class SqliteGitRanges(GitRanges, CacheFixture):
    BACKEND = "sqlite"


class BackendChoice(CacheFixture):
    BACKEND = None

    def test_an_interpreter_without_sqlite3_uses_the_file_store(self):
        with patch.object(leaks, "sqlite3", None):
            self.assertEqual(leaks.backend(), "files")
            for _ in range(2):
                self.assertEqual(len(leaks.scan(text="SECRET-MARK")), 1)
        self.assertEqual(self.runs(), 1)
        self.assertFalse(self.cache.exists())
        self.assertEqual(len(list(self.directory.glob("*/*.json"))), 1)

    @unittest.skipIf(leaks.sqlite3 is None, "this interpreter has no sqlite3")
    def test_an_interpreter_with_sqlite3_uses_sqlite(self):
        self.assertEqual(leaks.backend(), "sqlite")
        self.assertEqual(leaks.cache_path(), self.cache)

    def test_the_module_imports_without_sqlite3(self):
        program = ("import sys\nsys.modules['sqlite3'] = None\nfrom factory.core import leaks\n"
                   "assert leaks.sqlite3 is None\nprint(leaks.backend(), leaks.cache_path())")
        result = subprocess.run([sys.executable, "-c", program], cwd=self.root, capture_output=True, text=True,
                                env={**os.environ, "PYTHONPATH": str(leaks.ROOT)}, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ["files", str(self.directory)])


class TestIsolation(unittest.TestCase):
    """Tests never read or write the production cache."""

    def test_isolated_config_turns_the_cache_off(self):
        from support import isolated_config

        with patch.dict(os.environ, {"FACTORY_GITLEAKS_CACHE": "/somewhere/cache.sqlite"}):
            with isolated_config():
                self.assertEqual(os.environ["FACTORY_GITLEAKS_CACHE"], "off")
                self.assertIsNone(leaks.cache_path())
            self.assertEqual(os.environ["FACTORY_GITLEAKS_CACHE"], "/somewhere/cache.sqlite")

    def test_suite_workers_run_with_the_cache_off_unless_a_path_was_chosen(self):
        import run_suite

        for value, expected in ((None, "off"), ("", "off"), ("/somewhere/cache.sqlite", "/somewhere/cache.sqlite"),
                                ("off", "off")):
            with self.subTest(value=value):
                seen = {}

                def worker(command, **kwargs):
                    seen.update(kwargs["env"])
                    return subprocess.CompletedProcess(command, 0, stdout="")

                environment = {k: v for k, v in os.environ.items() if k != "FACTORY_GITLEAKS_CACHE"}
                if value is not None:
                    environment["FACTORY_GITLEAKS_CACHE"] = value
                with patch.dict(os.environ, environment, clear=True), \
                        patch.object(run_suite.subprocess, "run", worker):
                    run_suite.run_module("0", ["test_fixture.Cases.test_one"], leaks.ROOT)
                self.assertEqual(seen["FACTORY_GITLEAKS_CACHE"], expected)


@unittest.skipUnless(shutil.which("gitleaks"), "needs gitleaks")
class RealScanner(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = pathlib.Path(temporary.name)
        environment = patch.dict(os.environ, {"FACTORY_GITLEAKS_CACHE": str(self.root / "cache.sqlite")})
        environment.start()
        self.addCleanup(environment.stop)

    def test_a_cached_real_report_matches_a_fresh_one(self):
        token = "ghp_" + "".join("aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dF3hJ5"[i] for i in range(36))
        text = f"value = '{token}'\n"
        with patch.dict(os.environ, {"FACTORY_GITLEAKS_CACHE": "off"}):
            fresh = leaks.scan(text=text, label="content")
        self.assertTrue(fresh, "the real scanner should report the synthetic token")
        self.assertEqual(leaks.scan(text=text, label="content"), fresh)
        with patch.object(leaks.subprocess, "run", side_effect=AssertionError("must not run")):
            self.assertEqual(leaks.scan(text=text, label="content"), fresh)

    def test_the_digest_reads_the_patch_stream_gitleaks_reads(self):
        repo = self.root / "repo"
        repo.mkdir()
        git(repo, "init", "--initial-branch=main")
        (repo / "README.md").write_text("first\n")
        git(repo, "add", "README.md")
        git(repo, "commit", "-m", "change")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        calls = self.root / "git-calls"
        (bin_dir / "git").write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\nexec "{shutil.which("git")}" "$@"\n')
        (bin_dir / "git").chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
            self.assertEqual(leaks.scan(repo=repo, revisions="HEAD -m --no-ext-diff --no-textconv --"), [])
        logs = [line for line in calls.read_text().splitlines() if " log " in line]
        self.assertEqual(len(logs), 2, logs)
        self.assertEqual(logs[0], logs[1])


if __name__ == "__main__":
    unittest.main()
