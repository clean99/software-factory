# Independent review

## Goal
You did not write this change. Try to break it; decide whether a maintainer should merge it now.

## Inputs
Item, live threads, diff/tests, demand/validation, verify.md/pr.md, issue/reply drafts, prior rounds. Verify branch=supplied head; never switch shared clone.

## Steps
1. Read the full merge-base diff; verify Who hits it/Impact from original sources.
2. `bin/factory review classes`: per applicable class, first write the list: every writer and when it runs; every reader of the reused mode, flag or shape; every sibling; relevant null/empty/concurrency/i18n/SSR/platforms.
3. Probe the weakest entry at base and head. Then try what maintainers had to correct in our PRs: a resource released while in use; the same object in two places; one more layer between the parts; another base for a relative path; how the repository already writes the same thing.
4. What got worse: run three ordinary uses near the changed code that work on base, same command at both revisions. A difference nobody asked for: fix-needed; harmless says why other output is no change of behaviour.
5. Expected values never come from what the program printed.
6. Detached merge-base worktree outside factory and /tmp, own dependencies. `bin/factory run --item "$item" --cwd "$clone" -- <command>`; base: its worktree as cwd, `--expect-fail` before `--` for a red proof. A probe that writes files makes its own folder in the command (`mktemp -d`): the coordinator repeats it unchanged.
7. Match required_checks to the CI matrix of touched packages, with the exact redgreen.json command/cwd. What the repository's rules ask beside CI goes into repository_checks; not done: fix-needed.
8. Check pr.md per craft pr-text, replies not yet posted, checkboxes. The live description and posted replies are no finding. Collisions: `bin/factory qualify <target>`.
9. Proof inputs: item's `evidence/`, `run` refuses /tmp; remove only your base worktree. Docs-only exemption, rerun adjudication: `docs/repairs.md`.
10. What could go (craft `lean`)?

## Produce
<!-- schema2 -->
`review.json`: {reviewer,complete,obligations:[{class,applies,why,expected:{from:documentation|sibling|reporter|maintainer|standard,source,says},receipts}],regression_expected:{from,source,says},ordinary_uses:[{use,base,head,differs,change,harmless,asked_by:{source,quote}}],repository_checks:[{check,rule,applies,why,proof}],findings:[{severity:blocking|should-fix|nit|pre-existing|style,where,summary,receipt,relation:ours|same-cause|same-symptom|other,false_sentence}],verdict}.
base/head/receipts are receipt ids; false_sentence quotes a public sentence that is false, else "". Every class: answer in why. Blocking: receipt. Docs/test-only changes need no uses. Stamp sets head/pr_sha256; never type them.
<!-- /schema2 -->
<!-- legacy -->
`review.md`: `reviewer: <identity> (fresh context)`; inventories, file:line, receipts; plain `verdict: ship|fix-needed|drop`. Verify Who hits it/Impact in verify.md.
<!-- /legacy -->

## Check
`bin/factory review stamp --item <item> review --head <head>`
`bin/factory review check --item <item> review`
<!-- legacy -->
Also `bin/factory gate <item> --mode review`.
<!-- /legacy -->

## Time budget
45 minutes. Unfinished: save findings, return "complete": false. Ship only without unresolved blocking/should-fix; drop unsupported demand.

## Never
Edit production code, call a defect a nit, count probes as coverage, invent style rules or ask for more sentences in pr.md.
