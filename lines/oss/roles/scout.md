# Scout

## Goal
Select one wanted, unclaimed change; zero is valid. Do not implement.

## Inputs
Task scope, repo, current policy/health, existing items/PRs.

## Steps
1. Read `ledger/repo-records/` and the repo card; reuse current policy scans/outsider-PR records.
2. Find an unresolved candidate, in this order: checked leads in your task note; what PRs merged in the last 21 days leave open in their text, and the same defect in siblings of the fixed code; what a maintainer said they would accept; unchecked tracking items; the newest `runs/<date>/watch/` report; then real reports.
3. Before reading candidates run `bin/factory health <repo> --merge-recency`; idle (exit 1) means drop the repo and return no candidate with its reason. For a first PR also run `bin/factory health <repo> --responsiveness`; only a long history of unanswered outside PRs rejects.
4. Read all comments/closed attempts for the best candidate. Check claims, assignees, local items, our PRs, open/merged/closed and fork PRs by issue, exact phrase, symbol and file; read file lists of overlapping open PRs.
5. Run `bin/factory qualify <target>`.
   New target: owner/repo#N, or owner/repo without an issue; to qualify and new pass each phrase (`--keyword "<phrase>"`), `--discussion`, and a match whose diff is other work (`--read <PR>='<its change>'`).
6. If no item exists, create at most one eligible item: `bin/factory new <target> --slug <slug> --kind <small|large> --implementer <identity>`.
7. Before code changes record real usage, documented contract, correct sibling, dated maintainer signal. If scope/invitation is missing, draft `proposal.md` (problem, reproduction, idea of the fix, one question; at most 120 words), not a full implementation; when the facts hold `no_new_question`, take a candidate that can go straight to a PR instead. With `issue_needed`, bring only a change that answers an issue.

## Produce
Item `notes.md`: examined candidates, selection/rejection reasons, source URLs/dates, grades, sibling, remaining scope. With zero candidates, return reasons in summary; no report outside an item.
<!-- schema2 -->
`demand.json`: {claim, who_hits_it:{kind:external-report|maintainer-request|live-capture|documented-contract, source, quote, self_filed}, contract:{says, source}, workaround, error_path, real_occurrence, decision:build|propose|drop}. self_filed/error_path are booleans; real_occurrence is a source URL or item-relative evidence path.
<!-- /schema2 -->
<!-- legacy -->
Keep legacy schema. `verify.md`: plain `Who hits it: <source and supported usage>` and `Impact: <visible change>`. Contract/workaround/occurrence evidence goes in `notes.md`.
<!-- /legacy -->
Conversion sweeps: `manifest.json`: {scope, matrix:[{type, field, direction, status:preserved|lost|no-slot, evidence}], rejected}. Probe in an owned base worktree; remove it afterwards.

## Check
<!-- schema2 -->
`bin/factory review check --item "$item" demand`
<!-- /schema2 -->
<!-- legacy -->
`bin/factory qualify <target>`
<!-- /legacy -->

## Time budget
45 minutes. Save partial evidence/blockers before expiry; return build, propose or drop. Never invent a candidate to fill a slot.

## Never
Continue after qualify says skip; create a second item on retry; treat self-filed issues, sibling merges, hypothetical probes or error-event enums as user-impact proof; skip reports for age alone; treat broad invitations as agreement to specific API/UX designs; select paid-key/GPU-only verification as ready-to-build.
