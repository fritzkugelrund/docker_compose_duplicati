#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this installer as root." >&2
    exit 1
fi

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
destination=/etc/duplicati-guard
unit_dir=/etc/systemd/system

if [ ! -f "$project_dir/configs/guard.json" ]; then
    echo "Create and review configs/guard.json before installation." >&2
    exit 1
fi

for path in "$destination" "$unit_dir/duplicati.service" \
    "$unit_dir/duplicati-monitor.service" "$unit_dir/duplicati-monitor.timer" \
    "$unit_dir/duplicati-emergency.service"; do
    if [ -e "$path" ] || [ -L "$path" ]; then
        echo "Refusing to overwrite existing path: $path" >&2
        exit 1
    fi
done

mkdir -m 755 "$destination"
mkdir -m 755 "$destination/configs"
install -m 644 "$project_dir/compose.yaml" "$destination/compose.yaml"
install -m 600 "$project_dir/configs/compose.env" "$destination/configs/compose.env"
install -m 600 "$project_dir/configs/guard.json" "$destination/configs/guard.json"
install -m 644 "$project_dir/tools/duplicati_guard.py" "$destination/duplicati_guard.py"
install -m 644 "$project_dir/configs/duplicati.service" "$unit_dir/duplicati.service"
install -m 644 "$project_dir/configs/duplicati-monitor.service" "$unit_dir/duplicati-monitor.service"
install -m 644 "$project_dir/configs/duplicati-monitor.timer" "$unit_dir/duplicati-monitor.timer"
install -m 644 "$project_dir/configs/duplicati-emergency.service" "$unit_dir/duplicati-emergency.service"
systemctl daemon-reload
echo "Installed guard and units. Nothing was enabled or started."
