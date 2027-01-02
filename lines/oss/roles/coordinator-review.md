# Coordinator review

## Goal
Personally verify this exact head and PR text before any release path. An independent review is input, not a substitute for judgment.

## Inputs
Full diff, tests, pr.md, demand.json (legacy: Who hits it/Impact), independent review, redgreen.json, receipts, issue/reply drafts and live PR state.
Your own work: provenance comes from your session's transcript (docs/repairs.md#execution-provenance).

## Steps
1. Read the diff from the merge base end to end before any rerun, including surrounding paths.
2. Read all changed tests (could one go? craft `lean`) and pr.md against the repository template and disclosure rule.
3. Read demand and original sources to decide whether the change is wanted.
4. Reproduce the key defect on base and its repair at head through factory run.
5. Rerun the redgreen.json command at its recorded cwd with `bin/factory rerun --item <item> <receipt-id>`; on schema 2 it must be in required_checks when red→green applies.
6. Rerun at least one receipt per applying review obligation through the same command.
7. Run a counterexample, an input the reviewer did not try, against an open finding; without one, against the weakest answer. An input you expect to fail is the one to run.
8. Give every finding an outcome: fixed, told (a limit the maintainer has to know replaces a sentence of pr.md, a small one stands in validation.md), filed (other cause in other code), rejected (with proof); only style may be declined. A false public sentence is fixed.
9. Edit pr.md or reject findings with proof, then `bin/factory review run`: a short review judges just that.
10. Ship only after reading the outputs.

## Produce
<!-- schema2 -->
`coordinator-review.json`: {complete, read:{diff,tests,pr_text,demand}, reruns:[receipt-id], outcomes:[{finding,outcome,commit|receipt|sentence|item|lead:{title,defect,where}|source,why}], not_run:[{line,outcome:told|no-reader,sentence|why}], counterexample:{what,receipt,attacks:finding:<n>|obligation:<class>|use:<n>}, probes_not_run:[{what,why}], verdict:ship|fix-needed|drop}.
finding is its number in review.json, or round<N>:<number>. not_run answers each line of validation.md that says something was not run. Stamp sets head/pr_sha256. `reruns` accepts receipts made at the current head only, whose original is head-bound too, with match.exit=true, covering redgreen and every applying obligation. Keep a base (red) receipt in `receipts/` and cite it in the existing `validation.md`; do not put it in `reruns`. The counterexample argv must differ from every reviewer-cited receipt. A failed rerun stays listed and means fix-needed (docs/repairs.md, failed rerun).
<!-- /schema2 -->
<!-- legacy -->
`coordinator-review.md`: reviewer, findings with file:line, receipts, reruns, counterexample, one plain `verdict: ship|fix-needed|drop`; stamp adds the head. Check Who hits it/Impact in verify.md.
<!-- /legacy -->

## Check
`bin/factory review stamp --item <item> coordinator --head <head>`
`bin/factory review check --item <item> coordinator`
<!-- legacy -->
Also run `bin/factory gate <item> --mode release`.
<!-- /legacy -->

## Time budget
60 minutes. Unfinished: "complete": false. Fix-needed after the correction round means takeover or park.

## Never
Review in place of the reviewer model, type receipt values, drop a probe because it would fail, or treat gate PASS as approval. Never change a check that refuses: `bin/factory rule-request`.
