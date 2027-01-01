#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 TrendVidia, LLC.
#
# Cross-port HARDENING.md conformance check.
#
# Drives the adversarial corpus under testdata/adversarial/, and the
# bind-time corpus under testdata/bind-time/ (#231), across every port's
# `check-decode` binary and asserts each port produces the expected verdict
# (accept / reject) within a wall-clock budget. The contract every
# `check-decode` binary must satisfy is documented in docs/HARDENING.md and
# summarized below.
#
# === Per-port `check-decode` contract ===
#
#   check-decode --format <pxf|pb|pb-render|sbe|envelope> \
#                --schema <fully.qualified.MessageType> \
#                --proto  <path-to.proto> \
#                --input  <path>
#
#   --proto is adversarial.proto for an adversarial row, and the row's own
#   schema for a bind-time row. A port that cannot compile a .proto at run
#   time reads the FileDescriptorSet beside it: foo.proto's is foo.binpb.
#
#   pb-render tests a producer: read the bytes with the stock protobuf
#   runtime, bypassing the port's hardened decoder, then write PXF.
#
#   Exit 0  → input was accepted (decode succeeded)
#   Exit 1  → input was rejected (decode returned a clean error)
#   Other   → bug in the decoder (panic / abort / OOM / hang / SIGSEGV / ...)
#
#   The binary MUST NOT crash, abort, or hang on any input. Memory blow-ups
#   are caught transitively by the wall-clock budget — anything that
#   allocates enough to matter on adversarial input also runs long enough
#   to trip `timeout`. A port that crashes or hangs is failing the
#   HARDENING.md contract.
#
#   The schema names an adversarial row references are the message types
#   defined in testdata/adversarial/adversarial.proto. Ports that can compile
#   a .proto at startup (Go via protocompile, etc.) read --proto at runtime;
#   ports that need pre-generated bindings may ignore --proto for those rows
#   and hard-code message-name → type dispatch from --schema. A bind-time row
#   is about the schema itself, so no port can answer it from bindings built
#   in advance: it binds --proto (or the .binpb beside it) as handed.
#
# === Corpus layout ===
#
#   testdata/adversarial/MANIFEST.jsonl    one JSON object per corpus entry:
#     { "file":   "pxf/deep-nesting-1000.pxf",
#       "format": "pxf",
#       "schema": "adversarial.v1.Tree",
#       "expect": "reject" | "accept",
#       "reason": "MaxNestingDepth exceeded",
#       "skip":   ["python", "swift"]  // optional: ports that legitimately
#                                      //   can't reach this code path
#     }
#
#   testdata/adversarial/<format>/<name>.<ext>   the input file
#
#   testdata/bind-time/MANIFEST.jsonl      the same shape, with "proto": the
#     schema under testdata/bind-time/ the row binds, which is what the row
#     is about. Each rejected schema is run with an empty document and with
#     one that writes its fields, and both must reject (draft -01 § Default
#     Placement: "independently of what any document contains").
#
#   Either manifest's row MAY carry "proto", a path relative to its own
#   directory; without one, a row binds testdata/adversarial/adversarial.proto.
#
# === Resource limits ===
#
#   Wall-clock: 5s per (port, corpus) pair, enforced via `timeout`.
#   RSS:        not enforced per-process. The `ulimit -v` knob this script
#               formerly applied is virtual-address-space, not RSS, and
#               trips Go-style runtimes that mmap multi-GiB heap arenas at
#               startup before any work is done. The HARDENING.md memory
#               requirement now relies on the host's per-runner ceiling
#               (~16 GiB on github-hosted ubuntu-latest) plus the wall-clock
#               budget — anything that allocates >256 MiB of usable memory
#               on adversarial input would also blow the wall-clock. See
#               protowire#42 for the discussion of real RSS gating
#               (cgroups MemoryMax, prlimit, etc.) as follow-up.
#
# === Environment ===
#
#   Same WITH_<PORT>=0 / SKIP_PORTS opt-outs as the bench/envelope scripts.
#   A port whose `check-decode` harness doesn't exist on disk is not run,
#   and the script says so on stderr (`· ts: no check-decode harness, not
#   run`), so a lost harness can't pass for a clean run (#421).
#   REQUIRE_PORTS (comma-separated) names ports that must run: if one of
#   them has no harness or is in SKIP_PORTS, the script exits 2.
#   CORPORA (comma-separated, default adversarial,bind-time) names the
#   corpora under testdata/ to walk, so one can be run alone.

