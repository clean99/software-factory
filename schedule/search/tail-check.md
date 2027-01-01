Another reader proposes contributions for <<repo>> in <<found>>. Try to refute each candidate; assume it is wrong until you have seen it yourself. For each: run or re-derive the reproduction on the current default branch; check that a real user of the public API meets it; read the cited PR or comment and check that the quote says what is claimed; search again for open or closed PRs, issues, assignments and unreleased commits that cover it; look for a sign that the behaviour is intended or was declined; name the smallest correct fix and what it could break. <<note>>

<<rules>>

Result: {"repo", "verdicts": [{"title" (exactly as given), "verdict": "take"|"drop"|"unsure", "why", "origin": "report"|"maintainer"|"code-reading" (open the link the candidate names: a person must describe this very problem or wish there, else "code-reading"), "reproduced": true|false, "corrections", "smallest_fix", "watch_out", "merge_chance": 0-100}]}
