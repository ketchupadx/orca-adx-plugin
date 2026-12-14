"""Functional Test Suite for AD5X LAN Device Bridge (Unofficial).

Verifies:
  1. Unconfigured & Loopback Safety:
     - Blank default configuration (`ip`, `serial`, `check_code` == "")
     - `AD5XClient` returns `code == -2` cleanly when unconfigured
     - `_parse_cfg({"bridge_host": "0.0.0.0"})` enforces loopback `127.0.0.1`
     - `request_permissions` requests only `http://127.0.0.1` + `threading=True`
  2. Mock Bridge End-to-End:
     - `GET /` serves the independent WebUI without native `confirm()` popups
     - `GET/POST /api/config` fires persistence `save_cb`
     - `/api/detail`, `/api/files`, `/api/thumb`, `/api/print`, `/api/tcp`, and all 12
       `/api/control` schemas including `jobCtl_cmd` cancel, `stateCtrl_cmd`
       `setClearPlatform`, `errorCodeCtrl_cmd` `clearErrorCode`, and `ms_cmd` cancel
       (`slot: 3` -> `slot: 0`)
"""

import http.client
import http.server
import importlib.util
import json
import os
import re
import socket
import sys
import threading
import time
import types

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PLUGIN_PATH = os.path.join(REPO_ROOT, "ad5x_lan_bridge.py")


def install_mock_orca():
    orca = types.ModuleType("orca")
    script = types.ModuleType("orca.script")
    reqs = []
    caps = []

    class ScriptPluginCapabilityBase:
        def __init__(self):
            self._cfg = json.dumps(self.get_default_config())

        def get_config(self):
            return self._cfg

        def set_config(self, val):
            self._cfg = val

    class ExecutionResult:
        def __init__(self, ok=True, msg=""):
            self.ok = ok
            self.msg = msg

        @staticmethod
        def success(msg=""):
            return ExecutionResult(True, msg)

    script.ScriptPluginCapabilityBase = ScriptPluginCapabilityBase
    orca.script = script
    orca.ExecutionResult = ExecutionResult
    orca.base = object

    def _dec(cls):
        cls().register_capabilities()
        return cls

    orca.plugin = _dec
    orca.request_permissions = lambda **kw: reqs.append(kw)
    orca.register_capability = lambda c: caps.append(c)

    sys.modules["orca"] = orca
    sys.modules["orca.script"] = script
    return caps, reqs


