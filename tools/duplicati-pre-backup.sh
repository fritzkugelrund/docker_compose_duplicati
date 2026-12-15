#!/bin/sh
# Runs inside the Duplicati container as --run-script-before-required. Asks the
# host to refresh permissions.facl/permissions.xattr over the dump-only ssh key.
# Any failure aborts the backup so no backup is made with stale permissions.
set -u

ssh_dir=${DUPLICATI_SSH_DIR:-/ssh-backup-credentials}
host=${DUPLICATI_SSH_HOST:-host-node1.bridge}
user=${DUPLICATI_SSH_USER:-ssh_backup}

if ! command -v ssh >/dev/null 2>&1; then
    echo "LOG:ERROR ssh client missing in the Duplicati image"
    exit 5
fi
if [ ! -f "$ssh_dir/dump_key" ] || [ ! -f "$ssh_dir/known_hosts" ]; then
    echo "LOG:ERROR missing $ssh_dir/dump_key or $ssh_dir/known_hosts"
    exit 5
fi

if output=$(ssh -i "$ssh_dir/dump_key" -o IdentitiesOnly=yes -o BatchMode=yes \
    -o UserKnownHostsFile="$ssh_dir/known_hosts" -o StrictHostKeyChecking=yes \
    -o ConnectTimeout=10 "$user@$host" 2>&1); then
    echo "LOG:INFO permission dump refreshed"
    exit 0
fi
echo "LOG:ERROR permission dump failed: $output"
exit 5
