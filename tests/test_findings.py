"""What becomes of a finding: each case is a pull request of 26 or 27 December 2026 that went out with a problem its own records named."""
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from support import answered, answers, setup_module
from factory.core import findings, prtext, review, slop, verdicts
from factory.util import CommandError, Item

CASES = json.loads((pathlib.Path(__file__).parent / "fixtures/review_cases.json").read_text())


def setUpModule():
    setup_module(unittest)


class Case(unittest.TestCase):
    """A small repository with a base, a reviewed change and a later commit, and an item that ships the change."""
    PATH = "src/parser.py"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name).resolve()
        self.clone, self.folder = self.root / "clone", self.root / "item"
        self.clone.mkdir()
        self.folder.mkdir()
        self.git("init", "-q", "-b", "main")
        self.base = self.commit("CONTRIBUTING.md", "Run the tests.\n")
        self.reviewed = self.head = self.commit(self.PATH, "first = 1\n")
        self.write("item.json", {"schema": 2, "repo": "example/repo", "clone": str(self.clone), "branch": "main", "implementer": "builder"})
        self.item = Item(self.folder)
        self.item.file("pr.md").write_text("# Fix the parser\n\nThe parser drops a title.\n\nFixes #1\n")
        self.store = {}
        self.review = answered({"reviewer": "reader", "head": self.head, "protocol": findings.PROTOCOL, "verdict": "ship", "findings": [], "obligations": [
            {"class": row["id"], "applies": False, "why": "The parser does not reach this.", "receipts": []} for row in review.classes()]}, self.receipt, self.base)
        self.coordinator = answers(self.review, {"head": self.head, "verdict": "ship", "counterexample": {"what": "Try a cut token.", "receipt": "counter"}})
        for mocker in (patch.object(Item, "merge_base", side_effect=lambda: self.base), patch.object(Item, "head_sha", side_effect=lambda: self.head),
                       patch.object(review.receipts, "get", side_effect=lambda item, rid: self.store.get(rid)),
                       patch.object(review.receipts, "valid", side_effect=bool)):
            mocker.start()
            self.addCleanup(mocker.stop)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.clone), "-c", "user.name=T", "-c", "user.email=t@example.org", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    def commit(self, path, text):
        (self.clone / path).parent.mkdir(parents=True, exist_ok=True)
        (self.clone / path).write_text(text)
        self.git("add", ".")
        self.git("commit", "-qm", "Change " + path)
        return self.git("rev-parse", "HEAD")

    def write(self, name, data):
        (self.folder / name).write_text(json.dumps(data))

    def receipt(self, rid, argv, **fields):
        self.store[rid] = {"id": rid, "argv": argv, "cwd": str(self.clone), "cwd_head": self.head, "head_before": self.head, "head_after": self.head,
                           "tracked_dirty_before": False, "tracked_dirty_after": False, "clean": True, "exit": 0, "log_sha256": rid, **fields}

    def finding(self, **fields):
        row = {"severity": "nit", "where": "src/parser.py:1", "summary": "A second title is dropped too.", "relation": "ours", "false_sentence": "", **fields}
        self.review["findings"].append(row)
        self.coordinator["counterexample"]["attacks"] = f"finding:{len(self.review['findings'])}"
        return row

    def outcome(self, outcome, finding="1", **fields):
        self.coordinator["outcomes"].append({"finding": finding, "outcome": outcome, **fields})

    def tell(self, sentence, label="Not covered"):
        with self.item.file("pr.md").open("a") as text:
            text.write(f"\n- **{label}:** {sentence}\n")

    def reviewer(self):
        problems = []
        findings.reviewer_part(self.item, self.review, problems)
        return " ".join(problems)

    def coordinate(self):
        problems = []
        findings.coordinator_part(self.item, self.coordinator, self.review, problems)
        return " ".join(problems)


