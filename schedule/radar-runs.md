# Radar runs

How a run the radar started differs from `session-shift.md`; everything not named here is the same.

The run key contains `-event-`. The radar has just read GitHub, so skip the refresh of Start step 4. Everything else in Start applies: an express run reads the public issue inbox (step 5) before its first wave, because a maintainer may have opted out since the last timed shift.

- **Feedback:** an answer to a maintainer is due within an hour of the message. Each waiting thread gets a session of its own; the general run keeps the timed slots and work of no thread. Take people's requests before bots and CI, which wait 20 minutes for their burst to settle. A thread session sees only its thread. When the thread is answered and pushed, or only waits for others, close it like an express session; while another session's worker writes the same repository, wait and poll `bin/factory next`.
- **Express:** a session works on the one issue its prompt names, from scout to PR; `bin/factory next` shows only that issue. It is due as a PR two hours after we found it; the task note carries the time. Accept a scout's `drop` at once and ack it. When the wave returns, do the coordinator review and `bin/factory ship` immediately. A PR that is late but ready is shipped; one that is on time but not ready is not. When the PR is open or the issue is dropped or parked, wait for the session's own workers, commit its records with `bin/factory commit`, end the shift and stop; the next issue gets its own session.
- **Daily between slots:** finish the items already begun, scout nothing, then close.
- In feedback and express runs the wave works in the background: run `bin/factory next` every few minutes meanwhile and start what it adds as a separate wave. It leaves out everything a worker already holds, so this is not an overlapping wave. When it prints “Wait for the work in progress”, wait; do not close the shift.
