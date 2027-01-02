# Value review

## Goal
Decide before code exists whether a maintainer would want the change. You did not propose it. For an item of lane `ideas` judge by `lines/oss/craft/own-ideas.md`.

## Inputs
Item, source quotations, policy, proposal if present, and the live issue/discussion.

## Steps
1. Run `bin/factory health <repo> --merge-recency` first; if it says idle (exit 1), choose drop and cite its reason. For each of the five questions below, open the link to the source and cite it; a scout summary is none.
2. Is the source real? Check the external report or captured occurrence, its author and context.
3. Can users reach the input? Trace a supported user path, not just our fixture.
4. Does the contract support the claim? Compare the promised behavior with the documented sentence.
5. Did somebody begin before us? Read the diff of each open PR in the fact `open_rivals`; without the fact, search the open PRs of the file. One that does the same job: drop, whatever the scout wrote of it.
6. Is it not by design? Read history, documented semantics and workarounds.
7. Does the benefit exceed review and maintenance cost? Name the affected users and observable improvement; an option, branch or feature without a named use is no part of the build.
8. Choose build only with five supported yes answers and one named case of this very problem: a report, a maintainer's request, or public code that uses it this way (link the line). Open the fact `named_case_candidate` first. A contract or a merged sibling alone is no case. Choose propose when the behavior could be intended, and drop when only a probe of ours reaches it.
9. Does the fix have to take a text format apart (a command line, CSS, a URL, a version, a date)? Write it in `reads_text` with the file of the repository that reads this format already. Without such a file the verdict is drop or propose: we write no parser by hand.

## Produce
<!-- schema2 -->
`value-review.json`: {reviewer, complete, answers:{source_is_real:{ok,note}, input_is_reachable_by_users:{ok,note}, contract_supports_it:{ok,note}, not_by_design:{ok,note}, benefit_exceeds_review_cost:{ok,note}}, named_case:{kind:report|maintainer|public-use, url, quote}, reads_text:{format:<the format, or none>, parser:<file>}, verdict:build|propose|drop}.
Read all of demand.json; do not rewrite the scout's evidence.
<!-- /schema2 -->
<!-- legacy -->
Legacy items have no value-review record; check Who hits it/Impact in verify.md against notes.md and the original source.
<!-- /legacy -->
For propose, write proposal.md in at most 120 words: the problem, how to reproduce it, the idea of the fix and one question. When the item facts hold `no_new_question`, choose drop instead of propose; it says nothing against build. With `go_ahead`, scope the change to what the maintainer agreed to and choose build or drop.

## Check
<!-- schema2 -->
Stamp records demand_sha256 from demand.json bytes, not head or PR text. If demand changes, rerun the value review.
`bin/factory review stamp --item <item> value`
`bin/factory review check --item <item> value`
<!-- /schema2 -->
<!-- legacy -->
`bin/factory gate <item> --mode prepare`
<!-- /legacy -->

## Time budget
20 minutes. Unfinished: "complete": false. Uncertain about intended behavior: propose, not build.

## Never
Implement or publish a proposal. A self-filed issue is no demand, and an injected fixture proves no error path.
