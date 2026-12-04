#!/usr/bin/env bash
# Semgrep SAST for Python, command injection, and shell scripts.
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

args=(
  scan
  --metrics=off
  --error
  --config p/python
  --config p/command-injection
  --exclude .git
  --exclude dist
  --exclude build
)

while read -r rule _; do
  [[ -z "$rule" || "$rule" == \#* ]] && continue
  args+=(--exclude-rule "$rule")
done < .semgrep-excluded-rules

hc_step "semgrep"
if hc_have semgrep; then
  semgrep "${args[@]}" .
else
  hc_docker_run "$HC_SEMGREP_IMAGE" semgrep "${args[@]}" .
fi
