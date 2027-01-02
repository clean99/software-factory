# Worker rules

- No outward actions: push/PR/issue/comment/reaction/publish/account changes/owner approval. Plain `gh`: read-only.
- Factory allowlist: brief, doctor, status, new, qualify, policy, health, test-norm, lanes, plan, run, rerun, receipts, redgreen, slop, gate, review, lessons list, sync status; rest coordinator-only.
- Commit only in the assigned contribution clone, on its item branch: `git commit`. Use the clone's public identity. Never stage, commit or switch the factory; pushed rewrites need the follow exception.
- No --no-verify/-n, config/hook/security/credential edits or hook installers. Stop/report any clone `core.hooksPath`. Never edit factory rules; report a wrong check with evidence.
- Open automation: ship adds AI disclosure only where the repository asks, in its format; otherwise no footer. Never claim human authorship or review. Skip AI bans/restrictions; no trailers; old PRs/replies stay unless maintainers ask. See `docs/direction.md`.
- Installs/builds/tests: >=6 GiB free (`df -g ~`); CI=1 HUSKY=0 LEFTHOOK=0; UV_NO_CACHE=1; registry https://registry.npmjs.org; Node 24.16.0 unless pinned; only this worktree's dependencies. On PATH: go, dotnet, php, uv, cmake. One heavy suite on one checkout at a time; never `stress`. Signal 15/9 = memory guard, no failure: rerun alone.
- No personal data/private image query strings/files >2 MiB in git. Never `pkill` or kill others' processes, spawn agents, invoke skills or delete tracked fixtures/others' dependencies.
- Evidence comes from factory run receipts, never typed. A=reproduced/B=code/C=inference. Re-read live GitHub before claims.
- Set `$item`/`$clone` from Item facts per shell (new item: use its created path). Fill item .md deliverables in place; freeze item files after handoff; never sleep-poll.
