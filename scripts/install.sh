#!/usr/bin/env bash
# UPS Battery Monitor Installation Script
# Installs systemd service and configures NUT dummy-ups for virtual UPS proxy
# Requires: root, Python 3, systemd, NUT daemon

set -euo pipefail

# === HELP MESSAGE (before root check) ===
if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
    cat <<EOF
UPS Battery Monitor Installation Script

Usage: sudo bash install.sh [OPTIONS]

Options:
    --help        Show this help message
    --dry-run     Show what would be done without making changes

This script:
1. Validates prerequisites (Python 3, systemd, NUT)
2. Installs systemd service unit
3. Configures NUT dummy-ups (idempotent)
4. Switches upsmon to virtual UPS (idempotent)
5. Enables and starts the service
6. Verifies virtual UPS is readable by NUT

Must run as root (with sudo).
EOF
    exit 0
fi

# === ROOT CHECK ===
if [[ $EUID -ne 0 ]]; then
    echo "Error: This script must run as root (sudo)" >&2
    echo "Usage: sudo bash /path/to/install.sh" >&2
    exit 1
fi

DRY_RUN="no"
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN="yes"

# === UTILITY FUNCTIONS ===

log_info() {
    echo "[INFO] $*"
}

log_error() {
    echo "[ERROR] $*" >&2
}

log_ok() {
    echo "[✓] $*"
}

run_cmd() {
    if [[ "$DRY_RUN" == "yes" ]]; then
        echo "[DRY-RUN] Would run: $*"
    else
        "$@"
    fi
}

bounded_restart() {
    local unit="$1"
    if timeout 30s systemctl restart "$unit"; then
        return 0
    fi
    # Replace a still-pending start job before rollback restores the old unit.
    timeout 5s systemctl stop --no-block "$unit" || log_error "Could not cancel pending start of $unit"
    return 1
}

route_readable() {
    local status
    status=$(timeout 10s upsc "$1" ups.status 2>/dev/null) || return 1
    [[ " $status " == *" OL "* || " $status " == *" OB "* ]]
}

# === PREREQUISITE VALIDATION ===

log_info "Validating prerequisites..."

# Check Python 3
if ! command -v python3 &>/dev/null; then
    log_error "Python 3 not found. Install with: apt install python3"
    exit 1
fi
if ! python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 13))'; then
    log_error "Python 3.13 or newer is required"
    exit 1
fi
log_ok "Python 3 found: $(python3 --version)"

# Check systemd
if ! command -v systemctl &>/dev/null; then
    log_error "systemd not found"
    exit 1
fi
log_ok "systemd found"

# Check NUT daemon is running
if [[ ! -d /run/nut ]]; then
    log_error "NUT daemon not running (/run/nut/ missing)"
    echo "  Start with: sudo systemctl start nut-server" >&2
    exit 1
fi
log_ok "NUT daemon running"

# Check systemd-python (optional, informational)
if python3 -c "import systemd.journal" 2>/dev/null; then
    log_ok "systemd-python installed (journald logging enabled)"
else
    log_info "Note: systemd-python not installed (will fallback to stderr logging)"
    log_info "  To enable journald: apt install python3-systemd"
fi

log_ok "All prerequisites met"

# === SCRIPT DIRECTORY DETECTION ===

# Find the repository root (parent of scripts/ directory)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"
INSTALL_HOME=$(getent passwd "$RUN_USER" | cut -d: -f6)
UPS_NAME="cyberpower"
UPS_VIRTUAL_NAME="${UPS_NAME}-virtual"
RUNTIME_DIR="/run/ups-battery-monitor"
SERVICE_SRC="$REPO_ROOT/systemd/ups-battery-monitor.service"
SERVICE_DST="/etc/systemd/system/ups-battery-monitor.service"
VIRTUAL_DRIVER_SRC="$REPO_ROOT/systemd/nut-driver@${UPS_VIRTUAL_NAME}.service"
VIRTUAL_DRIVER_DST="/etc/systemd/system/nut-driver@${UPS_VIRTUAL_NAME}.service"
TARGET_WANTS_LINK="/etc/systemd/system/nut-driver.target.wants/nut-driver@${UPS_VIRTUAL_NAME}.service"
MONITOR_WANTS_DIR="/etc/systemd/system/ups-battery-monitor.service.wants"
MONITOR_WANTS_LINK="$MONITOR_WANTS_DIR/nut-driver@${UPS_VIRTUAL_NAME}.service"
DUMMY_UPS_CONFIG="$REPO_ROOT/config/dummy-ups.conf"
NUT_CONFIG="/etc/nut/ups.conf"
UPSMON_CONF="/etc/nut/upsmon.conf"

if [[ -f /usr/lib/systemd/system/nut-driver@.service ]]; then
    NUT_DRIVER_TEMPLATE="/usr/lib/systemd/system/nut-driver@.service"
elif [[ -f /lib/systemd/system/nut-driver@.service ]]; then
    NUT_DRIVER_TEMPLATE="/lib/systemd/system/nut-driver@.service"
else
    NUT_DRIVER_TEMPLATE=""
fi

if [[ -f /usr/lib/systemd/system/nut-driver.target ]]; then
    NUT_DRIVER_TARGET_UNIT="/usr/lib/systemd/system/nut-driver.target"
elif [[ -f /lib/systemd/system/nut-driver.target ]]; then
    NUT_DRIVER_TARGET_UNIT="/lib/systemd/system/nut-driver.target"
