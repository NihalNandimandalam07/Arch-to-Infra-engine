#!/usr/bin/env bash
# Build a Lambda package directory: build/<component>/ = third-party deps + src/<component> + src/ir.
# Terraform zips that directory (archive_file), so run this before `terraform plan`.
#
# Dependencies are the project's runtime deps (uv.lock, no dev group), installed as Linux arm64
# wheels for Python 3.12, so the package works on Lambda even when built on a Mac.
# boto3 is not bundled: the Lambda Python runtime provides it.
#
# Usage: scripts/build_lambda.sh api
set -euo pipefail

component="${1:?usage: build_lambda.sh <component>}"
root="$(cd "$(dirname "$0")/.." && pwd)"
src="$root/src/$component"
out="$root/build/$component"

[[ -d "$src" ]] || { echo "no such component: src/$component" >&2; exit 1; }

rm -rf "$out"
mkdir -p "$out"

reqs="$(mktemp)"
trap 'rm -f "$reqs"' EXIT
uv export --project "$root" --frozen --no-dev --no-hashes --no-emit-project \
  --format requirements-txt --output-file "$reqs" >/dev/null

uv pip install --quiet --requirements "$reqs" --target "$out" \
  --python-platform aarch64-manylinux2014 --python-version 3.12 --only-binary :all:

# Source: the component plus the shared IR package (schema + validator), without tests/examples.
rsync -a --exclude '__pycache__' "$src" "$out/"
rsync -a --exclude '__pycache__' --exclude 'examples' "$root/src/ir" "$out/"

# Drop metadata that changes between builds, so unchanged code gives an unchanged zip hash.
find "$out" -name '__pycache__' -type d -prune -exec rm -rf {} +
find "$out" -name 'RECORD' -path '*.dist-info/*' -delete
find "$out" -exec touch -h -t 202001010000 {} +

echo "built $out ($(du -sh "$out" | cut -f1))"
