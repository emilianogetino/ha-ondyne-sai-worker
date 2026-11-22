# Ondyne SAI RS-232 Worker for Home Assistant

Autonomous Home Assistant add-on with built-in **MQTT Discovery** for **Chloride Power Lan** UPS units based on the **Ondyne LP970707** controller board (`240134.006`) over RS-232 (1200 baud, 8N1, strict raw mode).

> **Disclaimer:** This project is shared **as-is**, with no warranty and **no ongoing support or maintenance**. GitHub Issues and Discussions are intentionally disabled. Feel free to fork and adapt it to your own setup.

## Features

- **100% Autonomous (MQTT Discovery):** Automatically creates the UPS device and 14 entities (3 binary sensors + 11 sensors) in Home Assistant without manual YAML packages or `command_line` scripts.
- **Hardware Auto-Detection:** Queries serial number (`0xE1`), ROM firmware (`0xD0`), and nominal VA rating (`0xCF`) once on startup, falling back gracefully to safe defaults.
- **Strict Raw RS-232 Polling:** Uses `termios` raw mode at 1200 baud (8N1) with dual silence timeouts, completing a full 10-command polling cycle in roughly 3 seconds.
- **Isolated Storage:** Atomic JSON cache stored exclusively inside the add-on private `/data/sai_cache.json` directory (no `/config` mount required).
- **Reliable Availability Handling:** Dynamic TTL and PUBACK-verified retained-message cleanup (`QoS 1`) prevent stale telemetry in Home Assistant when the UPS disconnects.
- **Configurable from the HA UI:** Customize MQTT base topic, discovery prefix, battery voltage range (`vbat_min` / `vbat_max`), load-to-watt factor, polling/diagnostic intervals, and hex serial debugging.

## Repository Structure

- `repository.yaml`: Home Assistant custom add-on repository descriptor.
- `ondyne_sai_worker/`: Complete add-on source (`ondyne_worker.py`, `config.yaml`, `build.yaml`, `Dockerfile`, `run.sh`, translations, icons, `DOCS.md`, `CHANGELOG.md`, and 13 unit tests in `test_ondyne_worker.py`).

## Installation

### Option A: Custom Repository in Home Assistant
1. Go to **Settings > Add-ons > Add-on Store**.
2. Click the top-right menu (**⋮**) > **Repositories**.
3. Add `https://github.com/emilianogetino/ha-ondyne-sai-worker`.
4. Install **Ondyne SAI RS-232 Worker**, configure your USB-RS232 adapter and MQTT credentials, and start the add-on.

### Option B: Local Add-on
1. Copy the `ondyne_sai_worker/` directory into `/addons/ondyne_sai_worker/` on your Home Assistant host.
2. Reload the Add-on Store and install it from the **Local add-ons** section.

## Configuration Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `device` | *(select)* | USB-RS232 serial device path (e.g. `/dev/serial/by-id/...`). |
| `mqtt_host` | `core-mosquitto` | MQTT broker hostname or IP. |
| `mqtt_port` | `1883` | MQTT broker TCP port. |
| `mqtt_user` | `null` | MQTT username. |
| `mqtt_password` | `null` | MQTT password. |
| `mqtt_base_topic` | `sai/chloride_ups` | Base topic (`<base>/atributos` and `<base>/status`). |
| `mqtt_discovery_prefix` | `homeassistant` | Home Assistant MQTT Discovery prefix. |
| `vbat_min` | `21.6` | Battery voltage (V) mapped to `0%`. |
| `vbat_max` | `27.5` | Battery voltage (V) mapped to `100%`. |
| `factor_potencia_w` | `45` | Estimated watts per `LOAD` (`0xE7`) unit. |
| `poll_interval` | `1` | Pause in seconds between RS-232 polling cycles. |
| `diagnostic_interval` | `60` | Interval in seconds for periodic log summaries. |
| `debug_serial` | `false` | Log raw TX/RX hexadecimal frames when enabled. |

## License

Licensed under the [MIT License](LICENSE).
