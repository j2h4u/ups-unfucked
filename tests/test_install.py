"""Targeted tests for install.sh's private battery-state handling."""

import json
import shlex
import subprocess
from pathlib import Path

import pytest

INSTALL = Path(__file__).parents[1] / "scripts" / "install.sh"


def test_installer_requires_runtime_python_313_before_mutations() -> None:
    source = INSTALL.read_text()
    version_check = "sys.version_info < (3, 13)"
    assert version_check in source
    assert source.index(version_check) < source.index("ensure_private_state() {")


def _private_state_helper() -> str:
    source = INSTALL.read_text()
    start = source.index("ensure_private_state() {")
    end = source.index('\nif [[ "$DRY_RUN" == "yes" ]]; then\n    ensure_private_state', start)
    return source[start:end]


def _transaction_helpers() -> str:
    source = INSTALL.read_text()
    bounded_start = source.index("bounded_restart() {")
    bounded_end = source.index("\n# === PREREQUISITE", bounded_start)
    start = source.index("assert_restore_target_safe() {")
    end = source.index("\ntrap finish_transaction EXIT", start)
    return source[bounded_start:bounded_end] + "\n" + source[start:end]


def _render_helper() -> str:
    source = INSTALL.read_text()
    start = source.index("render_staged_units() {")
    end = source.index("\n# shellcheck disable=SC2317", start)
    return source[start:end]


def _run_helper(
    home: Path,
    *,
    dry_run: bool,
    service_active: bool = False,
    event_log: Path | None = None,
    fault: str = "",
) -> subprocess.CompletedProcess[str]:
    event_path = event_log or home.parent / "events.log"
    command = f"""
set -euo pipefail
DRY_RUN={"yes" if dry_run else "no"}
STATE_INCOMPATIBLE=no
INSTALL_HOME={shlex.quote(str(home))}
RUN_USER=$(id -un)
REPO_ROOT={shlex.quote(str(INSTALL.parents[1]))}
EVENT_LOG={shlex.quote(str(event_path))}
SERVICE_ACTIVE={"yes" if service_active else "no"}
FAULT={shlex.quote(fault)}
trap 'printf "GUARD=%s\\n" "$STATE_INCOMPATIBLE" >&2; exit 99' TERM
trap 'printf "GUARD=%s\\n" "$STATE_INCOMPATIBLE" >&2' EXIT
python3() {{
    if [[ -n "$FAULT" && "$1" == "-c" && "$2" == *atomic_write_model* ]]; then
        command python3 -c "import os, signal
from src.adapters import model_state_persistence as files
def fail(path):
    if os.environ.get('INSTALL_TEST_FAULT') == 'signal': os.kill(os.getppid(), signal.SIGTERM)
    raise OSError('injected directory sync failure')
files.sync_directory = fail
$2" "${{@:3}}"
    else
        command python3 "$@"
    fi
}}
export INSTALL_TEST_FAULT="$FAULT"
log_error() {{ echo "[ERROR] $*" >&2; }}
log_ok() {{ echo "[OK] $*"; }}
log_info() {{ echo "[INFO] $*"; }}
timeout() {{ shift; "$@"; }}
run_cmd() {{
    if [[ "$DRY_RUN" == "yes" ]]; then
        echo "[DRY-RUN] Would run: $*"
    else
        "$@"
    fi
}}
systemctl() {{
    case "$1" in
        is-active)
            printf 'is-active\\n' >> "$EVENT_LOG"
            [[ "$SERVICE_ACTIVE" == "yes" ]]
            ;;
        stop)
            printf 'stop\\n' >> "$EVENT_LOG"
            SERVICE_ACTIVE=no
            ;;
        *)
            return 1
            ;;
    esac
}}
mkdir() {{
    printf 'mkdir\\n' >> "$EVENT_LOG"
    command mkdir "$@"
}}
{_private_state_helper()}
ensure_private_state
printf 'STATE_INCOMPATIBLE=%s\\n' "$STATE_INCOMPATIBLE"
"""
    return subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)


def test_install_dry_run_does_not_create_or_modify_state(tmp_path):
    home = tmp_path / "home"

    result = _run_helper(home, dry_run=True)

    assert result.returncode == 0
    assert "Would ensure private state directory" in result.stdout


