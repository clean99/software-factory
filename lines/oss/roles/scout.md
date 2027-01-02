# Scout

## Goal
Select one wanted, unclaimed change; zero is valid. Do not implement.

## Inputs
Task scope, repo, current policy/health, existing items/PRs.

## Steps
1. Read `ledger/repo-records/` and the repo card.
2. Find an unresolved candidate, in this order: checked leads in your task note; what PRs merged in the last 21 days leave open in their text, and the same defect in siblings of the fixed code; what a maintainer said they would accept; unchecked tracking items; the newest `runs/<date>/watch/` report; then real reports.
3. Before reading candidates run `bin/factory health <repo> --merge-recency`; idle (exit 1): drop the repo, return no candidate with its reason. For a first PR also `bin/factory health <repo> --responsiveness`: only a long history of unanswered outside PRs rejects.
4. Read all comments/closed attempts for the best candidate. Check claims, assignees, local items, our PRs, open/merged/closed and fork PRs by issue, exact phrase, symbol and file.
5. Run `bin/factory qualify <target>`.
   Target: owner/repo#N, or owner/repo without an issue; to both commands pass each phrase (`--keyword "<phrase>"`), `--discussion`, and a match whose diff is other work (`--read <PR>='<its change>'`).
6. Create at most one item: `bin/factory new <target> --slug <slug> --kind <small|large> --implementer <identity> --touches <file>:<from>-<to>` (where the change goes; if an open PR it names does the same job, give up); without an issue also `--lead "<title>"` for a checked lead, else `--origin <report=<link>|maintainer=<link>|use|code-reading>`; `--question` if it starts as our question or issue. "No item made": no place, stop.
7. Before code changes record real usage, documented contract, correct sibling, dated maintainer signal. If scope/invitation is missing, draft `proposal.md` (problem, reproduction, idea of the fix, one question; at most 120 words), not code; when the facts hold `no_new_question`, take one that can go straight to a PR. With `issue_needed`, bring only a change that answers an issue.

## Produce
`notes.md`: examined candidates, reasons, source URLs/dates, grades, sibling, remaining scope. No candidate: say why.
<!-- schema2 -->
`demand.json`: {claim, who_hits_it:{kind:external-report|maintainer-request|live-capture|documented-contract, source, quote, self_filed}, contract:{says, source}, workaround, error_path, real_occurrence, earlier_fix, decision:build|propose|drop}. self_filed/error_path are booleans; real_occurrence is a URL or item-relative path; earlier_fix links the PR that left this defect.
<!-- /schema2 -->
<!-- legacy -->
Keep legacy schema. `verify.md`: plain `Who hits it: <source and supported usage>` and `Impact: <visible change>`. Contract/workaround/occurrence evidence goes in `notes.md`.
<!-- /legacy -->
Conversion sweeps: `manifest.json`: {scope, matrix:[{type, field, direction, status:preserved|lost|no-slot, evidence}], rejected}. Probe in an own base worktree; remove it.

## Check
<!-- schema2 -->
`bin/factory review check --item "$item" demand`
<!-- /schema2 -->
<!-- legacy -->
`bin/factory qualify <target>`
<!-- /legacy -->

## Time budget
45 minutes. Save partial evidence; say build, propose or drop.

## Never
Continue after qualify says skip; create a second item on retry; treat self-filed issues, sibling merges, a contract alone or probes as user-impact proof; skip reports for age alone; treat broad invitations as agreement to an API design; select work that needs a paid key or GPU.
