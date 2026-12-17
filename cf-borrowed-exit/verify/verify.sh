#!/usr/bin/env bash
# CF Borrowed-Exit Pack - verification script
#
# Verifies ONE node built from this pack, by real dialling:
#   1. generate_204 through the node, three attempts
#   2. exit lookup through the node (ASN, org, hosting/proxy flags)
#   3. classification: Residential / Datacentre / Unverified
#
# This script contains no real IP, no real pool hostname, and no real
# UUID. All inputs come from the caller.
#
# Usage:
#   ./verify.sh --host <project>.pages.dev --port 443 --uuid <UUID> \
#               [--client xray|sing-box] [--config /path/to/client.json]
#
# How dialling works: this script expects the caller to have a local
# proxy client config (built from the node URI) that exposes a local
# SOCKS5 port, OR it will try to start one if --config is given and the
# client binary exists. The local SOCKS port defaults to 10808 and can
# be set with SOCKS_PORT.
#
# Exit codes:
#   0  verified (classification printed; check the label, 0 does not
#      by itself mean "residential")
#   2  missing or invalid parameters
#   3  local client unavailable / could not be started
#   4  connectivity check failed (node unreachable or no 204)

set -u

HOST=""
PORT="443"
UUID=""
CLIENT=""
CONFIG=""
SOCKS_PORT="${SOCKS_PORT:-10808}"

while [ $# -gt 0 ]; do
  case "$1" in
    --host)   HOST="${2:-}"; shift 2 ;;
    --port)   PORT="${2:-}"; shift 2 ;;
    --uuid)   UUID="${2:-}"; shift 2 ;;
    --client) CLIENT="${2:-}"; shift 2 ;;
    --config) CONFIG="${2:-}"; shift 2 ;;
    -h|--help)
      sed -n '2,30p' "$0"
      exit 0
      ;;
    *)
      echo "error: unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

# --- 1. Parameter validation -----------------------------------------
missing=""
[ -z "$HOST" ] && missing="$missing --host"
[ -z "$UUID" ] && missing="$missing --uuid"
if [ -n "$missing" ]; then
  echo "error: missing required parameter(s):$missing" >&2
  echo "usage: $0 --host <project>.pages.dev --port 443 --uuid <UUID> [--client xray|sing-box] [--config client.json]" >&2
  exit 2
fi

case "$HOST" in
  *.pages.dev) ;;
  *)
    echo "error: --host must be a pages.dev hostname (custom domains are not used for node addresses in this pack)" >&2
    exit 2
    ;;
esac

if [ "$UUID" = "00000000-0000-4000-8000-000000000000" ]; then
  echo "error: --uuid is still the placeholder value; generate a real UUID for your own deployment first" >&2
  exit 2
fi

if ! command -v curl >/dev/null 2>&1; then
  echo "error: curl is required but was not found in PATH" >&2
  exit 3
fi

# --- 2. Optional: start the local client ------------------------------
CLIENT_PID=""
if [ -n "$CONFIG" ]; then
  if [ -z "$CLIENT" ]; then
    echo "error: --config was given but --client (xray|sing-box) is missing" >&2
    exit 2
  fi
  if ! command -v "$CLIENT" >/dev/null 2>&1; then
    echo "error: client '$CLIENT' not found in PATH; install it or start your local proxy on port $SOCKS_PORT yourself and omit --config" >&2
    exit 3
  fi
  case "$CLIENT" in
    xray)     "$CLIENT" run -config "$CONFIG" >/dev/null 2>&1 & CLIENT_PID=$! ;;
    sing-box) "$CLIENT" run -c "$CONFIG" >/dev/null 2>&1 & CLIENT_PID=$! ;;
    *)
      echo "error: unsupported --client '$CLIENT' (expected: xray or sing-box)" >&2
      exit 2
      ;;
  esac
  sleep 2
fi

cleanup() {
  if [ -n "$CLIENT_PID" ]; then
    kill "$CLIENT_PID" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

PROXY="socks5h://127.0.0.1:$SOCKS_PORT"

# --- 3. Connectivity: generate_204 x3 ---------------------------------
echo "node: $HOST:$PORT"
echo "checking connectivity (generate_204 x3) via local proxy $PROXY ..."

ok=0
i=1
while [ "$i" -le 3 ]; do
  code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 \
            --proxy "$PROXY" https://www.gstatic.com/generate_204 2>/dev/null)"
  [ -z "$code" ] && code="000"
  echo "  attempt $i: HTTP $code"
  [ "$code" = "204" ] && ok=$((ok + 1))
  i=$((i + 1))
done

if [ "$ok" -ne 3 ]; then
  echo "result: Unverified - generate_204 passed $ok/3; node is unreachable, the landing host may be offline, or the local client is not running"
  exit 4
fi
echo "connectivity: 204 x3 - PASS"

# --- 4. Exit lookup -----------------------------------------------------
echo "looking up exit through the node ..."
INFO="$(curl -sS --max-time 20 --proxy "$PROXY" https://ipinfo.io/json 2>/dev/null || true)"
if [ -z "$INFO" ]; then
  echo "result: Unverified - exit lookup returned nothing"
  exit 4
fi

# Extract a few fields without depending on jq.
get_field() {
  printf '%s' "$INFO" | tr ',' '\n' | sed -n "s/.*\"$1\"[[:space:]]*:[[:space:]]*\"\{0,1\}\([^\",}]*\)\".*/\1/p" | head -n 1
}
EXIT_IP="$(get_field ip)"
ORG="$(get_field org)"
COUNTRY="$(get_field country)"

# Mask the exit IP for display: keep nothing beyond a broad hint.
MASKED_IP="*.*.*.*"
[ -n "$EXIT_IP" ] && MASKED_IP="$(printf '%s' "$EXIT_IP" | cut -d. -f1).*.*.*"

echo "exit (masked): $MASKED_IP"
echo "country field: ${COUNTRY:-unknown}"
echo "org / ASN:     ${ORG:-unknown}"

# --- 5. Classification --------------------------------------------------
# Heuristic, stated honestly: this is a first-pass screen, not proof.
# - If the org string names a hosting / cloud / datacentre provider,
#   classify Datacentre.
# - Otherwise, with 204 x3 passed, classify Residential (candidate) and
#   say that a dedicated ASN/hosting-flag lookup should confirm it.
# The caller must record the flags from a full lookup before using a
# Residential label in a subscription (see SKILL.md).

CLASS="Residential (candidate - confirm hosting/proxy flags with a full lookup)"
lower_org="$(printf '%s' "${ORG:-}" | tr '[:upper:]' '[:lower:]')"
case "$lower_org" in
  *hosting*|*datacenter*|*data-center*|*cloud*|*server*|*vps*|*amazon*|*google*|*microsoft*|*oracle*|*digitalocean*|*linode*|*vultr*|*hetzner*|*ovh*)
    CLASS="Datacentre"
    ;;
esac

echo "classification: $CLASS"
exit 0
