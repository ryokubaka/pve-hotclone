#!/usr/bin/env bash
# Scan tracked files and PR commit range for leaked secrets with gitleaks.
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

run_gitleaks() {
  if hc_have gitleaks; then
    gitleaks "$@"
  else
    hc_docker_run "$HC_GITLEAKS_IMAGE" "$@"
  fi
}

hc_step "gitleaks: tracked files"
scan_dir="$(mktemp -d "${TMPDIR:-/tmp}/hc-gitleaks.XXXXXX")"
trap 'rm -rf "$scan_dir"' EXIT
git -c core.quotePath=false ls-files | while IFS= read -r f; do
  [[ -e "$f" || -L "$f" ]] && printf '%s\n' "$f"
done | tar -cf - -T - | tar -xf - -C "$scan_dir"

if hc_have gitleaks; then
  gitleaks dir --config .gitleaks.toml --redact --verbose --no-banner "$scan_dir"
else
  MSYS_NO_PATHCONV=1 docker run --rm \
    -v "$(hc_host_path "$scan_dir"):/scan" \
    -v "$(hc_host_path "$HC_ROOT/.gitleaks.toml"):/config.toml:ro" \
    "$HC_GITLEAKS_IMAGE" dir --config /config.toml --redact --verbose --no-banner /scan
fi

base="$(hc_diff_base)"
if [[ -n "$base" ]]; then
  hc_step "gitleaks: commits since $base"
  run_gitleaks git --config .gitleaks.toml --redact --verbose --no-banner --log-opts="$base..HEAD" .
fi
