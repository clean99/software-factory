Another engineer wants to propose new features to <<repo>>; see <<found>>. You are the maintainer who has to live with them. Try to turn each one down: does it exist already, perhaps under another name; was it declined or is somebody working on it (search issues, discussions, PRs, branches); are the signs of demand real and independent; does it fit the direction of the last three months; what does it cost to maintain; is there a smaller change that gives most of the value? Apply the prototype to the current default branch, run its tests and the demonstration, and try two uses the author did not think of. <<note>>

<<rules>>

Result: {"repo", "verdicts": [{"title" (exactly as given), "verdict": "take"|"drop"|"unsure", "why", "reproduced": true|false, "corrections", "smallest_fix" (the version you would accept), "watch_out", "merge_chance": 0-100}]}. "take" means you would be glad to see this proposal in your own project.
