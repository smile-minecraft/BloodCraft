#!/bin/sh
# Install the Blood toolchain pinned by scripts/toolchain.lock on macOS or Linux.
#
# The version comes from the repository lock file, so it cannot drift from
# workspace.blood and package.lock. The installer is the official script from
# anomalyco/blood at the pinned release commit; its SHA-256 is fixed here and
# the installer itself fetches the release archive and SHA256SUMS.txt and
# refuses to extract when the archive checksum does not match.
set -eu

root_dir=$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)
lock="$root_dir/scripts/toolchain.lock"

installer_commit=2d107f137191b2c89b36998034017627a48fbf34
installer_sha256=2e2c0e901fda87443130bc45e69678974c581a466e645b441b3dc0d0dfe44ab8

version=$(awk -F= '/^[[:space:]]*blood_version[[:space:]]*=/{gsub(/[[:space:]]/, "", $2); print $2; exit}' "$lock")
if [ -z "$version" ]; then
    echo "install-blood: no blood_version entry in scripts/toolchain.lock" >&2
    exit 1
fi

: "${HOME:?install-blood: HOME must be set}"
install_root="$HOME/.blood"
tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/blood-install.XXXXXX")
trap 'rm -rf "$tmp_dir"' EXIT INT TERM

installer_url="https://raw.githubusercontent.com/anomalyco/blood/${installer_commit}/tools/install/install.sh"
curl -fsSL --proto '=https' --tlsv1.2 --max-time 120 -o "$tmp_dir/install.sh" "$installer_url"

if command -v sha256sum >/dev/null 2>&1; then
    actual_sha256=$(sha256sum "$tmp_dir/install.sh" | awk '{print $1}')
else
    actual_sha256=$(shasum -a 256 "$tmp_dir/install.sh" | awk '{print $1}')
fi
if [ "$actual_sha256" != "$installer_sha256" ]; then
    echo "install-blood: installer checksum mismatch (got $actual_sha256, want $installer_sha256)" >&2
    exit 1
fi

sh "$tmp_dir/install.sh" --version "$version" --root "$install_root"

if [ -n "${GITHUB_PATH:-}" ]; then
    printf '%s\n' "$install_root/bin" >> "$GITHUB_PATH"
fi

# Check the installed binary without letting blood fall back to a download.
BLOOD_TOOLCHAIN=local "$install_root/bin/blood" -V