def _transaction_boundary_command(home: Path, events: Path) -> str:
    source = INSTALL.read_text()
    start = source.index("\nsnapshot_runtime_state\n", source.index("\nrender_staged_units\n"))
    end = source.index("\n# === SERVICE FILE INSTALLATION ===", start)
    caller = source[start:end]
    return f"""
set -euo pipefail
DRY_RUN=no
TRANSACTION_ROOT=''
TRANSACTION_ACTIVE=no
INSTALL_HOME={shlex.quote(str(home))}
RUN_USER=$(id -un)
REPO_ROOT={shlex.quote(str(INSTALL.parents[1]))}
EVENT_LOG={shlex.quote(str(events))}
log_error() {{ echo "$*" >&2; }}
log_info() {{ :; }}
log_ok() {{ :; }}
run_cmd() {{ "$@"; }}
timeout() {{ shift; "$@"; }}
systemctl() {{
    printf '%s\\n' "$*" >> "$EVENT_LOG"
    case "$1" in
        is-active) return 0 ;;
        stop) return 1 ;;
        *) return 1 ;;
    esac
}}
{_transaction_helpers()}
rollback_transaction() {{ printf 'rollback\\n' >> "$EVENT_LOG"; }}
snapshot_runtime_state() {{ :; }}
trap finish_transaction EXIT
{_private_state_helper()}
{caller}
"""


