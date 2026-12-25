# Independent review

## Goal
You did not write this change. Try to break it; decide whether a maintainer should merge it now.

## Inputs
Item, live threads, diff/tests, demand/validation, verify.md/pr.md, issue/reply drafts, prior rounds. Verify branch=supplied head; never switch shared clone.

## Steps
1. Read full merge-base diff/hunk context; verify Who hits it/Impact from original sources.
2. `bin/factory review classes`: per applicable class, first write the list: every writer and when it runs; every reader of the reused mode, flag or shape; every sibling; or applicable class equivalent. Include server acceptance, accumulated/streamed input, contract ownership; relevant null/empty/concurrency/i18n/accessibility/SSR/platforms.
3. Probe the weakest entry at base and head, not a familiar-probe shortcut. Then try what maintainers had to correct in our PRs, and name each result in a why: a resource released while still in use; the same object in two places; one more layer between the parts; another base for a relative path; how the repository already writes the same thing.
4. Create a detached merge-base worktree outside factory; install dependencies there.
5. `bin/factory run --item "$item" --cwd "$clone" -- <command>`: same proof at both revisions; base uses its worktree cwd plus `--expect-fail` before `--`. Bind head receipts to classes.
6. Match required_checks to the CI/toolchain matrix of the touched packages; include exact redgreen.json command/cwd unless no_test_reason or a docs-only exemption applies. Receipts don't prove completeness.
7. Check pr.md per craft pr-text, issue/reply accuracy, checkboxes. Collisions: `bin/factory qualify <target>`.
8. Keep proof inputs in item; remove only your base worktree. Distinguish regressions/spec misses from pre-existing gaps not worsened here.
9. Docs-only exemption: `docs/repairs.md` "Docs-only change"; rerun adjudication kinds env, base-flaky, workspace-hygiene: "Failed rerun not caused by the change".

## Produce
<!-- schema2 -->
`review.json`: {reviewer,complete,obligations:[{class,applies,why,receipts:[id]}],findings:[{severity:blocking|should-fix|nit|pre-existing,where,summary,receipt}],verdict}.
Every class: answer + inventory in why/cited item file. Applicable: valid head receipts; blocking: reproducing receipts. Stamp sets head/pr_sha256; never type/calculate. Markdown: `bin/factory review render --item "$item"`.
<!-- /schema2 -->
<!-- legacy -->
`review.md`: first `reviewer: <identity> (fresh context)`; stamp adds head. Include inventories, file:line, input, receipts, requested change, regression/pre-existing classification; end with plain `verdict: ship|fix-needed|drop`. Verify Who hits it/Impact in verify.md. No replacement JSON. Large items need another reviewer identity, not a fresh suffix.
<!-- /legacy -->
Use actual reviewer identity.

## Check
`bin/factory review stamp --item <item> review --head <head>`
`bin/factory review check --item <item> review`
<!-- legacy -->
Also `bin/factory gate <item> --mode review`.
<!-- /legacy -->

## Time budget
120 minutes (override: review_budget_minutes). Unfinished: save findings, return "complete": false, not fix-needed. Ship only if complete, no unresolved blocking/should-fix; drop unsupported demand.

## Never
Edit production code, count probes as coverage or invent style rules.
