#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
robot_gateway.py - 医疗机器人统一动作网关

在参考版本基础上新增血压计模块 (/api/blood_pressure/*)，
通过调用 bp_ble_bridge.py (:5033) 实现真实血压测量。

新增路由:
    POST /api/blood_pressure/start    - 开始血压测量
    POST /api/blood_pressure/stop     - 停止血压测量
    GET  /api/blood_pressure/latest   - 获取最新血压读数
    GET  /api/blood_pressure/status   - 获取血压计状态
    GET  /api/blood_pressure/history  - 获取血压测量历史

错误码 (BP_ERR_):
    BP_ERR_DEVICE_NOT_FOUND           - 设备未找到
    BP_ERR_DEVICE_DISCONNECTED        - 设备已断开
    BP_ERR_MEASUREMENT_IN_PROGRESS    - 正在测量中
    BP_ERR_MEASUREMENT_FAILED         - 测量失败
    BP_ERR_NO_DATA                    - 无数据
    BP_ERR_BRIDGE_UNREACHABLE         - BLE 桥接服务不可达
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse
from urllib import error, request


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_ms() -> int:
    return int(time.time() * 1000)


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


# ==================== BLE Bridge 客户端 ====================

class BpBridgeClient:
    """调用 bp_ble_bridge.py 的 HTTP API (带重试机制)"""

    def __init__(self, base_url: str, timeout_sec: float = 5.0, max_retries: int = 2) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_sec = timeout_sec
        self.max_retries = max_retries

    def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = None
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        last_error = None
        for attempt in range(self.max_retries + 1):
            if attempt > 0:
                time.sleep(0.5)  # 重试前短暂等待
            try:
                req = request.Request(url, data=data, headers=headers, method=method)
                with request.urlopen(req, timeout=self.timeout_sec) as resp:
                    raw = resp.read().decode("utf-8", errors="ignore")
                    result = json.loads(raw) if raw else {"ok": True}
                    return result if isinstance(result, dict) else {"ok": True, "raw": result}
            except error.HTTPError as exc:
                # 对 502/503/504 临时错误重试，其他 HTTP 错误直接返回
                if exc.code in (502, 503, 504) and attempt < self.max_retries:
                    last_error = f"HTTP {exc.code}"
                    print(f"[robot-gateway] bridge request failed (attempt {attempt+1}/{self.max_retries+1}): {last_error}, retrying...")
                    continue
                raw = exc.read().decode("utf-8", errors="ignore")
                try:
                    body = json.loads(raw) if raw else {}
                except Exception:
                    body = {"raw": raw}
                body.setdefault("ok", False)
                return body
            except Exception as exc:
                last_error = str(exc)
                if attempt < self.max_retries:
                    print(f"[robot-gateway] bridge request failed (attempt {attempt+1}/{self.max_retries+1}): {last_error}, retrying...")

        return {"ok": False, "error": f"bridge unreachable: {last_error}"}

    def health(self) -> Dict[str, Any]:
        return self._request("GET", "/health")

    def get_latest(self) -> Dict[str, Any]:
        return self._request("GET", "/latest")

    def get_status(self) -> Dict[str, Any]:
        return self._request("GET", "/status")

    def get_history(self, limit: int = 20) -> Dict[str, Any]:
        return self._request("GET", f"/history?limit={limit}")

    def connect_device(self) -> Dict[str, Any]:
        return self._request("POST", "/connect", {})

    def disconnect_device(self) -> Dict[str, Any]:
        return self._request("POST", "/disconnect", {})

    def start_measure(self) -> Dict[str, Any]:
        return self._request("POST", "/start", {})

    def stop_measure(self) -> Dict[str, Any]:
        return self._request("POST", "/stop", {})


# ==================== 网关状态 ====================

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
        # 血压计相关状态
        self.bp_measuring = False
        self.bp_last_reading: Optional[Dict[str, Any]] = None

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
                "blood_pressure": {
                    "measuring": self.bp_measuring,
                    "has_last_reading": self.bp_last_reading is not None,
                },
            }

    def record_action(self, action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            self.last_action = {
                "action": action,
                "payload": payload,
                "timestamp": _now(),
            }
            return self.snapshot()


# ==================== HTTP 处理器 ====================

class RobotGatewayHandler(BaseHTTPRequestHandler):
    state = RobotGatewayState()
    token = ""
    bp_bridge: Optional[BpBridgeClient] = None

    def do_GET(self) -> None:
        if not self._authorized():
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return

        parsed_url = urlparse(self.path)
        path = parsed_url.path

        if path == "/health":
            self._send_json(200, {
                "ok": True,
                "service": "medical_robot_gateway",
                "dry_run": True,
                "version": "1.1.0",
                "modules": ["vision", "speech", "medicine_box", "navigation", "arm", "blood_pressure"],
                "timestamp": _now(),
            })
            return

        if path == "/api/state":
            self._send_json(200, {"ok": True, "dry_run": True, "state": self.state.snapshot()})
            return

        if path == "/api/vision/latest":
            self._send_json(200, {"ok": True, "dry_run": True, "vision": self.state.snapshot().get("last_vision", {})})
            return

        # ---- 血压计路由 ----
        if path == "/api/blood_pressure/status":
            self._bp_get_status()
            return

        if path == "/api/blood_pressure/latest":
            self._bp_get_latest()
            return

        if path == "/api/blood_pressure/history":
            qs = parse_qs(parsed_url.query)
            limit_str = qs.get("limit", ["20"])[0]
            try:
                limit = int(limit_str)
            except ValueError:
                limit = 20
            self._bp_get_history(limit)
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
            # 血压计路由
            "/api/blood_pressure/start": self._bp_start,
            "/api/blood_pressure/stop": self._bp_stop,
            "/api/blood_pressure/connect": self._bp_connect,
            "/api/blood_pressure/disconnect": self._bp_disconnect,
        }
        handler = routes.get(self.path)
        if handler is None:
            self._send_json(404, {"ok": False, "error": "not found"})
            return

        status, response = handler(payload)
        self._send_json(status, response)

    # ==================== 原有 dry-run 处理器 ====================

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
            self.state.bp_measuring = False

        # 紧急停止时断开血压计硬件（安全关键）
        if self.bp_bridge:
            try:
                result = self.bp_bridge.disconnect_device()
                if not result.get("ok"):
                    print(f"[robot-gateway] emergency_stop: failed to disconnect BP device: {result.get('error')}")
            except Exception as exc:
                print(f"[robot-gateway] emergency_stop: exception disconnecting BP device: {exc}")

        return self._ok("arm.emergency_stop", payload)

    def _vision_update(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with self.state.lock:
            self.state.last_vision = payload
        return self._ok("vision.update", payload)

    # ==================== 血压计处理器 ====================

    def _bp_get_status(self) -> None:
        """获取血压计状态"""
        if not self.bp_bridge:
            self._send_json(503, {
                "ok": False,
                "error": "BP bridge not configured",
                "data": {
                    "device_connected": False,
                    "measuring": self.state.bp_measuring,
                    "measurement_state": "unknown",
                    "cuff_pressure": 0,
                    "bridge_available": False,
                },
            })
            return

        result = self.bp_bridge.get_status()
        if result.get("ok"):
            status_data = result.get("status", {})
            with self.state.lock:
                self.state.bp_measuring = bool(status_data.get("measuring", False))
            self._send_json(200, {"ok": True, "dry_run": status_data.get("dry_run", False), "data": status_data})
        else:
            self._send_json(503, {
                "ok": False,
                "error": result.get("error", "bridge unreachable"),
                "data": {
                    "device_connected": False,
                    "measuring": self.state.bp_measuring,
                    "bridge_available": False,
                },
            })

    def _bp_get_latest(self) -> None:
        """获取最新血压读数"""
        if not self.bp_bridge:
            self._send_json(503, {"ok": False, "error": "BP bridge not configured", "data": None})
            return

        result = self.bp_bridge.get_latest()
        if result.get("ok"):
            data = result.get("data")
            if data:
                with self.state.lock:
                    self.state.bp_last_reading = data
                self._send_json(200, {"ok": True, "dry_run": False, "data": data})
            else:
                self._send_json(404, {"ok": False, "error": "no reading yet", "data": None})
        else:
            self._send_json(503, {"ok": False, "error": result.get("error", "bridge error"), "data": None})

    def _bp_get_history(self, limit: int) -> None:
        """获取血压测量历史"""
        if not self.bp_bridge:
            self._send_json(200, {"ok": True, "dry_run": True, "data": [], "count": 0})
            return

        result = self.bp_bridge.get_history(limit)
        if result.get("ok"):
            self._send_json(200, {"ok": True, "dry_run": False, "data": result.get("data", []), "count": result.get("count", 0)})
        else:
            self._send_json(200, {"ok": False, "error": result.get("error", "bridge error"), "data": []})

    def _bp_connect(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """手动连接血压计"""
        if not self.bp_bridge:
            return 500, {"ok": False, "error": "BP bridge not configured", "error_code": "BP_ERR_BRIDGE_UNREACHABLE"}

        result = self.bp_bridge.connect_device()
        if result.get("ok"):
            return 200, {"ok": True, "message": result.get("message", ""), "action": "blood_pressure.connect"}
        else:
            return 500, {"ok": False, "error": result.get("message") or result.get("error", "connect failed"), "error_code": "BP_ERR_DEVICE_NOT_FOUND"}

    def _bp_start(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """开始血压测量"""
        if not self.bp_bridge:
            return 500, {"ok": False, "error": "BP bridge not configured", "error_code": "BP_ERR_BRIDGE_UNREACHABLE"}

        result = self.bp_bridge.start_measure()
        if result.get("ok"):
            with self.state.lock:
                self.state.bp_measuring = True
            return 200, {"ok": True, "message": result.get("message", ""), "action": "blood_pressure.start"}
        return 409, {"ok": False, "error": result.get("message") or result.get("error", "start failed"), "error_code": "BP_ERR_MEASUREMENT_FAILED"}

    def _bp_stop(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """停止血压测量"""
        if not self.bp_bridge:
            return 500, {"ok": False, "error": "BP bridge not configured", "error_code": "BP_ERR_BRIDGE_UNREACHABLE"}

        result = self.bp_bridge.stop_measure()
        if result.get("ok"):
            with self.state.lock:
                self.state.bp_measuring = False
            return 200, {"ok": True, "message": result.get("message", ""), "action": "blood_pressure.stop"}
        return 409, {"ok": False, "error": result.get("message") or result.get("error", "stop failed"), "error_code": "BP_ERR_MEASUREMENT_FAILED"}

    def _bp_disconnect(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """断开血压计"""
        if not self.bp_bridge:
            return 200, {"ok": True, "message": "no bridge configured"}

        result = self.bp_bridge.disconnect_device()
        if result.get("ok", True):
            with self.state.lock:
                self.state.bp_measuring = False
        return 200, {"ok": result.get("ok", True), "message": result.get("message", ""), "action": "blood_pressure.disconnect"}

    # ==================== 工具方法 ====================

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
    parser = argparse.ArgumentParser(description="Medical robot gateway with blood pressure support")
    parser.add_argument("--host", default=os.environ.get("ROBOT_GATEWAY_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("ROBOT_GATEWAY_PORT", "5022")))
    parser.add_argument("--token", default=os.environ.get("ROBOT_GATEWAY_TOKEN", ""))
    parser.add_argument("--bp-bridge-url",
                        default=os.environ.get("BP_BRIDGE_URL", "http://127.0.0.1:5033"),
                        help="Blood pressure BLE bridge URL")
    parser.add_argument("--bp-timeout", type=float, default=10.0,
                        help="Blood pressure bridge request timeout (seconds)")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    RobotGatewayHandler.token = args.token
    RobotGatewayHandler.bp_bridge = BpBridgeClient(args.bp_bridge_url, args.bp_timeout)

    server = ThreadingHTTPServer((args.host, args.port), RobotGatewayHandler)
    print(f"[robot-gateway] listening http://{args.host}:{args.port} dry_run=true")
    print(f"[robot-gateway] blood_pressure bridge -> {args.bp_bridge_url}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
