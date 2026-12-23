#!/bin/sh
# Write a deterministic SHA256SUMS listing for every file under ROOT.
# usage: sha256sums.sh ROOT OUTPUT
# OUTPUT must live outside ROOT. Paths in the listing are relative to ROOT.
set -eu

root=${1:?usage: sha256sums.sh ROOT OUTPUT}
out=${2:?usage: sha256sums.sh ROOT OUTPUT}
if [ ! -d "$root" ]; then
    echo "sha256sums: $root is not a directory" >&2
    exit 1
fi

if command -v sha256sum >/dev/null 2>&1; then
    hash_tool=sha256sum
elif command -v shasum >/dev/null 2>&1; then
    hash_tool=shasum
else
    echo "sha256sums: neither sha256sum nor shasum is available" >&2
    exit 1
fi

out_dir=$(CDPATH='' cd -- "$(dirname -- "$out")" && pwd)
out_path="$out_dir/$(basename -- "$out")"
tmp_path="$out_path.tmp"
trap 'rm -f "$tmp_path"' EXIT INT TERM

(
    cd "$root"
    find . -type f -print | LC_ALL=C sort | while IFS= read -r file; do
        case "$file" in
            ./*) relative=${file#./} ;;
            *) relative=$file ;;
        esac
        if [ "$hash_tool" = sha256sum ]; then
            digest=$(sha256sum "$file" | awk '{print $1}')
        else
            digest=$(shasum -a 256 "$file" | awk '{print $1}')
        fi
        printf '%s  %s\n' "$digest" "$relative"
    done
) > "$tmp_path"

mv "$tmp_path" "$out_path"
trap - EXIT INT TERM
cat "$out_path"
