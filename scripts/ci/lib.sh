# shellcheck shell=bash
# shellcheck disable=SC2034 # image variables are read by scripts sourcing this file
# Shared by scripts/ci/*.sh so GitHub Actions and local dev run the same commands.
set -euo pipefail

HC_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$HC_ROOT"

# Pinned container images used when a CLI tool is not installed on PATH.
HC_GITLEAKS_IMAGE="zricethezav/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f"
HC_SEMGREP_IMAGE="semgrep/semgrep:1.185.0@sha256:67518c174185a2043fdbed16c70631b79209499b3671178e7194379b48295a0d"

hc_step() {
  printf '\n== %s ==\n' "$*"
}

hc_have() {
  command -v "$1" >/dev/null 2>&1
}

hc_host_path() {
  if hc_have cygpath; then cygpath -w "$1"; else printf '%s' "$1"; fi
}

hc_docker_run() {
  local image="$1"
  shift
  hc_have docker || {
    echo "Needs either the tool on PATH or Docker to run $image" >&2
    exit 1
  }
  local workdir
  workdir="$(hc_host_path "$HC_ROOT")"
  MSYS_NO_PATHCONV=1 docker run --rm -v "$workdir:/src" -w /src "$image" "$@"
}

# Base commit for PR diffs; empty on default-branch pushes or local runs.
hc_diff_base() {
  local base=""
  if [[ -n "${CI_MERGE_REQUEST_DIFF_BASE_SHA:-}" ]]; then
    base="$CI_MERGE_REQUEST_DIFF_BASE_SHA"
  elif [[ -n "${GITHUB_BASE_REF:-}" ]]; then
    git fetch --quiet --depth=200 origin "$GITHUB_BASE_REF" 2>/dev/null || true
    base="$(git merge-base HEAD "origin/$GITHUB_BASE_REF" 2>/dev/null || true)"
  elif [[ -n "${HC_CI_DIFF_BASE:-}" ]]; then
    base="$HC_CI_DIFF_BASE"
  fi
  if [[ -n "$base" ]] && ! git cat-file -e "${base}^{commit}" 2>/dev/null; then
    git fetch --quiet --depth=200 origin "$base" 2>/dev/null || true
  fi
  printf '%s' "$base"
}
