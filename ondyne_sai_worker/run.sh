#!/usr/bin/env sh

set -eu

mkdir -p /data

echo "Comprobando configuración del puerto serie:"

if [ -f /data/options.json ]; then
    DEVICE=$(python3 -c "import json; print(json.load(open('/data/options.json')).get('device') or '')")
else
    DEVICE=""
fi

if [ -n "$DEVICE" ] && [ -e "$DEVICE" ]; then
    echo "Puerto serie seleccionado:"
    ls -l "$DEVICE"
else
    echo "AVISO: No hay puerto serie seleccionado o no está disponible: $DEVICE"
fi

echo "Iniciando Worker Ondyne SAI 2.8.1 (Aislado en /data + MQTT Discovery)..."
exec python3 -u /ondyne_worker.py
