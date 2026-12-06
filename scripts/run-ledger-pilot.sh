#!/usr/bin/env bash
set -euo pipefail

if [[ "$#" != 2 || -z "${JAVA_HOME:-}" ]]; then
  echo "Set JAVA_HOME to JDK 25 and pass the AuthorizationService and AccountsService checkouts." >&2
  exit 2
fi
authorization=$(cd "$1" && pwd)
accounts=$(cd "$2" && pwd)
suppliers=$(cd "$(dirname "$0")/.." && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

export JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:-} -XX:ActiveProcessorCount=2"
export npm_config_cache="${npm_config_cache:-$scratch/npm}"
(cd "$authorization" && bash gradlew :authorization-service:bootJar --no-daemon --max-workers=1)
(cd "$accounts" && bash gradlew :accounts-service:bootJar --no-daemon --max-workers=1)
(cd "$accounts" && bash gradlew -p "$suppliers/suppliers-grpc-contract" installDist --no-daemon --max-workers=1)

python3 -m venv "$scratch/venv"
"$scratch/venv/bin/python" -m pip install --disable-pip-version-check -r "$suppliers/scripts/ledger-pilot-requirements.txt"
"$scratch/venv/bin/python" "$suppliers/scripts/test-ledger-pilot.py" --authorization-root "$authorization" --accounts-root "$accounts"
