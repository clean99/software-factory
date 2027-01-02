# Implement

## Goal
Smallest complete, repository-style fix with source-only red→green proof.

## Inputs
Item, accepted demand/value, issue comments/closed attempts, policy flags, current branch.
Evidence: `bin/factory run --item "$item" --cwd "$clone" -- <command>`; add `--expect-fail` before `--` for base reproduction.

## Steps
1. Read qualification warnings/full issue discussion; re-run `bin/factory qualify <target>` before coding.
2. Confirm exclusive clone use; check out item branch.
3. Read affected path/three closest neighbors in full. Reproduce before edits at base.
4. Before large work, `design.md`: problem, approach, rejected alternatives, API/UX, files, tests, risks.
5. Fix root cause minimally in neighboring style; a shared helper whose output breaks one caller is repaired in the helper unless other callers need that output; one regression test through the public interface, no comments, nothing without a named use (craft `lean`). Update stale docs, public examples, required changesets.
6. Get focused tests/lint green. Set test_cmd/test_cwd/test_files; item.json required_checks lists the CI commands of the packages the change touches and must include the exact regression command recorded by bin/factory redgreen. Leave out a CI check that cannot run here, takes over ten minutes or fails the same on the untouched base; name it in validation.md (`docs/repairs.md` "Finish what is built"). A live run or screenshot the repository asks for is no such check.
7. Commit in repository message style; at that head run all required checks via the evidence command: owning CI lint, format, typecheck, full package tests, build. Any fix: new commit, fresh proofs.
8. Delete unneeded lines. Run `bin/factory redgreen "$item"`; write deliverables; run `bin/factory slop "$item"`.
9. Docs-only branch: redgreen records `kind: docs-only` (`docs/repairs.md` "Docs-only change"). A rerun failure not caused by the change (env, base-flaky, workspace-hygiene) is adjudicated by an independent reviewer per "Failed rerun not caused by the change"; keep its receipts.

## Produce
`item.json` fields above; `diff.patch`; `validation.md`: reproduction, CI commands/receipt links, redgreen.json reference, demo, collision check, one line for everything not run or not reproduced; `pr.md`: `# <title>` then exact repo template; Chinese `interview.md`: problem/users, root cause, change, proof, engineering lesson, benefit, live status.
`verify.md`: plain `Who hits it: ...`, `Impact: ...`, `Cut: ...`, rejection reasons/findings, final `verdict: ship|fix-needed|drop`. Audit scope/style/comments/edges/test strength/PR claims; fix findings before ship.
<!-- schema2 -->
Require `demand.json` and independent `value-review.json` verdict build before coding. CI `required_checks:[{label,argv,cwd}]` must include tests; cite signed receipt IDs.
<!-- /schema2 -->
<!-- legacy -->
Keep gate-compatible validation.md/verify.md/redgreen.json and plain impact/verdict lines; never migrate schema.
<!-- /legacy -->
Visible work: `demo/`. Issue-first: `issue.md` with runnable repro; `resolves #ISSUE` in pr.md.

## Check
`bin/factory gate "$item" --mode prepare`

## Time budget
90 minutes; bounded foreground commands. Save partial files before expiry. Failed reproduction: record blocked_reason and stop.

## Never
Write independent review; add drive-by edits/line-count padding; change status after handoff; claim package tests cover the full workspace; build unaccepted public API/UX designs.
