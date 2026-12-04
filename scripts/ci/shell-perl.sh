#!/usr/bin/env bash
# Validate shell scripts (sh/bash syntax + ShellCheck) and Perl scripts (syntax check).
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

hc_step "shell syntax check"
sh_files=(install.sh repair.sh uninstall.sh check.sh)
bash_files=(scripts/changelog-release.sh scripts/changelog-pr.sh scripts/pr-summary-should-replace.sh scripts/ci/*.sh)

for f in "${sh_files[@]}"; do
  sh -n "$f"
done
for f in "${bash_files[@]}"; do
  bash -n "$f"
done

hc_step "shellcheck"
if hc_have shellcheck; then
  shellcheck -x -S warning "${sh_files[@]}" "${bash_files[@]}"
else
  echo "shellcheck not installed on PATH; skipping locally (required in CI)" >&2
fi

hc_step "perl syntax check"
if hc_have perl; then
  # Provide lightweight stubs for Proxmox-only PVE::* modules so `perl -c`
  # validates our Perl syntax on standard Ubuntu CI runners.
  stub_dir="$(mktemp -d "${TMPDIR:-/tmp}/hc-perl-stubs.XXXXXX")"
  trap 'rm -rf "$stub_dir"' EXIT
  mkdir -p "$stub_dir/PVE"
  cat >"$stub_dir/JSON.pm" <<'PM'
package JSON;
use Exporter 'import';
our @EXPORT = qw(encode_json decode_json);
sub encode_json { "{}" }
sub decode_json { {} }
1;
PM
  cat >"$stub_dir/PVE/QemuServer.pm" <<'PM'
package PVE::QemuServer;
sub vm_start_nolock {}
1;
PM
  cat >"$stub_dir/PVE/Storage.pm" <<'PM'
package PVE::Storage;
sub config { {} }
1;
PM
  cat >"$stub_dir/PVE/RESTHandler.pm" <<'PM'
package PVE::RESTHandler;
sub register_method {}
1;
PM
  cat >"$stub_dir/PVE/RPCEnvironment.pm" <<'PM'
package PVE::RPCEnvironment;
sub get { bless {}, shift }
1;
PM
  cat >"$stub_dir/PVE/Tools.pm" <<'PM'
package PVE::Tools;
use Exporter 'import';
our @EXPORT_OK = qw(run_command);
sub run_command {}
1;
PM
  cat >"$stub_dir/PVE/JSONSchema.pm" <<'PM'
package PVE::JSONSchema;
use Exporter 'import';
our @EXPORT_OK = qw(get_standard_option);
sub get_standard_option { {} }
1;
PM
  perl -I"$stub_dir" -Iperl -c scripts/hotclone-start-incoming.pl
  perl -I"$stub_dir" -Iperl -c perl/PVE/API2/HotClone.pm
else
  echo "perl not installed on PATH; skipping locally (required in CI)" >&2
fi
