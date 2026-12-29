# UPS Battery Monitor

Safe, unattended UPS monitoring for a small host. The daemon reads a physical UPS through NUT,
publishes a conservative virtual UPS, records useful telemetry, and keeps operator-facing history
compact and honest.

## Product contract

- One daemon polls the physical NUT UPS once per second. Temporary stalls in archive storage,
  virtual UPS publication, or latch checkpointing do not stop physical reads or admission to the
  bounded in-memory archive queue. Only the latest pending safety state is eligible for
  publication; admitted archive jobs are processed in order.
- `upsmon` remains responsible for host shutdown. This daemon sends no power or shutdown commands
  and may send only the guarded quick self-test command described below.
- A single append-only file, `~/.local/state/ups-battery-monitor/telemetry.jsonl`, records
  raw physical samples for blackouts, tests, and recharge. Samples include up to 120 seconds of
  pre-event and post-event context where available; missing values stay missing.
- `history.jsonl` keeps compact event aggregates, and `scripts/blackout-history.py` prints
  recorded blackouts and unclassified discharges without requiring an operator to scan raw samples;
  it does not infer outage origin. History is derived from the raw telemetry and is not the evidence
  source.
- For an offline experiment, run `just model-eval` or `just model-eval /path/to/state`. It is
  read-only and scores voltage five minutes ahead, once per eligible outage after its first minute.
  Its minimum forecast is separate from the end-of-window replay: training uses only prior complete
  outages, and predicts the median voltage drop among up to five similar moments, matched by elapsed
  time, recent voltage, load, and voltage change. This is an evaluation only; it does not affect
  shutdown behavior or operational safety.
  Compare holding the initial load fixed with extrapolating the first minute’s time-weighted
  Peukert drain and mean load. A separate replay uses actual loads over each interval and at the
  endpoint; it is not a forecast. IR evidence is pooled first-difference OLS across natural
  outages, including short outages; each later outage is scored using fits from earlier outages
  only. Its `0.05 / sqrt(sum(delta load²))` uncertainty is a voltage-resolution proxy, not a
  confidence interval. No runtime minutes are scored and no settings are changed.
- Runtime JSON contracts are typed and documented beside their codecs in
  `minimal_event_file.py`, `battery_history.py`, and `model_state_schema.py`; decoding validates
  untrusted file contents before the daemon uses them.
- An eligible closed natural blackout may contribute pooled, durable first-difference IR evidence;
  no minimum load-step threshold applies. Runtime updates use independent pooled evidence collected
  only since the last update, require leave-one-out stability, and apply bounded downward-only
  corrections. Every observation and applied change, its size, source event, and reason are appended
  to `history.jsonl`. The supported IR compensation range is 0.005–0.040 V/percentage point; model
  files outside it are rejected on load, not recalibrated live.
- After a 14-day quiet period, once the UPS is fully charged and online, the daemon records a
  durable self-test attempt before sending the NUT command. Failed or uncertain attempts also
  count toward the cooldown; an attempt is not proof that discharge occurred. Captured samples are
  operational evidence, never a capacity or battery-health claim.
- Virtual low-battery status is based on the configured shutdown threshold or a two-minute hard
  floor. On telemetry loss, known-full online readings and credible battery-operation readings
  use the last modeled runtime: the wait is one quarter of runtime above the configured shutdown
  reserve, capped by the gap between that reserve and the two-minute hard floor (180 seconds with
  the default five-minute reserve), but never less than 30 seconds, even near the threshold.
  Missing, unreliable, partial, or charging readings use the normal 30-second fallback. Time is
  measured from the observation behind the last successful publication; repeated errors do not
  restart it. A synthetic critical status is a
  telemetry-loss fail-safe, not a physical battery-state reading. Existing modeled low-battery
  output is preserved immediately. A cold start without a previous publication waits at least
  30 seconds without inventing a low-battery reading. Raw firmware `LB` is observed separately; it is not the modeled threshold.
  Model runtime is an estimate, not a guarantee. On mains, `battery.charge` reports the UPS's value
  rather than inventing 100%; unavailable measurements remain unknown.
- `scripts/blackout-history.py` reconstructs recorded outages from raw telemetry and marks
  ambiguous discharges as unclassified. The installer configures and verifies the service and NUT
  integration; optional user MOTD installation is separate.

The monitor reports what its sensors observed. It does not infer exact capacity, state of health,
temperature, current, or an empty-battery endpoint when those measurements are unavailable. Raw
telemetry is the evidence source for observed discharge; derived summaries can be replayed from
it, but the original self-test-attempt record exists only in `history.jsonl`. Missing, corrupt,
or lost raw evidence cannot be reconstructed and must not be replaced with guessed values.

