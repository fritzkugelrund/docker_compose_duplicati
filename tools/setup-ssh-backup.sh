#!/bin/sh
# Prepares the host for Duplicati SSH sources: ssh_backup user, read-only group
# ACLs, restricted sshd/sudoers snippets and the root ACL-dump wrapper.
# Dry run by default; pass --apply to change the system. Does not reload sshd.
#
# Usage: setup-ssh-backup.sh [--apply] --sftp-pubkey FILE --dump-pubkey FILE
set -eu

apply=0
sftp_key=
dump_key=
while [ "$#" -gt 0 ]; do
    case "$1" in
        --apply) apply=1 ;;
        --sftp-pubkey) sftp_key=${2:?missing value}; shift ;;
        --dump-pubkey) dump_key=${2:?missing value}; shift ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done

if [ -z "$sftp_key" ] || [ -z "$dump_key" ] || [ ! -f "$sftp_key" ] || [ ! -f "$dump_key" ]; then
    echo "Provide existing --sftp-pubkey and --dump-pubkey files (use two different keys)." >&2
    exit 2
fi
if [ "$apply" -eq 1 ] && [ "$(id -u)" -ne 0 ]; then
    echo "Run with --apply as root." >&2
    exit 1
fi

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
conf="$project_dir/configs/ssh-backup.conf"
if [ ! -f "$conf" ]; then
    echo "Create and review configs/ssh-backup.conf first." >&2
    exit 1
fi
READ_PATHS=
DUMP_PATHS=
ALLOWED_FROM=
# shellcheck disable=SC1090
. "$conf"
if [ -z "$READ_PATHS" ] || [ -z "$DUMP_PATHS" ]; then
    echo "READ_PATHS and DUMP_PATHS must be set." >&2
    exit 1
fi

user=ssh_backup
group=backup-read
home=/var/lib/ssh_backup
config_root=/etc/duplicati-backup
wrapper=/usr/local/sbin/duplicati-dump-acls
sudoers=/etc/sudoers.d/duplicati-ssh-backup
sshd_dropin=/etc/ssh/sshd_config.d/50-ssh-backup.conf
state_root=/var/lib/duplicati-backup
stamp=$(date +%Y%m%d-%H%M%S)

run() {
    echo "+ $*"
    if [ "$apply" -eq 1 ]; then "$@"; fi
}

write_file() { # path mode, content on stdin
    content=$(cat)
    echo "+ write $1 (mode $2):"
    printf '%s\n' "$content" | sed 's/^/    /'
    if [ "$apply" -eq 1 ]; then
        printf '%s\n' "$content" >"$1.tmp"
        chmod "$2" "$1.tmp"
        mv -f "$1.tmp" "$1"
    fi
}

for path in $READ_PATHS $DUMP_PATHS; do
    if [ -L "$path" ] || [ ! -d "$path" ]; then
        echo "Not a real directory: $path" >&2
        exit 1
    fi
done
for tool in setfacl getfacl getfattr visudo; do
    command -v "$tool" >/dev/null 2>&1 || { echo "Missing tool: $tool" >&2; exit 1; }
done
if ! grep -rqiE '^[[:space:]]*Subsystem[[:space:]]+sftp' /etc/ssh/sshd_config /etc/ssh/sshd_config.d 2>/dev/null; then
    echo "WARNING: no sftp Subsystem found in the sshd configuration." >&2
fi

echo "== Account"
getent group "$group" >/dev/null || run groupadd --system "$group"
getent passwd "$user" >/dev/null || run useradd --system --home-dir "$home" --create-home \
    --shell /bin/sh --gid "$group" "$user"
run install -d -m 0700 -o "$user" -g "$group" "$home/.ssh"

echo "== authorized_keys"
from_opt=
if [ -n "$ALLOWED_FROM" ]; then from_opt="from=\"$ALLOWED_FROM\","; fi
{
    printf '%sno-agent-forwarding,no-port-forwarding,no-pty,no-X11-forwarding %s\n' \
        "$from_opt" "$(cat "$sftp_key")"
    printf '%scommand="sudo -n %s",restrict %s\n' \
        "$from_opt" "$wrapper" "$(cat "$dump_key")"
} | write_file "$home/.ssh/authorized_keys" 0600
run chown "$user:$group" "$home/.ssh/authorized_keys"

echo "== sshd drop-in (validate with sshd -t, then reload manually)"
write_file "$sshd_dropin" 0644 <<EOF
Match User $user
    PasswordAuthentication no
    AuthenticationMethods publickey
    AllowTcpForwarding no
    X11Forwarding no
    PermitTTY no
    AllowAgentForwarding no
EOF

echo "== Wrapper and sudoers"
run install -d -m 0700 "$config_root"
run install -m 0600 "$conf" "$config_root/ssh-backup.conf"
run install -m 0755 "$project_dir/tools/duplicati-dump-acls.sh" "$wrapper"
write_file "$sudoers.new" 0440 <<EOF
$user ALL=(root) NOPASSWD: $wrapper
EOF
if [ "$apply" -eq 1 ]; then
    visudo -cf "$sudoers.new"
    mv -f "$sudoers.new" "$sudoers"
fi

echo "== Read-only ACLs (existing ACLs are saved first)"
run install -d -m 0700 "$state_root"
for path in $READ_PATHS; do
    safe=$(printf '%s' "$path" | tr '/' '_')
    echo "+ getfacl -R -p -n $path > $state_root/acl-before-$stamp$safe.facl"
    if [ "$apply" -eq 1 ]; then
        (cd -- "$path" && getfacl -R -p -n . >"$state_root/acl-before-$stamp$safe.facl")
    fi
    run setfacl -R -n -m "g:$group:rX" "$path"
    echo "+ find $path -type d -exec setfacl -n -d -m g:$group:rX {} +"
    if [ "$apply" -eq 1 ]; then
        find "$path" -type d -exec setfacl -n -d -m "g:$group:rX" {} +
    fi
done

if [ "$apply" -eq 1 ]; then
    echo "== Check: entries ssh_backup cannot read"
    for path in $READ_PATHS; do
        blocked=$(runuser -u "$user" -- find "$path" -not -readable -print 2>/dev/null | head -n 5)
        if [ -n "$blocked" ]; then
            echo "WARNING: unreadable under $path (the ACL mask may block backup-read), for example:"
            echo "$blocked"
        fi
    done
fi

if [ "$apply" -eq 0 ]; then
    echo "Dry run only. Re-run with --apply after review and approval."
fi
