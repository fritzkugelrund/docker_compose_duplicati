#!/bin/sh
# Sets up Duplicati SSH sources in three independent steps. Dry run by default;
# pass --apply to change anything. Does not reload sshd or restart containers.
#
#   --create-keys          generate the SFTP and dump-trigger key pairs
#   --install-on-duplicati install the private keys' companions (known_hosts and
#                          pre-backup script) into the credentials directory
#   --install-on-host      create ssh_backup, ACLs, sshd/sudoers snippets and the
#                          root dump wrapper on the machine running this step
#
# Usage: setup-ssh-backup.sh [--apply] [--credentials-dir DIR]
#            [--create-keys] [--install-on-duplicati [--ssh-host NAME]
#            [--scan-address ADDRESS]] [--install-on-host]
#
# The credentials directory defaults to DUPLICATI_SSH_CREDENTIALS_ROOT from
# configs/compose.env and holds sftp_key(.pub), dump_key(.pub), known_hosts and
# duplicati-pre-backup.sh. --install-on-host reads the two .pub files from it.
set -eu

apply=0
create_keys=0
install_duplicati=0
install_host=0
cred_dir=
ssh_name=host-node1.bridge
scan_address=
while [ "$#" -gt 0 ]; do
    case "$1" in
        --apply) apply=1 ;;
        --create-keys) create_keys=1 ;;
        --install-on-duplicati) install_duplicati=1 ;;
        --install-on-host) install_host=1 ;;
        --credentials-dir) cred_dir=${2:?missing value}; shift ;;
        --ssh-host) ssh_name=${2:?missing value}; shift ;;
        --scan-address) scan_address=${2:?missing value}; shift ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done

if [ $((create_keys + install_duplicati + install_host)) -eq 0 ]; then
    echo "Select at least one of --create-keys, --install-on-duplicati, --install-on-host." >&2
    exit 2
fi
if [ "$install_host" -eq 1 ] && [ "$apply" -eq 1 ] && [ "$(id -u)" -ne 0 ]; then
    echo "Run --install-on-host --apply as root." >&2
    exit 1
fi

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
if [ -z "$cred_dir" ] && [ -f "$project_dir/configs/compose.env" ]; then
    cred_dir=$(sed -n 's/^DUPLICATI_SSH_CREDENTIALS_ROOT=//p' "$project_dir/configs/compose.env" | tail -n 1)
fi
if [ -z "$cred_dir" ]; then
    echo "Set --credentials-dir or DUPLICATI_SSH_CREDENTIALS_ROOT in configs/compose.env." >&2
    exit 2
fi
sftp_key="$cred_dir/sftp_key.pub"
dump_key="$cred_dir/dump_key.pub"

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

ensure_cred_dir() {
    if [ ! -d "$cred_dir" ]; then run install -d -m 0700 "$cred_dir"; fi
}

create_keys() {
    echo "== Create keys in $cred_dir"
    ensure_cred_dir
    for name in sftp_key dump_key; do
        if [ -e "$cred_dir/$name" ] || [ -e "$cred_dir/$name.pub" ]; then
            echo "Refusing to overwrite existing $cred_dir/$name(.pub)" >&2
            exit 1
        fi
        run ssh-keygen -q -t ed25519 -N '' -C "duplicati-$name" -f "$cred_dir/$name"
    done
}

install_on_duplicati() {
    echo "== Install credentials for the Duplicati container in $cred_dir"
    ensure_cred_dir
    for name in sftp_key dump_key; do
        if [ "$apply" -eq 1 ] && [ ! -f "$cred_dir/$name" ]; then
            echo "Missing $cred_dir/$name (run --create-keys or copy the key)." >&2
            exit 1
        fi
    done
    run install -m 0755 "$project_dir/tools/duplicati-pre-backup.sh" "$cred_dir/duplicati-pre-backup.sh"
    if [ -n "$scan_address" ]; then
        echo "+ ssh-keyscan -t ed25519 $scan_address, recorded as $ssh_name"
        if [ "$apply" -eq 1 ]; then
            scanned=$(ssh-keyscan -t ed25519 "$scan_address" 2>/dev/null | sed "s/^[^ ]* /$ssh_name /")
            if [ -z "$scanned" ]; then
                echo "Could not read a host key from $scan_address." >&2
                exit 1
            fi
            if [ -f "$cred_dir/known_hosts" ] && grep -q "^$ssh_name " "$cred_dir/known_hosts"; then
                echo "$ssh_name already has an entry in known_hosts; not changing it." >&2
            else
                printf '%s\n' "$scanned" >>"$cred_dir/known_hosts"
                chmod 0644 "$cred_dir/known_hosts"
                echo "Recorded host key. Verify this fingerprint against the host (ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub):"
                printf '%s\n' "$scanned" | ssh-keygen -lf -
            fi
        fi
    elif [ ! -f "$cred_dir/known_hosts" ]; then
        echo "WARNING: no known_hosts yet; rerun with --scan-address or create it manually." >&2
    fi
    echo "Duplicati job: pre-script /ssh-backup-credentials/duplicati-pre-backup.sh (--run-script-before-required), SFTP key file /ssh-backup-credentials/sftp_key."
}

install_on_host() {
    if { [ ! -f "$sftp_key" ] || [ ! -f "$dump_key" ]; } && { [ "$apply" -eq 1 ] || [ "$create_keys" -eq 0 ]; }; then
        echo "Missing $sftp_key or $dump_key (copy the public keys or run --create-keys)." >&2
        exit 2
    fi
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
        "$from_opt" "$(cat "$sftp_key" 2>/dev/null || echo '<sftp_key.pub>')"
    printf '%scommand="sudo -n %s",restrict %s\n' \
        "$from_opt" "$wrapper" "$(cat "$dump_key" 2>/dev/null || echo '<dump_key.pub>')"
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
}

if [ "$create_keys" -eq 1 ]; then create_keys; fi
if [ "$install_duplicati" -eq 1 ]; then install_on_duplicati; fi
if [ "$install_host" -eq 1 ]; then install_on_host; fi
if [ "$apply" -eq 0 ]; then
    echo "Dry run only. Re-run with --apply after review and approval."
fi