def _http_call(port: int, method: str, path: str, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        raw_body = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json"} if body is not None else {}
        conn.request(method, path, body=raw_body, headers=hdrs)
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8", errors="replace")
    finally:
        conn.close()


def test_unconfigured_and_loopback_safety(mod, cap_cls, reqs):
    for k in ("ip", "serial", "check_code"):
        assert mod._DEFAULTS[k] == "", f"Default {k} must be blank"
    assert reqs and reqs[0] == {"network": ["http://127.0.0.1"], "threading": True}

    unconf = mod.AD5XClient("", "", "")
    assert unconf.is_configured() is False
    res = unconf.get_detail()
    assert res["code"] == -2

    loop_cfg = mod._parse_cfg({"bridge_host": "0.0.0.0", "bridge_port": 8897})
    assert loop_cfg["bridge_host"] == "127.0.0.1"

    st = mod.AD5XBridgeState()
    srv = mod.create_bridge_server(st, "0.0.0.0", 0)
    assert srv.server_address[0] == "127.0.0.1"
    bport = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg_r = json.loads(_http_call(bport, "GET", "/api/config")[1])
        assert cfg_r["ok"] is True and cfg_r["configured"] is False
        det_r = json.loads(_http_call(bport, "POST", "/api/detail", {})[1])
        assert det_r["ok"] is False and det_r["configured"] is False and det_r["code"] == -2
    finally:
        srv.shutdown()
        srv.server_close()

    cap = cap_cls()
    assert cap.get_name() == "AD5X LAN Device Bridge (Unofficial)"
    print("[PASS] 1. Unconfigured blank defaults (code == -2) and strict loopback binding verified")


def test_mock_bridge_e2e(mod):
    recorded = []

    class MockPrinterHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(ln).decode("utf-8"))
            recorded.append((self.path, body))
            if self.path == "/detail":
                resp = {
                    "code": 0,
                    "message": "Success",
                    "detail": {
                        "name": "AD5X-SIM",
                        "status": "ready",
                        "rightTemp": 25.0,
                        "platTemp": 60.0,
                        "matlStationInfo": {"slotCnt": 4, "currentSlot": 1, "slotInfos": []},
                    },
                }
            elif self.path == "/gcodeList":
                resp = {
                    "code": 0,
                    "gcodeList": ["sample.gcode.3mf"],
                    "gcodeListDetail": [
                        {
                            "gcodeFileName": "sample.gcode.3mf",
                            "printingTime": 120,
                            "useMatlStation": True,
                            "gcodeToolCnt": 1,
                            "gcodeToolDatas": [{"toolId": 0, "slotId": 2, "materialName": "PETG", "materialColor": "#0EA5E9", "filamentWeight": 12.0}],
                        }
                    ],
                }
            elif self.path == "/gcodeThumb":
                resp = {"code": 0, "imageData": "iVBORw0KGgo="}
            else:
                resp = {"code": 0, "message": "Success"}
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt, *args):
            pass

    mock_http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockPrinterHandler)
    mock_http_port = mock_http.server_address[1]
    threading.Thread(target=mock_http.serve_forever, daemon=True).start()

    tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tcp_sock.bind(("127.0.0.1", 0))
    tcp_sock.listen(4)
    mock_tcp_port = tcp_sock.getsockname()[1]
    tcp_stop = threading.Event()

    def _tcp_loop():
        tcp_sock.settimeout(0.2)
        while not tcp_stop.is_set():
            try:
                conn, _ = tcp_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.recv(1024)
                conn.sendall(b"CMD M115 Received.\r\nSN:SNSIM\r\nok\r\n")

    threading.Thread(target=_tcp_loop, daemon=True).start()

    saved_cfgs = []
    state = mod.AD5XBridgeState(
        {"ip": "127.0.0.1", "http_port": mock_http_port, "tcp_port": mock_tcp_port, "serial": "SNSIM000", "check_code": "12345678"},
        save_cb=lambda c: saved_cfgs.append(c),
    )
    bridge = mod.create_bridge_server(state, "127.0.0.1", 0)
    bport = bridge.server_address[1]
    threading.Thread(target=bridge.serve_forever, daemon=True).start()

    try:
        st_code, html = _http_call(bport, "GET", "/")
        assert st_code == 200
        for tok in (
            "AD5X LAN Bridge", "UNOFFICIAL", "armConfirm", 'data-ifs-act="0,2"',
            "setup-banner", "Not affiliated with Zhejiang Flashforge",
            'id="dry-preset"', 'id="btn-dry-start"', 'id="btn-ui-lock"',
            "ui-locked", "setUiLocked", "/api/camera/stream", "@media (max-width: 820px)",
        ):
            assert tok in html, f"Missing UI token: {tok}"
        assert not re.search(r"\bconfirm\s*\(", html), "Native confirm() must not be present"
        assert "cimg.src = camUrl" not in html, "Direct printer cameraStreamUrl must not be assigned to <img>"
        assert "t.slotId || 0) + 1" not in html

        cfg_upd = json.loads(_http_call(bport, "POST", "/api/config", {"poll_interval_sec": 2.5})[1])
        assert cfg_upd["ok"] is True and cfg_upd["configured"] is True
        assert saved_cfgs and saved_cfgs[-1]["poll_interval_sec"] == 2.5

        assert json.loads(_http_call(bport, "POST", "/api/detail", {})[1])["ok"] is True
        assert json.loads(_http_call(bport, "POST", "/api/files", {})[1])["ok"] is True
        assert json.loads(_http_call(bport, "POST", "/api/thumb", {"fileName": "sample.gcode.3mf"})[1])["imageData"] == "iVBORw0KGgo="

        tcp_res = json.loads(_http_call(bport, "POST", "/api/tcp", {"cmd": "~M115"})[1])
        assert tcp_res["ok"] is True and "SNSIM" in tcp_res["reply"]

        ctrl_actions = [
            {"action": "light", "on": True},
            {"action": "temps", "nozzle": 240, "bed": 70},
            {"action": "print_ctrl", "speed": 100, "z_offset": -0.02, "cooling_fan": 50},
            {"action": "job", "job_action": "pause"},
            {"action": "job", "job_action": "cancel"},
            {"action": "home"},
            {"action": "jog", "axis": "x", "delta": 10},
            {"action": "extrude", "delta": -10},
            {"action": "ifs_config", "slot": 2, "material": "PETG", "rgb": "#0EA5E9"},
            {"action": "ifs_action", "slot": 2, "ifs_act": 0},
            {"action": "ifs_action", "slot": 3, "ifs_act": 2},
            {"action": "clear_platform"},
            {"action": "clear_error", "error_code": "E0048"},
            {"action": "stream", "on": False},
        ]
        for c in ctrl_actions:
            resp = json.loads(_http_call(bport, "POST", "/api/control", c)[1])
            assert resp["ok"] is True

        pr = json.loads(
            _http_call(
                bport,
                "POST",
                "/api/print",
                {
                    "fileName": "sample.gcode.3mf",
                    "leveling": True,
                    "useMatlStation": True,
                    "gcodeToolCnt": 1,
                    "materialMappings": [{"toolId": 0, "slotId": 2, "materialName": "PETG", "toolMaterialColor": "#0EA5E9", "slotMaterialColor": "#0EA5E9"}],
                },
            )[1]
        )
        assert pr["ok"] is True

        payloads = [b["payload"] for p, b in recorded if p == "/control"]
        assert {"cmd": "jobCtl_cmd", "args": {"jobID": "", "action": "cancel"}} in payloads
        assert {"cmd": "stateCtrl_cmd", "args": {"action": "setClearPlatform"}} in payloads
        assert {"cmd": "errorCodeCtrl_cmd", "args": {"action": "clearErrorCode", "errorCode": "E0048"}} in payloads
        assert {"cmd": "ms_cmd", "args": {"slot": 0, "action": 2}} in payloads

        seen_cmds = {pl["cmd"] for pl in payloads}
        expected_cmds = {
            "lightControl_cmd", "temperatureCtl_cmd", "printerCtl_cmd", "jobCtl_cmd",
            "homingCtrl_cmd", "moveCtrl_cmd", "extrudeCtrl_cmd", "msConfig_cmd",
            "ms_cmd", "stateCtrl_cmd", "errorCodeCtrl_cmd", "streamCtrl_cmd",
        }
        assert expected_cmds <= seen_cmds, f"Missing commands: {expected_cmds - seen_cmds}"
        print("[PASS] 2. Mock Bridge E2E: clean UI, save_cb, TCP, and all 12 AD5X /control payloads verified")
    finally:
        tcp_stop.set()
        tcp_sock.close()
        bridge.shutdown()
        bridge.server_close()
        mock_http.shutdown()
        mock_http.server_close()