else
    NUT_DRIVER_TARGET_UNIT=""
fi

if [[ -f /usr/lib/systemd/system/nut-server.service ]]; then
    NUT_SERVER_UNIT="/usr/lib/systemd/system/nut-server.service"
elif [[ -f /lib/systemd/system/nut-server.service ]]; then
    NUT_SERVER_UNIT="/lib/systemd/system/nut-server.service"
else
    NUT_SERVER_UNIT=""
fi

TRANSACTION_ROOT=""
TRANSACTION_ACTIVE="no"
MONITOR_WANTS_DIR_CREATED="no"
NUT_SERVER_ACTIVE_BEFORE="no"
NUT_MONITOR_ACTIVE_BEFORE="no"
MONITOR_ACTIVE_BEFORE="no"
NUT_DRIVER_ACTIVE_BEFORE="no"
MONITOR_ENABLED_BEFORE="unchanged"
STATE_INCOMPATIBLE="no"

if [[ -z "$INSTALL_HOME" || "$INSTALL_HOME" == "/" ]]; then
    log_error "Could not resolve a safe home directory for $RUN_USER"
    exit 1
fi

log_info "Repository root: $REPO_ROOT"
log_info "Service will run as user: $RUN_USER"

if [[ ! -f "$REPO_ROOT/systemd/ups-battery-monitor.service" ]]; then
    log_error "Service file not found at $REPO_ROOT/systemd/ups-battery-monitor.service"
    exit 1
fi

if [[ ! -f "$REPO_ROOT/config/dummy-ups.conf" ]]; then
    log_error "NUT config not found at $REPO_ROOT/config/dummy-ups.conf"
    exit 1
fi

if [[ ! -x "$(command -v systemd-analyze 2>/dev/null || true)" ]]; then
    log_error "systemd-analyze not found"
    exit 1
fi

if [[ -z "$NUT_DRIVER_TEMPLATE" ]]; then
    log_error "NUT driver template unit not found"
    exit 1
fi

if [[ -z "$NUT_DRIVER_TARGET_UNIT" || -z "$NUT_SERVER_UNIT" ]]; then
    log_error "NUT target/server unit files not found"
    exit 1
fi

if [[ ! -f "$VIRTUAL_DRIVER_SRC" ]]; then
    log_error "Virtual driver unit not found at $VIRTUAL_DRIVER_SRC"
    exit 1
fi

# Refuse an inactive consumer or ambiguous route before changing any files or services.
if ! systemctl is-active --quiet nut-monitor; then
    log_error "nut-monitor is not active; restore it before installing"
    exit 1
fi
if ! awk '$1 == "MONITOR" && ($2 == "cyberpower@localhost" || $2 == "cyberpower-virtual@localhost") { count++ } END { exit count != 1 }' "$UPSMON_CONF"; then
    log_error "Expected exactly one active cyberpower MONITOR entry in $UPSMON_CONF"
    exit 1
fi

# === STAGED UNIT AND CONFIG TRANSACTION ===

assert_restore_target_safe() {
    local target="$1"
    if [[ -L "$target" ]]; then
        log_error "Refusing symlink target in installation transaction: $target"
        return 1
    fi
    if [[ -e "$target" && ! -f "$target" ]]; then
        log_error "Installation target is not a regular file: $target"
        return 1
    fi
}

backup_transaction_file() {
    local target="$1"
    local name="$2"
    assert_restore_target_safe "$target"
    if [[ -f "$target" ]]; then
        cp -a -- "$target" "$TRANSACTION_ROOT/$name"
    else
        : > "$TRANSACTION_ROOT/$name.absent"
    fi
}

# shellcheck disable=SC2317 # Called from the installation transaction and tests.
backup_transaction_link() {
    local target="$1"
    local name="$2"
    local link_target

    if [[ -L "$target" ]]; then
        link_target="$(readlink -- "$target")"
        if [[ -z "$link_target" ]]; then
            log_error "Could not read transaction symlink: $target"
            return 1
        fi
        printf '%s\n' "$link_target" > "$TRANSACTION_ROOT/$name.link"
    elif [[ -e "$target" ]]; then
        log_error "Expected a symlink or absent path, found another file: $target"
        return 1
    else
        : > "$TRANSACTION_ROOT/$name.absent"
    fi
}

# shellcheck disable=SC2317 # Called from the installation transaction and rollback.
remove_owned_link() {
    local target="$1"
    if [[ -L "$target" ]]; then
        rm -- "$target"
    elif [[ -e "$target" ]]; then
        log_error "Refusing to replace non-symlink path: $target"
        return 1
    fi
}

# shellcheck disable=SC2317 # Called from the EXIT trap through rollback_transaction.
restore_transaction_link() {
    local target="$1"
    local name="$2"
    local backup="$TRANSACTION_ROOT/$name.link"
    local absent="$TRANSACTION_ROOT/$name.absent"
    local link_target

    if [[ -f "$backup" ]]; then
        link_target="$(<"$backup")"
        if [[ -z "$link_target" ]]; then
            log_error "Empty transaction symlink backup for $target"
            return 1
        fi
        remove_owned_link "$target"
        mkdir --parents -- "$(dirname -- "$target")"
        ln -s -- "$link_target" "$target"
    elif [[ -f "$absent" ]]; then
        remove_owned_link "$target"
    else
        log_error "Missing transaction symlink backup for $target"
        return 1
    fi
}

