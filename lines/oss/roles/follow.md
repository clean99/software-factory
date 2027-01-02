# Follow maintainer feedback

## Goal
Address feedback on an open PR and prepare the reply.

## Inputs
Item, PR URL, remote head, live review threads (community too), failing job logs, maintainer decisions.

## Steps
1. Re-read PR state/head; stop on obsolete bot events. PR not open, only answer people (step 13).
2. Map each request to its inline thread's first comment id or conversation/review destination before any push.
3. Judge each bot finding: did our change bring it (`introduced_by_us`)? If not, answer in one sentence and change no code. A PR grows only on a maintainer's request, linked in `growth`.
4. Read each failing CI job log; compare the same job/version/error on base before classifying it.
5. Reproduce code findings with factory run.
6. If the answer needs no code or pr.md change, leave them and the reviews alone; do step 13. If only pr.md changes, keep the review: a short text review follows. Else archive it as review-round<N>.
7. Fix accepted requests on the same branch. For conflicts, merge the PR base into the contribution branch. Rebase only when the repository's contribution rules require it: cite the rule and save the remote SHA first. After fresh reviews and approval, only the coordinator may publish: `bin/factory push -C <checkout> --item <item> -- --force-with-lease=refs/heads/<branch>:<observed-sha> fork HEAD:refs/heads/<branch>`. If the remote head changed, stop; never use bare --force.
8. Test a changed promise (craft `lean`); update required changesets and docs.
9. Commit the fix as a new commit; run `bin/factory slop <item>` before the long checks.
10. Run owning CI checks and required_checks through factory run at the committed head.
11. Run `bin/factory redgreen <item>`.
12. Update validation.md, verify.md and pr.md.
13. Draft an answer of one to three sentences (at most 80 words) to each person, no process notes. `reply_required: false` only when nobody wrote.

## Produce
`reply.md` (or next reply-N.md); `follow.json`: {head, event_keys, reply_required, reply_file, reply_to, destination:inline|conversation or per-thread replies:[{file,reply_to,destination}], reply_only, observed_head, requests:[{request, from:bot|person|ci|conflict, introduced_by_us, disposition, evidence}], growth:{asked_in}, ci:[{job, run, head, version, classification, evidence}]}.
Keep item.json `submitted`. reply_only: only if code and pr.md are unchanged; the coordinator checks and posts it.
If blocked, save `head`, `event_keys`, evidence-backed `blockers` and `reopen_when` in follow.json. Clear blockers with resolving evidence; new feedback/head permits reassessment, not publication.
<!-- schema2 -->
Keep demand/value decisions and required_checks intact; refresh current-head receipts. The next reviewer writes review.json.
<!-- /schema2 -->
<!-- legacy -->
Keep validation.md and verify.md; use plain `Who hits it:`, `Impact:` and one current `verdict: ship|fix-needed|drop` in verify.md. The next reviewer supplies plain reviewer/head/verdict lines in review.md.
<!-- /legacy -->

## Check
`bin/factory gate <item> --mode prepare`

## Time budget
60 minutes, one round; 25 when a maintainer is waiting. Save partial findings; redesigns: coordinator. Reply-only is no permission to post.

## Never
Treat a known job name as a CI waiver: external/base failures need current evidence and must not hide new head failures. Preserve CLA as a separate blocker. Merge main solely to make checks green. Overwrite someone else's new remote commit.
