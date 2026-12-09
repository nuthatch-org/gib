#!/usr/bin/env bash
# Render-permissions check for scripts/render.sh (issue #2).
#
# render.sh writes the signer and sender keys into runtime/. It must create
# runtime/ (mode 700) and every file in it (mode 600) *before* any secret is
# written, so neither a crash nor a failed JSON validation can leave a key
# world-readable. This runs the real script in a throwaway copy of the project,
# with the caller's umask at the permissive default 022, on both the success
# path and the JSON-validation-failure path. Dummy placeholder keys only.
#
#   ./smoke/test-render-modes.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }

# File mode in octal: GNU stat first, then BSD/macOS stat.
file_mode() { stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1" 2>/dev/null; }

assert_mode() { # base wanted relative-path
  local base="$1" want="$2" rel="$3" got
  got="$(file_mode "$base/$rel")" || fail "$rel is missing"
  [ "$got" = "$want" ] || fail "$rel has mode $got, want $want"
  echo "ok: $rel is $want"
}

setup_project() { # dir
  local dir="$1"
  mkdir -p "$dir/scripts" "$dir/config" "$dir/secrets"
  cp "$REPO_ROOT/scripts/render.sh" "$dir/scripts/render.sh"
  cp "$REPO_ROOT/config/gateway.json.tmpl" \
     "$REPO_ROOT/config/escrow-manager.json.tmpl" "$dir/config/"

  # All placeholders are dummy values; the private keys are obviously fake
  # (a single repeated digit) and are never printed or committed.
  cat > "$dir/.env" <<'EOF'
SENDER_ADDRESS=0x0000000000000000000000000000000000000000
NETWORK_SUBGRAPH_URL=https://example.invalid/subgraphs/name/dummy
NETWORK_SUBGRAPH_AUTH=dummy-auth
GATEWAY_API_KEYS=dummy-api-key
CHAIN_ID=42161
DISPUTE_MANAGER=0x0000000000000000000000000000000000000001
GRT_USD=1.0
MIN_GRAPH_NODE_VERSION=0.0.0
MIN_INDEXER_VERSION=0.0.0
NETWORK_SUBGRAPH_MAX_LAG_SECONDS=60
PAYMENT_REQUIRED=false
QUERY_FEES_TARGET=0.0
SUBGRAPH_SERVICE=dummy-subgraph-service
ESCROW_DRY_RUN=true
PAYMENTS_ESCROW=0x0000000000000000000000000000000000000002
GRT_ALLOWANCE=0
GRT=0x0000000000000000000000000000000000000003
ARB_RPC=https://example.invalid/rpc
EOF
  cat > "$dir/config/addresses.env" <<'EOF'
GRAPH_TALLY_COLLECTOR=0x0000000000000000000000000000000000000004
EOF

  # 0x + 64 hex digits, e.g. 0x0000...0001 — a fixture, not a wallet.
  local signer_key sender_key
  signer_key="$(printf '0x%064d' 1)"
  sender_key="$(printf '0x%064d' 2)"
  printf 'Address: 0x%040d\nPrivate key: %s\n' 5 "$signer_key" > "$dir/secrets/signer.txt"
  printf 'Address: 0x%040d\nPrivate key: %s\n' 6 "$sender_key" > "$dir/secrets/sender.txt"
  chmod 700 "$dir/secrets"
  chmod 600 "$dir/secrets/signer.txt" "$dir/secrets/sender.txt"
}

echo "== success path =="
success_dir="$WORK/success"
setup_project "$success_dir"
( cd "$success_dir" && umask 022 && bash scripts/render.sh >/dev/null ) \
  || fail "render.sh failed on valid input"
assert_mode "$success_dir" 700 runtime
assert_mode "$success_dir" 600 runtime/gateway.json
assert_mode "$success_dir" 600 runtime/escrow-manager.json
assert_mode "$success_dir" 600 runtime/.env

echo "== JSON-validation-failure path =="
command -v python3 >/dev/null || fail "python3 is required to exercise the validation-failure path"
failure_dir="$WORK/failure"
setup_project "$failure_dir"
# Simulate a runtime/ left behind by an older, less strict run.
mkdir -p "$failure_dir/runtime"
install -m 644 /dev/null "$failure_dir/runtime/gateway.json"
# Break a template placeholder so the rendered gateway.json is invalid JSON.
sed -i 's/^GRT_USD=.*/GRT_USD=not-a-number/' "$failure_dir/.env"

if out="$( cd "$failure_dir" && umask 022 && bash scripts/render.sh 2>&1 )"; then
  fail "render.sh succeeded on deliberately invalid input"
fi
grep -q 'not valid JSON' <<<"$out" || fail "render.sh failed, but not at JSON validation: $out"
echo "ok: render.sh exited non-zero at JSON validation"
assert_mode "$failure_dir" 700 runtime
assert_mode "$failure_dir" 600 runtime/gateway.json
assert_mode "$failure_dir" 600 runtime/escrow-manager.json

echo "PASS: runtime/ stays 700 and its files 600 on success and on failure"