render_staged_units() {
    local stage_root="$TRANSACTION_ROOT/staged"
    local stage_service="$stage_root/ups-battery-monitor.service"
    local stage_driver="$stage_root/nut-driver@${UPS_VIRTUAL_NAME}.service"
    local stage_target="$stage_root/nut-driver.target"
    local stage_server="$stage_root/nut-server.service"
    local stage_physical="$stage_root/nut-driver@.service"
    local stage_target_wants="$stage_root/nut-driver.target.wants"

    mkdir --parents -- "$stage_target_wants"
    sed -e "s|@RUN_USER@|$RUN_USER|g" \
        -e "s|@INSTALL_DIR@|$REPO_ROOT|g" \
        -e "s|@INSTALL_HOME@|$INSTALL_HOME|g" \
        "$SERVICE_SRC" > "$stage_service"
    cp -- "$VIRTUAL_DRIVER_SRC" "$stage_driver"
    cp -- "$NUT_DRIVER_TARGET_UNIT" "$stage_target"
    cp -- "$NUT_SERVER_UNIT" "$stage_server"
    cp -- "$NUT_DRIVER_TEMPLATE" "$stage_physical"
    ln -s -- "$stage_physical" "$stage_target_wants/nut-driver@cyberpower.service"
    chmod 600 -- "$stage_service" "$stage_driver" "$stage_target" \
        "$stage_server" "$stage_physical"

    if ! SYSTEMD_UNIT_PATH="$stage_root:/usr/lib/systemd/system:/lib/systemd/system" \
        systemd-analyze verify "$stage_service" "$stage_driver" "$stage_target" \
        "$stage_server" "$stage_physical"; then
        log_error "Rendered systemd units failed verification; no installation changes made"
        return 1
    fi
    STAGED_SERVICE="$stage_service"
    STAGED_DRIVER="$stage_driver"
    # The staged topology paths are consumed by tests and by the verify receipt.
    # shellcheck disable=SC2034
    STAGED_TARGET="$stage_target"
    # shellcheck disable=SC2034
    STAGED_SERVER="$stage_server"
}

snapshot_runtime_state() {
    if [[ "$DRY_RUN" == "yes" ]]; then
        return
    fi
    NUT_SERVER_ACTIVE_BEFORE="no"
    NUT_MONITOR_ACTIVE_BEFORE="no"
    MONITOR_ACTIVE_BEFORE="no"
    NUT_DRIVER_ACTIVE_BEFORE="no"
    if systemctl is-active --quiet nut-server 2>/dev/null; then
        NUT_SERVER_ACTIVE_BEFORE="yes"
    fi
    if systemctl is-active --quiet nut-monitor 2>/dev/null; then
        NUT_MONITOR_ACTIVE_BEFORE="yes"
    fi
    if systemctl is-active --quiet ups-battery-monitor 2>/dev/null; then
        MONITOR_ACTIVE_BEFORE="yes"
    fi
    if systemctl is-active --quiet "nut-driver@${UPS_VIRTUAL_NAME}" 2>/dev/null; then
        NUT_DRIVER_ACTIVE_BEFORE="yes"
    fi

    local enabled_state
    enabled_state="$(systemctl is-enabled ups-battery-monitor 2>/dev/null || true)"
    case "$enabled_state" in
        enabled|enabled-runtime|disabled|not-found)
            MONITOR_ENABLED_BEFORE="$enabled_state"
            ;;
        *)
            log_error "Could not snapshot ups-battery-monitor enabled state: $enabled_state"
            return 1
            ;;
    esac
}

# shellcheck disable=SC2317 # These helpers are reached indirectly by the EXIT trap.
restore_transaction_file() {
    local target="$1"
    local name="$2"
    local backup="$TRANSACTION_ROOT/$name"
    local absent="$TRANSACTION_ROOT/$name.absent"

    if [[ -f "$backup" ]]; then
        local restored
        restored="$(mktemp "$(dirname "$target")/.$(basename "$target").rollback.XXXXXX")" || return 1
        if ! cp -a -- "$backup" "$restored"; then
            rm -- "$restored" || log_error "Could not remove failed restore file: $restored"
            return 1
        fi
        if ! mv -- "$restored" "$target"; then
            rm -- "$restored" || log_error "Could not remove failed restore file: $restored"
            return 1
        fi
    elif [[ -f "$absent" ]]; then
        if [[ -e "$target" || -L "$target" ]]; then
            rm -f -- "$target"
        fi
    else
        log_error "Missing transaction backup for $target"
        return 1
    fi
}

# shellcheck disable=SC2317 # Called from the EXIT trap through rollback_transaction.
restore_enabled_state() {
    if [[ "${STATE_INCOMPATIBLE:-no}" == "yes" ]]; then
        systemctl disable ups-battery-monitor >/dev/null 2>&1 || return 1
        return 0
    fi
    case "$MONITOR_ENABLED_BEFORE" in
        enabled)
            systemctl enable ups-battery-monitor >/dev/null 2>&1
            ;;
        enabled-runtime)
            systemctl disable ups-battery-monitor >/dev/null 2>&1 &&
                systemctl enable --runtime ups-battery-monitor >/dev/null 2>&1
            ;;
        disabled|not-found)
            systemctl disable ups-battery-monitor >/dev/null 2>&1
            ;;
        unchanged)
            return 0
            ;;
        *)
            log_error "Unknown saved enabled state: $MONITOR_ENABLED_BEFORE"
            return 1
            ;;
    esac
}