set -euo pipefail

# macOS only: pick up tools registered via /etc/paths.d/* (e.g. .NET pkg
# installer) that the parent shell may have missed. No-op on Linux.
if [[ -x /usr/libexec/path_helper ]]; then
  _path_orig="$PATH"
  eval "$(/usr/libexec/path_helper -s)"
  PATH="$_path_orig:$PATH"
  unset _path_orig
fi

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SIBLING_DIR="$(dirname "$REPO_DIR")"
CORPUS_PROTO="$REPO_DIR/testdata/adversarial/adversarial.proto"
CORPORA="${CORPORA:-adversarial,bind-time}"

# Each port defaults to the sibling checkout and can be pointed elsewhere
# (a worktree on a PR branch, say), as cross_envelope_check.sh allows.
GO_DIR="${GO_DIR:-${SIBLING_DIR}/protowire-go}"
CPP_DIR="${CPP_DIR:-${SIBLING_DIR}/protowire-cpp}"
TS_DIR="${TS_DIR:-${SIBLING_DIR}/protowire-typescript}"
JAVA_DIR="${JAVA_DIR:-${SIBLING_DIR}/protowire-java}"
RUST_DIR="${RUST_DIR:-${SIBLING_DIR}/protowire-rust}"
SWIFT_DIR="${SWIFT_DIR:-${SIBLING_DIR}/protowire-swift}"
DART_DIR="${DART_DIR:-${SIBLING_DIR}/protowire-dart}"
CSHARP_DIR="${CSHARP_DIR:-${SIBLING_DIR}/protowire-csharp}"
PYTHON_DIR="${PYTHON_DIR:-${SIBLING_DIR}/protowire-python}"

WALLCLOCK_SECONDS="${WALLCLOCK_SECONDS:-5}"
SKIP_PORTS="${SKIP_PORTS:-}"
REQUIRE_PORTS="${REQUIRE_PORTS:-}"

# Resolve the wall-clock enforcer. GNU `timeout` is the canonical tool; macOS
# ships it as `gtimeout` via Homebrew's coreutils. Fall back to no enforcement
# with a one-shot warning so a developer running this on bare macOS still gets
# verdicts (CI runs on Linux where `timeout` is always present).
if command -v timeout >/dev/null 2>&1; then
  TIMEOUT_CMD=(timeout --signal=KILL "$WALLCLOCK_SECONDS")
elif command -v gtimeout >/dev/null 2>&1; then
  TIMEOUT_CMD=(gtimeout --signal=KILL "$WALLCLOCK_SECONDS")
else
  echo "warning: neither 'timeout' nor 'gtimeout' found — wall-clock budget not enforced" >&2
  echo "  install GNU coreutils ('brew install coreutils' on macOS) for full enforcement" >&2
  TIMEOUT_CMD=()
fi

for corpus in ${CORPORA//,/ }; do
  if [[ ! -f "$REPO_DIR/testdata/$corpus/MANIFEST.jsonl" ]]; then
    echo "missing corpus manifest: $REPO_DIR/testdata/$corpus/MANIFEST.jsonl" >&2
    echo "see docs/HARDENING.md § Conformance corpus" >&2
    exit 2
  fi
done

skip() {
  case ",$SKIP_PORTS," in
    *",$1,"*) return 0 ;;
    *) return 1 ;;
  esac
}

