#!/usr/bin/env bash
# Build the agents package: build/agents/, which Terraform zips and uploads to S3 (infra/agents.tf).
# The same zip is the code of the AgentCore runtime (main.py -> agents.runtime) and the source of
# the CodeBuild validation project (python -m validation.run).
#
# Layout (the code finds policies/ and config/ two folders above src/tools/, as in the repo):
#   build/agents/
#     main.py            AgentCore entry point: puts src/ on sys.path, runs agents.runtime
#     <third-party deps> project deps + the `agents` and `tools` groups, Linux arm64, Python 3.12
#     src/{agents,tools,ir,validation}
#     policies/          the Rego policies (validation)
#     config/            naming.yaml
#
# AgentCore and the CodeBuild image (Amazon Linux 2023, aarch64) both run Python 3.12 on arm64
# with glibc 2.34, so the wheels are aarch64-manylinux_2_34. boto3 is bundled (not provided by
# AgentCore). Run this before `terraform plan`.
#
# Usage: scripts/build_agents.sh
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
out="$root/build/agents"

rm -rf "$out"
mkdir -p "$out/src"

reqs="$(mktemp)"
trap 'rm -f "$reqs"' EXIT
uv export --project "$root" --frozen --no-default-groups --group agents --group tools \
  --no-hashes --no-emit-project --format requirements-txt --output-file "$reqs" >/dev/null

uv pip install --quiet --requirements "$reqs" --target "$out" \
  --python-platform aarch64-manylinux_2_34 --python-version 3.12 --only-binary :all:

for pkg in agents tools validation; do
  rsync -a --exclude '__pycache__' "$root/src/$pkg" "$out/src/"
done
rsync -a --exclude '__pycache__' --exclude 'examples' "$root/src/ir" "$out/src/"
rsync -a --exclude 'README.md' "$root/policies" "$out/"
rsync -a "$root/config" "$out/"

cat > "$out/main.py" <<'EOF'
"""AgentCore Runtime entry point: runs agents.runtime (see src/agents/runtime.py)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from agents.runtime import create_app  # noqa: E402

app = create_app()

if __name__ == "__main__":
    app.run()
EOF

# Drop metadata that changes between builds, so unchanged code gives an unchanged zip hash.
find "$out" -name '__pycache__' -type d -prune -exec rm -rf {} +
find "$out" -name 'RECORD' -path '*.dist-info/*' -delete
find "$out" -exec touch -h -t 202001010000 {} +

echo "built $out ($(du -sh "$out" | cut -f1))"
