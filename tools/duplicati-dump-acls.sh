#!/bin/sh
# Root-only helper, run through a restricted sudoers rule by ssh_backup. It takes
# no arguments and writes permissions.facl and permissions.xattr into each
# configured top-level source directory. Paths in the dumps are relative, so
# restore them from inside the restored directory.
set -eu
umask 077

config=/etc/duplicati-backup/ssh-backup.conf
group=backup-read

if [ "$(id -u)" -ne 0 ]; then
    echo "Must run as root." >&2
    exit 1
fi
if [ "$#" -ne 0 ]; then
    echo "This command takes no arguments." >&2
    exit 2
fi
if [ -L "$config" ] || [ ! -f "$config" ] || [ "$(stat -c '%u' "$config")" -ne 0 ] \
    || [ $(( 0$(stat -c '%a' "$config") & 022 )) -ne 0 ]; then
    echo "Unsafe or missing $config" >&2
    exit 1
fi
DUMP_PATHS=
# shellcheck disable=SC1090
. "$config"
if [ -z "$DUMP_PATHS" ]; then
    echo "DUMP_PATHS is empty." >&2
    exit 1
fi

exec 9>/run/duplicati-dump-acls.lock
flock -n 9 || { echo "Another dump is running." >&2; exit 1; }

stage=$(mktemp -d /run/duplicati-dump-acls.XXXXXX)
tmp_facl=
tmp_xattr=
cleanup() { rm -f -- "$tmp_facl" "$tmp_xattr"; rm -rf -- "$stage"; }
trap cleanup EXIT

for dir in $DUMP_PATHS; do
    case "$dir" in
        /?*) ;;
        *) echo "Not an absolute path: $dir" >&2; exit 1 ;;
    esac
    if [ -L "$dir" ] || [ ! -d "$dir" ]; then
        echo "Not a real directory: $dir" >&2
        exit 1
    fi
    # Dump to a staging directory first so temporary files never appear in the dump.
    (cd -- "$dir" && getfacl -R -p -n . >"$stage/facl")
    (cd -- "$dir" && getfattr -R -h -d -m '^user\.' -e hex . >"$stage/xattr")
    tmp_facl=$(mktemp -- "$dir/.permissions.facl.XXXXXX")
    tmp_xattr=$(mktemp -- "$dir/.permissions.xattr.XXXXXX")
    cat -- "$stage/facl" >"$tmp_facl"
    cat -- "$stage/xattr" >"$tmp_xattr"
    chgrp "$group" -- "$tmp_facl" "$tmp_xattr"
    chmod 0640 -- "$tmp_facl" "$tmp_xattr"
    mv -f -- "$tmp_facl" "$dir/permissions.facl"
    mv -f -- "$tmp_xattr" "$dir/permissions.xattr"
    tmp_facl=
    tmp_xattr=
    echo "Wrote ACL and xattr dumps for $dir"
done
