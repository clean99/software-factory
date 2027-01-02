# PR text

Take the title convention from recent git subjects and title CI; the title states the change. The upstream template comes first; never cut required fields.

At most five sentences and 100 words: the problem, its cause, the change (**Fix:**), how it was tested (**Tests:**) and one limit, only if the maintainer has to know it. The steps under **Reproduce:** are no sentences, but their words count; code, tables, headings, checklists and links are free, and a semicolon ends a sentence. The gate refuses a body without Reproduce and Fix. Link the report, request or earlier fix that named the defect in the sentence about the problem. Promise nothing about what stays the same; what else is not covered goes into validation.md. A reply has 80 words. Code we only read was not hit in use. Implementation details stay in the code. Shapes: `lines/oss/pr-examples.md`.

The reproduction runs on the exact version and shows the observable behavior, not our analysis. Long logs go behind a link or `<details>`.

No background essays, process commentary, self-promotion, “This PR aims to”, “comprehensive”, “robust”, “seamless” or closing summary. Use the repository's issue-closing convention; local screenshot paths do not render. Never label a text as made by AI; where a repository's written rules demand a statement, ship adds it in their format.

When maintainers reject scope, say what was removed and kept.