def test_bed_dryer_e2e(mod):
    mock_status = {"status": "ready"}
    recorded = []

    class MockDryerPrinter(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(ln).decode("utf-8"))
            recorded.append((self.path, body))
            if self.path == "/detail":
                resp = {"code": 0, "message": "Success", "detail": {"name": "AD5X-SIM", "status": mock_status["status"], "rightTemp": 25.0, "platTemp": 65.0}}
            else:
                resp = {"code": 0, "message": "Success"}
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt, *args):
            pass

    mock_srv = mod._ReusableThreadingHTTPServer(("127.0.0.1", 0), MockDryerPrinter)
    mock_port = mock_srv.server_address[1]
    threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

    state = mod.AD5XBridgeState(
        {"ip": "127.0.0.1", "http_port": mock_port, "serial": "SNSIM000", "check_code": "12345678"},
        keepalive_interval_sec=0.10,
    )
    bridge = mod.create_bridge_server(state, "127.0.0.1", 0)
    bport = bridge.server_address[1]
    threading.Thread(target=bridge.serve_forever, daemon=True).start()

    try:
        r_start = json.loads(_http_call(bport, "POST", "/api/dryer", {"action": "start", "temp": 65, "duration_sec": 0.35, "preset": "PETG"})[1])
        assert r_start["ok"] is True and r_start["dryer"]["active"] is True and r_start["dryer"]["target_temp"] == 65
        assert any(
            p == "/control" and b.get("payload") == {"cmd": "temperatureCtl_cmd", "args": {"rightNozzle": 0, "platform": 65}}
            for p, b in recorded
        )
        time.sleep(0.55)
        dr_done = json.loads(_http_call(bport, "GET", "/api/dryer")[1])["dryer"]
        assert dr_done["active"] is False and dr_done["state"] == "completed" and dr_done["keepalive_count"] >= 1
        assert any(
            p == "/control" and b.get("payload") == {"cmd": "temperatureCtl_cmd", "args": {"platform": 0}}
            for p, b in recorded
        )

        recorded.clear()
        r_4h = json.loads(_http_call(bport, "POST", "/api/dryer", {"action": "start", "temp": 80, "hours": 4, "preset": "ABS/ASA"})[1])
        assert r_4h["ok"] is True and abs(r_4h["dryer"]["duration_sec"] - 14400.0) < 1.0
        r_ext = json.loads(_http_call(bport, "POST", "/api/dryer", {"action": "extend", "hours": 1})[1])
        assert r_ext["ok"] is True and r_ext["dryer"]["duration_sec"] >= 17998.0
        r_can = json.loads(_http_call(bport, "POST", "/api/dryer", {"action": "cancel"})[1])
        assert r_can["ok"] is True and r_can["dryer"]["active"] is False and r_can["dryer"]["state"] == "cancelled"

        recorded.clear()
        _http_call(bport, "POST", "/api/dryer", {"action": "start", "temp": 55, "hours": 4, "preset": "TPU"})
        _http_call(bport, "POST", "/api/control", {"action": "temps", "nozzle": 0, "bed": 0})
        assert json.loads(_http_call(bport, "GET", "/api/dryer")[1])["dryer"]["active"] is False

        mock_status["status"] = "printing"
        r_blk = json.loads(_http_call(bport, "POST", "/api/dryer", {"action": "start", "temp": 65, "hours": 4, "preset": "PETG"})[1])
        assert r_blk["ok"] is False and "printing" in r_blk["message"].lower()
        print("[PASS] 3. Bed Spool Dryer E2E: start, keepalive, completion bed-off, +1h extend, cancel, Cooldown disarm & print guard")
    finally:
        state.dryer.shutdown()
        state.camera.shutdown()
        bridge.shutdown()
        bridge.server_close()
        mock_srv.shutdown()
        mock_srv.server_close()


