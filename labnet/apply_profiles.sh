#!/usr/bin/env bash
# Apply or clear tc (tbf + netem) path profiles on router or client interfaces.
# Profiles (per Task B2):
#   lab    : 100 Mbps, 2 ms one-way delay, 0% loss
#   hostel : 10 Mbps, 15 ms one-way delay, 0.1% loss
#   mobile : 2 Mbps, 60 ms +/- 20 ms jitter, 2% loss
set -euo pipefail

find_iface_by_prefix() {
  local prefix="$1"
  ip -4 -o addr show | awk -v pfx="$prefix" '$4 ~ ("^" pfx) {print $2; exit}'
}

clear_qdisc() {
  local dev="$1"
  tc qdisc del dev "$dev" root 2>/dev/null || true
}

apply_profile_to_dev() {
  local dev="$1"
  local profile="$2"

  if [ -z "$dev" ]; then
    echo "WARN: no interface found for profile $profile" >&2
    return 0
  fi

  clear_qdisc "$dev"

  case "$profile" in
    lab)
      tc qdisc add dev "$dev" root handle 1: tbf rate 100mbit burst 128kbit latency 50ms
      tc qdisc add dev "$dev" parent 1:1 handle 10: netem delay 2ms
      ;;
    hostel)
      tc qdisc add dev "$dev" root handle 1: tbf rate 10mbit burst 32kbit latency 100ms
      tc qdisc add dev "$dev" parent 1:1 handle 10: netem delay 15ms loss 0.1%
      ;;
    mobile)
      tc qdisc add dev "$dev" root handle 1: tbf rate 2mbit burst 16kbit latency 200ms
      tc qdisc add dev "$dev" parent 1:1 handle 10: netem delay 60ms 20ms distribution normal loss 2%
      ;;
    clear)
      clear_qdisc "$dev"
      ;;
    *)
      echo "Unknown profile: $profile (expected lab|hostel|mobile|clear)" >&2
      exit 1
      ;;
  esac
}

MODE="${1:-router}"

case "$MODE" in
  router)
    apply_profile_to_dev "$(find_iface_by_prefix '172\.28\.20\.')" "lab"
    apply_profile_to_dev "$(find_iface_by_prefix '172\.28\.30\.')" "hostel"
    apply_profile_to_dev "$(find_iface_by_prefix '172\.28\.40\.')" "mobile"
    ;;
  client)
    GROUP="${2:-${CLIENT_GROUP:-lab}}"
    if [ "$GROUP" = "attacker" ]; then
      exit 0
    fi
    DEV="$(ip -4 -o addr show | awk '$2 != "lo" {print $2; exit}')"
    apply_profile_to_dev "$DEV" "$GROUP"
    ;;
  clear)
    for dev in $(ip -o link show | awk -F': ' '{print $2}' | cut -d'@' -f1); do
      [ "$dev" = "lo" ] && continue
      clear_qdisc "$dev"
    done
    ;;
  *)
    echo "Usage: $0 {router|client <group>|clear}" >&2
    exit 1
    ;;
esac