# shellcheck disable=SC2317 # Called from the EXIT trap through rollback_transaction.
restore_active_state() {
    local restore_status=0
    local server_ready="yes"
    local monitor_ready="yes"

    local route
    route=$(awk '$1 == "MONITOR" && ($2 == "cyberpower@localhost" || $2 == "cyberpower-virtual@localhost") { route=$2; count++ } END { if (count == 1) print route; else exit 1 }' "$UPSMON_CONF") || route=""
    if [[ "${STATE_INCOMPATIBLE:-no}" == "yes" ]]; then
        log_error "Private state was migrated or converted; incompatible monitor will not restart"
        restore_status=1
        monitor_ready="no"
    fi
    if [[ "$NUT_SERVER_ACTIVE_BEFORE" == "yes" ]]; then
        if ! bounded_restart nut-server >/dev/null 2>&1; then
            log_error "Rollback could not restart previously active nut-server"
            restore_status=1
            server_ready="no"
        fi
    fi
    if [[ "$MONITOR_ACTIVE_BEFORE" == "yes" ]]; then
        if [[ "$server_ready" == "yes" && "$monitor_ready" == "yes" ]]; then
            if ! bounded_restart ups-battery-monitor >/dev/null 2>&1; then
                log_error "Rollback could not restart previously active ups-battery-monitor"
                restore_status=1
                monitor_ready="no"
            fi
        else
            log_error "Rollback skipped ups-battery-monitor because its prerequisites are unavailable or incompatible"
            restore_status=1
            monitor_ready="no"
        fi
    fi
    if [[ "$NUT_DRIVER_ACTIVE_BEFORE" == "yes" ]]; then
        if [[ "$monitor_ready" == "yes" ]]; then
            if ! bounded_restart "nut-driver@${UPS_VIRTUAL_NAME}" >/dev/null 2>&1; then
                log_error "Rollback could not restart previously active virtual NUT driver"
                restore_status=1
            fi
        else
            log_error "Rollback skipped the virtual NUT driver because monitor restore failed"
            restore_status=1
        fi
    fi
    if [[ "$NUT_MONITOR_ACTIVE_BEFORE" == "yes" ]]; then
        if [[ "$server_ready" == "yes" && -n "$route" && ( "$route" != "${UPS_VIRTUAL_NAME}@localhost" || "$monitor_ready" == "yes" ) ]] && route_readable "$route"; then
            if ! bounded_restart nut-monitor >/dev/null 2>&1 || ! systemctl is-active --quiet nut-monitor || ! route_readable "$route"; then
                log_error "Rollback could not restart previously active nut-monitor"
                restore_status=1
            fi
        else
            log_error "Rollback cannot verify the saved consumer route; nut-monitor was not restarted"
            restore_status=1
        fi
    fi
    return "$restore_status"
}

# shellcheck disable=SC2317 # Called from the EXIT trap through finish_transaction.
rollback_transaction() {
    local rollback_status=0
    log_error "Installation failed; restoring pre-install unit and NUT files"
    log_error "Private battery state changes are retained; inspect the state directory before retrying"
    set +e
    if [[ "$DRY_RUN" != "yes" ]]; then
        timeout 30s systemctl stop "nut-driver@${UPS_VIRTUAL_NAME}" ups-battery-monitor nut-monitor nut-server \
            >/dev/null 2>&1 || rollback_status=1
    fi
    restore_transaction_file "$SERVICE_DST" service || rollback_status=1
    restore_transaction_file "$VIRTUAL_DRIVER_DST" virtual-driver || rollback_status=1
    restore_transaction_file "$NUT_CONFIG" nut-config || rollback_status=1
    restore_transaction_file "$UPSMON_CONF" upsmon || rollback_status=1
    restore_transaction_link "$TARGET_WANTS_LINK" target-wants || rollback_status=1
    restore_transaction_link "$MONITOR_WANTS_LINK" monitor-wants || rollback_status=1
    if [[ "$MONITOR_WANTS_DIR_CREATED" == "yes" && -e "$MONITOR_WANTS_DIR" ]]; then
        rmdir -- "$MONITOR_WANTS_DIR" 2>/dev/null || rollback_status=1
    fi
    if [[ "$DRY_RUN" != "yes" ]]; then
        systemctl daemon-reload >/dev/null 2>&1 || rollback_status=1
        restore_enabled_state || rollback_status=1
        if [[ "$rollback_status" -eq 0 ]]; then
            restore_active_state || rollback_status=1
        else
            log_error "Rollback cannot safely restart services after a restore failure"
        fi
    fi
    set -e
    TRANSACTION_ACTIVE="no"
    if [[ "$rollback_status" -ne 0 ]]; then
        log_error "Rollback was incomplete; inspect the installation targets before retrying"
    else
        log_ok "Installation targets and saved consumer route restored"
    fi
    return "$rollback_status"
}

# shellcheck disable=SC2317 # Called from the EXIT trap through finish_transaction.
cleanup_transaction() {
    if [[ -z "$TRANSACTION_ROOT" || ! -d "$TRANSACTION_ROOT" || -L "$TRANSACTION_ROOT" ]]; then
        return
    fi
    case "$TRANSACTION_ROOT" in
        "${TMPDIR:-/tmp}"/ups-battery-monitor-install.*) ;;
        *) log_error "Refusing to clean an unexpected transaction path: $TRANSACTION_ROOT"; return ;;
    esac
    find -P "$TRANSACTION_ROOT" -depth -type f -delete
    find -P "$TRANSACTION_ROOT" -depth -type l -delete
    find -P "$TRANSACTION_ROOT" -depth -type d -empty -delete
}

