#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this installer as root." >&2
    exit 1
fi

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
config_root=/etc/duplicati-backup
destination=/etc/duplicati-backup
tool_dir=/usr/local/lib/duplicati-backup
state_root=/var/lib/duplicati-backup
unit_dir=/etc/systemd/system

if [ ! -f "$project_dir/configs/manager.json" ]; then
    echo "Create and review configs/manager.json before installation." >&2
    exit 1
fi

for path in "$destination/guard" "$destination/configs" "$destination/compose.yaml" \
    "$tool_dir" "$unit_dir/duplicati.service" \
    "$unit_dir/duplicati-monitor.service" "$unit_dir/duplicati-monitor.timer" \
    "$unit_dir/duplicati-emergency.service"; do
    if [ -e "$path" ] || [ -L "$path" ]; then
        echo "Refusing to overwrite existing path: $path" >&2
        exit 1
    fi
done

for path in "$config_root" "$state_root"; do
    if [ -e "$path" ] || [ -L "$path" ]; then
        if [ -L "$path" ] || [ ! -d "$path" ] || [ "$(stat -c '%u:%a' "$path")" != "0:700" ]; then
            echo "Unsafe existing directory: $path" >&2
            exit 1
        fi
    else
        mkdir -m 700 "$path"
    fi
done

mkdir -m 700 "$destination/configs"
mkdir -m 755 "$tool_dir"
install -m 644 "$project_dir/compose.yaml" "$destination/compose.yaml"
install -m 600 "$project_dir/configs/compose.env" "$destination/configs/compose.env"
install -m 600 "$project_dir/configs/manager.json" "$destination/configs/manager.json"
for tool in duplicati_manager.py duplicati_rotation_api.py rotation_disk.py rotation_external.py \
    rotation_journal.py rotation_disk_journal.py rotation_manual.py rotation_source.py inspect_rotation_disk.py \
    prepare_rotation_disk.py backup_recovery_material.py; do
    install -m 644 "$project_dir/tools/$tool" "$tool_dir/$tool"
done
install -m 644 "$project_dir/configs/duplicati.service" "$unit_dir/duplicati.service"
install -m 644 "$project_dir/configs/duplicati-monitor.service" "$unit_dir/duplicati-monitor.service"
install -m 644 "$project_dir/configs/duplicati-monitor.timer" "$unit_dir/duplicati-monitor.timer"
install -m 644 "$project_dir/configs/duplicati-emergency.service" "$unit_dir/duplicati-emergency.service"
systemctl daemon-reload
echo "Installed guard and units. Nothing was enabled or started."
