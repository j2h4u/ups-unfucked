# Current contributor context

Keep the runtime small and safety-first:

```text
physical NUT -> one-second monitor -> virtual UPS publication -> upsmon
                                      `-> raw telemetry + derived history
```

The monitor reads NUT and publishes the safety projection before passing each observation to the
RAM repository. Its episode tracker selects evidence in four phases: QUIET, DISCHARGE, RECHARGE,
and POST_FULL. See [EPISODE_TRANSITIONS.md](EPISODE_TRANSITIONS.md) for transitions and capture
rules. An ordered background worker persists selected telemetry and derived history. NUT
communication and publication to the default `/run` tmpfs (including the safety latch) remain in
the polling thread; they are not covered by persistent-I/O isolation. The monitor does not invoke
host shutdown; the guarded quick self-test is the only automatic NUT command, and `upsmon` owns
host shutdown. Publication writes have a 60-second deadline; invalidating stale output has a
10-second deadline. A publication failure invalidates stale output and stops the daemon. Systemd
retries failed starts indefinitely, with a 10-second delay between attempts.

Startup synchronously opens and strictly validates the model; a missing or invalid model prevents
startup. Archive loading and recovery run in the worker, so they do not delay the first safety
publication or watchdog notification. New observations continue to enter RAM while the archive
loads, then are replayed in order against the recovered episode state. Learning and self-test
decisions wait for recovery and replay. Archive errors are reported and retried. A recovered
charging baseline is reused only when it joins the live charge without an observation gap.

Each poll uses the last confirmed immutable model snapshot while the worker performs model updates.
Self-test attempts are recorded before dispatch, and the decision is rechecked against current
observations before the command runs; delayed work must not dispatch a stale test.

The worker's in-memory queue holds at most 3,600 jobs, not guaranteed durable samples. If it fills,
new samples are skipped, the storage error is reported, and learning is disabled for the rest of
the process. A storage or feedback failure temporarily suspends learning while recovery is retried.
An abrupt process or host stop can lose queued data and other not-yet-persisted RAM evidence. On
orderly stop the worker is given up to five seconds to drain; if it is still busy, model ownership
remains with that worker until it finishes, but process exit can still lose the remaining backlog.
Within that window it retries failed raw writes, summaries and feedback assessment; it reports
unfinished or ambiguous assessment and does not dispatch self-tests while stopping. An uncertain
raw rollback stops the worker rather than risking a duplicate append. Queue overflow is not
persisted as a gap boundary, so a restart cannot reliably identify every missing observation.
These limits protect safety polling, not archival completeness.

The systemd watchdog remains active during a bounded grace after a successful
publication while the monitor loop is responsive. It stops refreshing once that
publication is stale or fails; it does not mask a stuck loop.

`systemd/ups-usb-watch.service` is a separate, optional systemd user unit. It
listens to `ups-battery-monitor.service` journal messages and records USB
evidence on a failed safety poll and the first successful recovery (including
after a monitor restart). Its snapshot contains metadata for matching USB
`0764:0501` device nodes and the NUT driver process identity, not raw driver or
libusb errors. It does not access the UPS through NUT, change the driver, or
attempt USB repair. Reading the monitor journal requires permission to run
`journalctl -u ups-battery-monitor.service`.

Timestamps are UTC. Correlate them with privileged kernel logs and
`nut-driver@cyberpower.service` logs separately; the watcher does not collect
either log stream.

## Durable data

The raw stream is `~/.local/state/ups-battery-monitor/telemetry.jsonl`. Its exact eight-field
`TelemetrySample` contract is documented in [MINIMAL_EVENT_JSONL.md](MINIMAL_EVENT_JSONL.md) and
implemented in `src/adapters/minimal_event_file.py`. Keep raw lines unchanged; missing NUT values
remain `null`.

`history.jsonl` is derived state: episode summaries, IR observations, model-update receipts, and
self-test command attempts written before dispatch. An attempt is not proof of discharge. A
14-day cooldown applies to recorded attempts as well as completed tests and blackouts. Attempt
records are not derivable from raw telemetry and must be retained as authoritative history.
`scripts/blackout-history.py` reports recorded blackouts and unclassified discharges from raw
telemetry and history; it does not infer outage origin. Archive restore errors are retried after
30 seconds, independently of the safety wait after telemetry loss. `model.json` is validated model
state; its supported IR compensation range is 0.005–0.040 V/percentage point, and values outside
that range are rejected on load rather than recalibrated live. None of these derived values are
proof of capacity, SoH, temperature, or battery current. Raw telemetry loss is irrecoverable
evidence loss; never reconstruct it from summaries or fill missing values by guess.

IR evidence is pooled first-difference OLS across eligible natural outages, including short
outages; there is no minimum load-step threshold. `model-eval` uses fits from earlier outages only
when scoring each later outage. Its `0.05 / sqrt(sum(delta load²))` uncertainty is a
voltage-resolution proxy, not a confidence interval. Runtime feedback pools independent evidence
collected only since the previous update, requires leave-one-out stability, and applies bounded
downward-only corrections.

Virtual low-battery has distinct causes: the configured shutdown threshold is model-derived, while
the two-minute hard floor is a safety bound. On polling loss, known-full online or credible battery
readings use the last modeled runtime: wait one quarter of runtime above the configured shutdown
reserve, capped by the reserve-to-floor gap (180 seconds for the default five-minute threshold).
The wait is never less than 30 seconds, even near the threshold. Missing, unreliable, partial, or charging readings use
the normal 30-second fallback. Measure from the last successful publication; repeated failures do
not restart the timer. Synthetic critical status is a telemetry-loss fail-safe, not a physical
reading, and model runtime is not a guarantee. Existing modeled low-battery output is preserved
immediately. Cold start without a previous publication waits at least 30 seconds without synthetic LB.
Firmware `LB` is retained as a raw observation, not treated as the modeled limit. Mains-side
`battery.charge` uses the UPS-reported percentage; do not publish a fabricated 100% when unknown.

## Contributor rules

- Preserve one-second polling and the read-only NUT boundary except for the guarded quick test.
- Keep safety publication ordered before persistence and diagnostics.
- Keep observed raw telemetry distinct from derived interpretation.
- Keep the one-shot test command journaled before dispatch and preserve ambiguity after uncertain
  delivery or loss of raw evidence.
- Run `just check` before handing off a release candidate.