class Outcomes(Case):
    def test_filee_2598_a_nit_about_a_sound_that_moves_does_not_close_itself(self):
        self.finding(summary="The sound after it moves earlier by the gap.")
        self.assertIn("Outcome of finding 1 (The sound after it moves earlier by the gap.): it has none", self.coordinate())
        self.outcome("declined", why="It is only a nit and nobody will hear it.")
        self.assertIn("only a finding of severity style may be declined", self.coordinate())

    def test_filee_2598_a_probe_dropped_because_it_would_fail_is_a_finding(self):
        self.coordinator["probes_not_run"] = [{"what": "a gap of 80 ms", "why": "it will fail ... Better choose inputs that should pass"}]
        self.assertIn("would fail: that is a finding", self.coordinate())
        self.coordinator["probes_not_run"] = [{"what": "a gap of 80 ms", "why": "the two-frame gap already covers it"}]
        self.assertEqual(self.coordinate(), "")

    def test_solid_5693_the_same_loop_after_a_failed_refetch_must_be_told(self):
        case = CASES["solid-5693"]
        self.item.file("pr.md").write_text(case["pr"])
        self.finding(**case["finding"], relation="same-cause")
        lead = {"title": "Failed refetch remounts", "defect": "the child is made again and again", "where": "core.ts", "saved_at": "2026-12-27"}
        self.outcome("filed", lead=lead)
        self.assertIn("has the same cause: fix it or tell the reader", self.coordinate())
        self.review["findings"][0]["relation"] = "same-symptom"
        self.assertIn("a limit that the maintainer has to know replaces another sentence", self.coordinate())
        sentence = "a later refetch that fails after a first success still remounts endlessly"
        self.tell(sentence)
        self.coordinator["outcomes"][0]["sentence"] = sentence
        self.assertEqual(self.coordinate(), "")

    def test_solid_5695_a_false_public_sentence_can_only_be_fixed(self):
        sentence = "adds 20 B minified to every bundle importing the browser dist"
        self.head = self.review["head"] = self.coordinator["head"] = self.commit("scripts/scenarios.js", f"// the preserved comment {sentence}\n")
        self.finding(**CASES["solid-5695"]["finding"], false_sentence=sentence)
        self.tell("the ledger line overstates the number of bundles")
        for outcome in ("told", "rejected", "declined", "filed"):
            self.coordinator["outcomes"] = []
            self.outcome(outcome, sentence="the ledger line overstates the number of bundles", why="It is a comment that nobody will read.")
            self.assertIn("can only be fixed", self.coordinate())
        self.coordinator["outcomes"] = []
        self.outcome("fixed", commit=self.head)
        self.assertIn("the false sentence still stands", self.coordinate())
        self.head = self.review["head"] = self.coordinator["head"] = self.commit("scripts/scenarios.js", "// the preserved comment adds 20 B to nine bundles that hydrate\n")
        self.coordinator["counterexample"]["attacks"] = "use:1"
        self.assertEqual(self.coordinate(), "")

    def test_deeptutor_4018_a_box_that_is_no_longer_ticked_claims_nothing(self):
        sentence = "I have run `pre-commit run --all-files` and fixed any issues."
        self.finding(summary="The box is ticked, but mypy fails.", false_sentence=sentence)
        self.outcome("fixed", why="The box is not ticked any more.")
        self.coordinator["counterexample"]["attacks"] = "use:1"
        text = self.item.file("pr.md").read_text()
        self.item.file("pr.md").write_text(f"{text}\n- [x] {sentence}\n")
        self.assertIn("the false sentence still stands", self.coordinate())
        self.item.file("pr.md").write_text(f"{text}\n- [ ] {sentence}\n")
        self.assertEqual(self.coordinate(), "")

    def test_freshrss_9994_a_test_that_passes_with_a_wrong_priority_needs_a_commit(self):
        self.finding(**CASES["FreshRSS-9994"]["finding"])
        self.outcome("fixed", commit=self.reviewed)
        self.assertIn("is not a commit of this branch after the reviewed head", self.coordinate())
        self.write("review-round1.json", self.review)
        self.head = self.coordinator["head"] = self.commit("tests/test_parser.py", "assert True\n")
        self.review = answered({**self.review, "head": self.head, "findings": []}, self.receipt, self.base)
        self.coordinator["outcomes"] = []
        self.assertIn("Outcome of finding round1:1", self.coordinate(), "archiving a review does not lose its findings")
        self.outcome("fixed", "round1:1", commit=self.head)
        self.coordinator["counterexample"]["attacks"] = "use:2"
        self.assertEqual(self.coordinate(), "")

        self.item.meta["clone"] = str(self.root / "gone")
        self.assertIn("is not a commit of this branch", self.coordinate())
        self.write("item.json", {**self.item.meta, "released": {"head": self.head}})
        self.assertEqual(self.coordinate(), "", "a released checkout does not reopen a finished review")

    def test_a_finding_about_other_code_becomes_a_lead_that_the_stamp_saves(self):
        self.finding(severity="pre-existing", relation="other")
        self.outcome("filed", lead={"title": "Wrong docs", "defect": "The style documentation names a wrong key", "where": "docs/style.md"})
        self.assertIn("which review stamp saves", self.coordinate())
        with patch("factory.core.nextaction.add_leads") as add:
            findings.save_leads(self.item, self.coordinator)
            findings.save_leads(self.item, self.coordinator)
        self.assertEqual(add.call_count, 1)
        self.assertEqual(add.call_args[0][0], "example/repo")
        self.coordinator["counterexample"]["attacks"] = "use:1"
        self.assertEqual(self.coordinate(), "")

    def test_a_rejected_finding_needs_proof_that_the_reviewer_is_wrong(self):
        self.finding(receipt="use-1")
        self.outcome("rejected", receipt="use-1", why="The reviewer read the wrong branch.")
        self.assertIn("shows the reviewer is wrong", self.coordinate())
        self.coordinator["outcomes"][0]["receipt"] = "use-2"
        self.assertEqual(self.coordinate(), "")

    def test_a_style_finding_may_be_declined_with_a_reason(self):
        self.finding(severity="style")
        self.outcome("declined")
        self.assertIn("add why", self.coordinate())
        self.coordinator["outcomes"][0]["why"] = "The neighbouring files use this order."
        self.coordinator["counterexample"]["attacks"] = "use:1"
        self.assertEqual(self.coordinate(), "")

    def test_known_problems_none_is_refused_while_a_finding_is_told(self):
        self.finding(relation="same-cause")
        self.tell("a second title on the same line is dropped")
        self.outcome("told", sentence="a second title on the same line is dropped")
        self.assertEqual(self.coordinate(), "")
        text = self.item.file("pr.md").read_text()
        self.item.file("pr.md").write_text(text.replace("a second title on the same line is dropped", "<!-- a second title on the same line is dropped -->"))
        self.assertIn("replaces another sentence of pr.md", self.coordinate(), "nobody sees a comment")
        self.item.file("pr.md").write_text(text)
        self.tell("None", "Known problems")
        self.assertIn("says there are no known problems", self.coordinate())

    def test_a_small_limit_stays_in_the_record_of_the_item_and_a_serious_one_does_not(self):
        sentence = "a second title on the same line is dropped"
        self.item.file("validation.md").write_text(sentence + "\n")
        self.finding(relation="same-cause")
        self.outcome("told", sentence=sentence)
        self.assertEqual(self.coordinate(), "")
        self.review["findings"][0]["severity"] = "should-fix"
        self.assertIn("replaces another sentence of pr.md", self.coordinate())

    def test_the_counterexample_attacks_the_open_finding(self):
        self.finding(relation="same-cause")
        self.tell("a second title on the same line is dropped")
        self.outcome("told", sentence="a second title on the same line is dropped")
        for target in (None, "obligation:siblings", "use:1", "finding:2"):
            self.coordinator["counterexample"]["attacks"] = target
            self.assertIn("one of finding:1", self.coordinate())


