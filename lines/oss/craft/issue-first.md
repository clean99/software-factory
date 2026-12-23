# Issue first

Distinguish “an issue before the PR” from “discussion/assignment before coding”. Read the actual contribution rule and all comments. A feature, public API/UX change or uncertain scope needs agreement to the proposed shape; a general “PR welcome” is not design approval.

For discussion-first work, draft proposal.md in at most 120 words: the problem in one sentence, **Reproduce:** with steps or a snippet, **Fix:** with the idea in one sentence, and one concrete question. After three days without an answer the radar closes the question; send no pings. A private prototype never waives agreement before release.

For a mechanical issue-link requirement, prepare the fix, reproduction, lint/typecheck/tests/build, repository hook commands and gate first. Draft issue.md from `lines/oss/templates/issue.md`, at most 120 words of prose: **Reproduce:** with a runnable case and **Fix:** with the idea in one sentence, also inside the repository's own bug template; put exactly `resolves #ISSUE` in pr.md. The coordinator opens the issue and submits the ready branch back to back, then verifies the live links/head. Do not file early just to reserve the issue.

Keep legal agreements, human-only prose and maintainer acceptance separate. A scanner warning is evidence to inspect, not permission to declare the owner has acted. Hand the source and exact remaining action to the coordinator.
