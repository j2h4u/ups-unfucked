#!/bin/bash
# MOTD module: live UPS status
# Displays: status icon, charge%, runtime, and load%.
#
# Live UPS metrics come from NUT (upsc) — no jq or bundled CLI dependency.

set -o pipefail

# Source optional shared color definitions when present.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$SCRIPT_DIR/colors.sh" ]]; then
    source "$SCRIPT_DIR/colors.sh"
else
    # Fallback color definitions
    YELLOW='\033[1;33m'
    GREEN='\033[0;32m'
    DIM='\033[2m'
    NC='\033[0m'  # No color
fi

# Virtual UPS NUT address; @UPS_NUT_ADDRESS@ is filled in by scripts/install.sh
# (from UPS_VIRTUAL_NAME). Override with UPS_NUT_ADDRESS for local testing.
UPS_NUT_ADDRESS="${UPS_NUT_ADDRESS:-@UPS_NUT_ADDRESS@}"

# Read virtual UPS metrics; exit silently if daemon or NUT is not running.
# MOTD runs on every login — it must not print errors when the monitor is down.
ups_data=$(upsc "$UPS_NUT_ADDRESS" 2>/dev/null) || exit 0

# Parse live fields from NUT
ups_status=$(echo "$ups_data" | grep "^ups.status:" | cut -d' ' -f2-)
raw_status=$(echo "$ups_data" | grep "^ups.raw.status:" | cut -d' ' -f2-)
freshness=$(echo "$ups_data" | grep "^ups.safety.freshness:" | cut -d' ' -f2-)
event_class=$(echo "$ups_data" | grep "^ups.safety.event_class:" | cut -d' ' -f2-)
lb_source=$(echo "$ups_data" | grep "^ups.safety.lb_source:" | cut -d' ' -f2-)
charge=$(echo "$ups_data" | grep "^battery.charge:" | cut -d' ' -f2 | cut -d'.' -f1)
runtime=$(echo "$ups_data" | grep "^battery.runtime:" | cut -d' ' -f2)
recharge_runtime=$(echo "$ups_data" | grep "^battery.recharge.runtime:" | cut -d' ' -f2)
load=$(echo "$ups_data" | grep "^ups.load:" | cut -d' ' -f2 | cut -d'.' -f1)

if [[ "$freshness" == 'stale_failed' || "$event_class" == 'unknown' || "$lb_source" == 'telemetry_loss' ]]; then
    printf '%b\n' "  ${DIM}?${NC} UPS: unavailable (telemetry lost)"
    exit 0
fi

# Format runtime: convert seconds to minutes/hours
if [[ -n "$runtime" && "$runtime" -gt 0 ]] 2>/dev/null; then
    hours=$((runtime / 3600))
    mins=$(( (runtime % 3600) / 60 ))
    if [[ $hours -gt 0 ]]; then
        rt_fmt="${hours}h${mins}m"
    else
        rt_fmt="${mins}m"
    fi
else
    rt_fmt="?"
fi

# Reuse the same compact duration shape, but keep the approximation marker:
# charge rate can taper near full and the UPS exposes only whole percentages.
if [[ -n "$recharge_runtime" && "$recharge_runtime" -gt 0 ]] 2>/dev/null; then
    charge_hours=$((recharge_runtime / 3600))
    charge_mins=$(( (recharge_runtime % 3600) / 60 ))
    if [[ $charge_hours -gt 0 ]]; then
        charge_time_fmt="~${charge_hours}h${charge_mins}m"
    else
        charge_time_fmt="~${charge_mins}m"
    fi
fi

# Status icon and color
if [[ "$ups_status" =~ (^|[[:space:]])OB($|[[:space:]]) ]]; then
    st_color="$YELLOW"
    st_label="On Battery"
    icon="⚡"
elif [[ "$ups_status" =~ (^|[[:space:]])OL($|[[:space:]]) ]]; then
    st_color="$GREEN"
    st_label="Online"
    icon="✓"
else
    st_color="$DIM"
    st_label="$ups_status"
    icon="?"
fi

# Runtime while charging is not physically meaningful, so show the charging
# ETA in its place once enough real slope has accumulated.
if [[ "$ups_status" =~ (^|[[:space:]])OL($|[[:space:]]) &&
      ! "$ups_status" =~ (^|[[:space:]])OB($|[[:space:]]) &&
      "$raw_status" =~ (^|[[:space:]])OL($|[[:space:]]) &&
      "$raw_status" =~ (^|[[:space:]])CHRG($|[[:space:]]) &&
      ! "$raw_status" =~ (^|[[:space:]])(OB|CAL|DISCHRG)($|[[:space:]]) ]]; then
    charge_detail="charging"
    if [[ -n "${charge_time_fmt:-}" ]]; then
        charge_detail="full in ${charge_time_fmt}"
    fi
else
    charge_detail="runtime ${rt_fmt}"
fi

# Output single line
printf '%b\n' "  ${st_color}${icon}${NC} UPS: ${st_label}${NC} ${DIM}·${NC} charge ${charge}% ${DIM}·${NC} ${charge_detail} ${DIM}·${NC} load ${load}%"
