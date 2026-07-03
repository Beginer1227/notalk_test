from __future__ import annotations

import argparse
import json
import os
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_json_body(handler: BaseHTTPRequestHandler) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    length_raw = handler.headers.get("Content-Length", "0")
    try:
        length = int(length_raw)
    except ValueError:
        return None, "invalid Content-Length"

    if length <= 0:
        return {}, None

    raw = handler.rfile.read(length)
    if not raw:
        return {}, None

    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None, "invalid JSON body"

    if not isinstance(data, dict):
        return None, "JSON body must be an object"

    return data, None


class RobotGatewayState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.navigation_target = ""
        self.navigation_running = False
        self.medicine_box_open = False
        self.arm_running = False
        self.arm_motor_id = ""
        self.emergency_stopped = False
        self.last_speech = ""
        self.last_vision: Dict[str, Any] = {}
        self.last_action: Dict[str, Any] = {}

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "navigation_target": self.navigation_target,
                "navigation_running": self.navigation_running,
                "medicine_box_open": self.medicine_box_open,
                "arm_running": self.arm_running,
                "arm_motor_id": self.arm_motor_id,
                "emergency_stopped": self.emergency_stopped,
                "last_speech": self.last_speech,
                "last_vision": self.last_vision,
                "last_action": self.last_action,
            }

    def record_action(self, action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            self.last_action = {
                "action": action,
                "payload": payload,
                "timestamp": _now(),
            }
            return self.snapshot()


class RobotGatewayHandler(BaseHTTPRequestHandler):
    state = RobotGatewayState()
    token = ""

    def do_GET(self) -> None:
        if not self._authorized():
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return

        if self.path == "/health":
            self._send_json(200, {"ok": True, "service": "medical_robot_gateway", "dry_run": True, "timestamp": _now()})
            return

        if self.path == "/api/state":
            self._send_json(200, {"ok": True, "dry_run": True, "state": self.state.snapshot()})
            return

        if self.path == "/api/vision/latest":
            self._send_json(200, {"ok": True, "dry_run": True, "vision": self.state.snapshot().get("last_vision", {})})
            return

        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        if not self._authorized():
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return

        payload, err = _read_json_body(self)
        if err:
            self._send_json(400, {"ok": False, "error": err})
            return
        payload = payload or {}

        routes = {
            "/api/speech/say": self._speech_say,
            "/api/medicine_box/open": self._medicine_box_open,
            "/api/medicine_box/close": self._medicine_box_close,
            "/api/navigation/go_to": self._navigation_go_to,
            "/api/navigation/stop": self._navigation_stop,
            "/api/arm/start_motor": self._arm_start_motor,
            "/api/arm/stop": self._arm_stop,
            "/api/arm/emergency_stop": self._arm_emergency_stop,
            "/api/vision/update": self._vision_update,
        }
        handler = routes.get(self.path)
        if handler is None:
            self._send_json(404, {"ok": False, "error": "not found"})
            return

        status, response = handler(payload)
        self._send_json(status, response)

    def _speech_say(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        text = str(payload.get("text") or "").strip()
        if not text:
            return 400, {"ok": False, "error": "text required"}
        with self.state.lock:
            self.state.last_speech = text
        return self._ok("speech.say", payload)

    def _medicine_box_open(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with self.state.lock:
            self.state.medicine_box_open = True
        return self._ok("medicine_box.open", payload)

    def _medicine_box_close(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with self.state.lock:
            self.state.medicine_box_open = False
        return self._ok("medicine_box.close", payload)

    def _navigation_go_to(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        target = str(payload.get("target") or payload.get("goal") or "").strip()
        if not target:
            return 400, {"ok": False, "error": "target required"}
        with self.state.lock:
            self.state.navigation_target = target
            self.state.navigation_running = True
        return self._ok("navigation.go_to", payload)

    def _navigation_stop(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with self.state.lock:
            self.state.navigation_running = False
        return self._ok("navigation.stop", payload)

    def _arm_start_motor(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        motor_id = str(payload.get("motor_id") or payload.get("motorId") or "").strip()
        if not motor_id:
            return 400, {"ok": False, "error": "motor_id required"}
        with self.state.lock:
            if self.state.emergency_stopped:
                return 409, {"ok": False, "error": "emergency stopped"}
            self.state.arm_running = True
            self.state.arm_motor_id = motor_id
        return self._ok("arm.start_motor", payload)

    def _arm_stop(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with self.state.lock:
            self.state.arm_running = False
            self.state.arm_motor_id = ""
        return self._ok("arm.stop", payload)

    def _arm_emergency_stop(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with self.state.lock:
            self.state.emergency_stopped = True
            self.state.arm_running = False
            self.state.arm_motor_id = ""
            self.state.navigation_running = False
        return self._ok("arm.emergency_stop", payload)

    def _vision_update(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with self.state.lock:
            self.state.last_vision = payload
        return self._ok("vision.update", payload)

    def _ok(self, action: str, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        state = self.state.record_action(action, payload)
        print(f"[robot-gateway] action={action} dry_run=true payload={json.dumps(payload, ensure_ascii=False)}", flush=True)
        return 200, {"ok": True, "dry_run": True, "action": action, "request": payload, "state": state, "timestamp": _now()}

    def _authorized(self) -> bool:
        if not self.token:
            return True
        auth = self.headers.get("Authorization", "")
        return auth == f"Bearer {self.token}"

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[robot-gateway] {self.address_string()} {self.command} {self.path} {fmt % args}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Medical robot gateway dry-run service")
    parser.add_argument("--host", default=os.environ.get("ROBOT_GATEWAY_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("ROBOT_GATEWAY_PORT", "5022")))
    parser.add_argument("--token", default=os.environ.get("ROBOT_GATEWAY_TOKEN", ""))
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    RobotGatewayHandler.token = args.token
    server = ThreadingHTTPServer((args.host, args.port), RobotGatewayHandler)
    print(f"[robot-gateway] listening http://{args.host}:{args.port} dry_run=true")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

