# Direction: the factory is the portfolio

Decided by the owner on 2026-11-20. This page overrides older guidance where they conflict.

## What changes

The product is the factory, not the individual pull requests. The project demonstrates that its owner can engineer a system that ships useful code to real open-source projects, fast and at a high bar. Pull requests are the factory's output and its evidence.

The factory stops presenting its work as hand-written. Contributions are openly automated:

- Where a project's rules ask contributors to disclose AI use, the pull request description discloses it. Elsewhere the description carries no factory footer or pipeline link (owner, 2026-11-27); asked directly where a contribution came from, the factory answers truthfully and never claims human authorship or review. Commits keep each project's own conventions.
- A project whose rules ban or restrict AI-generated contributions is not a candidate. Where a project asks for a disclosure in a set format, the factory uses that format.
- Pull requests opened before 2026-11-20 are left as they are.
- The GitHub profile says plainly that the account's contributions are run by the factory, shows the status card and the five projects with the most merged pull requests, and links the factory's home page, source and status board (owner, 2026-12-26: only the top five, each with a link to our pull requests).

The owner talks about how the factory is engineered: architecture, gates, review independence, evaluation, cost, running on cheaper models, failure modes and their fixes. Individual pull requests are evidence, not the story.

## What stays

- Only pull requests with a real positive impact. Each names who hits the problem and the impact, with evidence. Volume for its own sake is a defect.
- No issue that its reporter or anyone else has claimed.
- Independent review and coordinator review before anything is published.
- Personal data stays private: account details, local paths, employer, private notes, owner actions and interview material are never published.

## Public surfaces

| Surface | Content |
| --- | --- |
| Public factory repository | The factory's code, tests, schedules, docs, lessons and metrics, exported from this private repository after a leak scan. Records that carry personal data stay here. |
| Home page | The landing page at `public.dashboard_url`, explaining the factory through its process, outcomes and evidence. |
| Status board | `board.html` beside the landing page, built from the metrics and published with the public repository. The public snapshot is refreshed after daily sessions, not from unreviewed weekly changes. |
| GitHub profile | A plain statement that the factory runs the account's contributions, the status card, the top five projects and links to the home page, source and status board. The factory is the only pinned repository. |

## Metrics

Two rates lead. Both are defined in `docs/metrics.md` and use one cohort: pull requests opened at least 14 days before the snapshot.

| Rate | Formula | Who decides it |
| --- | --- | --- |
| Merge rate | merged / opened, with closed and unanswered pull requests kept in the denominator | Maintainers. The factory influences it through what it selects. It is kept as the signal of whether projects want the work, and it is never presented as something the factory controls |
| First-round quality | merged without rework / merged | The factory's build and review, and how strictly each project reviews. This is the headline quality number |

How long maintainers take to answer, approve or merge is their time. Those durations are not tracked and are never a target. A pull request nobody answered is counted under its own reason; it is not timed.

Every pull request that was not merged without rework gets one recorded reason, and most reasons name the stage that owns them. Process numbers such as candidates stopped before publishing, send-backs by independent review, scheduled sessions finished and the factory's test count explain the two rates. They are not goals. A number without a reliable source is shown as not measured rather than estimated.

## Working rule

A change to the factory is judged by its effect on these metrics. The checked-in schedule starts three daily coordinator sessions, at 05:43, 13:43 and 21:43 Asia/Singapore, and a weekly review on Sunday at 22:30. Since 2026-12-15 the factory keeps a steady pulse instead of chasing volume: a few high-signal new pull requests a day as the floor to aim for, with no daily cap since 2026-12-22, drawn first from the Core Pool of proven fast-merging repositories (the active depth lanes in `lines/oss/lanes.json`), only in repositories that merged an outside contributor's work recently. Repositories outside the pool are explored within a weekly budget, in any language and field: backend, infrastructure and systems projects count as much as frontend ones (owner, 2026-12-22). Repositories left out are dormant, which stops new scouting there but keeps every follow-up on existing pull requests. Where a project asks contributors to write their own descriptions and replies, its lane is marked email-hitl and the owner types that prose; the factory never ships a pull request there without it. The numbers live in `lines/oss/policy.md`. The quality rules above still decide each pull request, and a shortfall is reported rather than filled. The weekly review reads the status board, names the bottleneck and prepares changes for the owner to accept. Proposed changes to `factory/core/public-improvements.json` stay on the review branch until accepted; the public snapshot must not present them as deployed.
