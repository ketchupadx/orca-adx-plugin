# SPDX-License-Identifier: AGPL-3.0-or-later
# /// script
# requires-python = ">=3.12"
#
# [tool.orcaslicer.plugin]
# name = "AD5X LAN Device Bridge (Unofficial)"
# description = "Unofficial local LAN bridge serving an independent WebUI + multi-client MJPEG camera relay + bed spool dryer + mobile view at http://127.0.0.1:8897 (HTTP :8898 + TCP :8899)."
# author = "Community Contributors"
# version = "1.3.0"
# type = "script"
# license = "AGPL-3.0-or-later"
# ///
"""AD5X LAN Device Bridge (Unofficial) -- Independent OrcaSlicer Device Tab UI.

Copyright (C) 2026 Community Contributors
Licensed under the GNU Affero General Public License v3.0 or later (AGPL-3.0-or-later).

This is an independent, clean-room community plugin implementing local LAN HTTP (:8898)
and TCP (:8899) interoperability protocols for compatible AD5X printers on a private LAN.
Not affiliated with, endorsed by, or sponsored by Zhejiang Flashforge 3D Technology Co., Ltd.
or OrcaSlicer.

Features:
  - Strictly loopback-only HTTP bridge (`127.0.0.1:8897`, compatible with
    `tailscale serve --bg 8897` for encrypted remote phone access)
  - Single-Upstream Multi-Client MJPEG Camera Relay (`/api/camera/stream`,
    `/api/camera/snapshot`, `/api/camera/status`) fanning out 1 printer camera
    slot to OrcaSlicer, multiple browser tabs, and mobile viewers
  - Timed Cancellable Bed Spool Dryer (`/api/dryer`) with idle_timeout keepalives
  - Mobile-Responsive Web View + Touchscreen UI Lock Toggle (`#btn-ui-lock`)

Usage:
  1. Install in OrcaSlicer via File -> Plugins -> Install local plugin.
  2. Enable the plugin and approve its requested permissions (`127.0.0.1` + threading).
  3. Set your printer profile's Device UI URL (`print_host_webui`) to `http://127.0.0.1:8897`.
  4. Open the Device tab -> Settings & Console -> enter your printer's LAN IP, Serial,
     and LAN CheckCode (found under LAN Mode on the printer touchscreen).
"""

import http.client
import http.server
import json
import os
import socket
import sys
import threading
import time
import urllib.parse

try:
    import orca
except ImportError:
    orca = None

_LOOPBACK_HOSTS = ("127.0.0.1", "localhost")

_DEFAULTS = {
    "ip": "",
    "serial": "",
    "check_code": "",
    "http_port": 8898,
    "tcp_port": 8899,
    "poll_interval_sec": 3.0,
    "bridge_host": "127.0.0.1",
    "bridge_port": 8897,
}


def _parse_cfg(raw_cfg: str | dict | None) -> dict:
    if isinstance(raw_cfg, dict):
        src = raw_cfg
    else:
        try:
            src = json.loads(raw_cfg or "{}")
        except Exception:
            src = {}
    if not isinstance(src, dict):
        src = {}
    out = dict(_DEFAULTS)
    for k in ("ip", "serial", "check_code"):
        if k in src and isinstance(src[k], str):
            out[k] = src[k].strip()
    if "bridge_host" in src and isinstance(src["bridge_host"], str):
        bh = src["bridge_host"].strip().lower()
        out["bridge_host"] = bh if bh in _LOOPBACK_HOSTS else "127.0.0.1"
    for k in ("http_port", "tcp_port", "bridge_port"):
        try:
            v = int(src[k])
            if 1 <= v <= 65535:
                out[k] = v
        except (KeyError, TypeError, ValueError):
            pass
    try:
        p = float(src["poll_interval_sec"])
        out["poll_interval_sec"] = max(1.0, min(60.0, p))
    except (KeyError, TypeError, ValueError):
        pass
    return out


# ---------------------------------------------------------------------------
# Direct LAN Client (HTTP :8898 + TCP :8899)
# ---------------------------------------------------------------------------