class NotRun(Case):
    def test_openchamber_9655_a_turn_that_was_not_reproduced_ends_in_the_text(self):
        case = CASES["openchamber-9655"]
        self.item.file("pr.md").write_text(case["pr"])
        self.item.file("validation.md").write_text(case["validation"] + "\n")
        self.assertIn("Add coordinator-review.not_run for the line", self.coordinate())
        row = {"line": case["validation"], "outcome": "no-reader", "why": ""}
        self.coordinator["not_run"] = [row]
        self.assertIn("why no reader needs it", self.coordinate())
        row.update(outcome="told", sentence="no real model turn was tried after the new wording")
        self.assertIn("does not stand in pr.md", self.coordinate())
        self.tell(row["sentence"])
        self.assertIn("says there are no known problems", self.coordinate())
        self.item.file("pr.md").write_text(re.sub(r"(Known problems\W*)None", r"\1" + row["sentence"], case["pr"]))
        self.assertEqual(self.coordinate(), "")

    def test_a_heading_is_no_statement_but_what_stands_under_it_is(self):
        self.item.file("validation.md").write_text("## Not run\n- PostgreSQL\n\n## Demo\n- shown\n")
        said = self.coordinate()
        self.assertIn('"- PostgreSQL"', said)
        self.assertNotIn("## Not run", said)
        self.assertNotIn("shown", said)
        self.coordinator["not_run"] = [{"line": "- PostgreSQL", "outcome": "no-reader", "why": "the statement is the same for every database"}]
        self.assertEqual(self.coordinate(), "")
        self.coordinator["not_run"] = []
        self.item.file("validation.md").write_text("## Not run\n- None.\n")
        self.assertEqual(self.coordinate(), "")

    def test_openchamber_9667_a_live_run_the_repository_requires_blocks(self):
        case = CASES["openchamber-9667"]
        self.base = self.commit("CONTRIBUTING.md", "- **Live run:** if your change touches behavior a user can reach at run time, run it.\n")
        self.assertIn('Add review.repository_checks for "live run"', self.reviewer())
        row = {"check": "live run", "rule": "CONTRIBUTING.md", "applies": True, "why": "The change is reachable at run time; no time is left.", "proof": ""}
        self.review["repository_checks"] = [row]
        self.assertIn("a time limit is no reason", self.reviewer())
        row["applies"] = False
        self.item.file("validation.md").write_text(case["validation"] + "\n")
        self.assertIn("applies is false, but our own text says it is missing", self.reviewer())
        row.update(applies=True, proof="use-1")
        self.assertNotIn("repository_checks", self.reviewer())