def _read_stream_jpegs(host: str, port: int, path: str, stop_ev: threading.Event, out_frames: list, ready_ev: threading.Event, out_hdr: dict):
    conn = http.client.HTTPConnection(host, port, timeout=5.0)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        out_hdr["status"] = resp.status
        out_hdr["ctype"] = resp.getheader("Content-Type", "")
        ready_ev.set()
        buf = bytearray()
        marker = b"--ad5xframe"
        while not stop_ev.is_set():
            chunk = resp.read1(8192) if hasattr(resp, "read1") else resp.read(2048)
            if not chunk:
                break
            buf.extend(chunk)
            while True:
                idx = buf.find(marker)
                if idx == -1:
                    break
                if idx > 0:
                    del buf[:idx]
                sep = buf.find(b"\r\n\r\n", len(marker))
                if sep == -1:
                    break
                hdr_bytes = bytes(buf[len(marker):sep])
                cl = None
                for hline in hdr_bytes.splitlines():
                    if b":" in hline:
                        hk, hv = hline.split(b":", 1)
                        if hk.strip().lower() == b"content-length":
                            cl = int(hv.strip())
                            break
                if cl is None:
                    nxt = buf.find(marker, sep + 4)
                    if nxt == -1:
                        break
                    frame = bytes(buf[sep + 4:nxt]).rstrip(b"\r\n")
                    del buf[:nxt]
                else:
                    need = sep + 4 + cl
                    if len(buf) < need:
                        break
                    frame = bytes(buf[sep + 4:need])
                    del buf[:need]
                if frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9"):
                    out_frames.append(frame)
    except Exception:
        ready_ev.set()
    finally:
        try:
            conn.close()
        except Exception:
            pass


