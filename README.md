# AD5X LAN Device Bridge (Unofficial)

> **Disclaimer:** This is an **unofficial community plugin** licensed under **GNU AGPL-3.0-or-later**. It is **not affiliated with, endorsed by, or supported by Zhejiang Flashforge 3D Technology Co., Ltd. or OrcaSlicer**.

A clean, standalone Python plugin for **OrcaSlicer v2.5+** that runs an independent local WebUI bridge at `http://127.0.0.1:8897` so OrcaSlicer's built-in **Device** tab can monitor and control a LAN-enabled AD5X printer without cloud login or proprietary desktop dependencies.

---

## Features

- **Overview:** Live camera stream toggle & LED switch, active print progress/layers/ETA + job thumbnail preview, `Pause` / `Resume` / 2-click `Cancel`, `Clear Ready` & `Clear Error`, Nozzle & Heatbed temperature controls, live Speed / Z-Offset / Part Fan / Chamber Fan steppers, XY/Z/Home & Extruder jog controls, and 4-slot IFS material/color configuration + `Load` / `Unload` / `Cancel`.
- **Files:** Browse `/gcodeList`, inspect `/gcodeThumb` previews, and start `/printGcode` prints with optional auto-leveling and 1-based tool-to-slot IFS mappings.
- **Settings & TCP Console:** Configure IP, Serial, CheckCode, and poll interval locally, inspect printer telemetry, and run direct TCP `:8899` G-code commands (`~M115`, `~M105`, `~M27`, `~M119`).

---

## Requirements

- **OrcaSlicer v2.5.0+** (with Python plugin support enabled)
- **AD5X** printer on the same private LAN with **LAN Mode** enabled on the touchscreen

---

## Installation (OrcaSlicer)

1. Open **OrcaSlicer** -> `File` -> `Plugins` -> **Install local plugin** and select `ad5x_lan_bridge.py`.
2. Enable the plugin and approve its requested permissions (`127.0.0.1` + threading).
3. In your own printer preset settings inside OrcaSlicer, set **Device UI (`print_host_webui`)** to:
   ```text
   http://127.0.0.1:8897
   ```
   *(Vendor printer/filament presets are intentionally not bundled; configure your own profile directly in OrcaSlicer.)*
4. Open the **Device** tab -> click **Open Connection Settings** -> enter:
   - **Printer IP** (from touchscreen Network / LAN Mode screen)
   - **Serial Number** (from printer About / Network screen)
   - **CheckCode** (8-character LAN access code shown under LAN Mode on the printer)
5. Click **Save & Connect**. When OrcaSlicer's security hook prompts for network access to your printer's LAN IP, approve it once.

---

## Standalone Mode (Optional)

You can also run the bridge directly with Python 3.12+ outside OrcaSlicer and open `http://127.0.0.1:8897` in any browser:

```bash
python ad5x_lan_bridge.py --serve
```

---

## Security & Hardware Safety

- The local HTTP server binds strictly to loopback (`127.0.0.1` / `localhost`) so only your local machine can access it.
- Heater, motion, extrusion, and print-control commands actuate physical 3D printer hardware immediately. Never leave a printer unattended while sending remote motion or heating commands. Provided **"AS IS"** without warranty under [LICENSE](./LICENSE).

---

## Credits & Legal

- License: **GNU AGPL-3.0-or-later** ([LICENSE](./LICENSE))
- Trademarks & Attributions: [NOTICE.md](./NOTICE.md)
- Wire protocol reference credit: [Parallel-7 / flashforge-api-docs](https://gitlab.com/parallel-7/flashforge-api-docs)
