# RTC wake after telemetry-loss shutdown

The optional root-owned `ups-rtc-watch.service` watches the current boot's trusted
NUT shutdown log and requires a recent telemetry-loss safety publication. It arms
the RTC for ten minutes only if no alarm is already present. A durable marker is
written before the attempt; it is cleared only on a later boot after fresh physical
online evidence. Failures and ambiguous evidence suppress the attempt and never
replace or wait for the normal NUT shutdown.

Install the watcher as root-owned `/usr/local/libexec/ups_rtc_watch.py` (not writable
by the monitor user) and install and enable `systemd/ups-rtc-watch.service`. The
unit creates `/var/lib/ups-battery-monitor` using systemd `StateDirectory`. Configure
an install-time unit drop-in with `[Service]` and `Group=<notification-reader-group>`,
using an existing group containing only intended readers. The service still runs as
root. Systemd owns the directory as root and that group, with mode `0750`; the atomic
`rtc-result.json` is mode `0640`. Without the drop-in the group defaults to root, so
an unprivileged notification user cannot read it. The journal
records `UPS_RTC_RESULT` and, on a later boot, `UPS_RTC_BOOT`: matching the planned
time does not establish that the RTC caused the boot. The service is asynchronous,
so a shutdown can outrun the attempt. Verify using simulation and record a real
result only after a natural event; do not intentionally power off or reboot.