def test_camera_relay_e2e(mod):
    stats = {"active": 0, "max_concurrent": 0, "connects": 0, "frames_c1": 0}
    stats_lock = threading.Lock()
    srv_stop = threading.Event()

    class SingleSlotMJPEGHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            with stats_lock:
                if stats["active"] >= 1:
                    return
                stats["active"] += 1
                stats["max_concurrent"] = max(stats["max_concurrent"], stats["active"])
                stats["connects"] += 1
                conn_id = stats["connects"]
            try:
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=boundarydonotcross")
                self.end_headers()
                idx = 0
                while not srv_stop.is_set():
                    idx += 1
                    payload = b"\xff\xd8\xff\xe0MOCKJPEG-" + f"{conn_id}-{idx}".encode("ascii") + b"\xff\xd9"
                    part = (
                        b"--boundarydonotcross\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
                        + payload
                        + b"\r\n"
                    )
                    self.wfile.write(part)
                    self.wfile.flush()
                    if conn_id == 1:
                        with stats_lock:
                            stats["frames_c1"] += 1
                            should_drop = stats["frames_c1"] >= 6
                        if should_drop:
                            break
                    time.sleep(0.03)
            except Exception:
                pass
            finally:
                with stats_lock:
                    stats["active"] -= 1

        def log_message(self, fmt, *args):
            pass

    cam_srv = mod._ReusableThreadingHTTPServer(("127.0.0.1", 0), SingleSlotMJPEGHandler)
    cam_port = cam_srv.server_address[1]
    threading.Thread(target=cam_srv.serve_forever, daemon=True).start()

    class MockCamPrinter(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(ln)
            if self.path == "/detail":
                resp = {
                    "code": 0,
                    "message": "Success",
                    "detail": {
                        "name": "AD5X-SIM",
                        "status": "printing",
                        "rightTemp": 250.0,
                        "platTemp": 80.0,
                        "cameraStreamUrl": f"http://127.0.0.1:{cam_port}/?action=stream",
                    },
                }
            else:
                resp = {"code": 0, "message": "Success"}
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt, *args):
            pass

    prn_srv = mod._ReusableThreadingHTTPServer(("127.0.0.1", 0), MockCamPrinter)
    prn_port = prn_srv.server_address[1]
    threading.Thread(target=prn_srv.serve_forever, daemon=True).start()

    state = mod.AD5XBridgeState(
        {"ip": "127.0.0.1", "http_port": prn_port, "serial": "SNSIM000", "check_code": "12345678"},
        camera_idle_grace_sec=0.20,
        camera_reconnect_sec=0.05,
    )
    bridge = mod.create_bridge_server(state, "127.0.0.1", 0)
    bport = bridge.server_address[1]
    threading.Thread(target=bridge.serve_forever, daemon=True).start()

    stops = [threading.Event() for _ in range(3)]
    frames = [[], [], []]
    hdrs = [{}, {}, {}]
    readies = [threading.Event() for _ in range(3)]
    threads = []

    try:
        det = json.loads(_http_call(bport, "POST", "/api/detail", {})[1])
        assert det["ok"] is True and det["detail"]["cameraRelayUrl"] == "/api/camera/stream"

        for i in range(3):
            t = threading.Thread(
                target=_read_stream_jpegs,
                args=("127.0.0.1", bport, f"/api/camera/stream?s={i}", stops[i], frames[i], readies[i], hdrs[i]),
                daemon=True,
            )
            threads.append(t)
            t.start()
        for r in readies:
            assert r.wait(timeout=3.0)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if all(len(fl) >= 3 for fl in frames) and stats["connects"] >= 2:
                break
            time.sleep(0.04)

        for i in range(3):
            assert hdrs[i].get("status") == 200
            assert "multipart/x-mixed-replace" in hdrs[i].get("ctype", "")
            assert len(frames[i]) >= 3

        assert stats["max_concurrent"] == 1
        assert stats["connects"] >= 2

        st_res = json.loads(_http_call(bport, "GET", "/api/camera/status")[1])["camera"]
        assert st_res["clients"] == 3 and st_res["connected"] is True and st_res["frames_total"] >= 3

        conn = http.client.HTTPConnection("127.0.0.1", bport, timeout=3.0)
        conn.request("GET", "/api/camera/snapshot")
        sresp = conn.getresponse()
        sbody = sresp.read()
        sctype = sresp.getheader("Content-Type", "")
        conn.close()
        assert sresp.status == 200 and sctype == "image/jpeg"
        assert sbody.startswith(b"\xff\xd8") and sbody.endswith(b"\xff\xd9")
        assert stats["max_concurrent"] == 1

        for ev in stops:
            ev.set()
        for t in threads:
            t.join(timeout=2.0)

        d3 = time.monotonic() + 2.0
        while time.monotonic() < d3 and stats["active"] > 0:
            time.sleep(0.05)
        assert stats["active"] == 0

        r_off = json.loads(_http_call(bport, "POST", "/api/control", {"action": "stream", "on": False})[1])
        assert r_off["ok"] is True
        assert json.loads(_http_call(bport, "GET", "/api/camera/status")[1])["camera"]["stopped"] is True
        print(f"[PASS] 4. Camera Relay E2E: 3 concurrent viewers, max_upstream={stats['max_concurrent']}, reconnects={stats['connects']}, snapshot JPEG OK, idle release OK")
    finally:
        for ev in stops:
            ev.set()
        srv_stop.set()
        state.camera.shutdown()
        state.dryer.shutdown()
        bridge.shutdown()
        bridge.server_close()
        cam_srv.shutdown()
        cam_srv.server_close()
        prn_srv.shutdown()
        prn_srv.server_close()


def main():
    caps, reqs = install_mock_orca()
    spec = importlib.util.spec_from_file_location("ad5x_lan_bridge", PLUGIN_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    test_unconfigured_and_loopback_safety(mod, caps[0], reqs)
    test_mock_bridge_e2e(mod)
    test_bed_dryer_e2e(mod)
    test_camera_relay_e2e(mod)


if __name__ == "__main__":
    main()