# Build each port's check-decode binary on demand. Sets PORT_BIN to the
# resolved path or empty if the binary isn't present. Empty path → port
# auto-skips this run.
# run_build CMD...  — run a port's build, keeping a passing run quiet and
# printing everything a failing one wrote.
#
# These builds used to redirect to /dev/null, which meant a failure in CI
# produced the port name, an exit code and nothing else (#255). The build
# log is the only evidence available for an environment-specific failure,
# and that is exactly the kind this script exists to surface.
run_build() {
  local log rc=0
  log="$(mktemp -t protowire-build.XXXXXX)"
  "$@" > "$log" 2>&1 || rc=$?
  if [[ $rc -ne 0 ]]; then
    echo "--- build failed (exit $rc): $* ---" >&2
    cat "$log" >&2
    echo "--- end build output ---" >&2
  fi
  rm -f "$log"
  return $rc
}

build_port() {
  local port="$1"
  PORT_BIN=""
  if skip "$port"; then return 0; fi
  case "$port" in
    go)
      [[ -d "$GO_DIR/scripts/check_decode" ]] || return 0
      echo "→ Go build" >&2
      PORT_BIN="$(mktemp -t check-decode-go.XXXXXX)"
      (cd "$GO_DIR" && run_build go build -o "$PORT_BIN" ./scripts/check_decode)
      ;;
    cpp)
      [[ -f "$CPP_DIR/cmd/check_decode/main.cc" ]] || return 0
      if [[ ! -d "$CPP_DIR/build" ]]; then
        # Skip the test suite — it pulls in libprotoc (Importer/DiskSourceTree)
        # which Ubuntu's libprotobuf-dev doesn't ship, and we only need
        # check_decode for the conformance corpus anyway.
        run_build cmake -S "$CPP_DIR" -B "$CPP_DIR/build" \
              -DPROTOWIRE_BUILD_TESTS=OFF
      fi
      echo "→ C++ build" >&2
      run_build cmake --build "$CPP_DIR/build" --target check_decode -j
      PORT_BIN="$CPP_DIR/build/bin/check_decode"
      ;;
    ts)
      [[ -f "$TS_DIR/scripts/check-decode.ts" ]] || return 0
      PORT_BIN="ts"
      ;;
    java)
      [[ -d "$JAVA_DIR/check-decode" ]] || return 0
      echo "→ Java build" >&2
      (cd "$JAVA_DIR" && run_build ./gradlew --quiet :check-decode:installDist)
      PORT_BIN="$JAVA_DIR/check-decode/build/install/check-decode/bin/check-decode"
      ;;
    java-lite)
      # The lite tier's harness: its codecs take generated companions rather
      # than descriptors. A checkout predating it has no module.
      [[ -d "$JAVA_DIR/check-decode-android" ]] || return 0
      echo "→ Java lite build" >&2
      (cd "$JAVA_DIR" && run_build ./gradlew --quiet :check-decode-android:installDist)
      PORT_BIN="$JAVA_DIR/check-decode-android/build/install/check-decode-android/bin/check-decode-android"
      ;;
    rust)
      [[ -d "$RUST_DIR/crates/check-decode" ]] || return 0
      echo "→ Rust build" >&2
      (cd "$RUST_DIR" && cargo build --release --quiet -p check-decode)
      PORT_BIN="$RUST_DIR/target/release/check-decode"
      ;;
    swift)
      grep -q '"check-decode"' "$SWIFT_DIR/Package.swift" 2>/dev/null || return 0
      echo "→ Swift build" >&2
      (cd "$SWIFT_DIR" && run_build swift build -c release --product check-decode)
      PORT_BIN="$SWIFT_DIR/.build/release/check-decode"
      ;;
    dart)
      [[ -f "$DART_DIR/bin/check_decode.dart" ]] || return 0
      # Compiled once: `dart run` compiles on every row, about 1s of the 5s
      # budget, and a row on a loaded machine has timed out on it.
      echo "→ Dart build" >&2
      PORT_BIN="$(mktemp -t check-decode-dart.XXXXXX)"
      (cd "$DART_DIR" && run_build dart pub get &&
        run_build dart compile exe bin/check_decode.dart -o "$PORT_BIN")
      ;;
    csharp)
      [[ -d "$CSHARP_DIR/cmd/Protowire.CheckDecode" ]] || return 0
      echo "→ C# build" >&2
      (cd "$CSHARP_DIR" && run_build dotnet build -c Release --nologo -v quiet \
         cmd/Protowire.CheckDecode)
      PORT_BIN="$CSHARP_DIR/cmd/Protowire.CheckDecode/bin/Release/net10.0/check-decode"
      ;;
    python)
      [[ -f "$PYTHON_DIR/scripts/check_decode.py" ]] || return 0
      # Prefer the port's venv interpreter if present — that's where the
      # protowire package and the C++ FFI extension are installed editable.
      # Fall back to bare `python3` (CI is expected to install the package
      # system-wide via `pip install -e .` first).
      if [[ -x "$PYTHON_DIR/.venv/bin/python3" ]]; then
        PORT_BIN="$PYTHON_DIR/.venv/bin/python3"
      else
        PORT_BIN="python3"
      fi
      ;;
  esac
}

