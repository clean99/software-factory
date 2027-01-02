import contextlib
import datetime as dt
import io
import itertools
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from support import setup_module
from factory import cli, util
from factory.core import clean, clones, leases, nextaction, shiftlock
from factory.util import CONFIG, CommandError, Item, git, iso, now, read_json, write_json


def setUpModule():
    setup_module(unittest)


class Clones(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = pathlib.Path(temporary.name).resolve()
        self.upstream = self.root / "upstream.git"
        self.fork = self.root / "fork.git"
        self.seed = self.root / "seed"
        self.checkout = self.root / "repos" / "example__project"
        environment = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
        self.use(patch.dict(os.environ, environment, clear=True))
        self.use(patch.dict(CONFIG, {
            "repos_dir": str(self.root / "repos"),
            "runs_dir": str(self.root / "runs"),
            "ledger_file": str(self.root / "ledger.json"),
            "limits": {**CONFIG["limits"], "min_clone_free_gib": 0},
            "archive_dir": str(self.root / "archive"),
        }))
        self.use(patch.object(util, "ROOT", self.root))
        self.use(patch.object(clean, "ROOT", self.root))
        self.use(patch.object(util, "gh_json", side_effect=AssertionError("network not allowed")))
        # Bundle names carry a one-second timestamp. Give each archive its own second so that a fast machine
        # releasing the same checkout twice within one second does not trip the collision guard.
        ticks, start = itertools.count(), util.now()
        self.use(patch.object(clones, "now", side_effect=lambda: start + dt.timedelta(seconds=next(ticks))))
        write_json(self.root / "ledger.json", [])
        leases.events_path().unlink(missing_ok=True)
        for repo in (self.upstream, self.fork):
            self.command("git", "init", "--bare", "-b", "main", str(repo))
            git(repo, "config", "uploadpack.allowFilter", "true")
        self.command("git", "init", "-b", "main", str(self.seed))
        self.identity(self.seed)
        (self.seed / "file.txt").write_text("base\n")
        git(self.seed, "add", ".")
        git(self.seed, "commit", "-m", "base")
        git(self.seed, "remote", "add", "origin", self.upstream.as_uri())
        git(self.seed, "push", "origin", "main")
        self.command("git", "clone", self.upstream.as_uri(), str(self.checkout))
        self.identity(self.checkout)
        git(self.checkout, "remote", "add", "fork", self.fork.as_uri())
        git(self.checkout, "remote", "set-url", "--push", "fork", str(self.fork))
        self.base = git(self.checkout, "rev-parse", "HEAD")
        self.item = self.make_item("fix")
        self.age()

    def use(self, manager):
        value = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return value

    def command(self, *args):
        return subprocess.run(args, check=True, capture_output=True, text=True).stdout.strip()

    def identity(self, repo):
        git(repo, "config", "user.name", CONFIG["git_name"])
        git(repo, "config", "user.email", CONFIG["git_email"])

    def make_item(self, slug, checkout=None, create_branch=True):
        checkout = checkout or self.checkout
        folder = self.root / "runs" / "2026-01-01" / slug
        folder.mkdir(parents=True)
        branch = "contrib/" + slug
        if create_branch:
            git(checkout, "branch", branch, "origin/main")
        write_json(folder / "item.json", {
            "repo": "example/project", "branch": branch, "base": "main",
            "clone": str(checkout), "status": "submitted", "schema": 2,
        })
        return Item(folder)

    def test_an_item_with_its_own_checkout_and_the_shared_one_do_not_hold_each_other(self):
        """2026-12-28: a maintainer reviewed four pull requests of fluentd within 20 minutes, and the answers waited for each other."""
        folder = self.root / "runs" / "2026-01-01"
        own, twin, later = (clones.own_dir("example/project", "a/slug-that-goes-on-" + end, day / end) for day, end in
                            ((folder, "here"), (folder, "there"), (folder.with_name("2026-01-02"), "here")))
        self.assertRegex(own.name, r"^example__project@a-slug-that-goes-[0-9a-f]{6}$")
        self.assertEqual(len({own, twin, later}), 3, "neither the same beginning of two slugs nor the same slug on another day is the same checkout")
        with patch.object(clones, "_clone", side_effect=lambda place, origin, remotes: self.command("git", "clone", self.upstream.as_uri(), str(place))):
            cli.prepare_clone("example/project", own, "main", "contrib/own")
        self.assertEqual(git(own, "branch", "--show-current"), "contrib/own")
        item = self.make_item("own", checkout=own, create_branch=False)
        base = own.parent / "compare"
        git(own, "worktree", "add", "--detach", str(base), "origin/main")
        by_item = lambda holder, one: {holder: {"repo": "example/project", "item": one and str(one.dir)}}
        for holders, shared, private in ((by_item("feedback-aaaaaaaa:x", self.item), True, False), (by_item("feedback-aaaaaaaa:x", item), False, True),
                                         (by_item("contribution-aaaaaaaa:x", None), True, True), (by_item("by-hand", item), True, True)):
            with self.subTest(holders=holders):
                self.assertEqual([bool(clean.leased_by(place, holders)) for place in (self.checkout, own, base)], [shared, private, private])
        self.assertEqual(clones.checkout_repos(base, []), {"example/project"})

    def test_nothing_comes_back_into_a_checkout_that_another_item_is_worked_on_in(self):
        self.commit(push=True)
        self.item.meta["released"] = {"branch": self.item.meta["branch"], "head": self.item.head_sha(), "leftovers": {"bundle": "x"}}
        write_json(self.item.meta_path, self.item.meta)
        other = self.make_item("other")
        for holder, busy in (("feedback-aaaaaaaa:x", other), ("feedback-aaaaaaaa:x", self.item)):
            with patch.object(leases, "others", return_value={holder: {"repo": "example/project", "item": str(busy.dir), "role": "follow", "expires_at": iso()}}), \
                    patch.object(clones, "_restore_leftovers", return_value=(None, True)) as restore:
                if busy is other:
                    with self.assertRaisesRegex(clones.InUse, "feedback-aaaaaaaa:x"):
                        clones.ensure(self.item)
                else:
                    clones.ensure(self.item)
                self.assertEqual(restore.called, busy is self.item)

    def commit(self, item=None, push=False):
        item = item or self.item
        git(item.clone, "checkout", item.meta["branch"])
        (item.clone / "file.txt").write_text(item.meta["branch"] + "\n")
        git(item.clone, "add", "file.txt")
        git(item.clone, "commit", "-m", "fix behavior")
        if push:
            git(item.clone, "push", "fork", item.meta["branch"])
        return item.head_sha()

    def record(self, item=None):
        return read_json((item or self.item).meta_path).get("released")

    def age(self, path=None, minutes=60):
        """Move a checkout's use times into the past so idle release treats it as quiet."""
        path = pathlib.Path(path or self.checkout)
        stamp = (clones.now() - dt.timedelta(minutes=minutes)).timestamp()
        gitdir = path / ".git"
        if gitdir.is_file():
            text = gitdir.read_text().strip()
            if text.startswith("gitdir:"):
                gitdir = pathlib.Path(text.split(":", 1)[1].strip())
        targets = [path, *[entry for entry in path.iterdir() if entry.name != ".git"]]
        targets += [entry for entry in path.rglob("*") if ".git" not in entry.relative_to(path).parts]
        targets += [gitdir / name for name in ("index", "HEAD", "FETCH_HEAD", "ORIG_HEAD", "packed-refs", "refs", "logs")]
        for target in targets:
            if target.exists() and not target.is_symlink():
                os.utime(target, (stamp, stamp))

    def big_file(self, path, name="big.bin"):
        with (pathlib.Path(path) / name).open("wb") as handle:
            handle.truncate(21 * 1024 ** 2)

    def missing_record(self, head):
        data = read_json(self.item.meta_path)
        data["released"] = {
            "at": "2026-01-01T00:00:00+00:00", "branch": data["branch"],
            "head": head, "base": self.base, "origin": self.upstream.as_uri(),
            "remotes": {"origin": {"url": self.upstream.as_uri()},
                        "fork": {"url": self.fork.as_uri()}},
        }
        write_json(self.item.meta_path, data)
        shutil.rmtree(self.checkout)
        return data["released"]

    def invoke(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.main(["clone", *map(str, args)])
        return code, json.loads(output.getvalue())

    def test_pushed_fork_round_trip_and_recorded_head(self):
        head = self.commit(push=True)
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertFalse(self.checkout.exists())
        self.assertGreater(report["bytes"], 0)
        self.assertTrue(pathlib.Path(report["bundle"]).is_file())
        self.assertEqual(self.record()["bundle"], report["bundle"])
        self.assertEqual(report["items"], [str(self.item.dir)])
        record = self.record()
        self.assertEqual(record["head"], head)
        self.assertEqual(record["branch"], "contrib/fix")
        self.assertEqual(record["base"], self.base)
        self.assertEqual(record["origin"], self.upstream.as_uri())
        self.assertEqual(record["remotes"]["fork"], {"url": self.fork.as_uri(), "pushurl": str(self.fork)})
        self.assertNotIn("pushurl", record["remotes"]["origin"])
        self.assertEqual(self.item.head_sha(), head)
        self.assertEqual(self.item.merge_base(), self.base)
        with patch.object(clones, "run", wraps=util.run) as commands:
            result = clones.ensure(self.item)
        self.assertTrue(result["created"])
        self.assertTrue(any(c.args[0][:3] == ["git", "clone", "--filter=blob:none"] for c in commands.call_args_list))
        self.assertEqual(self.item.head_sha(), head)
        self.assertEqual(git(self.checkout, "branch", "--show-current"), "contrib/fix")
        self.assertEqual(git(self.checkout, "remote", "get-url", "--push", "fork"), str(self.fork))
        self.assertEqual(git(self.checkout, "config", "user.name"), CONFIG["git_name"])
        self.assertEqual(git(self.checkout, "config", "user.email"), CONFIG["git_email"])
        self.assertIsNone(self.record())

    def test_unpushed_bundle_restores_after_upstream_moves(self):
        head = self.commit()
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        bundle = pathlib.Path(report["bundle"])
        self.assertTrue(bundle.is_absolute())
        self.assertEqual(self.record()["bundle"], str(bundle))
        self.assertIn(head + " refs/heads/contrib/fix", self.command("git", "bundle", "list-heads", str(bundle)))
        (self.seed / "later.txt").write_text("later\n")
        git(self.seed, "add", ".")
        git(self.seed, "commit", "-m", "advance base")
        git(self.seed, "push", "origin", "main")
        git(self.seed, "bundle", "verify", str(bundle))
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), head)
        self.assertEqual((self.checkout / "file.txt").read_text(), "contrib/fix\n")

    def test_profile_without_an_item_preserves_unpushed_main_in_bundle(self):
        profile = self.root / "repos" / f"{CONFIG['github_user']}__{CONFIG['github_user']}"
        shutil.move(self.checkout, profile)
        git(profile, "remote", "remove", "fork")
        (profile / "README.md").write_text("Unpushed profile prose.\n")
        git(profile, "add", "README.md")
        git(profile, "commit", "-m", "update profile")
        head = git(profile, "rev-parse", "HEAD")
        self.assertNotEqual(head, git(profile, "rev-parse", "origin/main"))

        report = clones.release(profile)
        self.assertTrue(report["released"], report)
        self.assertEqual(report["items"], [])
        self.assertFalse(profile.exists())
        bundle = pathlib.Path(report["bundle"])
        self.assertTrue(bundle.is_file())
        self.assertIn(head + " refs/heads/main", self.command("git", "bundle", "list-heads", str(bundle)))
        git(self.seed, "bundle", "verify", str(bundle))
        git(self.seed, "fetch", str(bundle), "refs/heads/main:refs/heads/recovered-profile")
        self.assertEqual(git(self.seed, "rev-parse", "recovered-profile"), head)
        self.assertEqual(git(self.seed, "show", "recovered-profile:README.md"), "Unpushed profile prose.")

    def test_tens_of_thousands_of_tags_fit_through_standard_input(self):
        head = self.commit()
        names = [f"refs/tags/packages/a-package-with-a-rather-long-name-{index:05d}@1.0.0-next.{index}" for index in range(40000)]
        self.assertGreater(sum(len(name) + 1 for name in names), 2 * 1024 * 1024)
        # One packed file instead of forty thousand loose ones keeps this test fast.
        git(self.checkout, "pack-refs", "--all")
        packed = self.checkout / ".git" / "packed-refs"
        existing = [line for line in packed.read_text().splitlines() if line and line[0] not in "#^"]
        rows = sorted(existing + [f"{self.base} {name}" for name in names], key=lambda row: row.split(" ", 1)[1])
        packed.write_text("# pack-refs with: peeled fully-peeled sorted \n" + "\n".join(rows) + "\n")
        self.assertEqual(git(self.checkout, "rev-parse", names[-1]), self.base)
        self.age(self.checkout)
        rows = [row for row in clones.status() if row["path"] == str(self.checkout)]
        self.assertEqual([(row["idle"], row["why"]) for row in rows], [(True, [])])
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertEqual(self.command("git", "bundle", "list-heads", report["bundle"]).splitlines(),
                         [head + " refs/heads/contrib/fix"])
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), head)

    def test_branch_at_base_needs_no_bundle(self):
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertIsNone(report["bundle"])
        self.assertEqual(self.record()["head"], self.base)
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), self.base)

    def test_shared_clone_preserves_other_record_and_current_branch(self):
        first = self.commit(push=True)
        other = self.make_item("second")
        second = self.commit(other)
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertEqual(self.record()["bundle"], report["bundle"])
        self.assertEqual(self.record(other)["bundle"], report["bundle"])
        clones.ensure(self.item)
        self.assertIsNone(self.record())
        self.assertEqual(self.record(other)["head"], second)
        self.assertEqual(other.head_sha(), second)
        self.assertEqual(other.merge_base(), self.base)
        clones.ensure(other)
        self.assertEqual(other.head_sha(), second)
        self.assertEqual(self.item.head_sha(), first)
        self.assertEqual(git(self.checkout, "branch", "--show-current"), "contrib/fix")
        self.assertIsNone(self.record(other))

    def test_partly_restored_shared_clone_releases_again_and_keeps_sibling_records(self):
        self.commit()
        other = self.make_item("second")
        second = self.commit(other)
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        sibling = self.record(other)
        clones.ensure(Item(self.item.dir))
        (self.checkout / "more.txt").write_text("more\n")
        git(self.checkout, "add", "more.txt")
        git(self.checkout, "commit", "-m", "follow-up")
        advanced = Item(self.item.dir).head_sha()
        self.age(self.checkout)
        rows = [row for row in clones.status() if row["path"] == str(self.checkout)]
        self.assertEqual([(row["idle"], row["why"]) for row in rows], [(True, [])])
        again = clones.release(self.checkout)
        self.assertTrue(again["released"], again)
        kept = self.record(other)
        self.assertEqual((kept["head"], kept["base"]), (sibling["head"], sibling["base"]))
        self.assertTrue(pathlib.Path(kept["bundle"]).is_file())
        self.assertEqual(self.record()["head"], advanced)
        self.assertNotEqual(self.record()["bundle"], sibling["bundle"])
        clones.ensure(Item(other.dir))
        self.assertEqual(Item(other.dir).head_sha(), second)
        clones.ensure(Item(self.item.dir))
        self.assertEqual(Item(self.item.dir).head_sha(), advanced)

    def test_existing_branch_ignores_stale_record(self):
        head = self.commit()
        self.item.meta["released"] = {"head": "a" * 40, "base": "b" * 40}
        self.item.save()
        self.assertEqual(self.item.head_sha(), head)
        self.assertEqual(self.item.merge_base(), self.base)
        git(self.checkout, "checkout", "main")
        clones.ensure(self.item)
        self.assertIsNone(self.record())
        self.assertEqual(git(self.checkout, "branch", "--show-current"), "main")

    def test_branch_never_existed(self):
        git(self.checkout, "branch", "-D", self.item.meta["branch"])
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertIsNone(self.record()["head"])
        self.assertIsNone(self.record()["base"])
        with self.assertRaisesRegex(CommandError, "clone ensure --item"):
            self.item.merge_base()
        clones.ensure(self.item)
        self.assertFalse(git(self.checkout, "branch", "--list", self.item.meta["branch"]))
        self.assertIsNone(self.record())

    def test_released_only_accepts_an_object(self):
        self.assertIsNone(clones.released(self.item))
        self.item.meta["released"] = "not a record"
        self.item.save()
        self.assertIsNone(clones.released(self.item))

    def assert_kept(self, reason):
        before = self.item.meta_path.read_bytes()
        files = {p.relative_to(self.checkout): p.read_bytes() for p in self.checkout.rglob("*") if p.is_file()}
        report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertIn(reason, " ".join(report["why"]).lower())
        self.assertTrue(self.checkout.is_dir())
        for name, content in files.items():
            self.assertTrue((self.checkout / name).is_file(), name)
            if name.parts[0] != ".git":
                self.assertEqual((self.checkout / name).read_bytes(), content)
        self.assertEqual(self.item.meta_path.read_bytes(), before)
        self.assertIsNone(self.record())
        self.assertEqual(report["bytes"], 0)

    def test_saves_and_restores_dirty_tracked_file(self):
        (self.checkout / "file.txt").write_text("work in progress\n")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertIn("leftover", self.command("git", "bundle", "list-heads", report["bundle"]))
        result = clones.ensure(self.item)
        self.assertEqual((self.checkout / "file.txt").read_text(), "work in progress\n")
        self.assertTrue(result["leftovers"]["restored"], result)

    def test_saves_and_restores_untracked_file(self):
        (self.checkout / "new.txt").write_text("work in progress\n")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        clones.ensure(self.item)
        self.assertEqual((self.checkout / "new.txt").read_text(), "work in progress\n")

    def test_saves_and_restores_stash_entries(self):
        (self.checkout / "file.txt").write_text("stashed\n")
        git(self.checkout, "stash", "push")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        clones.ensure(self.item)
        self.assertIn("stashed", git(self.checkout, "stash", "show", "-p", "stash@{0}"))
        self.assertEqual((self.checkout / "file.txt").read_text(), "base\n")

    def test_refuses_a_leftover_over_twenty_megabytes(self):
        self.big_file(self.checkout, "big.bin")
        self.assert_kept("big.bin")

    def test_refuses_linked_worktree_on_primary_clone(self):
        worktree = self.root / "workspace" / "run" / "fix"
        git(self.checkout, "worktree", "add", str(worktree), self.item.meta["branch"])
        self.assert_kept("worktree")
        self.assertTrue((worktree / "file.txt").is_file())

    def test_refuses_failed_fetch(self):
        shutil.rmtree(self.fork)
        self.assert_kept("fetch")

    def test_refuses_if_writing_a_record_fails(self):
        self.commit()
        with patch.object(clones, "write_json", side_effect=OSError("disk full")):
            self.assert_kept("disk full")

    def test_failed_bundle_verification_removes_bundle(self):
        self.commit()
        original = clones.git

        def broken(repo, *args, **kwargs):
            if args[:2] == ("bundle", "verify"):
                raise CommandError("bundle verify failed")
            return original(repo, *args, **kwargs)

        with patch.object(clones, "git", side_effect=broken):
            self.assert_kept("bundle")
        self.assertEqual(list((self.root / "archive").glob("*.bundle")), [])

    def test_bundle_must_list_every_branch_tip(self):
        self.commit()
        original = clones.git

        def missing(repo, *args, **kwargs):
            if args[:2] == ("bundle", "list-heads"):
                return ""
            return original(repo, *args, **kwargs)

        with patch.object(clones, "git", side_effect=missing):
            self.assert_kept("bundle")
        self.assertEqual(list((self.root / "archive").glob("*.bundle")), [])

    def test_missing_head_fails_without_creating_branch(self):
        head = "a" * 40
        record = self.missing_record(head)
        with self.assertRaises(CommandError) as error:
            clones.ensure(self.item)
        self.assertIn(str(self.item.dir), str(error.exception))
        self.assertIn(head, str(error.exception))
        self.assertIn("fork", str(error.exception))
        self.assertEqual(self.record(), record)
        self.assertFalse(git(self.checkout, "branch", "--list", "contrib/fix"))

    def test_moved_remote_branch_is_not_used(self):
        old = self.commit(push=True)
        clones.release(self.checkout)
        git(self.seed, "fetch", self.fork.as_uri(), "contrib/fix")
        git(self.seed, "checkout", "-b", "contrib/fix", "FETCH_HEAD")
        (self.seed / "file.txt").write_text("moved\n")
        git(self.seed, "commit", "-am", "advance fork")
        git(self.seed, "push", self.fork.as_uri(), "contrib/fix")
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), old)
        self.assertIsNone(self.record())

    def test_head_fetch_when_named_branch_was_deleted(self):
        head = self.commit(push=True)
        clones.release(self.checkout)
        git(self.fork, "update-ref", "-d", "refs/heads/contrib/fix")
        git(self.fork, "config", "uploadpack.allowAnySHA1InWant", "true")
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), head)

    def test_dry_run_changes_nothing_and_skips_fetch(self):
        self.commit()
        before = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with patch.object(clones, "git", wraps=git) as commands:
            report = clones.release(self.checkout, dry_run=True)
        self.assertFalse(report["released"])
        self.assertTrue(report["would_release"])
        self.assertIn("would fetch", report["why"])
        self.assertEqual(report["bytes"], 0)
        self.assertFalse(any(c.args[1:2] == ("fetch",) for c in commands.call_args_list))
        after = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_release_linked_checkout_and_restore(self):
        worktree = self.root / "workspace" / "run" / "second"
        other = self.make_item("second", create_branch=False)
        git(self.checkout, "worktree", "add", "-b", other.meta["branch"], str(worktree), "origin/main")
        other.meta["clone"] = str(worktree)
        other.save()
        head = self.commit(other)
        report = clones.release(worktree)
        self.assertTrue(report["released"], report)
        self.assertFalse(worktree.exists())
        self.assertTrue(self.checkout.exists())
        self.assertNotIn(str(worktree), git(self.checkout, "worktree", "list", "--porcelain"))
        clones.ensure(other)
        self.assertEqual(other.head_sha(), head)

    def test_low_free_space_refuses_before_cloning(self):
        clones.release(self.checkout)
        self.use(patch.dict(CONFIG, {"limits": {"min_clone_free_gib": 2}}))
        usage = shutil._ntuple_diskusage(4 * 2**30, 3 * 2**30, 2**30)
        with patch.object(shutil, "disk_usage", return_value=usage):
            with self.assertRaisesRegex(CommandError, "2.*GiB"):
                clones.ensure(self.item)
        self.assertFalse(self.checkout.exists())
        self.assertIsNotNone(self.record())

    def test_ensure_repo_uses_default_url_and_blobless_clone(self):
        shutil.rmtree(self.checkout)
        original = clones.run

        def local_clone(args, **kwargs):
            if args[:2] == ["git", "clone"]:
                self.assertEqual(args[2:4], ["--filter=blob:none", "https://github.com/example/project.git"])
                args = [*args[:3], self.upstream.as_uri(), *args[4:]]
            return original(args, **kwargs)

        with patch.object(clones, "run", side_effect=local_clone):
            result = clones.ensure_repo("example/project")
        self.assertEqual(result, self.checkout)
        with patch.object(clones, "run", side_effect=AssertionError("already cloned")):
            self.assertEqual(clones.ensure_repo("example/project"), self.checkout)

    def test_status_reports_size_last_use_and_idle(self):
        write_json(self.root / "ledger.json", [{"item": str(self.item.dir), "status": "merged"}])
        rows = clones.status()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["path"], str(self.checkout))
        self.assertGreater(rows[0]["size"], 0)
        self.assertEqual(rows[0]["items"], [{"item": str(self.item.dir), "status": "merged"}])
        self.assertTrue(rows[0]["idle"])
        self.assertEqual(rows[0]["why"], [])
        self.assertIsNotNone(rows[0]["last_use"])
        (self.checkout / "untracked").write_text("keep\n")
        row = clones.status()[0]
        self.assertFalse(row["idle"])
        self.assertIn("used 0 minutes ago", " ".join(row["why"]))

    def test_release_idle_keeps_active_items(self):
        result = clones.release_idle({self.item.dir})
        self.assertEqual(result, {"reports": [], "bytes": 0})
        self.assertTrue(self.checkout.exists())
        result = clones.release_idle(set())
        self.assertTrue(result["reports"][0]["released"])
        self.assertGreater(result["bytes"], 0)

    def test_release_idle_keeps_profile_and_reports_other_checkouts(self):
        user = CONFIG["github_user"]
        profile = util.clone_dir(f"{user}/{user}")
        dirty = self.root / "repos" / "dirty"
        for checkout in (profile, dirty):
            self.command("git", "clone", self.upstream.as_uri(), str(checkout))
        self.big_file(dirty, "keep.txt")
        self.age(dirty)
        before = {p.relative_to(profile): p.read_bytes() for p in profile.rglob("*") if p.is_file()}
        alias = self.root / "repos-alias"
        alias.symlink_to(profile.parent, target_is_directory=True)
        with patch.dict(CONFIG, {"repos_dir": str(alias)}):
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run):
                    result = clones.release_idle(set(), dry_run=dry_run)
                    self.assertEqual({row["checkout"]: row["status"] for row in result["reports"]},
                                     {str(dirty): "protected", str(self.checkout): "would_release" if dry_run else "released"})
                    self.assertEqual(before, {p.relative_to(profile): p.read_bytes() for p in profile.rglob("*") if p.is_file()})
                    self.assertTrue(profile.is_dir())
                    self.assertEqual(self.checkout.exists(), dry_run)
                    self.assertEqual((dirty / "keep.txt").stat().st_size, 21 * 1024 ** 2)

    def test_idle_cli_succeeds_with_protected_clones_and_reports_each_result(self):
        dirty = self.root / "repos" / "dirty"
        self.command("git", "clone", self.upstream.as_uri(), str(dirty))
        self.big_file(dirty, "keep.txt")
        self.age(dirty)
        with patch.object(nextaction, "code_items", return_value=set()):
            code, result = self.invoke("release", "--idle", "--dry-run")
            self.assertEqual(code, 0, result)
            self.assertEqual({r["checkout"]: r["status"] for r in result["reports"]},
                             {str(dirty): "protected", str(self.checkout): "would_release"})
            self.assertTrue(self.checkout.exists())
            code, result = self.invoke("release", "--idle")
            self.assertEqual(code, 0, result)
            self.assertEqual({r["checkout"]: r["status"] for r in result["reports"]},
                             {str(dirty): "protected", str(self.checkout): "released"})
            self.assertGreater(result["bytes"], 0)
            self.assertFalse(self.checkout.exists())
            self.assertTrue((dirty / "keep.txt").exists())
            code, result = self.invoke("release", "--idle")
            self.assertEqual(code, 0, result)
            self.assertEqual([r["status"] for r in result["reports"]], ["protected"])
            self.assertIn("uncommitted", " ".join(result["reports"][0]["why"]))

    def test_idle_cli_fails_on_unexpected_fetch_and_verification_errors(self):
        with patch.object(nextaction, "code_items", return_value=set()):
            for check in ("_dirty", "_submodule_reasons"):
                with self.subTest(check=check), patch.object(clones, check, side_effect=CommandError("read failed")):
                    code, result = self.invoke("release", "--idle")
                    self.assertEqual(code, 1, result)
                    self.assertEqual(result["reports"][0]["status"], "error")
                    self.assertIn("read failed", " ".join(result["reports"][0]["why"]))
                    self.assertTrue(self.checkout.exists())
            shutil.rmtree(self.fork)
            code, result = self.invoke("release", "--idle")
            self.assertEqual(code, 1, result)
            self.assertEqual(result["reports"][0]["status"], "error")
            self.assertIn("fetch", " ".join(result["reports"][0]["why"]))
            self.assertTrue(self.checkout.exists())

    def test_release_idle_removes_worktrees_before_primary(self):
        worktree = self.root / "workspace" / "run" / "other"
        git(self.checkout, "worktree", "add", "-b", "contrib/other", str(worktree), "origin/main")
        self.age(worktree)
        result = clones.release_idle(set())
        self.assertEqual([r["checkout"] for r in result["reports"]], [str(worktree), str(self.checkout)])
        self.assertTrue(all(r["released"] for r in result["reports"]), result)

    def test_cli_status_release_ensure_json_and_exit_codes(self):
        code, rows = self.invoke("status")
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]["path"], str(self.checkout))
        code, report = self.invoke("release", "--item", self.item.dir, "--dry-run")
        self.assertEqual(code, 0)
        self.assertTrue(report["would_release"])
        self.big_file(self.checkout, "untracked")
        code, report = self.invoke("release", "--item", self.item.dir)
        self.assertEqual(code, 1)
        self.assertFalse(report["released"])
        (self.checkout / "untracked").unlink()
        code, report = self.invoke("release", "--item", self.item.dir)
        self.assertEqual(code, 0)
        self.assertTrue(report["released"])
        code, report = self.invoke("ensure", "--item", self.item.dir)
        self.assertEqual(code, 0)
        self.assertEqual(report["head"], self.base)
        code, report = self.invoke("ensure", "--repo", "example/project")
        self.assertEqual(code, 0)
        self.assertEqual(report["checkout"], str(self.checkout))
        self.missing_record("a" * 40)
        code, report = self.invoke("ensure", "--item", self.item.dir)
        self.assertEqual(code, 1)
        self.assertIn("a" * 40, report["error"])

    def test_default_branch_is_not_created_twice_on_ensure(self):
        git(self.checkout, "branch", "-D", self.item.meta["branch"])
        self.item.meta["branch"] = "main"
        self.item.save()
        self.assertTrue(clones.release(self.checkout)["released"])
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), self.base)
        self.assertEqual(git(self.checkout, "branch", "--show-current"), "main")

    def test_tag_with_same_name_does_not_hide_item_branch(self):
        head = self.commit(push=True)
        git(self.checkout, "tag", "contrib/fix", self.base)
        git(self.checkout, "push", "origin", "refs/tags/contrib/fix")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertEqual(self.record()["head"], head)
        clones.ensure(self.item)
        self.assertEqual(git(self.checkout, "rev-parse", "refs/heads/contrib/fix"), head)

    def test_idle_release_preserves_headless_and_protected_item_bytes(self):
        other = self.make_item("old-scout", create_branch=False)
        self.assertTrue(clones.release(self.checkout)["released"])
        before = other.meta_path.read_bytes()
        self.assertIsNone(self.record(other)["head"])
        clones.ensure(self.item)
        protected = self.item.meta_path.read_bytes()
        self.assertEqual(clones.release_idle({self.item.dir})["reports"], [])
        self.assertEqual(self.item.meta_path.read_bytes(), protected)
        self.assertEqual(other.meta_path.read_bytes(), before)
        self.age(self.checkout)
        with patch.object(clones, "iso", return_value="2099-01-01T00:00:00Z"):
            report = clones.release_idle(set())
        self.assertTrue(report["reports"][0]["released"], report)
        self.assertEqual(other.meta_path.read_bytes(), before)
        self.assertNotEqual(self.item.meta_path.read_bytes(), protected)

    def test_release_never_overwrites_the_record_of_a_branch_that_is_still_released(self):
        head = self.commit(push=True)
        other = self.make_item("second")
        second = self.commit(other)
        self.assertTrue(clones.release(self.checkout)["released"])
        clones.ensure(self.item)
        self.age(self.checkout)
        original = self.record(other)
        row = clones.status()[0]
        self.assertEqual((row["idle"], row["why"]), (True, []))
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        kept = self.record(other)
        self.assertEqual((kept["head"], kept["base"]), (original["head"], original["base"]))
        self.assertTrue(pathlib.Path(kept["bundle"]).is_file())
        self.assertEqual(self.record()["head"], head)
        clones.ensure(Item(other.dir))
        self.assertEqual(Item(other.dir).head_sha(), second)

    def test_archive_cannot_live_in_a_managed_checkout(self):
        worktree = self.root / "workspace" / "run" / "other"
        other = self.make_item("other", create_branch=False)
        git(self.checkout, "worktree", "add", "-b", other.meta["branch"], str(worktree), "origin/main")
        other.meta["clone"] = str(worktree)
        other.save()
        self.commit(other)
        with patch.dict(CONFIG, {"archive_dir": str(self.checkout / "archive")}):
            report = clones.release(worktree)
        self.assertFalse(report["released"], report)
        self.assertTrue(worktree.exists())
        self.assertIsNone(self.record(other))

    def test_archive_defaults_next_to_repos_directory(self):
        self.commit()
        config = dict(CONFIG)
        del config["archive_dir"]
        with patch.dict(CONFIG, config, clear=True):
            report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertEqual(pathlib.Path(report["bundle"]).parent, self.checkout.parent.parent / "archive")

    def test_saves_a_detached_commit_and_says_how_to_get_it(self):
        git(self.checkout, "checkout", "--detach")
        git(self.checkout, "commit", "--allow-empty", "-m", "detached work")
        head = git(self.checkout, "rev-parse", "HEAD")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        result = clones.ensure(self.item)
        self.assertTrue(any("checkout --detach" in line for line in result["leftovers"]["how"]), result)
        stamp = pathlib.Path(report["bundle"]).stem.split("-", 1)[1]
        self.assertEqual(git(self.checkout, "rev-parse", f"refs/factory/leftover/{stamp}/main/detached"), head)

    def test_multiple_unpushed_branches_share_a_verified_bundle(self):
        first = self.commit()
        other = self.make_item("second")
        second = self.commit(other)
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertEqual(self.record()["bundle"], self.record(other)["bundle"])
        heads = self.command("git", "bundle", "list-heads", report["bundle"])
        self.assertIn(first + " refs/heads/contrib/fix", heads)
        self.assertIn(second + " refs/heads/contrib/second", heads)
        clones.ensure(other)
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), first)
        self.assertEqual(other.head_sha(), second)
        self.assertEqual(git(self.checkout, "branch", "--show-current"), "contrib/second")

    def test_release_catches_work_written_while_bundle_is_created(self):
        self.commit()
        original = clones.git

        def edit_during_verify(repo, *args, **kwargs):
            result = original(repo, *args, **kwargs)
            if args[:2] == ("bundle", "verify"):
                (self.checkout / "file.txt").write_text("new work\n")
            return result

        with patch.object(clones, "git", side_effect=edit_during_verify):
            report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertEqual((self.checkout / "file.txt").read_text(), "new work\n")

    def test_cli_idle_protection_succeeds_but_a_missing_item_is_an_error(self):
        self.big_file(self.checkout, "untracked")
        self.age(self.checkout)
        with patch.object(nextaction, "code_items", return_value=set(), create=True):
            code, report = self.invoke("release", "--idle", "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(report["reports"][0]["status"], "protected")
        self.assertFalse(report["reports"][0]["would_release"])
        code, report = self.invoke("ensure", "--item", self.root / "missing-item")
        self.assertEqual(code, 1)
        self.assertIn("not found", report["error"])

    def test_default_free_space_limit_also_applies_before_an_item_exists(self):
        shutil.rmtree(self.checkout)
        usage = shutil._ntuple_diskusage(2**30, 2**29, 2**29)
        with patch.dict(CONFIG, {"limits": {}}), patch.object(shutil, "disk_usage", return_value=usage):
            with self.assertRaisesRegex(CommandError, "at least 1 GiB"):
                clones.ensure_repo("example/project")
        self.assertFalse(self.checkout.exists())

    def test_ensure_keeps_non_checkout_contents_and_the_release_record(self):
        self.missing_record(self.base)
        self.checkout.mkdir()
        (self.checkout / "precious.txt").write_text("keep\n")
        record = self.record()
        with self.assertRaisesRegex(CommandError, "not a checkout"):
            clones.ensure(self.item)
        self.assertEqual(self.record(), record)
        self.assertEqual((self.checkout / "precious.txt").read_text(), "keep\n")

    def test_partial_record_write_does_not_delete_the_checkout(self):
        first = self.commit(push=True)
        other = self.make_item("second")
        second = self.commit(other)

        def fail_second(path, data):
            if path == other.meta_path:
                raise OSError("disk full")
            write_json(path, data)

        with patch.object(clones, "write_json", side_effect=fail_second):
            report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertEqual(self.item.head_sha(), first)
        self.assertEqual(other.head_sha(), second)
        self.assertEqual(self.record()["head"], first)
        self.assertIsNone(self.record(other))
        self.assertTrue(pathlib.Path(report["bundle"]).is_file())

    def test_ensure_item_without_a_record_uses_default_origin_without_inventing_a_branch(self):
        shutil.rmtree(self.checkout)
        original = clones.run

        def local_clone(args, **kwargs):
            if args[:2] == ["git", "clone"]:
                self.assertEqual(args[3], "https://github.com/example/project.git")
                args = [*args[:3], self.upstream.as_uri(), *args[4:]]
            return original(args, **kwargs)

        with patch.object(clones, "run", side_effect=local_clone):
            result = clones.ensure(self.item)
        self.assertTrue(result["created"])
        self.assertIsNone(result["head"])
        self.assertFalse(git(self.checkout, "branch", "--list", "contrib/fix"))
        self.assertEqual(git(self.checkout, "branch", "--show-current"), "main")

    def test_nested_run_items_receive_release_records(self):
        nested = self.item.dir.parent / "sweep" / self.item.dir.name
        nested.parent.mkdir()
        self.item.dir.rename(nested)
        item = Item(nested)
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertEqual(report["items"], [str(nested)])
        self.assertEqual(clones.released(item)["head"], self.base)

    def prune(self, repo):
        git(repo, "reflog", "expire", "--expire=now", "--all")
        git(repo, "gc", "--prune=now")

    def discard_fork_tip(self, rewind):
        ref = "refs/heads/" + self.item.meta["branch"]
        if rewind:
            git(self.fork, "update-ref", ref, self.base)
        else:
            git(self.fork, "update-ref", "-d", ref)
        self.prune(self.fork)

    def test_deleted_fork_after_release_restores_from_bundle(self):
        head = self.commit(push=True)
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.discard_fork_tip(rewind=False)
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), head)
        self.assertEqual(self.record(), None)

    def test_rewound_fork_after_release_restores_from_bundle(self):
        head = self.commit(push=True)
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.discard_fork_tip(rewind=True)
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), head)

    def test_rewound_fork_before_release_does_not_block_bundle(self):
        head = self.commit(push=True)
        self.discard_fork_tip(rewind=True)
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), head)

    def test_local_ahead_of_fork_bundle_needs_only_origin_history(self):
        pushed = self.commit(push=True)
        git(self.checkout, "commit", "--allow-empty", "-m", "local work")
        head = self.item.head_sha()
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        git(self.seed, "bundle", "verify", report["bundle"])
        self.discard_fork_tip(rewind=True)
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), head)
        git(self.checkout, "cat-file", "-e", pushed + "^{commit}")

    def test_older_fork_does_not_block_local_ahead_restore(self):
        self.commit(push=True)
        git(self.checkout, "commit", "--allow-empty", "-m", "local work")
        head = self.item.head_sha()
        self.assertTrue(clones.release(self.checkout)["released"])
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), head)

    def test_mismatched_remote_continues_to_another_remote(self):
        head = self.commit(push=True)
        mirror = self.root / "mirror.git"
        self.command("git", "clone", "--bare", self.fork.as_uri(), str(mirror))
        git(self.checkout, "remote", "add", "mirror", mirror.as_uri())
        self.assertTrue(clones.release(self.checkout)["released"])
        self.discard_fork_tip(rewind=True)
        original = clones.run
        sources = []

        def observe(args, **kwargs):
            if args[3:4] == ["fetch"]:
                sources.append(args[4:])
            return original(args, **kwargs)

        with patch.object(clones, "run", side_effect=observe):
            clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), head)
        self.assertEqual(sources, [["fork", "refs/heads/contrib/fix"],
                                   ["mirror", "refs/heads/contrib/fix"]])

    def test_exhausted_sources_report_every_result(self):
        self.commit(push=True)
        head = "a" * 40
        record = self.missing_record(head)
        with self.assertRaises(CommandError) as error:
            clones.ensure(self.item)
        message = str(error.exception)
        for remote in ("origin", "fork"):
            self.assertIn(remote + " refs/heads/contrib/fix", message)
            self.assertIn(remote + " " + head, message)
        self.assertIn("returned", message)
        self.assertIn("failed", message)
        self.assertEqual(self.record(), record)
        self.assertFalse(git(self.checkout, "branch", "--list", "contrib/fix"))

    def preserve_nonbranch_ref(self, ref, annotated=False):
        head = self.commit()
        if annotated:
            git(self.checkout, "tag", "-a", ref.removeprefix("refs/tags/"), "-m", "saved work", head)
        else:
            git(self.checkout, "update-ref", ref, head)
        tip = git(self.checkout, "rev-parse", ref)
        git(self.checkout, "checkout", "main")
        git(self.checkout, "branch", "-f", "contrib/fix", self.base)
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertIsNotNone(report["bundle"])
        self.assertEqual(self.record()["bundle"], report["bundle"])
        heads = self.command("git", "bundle", "list-heads", report["bundle"])
        self.assertIn(tip + " " + ref, heads)
        result = clones.ensure(self.item)
        self.assertIn(ref, result["leftovers"]["restored"])
        self.assertEqual(git(self.checkout, "rev-parse", ref), tip)
        self.assertEqual(git(self.checkout, "rev-parse", ref + "^{commit}"), head)

    def test_local_tag_only_commit_is_bundled(self):
        self.preserve_nonbranch_ref("refs/tags/saved-work")

    def test_annotated_tag_only_commit_preserves_tag_object(self):
        self.preserve_nonbranch_ref("refs/tags/saved-work", annotated=True)

    def test_other_local_ref_only_commit_is_bundled(self):
        self.preserve_nonbranch_ref("refs/keep/saved-work")

    def test_bundle_must_verify_tag_tip(self):
        head = self.commit()
        git(self.checkout, "tag", "saved-work", head)
        original = clones.git

        def missing_tag(repo, *args, **kwargs):
            result = original(repo, *args, **kwargs)
            if args[:2] == ("bundle", "list-heads"):
                return "\n".join(line for line in result.splitlines() if not line.endswith("refs/tags/saved-work"))
            return result

        with patch.object(clones, "git", side_effect=missing_tag):
            self.assert_kept("saved-work")

    def test_tag_changed_during_bundle_creation_keeps_checkout(self):
        head = self.commit()
        git(self.checkout, "tag", "saved-work", head)
        original = clones.git

        def move_tag(repo, *args, **kwargs):
            result = original(repo, *args, **kwargs)
            if args[:2] == ("bundle", "list-heads"):
                git(self.checkout, "tag", "-f", "saved-work", self.base)
            return result

        with patch.object(clones, "git", side_effect=move_tag):
            self.assert_kept("changed")

    def test_status_config_cannot_hide_untracked_files(self):
        git(self.checkout, "config", "status.showUntrackedFiles", "no")
        (self.checkout / "precious.txt").write_text("keep\n")
        self.assertFalse(git(self.checkout, "status", "--porcelain"))
        self.assertTrue(clones.release(self.checkout)["released"])
        clones.ensure(self.item)
        self.assertEqual((self.checkout / "precious.txt").read_text(), "keep\n")

    def test_global_status_config_cannot_hide_untracked_files(self):
        config = self.root / "gitconfig"
        config.write_text("[status]\n\tshowUntrackedFiles = no\n")
        (self.checkout / "precious.txt").write_text("keep\n")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            self.assertFalse(git(self.checkout, "status", "--porcelain"))
            self.assertTrue(clones.release(self.checkout)["released"])
        clones.ensure(self.item)
        self.assertEqual((self.checkout / "precious.txt").read_text(), "keep\n")

    def add_submodule(self, parent=None, path="modules/child"):
        if parent is None:
            parent = self.checkout
            git(parent, "checkout", self.item.meta["branch"])
        git(parent, "-c", "protocol.file.allow=always", "submodule", "add", self.upstream.as_uri(), path)
        git(parent, "commit", "-m", "add submodule")
        submodule = parent / path
        self.identity(submodule)
        return submodule

    def test_submodule_unpushed_commit_keeps_checkout(self):
        child = self.add_submodule()
        git(child, "commit", "--allow-empty", "-m", "child work")
        git(self.checkout, "add", "modules/child")
        git(self.checkout, "commit", "-m", "record child work")
        self.assertFalse(git(self.checkout, "status", "--porcelain"))
        self.assert_kept("submodule modules/child")

    def test_submodule_other_branch_unpushed_commit_keeps_checkout(self):
        child = self.add_submodule()
        git(child, "checkout", "-b", "local-work")
        git(child, "commit", "--allow-empty", "-m", "child branch work")
        git(child, "checkout", "main")
        self.assert_kept("submodule modules/child")

    def test_submodule_detached_unpushed_commit_keeps_checkout(self):
        child = self.add_submodule()
        git(child, "checkout", "--detach")
        git(child, "commit", "--allow-empty", "-m", "child detached work")
        git(self.checkout, "add", "modules/child")
        git(self.checkout, "commit", "-m", "record child work")
        self.assert_kept("submodule modules/child")

    def test_submodule_stash_keeps_checkout(self):
        child = self.add_submodule()
        (child / "file.txt").write_text("child stash\n")
        git(child, "stash", "push")
        self.assertFalse(git(self.checkout, "status", "--porcelain"))
        self.assert_kept("submodule modules/child")

    def test_submodule_ignore_config_cannot_hide_untracked_work(self):
        child = self.add_submodule()
        git(self.checkout, "config", "submodule.modules/child.ignore", "all")
        git(child, "config", "status.showUntrackedFiles", "no")
        (child / "precious.txt").write_text("child work\n")
        self.assert_kept("submodule modules/child")

    def test_submodule_ignore_config_cannot_hide_tracked_work(self):
        child = self.add_submodule()
        git(self.checkout, "config", "diff.ignoreSubmodules", "all")
        (child / "file.txt").write_text("child work\n")
        self.assert_kept("submodule modules/child")

    def test_nested_submodule_stash_keeps_checkout(self):
        child = self.add_submodule()
        nested = self.add_submodule(child, "nested")
        git(self.checkout, "add", "modules/child")
        git(self.checkout, "commit", "-m", "record nested module")
        (nested / "file.txt").write_text("nested work\n")
        git(nested, "stash", "push")
        self.assert_kept("submodule modules/child/nested")

    def test_clean_remote_submodule_can_be_released(self):
        child = self.add_submodule()
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        clones.ensure(self.item)
        self.assertIsNone(self.record())
        git(self.checkout, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "--recursive")
        self.assertEqual(git(child, "rev-parse", "HEAD"), self.base)

    def test_ignored_files_remain_disposable(self):
        (self.checkout / ".gitignore").write_text(".env\n")
        git(self.checkout, "add", ".gitignore")
        git(self.checkout, "commit", "-m", "ignore environment file")
        (self.checkout / ".env").write_text("DISPOSABLE=value\n")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        clones.ensure(self.item)
        self.assertFalse((self.checkout / ".env").exists())

    def test_rewritten_origin_reports_missing_bundle_prerequisites(self):
        self.commit()
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        record = self.record()
        git(self.seed, "checkout", "--orphan", "replacement")
        git(self.seed, "commit", "-am", "replacement history")
        git(self.seed, "push", "--force", "origin", "replacement:main")
        self.prune(self.upstream)
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                with self.assertRaisesRegex(CommandError, "prerequisite commits are missing from origin") as error:
                    clones.ensure(self.item)
                self.assertIn(report["bundle"], str(error.exception))
                self.assertEqual(self.record(), record)

    def advance_main(self):
        (self.seed / "later.txt").write_text("later\n")
        git(self.seed, "add", ".")
        git(self.seed, "commit", "-m", "advance main")
        git(self.seed, "push", "origin", "main")
        return git(self.seed, "rev-parse", "HEAD")

    def test_failed_ensure_retry_never_accepts_moved_default_branch(self):
        self.item.meta["branch"] = "main"
        self.item.save()
        self.assertTrue(clones.release(self.checkout)["released"])
        record = self.record()
        moved = self.advance_main()
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                with self.assertRaisesRegex(CommandError, "move the incomplete clone aside"):
                    clones.ensure(self.item)
                self.assertEqual(self.record(), record)
                self.assertEqual(git(self.checkout, "rev-parse", "refs/heads/main"), moved)
                self.assertTrue((self.checkout / ".git" / "factory-restoring").is_file())

    def test_failed_ensure_resumes_and_removes_marker_on_success(self):
        head = "a" * 40
        self.missing_record(head)
        with self.assertRaises(CommandError):
            clones.ensure(self.item)
        marker = self.checkout / ".git" / "factory-restoring"
        self.assertTrue(marker.is_file())
        data = read_json(self.item.meta_path)
        data["released"]["head"] = self.base
        write_json(self.item.meta_path, data)
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), self.base)
        self.assertEqual(git(self.checkout, "branch", "--show-current"), "contrib/fix")
        self.assertFalse(marker.exists())
        self.assertIsNone(self.record())

    def test_failed_clone_configuration_still_marks_incomplete_checkout(self):
        self.item.meta["branch"] = "main"
        self.item.save()
        self.assertTrue(clones.release(self.checkout)["released"])
        record = self.record()
        moved = self.advance_main()
        original = clones.git

        def fail_config(repo, *args, **kwargs):
            if args[:2] == ("config", "user.name"):
                raise CommandError("cannot configure clone")
            return original(repo, *args, **kwargs)

        with patch.object(clones, "git", side_effect=fail_config):
            with self.assertRaisesRegex(CommandError, "cannot configure"):
                clones.ensure(self.item)
        with self.assertRaisesRegex(CommandError, "move the incomplete clone aside"):
            clones.ensure(self.item)
        self.assertEqual(self.record(), record)
        self.assertEqual(git(self.checkout, "rev-parse", "main"), moved)

    def test_release_refuses_an_incomplete_restore(self):
        self.item.meta["branch"] = "main"
        self.item.save()
        self.assertTrue(clones.release(self.checkout)["released"])
        record = self.record()
        self.advance_main()
        with self.assertRaises(CommandError):
            clones.ensure(self.item)
        report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertIn("incomplete", " ".join(report["why"]))
        self.assertEqual(self.record(), record)
        self.assertTrue(self.checkout.is_dir())

    def test_restore_rechecks_tip_before_clearing_record(self):
        head = self.commit()
        self.assertTrue(clones.release(self.checkout)["released"])
        record = self.record()
        original = clones.git

        def move_after_checkout(repo, *args, **kwargs):
            result = original(repo, *args, **kwargs)
            if args == ("checkout", "contrib/fix"):
                original(repo, "update-ref", "refs/heads/contrib/fix", self.base)
            return result

        with patch.object(clones, "git", side_effect=move_after_checkout):
            with self.assertRaisesRegex(CommandError, head):
                clones.ensure(self.item)
        self.assertEqual(self.record(), record)
        self.assertTrue((self.checkout / ".git" / "factory-restoring").is_file())

    def drop_record(self):
        data = read_json(self.item.meta_path)
        data.pop("released")
        write_json(self.item.meta_path, data)
        self.item.meta = data

    def interrupted_restore(self):
        """Release an unpushed commit, hide its bundle and let ensure fail after it cloned."""
        head = self.commit()
        self.assertTrue(clones.release(self.checkout)["released"])
        bundle = pathlib.Path(self.record()["bundle"])
        hidden = bundle.with_suffix(".away")
        bundle.rename(hidden)
        with self.assertRaises(CommandError):
            clones.ensure(self.item)
        marker = self.checkout / ".git" / "factory-restoring"
        self.assertEqual(json.loads(marker.read_text()),
                         {"item": str(self.item.dir), "branch": "contrib/fix", "head": head, "released": True})
        return head, bundle, hidden, marker

    def test_unfinished_restore_without_a_record_never_reports_success(self):
        head, _, _, marker = self.interrupted_restore()
        self.drop_record()
        for _ in range(2):
            with self.assertRaisesRegex(CommandError, "no release record"):
                clones.ensure(self.item)
        self.assertTrue(marker.is_file())
        self.assertNotIn("contrib/fix", git(self.checkout, "branch", "--format=%(refname:short)").splitlines())

    def test_unfinished_restore_without_a_record_accepts_only_the_marked_tip(self):
        head, bundle, hidden, marker = self.interrupted_restore()
        self.drop_record()
        git(self.checkout, "branch", "contrib/fix", self.base)
        with self.assertRaisesRegex(CommandError, "expected head " + head):
            clones.ensure(self.item)
        self.assertTrue(marker.is_file())
        git(self.checkout, "branch", "-D", "contrib/fix")
        hidden.rename(bundle)
        git(self.checkout, "fetch", str(bundle), "refs/heads/contrib/fix:refs/heads/contrib/fix")
        result = clones.ensure(self.item)
        self.assertEqual(result["head"], head)
        self.assertFalse(marker.exists())

    def test_unfinished_restore_for_another_item_is_not_taken_over(self):
        other = self.make_item("other")
        self.interrupted_restore()
        record = self.record(other)
        with self.assertRaisesRegex(CommandError, "still being restored for"):
            clones.ensure(other)
        self.assertEqual(self.record(other), record)

    def test_unfinished_restore_refuses_when_its_release_record_disappeared(self):
        _, _, _, marker = self.interrupted_restore()
        state = json.loads(marker.read_text())
        self.assertTrue(state["released"])
        state["head"] = None
        marker.write_text(json.dumps(state))
        self.drop_record()
        for _ in range(2):
            with self.assertRaisesRegex(CommandError, "no longer has"):
                clones.ensure(self.item)
        self.assertTrue(marker.is_file())

    def test_unfinished_restore_recognises_its_item_under_another_spelling(self):
        head, bundle, hidden, marker = self.interrupted_restore()
        state = json.loads(marker.read_text())
        state["item"] = str(self.item.dir) + "/"
        marker.write_text(json.dumps(state))
        hidden.rename(bundle)
        self.assertEqual(clones.ensure(self.item)["head"], head)
        self.assertFalse(marker.exists())

    def test_failed_clone_does_not_take_over_another_restore(self):
        other = self.make_item("other")
        self.interrupted_restore()
        marker = self.checkout / ".git" / "factory-restoring"
        before = marker.read_text()
        with self.assertRaises(CommandError):
            clones._clone(self.checkout, self.upstream.as_uri(), {}, restoring={"item": str(other.dir), "branch": "contrib/other", "head": None, "released": True})
        self.assertEqual(marker.read_text(), before)

    def test_new_item_clone_leaves_no_marker(self):
        shutil.rmtree(self.checkout)
        fresh = self.make_item("fresh", create_branch=False)
        real = clones.run

        def local_clone(command, **kwargs):
            if command[:2] == ["git", "clone"]:
                command = [*command[:3], self.upstream.as_uri(), command[4]]
            return real(command, **kwargs)

        with patch.object(clones, "run", side_effect=local_clone):
            result = clones.ensure(fresh)
        self.assertTrue(result["created"])
        self.assertIsNone(result["head"])
        self.assertFalse((self.checkout / ".git" / "factory-restoring").exists())

    def test_submodule_pushed_commit_without_a_local_tracking_ref_can_be_released(self):
        child = self.add_submodule()
        git(child, "checkout", "-b", "feature")
        git(child, "commit", "--allow-empty", "-m", "child feature")
        git(child, "push", self.upstream.as_uri(), "feature")
        git(child, "checkout", "main")
        self.assertTrue(git(child, "rev-list", "feature", "--not", "--remotes"))
        git(self.checkout, "push", "fork", "contrib/fix")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)

    def test_submodule_commit_whose_remote_branch_was_deleted_keeps_checkout(self):
        child = self.add_submodule()
        git(child, "checkout", "-b", "feature")
        git(child, "commit", "--allow-empty", "-m", "child feature")
        git(child, "push", "origin", "feature")
        work = git(child, "rev-parse", "HEAD")
        git(child, "checkout", "main")
        git(self.upstream, "branch", "-D", "feature")
        self.assertFalse(git(self.checkout, "status", "--porcelain"))
        self.assertFalse(git(child, "rev-list", "feature", "--not", "--remotes"))
        report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertIn("submodule modules/child", " ".join(report["why"]))
        self.assertEqual(git(child, "rev-parse", "feature"), work)
        self.assertIsNone(self.record())

    def test_cli_idle_requires_loop_integration(self):
        with patch.object(nextaction, "code_items", None, create=True):
            code, report = self.invoke("release", "--idle")
        self.assertEqual(code, 1)
        self.assertIn("integration", report["error"])
        self.assertTrue(self.checkout.exists())
        with patch.object(nextaction, "code_items", return_value={self.item.dir}, create=True) as active:
            code, report = self.invoke("release", "--idle")
        self.assertEqual(code, 0)
        self.assertEqual(report["reports"], [])
        active.assert_called_once_with()

    def test_idle_requires_no_recent_use_lease_or_session(self):
        self.assertEqual([row["checkout"] for row in clones.release_idle(set(), dry_run=True)["reports"]], [str(self.checkout)])
        (self.checkout / "file.txt").write_text("recent\n")
        self.assertEqual(clones.release_idle(set(), dry_run=True)["reports"], [])
        self.age(self.checkout)
        self.assertTrue(leases.acquire("worker-1:implement", "implement", "example/project")["ok"])
        try:
            self.assertEqual(clones.release_idle(set(), dry_run=True)["reports"], [])
        finally:
            leases.release("worker-1:implement")
        self.age(self.checkout)
        with patch.object(shiftlock, "ROOT", self.root):
            lock = self.root / ".shift-lock-express-2.json"
            write_json(lock, {"owner": "auto-express-event-2026-12-22-1343-s2-example-project-2672-abcd1234",
                              "acquired_at": iso(), "expires_at": iso(now() + dt.timedelta(hours=1)), "generation": "g"})
            self.assertEqual(clones.release_idle(set(), dry_run=True)["reports"], [])
            lock.unlink()

    def test_release_renames_checkout_aside_before_deleting(self):
        seen = []
        original = shutil.rmtree

        def observe(path, *args, **kwargs):
            path = pathlib.Path(path)
            if ".deleting-" in path.name:
                seen.append((path.name, self.checkout.exists(), path.exists()))
                self.assertFalse(self.checkout.exists())
            return original(path, *args, **kwargs)

        with patch.object(shutil, "rmtree", side_effect=observe):
            report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0][0].startswith(".example__project.deleting-"))
        self.assertFalse(seen[0][1])
        self.assertTrue(seen[0][2])
        self.assertFalse(self.checkout.exists())

    def test_two_releases_never_overlap(self):
        held, release_it = threading.Event(), threading.Event()
        result, worker = {}, None

        def hold():
            with clones._release_lock(blocking=True):
                held.set()
                release_it.wait(5)

        holder = threading.Thread(target=hold)
        holder.start()
        self.assertTrue(held.wait(5))
        try:
            self.assertEqual(clones.release_idle(set(), dry_run=True), {"reports": [], "bytes": 0})
            self.assertEqual(clones.release(self.checkout, dry_run=True)["status"], "busy")
            finished = threading.Event()

            def run():
                result["report"] = clones.release(self.checkout)
                finished.set()

            worker = threading.Thread(target=run)
            worker.start()
            time.sleep(0.2)
            self.assertFalse(finished.is_set(), "a second release waits for the first")
        finally:
            release_it.set()
            holder.join(5)
        worker.join(10)
        self.assertTrue(result["report"]["released"], result)

    def test_ensure_waits_while_checkout_is_being_released(self):
        self.assertTrue(clones.release(self.checkout)["released"])
        started, result = threading.Event(), {}
        with clones._checkout_lock(self.checkout.resolve(), blocking=True):
            def restore():
                started.set()
                result["value"] = clones.ensure(self.item)

            worker = threading.Thread(target=restore)
            worker.start()
            self.assertTrue(started.wait(5))
            time.sleep(0.2)
            self.assertTrue(worker.is_alive(), "ensure waits for the checkout lock")
            self.assertFalse(self.checkout.exists())
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertTrue(result["value"]["created"])
        self.assertEqual(self.item.head_sha(), self.base)

    def test_reap_idle_releases_idle_checkouts(self):
        self.age(self.checkout)
        result = clones.reap_idle()
        self.assertEqual([report["checkout"] for report in result["reports"]], [str(self.checkout)])
        self.assertTrue(result["reports"][0]["released"], result)
        self.assertFalse(self.checkout.exists())

    def test_a_background_pass_is_bounded_and_leaves_what_must_stay_alone_for_hours(self):
        others = [self.root / "repos" / f"example__other{number}" for number in range(3)]
        for number, other in enumerate(others):
            self.command("git", "clone", self.upstream.as_uri(), str(other))
            self.age(other, minutes=300 - number)
        (others[0] / "big.bin").write_bytes(b"0" * (clones.MAX_LEFTOVER_BYTES + 1))
        self.age(others[0], minutes=300)
        self.age()
        with patch.object(clones, "REAP_BATCH", 2):
            first, second = clones.reap_idle()["reports"], clones.reap_idle()["reports"]
        self.assertEqual([(report["checkout"], report["released"]) for report in first], [(str(others[0]), False), (str(others[1]), True)],
                         "the longest unused go first")
        self.assertEqual([report["checkout"] for report in second], [str(others[2]), str(self.checkout)], "the refused one is not tried again")

    def test_a_background_pass_stops_when_a_remote_refuses(self):
        other = self.root / "repos" / "example__other"
        self.command("git", "clone", self.upstream.as_uri(), str(other))
        for path in (other, self.checkout):
            self.age(path)
        self.upstream.rename(self.root / "gone.git")
        reports = clones.reap_idle()["reports"]
        self.assertEqual([report["status"] for report in reports], ["error"], "GitHub said no once; the rest waits for the next pass")
        self.assertTrue(other.exists() and self.checkout.exists())

    def test_space_is_short_below_the_clone_limit(self):
        for free, short in ((5, True), (20, False)):
            with patch.dict(CONFIG, limits={"min_clone_free_gib": 12}), \
                    patch.object(clones.shutil, "disk_usage", return_value=shutil._ntuple_diskusage(100 * 2**30, (100 - free) * 2**30, free * 2**30)):
                self.assertEqual(clones.space_short(), short)

    def test_staged_untracked_and_caches_round_trip(self):
        (self.checkout / "file.txt").write_text("staged\n")
        git(self.checkout, "add", "file.txt")
        (self.checkout / "new.txt").write_text("new\n")
        for cache in (".cache", "coverage", ".turbo"):
            (self.checkout / cache).mkdir()
            (self.checkout / cache / "x").write_text("junk\n")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertIn("refs/factory/leftover/", self.command("git", "bundle", "list-heads", report["bundle"]))
        clones.ensure(self.item)
        self.assertEqual((self.checkout / "file.txt").read_text(), "staged\n")
        self.assertEqual((self.checkout / "new.txt").read_text(), "new\n")
        for cache in (".cache", "coverage", ".turbo"):
            self.assertFalse((self.checkout / cache).exists())

    def test_large_stash_file_is_refused_naming_it(self):
        (self.checkout / "file.txt").write_bytes(b"x" * (21 * 1024 ** 2))
        git(self.checkout, "stash", "push")
        report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertIn("file.txt", " ".join(report["why"]))
        self.assertIn("20 MB", " ".join(report["why"]))
        self.assertTrue(self.checkout.exists())
        self.assertEqual(len(git(self.checkout, "stash", "list").splitlines()), 1)

    def test_unverified_bundle_keeps_checkout(self):
        self.commit()
        with patch.object(clones, "_verify_bundle", side_effect=CommandError("bundle restore check failed")):
            report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertIn("bundle restore check failed", " ".join(report["why"]))
        self.assertTrue(self.checkout.exists())
        self.assertIsNone(self.record())
        self.assertEqual(list((self.root / "archive").glob("*.bundle")), [])

    def test_release_saves_and_removes_idle_own_worktree(self):
        worktree = self.root / "worktrees" / "baseline"
        git(self.checkout, "worktree", "add", "-b", "contrib/baseline", str(worktree), "origin/main")
        (worktree / "file.txt").write_text("baseline work\n")
        other = self.make_item("baseline", create_branch=False)
        other.meta.update(clone=str(worktree), branch="contrib/baseline")
        other.save()
        self.age(worktree)
        self.age(self.checkout)
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertFalse(self.checkout.exists())
        self.assertFalse(worktree.exists())
        self.assertIsNotNone(self.record(other)["bundle"])
        result = clones.ensure(Item(other.dir))
        self.assertEqual((worktree / "file.txt").read_text(), "baseline work\n")
        self.assertTrue(any("/worktree-" in ref for ref in result["leftovers"]["restored"]), result)

    def test_a_comparison_worktree_goes_with_its_clone_wherever_the_factory_works(self):
        """2026-12-22: bases left in baselines/, validation/ and /tmp kept 23 of 80 checkouts."""
        scratch = self.root.parent / f"{self.root.name}-scratch"
        scratch.mkdir()
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        places = [self.root / "baselines" / "one", scratch / "two"]
        for worktree in places:
            git(self.checkout, "worktree", "add", "--detach", str(worktree), self.base)
        (places[1] / "notes.txt").write_text("keep\n")
        for path in (*places, self.checkout):
            self.age(path)
        with patch.object(clones, "SCRATCH", ()):
            report = clones.release(self.checkout)
            self.assertFalse(report["released"])
            self.assertIn(f"{places[1]} is outside the places the factory works in", " ".join(report["why"]))
            self.assertTrue(all(path.exists() for path in (*places, self.checkout)))
        with patch.object(clones, "SCRATCH", (scratch,)):
            report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertFalse(any(path.exists() for path in (*places, self.checkout)))
        ref = self.record()["leftovers"]["worktrees"][0]["ref"]
        self.assertIn("worktree-two", ref)
        self.assertIn(ref, git(self.upstream, "bundle", "list-heads", self.record()["bundle"]))

    def test_release_refuses_busy_own_worktree(self):
        worktree = self.root / "review-worktrees" / "baseline"
        git(self.checkout, "worktree", "add", "-b", "contrib/baseline", str(worktree), "origin/main")
        self.age(self.checkout)
        report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertIn(str(worktree), " ".join(report["why"]))
        self.assertIn("not idle", " ".join(report["why"]))
        self.assertTrue(worktree.exists() and self.checkout.exists())

    def test_release_compacts_older_bundle_after_repointing_sibling(self):
        first = self.commit()
        other = self.make_item("second")
        second = self.commit(other)
        r1 = clones.release(self.checkout)
        self.assertTrue(r1["released"], r1)
        old = pathlib.Path(r1["bundle"])
        clones.ensure(self.item)
        clones.ensure(other)
        git(self.checkout, "checkout", self.item.meta["branch"])
        (self.checkout / "file.txt").write_text("advanced\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "advance")
        advanced = self.item.head_sha()
        r2 = clones.release(self.checkout)
        self.assertTrue(r2["released"], r2)
        new = pathlib.Path(r2["bundle"])
        self.assertNotEqual(old, new)
        self.assertFalse(old.exists())
        self.assertEqual(self.record(other)["bundle"], str(new))
        self.assertEqual(self.record(other)["head"], second)
        self.assertEqual(self.record()["head"], advanced)
        self.assertEqual(r2["compacted"]["removed"], [str(old)])

    def test_release_keeps_bundle_holding_unique_commit(self):
        first = self.commit()
        r1 = clones.release(self.checkout)
        old = pathlib.Path(r1["bundle"])
        clones.ensure(self.item)
        git(self.checkout, "checkout", self.item.meta["branch"])
        git(self.checkout, "reset", "--hard", self.base)
        (self.checkout / "file.txt").write_text("divergent\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "divergent")
        r2 = clones.release(self.checkout)
        self.assertTrue(r2["released"], r2)
        self.assertTrue(old.exists())
        self.assertEqual([entry["bundle"] for entry in r2["compacted"]["kept"]], [str(old)])
        self.assertNotIn(first, self.command("git", "bundle", "list-heads", r2["bundle"]))

    def test_compact_archive_dry_run_and_real(self):
        first = self.commit()
        r1 = clones.release(self.checkout)
        old = pathlib.Path(r1["bundle"])
        clones.ensure(self.item)
        git(self.checkout, "checkout", self.item.meta["branch"])
        git(self.checkout, "reset", "--hard", self.base)
        (self.checkout / "file.txt").write_text("divergent\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "divergent")
        r2 = clones.release(self.checkout)
        new = pathlib.Path(r2["bundle"])
        self.assertTrue(old.exists())
        sibling = self.make_item("sibling", create_branch=False)
        sibling.meta["released"] = {"at": "2026-01-01T00:00:00+00:00", "branch": "contrib/sibling", "head": first,
                                    "base": self.base, "origin": self.upstream.as_uri(),
                                    "remotes": {"origin": {"url": self.upstream.as_uri()}, "fork": {"url": self.fork.as_uri()}},
                                    "bundle": str(old)}
        sibling.save()
        git(self.seed, "fetch", str(old), "refs/heads/contrib/fix:refs/heads/recovered")
        git(self.seed, "push", str(self.fork), "refs/heads/recovered:refs/heads/contrib/fix")
        code, dry = self.invoke("compact-archive", "--dry-run")
        self.assertEqual(code, 0, dry)
        self.assertEqual(dry["removed"], [str(old)])
        self.assertTrue(old.exists())
        self.assertEqual(read_json(sibling.meta_path)["released"]["bundle"], str(old))
        code, real = self.invoke("compact-archive")
        self.assertEqual(code, 0, real)
        self.assertEqual(real["removed"], [str(old)])
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertEqual(read_json(sibling.meta_path)["released"]["bundle"], str(new))

    def test_compact_archive_keeps_unique_commit(self):
        self.commit()
        r1 = clones.release(self.checkout)
        old = pathlib.Path(r1["bundle"])
        clones.ensure(self.item)
        git(self.checkout, "checkout", self.item.meta["branch"])
        git(self.checkout, "reset", "--hard", self.base)
        (self.checkout / "file.txt").write_text("divergent\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "divergent")
        clones.release(self.checkout)
        code, report = self.invoke("compact-archive")
        self.assertEqual(code, 0, report)
        self.assertEqual(report["removed"], [])
        self.assertEqual([entry["bundle"] for entry in report["kept"]], [str(old)])
        self.assertTrue(old.exists())

    def test_clone_releases_idle_checkouts_lru_until_room(self):
        other = self.root / "repos" / "other__project"
        self.command("git", "clone", self.upstream.as_uri(), str(other))
        self.age(self.checkout, minutes=120)
        self.age(other, minutes=60)
        target = self.root / "repos" / "target__project"
        calls = []
        real = clones._release_locked

        def observe(checkout, dry_run=False, active=None):
            calls.append(pathlib.Path(checkout).resolve())
            return real(checkout, dry_run=dry_run, active=active)

        def usage(_path):
            existing = sum(1 for candidate in (self.checkout, other) if candidate.exists())
            free = (14 - existing * 5) * 2**30
            return shutil._ntuple_diskusage(100 * 2**30, 100 * 2**30 - free, free)

        original = clones.run

        def local_clone(args, **kwargs):
            if args[:2] == ["git", "clone"]:
                self.assertEqual(args[2:4], ["--filter=blob:none", "https://github.com/target/project.git"])
                args = [*args[:3], self.upstream.as_uri(), *args[4:]]
            return original(args, **kwargs)

        with patch.dict(CONFIG, {"limits": {**CONFIG["limits"], "min_clone_free_gib": 12}}), \
                patch.object(clones, "_release_locked", side_effect=observe), \
                patch.object(shutil, "disk_usage", side_effect=usage), \
                patch.object(clones, "run", side_effect=local_clone):
            result = clones.ensure_repo("target/project")
        self.assertEqual(result, target)
        self.assertTrue(target.exists())
        self.assertEqual(calls, [self.checkout.resolve(), other.resolve()])
        self.assertFalse(self.checkout.exists())
        self.assertFalse(other.exists())

    def test_clone_refuses_when_idle_release_cannot_free_enough(self):
        other = self.root / "repos" / "other__project"
        self.command("git", "clone", self.upstream.as_uri(), str(other))
        self.age(self.checkout)
        self.age(other)
        self.assertTrue(leases.acquire("worker-1:implement", "implement", "example/project")["ok"])
        self.addCleanup(leases.release, "worker-1:implement")
        usage = shutil._ntuple_diskusage(100 * 2**30, 95 * 2**30, 5 * 2**30)
        with patch.dict(CONFIG, {"limits": {**CONFIG["limits"], "min_clone_free_gib": 12}}), \
                patch.object(shutil, "disk_usage", return_value=usage):
            with self.assertRaises(CommandError) as error:
                clones.ensure_repo("target/project")
        message = str(error.exception)
        self.assertIn("12 GiB", message)
        self.assertIn(str(self.checkout), message)
        self.assertIn("leased by worker-1", message)
        self.assertFalse((self.root / "repos" / "target__project").exists())
        self.assertFalse(other.exists())

    def test_clone_space_limit_is_twelve_gib(self):
        config = read_json(pathlib.Path(__file__).resolve().parent.parent / "factory.config.json")
        self.assertEqual(config["limits"]["min_clone_free_gib"], 12)

    def test_status_answers_from_saved_size_without_git_walks(self):
        first = clones.status()
        self.assertTrue((self.root / "clone-measurements.json").exists())
        with patch.object(clones.clean, "size", side_effect=AssertionError("size walk is slow")), \
                patch.object(clones, "_bundle_refs", side_effect=AssertionError("ref walk is slow")):
            second = clones.status()
        self.assertEqual(second[0]["size"], first[0]["size"])
        self.assertTrue(second[0]["idle"])
        self.assertEqual(second[0]["why"], [])


    def test_bundle_restores_unpushed_branch_and_leftovers_together(self):
        head = self.commit()
        (self.checkout / "file.txt").write_text("dirty\n")
        (self.checkout / "new.txt").write_text("new\n")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        heads = self.command("git", "bundle", "list-heads", report["bundle"])
        self.assertIn("refs/heads/contrib/fix", heads)
        self.assertIn("refs/factory/leftover/", heads)
        clones.ensure(self.item)
        self.assertEqual(self.item.head_sha(), head)
        self.assertEqual((self.checkout / "file.txt").read_text(), "dirty\n")
        self.assertEqual((self.checkout / "new.txt").read_text(), "new\n")

    def test_release_idle_keeps_active_worktree_item(self):
        worktree = self.root / "worktrees" / "active"
        git(self.checkout, "worktree", "add", "-b", "contrib/active", str(worktree), "origin/main")
        other = self.make_item("active", create_branch=False)
        other.meta.update(clone=str(worktree), branch="contrib/active")
        other.save()
        self.age(worktree)
        self.age(self.checkout)
        result = clones.release_idle({other.dir})
        self.assertFalse(any(report["released"] for report in result["reports"]), result)
        self.assertTrue(worktree.exists() and self.checkout.exists())

    def test_release_compaction_repoints_before_deleting_and_keeps_old_on_failure(self):
        first = self.commit()
        other = self.make_item("second")
        second = self.commit(other)
        r1 = clones.release(self.checkout)
        old = pathlib.Path(r1["bundle"])
        clones.ensure(self.item)
        clones.ensure(other)
        git(self.checkout, "checkout", self.item.meta["branch"])
        (self.checkout / "file.txt").write_text("advanced\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "advance")
        observed = []
        real = clones._repoint_records

        def watch(old_paths, new_path):
            observed.append(all(pathlib.Path(path).exists() for path in old_paths))
            return real(old_paths, new_path)

        with patch.object(clones, "_repoint_records", side_effect=watch):
            r2 = clones.release(self.checkout)
        self.assertTrue(r2["released"], r2)
        self.assertEqual(observed, [True], "records are repointed while the old bundle still exists")
        self.assertFalse(old.exists())
        middle = pathlib.Path(r2["bundle"])
        clones.ensure(self.item)
        clones.ensure(other)
        git(self.checkout, "checkout", self.item.meta["branch"])
        (self.checkout / "file.txt").write_text("again\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "advance again")
        with patch.object(clones, "_repoint_records", side_effect=OSError("disk full")):
            r3 = clones.release(self.checkout)
        self.assertTrue(r3["released"], r3)
        self.assertTrue(middle.exists(), "a bundle whose records could not be repointed stays")
        self.assertEqual([entry["bundle"] for entry in r3["compacted"]["kept"]], [str(middle)])

    def test_status_explains_leases_without_running_git_status(self):
        self.assertTrue(leases.acquire("worker-1:implement", "implement", "example/project")["ok"])
        self.addCleanup(leases.release, "worker-1:implement")
        with patch.object(clones, "_dirty", side_effect=AssertionError("status must not walk the checkout")):
            row = clones.status()[0]
        self.assertFalse(row["idle"])
        self.assertIn("leased by worker-1", " ".join(row["why"]))


    def test_release_idle_includes_worktrees_under_data_directory(self):
        worktree = self.root / "worktrees" / "baseline"
        git(self.checkout, "worktree", "add", "-b", "contrib/baseline", str(worktree), "origin/main")
        self.age(worktree)
        self.age(self.checkout)
        result = clones.release_idle(set())
        self.assertEqual([report["checkout"] for report in result["reports"]], [str(worktree), str(self.checkout)])
        self.assertTrue(all(report["released"] for report in result["reports"]), result)
        self.assertFalse(worktree.exists())
        self.assertFalse(self.checkout.exists())


    def test_bundle_collision_between_same_named_checkouts_keeps_both(self):
        second = self.root / "workspace" / "run1" / "example__project"
        second.parent.mkdir(parents=True)
        self.command("git", "clone", self.upstream.as_uri(), str(second))
        self.identity(second)
        other = self.make_item("second", checkout=second)
        first_head = self.commit(self.item)
        second_head = self.commit(other)
        self.age(second)
        self.age(self.checkout)
        fixed = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2)
        with patch.object(clones, "now", return_value=fixed):
            result = clones.release_idle(set())
        self.assertEqual({report["checkout"]: report["status"] for report in result["reports"]},
                         {str(self.checkout): "released", str(second): "released"}, result)
        bundles = sorted((self.root / "archive").glob("*.bundle"))
        self.assertEqual(len(bundles), 2)
        heads = " ".join(self.command("git", "bundle", "list-heads", str(bundle)) for bundle in bundles)
        self.assertIn(first_head, heads)
        self.assertIn(second_head, heads)

    def test_existing_bundle_at_target_is_not_removed(self):
        self.commit()
        fixed = dt.datetime(2026, 12, 22, 15, 0, tzinfo=dt.timezone.utc)
        with patch.object(clones, "now", return_value=fixed):
            target = clones._archive(self.checkout)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"keep me")
            report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertIn("bundle already exists", " ".join(report["why"]))
        self.assertEqual(target.read_bytes(), b"keep me")
        self.assertTrue(self.checkout.exists())
        self.assertIsNone(self.record())

    def test_nested_git_repository_is_refused_not_silently_lost(self):
        nested = self.checkout / "nested"
        self.command("git", "init", "-b", "main", str(nested))
        self.identity(nested)
        (nested / "secret.txt").write_text("precious\n")
        git(nested, "add", ".")
        git(nested, "commit", "-m", "nested work")
        (nested / "more.txt").write_text("dirty\n")
        self.assert_kept("untracked git repository nested")
        self.assertEqual((nested / "secret.txt").read_text(), "precious\n")
        self.assertEqual((nested / "more.txt").read_text(), "dirty\n")

    def test_linked_worktree_dirty_submodule_is_refused(self):
        child = self.add_submodule()
        worktree = self.root / "worktrees" / "sub"
        git(self.checkout, "worktree", "add", "-b", "contrib/sub", str(worktree), self.item.meta["branch"])
        self.command("git", "-C", str(worktree), "-c", "protocol.file.allow=always", "submodule", "update", "--init")
        (worktree / "modules" / "child" / "precious.txt").write_text("keep\n")
        self.age(worktree)
        self.age(self.checkout)
        report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertIn("submodule modules/child", " ".join(report["why"]))
        self.assertTrue((worktree / "modules" / "child" / "precious.txt").exists())
        self.assertTrue(self.checkout.exists())

    def test_retry_after_crash_during_clone_restores_the_branch(self):
        head = self.commit()
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        record = self.record()
        original = clones.run

        def crash(args, **kwargs):
            if args[:2] == ["git", "clone"]:
                original(args, **kwargs)
                raise SystemExit("killed after clone")
            return original(args, **kwargs)

        with patch.object(clones, "run", side_effect=crash):
            with self.assertRaises(SystemExit):
                clones.ensure(self.item)
        self.assertTrue(clones._sidecar_marker(self.checkout).exists())
        self.assertEqual(self.record(), record)
        result = clones.ensure(self.item)
        self.assertEqual(result["head"], head)
        self.assertEqual(git(self.checkout, "branch", "--show-current"), "contrib/fix")
        self.assertEqual(self.item.head_sha(), head)
        self.assertEqual((self.checkout / "file.txt").read_text(), "contrib/fix\n")
        self.assertIsNone(self.record())

    def test_partial_clone_without_usable_git_keeps_record(self):
        head = self.commit()
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        record = self.record()
        (self.checkout / ".git").mkdir(parents=True)
        (self.checkout / "partial.txt").write_text("half\n")
        clones._sidecar_marker(self.checkout).write_text(json.dumps(
            {"item": str(self.item.dir), "branch": "contrib/fix", "head": head, "released": True}))
        with self.assertRaisesRegex(CommandError, "move it aside"):
            clones.ensure(self.item)
        self.assertEqual(self.record(), record)

    def test_staged_only_content_is_restored(self):
        (self.checkout / "file.txt").write_text("staged only\n")
        git(self.checkout, "add", "file.txt")
        (self.checkout / "file.txt").write_text("base\n")
        self.assertEqual(git(self.checkout, "status", "--porcelain").strip(), "MM file.txt")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        heads = self.command("git", "bundle", "list-heads", report["bundle"])
        self.assertIn("/index", heads)
        clones.ensure(self.item)
        self.assertEqual(git(self.checkout, "status", "--porcelain").strip(), "MM file.txt")
        self.assertEqual(git(self.checkout, "show", ":file.txt"), "staged only")
        self.assertEqual((self.checkout / "file.txt").read_text(), "base\n")

    def test_staged_added_then_deleted_file_is_restored_staged(self):
        (self.checkout / "new.txt").write_text("new\n")
        git(self.checkout, "add", "new.txt")
        (self.checkout / "new.txt").unlink()
        self.assertEqual(git(self.checkout, "status", "--porcelain").strip(), "AD new.txt")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        clones.ensure(self.item)
        self.assertEqual(git(self.checkout, "status", "--porcelain").strip(), "AD new.txt")
        self.assertFalse((self.checkout / "new.txt").exists())

    def test_pathspec_magic_filenames_are_saved_literally(self):
        (self.checkout / "file.txt").write_text("changed\n")
        (self.checkout / "other.txt").write_text("other\n")
        (self.checkout / ":(exclude)other.txt").write_text("magic\n")
        (self.checkout / ":notes.txt").write_text("notes\n")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        clones.ensure(self.item)
        for name, text in (("file.txt", "changed\n"), ("other.txt", "other\n"),
                           (":(exclude)other.txt", "magic\n"), (":notes.txt", "notes\n")):
            self.assertEqual((self.checkout / name).read_text(), text, name)

    def test_nested_folder_named_like_a_cache_is_saved(self):
        (self.checkout / "docs" / "coverage").mkdir(parents=True)
        (self.checkout / "docs" / "coverage" / "notes.md").write_text("real work\n")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertIsNotNone(report["bundle"])
        clones.ensure(self.item)
        self.assertEqual((self.checkout / "docs" / "coverage" / "notes.md").read_text(), "real work\n")

    def test_top_level_cache_with_a_tracked_file_is_saved(self):
        git(self.checkout, "checkout", self.item.meta["branch"])
        (self.checkout / "coverage").mkdir()
        (self.checkout / "coverage" / "report.txt").write_text("tracked\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "tracked coverage")
        (self.checkout / "coverage" / "new.txt").write_text("real\n")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        clones.ensure(self.item)
        self.assertEqual((self.checkout / "coverage" / "new.txt").read_text(), "real\n")

    def test_extra_unpushed_branch_is_recorded_and_restored(self):
        git(self.checkout, "checkout", "-b", "side-work", self.base)
        (self.checkout / "side.txt").write_text("side\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "side")
        side_tip = git(self.checkout, "rev-parse", "HEAD")
        git(self.checkout, "checkout", "main")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertEqual(self.record()["bundle"], report["bundle"])
        result = clones.ensure(self.item)
        self.assertIn("refs/heads/side-work", result["leftovers"]["restored"])
        self.assertEqual(git(self.checkout, "rev-parse", "side-work"), side_tip)

    def test_detached_commit_is_saved_again_after_leftover_ref_restore(self):
        git(self.checkout, "checkout", "--detach")
        git(self.checkout, "commit", "--allow-empty", "-m", "detached work")
        head = git(self.checkout, "rev-parse", "HEAD")
        first = clones.release(self.checkout)
        self.assertTrue(first["released"], first)
        clones.ensure(self.item)
        git(self.checkout, "checkout", "--detach", head)
        second = clones.release(self.checkout)
        self.assertTrue(second["released"], second)
        record = self.record()
        self.assertIn("bundle", record)
        self.assertTrue(record["leftovers"].get("detached"))
        clones.ensure(self.item)
        self.assertEqual(git(self.checkout, "rev-parse", f"{head}^{{commit}}"), head)
        self.assertIsNone(self.record())

    def test_main_stash_and_branch_are_restored_for_worktree_item(self):
        worktree = self.root / "worktrees" / "wt"
        other = self.make_item("wt", create_branch=False)
        git(self.checkout, "worktree", "add", "-b", other.meta["branch"], str(worktree), "origin/main")
        other.meta["clone"] = str(worktree)
        other.save()
        (self.checkout / "file.txt").write_text("main stash\n")
        git(self.checkout, "stash", "push")
        git(self.checkout, "checkout", "-b", "mainonly", self.base)
        (self.checkout / "mainonly.txt").write_text("main branch\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "main only")
        main_tip = git(self.checkout, "rev-parse", "HEAD")
        git(self.checkout, "checkout", "main")
        self.age(worktree)
        self.age(self.checkout)
        result = clones.release_idle(set())
        self.assertEqual({row["checkout"] for row in result["reports"] if row["released"]},
                         {str(worktree), str(self.checkout)}, result)
        clones.ensure(other)
        self.assertEqual(len(git(worktree, "stash", "list").splitlines()), 1)
        self.assertIn("main stash", git(worktree, "stash", "show", "-p"))
        self.assertEqual(git(worktree, "rev-parse", "mainonly"), main_tip)

    def test_merge_in_progress_is_refused(self):
        git(self.checkout, "checkout", "-b", "side", self.base)
        (self.checkout / "file.txt").write_text("side\n")
        git(self.checkout, "commit", "-am", "side")
        git(self.checkout, "checkout", "main")
        (self.checkout / "file.txt").write_text("main\n")
        git(self.checkout, "commit", "-am", "main")
        with self.assertRaises(CommandError):
            git(self.checkout, "merge", "side")
        self.assert_kept("merge in progress")

    def test_rebase_in_progress_is_refused(self):
        git(self.checkout, "checkout", "-b", "side", self.base)
        (self.checkout / "file.txt").write_text("side\n")
        git(self.checkout, "commit", "-am", "side")
        git(self.checkout, "checkout", self.item.meta["branch"])
        (self.checkout / "file.txt").write_text("branch\n")
        git(self.checkout, "commit", "-am", "branch")
        with self.assertRaises(CommandError):
            git(self.checkout, "rebase", "side")
        report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertIn("rebase in progress", " ".join(report["why"]))
        self.assertTrue(self.checkout.exists())

    def test_write_during_size_or_compaction_cancels_release(self):
        self.commit()
        original = clones.clean.size

        def write_late(path):
            (self.checkout / "late.txt").write_text("late\n")
            return original(path)

        with patch.object(clones.clean, "size", side_effect=write_late):
            report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertIn("changed during release", " ".join(report["why"]))
        self.assertTrue(self.checkout.exists())
        self.assertEqual((self.checkout / "late.txt").read_text(), "late\n")

        def compact_late(checkout, bundle, remotes):
            (self.checkout / "late2.txt").write_text("late2\n")
            return {"removed": [], "kept": []}

        with patch.object(clones, "_compact_with", side_effect=compact_late):
            report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertIn("changed during release", " ".join(report["why"]))
        self.assertEqual((self.checkout / "late2.txt").read_text(), "late2\n")

    def test_lease_acquired_during_release_cancels_it(self):
        self.commit()
        original = clones.clean.size

        def lease_late(path):
            leases.acquire("worker-1:implement", "implement", "example/project")
            return original(path)

        self.addCleanup(leases.release, "worker-1:implement")
        with patch.object(clones.clean, "size", side_effect=lease_late):
            report = clones.release(self.checkout)
        self.assertFalse(report["released"], report)
        self.assertIn("leased by worker-1", " ".join(report["why"]))
        self.assertTrue(self.checkout.exists())

    def test_compaction_refetches_remote_before_deleting_old_bundle(self):
        self.commit(push=True)
        first = clones.release(self.checkout)
        old = pathlib.Path(first["bundle"])
        self.assertTrue(old.exists())
        clones.ensure(self.item)
        git(self.checkout, "checkout", self.item.meta["branch"])
        git(self.checkout, "reset", "--hard", self.base)
        (self.checkout / "file.txt").write_text("diverged\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "diverged")
        original = clones._compact_with

        def force_push_then_compact(checkout, new_bundle, remotes):
            git(self.fork, "update-ref", "refs/heads/contrib/fix", self.base)
            return original(checkout, new_bundle, remotes)

        with patch.object(clones, "_compact_with", side_effect=force_push_then_compact):
            second = clones.release(self.checkout)
        self.assertTrue(second["released"], second)
        self.assertTrue(old.exists(), "the old bundle holds a commit the remote no longer has")
        self.assertEqual([entry["bundle"] for entry in second["compacted"]["kept"]], [str(old)])

    def test_failed_bundle_fetch_keeps_release_record(self):
        (self.checkout / "file.txt").write_text("keep me\n")
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        bundle = pathlib.Path(report["bundle"])
        data = bundle.read_bytes()
        bundle.unlink()
        record = self.record()
        result = clones.ensure(self.item)
        self.assertEqual(self.record(), record)
        self.assertIn(str(bundle), " ".join(result["leftovers"]["how"]))
        self.assertEqual((self.checkout / "file.txt").read_text(), "base\n")
        bundle.write_bytes(data)
        clones.ensure(self.item)
        self.assertIsNone(self.record())
        self.assertEqual((self.checkout / "file.txt").read_text(), "keep me\n")

    def test_nested_file_edit_counts_as_recent_use(self):
        git(self.checkout, "checkout", self.item.meta["branch"])
        (self.checkout / "src").mkdir()
        (self.checkout / "src" / "code.py").write_text("old\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "add source")
        self.age(self.checkout)
        self.assertTrue(clones.status()[0]["idle"])
        (self.checkout / "src" / "code.py").write_text("new content\n")
        row = clones.status()[0]
        self.assertFalse(row["idle"])
        self.assertIn("used 0 minutes ago", " ".join(row["why"]))
        self.assertEqual(clones.release_idle(set(), dry_run=True)["reports"], [])
        self.assertTrue(clones.release(self.checkout)["released"])
        clones.ensure(self.item)
        self.assertEqual((self.checkout / "src" / "code.py").read_text(), "new content\n")

    def test_multiple_stashes_restore_in_order(self):
        for name in ("one", "two", "three"):
            (self.checkout / "file.txt").write_text(name + "\n")
            git(self.checkout, "stash", "push", "-m", name)
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        clones.ensure(self.item)
        messages = [line.split(": ")[-1] for line in git(self.checkout, "stash", "list").splitlines()]
        self.assertEqual(messages, ["three", "two", "one"])

    def test_worktree_detached_commit_says_how_to_get_it(self):
        worktree = self.root / "worktrees" / "detached"
        git(self.checkout, "worktree", "add", "--detach", str(worktree), self.base)
        git(worktree, "commit", "--allow-empty", "-m", "detached in worktree")
        head = git(worktree, "rev-parse", "HEAD")
        self.age(worktree)
        self.age(self.checkout)
        report = clones.release(self.checkout)
        self.assertTrue(report["released"], report)
        self.assertFalse(worktree.exists())
        result = clones.ensure(self.item)
        self.assertTrue(any("checkout --detach" in line for line in result["leftovers"]["how"]), result)
        self.assertEqual(git(self.checkout, "rev-parse", f"{head}^{{commit}}"), head)

    def test_status_does_not_claim_content_is_releasable(self):
        self.big_file(self.checkout, "big.bin")
        row = clones.status()[0]
        self.assertNotIn("releasable", row)
        git(self.checkout, "checkout", "-b", "side", self.base)
        (self.checkout / "file.txt").write_text("side\n")
        git(self.checkout, "commit", "-am", "side")
        git(self.checkout, "checkout", "main")
        (self.checkout / "file.txt").write_text("main\n")
        git(self.checkout, "commit", "-am", "main")
        with self.assertRaises(CommandError):
            git(self.checkout, "merge", "side")
        row = clones.status()[0]
        self.assertFalse(row["idle"])
        self.assertIn("merge in progress", " ".join(row["why"]))

    def test_compact_archive_keeps_old_bundle_with_leftover_ref_name(self):
        git(self.checkout, "checkout", "--detach")
        git(self.checkout, "commit", "--allow-empty", "-m", "detached work")
        head = git(self.checkout, "rev-parse", "HEAD")
        first = clones.release(self.checkout)
        old = pathlib.Path(first["bundle"])
        self.assertTrue(old.exists())
        clones.ensure(self.item)
        git(self.checkout, "checkout", "--detach", head)
        second = clones.release(self.checkout)
        self.assertTrue(second["released"], second)
        self.assertTrue(old.exists())
        self.assertEqual([entry["bundle"] for entry in second["compacted"]["kept"]], [str(old)])
        report = clones.compact_archive()
        self.assertTrue(old.exists())
        self.assertEqual([entry["bundle"] for entry in report["kept"]], [str(old)])
        clones.ensure(self.item)
        self.assertEqual(git(self.checkout, "rev-parse", f"{head}^{{commit}}"), head)

    def test_unreadable_old_bundle_is_kept(self):
        self.commit()
        first = clones.release(self.checkout)
        old = pathlib.Path(first["bundle"])
        clones.ensure(self.item)
        old.write_bytes(b"not a bundle")
        git(self.checkout, "checkout", self.item.meta["branch"])
        (self.checkout / "file.txt").write_text("newer\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "newer")
        second = clones.release(self.checkout)
        self.assertTrue(second["released"], second)
        self.assertTrue(old.exists())
        self.assertEqual([entry["bundle"] for entry in second["compacted"]["kept"]], [str(old)])
        report = clones.compact_archive()
        self.assertTrue(old.exists())
        self.assertIn(str(old), [entry["bundle"] for entry in report["kept"]])

    def test_compaction_keeps_old_bundle_when_new_needs_more_remote_history(self):
        git(self.checkout, "checkout", self.item.meta["branch"])
        (self.checkout / "p.txt").write_text("p\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "P")
        p = git(self.checkout, "rev-parse", "HEAD")
        (self.checkout / "t.txt").write_text("t\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "T1")
        first = clones.release(self.checkout)
        old = pathlib.Path(first["bundle"])
        self.assertTrue(first["released"], first)
        clones.ensure(self.item)
        git(self.checkout, "push", "origin", f"{p}:refs/heads/main")
        second = clones.release(self.checkout)
        self.assertTrue(second["released"], second)
        self.assertTrue(old.exists(), "the old bundle needs only base; the new one needs P from origin")
        self.assertEqual([entry["bundle"] for entry in second["compacted"]["kept"]], [str(old)])

    def test_compaction_keeps_old_bundle_when_new_bundle_drops_a_branch_ref(self):
        first_head = self.commit()
        other = self.make_item("second")
        git(self.checkout, "branch", "-f", other.meta["branch"], first_head)
        first = clones.release(self.checkout)
        old = pathlib.Path(first["bundle"])
        self.assertTrue(first["released"], first)
        clones.ensure(other)
        git(self.checkout, "branch", "-D", self.item.meta["branch"])
        (self.checkout / "file.txt").write_text("advance\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "advance")
        second = clones.release(self.checkout)
        self.assertTrue(second["released"], second)
        self.assertTrue(old.exists())
        self.assertEqual([entry["bundle"] for entry in second["compacted"]["kept"]], [str(old)])

    def test_compact_archive_keeps_bundles_of_same_named_checkouts_apart(self):
        second = self.root / "workspace" / "run1" / "example__project"
        second.parent.mkdir(parents=True)
        self.command("git", "clone", self.upstream.as_uri(), str(second))
        self.identity(second)
        second_dir = self.root / "runs" / "2026-01-01" / "second-fix"
        second_dir.mkdir(parents=True)
        git(second, "branch", "contrib/fix", "origin/main")
        write_json(second_dir / "item.json", {"repo": "example/project", "branch": "contrib/fix", "base": "main",
                                              "clone": str(second), "status": "submitted", "schema": 2})
        other = Item(second_dir)
        self.commit(self.item, push=True)
        self.commit(other)
        first = clones.release(self.checkout)
        first_bundle = pathlib.Path(first["bundle"])
        second_report = clones.release(second)
        second_bundle = pathlib.Path(second_report["bundle"])
        self.assertTrue(first["released"] and second_report["released"], (first, second_report))
        report = clones.compact_archive()
        self.assertEqual(report["removed"], [])
        self.assertTrue(first_bundle.exists())
        self.assertTrue(second_bundle.exists())
        self.assertEqual(self.record()["bundle"], str(first_bundle))
        self.assertEqual(read_json(other.meta_path)["released"]["bundle"], str(second_bundle))

    def test_compact_archive_takes_release_lock(self):
        self.commit()
        first = clones.release(self.checkout)
        clones.ensure(self.item)
        git(self.checkout, "checkout", self.item.meta["branch"])
        (self.checkout / "file.txt").write_text("diverged\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "diverged")
        clones.release(self.checkout)
        held, release_it, done = threading.Event(), threading.Event(), threading.Event()

        def hold():
            with clones._release_lock(blocking=True):
                held.set()
                release_it.wait(5)

        holder = threading.Thread(target=hold)
        holder.start()
        self.assertTrue(held.wait(5))

        def run():
            clones.compact_archive(dry_run=True)
            done.set()

        worker = threading.Thread(target=run)
        worker.start()
        try:
            self.assertFalse(done.wait(0.3), "compact-archive waits for the release lock")
        finally:
            release_it.set()
            holder.join(5)
        self.assertTrue(done.wait(10))
        worker.join(10)

    def test_release_idle_does_not_hold_the_release_lock_between_checkouts(self):
        second = self.root / "repos" / "other__project"
        self.command("git", "clone", self.upstream.as_uri(), str(second))
        self.age(second)
        self.age(self.checkout)
        free = []
        original = clones._idle_blockers

        def observe(checkout, items, active, state, at, used=None):
            with clones._release_lock(blocking=False) as locked:
                free.append(locked)
            return original(checkout, items, active, state, at, used=used)

        with patch.object(clones, "_idle_blockers", side_effect=observe):
            result = clones.release_idle(set())
        self.assertEqual(len(result["reports"]), 2, result)
        self.assertTrue(all(free), "the release lock is free between checkout releases")

    def test_status_reads_items_once(self):
        with patch.object(clones, "_items", wraps=clones._items) as items:
            rows = clones.status()
        self.assertEqual(len(rows), 1)
        self.assertEqual(items.call_count, 1)

    def test_reap_idle_uses_saved_sizes_without_walking(self):
        self.age(self.checkout)
        clones._measure_checkouts()
        with patch.object(clones.clean, "size", side_effect=AssertionError("saved size should be used")):
            result = clones.reap_idle()
        self.assertTrue(result["reports"][0]["released"], result)
        self.assertFalse(self.checkout.exists())

    def test_make_room_refusal_uses_saved_sizes(self):
        self.age(self.checkout)
        clones._measure_checkouts()
        self.assertTrue(leases.acquire("worker-1:implement", "implement", "example/project")["ok"])
        self.addCleanup(leases.release, "worker-1:implement")
        usage = shutil._ntuple_diskusage(100 * 2**30, 95 * 2**30, 5 * 2**30)
        with patch.dict(CONFIG, {"limits": {**CONFIG["limits"], "min_clone_free_gib": 12}}), \
                patch.object(shutil, "disk_usage", return_value=usage), \
                patch.object(clones.clean, "size", side_effect=AssertionError("saved size should be used")):
            with self.assertRaises(CommandError) as error:
                clones.ensure_repo("target/project")
        self.assertIn(str(self.checkout), str(error.exception))
        self.assertIn("leased by worker-1", str(error.exception))

    def test_compact_archive_fetches_a_shared_remote_once(self):
        other = self.root / "repos" / "other__project"
        self.command("git", "clone", self.upstream.as_uri(), str(other))
        self.identity(other)
        git(other, "remote", "add", "fork", self.fork.as_uri())
        git(other, "remote", "set-url", "--push", "fork", str(self.fork))
        second = self.make_item("second", checkout=other)
        for item, checkout in ((self.item, self.checkout), (second, other)):
            git(checkout, "checkout", item.meta["branch"])
            (checkout / "file.txt").write_text("first\n")
            git(checkout, "add", ".")
            git(checkout, "commit", "-m", "first")
            first = clones.release(checkout)
            self.assertTrue(first["released"], first)
            clones.ensure(item)
            git(checkout, "checkout", item.meta["branch"])
            git(checkout, "reset", "--hard", self.base)
            (checkout / "file.txt").write_text("diverged\n")
            git(checkout, "add", ".")
            git(checkout, "commit", "-m", "diverged")
            second_report = clones.release(checkout)
            self.assertTrue(second_report["released"], second_report)
        upstream = self.upstream.as_uri()
        fetches = []
        original = clones.run

        def observe(args, **kwargs):
            if "fetch" in args and upstream in args:
                fetches.append(args)
            return original(args, **kwargs)

        with patch.object(clones, "run", side_effect=observe):
            report = clones.compact_archive(dry_run=True)
        self.assertTrue(report["kept"], report)
        self.assertEqual(len(fetches), 1, "one recorded remote is fetched once for every group")


if __name__ == "__main__":
    unittest.main()
