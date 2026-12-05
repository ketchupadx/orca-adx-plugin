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
        for tok in ("AD5X LAN Bridge", "UNOFFICIAL", "armConfirm", 'data-ifs-act="0,2"', "setup-banner", "Not affiliated with Zhejiang Flashforge"):
            assert tok in html, f"Missing UI token: {tok}"
        assert not re.search(r"\bconfirm\s*\(", html), "Native confirm() must not be present"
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


def main():
    caps, reqs = install_mock_orca()
    spec = importlib.util.spec_from_file_location("ad5x_lan_bridge", PLUGIN_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    test_unconfigured_and_loopback_safety(mod, caps[0], reqs)
    test_mock_bridge_e2e(mod)


if __name__ == "__main__":
    main()