The fixed NUT name, five-minute shutdown threshold, and stock 7.2 Ah rating live in the frozen
Python `Config`. This single-host service has no operator-facing configuration file; `model.json` is
managed runtime state.

## Optional USB evidence watcher

The separate systemd user unit `systemd/ups-usb-watch.service` listens for
failed safety-poll messages from `ups-battery-monitor.service` and records the
first successful recovery, including recovery after a monitor restart. It
captures metadata for matching `0764:0501` USB nodes and the NUT driver process
identity; it does not include raw driver/libusb errors, access the UPS through
NUT, change the driver, or attempt automatic USB repair. The user running the
unit must be able to read the monitor journal with
`journalctl -u ups-battery-monitor.service`.

After readiness, a loss is recorded with a diagnostic snapshot immediately;
the optional alert is sent only after 60 consecutive seconds of observed
unavailability. Recovery cancels the alert, repeated failures do not restart
the timer, and each outage gets at most one alert. The watcher also checks the
published UPS status for a silent monitor stoppage. If monitoring never starts,
alert when both 120 seconds from system boot and 60 seconds observed by the
watcher have elapsed; these periods are not stacked. Shutdown behavior is
unchanged.

Enable it with:

```bash
systemctl --user enable --now "$HOME/repos/j2h4u/ups-battery-monitor/systemd/ups-usb-watch.service"
```

Take a one-time snapshot without enabling the watcher:

```bash
python3 ~/repos/j2h4u/ups-battery-monitor/scripts/ups_usb_watch.py --snapshot
```

View watcher events with:

```bash
journalctl --user -u ups-usb-watch.service
```

For evidence across boots, the system journal must be persistent and the user
manager must linger (`loginctl enable-linger "$USER"`); otherwise boot-time
watching and/or older journal entries may be unavailable. Watcher timestamps
are UTC. Use them to correlate privileged kernel logs and
`nut-driver@cyberpower.service` logs separately.

## Roadmap

Delivered:

- Unattended protection: one-second physical polling, conservative virtual UPS publication, and
  `upsmon`-owned shutdown with fail-closed freshness handling.
- Durable observation: raw blackout, self-test, and recharge telemetry plus derived history and
  compact CLI/MOTD views.
- Safe automatic feedback: eligible natural-blackout IR observations, bounded cohort updates, and
  guarded operational self-tests.

Remaining:

- Make shutdown forecasts visibly model-derived, conservative, and evidence-backed without
  presenting them as exact capacity or state of health.
- Make incomplete-event outcomes, feedback refusals, and comparable battery-health trends clear to
  the operator; report insufficient evidence instead of inventing a health score.

## How it works

```text
physical UPS -> NUT -> monitor.py -> safe virtual UPS -> upsmon / MOTD
                         |
                         `-> telemetry.jsonl + history.jsonl -> blackout-history.py
```

Raw telemetry is append-only and must not be edited by hand. Journald remains useful for service
diagnostics but is not a replacement for the telemetry file.

## Install and operate

```bash
sudo scripts/install.sh
upsc cyberpower-virtual@localhost
scripts/blackout-history.py --year "$(date -u +%Y)"
bash ~/scripts/motd/51-ups-health.sh
```

The installer is the single supported installation path. It installs and verifies the systemd and
NUT integration, then enables the monitor. Keep NUT bound to localhost for this single-host setup.
It requires `nut-monitor` to be active and exactly one unambiguous physical-or-virtual CyberPower
`MONITOR` route in the upsmon configuration.

Persistent state lives in `~/.local/state/ups-battery-monitor/`:

- `telemetry.jsonl` is the append-only raw event stream;
- `history.jsonl` contains compact derived episode summaries and feedback receipts;
- `model.json` contains validated runtime model state.

Do not edit, truncate, merge, or reconstruct these files by hand.

### Health checks

```bash
systemctl is-active ups-battery-monitor.service
upsc cyberpower@localhost ups.status
upsc cyberpower-virtual@localhost ups.status
upsc cyberpower-virtual@localhost battery.runtime
scripts/blackout-history.py --day "$(date -u +%F)"
bash ~/scripts/motd/51-ups-health.sh
journalctl -u ups-battery-monitor.service --since today --no-pager
```

The physical and virtual UPS should agree during normal online operation. If the service is
inactive, inspect its status and journal, then verify the physical UPS independently with `upsc`.
If physical and virtual status disagree, stop and investigate; do not edit state or start a second
monitor against the same UPS. `upsmon` remains responsible for host shutdown.

## Development

```bash
uv sync --group dev
just check
```

## Requirements and license

Python 3.13+, NUT 2.8+, systemd, and `python3-systemd`.

[MIT](LICENSE)