class WhatGotWorse(Case):
    def test_a_complete_review_passes(self):
        self.assertEqual(self.reviewer(), "")

    def test_fluentd_5834_a_readable_line_that_becomes_a_dump_blocks(self):
        row = self.review["ordinary_uses"][0]
        row.update(use="Tail a file of valid EUC-JP lines.")
        self.store["use-1"]["log_sha256"] = "dump"
        self.assertIn("The outputs of review.ordinary_uses[1] are not the same", self.reviewer(), "differs: false does not hide it")
        row["change"] = "The warning shows the line as an escaped dump instead of the text."
        self.assertIn("say in harmless why", self.reviewer())
        row["harmless"] = "Only the time in the first column is another one."
        self.assertEqual(self.reviewer(), "")
        row.update(differs=True, change="The warning shows the line as an escaped dump instead of the text.")
        self.assertIn("a difference nobody asked for blocks", self.reviewer())
        row["asked_by"] = {"source": "https://github.com/example/repo/issues/1", "quote": "Please escape these lines."}
        self.assertEqual(self.reviewer(), "")

    def test_select2_6556_a_lost_translation_blocks(self):
        row = self.review["ordinary_uses"][1]
        row.update(use="Show the clear button in Dutch.", differs=True, change="base: Verwijder alle items; head: Remove item")
        self.store["use-2"]["log_sha256"] = "english"
        self.assertIn("review.ordinary_uses[2]: a difference nobody asked for blocks", self.reviewer())
        self.review["verdict"] = "fix-needed"
        self.assertEqual(self.reviewer(), "")

    def test_three_uses_with_receipts_on_both_revisions(self):
        saved = self.review["ordinary_uses"].pop()
        self.assertIn("at least 3 different", self.reviewer())
        self.review["ordinary_uses"].append(dict(self.review["ordinary_uses"][0]))
        self.assertIn("at least 3 different", self.reviewer(), "the same use twice is one")
        self.review["ordinary_uses"][2]["use"] = "The same run under another name."
        self.assertIn("one receipt is named twice", self.reviewer())
        self.review["ordinary_uses"][2] = saved
        saved["base"] = "use-3"
        self.assertIn("review.ordinary_uses[3].base", self.reviewer())
        saved["base"] = "use-3-base"
        self.store["use-3-base"]["exit"] = 1
        self.assertIn("does not work on the base", self.reviewer())
        self.store["use-3-base"].update(exit=0, argv=["python", "other.py"])
        self.assertIn("same command on both revisions", self.reviewer())

    def test_documentation_and_test_changes_owe_no_uses(self):
        self.git("checkout", "-q", "-B", "main", self.base)
        self.head = self.review["head"] = self.commit("tests/test_parser.py", "assert True\n")
        self.review["ordinary_uses"] = []
        self.assertEqual(self.reviewer(), "")