# shellcheck disable=SC2317 # Registered as an EXIT trap below.
finish_transaction() {
    local status=$?
    trap '' HUP INT TERM
    if [[ "$status" -ne 0 && "$TRANSACTION_ACTIVE" == "yes" ]]; then
        if ! rollback_transaction; then
            log_error "Preserving transaction backup for manual recovery: $TRANSACTION_ROOT"
            exit "$status"
        fi
    fi
    cleanup_transaction
    exit "$status"
}

trap finish_transaction EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# === PRIVATE BATTERY STATE ===
# The daemon keeps its model and two JSONL files together under XDG state.
# Refuse symlinks and ambiguous migrations before mutation.

ensure_private_state() {
    # consts
    local -r state_parent="$INSTALL_HOME/.local/state"
    local -r state_dir="$state_parent/ups-battery-monitor"
    local -r legacy_dir="$INSTALL_HOME/.config/ups-battery-monitor"
    local -r legacy_events_dir="$legacy_dir/events"
    local -r model="$state_dir/model.json"
    local -r telemetry="$state_dir/telemetry.jsonl"
    local -r history="$state_dir/history.jsonl"
    local -r lock="$state_dir/monitor.lock"
    local -r legacy_model="$legacy_dir/model.json"
    local -r legacy_telemetry="$legacy_events_dir/telemetry.jsonl"
    local -r legacy_history="$legacy_events_dir/history.jsonl"
    local -r legacy_lock="$legacy_dir/monitor.lock"

    # vars
    local path model_normalized

    # code
    for path in \
        "$INSTALL_HOME" "$state_parent" "$state_dir" "$model" "$telemetry" "$history" "$lock" \
        "$legacy_dir" "$legacy_events_dir" "$legacy_model" "$legacy_telemetry" "$legacy_history" "$legacy_lock"; do
        if [[ -L "$path" ]]; then
            log_error "Refusing symlink in battery state path: $path"
            exit 1
        fi
    done

    if [[ -e "$state_parent" && ! -d "$state_parent" ]]; then
        log_error "Battery state parent is not a directory: $state_parent"
        exit 1
    fi
    if [[ -e "$state_dir" && ! -d "$state_dir" ]]; then
        log_error "Battery state path is not a directory: $state_dir"
        exit 1
    fi
    if [[ -e "$legacy_dir" && ! -d "$legacy_dir" ]]; then
        log_error "Legacy battery state path is not a directory: $legacy_dir"
        exit 1
    fi
    if [[ -e "$legacy_events_dir" && ! -d "$legacy_events_dir" ]]; then
        log_error "Legacy event path is not a directory: $legacy_events_dir"
        exit 1
    fi
    for path in "$model" "$telemetry" "$history" "$lock" "$legacy_model" "$legacy_telemetry" "$legacy_history" "$legacy_lock"; do
        if [[ -e "$path" && ! -f "$path" ]]; then
            log_error "Battery state is not a regular file: $path"
            exit 1
        fi
    done
    if [[ -d "$legacy_dir" ]]; then
        while IFS= read -r -d '' path; do
            case "$path" in
                "$legacy_model"|"$legacy_events_dir"|"$legacy_lock"|"$legacy_dir/discharge-events-v1.jsonl") ;;
                *) log_error "Unexpected legacy battery state prevents migration: $path"; exit 1 ;;
            esac
        done < <(find -P "$legacy_dir" -mindepth 1 -maxdepth 1 -print0)
    fi
    if [[ -d "$legacy_events_dir" ]]; then
        while IFS= read -r -d '' path; do
            case "$path" in
                "$legacy_telemetry"|"$legacy_history") ;;
                *) log_error "Unexpected legacy event state prevents migration: $path"; exit 1 ;;
            esac
        done < <(find -P "$legacy_events_dir" -mindepth 1 -maxdepth 1 -print0)
    fi
    for path in model.json telemetry.jsonl history.jsonl monitor.lock; do
        if [[ -e "$legacy_dir/$path" && -e "$state_dir/$path" ]]; then
            log_error "Both legacy and target battery state exist: $path"
            exit 1
        fi
    done
    if [[ -e "$legacy_telemetry" && -e "$telemetry" ]] || [[ -e "$legacy_history" && -e "$history" ]]; then
        log_error "Both legacy and target telemetry state exist"
        exit 1
    fi
    if [[ "$DRY_RUN" != "yes" ]]; then
        TRANSACTION_ACTIVE="yes"
    fi
    # Stop an existing writer before changing any shared private state. The
    # final service restart below starts it again after installation completes.
    if systemctl is-active --quiet ups-battery-monitor 2>/dev/null; then
        run_cmd timeout 30s systemctl stop ups-battery-monitor
        if [[ "$DRY_RUN" == "yes" ]]; then
            log_info "[DRY-RUN] Existing monitor service would be stopped before private state changes"
        else
            log_ok "Monitor service stopped before private state changes"
        fi
    else
        log_info "Monitor service is not active; no stop needed before private state changes"
    fi

    if [[ "$DRY_RUN" == "yes" ]]; then
        echo "[DRY-RUN] Would ensure private state directory: $state_dir (owner=$RUN_USER, mode=0700)"
        if [[ -d "$legacy_dir" ]]; then
            echo "[DRY-RUN] Would move legacy battery state into: $state_dir"
        fi
        if [[ ! -e "$model" ]]; then
            echo "[DRY-RUN] Would explicitly provision strict target model: $model (owner=$RUN_USER, mode=0600)"
        fi
        return
    fi

    mkdir --parents -- "$state_dir"
    chmod 700 -- "$state_dir"
    chown --no-dereference "$RUN_USER:$RUN_USER" "$state_dir"

    if [[ -e "$legacy_model" || -e "$legacy_telemetry" || -e "$legacy_history" || -e "$legacy_lock" ]]; then
        STATE_INCOMPATIBLE="yes"
    fi
    if [[ -e "$legacy_model" ]]; then
        mv -- "$legacy_model" "$model"
    fi
    if [[ -e "$legacy_telemetry" ]]; then
        mv -- "$legacy_telemetry" "$telemetry"
    fi
    if [[ -e "$legacy_history" ]]; then
        mv -- "$legacy_history" "$history"
    fi
    if [[ -e "$legacy_lock" ]]; then
        mv -- "$legacy_lock" "$lock"
    fi
    if [[ -d "$legacy_events_dir" ]]; then
        rmdir -- "$legacy_events_dir"
    fi
    if [[ -d "$legacy_dir" ]]; then
        rmdir --ignore-fail-on-non-empty -- "$legacy_dir"
    fi

    if [[ ! -e "$model" ]]; then
        PYTHONPATH="$REPO_ROOT" python3 -c '