# Run one (port, corpus) pair under the wall-clock budget.
# Echoes one of: PASS / FAIL_VERDICT / FAIL_CRASH / FAIL_TIMEOUT
run_one() {
  local port="$1" bin="$2" format="$3" schema="$4" proto="$5" input="$6" expect="$7" limits="${8:-}"
  local args=(--format "$format" --schema "$schema" --proto "$proto" --input "$input")
  # A manifest entry's "limits" lower HARDENING limits for this run, so a
  # small fixture proves a 64 MiB cap (issue #299). Passed as --limit
  # NAME=VALUE, one per limit; a port without the flag fails the row, which
  # is the point, and is listed in the entry's "skip" until it has it.
  local kv
  for kv in ${limits//,/ }; do
    args+=(--limit "$kv")
  done
  local cmd
  case "$port" in
    # From the port's own directory, so npx runs the tsx its lockfile pins.
    # From anywhere else npx asks the registry for tsx on every pair, and a
    # slow answer spends the wall-clock budget before the decoder starts.
    ts)     cmd=(bash -c 'cd "$1" && shift && exec npx --yes tsx scripts/check-decode.ts "$@"' -- "$TS_DIR" "${args[@]}") ;;
    python) cmd=("$bin" "$PYTHON_DIR/scripts/check_decode.py" "${args[@]}") ;;
    *)      cmd=("$bin" "${args[@]}") ;;
  esac

  local rc=0
  "${TIMEOUT_CMD[@]}" "${cmd[@]}" >/dev/null 2>&1 || rc=$?

  case "$rc" in
    0)   [[ "$expect" == "accept" ]] && echo PASS || echo FAIL_VERDICT ;;
    1)   [[ "$expect" == "reject" ]] && echo PASS || echo FAIL_VERDICT ;;
    124|137) echo FAIL_TIMEOUT ;;
    134|139|136|135) echo FAIL_CRASH ;;   # SIGABRT, SIGSEGV, SIGBUS, SIGFPE
    *)   echo FAIL_CRASH ;;
  esac
}

# Resolve binaries for every port up front; empty PORT_BIN means auto-skip.
declare -A PORT_BINS=()
PORT_COUNT=0
for p in go cpp ts java java-lite rust swift dart csharp python; do
  build_port "$p"
  if [[ -n "$PORT_BIN" ]]; then
    PORT_BINS["$p"]="$PORT_BIN"
    PORT_COUNT=$((PORT_COUNT + 1))
  elif skip "$p"; then
    echo "· $p: in SKIP_PORTS, not run" >&2
  else
    echo "· $p: no check-decode harness, not run" >&2
  fi
done

