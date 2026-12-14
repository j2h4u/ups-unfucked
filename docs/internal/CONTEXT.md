# Current contributor context

Keep the runtime small and safety-first:

```text
physical NUT -> one-second monitor -> virtual UPS publication -> upsmon
                                      `-> raw telemetry + derived history
```

The monitor reads NUT and publishes the safety projection before writing telemetry or history. It
does not invoke host shutdown; the guarded quick self-test is the only automatic NUT command, and
`upsmon` owns host shutdown. A publication failure invalidates stale output and stops the daemon.

## Durable data

The raw stream is `~/.local/state/ups-battery-monitor/telemetry.jsonl`. Its exact eight-field
`TelemetrySample` contract is documented in [MINIMAL_EVENT_JSONL.md](MINIMAL_EVENT_JSONL.md) and
implemented in `src/adapters/minimal_event_file.py`. Keep raw lines unchanged; missing NUT values
remain `null`.

`history.jsonl` is derived state: episode summaries, IR observations, model-update receipts, and
self-test command attempts written before dispatch. An attempt is not proof of discharge. A
14-day cooldown applies to recorded attempts as well as completed tests and blackouts. Attempt
records are not derivable from raw telemetry and must be retained as authoritative history.
`scripts/blackout-history.py` reads raw telemetry and history, reporting ambiguous discharge
without calling it a natural blackout. `model.json` is validated model state; none of these
derived values are proof of capacity, SoH, temperature, or battery current. Raw telemetry loss is
irrecoverable evidence loss; never reconstruct it from summaries or fill missing values by guess.

Virtual low-battery has distinct causes: the configured shutdown threshold is model-derived, while
the two-minute hard floor is a safety bound. After a prior publication, polling loss can result in a
synthetic critical status after 30 seconds, or sooner on battery when the remaining modeled reserve
margin is smaller; this is a telemetry-loss fail-safe, not a physical reading. Existing modeled
low-battery output is preserved. Firmware `LB` is retained as a raw observation, not treated as
the modeled limit. Mains-side `battery.charge` uses the UPS-reported percentage; do not publish a
fabricated 100% when the reading is unknown.

## Contributor rules

- Preserve one-second polling and the read-only NUT boundary except for the guarded quick test.
- Keep safety publication ordered before persistence and diagnostics.
- Keep observed raw telemetry distinct from derived interpretation.
- Keep the one-shot test command journaled before dispatch and preserve ambiguity after uncertain
  delivery or loss of raw evidence.
- Run `just check` before handing off a release candidate.
