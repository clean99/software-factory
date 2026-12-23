# PR text

Take the title convention from recent git subjects and title CI; the title states the change. The upstream template comes first; never cut required fields.

Get to the point: one sentence with the problem, then bullets **Reproduce:** (numbered steps or a snippet, and what you see), **Fix:** (the idea in one sentence) and **Tests:** (one line). The gate refuses a body without the first two, or with more than one sentence for the fix. Add **Compatibility:** only when behavior changes for somebody. At most 150 words, a reply 80 (code blocks and checklists are free). Files, functions and steps of the implementation stay in the code. Shapes: `lines/oss/pr-examples.md`.

The reproduction runs on the exact version and shows the observable behavior, not our analysis. Long logs go behind a link or `<details>`.

No background essays, process commentary, self-promotion, repetition, “This PR aims to”, “comprehensive”, “robust”, “seamless” or closing summary. Use the repository's issue-closing convention; local screenshot paths do not render. Never label a text as made by AI; where a repository's written rules demand a statement, ship adds it in their format.

When maintainers reject scope, say exactly what was removed and kept, with a ready-to-post reply. A maintainer should understand a small PR in two minutes and a large one in ten.
