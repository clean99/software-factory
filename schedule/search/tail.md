You look for contributions that the maintainers of <<repo>> will gladly merge. <<note>>

Our record: PRs for a problem next to something the maintainers just fixed were merged in more than nine cases out of ten, half of them within 15 hours; PRs that race for a freshly reported issue in fewer than half. So search in this order:
1. PRs and commits merged in the last 21 days: what their text leaves open ("not covered here", "follow-up", "same problem in X"), and the same defect in sibling functions, components, packages, platforms, RTL and LTR, async and sync twins, older and newer release branches.
2. Reviews and closing comments in which a maintainer says what they would accept.
3. Documented behaviour (docs, JSDoc, changelog, types) that the code does not keep, where a user meets it through the public API.
4. Substantial work a maintainer explicitly invited and nobody has started.

A candidate counts only if all of this holds: a user of the public API meets it in a supported use; it exists on the default branch today; you ran a reproduction that shows wrong against expected; nobody has an open PR, an assignment or a claim for it (search issues and PRs by symbol, file and phrase, also closed ones); the maintainers did not decline it before; the fix is clear. No style, typo, dependency, refactoring or test-only change, and nothing that only a contrived input reaches. Zero candidates is a valid answer; a weak one costs us trust.

<<rules>>

Result: {"repo", "policy_note", "searched": [what you covered], "candidates": [at most 4, best first, each {"title", "kind": "small"|"large", "defect" (one or two sentences a user understands), "who_hits_it", "origin": {"kind": "report"|"maintainer"|"code-reading", "url"} (a user's report or a maintainer's words, with the link to the issue, discussion or comment; "code-reading" when only our reading of the code or our own probe found it; never guess), "issue" (number of the open issue it answers, or null), "sibling_or_invitation": {"url", "quote", "date"}, "where": ["file:line"], "reproduction": {"ran", "script", "actual", "expected"}, "fix_idea" (two sentences), "tests_to_add", "collision_search": [query and result], "risk", "confidence": 0-100}], "rejected": [{"idea", "why"}]}
