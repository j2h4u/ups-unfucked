# UPS notifications

The optional user service uses the existing Dagster notification sender and its
existing host-side configuration. The monitor and the shutdown decision never
wait for network delivery. The USB watcher must already be installed.

For an outage after readiness, the watcher records the loss and diagnostic
snapshot immediately, but sends the optional alert only after 15 uninterrupted
seconds of observed unavailability. Recovery cancels it; repeated failures do
not restart the timer, and each outage gets at most one alert. At cold boot, the
first fresh publication is allowed 120 seconds from system boot, while the same
15-second observed-unavailability threshold still applies. A late-starting
watcher alerts after 15 seconds of observed unavailability.
The watcher continues checking the virtual publication during journal silence,
so a missing, stale, or synthetic publication also starts an outage. A new
fresh publication closes it, even if the monitor stopped without logging a loss.

To install on the intended host, link the two notification units, install the
USB watcher drop-in, reload the user manager and enable the path and service.
The service runs once at user-manager startup to report an RTC shutdown from a
previous boot; the path unit observes new RTC result files. The deployment must
ensure the user manager remains active without an interactive login and that
the RTC result directory is traversable and its file readable by the user.

From the installed repository as the service user:

```sh
install -d "$HOME/.config/systemd/user/ups-usb-watch.service.d"
install -m 0644 systemd/ups-usb-watch.service.d/notifications.conf \
  "$HOME/.config/systemd/user/ups-usb-watch.service.d/notifications.conf"
systemctl --user link "$PWD/systemd/ups-notification.service" "$PWD/systemd/ups-notification.path"
systemctl --user daemon-reload
systemctl --user restart ups-usb-watch.service
systemctl --user enable --now ups-notification.path ups-notification.service
```

Enabling the service runs the result check immediately. These commands are for
deployment, not for tests: they can send a real message if a result exists.

The sender records each attempt before delivery to avoid repeated messages;
delivery failures are logged and are not retried. If the user manager, network,
or notification endpoint stops before the RTC result is written, the shutdown
message can be lost. The next boot report does not claim the RTC caused boot.
RTC timestamps are UTC as recorded in the result file.
