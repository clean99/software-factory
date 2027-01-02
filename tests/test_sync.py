"""Local record generation and destination receipt contracts."""
import argparse
import concurrent.futures
import datetime as dt
import hashlib
import io
import json
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from support import setup_module
from factory import cli, util
from factory.core import clones, ledger
from factory.oss import profile_readme, retro, sync
from factory.util import CONFIG, write_json

AT = dt.datetime(2026, 11, 10, 12, tzinfo=dt.timezone.utc)
RECEIPT = {"at": AT.isoformat(), "ref": "checked", "sha256": "a" * 64}


def setUpModule():
    setup_module(unittest)


def row(number=1, repo="alpha/core", status="merged", **fields):
    return {"repo": repo, "number": number, "url": f"https://github.com/{repo}/pull/{number}",
            "status": status, "submitted_at": "2026-11-01T12:00:00Z", **fields}


PAGE = "\n".join(("# Personal heading", "", profile_readme.PORTFOLIO_START, "Old card", profile_readme.PORTFOLIO_END, "",
                  "Personal introduction.", "", profile_readme.START, "Old list", profile_readme.END, "", "Writing stays.", ""))


class Workspace(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.ledger_path = self.root / "prs.json"
        write_json(self.ledger_path, [])
        self.highlights = self.root / 'lines/oss/profile-highlights.json'
        self.highlights.parent.mkdir(parents=True)
        write_json(self.highlights, {"top": 5})
        for mocker in (patch.dict(CONFIG, {"ledger_file": str(self.ledger_path), "repos_dir": str(self.root / "repos")}),
                       patch.object(clones, "ensure_repo", side_effect=AssertionError("unexpected clone restore")),
                       patch.object(sync, "ROOT", self.root),
                       patch.object(profile_readme, "ROOT", self.root),
                       patch.object(sync, "now", return_value=AT),
                       patch.object(util, "run", side_effect=AssertionError("subprocess")),
                       patch.object(retro, "gh_json", side_effect=AssertionError("network")),
                       patch.object(profile_readme, "gh_json", side_effect=AssertionError("network"))):
            mocker.start()
            self.addCleanup(mocker.stop)
        if not hasattr(ledger, "update_fields"):
            def update(url, **fields):
                rows = ledger.load()
                current = ledger.find(rows, url)
                current.update(fields)
                write_json(self.ledger_path, rows)
                return current
            mocker = patch.object(ledger, "update_fields", side_effect=update, create=True)
            mocker.start()
            self.addCleanup(mocker.stop)

    def save(self, rows):
        write_json(self.ledger_path, rows)

    def cli(self, *argv, expected_code=0):
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(required=True)
        sync.register(sub)
        args = parser.parse_args(["sync", *argv])
        out, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(errors):
            result = args.fn(args)
        self.assertEqual(result, expected_code, errors.getvalue())
        return out.getvalue()

    def item(self, name, text):
        path = self.root / "runs" / name
        path.mkdir(parents=True, exist_ok=True)
        (path / "pr.md").write_text(text)
        (path / "item.json").write_text('{"status": "submitted", "title": "not the PR title"}')
        return str(path)


class Receipts(Workspace):
    def test_status_lists_merged_only_and_unverified_last(self):
        legacy = row(1, recorded_at="2026-11-02T00:00:00Z")
        missing = row(2)
        deferred = row(3, records={"teach": {"deferred": "later", "at": "today"}, "notebook": RECEIPT})
        done = row(4, records={d: RECEIPT for d in sync.DESTINATIONS})
        self.save([legacy, done, missing, deferred, row(5, status="closed"), row(6, status="submitted")])
        result = json.loads(self.cli("status"))
        self.assertEqual(result["teach"], [missing["url"], deferred["url"], legacy["url"]])
        self.assertEqual(result["notebook"], [missing["url"], legacy["url"]])
        self.assertEqual(set(result), set(sync.DESTINATIONS))
        self.assertTrue(sync.complete(done))
        for r in (legacy, missing, deferred):
            self.assertFalse(sync.complete(r))
        self.assertNotIn("records", ledger.load()[0])

    def test_a_change_that_was_carried_over_is_owed_and_counted_like_a_merge(self):
        """The board counted 249 accepted pull requests and these records 246 (2027-01-02)."""
        adopted = row(5, status="closed", merged_at=None, closed_at="2026-11-03T00:00:00Z", adopted_in="https://github.com/o/r/commit/abc")
        self.save([row(4), adopted, row(6, status="closed", adopted_in=None)])
        self.assertIn(adopted["url"], sync.status()["notebook"])
        rows = list(map(ledger.counted, ledger.load()))
        self.assertEqual((sync.counts(rows)["merged"], sync.counts(rows)["closed"]), (2, 1))
        sync.write_notebook(self.root / "out")
        self.assertIn("2 merged / 0 open / 1 closed", "".join(path.read_text() for path in (self.root / "out").glob("*.md")))
        note = self.root / "note.md"
        note.write_text(adopted["url"] + "\n")
        self.assertEqual([entry["url"] for entry in sync.mark("teach", file=note)["marked"]], [adopted["url"]])

    def test_real_receipts_need_fields_and_deferred_is_not_complete(self):
        for receipt in ({}, {"at": "today"}, {"at": "today", "ref": "checked"},
                        {**RECEIPT, "deferred": "later"}, {**RECEIPT, "unverified": True}, None):
            self.assertFalse(sync.real_receipt(receipt))
        for digest in ("", "a" * 63, "a" * 65, "g" * 64, "a" * 64 + "\n", None, 123):
            with self.subTest(digest=digest):
                self.assertFalse(sync.real_receipt({**RECEIPT, "sha256": digest}))
        self.assertTrue(sync.real_receipt(RECEIPT))
        self.assertTrue(sync.real_receipt({**RECEIPT, "sha256": "B" * 64}))
        self.assertEqual(sync.records(row(records={}, recorded_at="old")), {})

    def test_malformed_destination_receipts_remain_owed(self):
        self.save([row(1, records={"teach": None}), row(2, records={"teach": "not a receipt"})])
        self.assertEqual(sync.status()["teach"], [row(1)["url"], row(2)["url"]])
        self.assertTrue(all(not sync.complete(r) for r in ledger.load()))

    def test_mark_migrates_other_legacy_receipts_and_preserves_owner_fields(self):
        r = row(recorded_at="old", notes="keep", adopted_in="upstream")
        self.save([r])
        path = self.root / "README.md"
        content = (r["url"] + "\r\nKeep \\ literal text.\r\n").encode()
        path.write_bytes(content)
        result = json.loads(self.cli("mark", "teach", r["url"], "--file", str(path), "--ref", "revision-3"))
        self.assertEqual(set(result), {"at", "ref", "sha256"})
        self.assertEqual(result["ref"], "revision-3")
        self.assertEqual(result["sha256"], hashlib.sha256(content).hexdigest())
        current = ledger.load()[0]
        self.assertEqual(current["notes"], "keep")
        self.assertEqual(current["adopted_in"], "upstream")
        self.assertEqual(current["records"]["notebook"], {"at": "old", "unverified": True})
        self.assertNotIn(r["url"], sync.status()["teach"])
        self.cli("mark", "notebook", r["url"], "--deferred", "connector unavailable")
        self.assertEqual(ledger.load()[0]["records"]["notebook"]["deferred"], "connector unavailable")
        self.assertIn(r["url"], sync.status()["notebook"])

    def test_concurrent_marks_preserve_all_destinations(self):
        r = row(recorded_at="old")
        self.save([r])
        path = self.root / "destination.md"
        path.write_text(r["url"])
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda dest: sync.mark(dest, r["url"], file=path, ref=dest), sync.DESTINATIONS))
        self.assertTrue(sync.complete(ledger.load()[0]))
        self.assertEqual({d: receipt["ref"] for d, receipt in ledger.load()[0]["records"].items()},
                         {d: d for d in sync.DESTINATIONS})

    def test_mark_requires_read_back_text_and_rejects_caller_hashes(self):
        self.save([row()])
        path = self.root / "destination.md"
        path.write_text(row()["url"])
        for argv in (("teach", row()["url"], "--ref", "revision"),
                     ("teach", row()["url"], "--file", str(path), "--sha256", "a" * 64),
                     ("notebook", row()["url"], "--deferred", " "),
                     ("notebook", "--deferred", "later"),
                     ("teach", row()["url"], "--deferred", "later"),
                     ("notebook", row()["url"], "--deferred", "later", "--ref", "revision"),
                     ("notebook", row()["url"], "--deferred", "later", "--file", str(path))):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                self.cli("mark", *argv)
        self.assertNotIn("records", ledger.load()[0])

    def test_explicit_mark_refuses_missing_pr_or_absent_mention_without_writes(self):
        self.save([row()])
        path = self.root / "destination.md"
        before = self.ledger_path.read_bytes()
        for content in ("alpha/core #10", "beta/kit #1", "xalpha/core #1", "No PR here"):
            path.write_text(content)
            with self.subTest(content=content), self.assertRaisesRegex(SystemExit, "does not mention.*--file"):
                self.cli("mark", "teach", row()["url"], "--file", str(path))
            self.assertEqual(self.ledger_path.read_bytes(), before)
        path.write_text(row()["url"])
        with self.assertRaisesRegex(SystemExit, "not in the ledger"):
            self.cli("mark", "teach", row(99)["url"], "--file", str(path))
        with self.assertRaisesRegex(SystemExit, "does not exist"):
            self.cli("mark", "teach", row()["url"], "--file", str(self.root / "missing"))
        self.assertEqual(self.ledger_path.read_bytes(), before)

    def test_mark_matches_aliases_and_defaults_ref_to_the_matching_filename(self):
        current = row(7, "facebook/lexical")
        self.save([current])
        folder = self.root / "read-back"
        folder.mkdir()
        (folder / "first.md").write_text("No PR here")
        path = folder / "note.txt"
        path.write_text("meta/lexical #7")
        result = json.loads(self.cli("mark", "notebook", current["url"], "--file", str(folder)))
        self.assertEqual(result["ref"], path.name)
        self.assertEqual(result["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_batch_marks_only_mentioned_merged_prs_still_owed(self):
        rows = [row(1, records={"notebook": RECEIPT}), row(2, recorded_at="old"), row(3),
                row(4, records={"teach": RECEIPT}), row(5, status="submitted"), row(6, status="closed"),
                row(7, records={"teach": {**RECEIPT, "sha256": ""}})]
        self.save(rows)
        folder = self.root / "read-back"
        folder.mkdir()
        (folder / "ignored.json").write_text("alpha/core #3")
        (folder / "first.md").write_text("alpha/core #1\nalpha/core #4\nalpha/core #5\nalpha/core #6")
        nested = folder / "nested"
        nested.mkdir()
        (nested / "second.txt").write_text("alpha/core #2\nalpha/core #7")
        result = json.loads(self.cli("mark", "teach", "--file", str(folder), expected_code=1))
        self.assertEqual(result["missing"], [rows[2]["url"]])
        self.assertEqual([entry["url"] for entry in result["marked"]], [rows[i]["url"] for i in (0, 1, 6)])
        saved = ledger.load()
        for index, path in ((0, folder / "first.md"), (1, nested / "second.txt"), (6, nested / "second.txt")):
            receipt = saved[index]["records"]["teach"]
            self.assertEqual(receipt["ref"], path.name)
            self.assertEqual(receipt["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(saved[0]["records"]["notebook"], RECEIPT)
        self.assertEqual(saved[2:6], rows[2:6])
        self.assertEqual(sync.status()["teach"], [rows[2]["url"]])
        before = self.ledger_path.read_bytes()
        second = json.loads(self.cli("mark", "teach", "--file", str(folder), expected_code=1))
        self.assertEqual(second, {"marked": [], "missing": [rows[2]["url"]]})
        self.assertEqual(self.ledger_path.read_bytes(), before)

    def test_partial_batch_returns_failure_with_repairs_and_keeps_saved_receipts(self):
        rows = [row(7, "facebook/lexical"), row(8, "meta/lexical"), row(7, "meta/lexical"), row(21, "beta/kit")]
        path = self.root / "read back.txt"
        path.write_text(rows[-1]["url"] + "\n")
        for destination in sync.DESTINATIONS:
            with self.subTest(destination=destination):
                self.save(rows)
                out, errors = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(errors):
                    code = cli.main(["sync", "mark", destination, "--file", str(path)])
                result = json.loads(out.getvalue())
                self.assertEqual(result["missing"], [r["url"] for r in rows[:-1]])
                self.assertEqual([r["url"] for r in result["marked"]], [rows[-1]["url"]])
                saved = ledger.load()
                self.assertEqual(saved[:-1], rows[:-1])
                self.assertEqual(saved[-1]["records"][destination]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
                self.assertEqual(code, 1)
                messages = errors.getvalue().splitlines()
                self.assertEqual(len(messages), len(result["missing"]))
                for current, message in zip(rows[:-1], messages):
                    self.assertIn(current["url"], message)
                    self.assertIn(f'meta/lexical #{current["number"]}', message)
                    self.assertIn("on one line", message)
                path.write_text("\n".join(r["url"] for r in rows))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as complete_errors:
                    code = cli.main(["sync", "mark", destination, "--file", str(path)])
                self.assertEqual(code, 0)
                self.assertEqual(complete_errors.getvalue(), "")
                self.assertEqual(sync.status()[destination], [])
                path.write_text(rows[-1]["url"] + "\n")

    def test_batch_mark_requires_all_source_text_readable_before_writing(self):
        self.save([row()])
        folder = self.root / "read-back"
        folder.mkdir()
        (folder / "first.md").write_text(row()["url"])
        (folder / "second.txt").write_bytes(b"\xff")
        before = self.ledger_path.read_bytes()
        with self.assertRaises(SystemExit):
            self.cli("mark", "notebook", "--file", str(folder))
        self.assertEqual(self.ledger_path.read_bytes(), before)


class Mentions(Workspace):
    def test_numbers_belong_to_the_nearest_preceding_repo_on_the_same_line(self):
        cases = {
            "alpha/core #7": {7},
            "alpha/core#7": {7},
            "| alpha/core | #7 | merged |": {7},
            "2026-11-10 alpha/core merged: #7, #8": {7, 8},
            "Recorded: beta/kit #7; alpha/core #8.": {8},
            "alpha/core #7; beta/kit #8": {7},
            "alpha/core\n#7": set(),
            "#7 alpha/core": set(),
            "| #7 | alpha/core |": set(),
            "alpha/core #70": set(),
            "alpha/core #7more": set(),
            "alpha/core #7_draft": set(),
            "alpha/core #7.": {7},
            "alpha/core (#7)": {7},
            "ALPHA/CORE merged: #7": {7},
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                actual = {n for n in (7, 8) if sync.mentioned(text, row(n))}
                self.assertEqual(actual, expected)

    def test_pull_urls_and_repo_tokens_do_not_match_paths_or_issues(self):
        for text in ("[PR](https://github.com/alpha/core/pull/7)",
                     "https://github.com/ALPHA/CORE/pull/7/files",
                     "https://github.com/alpha/core/pull/7?diff=split",
                     "https://github.com/alpha/core/pull/7#discussion"):
            with self.subTest(text=text):
                self.assertTrue(sync.mentioned(text, row(7)))
        for text in ("https://github.com/alpha/core/pull/70", "https://github.com/alpha/core/pull/7oops",
                     "https://github.com/alpha/core/issues/7", "xalpha/core #7", "alpha/core-tools #7",
                     "path/alpha/core #7", "alpha/core/path #7", "https://alpha/core#7",
                     "https://example.test/?repo=alpha/core#7",
                     "https://example.test/github.com/alpha/core/pull/7"):
            with self.subTest(text=text):
                self.assertFalse(sync.mentioned(text, row(7)))

    def test_former_and_current_repo_names_match_in_both_directions(self):
        for repo in ("facebook/lexical", "META/LEXICAL"):
            for name in ("FACEBOOK/LEXICAL", "meta/lexical"):
                for text in (f"{name} merged: #7, #8", f"https://github.com/{name}/pull/7"):
                    with self.subTest(repo=repo, text=text):
                        self.assertTrue(sync.mentioned(text, row(7, repo)))

    def test_adjacent_references_cannot_discharge_a_different_pr(self):
        target = row(7)
        others = [row(7, "beta/kit"), row(8)]
        path = self.root / "read-back.txt"
        for text in ("Recorded: beta/kit #7; alpha/core #8.", "beta/kit #7, alpha/core #8",
                     "| beta/kit | #7 | alpha/core | #8 |"):
            path.write_text(text)
            for destination in sync.DESTINATIONS:
                with self.subTest(text=text, destination=destination):
                    self.save([target, *others])
                    before = self.ledger_path.read_bytes()
                    with self.assertRaisesRegex(SystemExit, "does not mention"):
                        self.cli("mark", destination, target["url"], "--file", str(path))
                    self.assertEqual(self.ledger_path.read_bytes(), before)
                    result = json.loads(self.cli("mark", destination, "--file", str(path), expected_code=1))
                    self.assertEqual(result["missing"], [target["url"]])
                    self.assertEqual({r["url"] for r in result["marked"]}, {r["url"] for r in others})
                    self.assertFalse(sync.complete(ledger.find(ledger.load(), target["url"])))
                    self.assertEqual(sync.status()[destination], [target["url"]])


class Profile(Workspace):
    def test_table_links_each_project_and_its_merged_pull_requests_with_the_latest_rank(self):
        rows = [row(n, repo) for repo, count in (("alpha/core", 3), ("beta/kit", 2), ("meta/lexical", 2), ("gamma/lib", 1)) for n in range(1, count + 1)]
        rows += [row(9, "alpha/core", "closed"), row(1, "fixture-owner/tool"), *(row(n, "fixture-owner/other") for n in range(1, 9))]
        history = self.ledger_path.with_name("influence.jsonl")
        latest = {"at": "2026-11-20T12:00:00Z", "repos": [{"repo": "alpha/core", "rank": 7, "contributors_seen": 344},
                                                          {"repo": "facebook/lexical", "rank": 28, "contributors_seen": 428},
                                                          {"repo": "beta/kit", "rank": None, "contributors_seen": 12}]}
        history.write_text(json.dumps({"at": "2026-11-19", "repos": []}) + "\n" + json.dumps(latest) + "\n\n")
        write_json(self.highlights, {"top": 3, "labels": {"alpha/core": "Alpha", "meta/lexical": "Lexical"}})
        text = profile_readme.top_projects(rows, "fixture-owner")
        self.assertEqual(text.splitlines()[:7], [
            "### Top 3 projects I contribute to", "",
            "| Project | Pull requests | Contributor rank |", "| --- | --- | --- |",
            "| [**Alpha**](https://github.com/alpha/core) | [3 merged](https://github.com/alpha/core/pulls?q=is%3Apr+author%3Afixture-owner+is%3Amerged) | 7th of 344 |",
            "| [**kit**](https://github.com/beta/kit) | [2 merged](https://github.com/beta/kit/pulls?q=is%3Apr+author%3Afixture-owner+is%3Amerged) |  |",
            "| [**Lexical**](https://github.com/meta/lexical) | [2 merged](https://github.com/meta/lexical/pulls?q=is%3Apr+author%3Afixture-owner+is%3Amerged) | 28th of 428 |"])
        self.assertIn("contributor list, 2026-11-20.", text)
        self.assertIn("(https://github.com/search?type=pullrequests&q=author%3Afixture-owner+is%3Apr+is%3Amerged)", text)

    def test_table_without_a_usable_rank_has_two_columns(self):
        rows = [row(1), row(2, "facebook/lexical"), row(2, "meta/lexical")]
        for reading in (None, {"at": "0001-01-01T00:00:00+14:00", "repos": [{"repo": "alpha/core", "rank": 1, "contributors_seen": 2}]}, {"at": "bad", "repos": [{"repo": "alpha/core", "rank": 1, "contributors_seen": 2}]},
                        {"at": "2026-11-20", "repos": [{"repo": "alpha/core", "rank": 9, "contributors_seen": 2}]}):
            with self.subTest(reading=reading):
                if reading:
                    self.ledger_path.with_name("influence.jsonl").write_text(json.dumps(reading))
                text = profile_readme.top_projects(rows, "fixture-owner")
                self.assertIn("| Project | Pull requests |\n| --- | --- |\n| [**core**]", text)
                self.assertIn("### Top 2 projects", text)
                self.assertEqual(text.count("1 merged"), 2)
                self.assertNotIn("ank", text)
        self.assertEqual(profile_readme.top_projects([row(1, status="closed")], "fixture-owner"), "")

    def test_settings_and_influence_files_report_what_is_wrong(self):
        for bad in ([], {}, {"top": 0}, {"top": True}, {"top": 5, "labels": []}, {"top": 5, "labels": {"Alpha/Core": "Core"}},
                    {"top": 5, "labels": {"alpha/core": ""}}, {"top": 5, "labels": {"alpha/core": 5}}, {"top": 5, "labels": {"alpha/core": "A | B"}},
                    {"top": 5, "labels": {"alpha/core": "A\nB"}}):
            write_json(self.highlights, bad)
            with self.subTest(settings=bad), self.assertRaisesRegex(ValueError, "profile-highlights.json"):
                profile_readme.load_settings()
        self.highlights.unlink()
        with self.assertRaisesRegex(ValueError, "cannot read lines/oss/profile-highlights.json"):
            profile_readme.load_settings()
        self.ledger_path.with_name("influence.jsonl").write_text("[]")
        with self.assertRaisesRegex(ValueError, "repos list"):
            profile_readme.load_influence()

    def test_profile_diffs_then_writes_only_between_the_markers(self):
        self.save([row()])
        path = self.root / "profile.md"
        path.write_text(PAGE)
        diff = self.cli("profile", "--readme", str(path))
        self.assertIn("-Old list", diff)
        self.assertIn("+### Top 1 projects", diff)
        self.assertEqual(path.read_text(), PAGE)
        self.cli("profile", "--readme", str(path), "--write")
        updated = path.read_text()
        for start, end in ((profile_readme.PORTFOLIO_START, profile_readme.PORTFOLIO_END), (profile_readme.START, profile_readme.END)):
            self.assertEqual(updated.split(start)[0].split(">")[-1], PAGE.split(start)[0].split(">")[-1])
            self.assertEqual(updated.split(end)[1].split("<")[0], PAGE.split(end)[1].split("<")[0])
        self.assertTrue(profile_readme.check(updated, "fixture-owner")["ok"])
        self.assertEqual(self.cli("profile", "--readme", str(path)), "")
        self.assertNotIn("records", ledger.load()[0])

    def test_missing_or_invalid_markers_are_refused(self):
        self.save([row()])
        path = self.root / "profile.md"
        for text, why in (("# Profile\n", "add <!-- factory:portfolio:start -->"), (PAGE.replace(profile_readme.END, ""), "one ordered pair"),
                          (PAGE.replace(profile_readme.START, profile_readme.START * 2), "one ordered pair")):
            path.write_text(text)
            with self.subTest(text=text), self.assertRaisesRegex(SystemExit, why):
                self.cli("profile", "--readme", str(path), "--write")
            self.assertEqual(path.read_text(), text)

    def test_ordinals_include_teens(self):
        self.assertEqual([profile_readme.ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21)],
                         ['1st', '2nd', '3rd', '4th', '11th', '12th', '13th', '21st'])

    def test_profile_restores_missing_default_checkout_for_diff_and_write(self):
        self.save([row()])
        repo = f"{CONFIG['github_user']}/{CONFIG['github_user']}"
        original = PAGE
        for explicit in (False, True):
            for write in (False, True):
                with self.subTest(explicit=explicit, write=write):
                    checkout = util.clone_dir(repo)
                    path = checkout / "README.md"

                    def restore(name):
                        checkout.mkdir(parents=True)
                        path.write_text(original)
                        return checkout

                    args = ["--readme", str(path)] if explicit else []
                    if write:
                        args.append("--write")
                    with patch.object(clones, "ensure_repo", side_effect=restore) as ensure:
                        output = self.cli("profile", *args)
                        self.assertIn(str(path) if write else "+### Top 1 projects", output)
                        if write:
                            self.assertIn("Personal introduction.", path.read_text())
                            self.assertTrue(profile_readme.check(path.read_text(), CONFIG["github_user"])["ok"])
                        else:
                            self.assertEqual(path.read_text(), original)
                        self.cli("profile", *args)
                        ensure.assert_called_once_with(repo)
                    self.assertNotIn("records", ledger.load()[0])
                    path.unlink()
                    checkout.rmdir()

    def test_profile_missing_custom_readme_does_not_restore(self):
        path = self.root / "custom" / "README.md"
        with self.assertRaisesRegex(SystemExit, "cannot read --readme"):
            self.cli("profile", "--readme", str(path), "--write")
        self.assertFalse(path.exists())

    def test_profile_missing_readme_in_existing_checkout_does_not_restore(self):
        checkout = util.clone_dir(f"{CONFIG['github_user']}/{CONFIG['github_user']}")
        checkout.mkdir(parents=True)
        with self.assertRaisesRegex(SystemExit, "cannot read --readme"):
            self.cli("profile", "--write")
        self.assertEqual(list(checkout.iterdir()), [])

    def test_profile_restore_failure_returns_cli_error(self):
        with patch.object(clones, "ensure_repo", side_effect=util.CommandError("origin unavailable")), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as errors:
            code = cli.main(["sync", "profile", "--write"])
        self.assertEqual(code, 3)
        self.assertIn("origin unavailable", errors.getvalue())
        self.assertEqual(out.getvalue(), "")
        self.assertFalse(util.clone_dir(f"{CONFIG['github_user']}/{CONFIG['github_user']}").exists())


class Interview(Workspace):
    def test_tables_use_ledger_status_item_title_and_existing_renamed_files(self):
        item = self.item("lexical", "# Keep | literal \\ values\n\nPR body")
        rows = [row(7, "facebook/lexical", item=item, merged_at="2026-11-02T03:00:00Z"),
                row(8, "meta/lexical", status="ci-failing"), row(9, "meta/lexical", status="closed")]
        directory = self.root / "docs/interview"
        folder = directory / "facebook__lexical"
        folder.mkdir(parents=True)
        (folder / "guide.md").write_text("Untouched teaching text")
        (folder / "handover.txt").write_text("Untouched handover")
        index, contributions = sync.render_interview(rows, directory)
        self.assertIn("| meta/lexical | 1 | 1 | 1 |", index)
        self.assertIn("facebook__lexical/guide.md", index)
        self.assertIn("facebook__lexical/handover.txt", index)
        self.assertNotIn("interview.md", index)
        self.assertIn("| #7 | Keep \\| literal \\\\ values | merged | 2026-11-01T12:00:00Z | 2026-11-02T03:00:00Z |", contributions)
        self.assertIn("| #8 |  | ci-failing |", contributions)
        self.assertNotIn("not the PR title", contributions)
        self.assertEqual(contributions.count("## meta/lexical"), 1)

    def test_interview_dry_run_and_idempotent_write_preserve_manual_text(self):
        self.save([row(item=self.item("alpha", "Fix results\n"))])
        directory = self.root / "docs/interview"
        directory.mkdir(parents=True)
        readme = directory / "README.md"
        before, after = "# Index\n\n", "\n\nManual historical table and \\| escapes.\n"
        readme.write_text(before + sync.INDEX_START + "\nold\n" + sync.INDEX_END + after)
        self.assertIn("Contribution records", self.cli("interview"))
        self.assertFalse((directory / "CONTRIBUTIONS.md").exists())
        self.cli("interview", "--write")
        self.assertTrue(readme.read_text().startswith(before))
        self.assertTrue(readme.read_text().endswith(after))
        self.assertEqual(self.cli("interview"), "")
        self.assertNotIn("records", ledger.load()[0])


class Notebook(Workspace):
    def test_status_and_events_are_derived_without_sending_or_marking(self):
        merged = row(1, merged_at="2026-11-09T00:00:00Z", item=self.item("merge", "# Keep results\n"))
        closed = row(2, status="closed", closed_at="2026-11-08T23:00:00Z", notes="Provider rejection")
        old = row(3, merged_at="2026-10-01T00:00:00Z", records={"notebook": RECEIPT})
        opened = row(4, status="ci-failing")
        observed = row(5, status="closed", last_check="2026-11-07T01:00:00Z")
        self.save([merged, closed, old, opened, observed])
        output = self.root / "out"
        self.cli("notebook", "--out", str(output))
        text = (output / "status.md").read_text()
        events = [json.loads(line) for line in (output / "events.jsonl").read_text().splitlines()]
        self.assertLessEqual(len(text), 6000)
        self.assertIn("alpha/core: 2 merged / 1 open / 2 closed", text)
        self.assertIn("alpha/core #4 (9d)", text)
        self.assertIn("2026-11-09 alpha/core merged: #1", text)
        self.assertNotIn("#3", text)
        self.assertEqual({e["number"] for e in events}, {1, 2, 5})
        self.assertEqual(next(e for e in events if e["number"] == 1)["title"], "Keep results")
        self.assertEqual(next(e for e in events if e["number"] == 5)["date"], observed["last_check"])
        self.assertNotIn("records", ledger.load()[0])
        self.cli("notebook", "--out", str(output))
        self.assertEqual(len((output / "events.jsonl").read_text().splitlines()), 3)

    def test_large_status_stays_bounded_and_outbox_keeps_all_owed_events(self):
        rows = [row(n, repo=f"owner/project-{n}", status="closed" if n % 2 else "submitted",
                    last_check="2026-11-09T00:00:00Z") for n in range(1000)]
        text, events = sync.notebook(rows, AT)
        self.assertLessEqual(len(text), 6000)
        self.assertIn("1000 PRs: 0 merged / 500 open / 500 closed", text)
        self.assertIn("omitted", text)
        self.assertEqual(len(events), 500)
        self.assertTrue(all(e["status"] == "closed" for e in events))

    def test_old_undated_and_unverified_merged_prs_stay_in_the_status_note(self):
        rows = [row(7, merged_at="2026-09-01T00:00:00Z"), row(8), row(9, recorded_at="old"),
                row(10, records={"notebook": {**RECEIPT, "deferred": "retry"}}),
                row(11, records={"notebook": {**RECEIPT, "sha256": ""}})]
        text, events = sync.notebook(rows, AT)
        for current in rows:
            with self.subTest(number=current["number"]):
                self.assertTrue(sync.mentioned(text, current))
        self.assertEqual(len(events), len(rows))
        self.assertLessEqual(len(text), 6000)

    def test_pending_receipts_take_priority_over_the_status_size_target(self):
        rows = [row(n, merged_at="2026-09-01T00:00:00Z") for n in range(1, 1201)]
        text, events = sync.notebook(rows, AT)
        for current in rows:
            self.assertTrue(sync.mentioned(text, current), current["number"])
        self.assertEqual(len(events), len(rows))
        self.assertNotIn("## Repositories", text)
        self.assertNotIn("## Last 14 days", text)

    def test_status_drops_oldest_recorded_merges_before_newer_ones(self):
        rows = [row(n, repo=f"owner/project-{n:03d}", merged_at=f"2026-11-{2 + n % 8:02d}T00:00:00Z",
                    records={"notebook": RECEIPT}) for n in range(150)]
        owed = row(999, "pending/older", merged_at="2026-09-01T00:00:00Z")
        text, _ = sync.notebook([*rows, owed], AT)
        self.assertLessEqual(len(text), 6000)
        self.assertIn("omitted", text)
        self.assertTrue(sync.mentioned(text, owed))
        self.assertIn("2026-11-09 owner/project-", text)
        self.assertNotIn("2026-11-02 owner/project-", text)

    def test_deferred_and_unverified_events_remain_owed(self):
        rows = [row(1, recorded_at="old"), row(2, records={"notebook": {"deferred": "later"}}),
                row(3, status="closed", records={"notebook": RECEIPT})]
        text, events = sync.notebook(rows, AT)
        self.assertEqual([e["number"] for e in events], [1, 2])
        self.assertTrue(all(e["date"] is None for e in events))
        self.assertNotIn("1970", text)


class Audit(Workspace):
    def test_audit_checks_only_unverified_and_skips_unsupplied_destinations(self):
        rows = [row(7, "facebook/lexical", recorded_at="old"), row(8, recorded_at="old"),
                row(9), row(10, records={"teach": {"deferred": "later"}})]
        self.save(rows)
        path = self.root / "profile.md"
        content = "https://github.com/meta/lexical/pull/7\nalpha/core #9\nalpha/core #10\n"
        path.write_text(content)
        result = json.loads(self.cli("audit", "--interview-dir", str(path)))
        self.assertEqual(result["skipped"], ["notebook"])
        self.assertEqual(len(result["changed"]), 1)
        marked = ledger.find(ledger.load(), rows[0]["url"])
        self.assertEqual(marked["records"]["teach"]["ref"], "audit")
        self.assertEqual(marked["records"]["teach"]["sha256"], hashlib.sha256(content.encode()).hexdigest())
        self.assertEqual(sync.status()["teach"][-1], rows[1]["url"])
        self.assertEqual(json.loads(self.cli("audit", "--interview-dir", str(path)))["changed"], [])

    def test_audit_reports_missing_receipts_without_clearing_by_default(self):
        current = row(recorded_at="old", notes="keep")
        self.save([current])
        path = self.root / "profile.md"
        path.write_text("No PR recorded here")
        before = self.ledger_path.read_bytes()
        result = json.loads(self.cli("audit", "--interview-dir", str(path)))
        self.assertEqual(result["missing"], [{"destination": "teach", "url": current["url"]}])
        self.assertEqual(result["cleared"], [])
        self.assertEqual(self.ledger_path.read_bytes(), before)

    def test_clear_missing_materializes_legacy_receipts_only_for_supplied_sources(self):
        current = row(recorded_at="old", notes="keep", adopted_in="upstream")
        self.save([current])
        path = self.root / "profile.md"
        path.write_text("No PR recorded here")
        result = json.loads(self.cli("audit", "--interview-dir", str(path), "--clear-missing"))
        self.assertEqual(result["cleared"], [{"destination": "teach", "url": current["url"]}])
        saved = ledger.load()[0]
        self.assertEqual(saved["records"], {d: {"at": "old", "unverified": True} for d in ("notebook", "notebook")})
        self.assertEqual(saved["notes"], "keep")
        self.assertEqual(saved["adopted_in"], "upstream")
        self.assertEqual(saved["recorded_at"], "old")
        self.assertIn(current["url"], sync.status()["teach"])
        before = self.ledger_path.read_bytes()
        second = json.loads(self.cli("audit", "--interview-dir", str(path), "--clear-missing"))
        self.assertEqual(second["cleared"], [])
        self.assertEqual(self.ledger_path.read_bytes(), before)

    def test_clear_missing_preserves_real_deferred_and_present_records(self):
        rows = [row(1, recorded_at="old"), row(2, records={"teach": RECEIPT}),
                row(3, records={"teach": {"deferred": "later"}}),
                row(4, records={"teach": {"unverified": True, "at": "old"}, "notebook": RECEIPT})]
        self.save(rows)
        profile = self.root / "profile.md"
        profile.write_text("alpha/core #1")
        result = json.loads(self.cli("audit", "--interview-dir", str(profile), "--clear-missing"))
        self.assertEqual(result["changed"], [{"destination": "teach", "url": rows[0]["url"], "ref": "audit"}])
        self.assertEqual(result["cleared"], [{"destination": "teach", "url": rows[3]["url"]}])
        saved = ledger.load()
        self.assertTrue(sync.real_receipt(saved[0]["records"]["teach"]))
        self.assertEqual(saved[1:3], rows[1:3])
        self.assertEqual(saved[3]["records"], {"notebook": RECEIPT})

    def test_clear_missing_for_all_destinations_does_not_revive_legacy_receipts(self):
        self.save([row(recorded_at="old")])
        profile = self.root / "profile.md"
        profile.write_text("No PR here")
        teaching = self.root / "teaching"
        teaching.mkdir()
        result = json.loads(self.cli("audit", "--clear-missing", "--interview-dir", str(profile),
                                     "--interview-dir", str(teaching), "--notebook-file", str(profile)))
        self.assertEqual(len(result["cleared"]), 2)
        self.assertEqual(ledger.load()[0]["records"], {})
        self.assertEqual(sync.records(ledger.load()[0]), {})
        self.assertEqual(json.loads(self.cli("audit", "--clear-missing"))["skipped"], list(sync.DESTINATIONS))

    def test_clear_missing_requires_all_supplied_text_to_be_readable_before_writing(self):
        self.save([row(recorded_at="old")])
        profile = self.root / "profile.md"
        profile.write_text("No PR here")
        notebook = self.root / "status.md"
        notebook.write_bytes(b"\xff")
        before = self.ledger_path.read_bytes()
        with self.assertRaises(SystemExit):
            self.cli("audit", "--clear-missing", "--interview-dir", str(profile), "--notebook-file", str(notebook))
        self.assertEqual(self.ledger_path.read_bytes(), before)

    def test_clear_missing_rereads_under_the_receipt_lock(self):
        current = row(recorded_at="old")
        self.save([current])
        profile = self.root / "profile.md"
        profile.write_text("No PR here")
        destination = self.root / "destination.md"
        destination.write_text(current["url"])
        audit_receipt = sync.audit_receipt

        def concurrent_mark(dest, url, digest):
            sync.mark("teach", url, file=destination, ref="new-revision")
            sync.mark("notebook", url, file=destination, ref="other-destination")
            return audit_receipt(dest, url, digest)

        with patch.object(sync, "audit_receipt", side_effect=concurrent_mark):
            result = sync.audit(interview_dir=profile, clear_missing=True)
        self.assertEqual(result["cleared"], [])
        saved = ledger.load()[0]["records"]
        self.assertEqual(saved["teach"]["ref"], "new-revision")
        self.assertEqual(saved["notebook"]["ref"], "other-destination")

    def test_audit_matches_repo_number_pairs_without_substring_collisions(self):
        r = row(7)
        for content in ("alpha/core #7", "| alpha/core | #7 |", "https://github.com/alpha/core/pull/7"):
            self.assertTrue(sync.mentioned(content, r), content)
        for content in ("alpha/core #70", "alpha/core #7oops", "other/repo #7", "xalpha/core #7", "alpha/core-tools #7",
                        "alpha/core #8; beta/kit #7", "https://github.com/alpha/core/pull/70"):
            self.assertFalse(sync.mentioned(content, r), content)

    def test_audit_reads_directory_and_notebook_text_and_retains_missing_records(self):
        self.save([row(1, recorded_at="old"), row(2, recorded_at="old")])
        folder = self.root / "interview"
        folder.mkdir()
        (folder / "guide.md").write_text("alpha/core #1")
        life = self.root / "status.md"
        life.write_text("alpha/core #2")
        result = json.loads(self.cli("audit", "--interview-dir", str(folder), "--notebook-file", str(life)))
        self.assertEqual({(c["destination"], c["url"]) for c in result["changed"]},
                         {("teach", row(1)["url"]), ("notebook", row(2)["url"])})
        self.assertEqual(sync.status()["teach"], [row(2)["url"]])
        self.assertEqual(sync.status()["notebook"], [row(1)["url"]])


class Retrospective(Workspace):
    def pr(self, number, created, merged=None, state="OPEN"):
        return {"url": f"https://github.com/alpha/core/pull/{number}", "number": number, "title": "Keep results",
                "createdAt": created, "mergedAt": merged, "closedAt": merged, "state": "MERGED" if merged else state,
                "additions": 4, "deletions": 2, "repository": {"nameWithOwner": "alpha/core", "stargazerCount": 20000}}

    def test_populations_include_old_submissions_merged_in_window(self):
        prs = [self.pr(1, "2026-10-01T00:00:00Z", "2026-11-01T17:00:00Z"),
               self.pr(2, "2026-11-01T16:00:00Z", "2026-11-02T15:00:00Z"),
               self.pr(3, "2026-11-02T01:00:00Z"),
               self.pr(4, "2026-10-01T00:00:00Z", "2026-11-01T15:59:59Z")]
        report = retro.populations(prs, "2026-11-02", AT)
        submitted, merged = (report["populations"][name] for name in ("submitted since", "merged since"))
        self.assertEqual((submitted["total"], submitted["merged"], submitted["open"]), (2, 1, 1))
        self.assertEqual(merged["total"], 2)
        self.assertEqual(report["since_utc"], "2026-11-01T16:00:00+00:00")
        self.assertEqual(merged["merged_per_day"], {"2026-11-02": 2})
        self.assertEqual(merged["utc"]["merged_per_day"], {"2026-11-01": 1, "2026-11-02": 1})
        self.assertEqual(merged["utc"]["day_timezone"], "UTC")
        self.assertEqual(merged["day_timezone"], "UTC+8")
        with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
            retro.populations(prs, "yesterday", AT)

    def test_retro_fetches_both_populations_deduplicates_and_writes_source(self):
        p1 = self.pr(1, "2026-11-02T00:00:00Z", "2026-11-02T10:00:00Z")
        p2 = self.pr(2, "2026-10-01T00:00:00Z", "2026-11-02T12:00:00Z")
        out = self.root / "retro"
        with patch.object(retro, "fetch", side_effect=[[p1], [p1, p2]]) as fetch:
            result = json.loads(self.cli("retro", "--since", "2026-11-02", "--write", str(out)))
        self.assertEqual(result["populations"]["merged since"]["total"], 2)
        self.assertEqual(len(json.loads((out / "prs.json").read_text())), 2)
        self.assertEqual(json.loads((out / "stats.json").read_text()), result)
        self.assertEqual([call.kwargs["population"] for call in fetch.call_args_list], ["submitted", "merged"])
        self.assertEqual(fetch.call_args_list[0].args[1], "2026-11-01")

    def test_fetch_uses_merged_search_and_refuses_truncated_totals(self):
        data = {"data": {"search": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
        with patch.object(retro, "gh_json", return_value=data) as gh:
            retro.fetch("fixture-owner", "2026-11-01", population="merged")
        self.assertIn("merged:>=2026-11-01", " ".join(gh.call_args.args))
        data["data"]["search"]["pageInfo"] = {"hasNextPage": True, "endCursor": "next"}
        with patch.object(retro, "gh_json", return_value=data), self.assertRaisesRegex(ValueError, "narrow --since"):
            retro.fetch("fixture-owner", "2026-11-01", pages=1)


if __name__ == "__main__":
    unittest.main()