import sys
from pathlib import Path

from src.adapters.model_owner import ModelOwner

ModelOwner(
    Path(sys.argv[1]),
    create_if_missing=True,
)
' "$model"
    else
        if PYTHONPATH="$REPO_ROOT" python3 -c '
import json
import sys
from pathlib import Path

state = json.loads(Path(sys.argv[1]).read_text())
physics = state.get("physics") if isinstance(state, dict) else None
changed = isinstance(state, dict) and (
    state.get("soh") is not None or state.get("lut") is not None
    or isinstance(physics, dict) and "peukert_exponent" in physics
)
raise SystemExit(not changed)
' "$model"; then
            STATE_INCOMPATIBLE="yes"
        fi
        model_normalized="$(PYTHONPATH="$REPO_ROOT" python3 -c '
import json
import sys
from pathlib import Path

from src.adapters import model_state_schema as schema
from src.adapters import model_state_persistence as files

path = Path(sys.argv[1])
state = json.loads(path.read_text())
changed = False
if isinstance(state, dict):
    changed = state.pop("soh", None) is not None
    changed = state.pop("lut", None) is not None or changed
    physics = state.get("physics")
    if isinstance(physics, dict) and "peukert_exponent" in physics:
        del physics["peukert_exponent"]
        changed = True
if changed:
    schema.validate_target_state(state, source=str(path))
    files.atomic_write_model(path, schema.canonical_json(state))
    print("yes")
else:
    print("no")
' "$model")"
        if [[ "$model_normalized" == "yes" ]]; then
            log_ok "Removed fixed battery assumptions from model state"
        fi
    fi
    chmod 600 -- "$model"
    chown --no-dereference "$RUN_USER:$RUN_USER" "$model"
    for path in "$telemetry" "$history" "$lock"; do
        if [[ -e "$path" ]]; then
            chmod 600 -- "$path"
            chown --no-dereference "$RUN_USER:$RUN_USER" "$path"
        fi
    done
    log_ok "Private battery state ready: $state_dir"
}

if [[ "$DRY_RUN" == "yes" ]]; then
    ensure_private_state
    log_info "[DRY-RUN] Would stage and install service units, NUT configuration, and start services"
    exit 0
fi

exec 9>/run/ups-battery-monitor-install.lock
if ! flock --nonblock 9; then
    log_error "Another installer is running"
    exit 1
fi

TRANSACTION_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/ups-battery-monitor-install.XXXXXX")"
chmod 700 -- "$TRANSACTION_ROOT"
backup_transaction_file "$SERVICE_DST" service
backup_transaction_file "$VIRTUAL_DRIVER_DST" virtual-driver
backup_transaction_file "$NUT_CONFIG" nut-config
backup_transaction_file "$UPSMON_CONF" upsmon
backup_transaction_link "$TARGET_WANTS_LINK" target-wants
backup_transaction_link "$MONITOR_WANTS_LINK" monitor-wants
if [[ -L "$MONITOR_WANTS_DIR" || ( -e "$MONITOR_WANTS_DIR" && ! -d "$MONITOR_WANTS_DIR" ) ]]; then
    log_error "Monitor wants parent is not a directory: $MONITOR_WANTS_DIR"
    exit 1
fi
if [[ ! -e "$MONITOR_WANTS_DIR" ]]; then
    MONITOR_WANTS_DIR_CREATED="yes"
fi
render_staged_units
snapshot_runtime_state

ensure_private_state

# === SERVICE FILE INSTALLATION ===

log_info "Installing systemd service file..."

if [[ "$DRY_RUN" == "yes" ]]; then
    echo "[DRY-RUN] Would install: $SERVICE_SRC -> $SERVICE_DST (User=$RUN_USER, Dir=$REPO_ROOT)"
    echo "[DRY-RUN] Would install: $VIRTUAL_DRIVER_SRC -> $VIRTUAL_DRIVER_DST"
    echo "[DRY-RUN] Would remove target membership: $TARGET_WANTS_LINK"
    echo "[DRY-RUN] Would enable virtual driver under: $MONITOR_WANTS_LINK"
