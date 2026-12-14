# Episode selection: executable bounded model

This specifies E1-P, the in-memory selection of evidence, not the classifier,
history writer, battery model, or physical battery. `test_episode_transitions.py`
is the executable transition relation and its implementation correspondence.

## State and events

The initial phase is QUIET. DISCHARGE contains one open episode; RECHARGE
records below-full online samples after its closure; POST_FULL records a bounded
tail after full charge. The latter has an inclusive deadline. Inputs are a
classifier kind, status flags, battery percentage, and timestamp. With kind
REAL or TEST, an OB or CAL flag starts or continues DISCHARGE, taking priority
over an OL flag. UNKNOWN and active classifications without OB/CAL do nothing.
ONLINE is handled as online; the classifier is responsible for classifying mixed
active flags. A discharge closes exactly once on ONLINE, before storage completes.

On closure or during RECHARGE, below 100 selects RECHARGE; exactly 100 with a
configured window selects POST_FULL until `at + window`; otherwise select QUIET.
In POST_FULL, below 100 selects RECHARGE, otherwise stay through the inclusive
deadline and return to QUIET after it. Any valid active event starts a new
DISCHARGE. QUIET online samples can form bounded prehistory; selected evidence
and the terminal sample must not merge distinct episodes. REAL evidence dominates
TEST within one episode. Restoring an active tail selects DISCHARGE; explicitly
charging, below-full online tail selects RECHARGE; other online tails select
QUIET, because a post-full deadline is not safely recoverable.

## Obligations and checking route

Run `uv run pytest tests/application/test_episode_transitions.py`. The test
enumerates every sequence of length 0–5 over seven representative events, in
shortest-first order, resetting both machine and independent model each time.
It compares phase, closure and selected-row effects after each step and asserts
all 14 reachable phase-pair transitions in that alphabet. The first failing
sequence is a minimum-length counterexample within this enumeration; the test
prints it for replay. Every state is reachable and every state has an enabled
input, so no modeled state is a deadlock. With a finite deadline, continued
online inputs after the deadline leave POST_FULL; an online input closes an open
DISCHARGE. This is conditional progress, not a promise that hardware supplies
those inputs. The sequential model assumes ordered classifier outputs and
nondecreasing timestamps; it does not cover concurrent calls or arbitrary clock
changes. Five-step enumeration is bounded testing, not a proof of equivalence.

The composite test uses the real runtime worker and JSONL writer for two distinct
typed episodes. It injects a summary failure after closure, verifies subsequent
raw rows still reach disk while learning is blocked, permits recovery, checks one
copy of each row and summary, and restores the charging tail. Progress across
this seam assumes the writer recovers, ordered
updates remain available, and storage has capacity; it does not claim recovery
from ambiguous corruption, overflow, lost in-memory updates, or process exit
before raw evidence is durable. Existing startup reconciliation and runtime
worker tests cover additional ordering and restart cases separately.
