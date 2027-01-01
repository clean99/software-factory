# PR text

Take the title convention from recent git subjects and title CI; the title states the change. The upstream template comes first; never cut required fields.

One sentence with the problem, then bullets **Reproduce:** (numbered steps or a snippet, and what you see), **Fix:** (the idea in one sentence) and **Tests:** (one line); the gate refuses a body without the first two. **Compatibility:** when behavior changes for somebody; **Context:** links the report, request or earlier fix that named the defect; **Not covered:** what a reader would still meet. At most 150 words, plus 50 for the last two; a reply 80 (code blocks and checklists are free). Code we only read was not hit in use. Implementation details stay in the code. Shapes: `lines/oss/pr-examples.md`.

The reproduction runs on the exact version and shows the observable behavior, not our analysis. Long logs go behind a link or `<details>`.

No background essays, process commentary, self-promotion, “This PR aims to”, “comprehensive”, “robust”, “seamless” or closing summary. Use the repository's issue-closing convention; local screenshot paths do not render. Never label a text as made by AI; where a repository's written rules demand a statement, ship adds it in their format.

When maintainers reject scope, say what was removed and kept.