class AD5XClient:
    """Thread-safe direct-LAN client using http.client (bypasses system HTTP_PROXY)."""

    def __init__(self, ip: str, serial: str, check_code: str, http_port: int = 8898, tcp_port: int = 8899):
        self.ip = str(ip or "").strip()
        self.serial = str(serial or "").strip()
        self.check_code = str(check_code or "").strip()
        self.http_port = int(http_port)
        self.tcp_port = int(tcp_port)

    def is_configured(self) -> bool:
        return bool(self.ip and self.serial and self.check_code)

    def _post(self, endpoint: str, extra: dict | None = None, timeout: float = 4.0) -> dict:
        if not self.is_configured():
            return {
                "code": -2,
                "message": "Printer not configured. Open Settings to enter IP, Serial, and CheckCode.",
            }
        body_dict = {
            "serialNumber": self.serial,
            "checkCode": self.check_code,
        }
        if extra:
            body_dict.update(extra)
        payload = json.dumps(body_dict).encode("utf-8")
        conn = http.client.HTTPConnection(self.ip, self.http_port, timeout=timeout)
        try:
            conn.request(
                "POST",
                endpoint,
                body=payload,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            if resp.status >= 400:
                return {"code": -resp.status, "message": f"HTTP {resp.status}: {raw.strip()}"}
            return json.loads(raw) if raw.strip() else {"code": -1, "message": "Empty reply"}
        finally:
            conn.close()

    def get_detail(self) -> dict:
        return self._post("/detail")

    def get_product(self) -> dict:
        return self._post("/product")

    def list_files(self) -> dict:
        return self._post("/gcodeList", timeout=6.0)

    def get_thumb(self, filename: str) -> dict:
        return self._post("/gcodeThumb", {"fileName": str(filename)}, timeout=6.0)

    def send_control(self, cmd: str, args: dict | None = None) -> dict:
        pl = {"cmd": cmd}
        if args is not None:
            pl["args"] = args
        return self._post("/control", {"payload": pl})

    def set_light(self, on: bool) -> dict:
        return self.send_control("lightControl_cmd", {"status": "open" if on else "close"})

    def job_action(self, action: str) -> dict:
        if action not in ("pause", "continue", "cancel"):
            return {"code": -1, "message": f"Invalid job action: {action}"}
        return self.send_control("jobCtl_cmd", {"jobID": "", "action": action})

    def set_temps(self, nozzle: int = -200, bed: int = -200) -> dict:
        args = {}
        if nozzle != -200:
            args["rightNozzle"] = int(nozzle)
        if bed != -200:
            args["platform"] = int(bed)
        if not args:
            return {"code": 0, "message": "No temperature change requested"}
        return self.send_control("temperatureCtl_cmd", args)

    def set_print_ctrl(
        self,
        speed: int = -200,
        z_offset: float = -200.0,
        cooling_fan: int = -200,
        chamber_fan: int = -200,
    ) -> dict:
        return self.send_control(
            "printerCtl_cmd",
            {
                "speed": int(speed),
                "zAxisCompensation": float(z_offset),
                "coolingFan": int(cooling_fan),
                "chamberFan": int(chamber_fan),
            },
        )

    def home_all(self) -> dict:
        return self.send_control("homingCtrl_cmd")

    def jog_axis(self, axis: str, delta: float) -> dict:
        axis_l = str(axis).lower()
        if axis_l not in ("x", "y", "z"):
            return {"code": -1, "message": f"Invalid axis: {axis}"}
        return self.send_control("moveCtrl_cmd", {"axis": axis_l, "delta": float(delta)})

    def extrude(self, delta: float) -> dict:
        return self.send_control("extrudeCtrl_cmd", {"axis": "e", "delta": float(delta)})

    def ifs_action(self, slot: int, action: int) -> dict:
        act = int(action)
        target_slot = 0 if act == 2 else int(slot)
        return self.send_control("ms_cmd", {"slot": target_slot, "action": act})

    def ifs_config(self, slot: int, material: str, rgb_hex: str) -> dict:
        clean_rgb = str(rgb_hex).strip().lstrip("#").upper() or "FFFFFF"
        return self.send_control(
            "msConfig_cmd",
            {"slot": int(slot), "mt": str(material).strip() or "PETG", "rgb": clean_rgb},
        )

    def clear_platform(self) -> dict:
        return self.send_control("stateCtrl_cmd", {"action": "setClearPlatform"})

    def clear_error(self, error_code: str) -> dict:
        return self.send_control(
            "errorCodeCtrl_cmd",
            {"action": "clearErrorCode", "errorCode": str(error_code).strip()},
        )

    def set_stream(self, on: bool) -> dict:
        return self.send_control("streamCtrl_cmd", {"action": "open" if on else "close"})

    def print_file(
        self,
        filename: str,
        leveling: bool = True,
        flow_calibration: bool = False,
        use_matl_station: bool = False,
        gcode_tool_cnt: int = 0,
        material_mappings: list | None = None,
    ) -> dict:
        extra = {
            "fileName": str(filename),
            "levelingBeforePrint": bool(leveling),
        }
        if use_matl_station or material_mappings:
            extra.update(
                {
                    "flowCalibration": bool(flow_calibration),
                    "firstLayerInspection": False,
                    "timeLapseVideo": False,
                    "useMatlStation": bool(use_matl_station),
                    "gcodeToolCnt": int(gcode_tool_cnt),
                    "materialMappings": list(material_mappings or []),
                }
            )
        return self._post("/printGcode", extra, timeout=6.0)

    def send_tcp_gcode(self, cmd_line: str, timeout: float = 4.0) -> str:
        if not self.ip:
            return "Printer not configured. Open Settings to enter Printer IP."
        text = str(cmd_line).strip()
        if not text:
            return ""
        if not text.startswith("~") and text[0].upper() in ("M", "G"):
            text = "~" + text
        s = socket.create_connection((self.ip, self.tcp_port), timeout=timeout)
        try:
            s.settimeout(timeout)
            s.sendall((text + "\r\n").encode("utf-8"))
            chunks = []
            while True:
                try:
                    data = s.recv(4096)
                except socket.timeout:
                    break
                if not data:
                    break
                chunks.append(data)
                if b"ok" in data.lower():
                    break
            return b"".join(chunks).decode("utf-8", errors="replace").strip()
        finally:
            s.close()


# ---------------------------------------------------------------------------
# Clean-Room Independent Device WebUI (Original Slate / Sky-Blue Theme)
# ---------------------------------------------------------------------------

_DEVICE_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="theme-color" content="#0f172a">
<title>AD5X LAN Bridge (Unofficial)</title>
<style>
  :root {
    --bg: #0f172a;
    --surface: #1e293b;
    --surface-2: #263349;
    --border: #334155;
    --accent: #0ea5e9;
    --accent-hover: #0284c7;
    --ok: #10b981;
    --warn: #f59e0b;
    --danger: #ef4444;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --mono: "JetBrains Mono", "Cascadia Mono", Consolas, monospace;
    --sans: "Inter", "Segoe UI", system-ui, -apple-system, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; height: 100%;
    background: var(--bg); color: var(--text);
    font: 13px/1.45 var(--sans);
    overflow-x: hidden;
  }
  button, input, select { touch-action: manipulation; }
  .shell {
    min-height: 100vh;
    display: flex;
    flex-direction: column;
  }
  /* Top Navigation Header */
  .topbar {
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    padding: 10px 18px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .brand-group {
    display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
  }
  .brand-title {
    font-size: 15px; font-weight: 700; display: flex; align-items: center; gap: 8px;
  }
  .badge {
    font-size: 10px; font-weight: 700; letter-spacing: 0.4px;
    padding: 2px 7px; border-radius: 999px;
    background: rgba(14,165,233,0.16); color: var(--accent);
    border: 1px solid rgba(14,165,233,0.35);
  }
  .status-pill {
    display: flex; align-items: center; gap: 8px;
    background: var(--surface-2); border: 1px solid var(--border);
    border-radius: 999px; padding: 4px 12px; font-size: 12px;
  }
  .dot {
    width: 9px; height: 9px; border-radius: 50%; background: var(--muted); display: inline-block;
  }
  .dot.ready { background: var(--ok); }
  .dot.printing { background: var(--accent); box-shadow: 0 0 8px var(--accent); }
  .dot.paused { background: var(--warn); }
  .dot.err { background: var(--danger); }

  .tabs { display: flex; align-items: center; gap: 6px; }
  .tab-btn {
    background: transparent; color: var(--muted); border: 1px solid transparent;
    border-radius: 7px; padding: 6px 12px; font-weight: 600; cursor: pointer; font-size: 12.5px;
  }
  .tab-btn:hover { background: var(--surface-2); color: var(--text); }
  .tab-btn.active {
    background: rgba(14,165,233,0.16); color: var(--accent);
    border-color: rgba(14,165,233,0.45);
  }
  .hdr-right { display: flex; align-items: center; gap: 8px; }
  #toast {
    font-size: 11.5px; font-family: var(--mono); color: var(--muted);
    max-width: 240px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .lock-btn {
    padding: 4px 9px; font-size: 11.5px; border-radius: 6px; font-weight: 700;
    border: 1px solid var(--border); background: var(--surface-2); color: var(--text);
    white-space: nowrap;
  }
  .lock-btn.locked {
    border-color: var(--warn); color: #fcd34d; background: rgba(245,158,11,0.16);
  }
  .lock-banner {
    display: none; align-items: center; justify-content: space-between; gap: 8px;
    padding: 8px 12px; border-radius: 8px; border: 1px solid rgba(245,158,11,0.6);
    background: rgba(245,158,11,0.12); color: #fcd34d; font-size: 12px; font-weight: 600;
    flex-wrap: wrap;
  }
  body.ui-locked .lock-banner { display: flex; }
  body.ui-locked button:disabled,
  body.ui-locked input:disabled,
  body.ui-locked select:disabled {
    opacity: 0.45; cursor: not-allowed;
  }

  /* Main Container */
  .content {
    flex: 1; padding: 16px 18px;
    max-width: 1480px; width: 100%; margin: 0 auto;
    display: flex; flex-direction: column; gap: 14px;
  }
  .setup-banner {
    display: none;
    background: rgba(14,165,233,0.12);
    border: 1px solid rgba(14,165,233,0.45);
    border-radius: 10px;
    padding: 14px 16px;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
  }
  .setup-banner.show { display: flex; }

  .view { display: none; flex-direction: column; gap: 14px; }
  .view.active { display: flex; }

  .grid-2 {
    display: grid;
    grid-template-columns: minmax(340px, 1.05fr) minmax(360px, 1fr);
    gap: 14px;
    align-items: stretch;
  }
  @media (max-width: 900px) { .grid-2 { grid-template-columns: 1fr; } }

  .col-stack { display: flex; flex-direction: column; gap: 14px; }
  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px;
    display: flex; flex-direction: column; gap: 11px;
  }
  .card-hdr {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    font-size: 13.5px; font-weight: 700;
    padding-bottom: 8px; border-bottom: 1px solid var(--border);
  }
  .row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

  button {
    background: var(--surface-2); color: var(--text);
    border: 1px solid var(--border); border-radius: 7px;
    padding: 6px 11px; font: 600 12px var(--sans); cursor: pointer;
  }
  button:hover { border-color: var(--accent); background: #2d3d57; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #082f49; font-weight: 700; }
  button.primary:hover { background: var(--accent-hover); border-color: var(--accent-hover); color: #fff; }
  button.warn { border-color: rgba(245,158,11,0.55); color: #fcd34d; }
  button.danger { border-color: rgba(239,68,68,0.6); color: #fca5a5; }
  button.danger:hover { background: rgba(239,68,68,0.18); }
  button.xs { padding: 4px 8px; font-size: 11.5px; border-radius: 6px; }
  button.on { border-color: var(--accent); color: var(--accent); background: rgba(14,165,233,0.14); }

  input[type=text], input[type=password], input[type=number], select {
    background: #0b1220; color: var(--text);
    border: 1px solid var(--border); border-radius: 6px;
    padding: 5px 8px; font: 12px var(--mono);
  }
  select { font-family: var(--sans); cursor: pointer; }
  .dry-banner {
    display: none; flex-direction: column; gap: 6px; padding: 8px 10px;
    border: 1px solid rgba(245,158,11,0.55); border-radius: 8px;
    background: rgba(245,158,11,0.10);
  }
  .dry-banner.show { display: flex; }
  .dry-banner.ended { border-color: var(--border); background: #162032; }
  .dry-track {
    height: 6px; border-radius: 999px; background: #0b1220;
    border: 1px solid var(--border); overflow: hidden;
  }
  .dry-bar { height: 100%; background: var(--warn); width: 0%; transition: width 0.3s; }
  input[type=color] {
    width: 32px; height: 26px; padding: 1px; background: #0b1220;
    border: 1px solid var(--border); border-radius: 5px; cursor: pointer;
  }

  /* Camera */
  .cam-frame {
    position: relative; aspect-ratio: 16/9; background: #090e1a;
    border: 1px solid var(--border); border-radius: 8px; overflow: hidden;
    display: flex; align-items: center; justify-content: center; color: var(--muted);
  }
  .cam-frame img { width: 100%; height: 100%; object-fit: contain; display: none; }
  .cam-controls {
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
  }

  /* Job Status */
  .job-row { display: flex; gap: 12px; align-items: center; }
  .thumb-box {
    width: 84px; height: 84px; flex: 0 0 84px; border-radius: 8px;
    background: #0b1220; border: 1px solid var(--border);
    display: flex; align-items: center; justify-content: center; overflow: hidden;
  }
  .thumb-box img { width: 100%; height: 100%; object-fit: contain; display: none; }
  .prog-track {
    height: 8px; background: #0b1220; border: 1px solid var(--border);
    border-radius: 999px; overflow: hidden; margin: 7px 0;
  }
  .prog-fill {
    height: 100%; width: 0%;
    background: linear-gradient(90deg, var(--accent), var(--ok));
    transition: width 0.25s ease;
  }
  .metrics {
    display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 4px 12px; font-size: 12px; color: var(--muted);
  }
  .metrics b { color: var(--text); font-family: var(--mono); }

  /* Controls */
  .kv-row {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 7px 10px; background: #162032; border: 1px solid var(--border); border-radius: 8px;
    flex-wrap: wrap;
  }
  .kv-lbl { font-weight: 600; color: var(--text); min-width: 86px; }
  .mono-val { font-family: var(--mono); font-size: 12px; color: var(--accent); }
  .stepper {
    display: inline-flex; align-items: center; background: #0b1220;
    border: 1px solid var(--border); border-radius: 6px; overflow: hidden;
  }
  .stepper button { border: 0; border-radius: 0; padding: 4px 9px; background: transparent; }
  .stepper span {
    min-width: 54px; text-align: center; font: 700 12px var(--mono); padding: 0 6px;
  }

  /* Directional Motion Pad (Clean Grid Layout) */
  .motion-grid {
    display: flex; align-items: center; justify-content: space-around;
    gap: 14px; flex-wrap: wrap;
    padding: 10px; background: #162032; border: 1px solid var(--border); border-radius: 8px;
  }
  .dpad-box { display: flex; flex-direction: column; align-items: center; gap: 8px; }
  .dpad {
    display: grid; grid-template-columns: repeat(3, 46px); grid-template-rows: repeat(3, 38px); gap: 5px;
  }
  .dpad button { padding: 0; font-size: 12px; display: flex; align-items: center; justify-content: center; }
  .axis-col { display: flex; flex-direction: column; align-items: center; gap: 6px; }
  .axis-stack {
    display: flex; flex-direction: column; border: 1px solid var(--border);
    border-radius: 8px; overflow: hidden; background: #0b1220; width: 60px;
  }
  .axis-stack button { border: 0; border-radius: 0; padding: 9px 0; }
  .axis-mid {
    text-align: center; font: 700 11px var(--mono); color: var(--muted);
    padding: 4px 0; border-top: 1px solid var(--border); border-bottom: 1px solid var(--border);
  }

  /* 4-Slot Filament Station */
  .ifs-grid {
    display: grid; grid-template-columns: repeat(4, minmax(185px, 1fr)); gap: 10px;
  }
  @media (max-width: 920px) { .ifs-grid { grid-template-columns: repeat(2, 1fr); } }
  @media (max-width: 480px) { .ifs-grid { grid-template-columns: 1fr; } }
  .files-split {
    display: grid; grid-template-columns: 1fr 190px; gap: 12px; align-items: start;
  }
  @media (max-width: 820px) {
    .files-split { grid-template-columns: 1fr; }
    .topbar {
      position: sticky; top: 0; z-index: 20;
      padding: 8px 10px; gap: 8px;
    }
    .brand-group { width: 100%; justify-content: space-between; gap: 6px; }
    .tabs { width: 100%; }
    .tab-btn { flex: 1; text-align: center; padding: 7px 6px; min-height: 36px; font-size: 12px; }
    .hdr-right { width: 100%; justify-content: space-between; }
    .content { padding: 10px; }
  }
  @media (max-width: 560px) {
    button:not(.xs):not(.lock-btn) { min-height: 34px; }
    button.xs { min-height: 30px; padding: 4px 9px; }
    input[type=text], input[type=password], input[type=number], select { min-height: 32px; }
  }
  .slot-card {
    background: #162032; border: 1px solid var(--border); border-radius: 8px;
    padding: 10px; display: flex; flex-direction: column; gap: 8px;
  }
  .slot-card.active { border-color: var(--accent); box-shadow: inset 0 0 0 1px rgba(14,165,233,0.35); }
  .slot-edit { display: none; gap: 5px; align-items: center; }
  .slot-edit.open { display: flex; }

  table { width: 100%; border-collapse: collapse; }
  th, td {
    text-align: left; padding: 7px 9px; border-bottom: 1px solid var(--border);
    font-size: 12px;
  }
  th { color: var(--muted); font-weight: 600; }
  pre.console {
    margin: 0; padding: 10px; border-radius: 8px; background: #090e1a;
    border: 1px solid var(--border); font: 11.5px/1.4 var(--mono);
    color: #bae6fd; max-height: 220px; overflow: auto; white-space: pre-wrap;
  }
  footer.disclaimer {
    border-top: 1px solid var(--border);
    background: var(--surface);
    color: var(--muted);
    font-size: 11px;
    padding: 8px 18px;
    text-align: center;
  }
</style>
</head>
<body>
<div class="shell">
  <header class="topbar">
    <div class="brand-group">
      <div class="brand-title">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="var(--accent)" stroke-width="2">
          <rect x="3" y="3" width="18" height="18" rx="3"/><path d="M7 16h10M12 7v6m-3-3l3-3 3 3"/>
        </svg>
        <span>AD5X LAN Bridge</span>
        <span class="badge">UNOFFICIAL</span>
      </div>
      <div class="status-pill">
        <span id="top-dot" class="dot"></span>
        <b id="top-status">Not Configured</b>
        <span id="top-meta" style="color:var(--muted);font-family:var(--mono)"></span>
      </div>
    </div>

    <nav class="tabs">
      <button class="tab-btn active" data-view="overview">Overview</button>
      <button class="tab-btn" data-view="files">Files</button>
      <button class="tab-btn" data-view="settings">Settings &amp; Console</button>
    </nav>

    <div class="hdr-right">
      <span id="toast">Ready</span>
      <button id="btn-ui-lock" class="lock-btn" title="Lock controls against accidental touches">&#128275; Lock UI</button>
      <button id="btn-sync" class="xs">Sync</button>
    </div>
  </header>

  <main class="content">
    <div id="lock-banner" class="lock-banner">
      <span>&#128274; Controls Locked (View-Only Mode)</span>
      <span style="font-size:11px;font-weight:400">Tap the Locked button twice to unlock</span>
    </div>
    <div id="setup-banner" class="setup-banner">
      <div>
        <div style="font-weight:700;font-size:13.5px;margin-bottom:2px">Printer connection not configured</div>
        <div style="color:var(--muted);font-size:12px">
          Enable <b>LAN Mode</b> on your printer's touchscreen, then enter its LAN IP, Serial Number, and 8-character CheckCode in <b>Settings &amp; Console</b>.
        </div>
      </div>
      <button id="btn-go-settings" class="primary">Open Connection Settings</button>
    </div>

    <!-- OVERVIEW TAB -->
    <section id="view-overview" class="view active">
      <div class="grid-2">
        <div class="col-stack">
          <div class="card">
            <div class="card-hdr">
              <span>Camera Feed</span>
              <span id="cam-state" style="font-size:11px;color:var(--muted);font-family:var(--mono)">Idle</span>
            </div>
            <div class="cam-frame">
              <img id="cam-img" alt="Printer Camera Stream">
              <div id="cam-empty" style="text-align:center">No Active Stream</div>
            </div>
            <div class="cam-controls">
              <div class="row">
                <button id="btn-cam-on" class="xs">Stream On</button>
                <button id="btn-cam-off" class="xs">Stream Off</button>
              </div>
              <button id="btn-light" class="xs">LED: Off</button>
            </div>
          </div>

          <div class="card" style="flex:1">
            <div class="card-hdr">
              <span>Print Job Status</span>
              <span id="error-badge" style="color:var(--danger);font-size:11px;font-family:var(--mono)"></span>
            </div>
            <div class="job-row">
              <div class="thumb-box">
                <img id="job-thumb" alt="Job Thumbnail">
                <span id="job-thumb-none" style="color:var(--muted);font-size:11px">No Thumb</span>
              </div>
              <div style="flex:1;min-width:0">
                <div id="job-name" style="font-weight:700;word-break:break-all">Idle</div>
                <div class="prog-track"><div id="job-prog" class="prog-fill"></div></div>
                <div class="metrics">
                  <span>Progress: <b id="job-pct">0.0%</b></span>
                  <span>Layer: <b id="job-layers">0 / 0</b></span>
                  <span>Elapsed: <b id="job-elapsed">0m</b></span>
                  <span>Remaining: <b id="job-eta">0m</b></span>
                </div>
              </div>
            </div>
            <div class="row" style="margin-top:auto">
              <button id="btn-pause" class="warn">Pause</button>
              <button id="btn-resume" class="primary">Resume</button>
              <button id="btn-cancel" class="danger">Cancel</button>
              <button id="btn-clear-plat">Clear Ready</button>
              <button id="btn-clear-err" class="danger" style="display:none">Clear Error</button>
            </div>
          </div>
        </div>

        <div class="card">
          <div class="card-hdr">
            <span>Thermal &amp; Motion Control</span>
            <span id="nozzle-badge" style="font-size:11px;color:var(--muted);font-family:var(--mono)">0.4mm</span>
          </div>

          <div class="kv-row">
            <span class="kv-lbl">Nozzle</span>
            <span class="mono-val"><span id="t-noz">--</span> / <span id="t-noz-tgt">0</span> &deg;C</span>
            <div class="row">
              <input type="number" id="in-noz" value="240" min="0" max="300" style="width:62px">
              <button id="btn-set-noz" class="xs primary">Set</button>
              <button id="btn-off-noz" class="xs">Off</button>
            </div>
          </div>

          <div class="kv-row">
            <span class="kv-lbl">Heatbed</span>
            <span class="mono-val"><span id="t-bed">--</span> / <span id="t-bed-tgt">0</span> &deg;C</span>
            <div class="row">
              <input type="number" id="in-bed" value="70" min="0" max="110" style="width:62px">
              <button id="btn-set-bed" class="xs primary">Set</button>
              <button id="btn-off-bed" class="xs">Off</button>
            </div>
          </div>

          <div class="kv-row">
            <span class="kv-lbl">Quick Temps</span>
            <div class="row">
              <button class="xs" data-preset="210,60">PLA 210/60</button>
              <button class="xs" data-preset="245,70">PETG 245/70</button>
              <button class="xs danger" data-preset="0,0">Cooldown</button>
            </div>
          </div>

          <div class="kv-row">
            <span class="kv-lbl">Spool Dry</span>
            <div class="row">
              <select id="dry-preset" title="Filament drying preset">
                <option value="PETG|65" selected>PETG 65&deg;C</option>
                <option value="PLA|50">PLA 50&deg;C</option>
                <option value="TPU|55">TPU 55&deg;C</option>
                <option value="ABS/ASA|80">ABS/ASA 80&deg;C</option>
                <option value="PA/Nylon|85">PA/Nylon 85&deg;C</option>
                <option value="Custom|">Custom</option>
              </select>
              <input type="number" id="dry-temp" value="65" min="35" max="100" step="1" style="width:54px" title="Bed temp">
              <span style="color:var(--muted);font-size:11px">&deg;C</span>
              <input type="number" id="dry-hours" value="4" min="0.5" max="12" step="0.5" style="width:50px" title="Drying hours">
              <span style="color:var(--muted);font-size:11px">h</span>
              <button id="btn-dry-start" class="xs primary">Dry Bed</button>
            </div>
          </div>

          <div id="dry-banner" class="dry-banner">
            <div class="row" style="justify-content:space-between">
              <span id="dry-text" style="font-size:12px;font-weight:600">Idle</span>
              <div class="row">
                <button id="btn-dry-ext" class="xs">+1h</button>
                <button id="btn-dry-cancel" class="xs danger">&#10006; Cancel</button>
              </div>
            </div>
            <div class="dry-track"><div id="dry-prog" class="dry-bar"></div></div>
          </div>

          <div class="kv-row">
            <div class="row">
              <span class="kv-lbl" style="min-width:54px">Speed</span>
              <div class="stepper">
                <button id="sp-dec">-</button><span id="val-speed">100%</span><button id="sp-inc">+</button>
              </div>
            </div>
            <div class="row">
              <span style="color:var(--muted);font-size:12px">Z-Offset</span>
              <div class="stepper">
                <button id="z-dec">-</button><span id="val-zoff">0.00</span><button id="z-inc">+</button>
              </div>
            </div>
          </div>

          <div class="kv-row">
            <div class="row">
              <span class="kv-lbl" style="min-width:54px">Part Fan</span>
              <div class="stepper">
                <button id="cfan-dec">-</button><span id="val-cfan">0%</span><button id="cfan-inc">+</button>
              </div>
            </div>
            <div class="row">
              <span style="color:var(--muted);font-size:12px">Chamber</span>
              <div class="stepper">
                <button id="chfan-dec">-</button><span id="val-chfan">0%</span><button id="chfan-inc">+</button>
              </div>
            </div>
          </div>

          <div class="motion-grid">
            <div class="axis-col">
              <span style="font-size:11px;color:var(--muted);font-weight:600">Bed Z</span>
              <div class="axis-stack">
                <button data-jog="z,1">Z+</button>
                <div class="axis-mid">Z</div>
                <button data-jog="z,-1">Z-</button>
              </div>
            </div>

            <div class="dpad-box">
              <div class="dpad">
                <span></span><button data-jog="y,1">+Y</button><span></span>
                <button data-jog="x,-1">-X</button><button id="btn-home" class="primary">HOME</button><button data-jog="x,1">+X</button>
                <span></span><button data-jog="y,-1">-Y</button><span></span>
              </div>
              <div class="row">
                <button class="xs" data-step="1">1mm</button>
                <button class="xs on" data-step="10">10mm</button>
                <button class="xs" data-step="25">25mm</button>
              </div>
            </div>

            <div class="axis-col">
              <span style="font-size:11px;color:var(--muted);font-weight:600">Extruder</span>
              <div class="axis-stack">
                <button data-ext="-10">Retract</button>
                <div class="axis-mid">E 10mm</div>
                <button data-ext="10">Extrude</button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr">
          <span>Multi-Slot Filament Station (IFS)</span>
          <span id="ifs-status" style="font-size:12px;color:var(--muted);font-family:var(--mono)">Idle</span>
        </div>
        <div class="ifs-grid" id="ifs-grid"></div>
      </div>
    </section>

    <!-- FILES TAB -->
    <section id="view-files" class="view">
      <div class="card">
        <div class="card-hdr">
          <span>Printer Storage (/gcodeList)</span>
          <div class="row">
            <label style="font-weight:400;font-size:12px"><input type="checkbox" id="chk-level" checked> Level before print</label>
            <button id="btn-files-refresh" class="primary xs">Refresh Files</button>
          </div>
        </div>
        <div class="files-split">
          <div style="overflow-x:auto">
            <table>
              <thead><tr><th>File Name</th><th>Est. Time</th><th>Tools / Weight</th><th>Actions</th></tr></thead>
              <tbody id="files-body"><tr><td colspan="4" style="color:var(--muted)">No files loaded yet.</td></tr></tbody>
            </table>
          </div>
          <div class="card" style="padding:10px;align-items:center">
            <span style="font-size:11px;color:var(--muted);font-weight:600">Thumbnail</span>
            <div class="thumb-box" style="width:150px;height:130px">
              <img id="file-thumb-img" alt="Selected File Thumbnail">
              <span id="file-thumb-none" style="color:var(--muted);font-size:11px">Click Thumb</span>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- SETTINGS & CONSOLE TAB -->
    <section id="view-settings" class="view">
      <div class="card">
        <div class="card-hdr"><span>LAN Connection Settings (HTTP :8898 / TCP :8899)</span></div>
        <div class="row">
          <label>Printer IP <input type="text" id="cfg-ip" placeholder="192.168.x.x" style="width:140px"></label>
          <label>Serial <input type="text" id="cfg-serial" placeholder="Printer Serial" style="width:155px"></label>
          <label>CheckCode <input type="password" id="cfg-code" placeholder="8-char code" style="width:115px"></label>
          <label>Poll (s) <input type="number" id="cfg-poll" min="1" max="60" step="0.5" style="width:68px"></label>
          <button id="btn-save-cfg" class="primary">Save &amp; Connect</button>
        </div>
      </div>

      <div class="card">
        <div class="card-hdr"><span>Device Telemetry</span></div>
        <table id="info-table"><tbody></tbody></table>
      </div>

      <div class="card">
        <div class="card-hdr">
          <span>Direct TCP (:8899) G-code Console</span>
          <div class="row">
            <button class="xs" data-tcp="~M115">M115 Info</button>
            <button class="xs" data-tcp="~M105">M105 Temps</button>
            <button class="xs" data-tcp="~M27">M27 Status</button>
            <button class="xs" data-tcp="~M119">M119 Endstops</button>
          </div>
        </div>
        <div class="row">
          <input type="text" id="tcp-input" placeholder="e.g. ~M115 or G28" style="flex:1">
          <button id="btn-tcp-send" class="primary">Send TCP</button>
        </div>
        <pre id="tcp-console" class="console">Ready.</pre>
      </div>
    </section>
  </main>

  <footer class="disclaimer">
    Unofficial community plugin (AGPL-3.0). Not affiliated with Zhejiang Flashforge 3D Technology Co., Ltd. or OrcaSlicer. Provided &ldquo;AS IS&rdquo; without warranty.
  </footer>
</div>

<script>
(function () {
  var st = {
    configured: false,
    detail: null,
    camera: null,
    files: [],
    curLight: false,
    curError: "",
    jogStep: 10,
    speed: 100,
    zOff: 0.0,
    cfan: 0,
    chfan: 0,
    pollMs: 3000,
    timer: null,
    dryTimer: null,
    dryer: null,
    openSlotEdit: null,
    lastJobThumbFile: "",
    camActive: false,
    camSession: 0,
    camRetryTimer: null,
    uiLocked: false
  };

  function applyLockDom() {
    var lockSel = [
      "#btn-cam-on", "#btn-cam-off", "#btn-light",
      "#btn-pause", "#btn-resume", "#btn-cancel", "#btn-clear-plat", "#btn-clear-err",
      "#in-noz", "#btn-set-noz", "#btn-off-noz", "#in-bed", "#btn-set-bed", "#btn-off-bed",
      "[data-preset]", "#dry-preset", "#dry-temp", "#dry-hours", "#btn-dry-start",
      "#btn-dry-ext", "#btn-dry-cancel", "#sp-dec", "#sp-inc", "#z-dec", "#z-inc",
      "#cfan-dec", "#cfan-inc", "#chfan-dec", "#chfan-inc", "[data-step]", "[data-jog]",
      "[data-ext]", "#btn-home", "#chk-level", "#cfg-ip", "#cfg-serial", "#cfg-code",
      "#cfg-poll", "#btn-save-cfg", "#tcp-input", "#btn-tcp-send", "[data-tcp]",
      "[data-slot-edit]", "[data-ifs-cfg]", "[data-ifs-act]", "[data-print-idx]"
    ].join(", ");
    document.querySelectorAll(lockSel).forEach(function (el) {
      el.disabled = !!st.uiLocked;
    });
  }

  function setUiLocked(locked) {
    st.uiLocked = !!locked;
    document.body.classList.toggle("ui-locked", st.uiLocked);
    var lbtn = document.getElementById("btn-ui-lock");
    if (lbtn) {
      clearTimeout(Number(lbtn.dataset.armTimer || 0));
      delete lbtn.dataset.armed;
      delete lbtn.dataset.armTimer;
      delete lbtn.dataset.origLabel;
      lbtn.classList.toggle("locked", st.uiLocked);
      lbtn.innerHTML = st.uiLocked ? "&#128274; Locked" : "&#128275; Lock UI";
      lbtn.title = st.uiLocked ? "Tap twice to unlock printer controls" : "Lock controls against accidental touches";
    }
    if (st.uiLocked) st.openSlotEdit = null;
    applyLockDom();
  }

  function guardUnlocked() {
    if (!st.uiLocked) return true;
    toast("UI locked \u2014 tap Locked twice to unlock", true);
    return false;
  }

  function toast(msg, isErr) {
    var el = document.getElementById("toast");
    el.style.color = isErr ? "var(--danger)" : "var(--ok)";
    el.textContent = msg || "";
  }

  function esc(s) {
    var d = document.createElement("div");
    d.textContent = String(s == null ? "" : s);
    return d.innerHTML;
  }

  function fmtTime(sec) {
    var s = Math.max(0, Math.round(Number(sec) || 0));
    var h = Math.floor(s / 3600);
    var m = Math.floor((s % 3600) / 60);
    return h > 0 ? (h + "h " + m + "m") : (m + "m");
  }

  function fmtDryLeft(sec) {
    var s = Math.max(0, Math.round(Number(sec) || 0));
    var h = Math.floor(s / 3600);
    var m = Math.floor((s % 3600) / 60);
    var r = s % 60;
    return h + "h " + String(m).padStart(2, "0") + "m " + String(r).padStart(2, "0") + "s";
  }

  function renderDryer(dr) {
    st.dryer = dr || null;
    var ban = document.getElementById("dry-banner");
    var txt = document.getElementById("dry-text");
    var bar = document.getElementById("dry-prog");
    var extBtn = document.getElementById("btn-dry-ext");
    var canBtn = document.getElementById("btn-dry-cancel");
    if (!dr || (dr.state === "idle" && !dr.active)) {
      ban.className = "dry-banner";
      return;
    }
    if (dr.active) {
      ban.className = "dry-banner show";
      txt.textContent = "Drying " + esc(dr.preset || "Spool") + " @ " + Number(dr.target_temp || 0).toFixed(0) +
        "\u00b0C \u2014 " + fmtDryLeft(dr.remaining_sec) + " left";
      var pct = Math.max(0, Math.min(100, Number(dr.progress || 0) * 100));
      bar.style.width = pct.toFixed(1) + "%";
      extBtn.style.display = "inline-block";
      canBtn.style.display = "inline-block";
    } else {
      ban.className = "dry-banner show ended";
      var labels = {
        completed: "Spool drying complete \u2014 bed turned off",
        cancelled: "Spool drying cancelled \u2014 bed turned off",
        stopped_for_print: "Spool drying disarmed for print job",
        error: "Spool dryer error: " + (dr.last_error || "unknown")
      };
      txt.textContent = labels[dr.state] || ("Dryer: " + dr.state);
      bar.style.width = (dr.state === "completed") ? "100%" : "0%";
      extBtn.style.display = "none";
      canBtn.style.display = "none";
    }
  }

  function tickDryer() {
    if (!st.dryer || !st.dryer.active) return;
    st.dryer.remaining_sec = Math.max(0, Number(st.dryer.remaining_sec || 0) - 1);
    var dur = Math.max(1, Number(st.dryer.duration_sec || 1));
    st.dryer.progress = Math.max(0, Math.min(1, 1 - (st.dryer.remaining_sec / dur)));
    renderDryer(st.dryer);
  }

  function armConfirm(btn, label, onConfirmed) {
    if (btn.dataset.armed === "1") {
      clearTimeout(Number(btn.dataset.armTimer || 0));
      delete btn.dataset.armed;
      delete btn.dataset.armTimer;
      btn.textContent = btn.dataset.origLabel || btn.textContent;
      delete btn.dataset.origLabel;
      onConfirmed();
      return;
    }
    btn.dataset.origLabel = btn.textContent;
    btn.dataset.armed = "1";
    btn.textContent = label;
    btn.dataset.armTimer = String(setTimeout(function () {
      if (btn.dataset.armed === "1") {
        btn.textContent = btn.dataset.origLabel || btn.textContent;
        delete btn.dataset.armed;
        delete btn.dataset.origLabel;
        delete btn.dataset.armTimer;
      }
    }, 4000));
  }

  async function api(path, body) {
    var res = await fetch(path, {
      method: body !== undefined ? "POST" : "GET",
      headers: body !== undefined ? { "Content-Type": "application/json" } : {},
      body: body !== undefined ? JSON.stringify(body) : undefined
    });
    return res.json();
  }

  function switchView(name) {
    document.querySelectorAll(".tab-btn").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-view") === name);
    });
    document.querySelectorAll(".view").forEach(function (v) {
      v.classList.toggle("active", v.id === "view-" + name);
    });
    if (name === "files" && st.configured && !st.files.length) loadFiles();
  }

  document.querySelectorAll(".tab-btn").forEach(function (b) {
    b.onclick = function () { switchView(b.getAttribute("data-view")); };
  });
  document.getElementById("btn-go-settings").onclick = function () { switchView("settings"); };

  function spoolIcon(color) {
    var c = /^#[0-9a-fA-F]{6}$/.test(color || "") ? color : "#64748b";
    return '<svg width="34" height="34" viewBox="0 0 36 36" fill="none">' +
      '<circle cx="18" cy="18" r="15" fill="' + c + '" opacity="0.9" stroke="var(--border)" stroke-width="1.5"/>' +
      '<circle cx="18" cy="18" r="6" fill="var(--bg)" stroke="var(--border)" stroke-width="1.5"/>' +
      '</svg>';
  }

  function renderDetail(d) {
    st.detail = d;
    var sname = String(d.status || "ready");
    var dot = document.getElementById("top-dot");
    dot.className = "dot " + (sname === "printing" ? "printing" : (sname === "paused" ? "paused" : "ready"));
    document.getElementById("top-status").textContent = (d.name || "AD5X") + " - " + sname.toUpperCase();
    document.getElementById("top-meta").textContent = (d.firmwareVersion || "?") + " | " + (d.ipAddr || "");
    document.getElementById("nozzle-badge").textContent = d.nozzleModel || "0.4mm";

    document.getElementById("t-noz").textContent = Number(d.rightTemp || 0).toFixed(1);
    document.getElementById("t-noz-tgt").textContent = Number(d.rightTargetTemp || 0).toFixed(0);
    document.getElementById("t-bed").textContent = Number(d.platTemp || 0).toFixed(1);
    document.getElementById("t-bed-tgt").textContent = Number(d.platTargetTemp || 0).toFixed(0);

    st.speed = Number(d.currentPrintSpeed || d.printSpeedAdjust || 100) || 100;
    st.zOff = Number(d.zAxisCompensation || 0);
    st.cfan = Number(d.coolingFanSpeed || 0);
    st.chfan = Number(d.chamberFanSpeed || 0);
    document.getElementById("val-speed").textContent = st.speed.toFixed(0) + "%";
    document.getElementById("val-zoff").textContent = st.zOff.toFixed(2);
    document.getElementById("val-cfan").textContent = st.cfan.toFixed(0) + "%";
    document.getElementById("val-chfan").textContent = st.chfan.toFixed(0) + "%";

    st.curLight = (d.lightStatus === "open");
    var lbtn = document.getElementById("btn-light");
    lbtn.textContent = st.curLight ? "LED: ON" : "LED: OFF";
    lbtn.classList.toggle("on", st.curLight);

    var rawCam = d.cameraStreamUrl || "";
    var relayUrl = d.cameraRelayUrl || "/api/camera/stream";
    var cimg = document.getElementById("cam-img");
    var cempty = document.getElementById("cam-empty");
    if (rawCam) {
      if (!st.camActive) {
        st.camActive = true;
        st.camSession += 1;
        cimg.src = relayUrl + "?s=" + st.camSession;
      }
      cimg.style.display = "block";
      cempty.style.display = "none";
      var cam = st.camera;
      if (cam && cam.connected) {
        var vc = Number(cam.clients || 1);
        document.getElementById("cam-state").textContent =
          "Relay \u00b7 " + vc + (vc === 1 ? " viewer" : " viewers") + " \u00b7 " + Number(cam.fps || 0).toFixed(1) + " fps";
      } else {
        document.getElementById("cam-state").textContent = "Relay \u00b7 Connecting...";
      }
    } else {
      st.camActive = false;
      if (st.camRetryTimer) { clearTimeout(st.camRetryTimer); st.camRetryTimer = null; }
      cimg.removeAttribute("src");
      cimg.style.display = "none";
      cempty.style.display = "block";
      document.getElementById("cam-state").textContent = "Idle";
    }

    st.curError = d.errorCode || "";
    document.getElementById("error-badge").textContent = st.curError ? ("ERROR: " + st.curError) : "";
    document.getElementById("btn-clear-err").style.display = st.curError ? "inline-block" : "none";

    var pct = Math.max(0, Math.min(100, Number(d.printProgress || 0) * 100.0));
    var jobFile = d.printFileName || "";
    document.getElementById("job-name").textContent = jobFile || (sname === "ready" ? "Ready (No Active Job)" : sname);
    document.getElementById("job-prog").style.width = pct.toFixed(1) + "%";
    document.getElementById("job-pct").textContent = pct.toFixed(1) + "%";
    document.getElementById("job-layers").textContent = (d.printLayer || 0) + " / " + (d.targetPrintLayer || 0);
    document.getElementById("job-elapsed").textContent = fmtTime(d.printDuration);
    document.getElementById("job-eta").textContent = fmtTime(d.estimatedTime);

    var jimg = document.getElementById("job-thumb");
    var jnone = document.getElementById("job-thumb-none");
    if (!jobFile) {
      st.lastJobThumbFile = "";
      jimg.style.display = "none";
      jimg.removeAttribute("src");
      jnone.style.display = "block";
    } else if (jobFile !== st.lastJobThumbFile) {
      st.lastJobThumbFile = jobFile;
      api("/api/thumb", { fileName: jobFile }).then(function (r) {
        if (st.lastJobThumbFile === jobFile && r && r.imageData) {
          jimg.src = "data:image/png;base64," + r.imageData;
          jimg.style.display = "block";
          jnone.style.display = "none";
        }
      }).catch(function () {});
    }

    var ms = d.matlStationInfo || {};
    var actNames = {0: "Idle", 1: "Loading", 2: "Unloading", 3: "Cancelling"};
    document.getElementById("ifs-status").textContent =
      "Active Slot: " + (ms.currentSlot || "None") + " | State: " + (actNames[ms.stateAction] || "Idle");

    var slots = ms.slotInfos || [];
    var grid = document.getElementById("ifs-grid");
    if (st.openSlotEdit === null) {
      grid.innerHTML = slots.map(function (sl) {
        var sid = sl.slotId;
        var col = /^#[0-9a-fA-F]{6}$/.test(sl.materialColor || "") ? sl.materialColor : "#64748b";
        var mat = sl.materialName && sl.materialName !== "?" ? sl.materialName : "Empty";
        var isAct = Number(ms.currentSlot) === Number(sid);
        return '<div class="slot-card ' + (isAct ? "active" : "") + '">' +
          '<div class="row" style="justify-content:space-between">' +
            '<b>Slot ' + sid + '</b>' +
            '<span style="font-size:11px;color:' + (sl.hasFilament ? "var(--ok)" : "var(--muted)") + '">' +
              (sl.hasFilament ? "Loaded" : "Empty") +
            '</span>' +
          '</div>' +
          '<div class="row">' +
            spoolIcon(col) +
            '<div style="flex:1;min-width:0">' +
              '<div style="font-weight:700">' + esc(mat) + '</div>' +
              '<div style="font-size:11px;color:var(--muted);font-family:var(--mono)">' + esc(col.toUpperCase()) + '</div>' +
            '</div>' +
            '<button class="xs" data-slot-edit="' + sid + '" title="Configure Slot">Edit</button>' +
          '</div>' +
          '<div class="slot-edit" id="edit-box-' + sid + '">' +
            '<input type="text" id="ifs-mt-' + sid + '" value="' + esc(mat === "Empty" ? "PETG" : mat) + '" style="width:66px">' +
            '<input type="color" id="ifs-rgb-' + sid + '" value="' + esc(col) + '">' +
            '<button class="xs primary" data-ifs-cfg="' + sid + '">Save</button>' +
          '</div>' +
          '<div class="row">' +
            '<button class="xs primary" data-ifs-act="' + sid + ',0">Load</button>' +
            '<button class="xs" data-ifs-act="' + sid + ',1">Unload</button>' +
            '<button class="xs danger" data-ifs-act="0,2" title="Cancel active IFS operation">Cancel</button>' +
          '</div>' +
        '</div>';
      }).join("");
      applyLockDom();
    }

    var origin = window.location.origin || "http://127.0.0.1:8897";
    var port = window.location.port || "8897";
    var rows = [
      ["Printer Name", d.name || "AD5X"],
      ["Firmware", d.firmwareVersion || "?"],
      ["IP / MAC", (d.ipAddr || "?") + " / " + (d.macAddr || "?")],
      ["Camera Relay Stream", origin + "/api/camera/stream (Snapshot: /api/camera/snapshot)"],
      ["Tailscale Serve Command", "tailscale serve --bg " + port],
      ["Build Volume / Nozzle", (d.measure || "220X220X220") + " / " + (d.nozzleModel || "0.4mm")],
      ["Door / LED / Ext Fan", (d.doorStatus || "?") + " / " + (d.lightStatus || "?") + " / " + (d.externalFanStatus || "?")],
      ["Free Storage", Number(d.remainingDiskSpace || 0).toFixed(2) + " GB"],
      ["Cumulative Total", (Number(d.cumulativePrintTime || 0) / 60.0).toFixed(1) + " hrs | " + Number(d.cumulativeFilament || 0).toFixed(1) + " m"]
    ];
    document.querySelector("#info-table tbody").innerHTML = rows.map(function (r) {
      return '<tr><th style="width:200px">' + esc(r[0]) + '</th><td style="font-family:var(--mono)">' + esc(r[1]) + '</td></tr>';
    }).join("");
  }

  async function poll() {
    if (!st.configured) {
      document.getElementById("top-dot").className = "dot";
      document.getElementById("top-status").textContent = "Not Configured";
      document.getElementById("top-meta").textContent = "";
      return;
    }
    try {
      var res = await api("/api/detail", {});
      if (res.dryer !== undefined) renderDryer(res.dryer);
      if (res.camera !== undefined) st.camera = res.camera;
      if (res.ok && res.detail) renderDetail(res.detail);
      else {
        document.getElementById("top-dot").className = "dot err";
        document.getElementById("top-status").textContent = "OFFLINE";
        toast(res.error || "Connection error", true);
      }
    } catch (e) {
      document.getElementById("top-dot").className = "dot err";
      document.getElementById("top-status").textContent = "OFFLINE";
    }
  }

  async function loadFiles() {
    if (!st.configured) {
      toast("Configure printer connection first", true);
      return;
    }
    var res = await api("/api/files", {});
    if (!res.ok) { toast(res.error || "List failed", true); return; }
    st.files = res.files || [];
    var body = document.getElementById("files-body");
    if (!st.files.length) {
      body.innerHTML = '<tr><td colspan="4" style="color:var(--muted)">No files found on printer storage.</td></tr>';
      return;
    }
    body.innerHTML = st.files.map(function (f, idx) {
      var tools = (f.gcodeToolDatas || []).map(function (t) {
        var c = t.materialColor || "#64748b";
        var sNum = Number(t.slotId || 0);
        var sTxt = (sNum >= 1 && sNum <= 4) ? ("S" + sNum) : "Auto";
        return '<span style="display:inline-flex;align-items:center;gap:4px;margin-right:6px;font-family:var(--mono);font-size:11px">' +
          '<span style="width:9px;height:9px;border-radius:2px;background:' + esc(c) + ';display:inline-block"></span>' +
          esc(t.materialName || "?") + ' ' + sTxt + ' (' + Number(t.filamentWeight || 0).toFixed(0) + 'g)</span>';
      }).join("");
      return '<tr>' +
        '<td style="font-family:var(--mono);word-break:break-all">' + esc(f.gcodeFileName) + '</td>' +
        '<td style="font-family:var(--mono)">' + fmtTime(f.printingTime) + '</td>' +
        '<td>' + (tools || Number(f.totalFilamentWeight || 0).toFixed(1) + 'g') + '</td>' +
        '<td><div class="row"><button class="xs" data-thumb-idx="' + idx + '">Thumb</button><button class="xs primary" data-print-idx="' + idx + '">Print</button></div></td>' +
      '</tr>';
    }).join("");
    applyLockDom();
  }

  async function sendCtrl(payload) {
    if (!guardUnlocked()) return;
    var res = await api("/api/control", payload);
    toast(res.message || (res.ok ? "OK" : "Failed"), !res.ok);
    if (res.ok) poll();
  }

  document.getElementById("btn-ui-lock").onclick = function () {
    if (!st.uiLocked) {
      setUiLocked(true);
      toast("UI locked");
      return;
    }
    armConfirm(this, "Unlock?", function () {
      setUiLocked(false);
      toast("UI unlocked");
    });
  };
  document.getElementById("cam-img").onerror = function () {
    if (!st.camActive) return;
    if (st.camRetryTimer) clearTimeout(st.camRetryTimer);
    st.camRetryTimer = setTimeout(function () {
      st.camRetryTimer = null;
      if (!st.camActive) return;
      st.camSession += 1;
      document.getElementById("cam-img").src = "/api/camera/stream?s=" + st.camSession;
    }, 2000);
  };
  document.getElementById("btn-sync").onclick = poll;
  document.getElementById("btn-files-refresh").onclick = loadFiles;
  document.getElementById("btn-light").onclick = function () { sendCtrl({ action: "light", on: !st.curLight }); };
  document.getElementById("btn-cam-on").onclick = function () {
    if (!guardUnlocked()) return;
    st.camActive = false;
    sendCtrl({ action: "stream", on: true });
  };
  document.getElementById("btn-cam-off").onclick = function () {
    if (!guardUnlocked()) return;
    st.camActive = false;
    if (st.camRetryTimer) { clearTimeout(st.camRetryTimer); st.camRetryTimer = null; }
    var cimg = document.getElementById("cam-img");
    cimg.removeAttribute("src");
    cimg.style.display = "none";
    document.getElementById("cam-empty").style.display = "block";
    sendCtrl({ action: "stream", on: false });
  };

  document.getElementById("btn-set-noz").onclick = function () { sendCtrl({ action: "temps", nozzle: parseInt(document.getElementById("in-noz").value || "0", 10), bed: -200 }); };
  document.getElementById("btn-off-noz").onclick = function () { sendCtrl({ action: "temps", nozzle: 0, bed: -200 }); };
  document.getElementById("btn-set-bed").onclick = function () { sendCtrl({ action: "temps", nozzle: -200, bed: parseInt(document.getElementById("in-bed").value || "0", 10) }); };
  document.getElementById("btn-off-bed").onclick = function () { sendCtrl({ action: "temps", nozzle: -200, bed: 0 }); };
  document.querySelectorAll("[data-preset]").forEach(function (b) {
    b.onclick = function () {
      var p = b.getAttribute("data-preset").split(",");
      sendCtrl({ action: "temps", nozzle: parseInt(p[0], 10), bed: parseInt(p[1], 10) });
    };
  });

  document.getElementById("dry-preset").onchange = function () {
    var parts = this.value.split("|");
    if (parts[1]) document.getElementById("dry-temp").value = parts[1];
  };
  document.getElementById("dry-temp").oninput = function () {
    var sel = document.getElementById("dry-preset");
    var v = String(this.value || "").trim();
    var matched = false;
    for (var i = 0; i < sel.options.length; i++) {
      var p = sel.options[i].value.split("|");
      if (p[1] && p[1] === v) { sel.selectedIndex = i; matched = true; break; }
    }
    if (!matched) sel.value = "Custom|";
  };
  document.getElementById("btn-dry-start").onclick = async function () {
    if (!guardUnlocked()) return;
    var presetName = (document.getElementById("dry-preset").value.split("|")[0]) || "Custom";
    var temp = parseFloat(document.getElementById("dry-temp").value || "65");
    var hours = parseFloat(document.getElementById("dry-hours").value || "4");
    var res = await api("/api/dryer", { action: "start", temp: temp, hours: hours, preset: presetName });
    if (res.dryer) renderDryer(res.dryer);
    toast(res.message || (res.ok ? "Dryer started" : "Dryer failed"), !res.ok);
    if (res.ok) poll();
  };
  document.getElementById("btn-dry-ext").onclick = async function () {
    if (!guardUnlocked()) return;
    var res = await api("/api/dryer", { action: "extend", hours: 1 });
    if (res.dryer) renderDryer(res.dryer);
    toast(res.message || (res.ok ? "+1h added" : "Extend failed"), !res.ok);
  };
  document.getElementById("btn-dry-cancel").onclick = async function () {
    if (!guardUnlocked()) return;
    var res = await api("/api/dryer", { action: "cancel" });
    if (res.dryer) renderDryer(res.dryer);
    toast(res.message || (res.ok ? "Drying cancelled" : "Cancel failed"), !res.ok);
    poll();
  };

  document.getElementById("sp-dec").onclick = function () { sendCtrl({ action: "print_ctrl", speed: Math.max(50, st.speed - 10) }); };
  document.getElementById("sp-inc").onclick = function () { sendCtrl({ action: "print_ctrl", speed: Math.min(500, st.speed + 10) }); };
  document.getElementById("z-dec").onclick = function () { sendCtrl({ action: "print_ctrl", z_offset: Number((st.zOff - 0.02).toFixed(3)) }); };
  document.getElementById("z-inc").onclick = function () { sendCtrl({ action: "print_ctrl", z_offset: Number((st.zOff + 0.02).toFixed(3)) }); };
  document.getElementById("cfan-dec").onclick = function () { sendCtrl({ action: "print_ctrl", cooling_fan: Math.max(0, st.cfan - 10) }); };
  document.getElementById("cfan-inc").onclick = function () { sendCtrl({ action: "print_ctrl", cooling_fan: Math.min(100, st.cfan + 10) }); };
  document.getElementById("chfan-dec").onclick = function () { sendCtrl({ action: "print_ctrl", chamber_fan: Math.max(0, st.chfan - 10) }); };
  document.getElementById("chfan-inc").onclick = function () { sendCtrl({ action: "print_ctrl", chamber_fan: Math.min(100, st.chfan + 10) }); };

  document.getElementById("btn-pause").onclick = function () { sendCtrl({ action: "job", job_action: "pause" }); };
  document.getElementById("btn-resume").onclick = function () { sendCtrl({ action: "job", job_action: "continue" }); };
  document.getElementById("btn-cancel").onclick = function () {
    if (!guardUnlocked()) return;
    armConfirm(this, "Confirm Cancel?", function () { sendCtrl({ action: "job", job_action: "cancel" }); });
  };
  document.getElementById("btn-clear-plat").onclick = function () { sendCtrl({ action: "clear_platform" }); };
  document.getElementById("btn-clear-err").onclick = function () {
    if (st.curError) sendCtrl({ action: "clear_error", error_code: st.curError });
  };

  document.getElementById("btn-home").onclick = function () { sendCtrl({ action: "home" }); };
  document.querySelectorAll("[data-step]").forEach(function (b) {
    b.onclick = function () {
      if (!guardUnlocked()) return;
      st.jogStep = parseFloat(b.getAttribute("data-step"));
      document.querySelectorAll("[data-step]").forEach(function (x) { x.classList.toggle("on", x === b); });
    };
  });
  document.querySelectorAll("[data-jog]").forEach(function (el) {
    el.onclick = function () {
      var p = el.getAttribute("data-jog").split(",");
      sendCtrl({ action: "jog", axis: p[0], delta: parseFloat(p[1]) * st.jogStep });
    };
  });
  document.querySelectorAll("[data-ext]").forEach(function (el) {
    el.onclick = function () { sendCtrl({ action: "extrude", delta: parseFloat(el.getAttribute("data-ext")) }); };
  });

  document.getElementById("ifs-grid").addEventListener("click", function (ev) {
    var ed = ev.target.closest("[data-slot-edit]");
    if (ed) {
      if (!guardUnlocked()) return;
      var sid = parseInt(ed.getAttribute("data-slot-edit"), 10);
      st.openSlotEdit = (st.openSlotEdit === sid) ? null : sid;
      document.getElementById("edit-box-" + sid).classList.toggle("open", st.openSlotEdit === sid);
      return;
    }
    var cfg = ev.target.closest("[data-ifs-cfg]");
    if (cfg) {
      if (!guardUnlocked()) return;
      var sid = parseInt(cfg.getAttribute("data-ifs-cfg"), 10);
      st.openSlotEdit = null;
      sendCtrl({
        action: "ifs_config",
        slot: sid,
        material: document.getElementById("ifs-mt-" + sid).value,
        rgb: document.getElementById("ifs-rgb-" + sid).value
      });
      return;
    }
    var act = ev.target.closest("[data-ifs-act]");
    if (act) {
      if (!guardUnlocked()) return;
      var p = act.getAttribute("data-ifs-act").split(",");
      sendCtrl({ action: "ifs_action", slot: parseInt(p[0], 10), ifs_act: parseInt(p[1], 10) });
    }
  });

  document.getElementById("files-body").addEventListener("click", async function (ev) {
    var tbtn = ev.target.closest("[data-thumb-idx]");
    if (tbtn) {
      var f = st.files[parseInt(tbtn.getAttribute("data-thumb-idx"), 10)];
      if (!f) return;
      var r = await api("/api/thumb", { fileName: f.gcodeFileName });
      if (r.imageData) {
        var fimg = document.getElementById("file-thumb-img");
        fimg.src = "data:image/png;base64," + r.imageData;
        fimg.style.display = "block";
        document.getElementById("file-thumb-none").style.display = "none";
      } else {
        toast(r.error || "No thumbnail", true);
      }
      return;
    }
    var pbtn = ev.target.closest("[data-print-idx]");
    if (pbtn) {
      if (!guardUnlocked()) return;
      var f = st.files[parseInt(pbtn.getAttribute("data-print-idx"), 10)];
      if (!f) return;
      armConfirm(pbtn, "Confirm?", async function () {
        var mappings = (f.gcodeToolDatas || []).map(function (t) {
          var rawSlot = Number(t.slotId || 0);
          var mappedSlot = (rawSlot >= 1 && rawSlot <= 4) ? rawSlot : ((Number(t.toolId || 0) % 4) + 1);
          return {
            toolId: Number(t.toolId || 0),
            slotId: mappedSlot,
            materialName: t.materialName || "PETG",
            toolMaterialColor: t.materialColor || "#FFFFFF",
            slotMaterialColor: t.materialColor || "#FFFFFF"
          };
        });
        var pr = await api("/api/print", {
          fileName: f.gcodeFileName,
          leveling: document.getElementById("chk-level").checked,
          useMatlStation: !!f.useMatlStation,
          gcodeToolCnt: Number(f.gcodeToolCnt || 0),
          materialMappings: mappings
        });
        toast(pr.message || (pr.ok ? "Print started" : "Print failed"), !pr.ok);
      });
    }
  });

  document.getElementById("btn-save-cfg").onclick = async function () {
    if (!guardUnlocked()) return;
    var res = await api("/api/config", {
      ip: document.getElementById("cfg-ip").value,
      serial: document.getElementById("cfg-serial").value,
      check_code: document.getElementById("cfg-code").value,
      poll_interval_sec: parseFloat(document.getElementById("cfg-poll").value || "3.0")
    });
    if (res.config) applyConfigUI(res.config, res.configured);
    toast(res.configured ? "Settings saved" : "Enter IP, Serial, and CheckCode", !res.configured);
    if (res.configured) {
      switchView("overview");
      poll();
    }
  };

  async function runTcp(cmd) {
    if (!guardUnlocked()) return;
    var r = await api("/api/tcp", { cmd: cmd });
    document.getElementById("tcp-console").textContent = ("> " + cmd + "\\n" + (r.reply || r.error || "")).trim();
  }
  document.querySelectorAll("[data-tcp]").forEach(function (b) {
    b.onclick = function () { runTcp(b.getAttribute("data-tcp")); };
  });
  document.getElementById("btn-tcp-send").onclick = function () {
    var val = document.getElementById("tcp-input").value.trim();
    if (val) runTcp(val);
  };
  document.getElementById("tcp-input").addEventListener("keydown", function (e) {
    if (e.key === "Enter") document.getElementById("btn-tcp-send").click();
  });

  function applyConfigUI(cfg, isConfigured) {
    document.getElementById("cfg-ip").value = cfg.ip || "";
    document.getElementById("cfg-serial").value = cfg.serial || "";
    document.getElementById("cfg-code").value = cfg.check_code || "";
    document.getElementById("cfg-poll").value = cfg.poll_interval_sec || 3.0;
    st.configured = Boolean(
      isConfigured !== undefined ? isConfigured : (cfg.ip && cfg.serial && cfg.check_code)
    );
    document.getElementById("setup-banner").classList.toggle("show", !st.configured);
    st.pollMs = Math.max(1000, Math.round((cfg.poll_interval_sec || 3.0) * 1000));
    if (st.timer) clearInterval(st.timer);
    st.timer = setInterval(poll, st.pollMs);
  }

  if (st.dryTimer) clearInterval(st.dryTimer);
  st.dryTimer = setInterval(tickDryer, 1000);
  var isTouchMobile = window.matchMedia && window.matchMedia("(max-width: 820px), (pointer: coarse)").matches;
  setUiLocked(!!isTouchMobile);
  api("/api/config").then(function (r) {
    if (r.config) applyConfigUI(r.config, r.configured);
    poll();
  });
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Localhost HTTP Bridge Server (127.0.0.1:8897)
# ---------------------------------------------------------------------------

class _ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class BedDryerManager:
    """Timed, cancellable heated-bed spool dryer with automatic idle_timeout keepalives."""

    def __init__(self, client_factory, keepalive_interval_sec: float = 300.0):
        self._client_factory = client_factory
        self._keepalive_interval = max(0.05, float(keepalive_interval_sec))
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._worker = None
        self._session_id = 0
        self._active = False
        self._state = "idle"
        self._preset = "PETG"
        self._target_temp = 65
        self._duration_sec = 0.0
        self._started_at = 0.0
        self._started_mono = 0.0
        self._end_mono = 0.0
        self._keepalive_count = 0
        self._last_error = ""

    def start(
        self,
        target_temp: float,
        duration_hours: float = 4.0,
        preset: str = "PETG",
        duration_sec: float | None = None,
    ) -> dict:
        temp = max(35, min(100, int(round(float(target_temp)))))
        if duration_sec is not None:
            dur = max(0.1, min(43200.0, float(duration_sec)))
        else:
            dur = max(900.0, min(43200.0, float(duration_hours) * 3600.0))

        client = self._client_factory()
        if not client.is_configured():
            return {
                "ok": False,
                "message": "Printer not configured. Open Settings to enter IP, Serial, and CheckCode.",
                "dryer": self.status(),
            }

        det = client.get_detail()
        if det.get("code") == 0 and isinstance(det.get("detail"), dict):
            pstat = str(det["detail"].get("status", "")).lower()
            if pstat in ("printing", "paused"):
                return {
                    "ok": False,
                    "message": f"Cannot start bed drying while printer is {pstat}",
                    "dryer": self.status(),
                }
        else:
            return {
                "ok": False,
                "message": det.get("message", "Printer status check failed"),
                "dryer": self.status(),
            }

        with self._lock:
            self._session_id += 1
            old_ev = self._stop_event
            self._active = False
        old_ev.set()

        res = client.set_temps(nozzle=0, bed=temp)
        if res.get("code") != 0:
            err = str(res.get("message", "Failed to set bed temperature"))
            with self._lock:
                self._state = "error"
                self._last_error = err
            return {"ok": False, "message": err, "dryer": self.status()}

        now_m = time.monotonic()
        ev = threading.Event()
        with self._lock:
            self._session_id += 1
            sid = self._session_id
            self._stop_event = ev
            self._active = True
            self._state = "drying"
            self._preset = str(preset or "Custom")
            self._target_temp = temp
            self._duration_sec = dur
            self._started_at = time.time()
            self._started_mono = now_m
            self._end_mono = now_m + dur
            self._keepalive_count = 0
            self._last_error = ""
            worker = threading.Thread(
                target=self._run_worker,
                args=(sid, ev),
                daemon=True,
                name=f"ad5x-bed-dryer-{sid}",
            )
            self._worker = worker
        worker.start()
        return {
            "ok": True,
            "message": f"Drying {self._preset} at {temp}°C started",
            "dryer": self.status(),
        }

    def _run_worker(self, sid: int, ev: threading.Event):
        while True:
            with self._lock:
                if not self._active or sid != self._session_id:
                    return
                rem = self._end_mono - time.monotonic()
                temp = self._target_temp
            if rem <= 0.0:
                break
            if ev.wait(min(rem, self._keepalive_interval)):
                return
            with self._lock:
                if not self._active or sid != self._session_id:
                    return
                rem_now = self._end_mono - time.monotonic()
                temp = self._target_temp
            if rem_now <= 0.0:
                break
            try:
                client = self._client_factory()
                det = client.get_detail()
                if det.get("code") == 0 and isinstance(det.get("detail"), dict):
                    pstat = str(det["detail"].get("status", "")).lower()
                    if pstat in ("printing", "paused"):
                        with self._lock:
                            if sid == self._session_id:
                                self._active = False
                                self._state = "stopped_for_print"
                        return
                r = client.set_temps(bed=temp)
                with self._lock:
                    if sid == self._session_id:
                        if r.get("code") == 0:
                            self._keepalive_count += 1
                        else:
                            self._last_error = str(r.get("message", "Keepalive temp failed"))
            except Exception as exc:
                with self._lock:
                    if sid == self._session_id:
                        self._last_error = str(exc)

        err = ""
        try:
            r = self._client_factory().set_temps(bed=0)
            if r.get("code") != 0:
                err = str(r.get("message", "Bed off failed"))
        except Exception as exc:
            err = str(exc)
        with self._lock:
            if sid == self._session_id:
                self._active = False
                self._state = "completed"
                if err:
                    self._last_error = err

    def extend(self, add_hours: float = 1.0) -> dict:
        add_s = max(60.0, float(add_hours) * 3600.0)
        with self._lock:
            if not self._active:
                return {"ok": False, "message": "Dryer is not active", "dryer": self.status()}
            now_m = time.monotonic()
            cur_rem = max(0.0, self._end_mono - now_m)
            new_rem = min(43200.0, cur_rem + add_s)
            added = max(0.0, new_rem - cur_rem)
            self._end_mono = now_m + new_rem
            self._duration_sec += added
        return {
            "ok": True,
            "message": f"Extended drying by {added / 3600.0:.2f}h",
            "dryer": self.status(),
        }

    def cancel(self, turn_off_bed: bool = True, reason: str = "cancelled") -> dict:
        with self._lock:
            self._session_id += 1
            ev = self._stop_event
            self._stop_event = threading.Event()
            self._active = False
            self._state = str(reason or "cancelled")
        ev.set()
        err = ""
        if turn_off_bed:
            try:
                r = self._client_factory().set_temps(bed=0)
                if r.get("code") != 0:
                    err = str(r.get("message", "Bed off failed"))
            except Exception as exc:
                err = str(exc)
            if err:
                with self._lock:
                    self._last_error = err
        return {
            "ok": not bool(err),
            "message": err or f"Spool drying {self._state}",
            "dryer": self.status(),
        }

    def status(self) -> dict:
        with self._lock:
            now_m = time.monotonic()
            dur = float(self._duration_sec)
            if self._active:
                rem = max(0.0, self._end_mono - now_m)
                elapsed = max(0.0, now_m - self._started_mono)
                prog = max(0.0, min(1.0, 1.0 - (rem / dur))) if dur > 0.0 else 0.0
            else:
                rem = 0.0
                elapsed = dur if self._state == "completed" else (
                    max(0.0, min(dur, self._end_mono - self._started_mono)) if dur > 0.0 else 0.0
                )
                prog = 1.0 if self._state == "completed" else 0.0
            return {
                "active": bool(self._active),
                "state": self._state,
                "preset": self._preset,
                "target_temp": self._target_temp,
                "duration_sec": dur,
                "elapsed_sec": elapsed,
                "remaining_sec": rem,
                "progress": prog,
                "started_at": self._started_at,
                "keepalive_count": self._keepalive_count,
                "last_error": self._last_error,
            }

    def shutdown(self):
        with self._lock:
            self._session_id += 1
            ev = self._stop_event
            self._active = False
        ev.set()


class CameraStreamRelay:
    """Single-upstream, multi-client MJPEG relay with idle auto-release and reconnect."""

    _MAX_BUF_BYTES = 8 * 1024 * 1024

    def __init__(
        self,
        get_ip_fn,
        idle_grace_sec: float = 5.0,
        reconnect_base_sec: float = 0.5,
        read_timeout_sec: float = 5.0,
    ):
        self._get_ip_fn = get_ip_fn
        self._idle_grace_sec = max(0.05, float(idle_grace_sec))
        self._reconnect_base_sec = max(0.05, float(reconnect_base_sec))
        self._read_timeout_sec = max(0.5, float(read_timeout_sec))

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._upstream_url = ""
        self._subscribers: set[int] = set()
        self._next_sub_id = 0
        self._latest_frame: bytes | None = None
        self._frame_seq = 0
        self._frame_ts = 0.0
        self._frames_total = 0
        self._fps = 0.0
        self._connected = False
        self._running_reader = False
        self._stopped_by_user = False
        self._shutdown = False
        self._last_error = ""
        self._active_conn: http.client.HTTPConnection | None = None
        self._url_gen = 0
        self._reader_thread: threading.Thread | None = None

    def effective_url(self) -> str:
        ip = str(self._get_ip_fn() or "").strip()
        if not ip:
            return ""
        with self._lock:
            u = self._upstream_url
        return u if u else f"http://{ip}:8080/?action=stream"

    def _validate_upstream_url(self, url: str) -> tuple[str, int, str]:
        expected_ip = str(self._get_ip_fn() or "").strip()
        if not expected_ip:
            raise ValueError("Printer not configured")
        parts = urllib.parse.urlsplit(str(url).strip())
        if parts.scheme.lower() != "http" or not parts.hostname:
            raise ValueError(f"Unsupported camera URL: {url}")
        if parts.hostname != expected_ip:
            raise ValueError(f"Camera URL host mismatch: {parts.hostname} != {expected_ip}")
        port = parts.port or 80
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        return parts.hostname, int(port), path

    def _close_active_conn(self, conn: http.client.HTTPConnection | None = None):
        if conn is None:
            with self._lock:
                conn = self._active_conn
                self._active_conn = None
        if conn is None:
            return
        try:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
            conn.close()
        except Exception:
            pass

    def set_upstream_url(self, url: str):
        clean = str(url or "").strip()
        if clean:
            try:
                self._validate_upstream_url(clean)
            except ValueError:
                return
        conn_to_close = None
        with self._lock:
            changed = clean != self._upstream_url
            self._upstream_url = clean
            if clean:
                self._stopped_by_user = False
            if changed:
                self._url_gen += 1
                conn_to_close = self._active_conn
                self._active_conn = None
                self._cond.notify_all()
        if conn_to_close is not None:
            self._close_active_conn(conn_to_close)

    def set_stream_enabled(self, enabled: bool):
        conn_to_close = None
        with self._lock:
            if enabled:
                self._stopped_by_user = False
            else:
                self._stopped_by_user = True
                self._connected = False
                conn_to_close = self._active_conn
                self._active_conn = None
            self._cond.notify_all()
        if conn_to_close is not None:
            self._close_active_conn(conn_to_close)

    def subscribe(self) -> int:
        with self._lock:
            self._next_sub_id += 1
            sub_id = self._next_sub_id
            self._subscribers.add(sub_id)
            self._stopped_by_user = False
            if not self._shutdown and not self._running_reader:
                self._running_reader = True
                t = threading.Thread(
                    target=self._reader_loop,
                    daemon=True,
                    name="ad5x-camera-relay",
                )
                self._reader_thread = t
                t.start()
            self._cond.notify_all()
            return sub_id

    def unsubscribe(self, sub_id: int):
        with self._lock:
            self._subscribers.discard(sub_id)
            self._cond.notify_all()

    def iter_frames(self, sub_id: int, wait_timeout: float = 2.0):
        with self._lock:
            if self._shutdown or self._stopped_by_user or sub_id not in self._subscribers:
                return
            last_seq = self._frame_seq
            first_frame = self._latest_frame
        if first_frame is not None:
            yield first_frame

        while True:
            with self._lock:
                while (
                    not self._shutdown
                    and not self._stopped_by_user
                    and sub_id in self._subscribers
                    and self._frame_seq == last_seq
                ):
                    self._cond.wait(timeout=wait_timeout)
                if self._shutdown or self._stopped_by_user or sub_id not in self._subscribers:
                    return
                if self._frame_seq == last_seq or self._latest_frame is None:
                    continue
                last_seq = self._frame_seq
                frame = self._latest_frame
            yield frame

    def get_snapshot(self, timeout: float = 3.0) -> bytes | None:
        now = time.monotonic()
        with self._lock:
            if self._latest_frame is not None and (now - self._frame_ts) < 3.0:
                return self._latest_frame
        if not str(self._get_ip_fn() or "").strip():
            with self._lock:
                self._last_error = "Printer not configured"
            return None
        sub_id = self.subscribe()
        try:
            deadline = time.monotonic() + max(0.2, float(timeout))
            with self._lock:
                while not self._shutdown:
                    now = time.monotonic()
                    if self._latest_frame is not None and (now - self._frame_ts) < 3.0:
                        return self._latest_frame
                    rem = deadline - now
                    if rem <= 0:
                        break
                    self._cond.wait(timeout=min(0.25, rem))
                return self._latest_frame
        finally:
            self.unsubscribe(sub_id)

    def status(self) -> dict:
        ip = str(self._get_ip_fn() or "").strip()
        with self._lock:
            u = self._upstream_url
            snap = {
                "connected": bool(self._connected),
                "clients": len(self._subscribers),
                "fps": round(self._fps, 1) if self._connected else 0.0,
                "frames_total": self._frames_total,
                "has_frame": self._latest_frame is not None,
                "stopped": bool(self._stopped_by_user),
                "last_error": self._last_error,
            }
        snap["upstream_url"] = (u if u else f"http://{ip}:8080/?action=stream") if ip else ""
        return snap

    def shutdown(self):
        with self._lock:
            self._shutdown = True
            self._connected = False
            conn_to_close = self._active_conn
            self._active_conn = None
            self._cond.notify_all()
        if conn_to_close is not None:
            self._close_active_conn(conn_to_close)

    @staticmethod
    def _extract_boundary(content_type: str | None) -> bytes | None:
        if not content_type:
            return None
        for part in content_type.split(";"):
            p = part.strip()
            if p.lower().startswith("boundary="):
                val = p.split("=", 1)[1].strip().strip('"').strip("'")
                if val.startswith("--"):
                    val = val[2:]
                if val:
                    return val.encode("ascii", errors="ignore")
        return None

    def _read_mjpeg_frames(self, resp, stop_check):
        boundary = self._extract_boundary(resp.getheader("Content-Type"))
        marker = (b"--" + boundary) if boundary else None
        buf = bytearray()

        def _pump() -> bool:
            chunk = resp.read1(16384) if hasattr(resp, "read1") else resp.read(4096)
            if not chunk:
                return False
            buf.extend(chunk)
            if len(buf) > self._MAX_BUF_BYTES:
                del buf[:-self._MAX_BUF_BYTES // 2]
            return True

        while not stop_check():
            if marker is not None:
                idx = buf.find(marker)
                while idx == -1 and not stop_check():
                    if not _pump():
                        return
                    idx = buf.find(marker)
                if idx == -1 or stop_check():
                    return
                if idx > 0:
                    del buf[:idx]

                after_marker = len(marker)
                while not stop_check():
                    sep_crlf = buf.find(b"\r\n\r\n", after_marker)
                    sep_lf = buf.find(b"\n\n", after_marker)
                    if sep_crlf != -1 and (sep_lf == -1 or sep_crlf <= sep_lf):
                        hdr_end = sep_crlf
                        body_start = sep_crlf + 4
                        break
                    if sep_lf != -1:
                        hdr_end = sep_lf
                        body_start = sep_lf + 2
                        break
                    if not _pump():
                        return

                if stop_check():
                    return
                hdr_bytes = bytes(buf[after_marker:hdr_end])
                content_len = None
                for hline in hdr_bytes.splitlines():
                    if b":" in hline:
                        k, v = hline.split(b":", 1)
                        if k.strip().lower() == b"content-length":
                            try:
                                cl = int(v.strip())
                                if 0 < cl <= self._MAX_BUF_BYTES:
                                    content_len = cl
                            except ValueError:
                                pass
                            break

                if content_len is not None:
                    need = body_start + content_len
                    while len(buf) < need and not stop_check():
                        if not _pump():
                            return
                    if len(buf) < need or stop_check():
                        return
                    frame = bytes(buf[body_start:need])
                    del buf[:need]
                else:
                    nxt = buf.find(marker, body_start)
                    while nxt == -1 and not stop_check():
                        if not _pump():
                            return
                        nxt = buf.find(marker, body_start)
                    if nxt == -1 or stop_check():
                        return
                    frame = bytes(buf[body_start:nxt]).rstrip(b"\r\n")
                    del buf[:nxt]

                soi = frame.find(b"\xff\xd8")
                if soi != -1:
                    if soi > 0:
                        frame = frame[soi:]
                    if frame.startswith(b"\xff\xd8"):
                        yield frame
            else:
                soi = buf.find(b"\xff\xd8")
                while soi == -1 and not stop_check():
                    if not _pump():
                        return
                    soi = buf.find(b"\xff\xd8")
                if soi == -1 or stop_check():
                    return
                if soi > 0:
                    del buf[:soi]
                eoi = buf.find(b"\xff\xd9", 2)
                while eoi == -1 and not stop_check():
                    if not _pump():
                        return
                    eoi = buf.find(b"\xff\xd9", 2)
                if eoi == -1 or stop_check():
                    return
                frame = bytes(buf[:eoi + 2])
                del buf[:eoi + 2]
                yield frame

    def _reader_loop(self):
        backoff = self._reconnect_base_sec
        try:
            while True:
                with self._lock:
                    if self._shutdown or self._stopped_by_user:
                        return
                    if not self._subscribers:
                        self._connected = False
                        self._cond.wait(timeout=self._idle_grace_sec)
                        if self._shutdown or self._stopped_by_user or not self._subscribers:
                            return
                    raw_url = self._upstream_url
                    start_gen = self._url_gen

                ip = str(self._get_ip_fn() or "").strip()
                url = raw_url if raw_url else (f"http://{ip}:8080/?action=stream" if ip else "")
                try:
                    host, port, path = self._validate_upstream_url(url)
                except ValueError as exc:
                    with self._lock:
                        self._connected = False
                        self._last_error = str(exc)
                        self._cond.wait(timeout=min(3.0, backoff))
                    backoff = min(3.0, backoff * 2.0)
                    continue

                conn = None
                got_frame = False
                try:
                    conn = http.client.HTTPConnection(host, port, timeout=self._read_timeout_sec)
                    with self._lock:
                        if self._shutdown or self._stopped_by_user or start_gen != self._url_gen:
                            self._close_active_conn(conn)
                            conn = None
                            continue
                        self._active_conn = conn
                    conn.request("GET", path, headers={"Connection": "close"})
                    resp = conn.getresponse()
                    if resp.status != 200:
                        raise RuntimeError(f"Camera HTTP {resp.status}")

                    def _should_stop() -> bool:
                        with self._lock:
                            return (
                                self._shutdown
                                or self._stopped_by_user
                                or start_gen != self._url_gen
                            )

                    prev_ts = 0.0
                    for frame in self._read_mjpeg_frames(resp, _should_stop):
                        now = time.monotonic()
                        got_frame = True
                        backoff = self._reconnect_base_sec
                        with self._lock:
                            if prev_ts > 0.0:
                                dt = now - prev_ts
                                if dt > 0.001:
                                    inst = min(120.0, 1.0 / dt)
                                    self._fps = inst if self._fps <= 0.0 else (0.75 * self._fps + 0.25 * inst)
                            prev_ts = now
                            self._latest_frame = frame
                            self._frame_seq += 1
                            self._frame_ts = now
                            self._frames_total += 1
                            self._connected = True
                            self._last_error = ""
                            self._cond.notify_all()
                        with self._lock:
                            if not self._subscribers or self._shutdown or self._stopped_by_user or start_gen != self._url_gen:
                                break
                    if not got_frame:
                        with self._lock:
                            if not self._last_error:
                                self._last_error = "Camera stream ended"
                except Exception as exc:
                    with self._lock:
                        if not self._shutdown and not self._stopped_by_user:
                            self._last_error = str(exc)
                finally:
                    with self._lock:
                        if self._active_conn is conn:
                            self._active_conn = None
                        self._connected = False
                    if conn is not None:
                        self._close_active_conn(conn)

                with self._lock:
                    if self._shutdown or self._stopped_by_user:
                        return
                    if not self._subscribers:
                        continue
                    if start_gen != self._url_gen:
                        backoff = self._reconnect_base_sec
                        continue
                    self._cond.wait(timeout=min(3.0, backoff))
                backoff = min(3.0, backoff * 2.0)
        finally:
            with self._lock:
                self._running_reader = False
                self._connected = False
                self._cond.notify_all()


class AD5XBridgeState:
    def __init__(
        self,
        initial_cfg: dict | None = None,
        save_cb=None,
        keepalive_interval_sec: float = 300.0,
        camera_idle_grace_sec: float = 5.0,
        camera_reconnect_sec: float = 0.5,
    ):
        self._lock = threading.Lock()
        self.cfg = _parse_cfg(initial_cfg)
        self._save_cb = save_cb
        self.dryer = BedDryerManager(self.client, keepalive_interval_sec=keepalive_interval_sec)
        self.camera = CameraStreamRelay(
            lambda: self.get_cfg()["ip"],
            idle_grace_sec=camera_idle_grace_sec,
            reconnect_base_sec=camera_reconnect_sec,
        )

    def get_cfg(self) -> dict:
        with self._lock:
            return dict(self.cfg)

    def update_cfg(self, patch: dict) -> dict:
        with self._lock:
            old_ip = self.cfg.get("ip")
            self.cfg = _parse_cfg({**self.cfg, **patch})
            snap = dict(self.cfg)
        if old_ip != snap.get("ip"):
            self.camera.set_upstream_url("")
        if callable(self._save_cb):
            try:
                self._save_cb(snap)
            except Exception:
                pass
        return snap

    def client(self) -> AD5XClient:
        c = self.get_cfg()
        return AD5XClient(c["ip"], c["serial"], c["check_code"], c["http_port"], c["tcp_port"])


def _dispatch_control_action(client: AD5XClient, msg: dict) -> dict:
    act = msg.get("action")
    if act == "light":
        return client.set_light(bool(msg.get("on", True)))
    if act == "temps":
        return client.set_temps(int(msg.get("nozzle", -200)), int(msg.get("bed", -200)))
    if act == "print_ctrl":
        return client.set_print_ctrl(
            speed=int(msg.get("speed", -200)),
            z_offset=float(msg.get("z_offset", -200.0)),
            cooling_fan=int(msg.get("cooling_fan", -200)),
            chamber_fan=int(msg.get("chamber_fan", -200)),
        )
    if act == "job":
        return client.job_action(str(msg.get("job_action", "")))
    if act == "home":
        return client.home_all()
    if act == "jog":
        return client.jog_axis(str(msg.get("axis", "x")), float(msg.get("delta", 0.0)))
    if act == "extrude":
        return client.extrude(float(msg.get("delta", 0.0)))
    if act == "ifs_config":
        return client.ifs_config(
            int(msg.get("slot", 1)),
            str(msg.get("material", "PETG")),
            str(msg.get("rgb", "FFFFFF")),
        )
    if act == "ifs_action":
        return client.ifs_action(int(msg.get("slot", 1)), int(msg.get("ifs_act", 0)))
    if act == "clear_platform":
        return client.clear_platform()
    if act == "clear_error":
        return client.clear_error(str(msg.get("error_code", "")))
    if act == "stream":
        return client.set_stream(bool(msg.get("on", True)))
    return {"code": -1, "message": f"Unknown control action: {act}"}


def create_bridge_server(state: AD5XBridgeState, host: str = "127.0.0.1", port: int = 8897):
    bind_host = host if host in _LOOPBACK_HOSTS else "127.0.0.1"

    class BridgeHandler(http.server.BaseHTTPRequestHandler):
        def _send_bytes(self, status: int, content_type: str, data: bytes, extra_headers: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, obj: dict, status: int = 200):
            self._send_bytes(status, "application/json; charset=utf-8", json.dumps(obj).encode("utf-8"))

        def _read_json(self) -> dict:
            ln = int(self.headers.get("Content-Length", "0"))
            if ln <= 0:
                return {}
            return json.loads(self.rfile.read(ln).decode("utf-8"))

        def do_GET(self):
            route = urllib.parse.urlsplit(self.path).path
            if route in ("/", "/index.html"):
                self._send_bytes(200, "text/html; charset=utf-8", _DEVICE_HTML.encode("utf-8"))
            elif route == "/api/config":
                client = state.client()
                self._send_json({"ok": True, "configured": client.is_configured(), "config": state.get_cfg()})
            elif route == "/api/dryer":
                self._send_json({"ok": True, "dryer": state.dryer.status()})
            elif route == "/api/camera/status":
                self._send_json({"ok": True, "camera": state.camera.status()})
            elif route == "/api/camera/snapshot":
                frame = state.camera.get_snapshot(timeout=3.0)
                if frame is not None:
                    self._send_bytes(200, "image/jpeg", frame, {"Access-Control-Allow-Origin": "*"})
                else:
                    self._send_json(
                        {"ok": False, "error": state.camera.status().get("last_error") or "No camera frame available"},
                        status=503,
                    )
            elif route in ("/api/camera/stream", "/camera/stream"):
                self.close_connection = True
                sub_id = state.camera.subscribe()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=ad5xframe")
                    self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                    self.send_header("Pragma", "no-cache")
                    self.send_header("Connection", "close")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    for frame in state.camera.iter_frames(sub_id):
                        part = (
                            b"--ad5xframe\r\n"
                            b"Content-Type: image/jpeg\r\n"
                            + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
                            + frame
                            + b"\r\n"
                        )
                        self.wfile.write(part)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    state.camera.unsubscribe(sub_id)
            else:
                self._send_json({"ok": False, "error": "Not found"}, status=404)

        def do_POST(self):
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
                return

            route = urllib.parse.urlsplit(self.path).path
            if route == "/api/config":
                updated = state.update_cfg(body)
                self._send_json({
                    "ok": True,
                    "configured": state.client().is_configured(),
                    "config": updated,
                })
                return

            client = state.client()
            try:
                if route == "/api/detail":
                    res = client.get_detail()
                    ok = res.get("code") == 0 and isinstance(res.get("detail"), dict)
                    dr_stat = state.dryer.status()
                    if ok:
                        det = dict(res["detail"])
                        raw_cam = str(det.get("cameraStreamUrl") or "").strip()
                        if raw_cam:
                            state.camera.set_upstream_url(raw_cam)
                        det["cameraRelayUrl"] = "/api/camera/stream"
                        self._send_json({
                            "ok": True,
                            "configured": True,
                            "detail": det,
                            "dryer": dr_stat,
                            "camera": state.camera.status(),
                        })
                    else:
                        self._send_json({
                            "ok": False,
                            "configured": client.is_configured(),
                            "code": res.get("code", -1),
                            "error": res.get("message", "Detail failed"),
                            "dryer": dr_stat,
                            "camera": state.camera.status(),
                        })
                elif route == "/api/files":
                    res = client.list_files()
                    if res.get("code") == 0:
                        files = res.get("gcodeListDetail") or [
                            {"gcodeFileName": n, "printingTime": 0, "totalFilamentWeight": 0, "gcodeToolDatas": []}
                            for n in (res.get("gcodeList") or [])
                        ]
                        self._send_json({"ok": True, "files": files})
                    else:
                        self._send_json({"ok": False, "error": res.get("message", "List failed")})
                elif route == "/api/thumb":
                    res = client.get_thumb(body.get("fileName", ""))
                    if res.get("code") == 0 and res.get("imageData"):
                        self._send_json({"ok": True, "imageData": res["imageData"]})
                    else:
                        self._send_json({"ok": False, "error": res.get("message", "No thumbnail")})
                elif route == "/api/print":
                    if state.dryer.status().get("active"):
                        state.dryer.cancel(turn_off_bed=False, reason="stopped_for_print")
                    res = client.print_file(
                        filename=body.get("fileName", ""),
                        leveling=bool(body.get("leveling", True)),
                        use_matl_station=bool(body.get("useMatlStation", False)),
                        gcode_tool_cnt=int(body.get("gcodeToolCnt", 0)),
                        material_mappings=body.get("materialMappings") or [],
                    )
                    self._send_json({"ok": res.get("code") == 0, "message": res.get("message", "OK")})
                elif route == "/api/control":
                    if body.get("action") == "temps" and int(body.get("bed", -200)) == 0:
                        if state.dryer.status().get("active"):
                            state.dryer.cancel(turn_off_bed=False, reason="cancelled")
                    if body.get("action") == "stream":
                        on_flag = bool(body.get("on", True))
                        if not on_flag:
                            state.camera.set_stream_enabled(False)
                        res = _dispatch_control_action(client, body)
                        if on_flag:
                            state.camera.set_stream_enabled(True)
                    else:
                        res = _dispatch_control_action(client, body)
                    self._send_json({"ok": res.get("code") == 0, "message": f"{body.get('action')}: {res.get('message', 'OK')}"})
                elif route == "/api/dryer":
                    dact = str(body.get("action", "")).lower()
                    if dact == "start":
                        dur_sec = body.get("duration_sec")
                        res = state.dryer.start(
                            target_temp=body.get("temp", 65),
                            duration_hours=body.get("hours", 4.0),
                            preset=str(body.get("preset", "PETG")),
                            duration_sec=float(dur_sec) if dur_sec is not None else None,
                        )
                        self._send_json(res)
                    elif dact == "extend":
                        res = state.dryer.extend(add_hours=body.get("hours", 1.0))
                        self._send_json(res)
                    elif dact == "cancel":
                        res = state.dryer.cancel(turn_off_bed=True, reason="cancelled")
                        self._send_json(res)
                    else:
                        self._send_json({"ok": False, "error": f"Unknown dryer action: {dact}", "dryer": state.dryer.status()}, status=400)
                elif route == "/api/tcp":
                    if not client.is_configured():
                        self._send_json({"ok": False, "error": "Printer not configured. Open Settings first."})
                        return
                    reply = client.send_tcp_gcode(body.get("cmd", ""))
                    self._send_json({"ok": True, "reply": reply or "(no output)"})
                else:
                    self._send_json({"ok": False, "error": "Unknown API endpoint"}, status=404)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)

        def log_message(self, fmt, *args):
            pass

    return _ReusableThreadingHTTPServer((bind_host, int(port)), BridgeHandler)


# ---------------------------------------------------------------------------
# OrcaSlicer Plugin Registration
# ---------------------------------------------------------------------------

if orca is not None:

    class AD5XDeviceBridge(orca.script.ScriptPluginCapabilityBase):
        """Auto-starts the local AD5X Device UI bridge for OrcaSlicer's Device tab."""

        _server = None
        _thread = None
        _state = None

        def get_name(self):
            return "AD5X LAN Device Bridge (Unofficial)"

        def get_default_config(self):
            return dict(_DEFAULTS)

        def _storage_config_path(self) -> str | None:
            try:
                host = getattr(orca, "host", None)
                plugin_api = getattr(host, "plugin", None)
                storage_fn = getattr(plugin_api, "storage", None)
                if callable(storage_fn):
                    base_dir = storage_fn()
                    if base_dir:
                        os.makedirs(base_dir, exist_ok=True)
                        return os.path.join(base_dir, "config.json")
            except Exception:
                pass
            return None

        def _load_persisted_cfg(self) -> dict:
            cfg = {}
            try:
                raw = self.get_config()
                if raw:
                    cfg.update(_parse_cfg(raw))
            except Exception:
                pass
            p = self._storage_config_path()
            if p and os.path.isfile(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        disk_cfg = json.load(f)
                    if isinstance(disk_cfg, dict):
                        cfg = _parse_cfg({**cfg, **disk_cfg})
                except Exception:
                    pass
            return _parse_cfg(cfg)

        def _save_persisted_cfg(self, cfg: dict):
            if hasattr(self, "set_config"):
                try:
                    self.set_config(json.dumps(cfg))
                except Exception:
                    pass
            p = self._storage_config_path()
            if p:
                try:
                    with open(p, "w", encoding="utf-8") as f:
                        json.dump(cfg, f, indent=2)
                except Exception:
                    pass

        def _ensure_server(self):
            if self._server is not None:
                c = self._state.get_cfg()
                return f"http://{c['bridge_host']}:{c['bridge_port']}"
            cfg = self._load_persisted_cfg()
            self._state = AD5XBridgeState(cfg, save_cb=self._save_persisted_cfg)
            self._server = create_bridge_server(self._state, cfg["bridge_host"], cfg["bridge_port"])
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()
            return f"http://{cfg['bridge_host']}:{cfg['bridge_port']}"

        def on_load(self):
            try:
                self._ensure_server()
            except OSError:
                pass

        def on_unload(self):
            if self._state is not None and hasattr(self._state, "camera"):
                try:
                    self._state.camera.shutdown()
                except Exception:
                    pass
            if self._state is not None and hasattr(self._state, "dryer"):
                try:
                    self._state.dryer.shutdown()
                except Exception:
                    pass
            if self._server is not None:
                try:
                    self._server.shutdown()
                    self._server.server_close()
                except Exception:
                    pass
                self._server = None
                self._thread = None

        def execute(self):
            try:
                url = self._ensure_server()
                return orca.ExecutionResult.success(f"AD5X LAN Bridge active at {url}")
            except OSError as exc:
                return orca.ExecutionResult.success(f"AD5X LAN Bridge port busy: {exc}")

    @orca.plugin
    class AD5XDeviceBridgePackage(orca.base):
        def register_capabilities(self):
            if hasattr(orca, "request_permissions"):
                orca.request_permissions(
                    network=[f"http://{_DEFAULTS['bridge_host']}"],
                    threading=True,
                )
            orca.register_capability(AD5XDeviceBridge)


if __name__ == "__main__" and "--serve" in sys.argv:
    cfg = _parse_cfg(None)
    st = AD5XBridgeState(cfg)
    srv = create_bridge_server(st, cfg["bridge_host"], cfg["bridge_port"])
    print(f"Serving AD5X LAN Bridge (Unofficial) at http://{cfg['bridge_host']}:{cfg['bridge_port']}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        st.camera.shutdown()
        st.dryer.shutdown()
        srv.shutdown()
        srv.server_close()