class ExpectedValues(Case):
    def test_imagemagick_9265_what_the_program_printed_before_is_no_source(self):
        row = self.review["obligations"][0]
        row.update(applies=True, receipts=["use-1"])
        name = f"review.obligations.{row['class']}.expected"
        self.assertIn(f"Add {name}.from", self.reviewer())
        row["expected"] = {"from": "documentation", "source": "https://imagemagick.org/script/txt.php", "says": "readback G=128 instead of base 0"}
        self.assertIn("takes the program's own output as the truth", self.reviewer())
        for says in ("the old binary wrote 0", "main prints 3 values", "it printed 0 before"):
            row["expected"]["says"] = says
            self.assertIn("takes the program's own output as the truth", self.reviewer())
        row["expected"]["says"] = "one value for each channel in the header"
        self.assertEqual(self.reviewer(), "")

    def test_the_regression_test_names_its_source(self):
        self.review["regression_expected"]["source"] = "docs/nowhere.md"
        self.assertIn("review.regression_expected.source", self.reviewer())
        self.review["regression_expected"]["source"] = "CONTRIBUTING.md:1"
        self.assertEqual(self.reviewer(), "")


class NamedCase(Case):
    def test_laravel_debugbar_2137_a_contract_and_a_merged_sibling_do_not_build(self):
        case = CASES["laravel-debugbar-2137"]
        self.write("demand.json", case["demand"])
        value = {"reviewer": "reader", "verdict": "build", "demand_sha256": verdicts.demand_sha256(self.item), "answers": case["answers"]}
        self.write("value-review.json", value)
        self.assertIn("a documented contract alone or a merged sibling is propose or drop", " ".join(review.validate_value(self.item)))
        value["verdict"] = "drop"
        self.write("value-review.json", value)
        self.assertNotIn("named_case", " ".join(review.validate_value(self.item)))
        value.update(verdict="build", named_case={"kind": "public-use", "url": "https://github.com/example/app/blob/main/app.php#L10", "quote": "debugbar()->collect(); debugbar()->collect();"})
        self.write("value-review.json", value)
        self.assertNotIn("named_case", " ".join(review.validate_value(self.item)))


class PublicText(Case):
    def text(self, name, body=None):
        case = CASES[name]
        self.item.meta["repo"] = {"kit": "sveltejs/kit", "Filee": "KnifeLemon/Filee", "FreshRSS": "FreshRSS/FreshRSS"}[name.partition("-")[0]]
        self.write("demand.json", case["demand"])
        return " ".join(prtext.findings(self.item, slop.parse_pr_md(case["pr"])[1] + (body or "")))

    def test_kit_18177_18179_and_filee_2598_link_who_named_the_defect(self):
        for name, number in (("kit-18177", 15985), ("kit-18179", 17981), ("Filee-2598", 2096)):
            with self.subTest(name=name):
                self.assertIn(f"/{number}", self.text(name))
                linked = f"\n- **Context:** #{number} describes this" + (", #2447 left it for a fix of its own." if name.startswith("Filee") else ".")
                self.assertEqual(self.text(name, linked), "")

    def test_freshrss_9994_is_not_self_found_when_9972_named_the_defect(self):
        self.assertIn('pr.md says "self-found", but https://github.com/FreshRSS/FreshRSS/pull/9972 named the defect', self.text("FreshRSS-9994"))

    def test_found_in_use_is_refused_for_a_lead_from_reading(self):
        self.write("demand.json", {})
        body = "Found in a project of ours.\n"
        self.item.meta["origin"] = {"kind": "use"}
        self.assertEqual(prtext.findings(self.item, body), [])
        self.item.meta["origin"] = {"kind": "code-reading"}
        self.assertIn("the lead came from reading code", " ".join(prtext.findings(self.item, body)))
        self.assertEqual(prtext.findings(self.item, "Found by reading the code.\n"), [])

    def test_the_person_a_lead_links_is_named_in_the_text_too(self):
        self.write("demand.json", {})
        self.item.meta["origin"] = {"kind": "report", "url": "https://github.com/example/repo/issues/7"}
        self.assertIn("/issues/7", " ".join(prtext.findings(self.item, "Self-found while reading.\n")))
        self.assertEqual(prtext.findings(self.item, "- **Context:** #7 describes this.\n"), [])


if __name__ == "__main__":
    unittest.main()
