# Self-test attribution and dispatch checks

These checks describe process-local behavior, not UPS hardware or the durable
attempt journal. A restart starts with no pending attribution. The repository
persists an attempt before it invokes dispatch; a persisted attempt is history,
not evidence that the command ran.

Dispatch starts idle. Starting moves it to preparing; the last permission check
under the dispatch lock moves preparing to admitted. Poll generation changes and
stop take the same lock. The command and credential I/O run without that lock.
The archive worker offers a candidate after completing its selected storage work
(which can select no raw rows for quiet online operation). The current acquisition
must also be in `ConfirmedPublication`, with the same generation and a deadline
derived from observation time. A candidate whose publication is still pending can
be retried without blocking acquisition or publication. Final command admission
rechecks the generation, freshness, and running state after preflight.
An error before admission is cancelled; an error after admission is uncertain;
only admitted completion is successful. Any outcome enters result, and collecting
it returns to idle once. Revocation suppresses the success evidence, including
when it precedes result collection. With a terminating command and a later
collection, the machine reaches idle; no progress is claimed for blocked I/O
or absent collection.

Attribution has EMPTY, PENDING, REAL and TEST states and starts EMPTY. A collected success supplies
one completion timestamp. A new CAL episode consumes it as TEST only when the
entire NUT request interval lies in the inclusive interval from completion through
completion plus 12 seconds. NUT can serve cached readings, so this interval does
not prove when the hardware measured the value. Other new battery episodes are REAL, as is hard OB
regardless of prior attribution. A gap or unknown observation revokes the
marker and changes an active TEST episode to REAL; online ends an episode. The
marker is process-local and is never reconstructed from a durable attempt.

Run `uv run pytest -q tests/test_dispatch_model.py` to check the independent
contract model. It exhaustively enumerates 4,680 sequences of one to four events,
shortest first, with representative pre-completion, start, inclusive end and
post-window times, online, hard OB, unknown and gap. Thus the first failing
sequence has minimum length within this finite alphabet. It also checks all eight
admitted/failure/revocation combinations, cancelled admission and one-shot
collection, and 120 shortest-first admission/revocation sequences. The
pre-completion sample is the trigger for a mutant omitting the
lower timestamp bound; the model expects REAL where that mutant returns TEST.
The real-poll regression checks the next CAL and the resulting reserve policy.
These finite checks do not prove arbitrary clock values, thread schedules,
repository readiness synchronization, disk durability, or model-code equivalence.

The normal `just typecheck` gate checks the production publication signatures:
legal confirmation and admission are accepted, and five wrong-state calls must
each still produce their expected argument type error. The fixture makes an
unnecessary expected-error annotation fail. The bounded model in
`tests/test_publication_gate.py` visits all 2,401 length-four traces and their
prefixes over acquisition, archive completion, publication, old callbacks,
expiry, and stop. It checks the local gate; separate runtime tests check
concurrent ownership and filesystem timing.

`uv run pytest -q tests/test_dispatch_composite.py` additionally generates ten
real repository-to-publication scenarios: success, stale generation, lost
repository readiness, uncertain command, and restart, each with a sample
acquired before or after completion. It checks the persisted attempt, admission,
two successive publications, and that a restart followed by a fresh eligible
online period does not repeat the command. The repository uses isolated local
files; command execution is replaced with a controlled subprocess stub. Adapter
tests also cover requests spanning either attribution boundary. These
cases do not enumerate arbitrary concurrent schedules or prove disk durability.