def test_preflight_refusal_does_not_touch_services_or_trigger_rollback(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".local").mkdir()
    (home / ".local" / "state").symlink_to(tmp_path)
    events = tmp_path / "events"
    result = subprocess.run(
        ["bash", "-c", _transaction_boundary_command(home, events)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "Refusing symlink" in result.stderr
    assert not events.exists()


def test_failure_after_service_stop_attempt_triggers_rollback(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    events = tmp_path / "events"
    result = subprocess.run(
        ["bash", "-c", _transaction_boundary_command(home, events)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert events.read_text().splitlines() == [
        "is-active --quiet ups-battery-monitor",
        "stop ups-battery-monitor",
        "rollback",
    ]


def test_install_ensures_private_state_and_repairs_modes(tmp_path):
    home = tmp_path / "home"
    state = home / ".local" / "state" / "ups-battery-monitor"
    state.mkdir(parents=True)
    state.chmod(0o755)

    result = _run_helper(home, dry_run=False)

    assert result.returncode == 0
    assert state.stat().st_mode & 0o777 == 0o700
    assert (state / "model.json").is_file()
    assert "STATE_INCOMPATIBLE=no" in result.stdout


def test_install_migrates_model_preserving_ir_coefficient(tmp_path):
    from src.adapters.model_state_schema import load_target_state

    home = tmp_path / "home"
    state = home / ".local" / "state" / "ups-battery-monitor"
    state.mkdir(parents=True)
    model = state / "model.json"
    model.write_text(
        '{"soh":1.0,"physics":{"peukert_exponent":1.2,'
        '"ir_compensation":{"k_volts_per_percent":0.022}},'
        '"lut":[{"v":13.7,"soc":1.0},{"v":10.8,"soc":0.0}]}\n'
    )

    result = _run_helper(home, dry_run=False)

    assert result.returncode == 0, result.stderr
    migrated, _ = load_target_state(model)
    assert migrated["physics"]["ir_compensation"]["k_volts_per_percent"] == 0.022
    assert "Removed fixed battery assumptions" in result.stdout
    assert "STATE_INCOMPATIBLE=yes" in result.stdout


@pytest.mark.parametrize("key", ["soh", "lut"])
def test_install_normalizes_null_legacy_key(tmp_path, key):
    from src.adapters.model_state_schema import (
        fresh_target_state,
        load_target_state,
        normalize_legacy_state,
    )

    home = tmp_path / "home"
    state = home / ".local" / "state" / "ups-battery-monitor"
    state.mkdir(parents=True)
    model = state / "model.json"
    model.write_text(json.dumps({**fresh_target_state(), key: None}))
    candidate = json.loads(model.read_text())
    assert normalize_legacy_state(candidate, source=str(model))
    result = _run_helper(home, dry_run=False)
    assert result.returncode == 0, result.stderr
    assert "STATE_INCOMPATIBLE=yes" in result.stdout
    load_target_state(model)


def test_install_rejects_invalid_remainder_without_replacement(tmp_path):
    home = tmp_path / "home"
    state = home / ".local" / "state" / "ups-battery-monitor"
    state.mkdir(parents=True)
    model = state / "model.json"
    original = '{"soh":null,"physics":{}}'
    model.write_text(original)
    result = _run_helper(home, dry_run=False)
    assert result.returncode != 0
    assert model.read_text() == original


@pytest.mark.parametrize("fault", ["sync", "signal"])
def test_install_guards_replacement_before_sync_failure_or_signal(tmp_path, fault):
    from src.adapters.model_state_schema import fresh_target_state, load_target_state

    home = tmp_path / "home"
    state = home / ".local" / "state" / "ups-battery-monitor"
    state.mkdir(parents=True)
    model = state / "model.json"
    model.write_text(json.dumps({**fresh_target_state(), "soh": None}))
    result = _run_helper(home, dry_run=False, fault=fault)
    assert result.returncode != 0
    load_target_state(model)
    assert "GUARD=yes" in result.stderr
    if fault == "signal":
        assert result.returncode == 99
    else:
        assert "injected directory sync failure" in result.stderr


def test_install_stops_active_service_before_mutating_private_state(tmp_path):
    home = tmp_path / "home"
    events = tmp_path / "events.log"

    result = _run_helper(home, dry_run=False, service_active=True, event_log=events)

    assert result.returncode == 0
    assert events.read_text().splitlines() == ["is-active", "stop", "mkdir"]
    state = home / ".local" / "state" / "ups-battery-monitor"
    assert (state / "model.json").is_file()


def test_fresh_install_creates_flat_xdg_state_layout(tmp_path):
    home = tmp_path / "home"

    result = _run_helper(home, dry_run=False)

    assert result.returncode == 0
    state = home / ".local" / "state" / "ups-battery-monitor"
    assert (state / "model.json").is_file()
    assert not (state / "events").exists()


def test_install_migrates_legacy_state_without_copy_or_backup(tmp_path):
    home = tmp_path / "home"
    legacy = home / ".config" / "ups-battery-monitor"
    events = legacy / "events"
    events.mkdir(parents=True)
    model_bytes = '{"physics":{"ir_compensation":{"k_volts_per_percent":0.015}}}\n'
    (legacy / "model.json").write_text(model_bytes)
    (events / "telemetry.jsonl").write_text('{"at":"old"}\n')
    (events / "history.jsonl").write_text('{"kind":"old"}\n')
    (legacy / "monitor.lock").write_text("")

    result = _run_helper(home, dry_run=False)

    assert result.returncode == 0, result.stderr
    state = home / ".local" / "state" / "ups-battery-monitor"
    assert (state / "model.json").read_text() == model_bytes
    assert (state / "telemetry.jsonl").read_text() == '{"at":"old"}\n'
    assert (state / "history.jsonl").read_text() == '{"kind":"old"}\n'
    assert (state / "monitor.lock").is_file()
    assert not legacy.exists()
    assert "STATE_INCOMPATIBLE=yes" in result.stdout


def test_install_refuses_ambiguous_state_migration(tmp_path):
    home = tmp_path / "home"
    legacy = home / ".config" / "ups-battery-monitor"
    target = home / ".local" / "state" / "ups-battery-monitor"
    legacy.mkdir(parents=True)
    target.mkdir(parents=True)
    (legacy / "model.json").write_text("old\n")
    (target / "model.json").write_text("new\n")

    result = _run_helper(home, dry_run=False)

    assert result.returncode != 0
    assert "Both legacy and target battery state exist: model.json" in result.stderr
    assert (legacy / "model.json").read_text() == "old\n"
    assert (target / "model.json").read_text() == "new\n"


def test_install_renders_and_verifies_units_before_mutation(tmp_path):
    stage = tmp_path / "transaction"
    fixture_units = tmp_path / "systemd"
    fixture_units.mkdir()
    target = fixture_units / "nut-driver.target"
    server = fixture_units / "nut-server.service"
    driver = fixture_units / "nut-driver@.service"
    target.write_text("[Unit]\nDescription=NUT drivers\n")
    server.write_text(
        "[Unit]\nDescription=NUT server\n[Service]\nType=oneshot\nExecStart=/bin/true\n"
    )
    driver.write_text(
        "[Unit]\nDescription=NUT driver %i\n"
        "[Service]\nType=oneshot\nExecStart=/bin/true\nRemainAfterExit=yes\n"
        "[Install]\nWantedBy=nut-driver.target\n"
    )
    command = f"""
set -euo pipefail
REPO_ROOT={shlex.quote(str(INSTALL.parents[1]))}
SERVICE_SRC="$REPO_ROOT/systemd/ups-battery-monitor.service"
VIRTUAL_DRIVER_SRC="$REPO_ROOT/systemd/nut-driver@cyberpower-virtual.service"
NUT_DRIVER_TARGET_UNIT={shlex.quote(str(target))}
NUT_SERVER_UNIT={shlex.quote(str(server))}
NUT_DRIVER_TEMPLATE={shlex.quote(str(driver))}
TRANSACTION_ROOT={shlex.quote(str(stage))}
RUN_USER=j2h4u
INSTALL_HOME=/home/j2h4u
UPS_VIRTUAL_NAME=cyberpower-virtual
log_error() {{ echo "$*" >&2; }}
mkdir --parents -- "$TRANSACTION_ROOT"
{_render_helper()}
render_staged_units
test -s "$STAGED_SERVICE"
test -s "$STAGED_DRIVER"
test -s "$STAGED_TARGET"
test -s "$STAGED_SERVER"
test ! -e "$TRANSACTION_ROOT/staged/nut-driver.target.wants/nut-driver@cyberpower-virtual.service"
grep -q 'WantedBy=ups-battery-monitor.service' "$STAGED_DRIVER"
! grep -q '@[A-Z_]*@' "$STAGED_SERVICE"
ROOT_FIXTURE="$TRANSACTION_ROOT/root"
mkdir --parents -- "$ROOT_FIXTURE/etc/systemd/system"
cp -- "$STAGED_DRIVER" "$ROOT_FIXTURE/etc/systemd/system/"
systemctl --root="$ROOT_FIXTURE" enable nut-driver@cyberpower-virtual.service
test -L "$ROOT_FIXTURE/etc/systemd/system/ups-battery-monitor.service.wants/nut-driver@cyberpower-virtual.service"
test ! -e "$ROOT_FIXTURE/etc/systemd/system/nut-driver.target.wants/nut-driver@cyberpower-virtual.service"
"""
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr


def test_install_transaction_restores_exact_unit_and_nut_files(tmp_path):
    service = tmp_path / "ups-battery-monitor.service"
    virtual_driver = tmp_path / "nut-driver@cyberpower-virtual.service"
    nut_config = tmp_path / "ups.conf"
    upsmon = tmp_path / "upsmon.conf"
    for path, contents in (
        (service, "old service\n"),
        (virtual_driver, "old exact driver\n"),
        (nut_config, "old NUT\n"),
        (upsmon, "old upsmon\n"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
        path.chmod(0o640)
    transaction = tmp_path / "ups-battery-monitor-install.test"
    transaction.mkdir()
    target_wants = tmp_path / "nut-driver.target.wants" / "nut-driver@cyberpower-virtual.service"
    monitor_wants = (
        tmp_path / "ups-battery-monitor.service.wants" / "nut-driver@cyberpower-virtual.service"
    )
    target_wants.parent.mkdir()
    monitor_wants.parent.mkdir()
    target_wants.symlink_to("/usr/lib/systemd/system/nut-driver@.service")
    monitor_wants.symlink_to("../nut-driver@cyberpower-virtual.service")
    command = f"""
set -euo pipefail
DRY_RUN=yes
TRANSACTION_ROOT={shlex.quote(str(transaction))}
SERVICE_DST={shlex.quote(str(service))}
VIRTUAL_DRIVER_DST={shlex.quote(str(virtual_driver))}
NUT_CONFIG={shlex.quote(str(nut_config))}
UPSMON_CONF={shlex.quote(str(upsmon))}
TARGET_WANTS_LINK={shlex.quote(str(target_wants))}
MONITOR_WANTS_LINK={shlex.quote(str(monitor_wants))}
MONITOR_WANTS_DIR={shlex.quote(str(monitor_wants.parent))}
MONITOR_WANTS_DIR_CREATED=no
log_error() {{ echo "$*" >&2; }}
log_ok() {{ echo "$*"; }}
{_transaction_helpers()}
backup_transaction_file "$SERVICE_DST" service
backup_transaction_file "$VIRTUAL_DRIVER_DST" virtual-driver
backup_transaction_file "$NUT_CONFIG" nut-config
backup_transaction_file "$UPSMON_CONF" upsmon
backup_transaction_link "$TARGET_WANTS_LINK" target-wants
backup_transaction_link "$MONITOR_WANTS_LINK" monitor-wants
printf 'new service\n' > "$SERVICE_DST"
printf 'new exact driver\n' > "$VIRTUAL_DRIVER_DST"
printf 'new NUT\n' > "$NUT_CONFIG"
printf 'new upsmon\n' > "$UPSMON_CONF"
rm -- "$TARGET_WANTS_LINK" "$MONITOR_WANTS_LINK"
rollback_transaction
cmp -- "$TRANSACTION_ROOT/service" "$SERVICE_DST"
cmp -- "$TRANSACTION_ROOT/virtual-driver" "$VIRTUAL_DRIVER_DST"
cmp -- "$TRANSACTION_ROOT/nut-config" "$NUT_CONFIG"
cmp -- "$TRANSACTION_ROOT/upsmon" "$UPSMON_CONF"
test -L "$TARGET_WANTS_LINK"
test "$(readlink -- "$TARGET_WANTS_LINK")" = /usr/lib/systemd/system/nut-driver@.service
test -L "$MONITOR_WANTS_LINK"
test "$(readlink -- "$MONITOR_WANTS_LINK")" = ../nut-driver@cyberpower-virtual.service
test "$(stat -c %a "$SERVICE_DST")" = 640
"""
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr


def _runtime_state_test_command(tmp_path: Path, *, fail_unit: str = "") -> str:
    event_log = tmp_path / "runtime-events.log"
    upsmon = tmp_path / "saved-upsmon.conf"
    upsmon.write_text("MONITOR cyberpower@localhost 1 x y primary\n")
    return f"""
set -euo pipefail
DRY_RUN=no
UPS_VIRTUAL_NAME=cyberpower-virtual
UPSMON_CONF={shlex.quote(str(upsmon))}
EVENT_LOG={shlex.quote(str(event_log))}
FAIL_UNIT={shlex.quote(fail_unit)}
ACTIVE_NUT_SERVER=yes
ACTIVE_NUT_MONITOR=yes
ACTIVE_MONITOR=yes
ACTIVE_DRIVER=yes
ENABLED_STATE=enabled
log_error() {{ echo "$*" >&2; }}
timeout() {{ shift; "$@"; }}
upsc() {{ echo OL; }}
systemctl() {{
    case "$1" in
        is-active)
            case "$3" in
                nut-server) [[ "$ACTIVE_NUT_SERVER" == yes ]] ;;
                nut-monitor) [[ "$ACTIVE_NUT_MONITOR" == yes ]] ;;
                ups-battery-monitor) [[ "$ACTIVE_MONITOR" == yes ]] ;;
                nut-driver@cyberpower-virtual) [[ "$ACTIVE_DRIVER" == yes ]] ;;
                *) return 1 ;;
            esac
            ;;
        is-enabled)
            printf '%s\\n' "$ENABLED_STATE"
            ;;
        restart)
            printf 'restart %s\\n' "$2" >> "$EVENT_LOG"
            [[ -z "$FAIL_UNIT" || "$2" != "$FAIL_UNIT" ]]
            ;;
        enable|disable)
            printf '%s\\n' "$1" >> "$EVENT_LOG"
            ;;
        stop|daemon-reload)
            printf '%s\\n' "$1" >> "$EVENT_LOG"
            ;;
        *) return 1 ;;
    esac
}}
{_transaction_helpers()}
snapshot_runtime_state
"""


def test_install_snapshots_and_restores_only_previously_active_units(tmp_path):
    command = (
        _runtime_state_test_command(tmp_path)
        + """
test "$NUT_SERVER_ACTIVE_BEFORE" = yes
test "$NUT_MONITOR_ACTIVE_BEFORE" = yes
test "$MONITOR_ACTIVE_BEFORE" = yes
test "$NUT_DRIVER_ACTIVE_BEFORE" = yes
test "$MONITOR_ENABLED_BEFORE" = enabled
restore_enabled_state
restore_active_state
grep -Fx 'restart nut-server' "$EVENT_LOG"
grep -Fx 'restart ups-battery-monitor' "$EVENT_LOG"
grep -Fx 'restart nut-driver@cyberpower-virtual' "$EVENT_LOG"
grep -Fx 'restart nut-monitor' "$EVENT_LOG"
"""
    )
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr


def test_rollback_does_not_start_old_monitor_after_state_migration(tmp_path):
    command = (
        _runtime_state_test_command(tmp_path)
        + """
STATE_INCOMPATIBLE=yes
if restore_active_state; then exit 1; fi
grep -Fx 'restart nut-server' "$EVENT_LOG"
grep -Fx 'restart nut-monitor' "$EVENT_LOG"
! grep -Fx 'restart ups-battery-monitor' "$EVENT_LOG"
"""
    )
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "incompatible monitor will not restart" in result.stderr


def test_install_rollback_leaves_previously_inactive_units_inactive(tmp_path):
    command = (
        _runtime_state_test_command(tmp_path)
        + """
ACTIVE_NUT_SERVER=no
ACTIVE_NUT_MONITOR=no
ACTIVE_MONITOR=no
ACTIVE_DRIVER=no
ENABLED_STATE=disabled
snapshot_runtime_state
test "$MONITOR_ENABLED_BEFORE" = disabled
restore_enabled_state
restore_active_state
grep -Fx disable "$EVENT_LOG"
! grep -q '^restart ' "$EVENT_LOG"
"""
    )
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr


def test_install_rollback_removes_partial_enable_from_fresh_install(tmp_path):
    command = (
        _runtime_state_test_command(tmp_path)
        + """
ENABLED_STATE=not-found
snapshot_runtime_state
test "$MONITOR_ENABLED_BEFORE" = not-found
restore_enabled_state
grep -Fx disable "$EVENT_LOG"
"""
    )
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr


def test_install_rollback_restores_runtime_only_enablement(tmp_path):
    command = (
        _runtime_state_test_command(tmp_path)
        + """
ENABLED_STATE=enabled-runtime
snapshot_runtime_state
restore_enabled_state
test "$(sed -n '1p' "$EVENT_LOG")" = disable
test "$(sed -n '2p' "$EVENT_LOG")" = enable
"""
    )
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr


def test_install_rollback_surfaces_partial_runtime_restore_failure(tmp_path):
    command = (
        _runtime_state_test_command(tmp_path, fail_unit="nut-driver@cyberpower-virtual")
        + f"""
TRANSACTION_ROOT={shlex.quote(str(tmp_path / "rollback"))}
SERVICE_DST="$TRANSACTION_ROOT/service.target"
VIRTUAL_DRIVER_DST="$TRANSACTION_ROOT/virtual-driver.target"
NUT_CONFIG="$TRANSACTION_ROOT/ups.target"
UPSMON_CONF="$TRANSACTION_ROOT/upsmon.target"
TARGET_WANTS_LINK="$TRANSACTION_ROOT/target-wants.link"
MONITOR_WANTS_LINK="$TRANSACTION_ROOT/monitor-wants.link"
MONITOR_WANTS_DIR="$TRANSACTION_ROOT/monitor-wants.d"
MONITOR_WANTS_DIR_CREATED=no
mkdir --parents -- "$TRANSACTION_ROOT" "$MONITOR_WANTS_DIR"
printf 'old\\n' > "$SERVICE_DST"
printf 'old\\n' > "$VIRTUAL_DRIVER_DST"
printf 'old\\n' > "$NUT_CONFIG"
printf 'old\\n' > "$UPSMON_CONF"
backup_transaction_file "$SERVICE_DST" service
backup_transaction_file "$VIRTUAL_DRIVER_DST" virtual-driver
backup_transaction_file "$NUT_CONFIG" nut-config
backup_transaction_file "$UPSMON_CONF" upsmon
backup_transaction_link "$TARGET_WANTS_LINK" target-wants
backup_transaction_link "$MONITOR_WANTS_LINK" monitor-wants
if rollback_transaction; then
    echo 'expected rollback failure' >&2
    exit 1
fi
"""
    )
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr
    assert "previously active virtual NUT driver" in result.stderr
    assert "Rollback was incomplete" in result.stderr


def test_install_defers_enable_until_runtime_verification():
    source = INSTALL.read_text()

    verification = source.index("# Check daemon is running")
    enablement = source.rindex("run_cmd systemctl enable ups-battery-monitor")

    assert enablement > verification


def test_install_rejects_unknown_status_after_switch(tmp_path):
    source = INSTALL.read_text()
    section = source[
        source.index("# Start and prove the new provider") : source.index(
            "\n# Optional user-owned integration"
        )
    ]
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "ups-virtual.dev").write_text("fixture")
    upsmon = tmp_path / "upsmon.conf"
    upsmon.write_text("MONITOR cyberpower@localhost 1 x y primary\n")
    calls = tmp_path / "calls"
    command = f"""
set -euo pipefail
DRY_RUN=no
UPS_VIRTUAL_NAME=cyberpower-virtual
UPSMON_CONF={shlex.quote(str(upsmon))}
RUNTIME_DIR={shlex.quote(str(runtime))}
TRANSACTION_ROOT={shlex.quote(str(tmp_path))}
CALLS={shlex.quote(str(calls))}
TRANSACTION_ACTIVE=yes
{_transaction_helpers()}
log_info() {{ :; }}
log_ok() {{ :; }}
log_error() {{ echo "$*" >&2; }}
bounded_restart() {{ :; }}
run_cmd() {{ "$@"; }}
systemctl() {{ if [[ "$1" == enable ]]; then echo enabled >> "$CALLS"; fi; }}
journalctl() {{ :; }}
timeout() {{ if [[ -e "$CALLS" ]]; then echo UNKNOWN; else touch "$CALLS"; echo OL; fi; }}
{section}
"""
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "MONITOR cyberpower-virtual@localhost" in upsmon.read_text()
    assert "usable power status" in result.stderr
    assert "enabled" not in calls.read_text()


def test_failed_restore_copy_does_not_replace_target(tmp_path):
    target = tmp_path / "target"
    target.write_text("current\n")
    (tmp_path / "backup").write_text("original\n")
    command = f"""
TRANSACTION_ROOT={shlex.quote(str(tmp_path))}
log_error() {{ echo "$*" >&2; }}
cp() {{ return 1; }}
{_transaction_helpers()}
restore_transaction_file {shlex.quote(str(target))} backup
"""
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert target.read_text() == "current\n"
    assert (tmp_path / "backup").read_text() == "original\n"


def test_config_switch_ignores_comments_and_unrelated_sections(tmp_path):
    source = INSTALL.read_text()
    start = source.index('if awk -v port="${RUNTIME_DIR}/ups-virtual.dev"')
    end = source.index("# === SERVICE ENABLEMENT AND STARTUP ===", start)
    nut = tmp_path / "ups.conf"
    upsmon = tmp_path / "upsmon.conf"
    nut.write_text("# [cyberpower-virtual]\n[other]\nport = /run/test/ups-virtual.dev\n")
    upsmon.write_text(
        "# MONITOR cyberpower-virtual@localhost 1 x y primary\nMONITOR cyberpower@localhost 1 x y primary\n"
    )
    command = f"""
set -euo pipefail
DRY_RUN=no
RUNTIME_DIR=/run/test
UPS_VIRTUAL_NAME=cyberpower-virtual
NUT_CONFIG={shlex.quote(str(nut))}
UPSMON_CONF={shlex.quote(str(upsmon))}
TRANSACTION_ROOT={shlex.quote(str(tmp_path))}
DUMMY_UPS_CONFIG={shlex.quote(str(INSTALL.parents[1] / "config/dummy-ups.conf"))}
log_info() {{ :; }}
log_ok() {{ :; }}
log_error() {{ echo "$*" >&2; }}
run_cmd() {{ :; }}
bounded_restart() {{ :; }}
systemctl() {{ return 1; }}
sleep() {{ :; }}
route_readable() {{ :; }}
{source[start:end]}
"""
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "[cyberpower-virtual]" in nut.read_text().splitlines()
    assert "MONITOR cyberpower-virtual@localhost 1 x y primary" in upsmon.read_text().splitlines()


@pytest.mark.parametrize(
    ("route", "active", "preflight_ok", "final_ok"),
    [
        ("MONITOR cyberpower-virtual@localhost 1 x y primary\n", False, False, False),
        ("MONITOR cyberpower-virtual@localhost 1 x y primary\n", True, True, True),
        ("MONITOR cyberpower@localhost 1 x y primary\n", True, True, False),
        (
            "MONITOR cyberpower@localhost 1 x y primary\nMONITOR cyberpower-virtual@localhost 1 x y primary\n",
            True,
            False,
            False,
        ),
        ("# MONITOR cyberpower-virtual@localhost 1 x y primary\n", True, False, False),
        ("MONITOR cyberpower-virtual@localhost 1 x y primary\n" * 2, True, False, False),
    ],
)
def test_consumer_activity_and_route_checked_before_and_after_install(
    tmp_path, route, active, preflight_ok, final_ok
):
    source = INSTALL.read_text()
    config = tmp_path / "upsmon.conf"
    config.write_text(route)
    sections = (
        ("# Refuse an inactive consumer", "# === STAGED UNIT", preflight_ok),
        ("# Verify the consumer still runs", "# Enable only after", final_ok),
    )
    for start_marker, end_marker, expected in sections:
        section = source[source.index(start_marker) : source.index(end_marker)]
        command = f"""
UPSMON_CONF={shlex.quote(str(config))}
log_error() {{ echo "$*" >&2; }}
systemctl() {{ return {0 if active else 1}; }}
{section}
"""
        result = subprocess.run(
            ["bash", "-c", command], capture_output=True, text=True, check=False
        )
        assert (result.returncode == 0) == expected, result.stderr
    assert config.read_text() == route


def test_timed_out_start_requests_stop_before_rollback(tmp_path):
    events = tmp_path / "events"
    command = f"""
log_error() {{ :; }}
timeout() {{
    shift
    if [[ "$2" == restart ]]; then return 124; fi
    "$@"
}}
systemctl() {{ printf '%s\\n' "$*" >> {shlex.quote(str(events))}; }}
{_transaction_helpers()}
if bounded_restart ups-battery-monitor; then exit 1; fi
"""
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert events.read_text().splitlines() == ["stop --no-block ups-battery-monitor"]


def test_failed_rollback_keeps_backup(tmp_path):
    transaction = tmp_path / "ups-battery-monitor-install.test"
    transaction.mkdir()
    backup = transaction / "service"
    backup.write_text("original\n")
    command = f"""
TRANSACTION_ROOT={shlex.quote(str(transaction))}
TRANSACTION_ACTIVE=yes
log_error() {{ echo "$*" >&2; }}
{_transaction_helpers()}
rollback_transaction() {{ return 1; }}
trap finish_transaction EXIT
exit 1
"""
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert backup.read_text() == "original\n"
    assert str(transaction) in result.stderr


@pytest.mark.parametrize(("signal", "status"), [("HUP", 129), ("INT", 130), ("TERM", 143)])
@pytest.mark.parametrize("rollback_fails", [False, True])
def test_signal_runs_rollback_and_preserves_failed_backup(tmp_path, signal, status, rollback_fails):
    transaction = tmp_path / "ups-battery-monitor-install.test"
    transaction.mkdir()
    (transaction / "backup").write_text("original")
    events = tmp_path / "events"
    source = INSTALL.read_text()
    traps = source[
        source.index("trap finish_transaction EXIT") : source.index("\n# === PRIVATE BATTERY STATE")
    ]
    command = f"""
TRANSACTION_ROOT={shlex.quote(str(transaction))}
TMPDIR={shlex.quote(str(tmp_path))}
TRANSACTION_ACTIVE=yes
log_error() {{ echo "$*" >&2; }}
{_transaction_helpers()}
rollback_transaction() {{ echo rollback > {shlex.quote(str(events))}; return {int(rollback_fails)}; }}
{traps}
kill -s {signal} $$
"""
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert result.returncode == status
    assert events.read_text().strip() == "rollback"
    assert transaction.exists() == rollback_fails


def test_incompatible_virtual_route_is_not_restarted(tmp_path):
    command = (
        _runtime_state_test_command(tmp_path)
        + """
printf 'MONITOR cyberpower-virtual@localhost 1 x y primary\\n' > "$UPSMON_CONF"
STATE_INCOMPATIBLE=yes
upsc() { return 1; }
if restore_active_state; then exit 1; fi
! grep -Fx 'restart ups-battery-monitor' "$EVENT_LOG"
! grep -Fx 'restart nut-monitor' "$EVENT_LOG"
"""
    )
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "cannot verify the saved consumer route" in result.stderr


def test_signal_rolls_back_real_files_and_physical_route_despite_second_signal(tmp_path):
    transaction = tmp_path / "ups-battery-monitor-install.test"
    transaction.mkdir()
    targets = [tmp_path / name for name in ("service", "driver", "nut", "upsmon")]
    for target in targets:
        target.write_text("old\n")
    targets[3].write_text("MONITOR cyberpower@localhost 1 x y primary\n")
    source = INSTALL.read_text()
    traps = source[
        source.index("trap finish_transaction EXIT") : source.index("\n# === PRIVATE BATTERY STATE")
    ]
    command = (
        _runtime_state_test_command(tmp_path)
        + f"""
TMPDIR={shlex.quote(str(tmp_path))}
TRANSACTION_ROOT={shlex.quote(str(transaction))}
SERVICE_DST={shlex.quote(str(targets[0]))}
VIRTUAL_DRIVER_DST={shlex.quote(str(targets[1]))}
NUT_CONFIG={shlex.quote(str(targets[2]))}
UPSMON_CONF={shlex.quote(str(targets[3]))}
TARGET_WANTS_LINK={shlex.quote(str(tmp_path / "target.link"))}
MONITOR_WANTS_LINK={shlex.quote(str(tmp_path / "monitor.link"))}
MONITOR_WANTS_DIR={shlex.quote(str(tmp_path / "wants"))}
MONITOR_WANTS_DIR_CREATED=no
backup_transaction_file "$SERVICE_DST" service
backup_transaction_file "$VIRTUAL_DRIVER_DST" virtual-driver
backup_transaction_file "$NUT_CONFIG" nut-config
backup_transaction_file "$UPSMON_CONF" upsmon
backup_transaction_link "$TARGET_WANTS_LINK" target-wants
backup_transaction_link "$MONITOR_WANTS_LINK" monitor-wants
printf 'MONITOR cyberpower-virtual@localhost 1 x y primary\\n' > "$UPSMON_CONF"
STATE_INCOMPATIBLE=yes
TRANSACTION_ACTIVE=yes
timeout() {{ shift; if [[ "$1" == systemctl && "$2" == stop ]]; then kill -s TERM $$; fi; "$@"; }}
{traps}
kill -s TERM $$
"""
    )
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert result.returncode == 143, result.stderr
    assert targets[3].read_text() == "MONITOR cyberpower@localhost 1 x y primary\n"
    events = (tmp_path / "runtime-events.log").read_text()
    assert "restart nut-monitor" in events, result.stderr
    assert "restart ups-battery-monitor" not in events
    assert transaction.exists()  # Incompatible private state requires manual recovery.


@pytest.mark.parametrize(
    ("status", "valid"), [("OL CHRG", True), ("OB LB", True), ("", False), ("UNKNOWN", False)]
)
def test_route_requires_actual_power_status(status, valid):
    command = f"""
timeout() {{ printf '%s\\n' {shlex.quote(status)}; }}
{_transaction_helpers()}
route_readable cyberpower@localhost
"""
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert (result.returncode == 0) is valid


def test_motd_owner_install_rejects_symlink(tmp_path):
    source = INSTALL.read_text()
    start = source.index("\n        set -euo pipefail\n", source.index("<<'MOTD'"))
    end = source.index("\nMOTD\n", start)
    script = source[start:end]
    motd_dir = tmp_path / "scripts" / "motd"
    motd_dir.mkdir(parents=True)
    template = tmp_path / "template"
    template.write_text("address=@UPS_NUT_ADDRESS@\n")
    args = ["bash", "-s", "--", str(tmp_path), str(template), "virtual@localhost"]
    result = subprocess.run(args, input=script, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    destination = motd_dir / "51-ups-health.sh"
    assert destination.read_text() == "address=virtual@localhost\n"
    destination.unlink()
    destination.symlink_to(template)
    result = subprocess.run(args, input=script, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert template.read_text() == "address=@UPS_NUT_ADDRESS@\n"


def test_second_installer_cannot_take_active_lock(tmp_path):
    source = INSTALL.read_text()
    start = source.index("exec 9>/run/ups-battery-monitor-install.lock")
    end = source.index('\nTRANSACTION_ROOT="$(mktemp', start)
    lock = tmp_path / "installer.lock"
    fragment = source[start:end].replace("/run/ups-battery-monitor-install.lock", str(lock))
    command = f"""
log_error() {{ echo "$*" >&2; }}
exec 8>{shlex.quote(str(lock))}
flock --nonblock 8
{fragment}
"""
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "Another installer is running" in result.stderr
