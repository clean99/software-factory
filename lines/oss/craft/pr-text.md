# PR text

Take the title convention from recent git subjects and title CI; the title states the change. The upstream template comes first; never cut required fields.

Keep the body short and scannable: a one- or two-sentence summary, then Markdown bullets for **problem**, **change** and **verification**. Bold only facts a maintainer must not miss (broken behavior, a risk or compatibility note, the regression command). A small PR is a few bullets; no fixed headings or word count. Shapes: `lines/oss/pr-examples.md`.

Lead with the observable old behavior and documented contract, then the smallest fix, exact regression command and unchanged neighboring inputs. Give a runnable reproduction on the exact version. Long logs go behind a link or `<details>`.

No background essays, process commentary, self-promotion, repetition, “This PR aims to”, “comprehensive”, “robust”, “seamless” or closing summary. Use the repository's issue-closing convention; local screenshot paths do not render. Ship adds AI disclosure only where the repository asks; never write a pipeline footer into pr.md.

When maintainers reject scope, say exactly what was removed and kept, with a ready-to-post reply. A maintainer should understand a small PR in two minutes and a large one in ten.