else
    install --owner=root --group=root --mode=0644 -- "$STAGED_SERVICE" "$SERVICE_DST"
    log_ok "Service file installed to $SERVICE_DST (User=$RUN_USER, Dir=$REPO_ROOT)"
    install --owner=root --group=root --mode=0644 -- "$STAGED_DRIVER" "$VIRTUAL_DRIVER_DST"
    log_ok "Exact virtual NUT driver installed to $VIRTUAL_DRIVER_DST"
    remove_owned_link "$TARGET_WANTS_LINK"
fi

log_info "Reloading systemd daemon..."
run_cmd systemctl daemon-reload
log_ok "systemd daemon reloaded"

log_info "Enabling the exact virtual driver under the monitor service..."
if [[ "$DRY_RUN" != "yes" ]]; then
    remove_owned_link "$MONITOR_WANTS_LINK"
fi
run_cmd systemctl enable "nut-driver@${UPS_VIRTUAL_NAME}"
log_ok "Virtual NUT driver enabled via $MONITOR_WANTS_DIR"

# === NUT DUMMY-UPS CONFIG MERGE (IDEMPOTENT) ===

log_info "Configuring NUT dummy-ups..."

if awk -v port="${RUNTIME_DIR}/ups-virtual.dev" '
    /^[[:space:]]*#/ { next }
    /^[[:space:]]*\[/ { section = ($0 ~ /^[[:space:]]*\[cyberpower-virtual\][[:space:]]*(#.*)?$/); count += section; next }
    section {
        sub(/#.*/, ""); split($0, pair, "=");
        gsub(/^[[:space:]]+|[[:space:]]+$/, "", pair[1]);
        gsub(/^[[:space:]]+|[[:space:]]+$/, "", pair[2]);
        if (pair[1] == "driver") { drivers++; driver = pair[2] }
        if (pair[1] == "port") { ports++; configured_port = pair[2] }
    }
    END { exit !(count == 1 && drivers == 1 && ports == 1 && driver == "dummy-ups" && configured_port == port) }
' "$NUT_CONFIG" 2>/dev/null; then
    log_ok "Dummy-ups already configured correctly in $NUT_CONFIG (skipped)"
else
    if [[ "$DRY_RUN" == "yes" ]]; then
        echo "[DRY-RUN] Would replace the cyberpower-virtual block in $NUT_CONFIG"
    else
        NUT_CONFIG_CANDIDATE="$TRANSACTION_ROOT/ups.conf.candidate"
        if [[ -f "$NUT_CONFIG" ]]; then
            cp -a -- "$NUT_CONFIG" "$NUT_CONFIG_CANDIDATE"
        else
            : > "$NUT_CONFIG_CANDIDATE"
            chmod 600 -- "$NUT_CONFIG_CANDIDATE"
        fi
        awk '
            /^[[:space:]]*\[/ { skip = ($0 ~ /^[[:space:]]*\[cyberpower-virtual\][[:space:]]*(#.*)?$/) }
            !skip { print }
        ' "$NUT_CONFIG_CANDIDATE" > "$TRANSACTION_ROOT/ups.conf.filtered"
        cp -- "$TRANSACTION_ROOT/ups.conf.filtered" "$NUT_CONFIG_CANDIDATE"
        printf '\n' >> "$NUT_CONFIG_CANDIDATE"
        cat "$DUMMY_UPS_CONFIG" >> "$NUT_CONFIG_CANDIDATE"
        mv -- "$NUT_CONFIG_CANDIDATE" "$NUT_CONFIG"
        log_ok "Dummy-ups config written to $NUT_CONFIG"
    fi
fi

# === NUT SERVICE RESTART ===

log_info "Restarting NUT services..."

run_cmd bounded_restart nut-server
log_ok "nut-server restarted"

if systemctl is-active --quiet nut-monitor 2>/dev/null; then
    run_cmd bounded_restart nut-monitor
    log_ok "nut-monitor restarted"
fi

# Give services time to settle
sleep 2
log_ok "Services settled"

# Start and prove the new provider before changing the consumer route.
run_cmd bounded_restart ups-battery-monitor
run_cmd bounded_restart "nut-driver@${UPS_VIRTUAL_NAME}"
if ! route_readable "${UPS_VIRTUAL_NAME}@localhost"; then
    log_error "Virtual UPS is not readable; refusing to switch the consumer route"
    exit 1
fi

# === UPSMON SWITCHOVER TO VIRTUAL UPS ===

if awk '$1 == "MONITOR" && $2 == "cyberpower@localhost" { found = 1 } END { exit !found }' "$UPSMON_CONF" 2>/dev/null; then
    log_info "Switching upsmon from cyberpower to cyberpower-virtual..."
    if [[ "$DRY_RUN" == "yes" ]]; then
        echo "[DRY-RUN] Would sed 's/cyberpower@localhost/cyberpower-virtual@localhost/' in $UPSMON_CONF"
    else
        UPSMON_CANDIDATE="$TRANSACTION_ROOT/upsmon.conf.candidate"
        cp -a -- "$UPSMON_CONF" "$UPSMON_CANDIDATE"
        awk '$1 == "MONITOR" && $2 == "cyberpower@localhost" { sub(/cyberpower@localhost/, "cyberpower-virtual@localhost") } { print }' \
            "$UPSMON_CANDIDATE" > "$TRANSACTION_ROOT/upsmon.conf.filtered"
        cp -- "$TRANSACTION_ROOT/upsmon.conf.filtered" "$UPSMON_CANDIDATE"
        mv -- "$UPSMON_CANDIDATE" "$UPSMON_CONF"
        log_ok "upsmon.conf updated: cyberpower → cyberpower-virtual"
        bounded_restart nut-monitor
        log_ok "nut-monitor restarted with new config"
    fi
elif awk '$1 == "MONITOR" && $2 == "cyberpower-virtual@localhost" { found = 1 } END { exit !found }' "$UPSMON_CONF" 2>/dev/null; then
    log_ok "upsmon already points to cyberpower-virtual (skipped)"
else
    log_error "No active cyberpower MONITOR entry found in $UPSMON_CONF"
    exit 1
fi

# === SERVICE ENABLEMENT AND STARTUP ===

log_info "Enabling and starting ups-battery-monitor service..."

log_ok "Monitor and virtual NUT driver started before route switch"

# === POST-INSTALL VERIFICATION ===

if [[ "$DRY_RUN" == "yes" ]]; then
    log_info "[DRY-RUN] Skipping verification (would check virtual UPS in real run)"
    exit 0
fi

log_info "Verifying installation..."

# Wait for virtual UPS device file
log_info "Waiting for virtual UPS device (${RUNTIME_DIR}/ups-virtual.dev)..."
TIMEOUT=10
COUNTER=0
while [[ ! -f "${RUNTIME_DIR}/ups-virtual.dev" && $COUNTER -lt $TIMEOUT ]]; do
    sleep 1
    COUNTER=$((COUNTER + 1))
done

if [[ -f "${RUNTIME_DIR}/ups-virtual.dev" ]]; then
    log_ok "Virtual UPS device created"
else
    log_error "Virtual UPS device not created after $TIMEOUT seconds"
    log_error "Daemon logs:"
    journalctl -u ups-battery-monitor -n 20 --no-pager >&2
    exit 1
fi

# Test virtual UPS readability
log_info "Testing NUT access to virtual UPS..."
if route_readable "${UPS_VIRTUAL_NAME}@localhost"; then
    log_ok "NUT dummy-ups reports power status (${UPS_VIRTUAL_NAME}@localhost)"
else
    log_error "Virtual UPS does not report a usable power status"
    log_error "Daemon logs:"
    journalctl -u ups-battery-monitor -n 20 --no-pager >&2
    exit 1
fi

# Check daemon is running
if systemctl is-active --quiet ups-battery-monitor; then
    log_ok "Daemon running"
else
    log_error "Daemon not running"
    log_error "Daemon logs:"
    journalctl -u ups-battery-monitor -n 20 --no-pager >&2
    exit 1
fi

# Verify the consumer still runs and the intended route is unambiguous.
if ! systemctl is-active --quiet nut-monitor; then
    log_error "nut-monitor is not active after installation"
    exit 1
fi
if ! awk '$1 == "MONITOR" && $2 == "cyberpower-virtual@localhost" { virtual++ } $1 == "MONITOR" && $2 == "cyberpower@localhost" { physical++ } END { exit !(virtual == 1 && physical == 0) }' "$UPSMON_CONF"; then
    log_error "upsmon does not have exactly one active virtual cyberpower MONITOR entry"
    exit 1
fi

# Enable only after all staged files and runtime verification have succeeded;
# rollback still restores the pre-install enabled state if this command fails.
run_cmd systemctl enable ups-battery-monitor
log_ok "Service enabled (will auto-start on boot)"
TRANSACTION_ACTIVE="no"

# Optional user-owned integration cannot be part of the root transaction.
if [[ "$RUN_USER" != root && -d "$INSTALL_HOME/scripts/motd" ]]; then
    if runuser -u "$RUN_USER" -- bash -s -- "$INSTALL_HOME" "$REPO_ROOT/scripts/motd/51-ups-health.sh" "${UPS_VIRTUAL_NAME}@localhost" <<'MOTD'
        set -euo pipefail
        home_dir="$1"; source_file="$2"; address="$3"
        destination_dir="$home_dir/scripts/motd"
        destination="$destination_dir/51-ups-health.sh"
        [[ ! -L "$home_dir" && ! -L "$home_dir/scripts" && ! -L "$destination_dir" && ! -L "$destination" ]]
        [[ $(stat -c %u "$destination_dir") == "$(id -u)" ]]
        [[ ! -e "$destination" || ( -f "$destination" && $(stat -c %u "$destination") == "$(id -u)" ) ]]
        staged=$(mktemp "$destination_dir/.51-ups-health.XXXXXX")
        trap 'rm -f -- "$staged"' EXIT
        sed -e "s|@UPS_NUT_ADDRESS@|$address|g" "$source_file" > "$staged"
        chmod 755 "$staged"
        mv -- "$staged" "$destination"
MOTD
    then
        log_ok "MOTD script installed by $RUN_USER"
    else
        log_error "Optional MOTD installation failed; service installation remains complete"
    fi
fi

# === SUCCESS ===

log_info ""
log_info "=== Installation Complete ==="
log_info ""
log_info "Next steps:"
log_info "  1. Verify UPS status: upsc ${UPS_VIRTUAL_NAME}@localhost | head"
log_info "  2. View daemon logs: journalctl -u ups-battery-monitor -f"
log_info ""
log_info "Optional: Review health checks and troubleshooting in README.md"
log_info ""

exit 0