missing_required=()
for p in ${REQUIRE_PORTS//,/ }; do
  [[ -n "${PORT_BINS[$p]:-}" ]] || missing_required+=("$p")
done
if (( ${#missing_required[@]} )); then
  echo "required ports did not build: ${missing_required[*]} (REQUIRE_PORTS=$REQUIRE_PORTS)" >&2
  exit 2
fi

if [[ "$PORT_COUNT" -eq 0 ]]; then
  echo "no port has a check-decode binary built — see ROADMAP.md M8" >&2
  exit 2
fi

# Walk the manifests, run every (port, corpus) pair.
declare -A FAILS=()
fail_count=0
total_pairs=0

for corpus in ${CORPORA//,/ }; do
CORPUS_DIR="$REPO_DIR/testdata/$corpus"
while IFS= read -r line; do
  [[ -z "$line" || "$line" == \#* ]] && continue
  fields=$(printf '%s' "$line" | python3 -c '
import json, sys
d = json.loads(sys.stdin.read())
print(d["file"])
print(d["format"])
print(d["schema"])
print(d["expect"])
print(",".join(d.get("skip", [])))
print(",".join(f"{k}={v}" for k, v in d.get("limits", {}).items()))
print(d.get("proto", ""))
')
  file=$(  printf '%s\n' "$fields" | sed -n 1p)
  format=$(printf '%s\n' "$fields" | sed -n 2p)
  schema=$(printf '%s\n' "$fields" | sed -n 3p)
  expect=$(printf '%s\n' "$fields" | sed -n 4p)
  per_skip=$(printf '%s\n' "$fields" | sed -n 5p)
  limits=$(  printf '%s\n' "$fields" | sed -n 6p)
  row_proto=$(printf '%s\n' "$fields" | sed -n 7p)

  input="$CORPUS_DIR/$file"
  if [[ ! -f "$input" ]]; then
    echo "missing corpus file referenced by manifest: $input" >&2
    exit 2
  fi
  proto="$CORPUS_PROTO"
  if [[ -n "$row_proto" ]]; then
    proto="$CORPUS_DIR/$row_proto"
    if [[ ! -f "$proto" ]]; then
      echo "missing schema referenced by manifest: $proto" >&2
      exit 2
    fi
  fi

  for port in "${!PORT_BINS[@]}"; do
    case ",$per_skip," in *",$port,"*) continue ;; esac
    total_pairs=$((total_pairs + 1))
    verdict=$(run_one "$port" "${PORT_BINS[$port]}" "$format" "$schema" "$proto" "$input" "$expect" "$limits")
    if [[ "$verdict" != "PASS" ]]; then
      # One file can be several rows: a pb and a pb-render row, the same
      # format under two limits with opposite verdicts, or one bind-time
      # document under many schemas.
      FAILS["$port|$format $corpus/$file${row_proto:+ < $row_proto}, expect $expect"]="$verdict"
      fail_count=$((fail_count + 1))
    fi
  done
done < "$CORPUS_DIR/MANIFEST.jsonl"
done

echo
echo "Ran $total_pairs (port, corpus) pairs across $PORT_COUNT ports."

if [[ "$fail_count" -eq 0 ]]; then
  echo "✓ All ports conform to docs/HARDENING.md on the ${CORPORA//,/ and } corpus."
  exit 0
fi

echo "✗ HARDENING conformance regressions:" >&2
for k in "${!FAILS[@]}"; do
  port="${k%%|*}"
  row="${k#*|}"
  printf '  %-8s %-72s %s\n' "$port" "$row" "${FAILS[$k]}" >&2
done
echo >&2
echo "Verdict legend:" >&2
echo "  FAIL_VERDICT  decoder accepted attacker input it should reject (or vice versa)" >&2
echo "  FAIL_CRASH    decoder crashed (SIGSEGV / SIGABRT / panic / unhandled exception)" >&2
echo "  FAIL_TIMEOUT  decoder exceeded ${WALLCLOCK_SECONDS}s wall-clock budget" >&2
exit 1
