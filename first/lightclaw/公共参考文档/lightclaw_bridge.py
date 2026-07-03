from __future__ import annotations

import argparse
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib import error, request


LIGHTCLAW_DEFAULT_URL = "http://127.0.0.1:8088"
ROBOT_GATEWAY_DEFAULT_URL = "http://127.0.0.1:5022"


def _read_json_body(handler: BaseHTTPRequestHandler) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    length_raw = handler.headers.get("Content-Length", "0")
    try:
        length = int(length_raw)
    except ValueError:
        return None, "invalid Content-Length"

    if length <= 0:
        return {}, None

    body = handler.rfile.read(length)
    if not body:
        return {}, None

    try:
        parsed = json.loads(body.decode("utf-8"))
    except Exception:
        return None, "invalid JSON body"

    if not isinstance(parsed, dict):
        return None, "JSON body must be an object"

    return parsed, None


def _extract_text(payload: Dict[str, Any]) -> str:
    for key in ("instruction", "message", "text", "prompt", "input", "content"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _extract_structured_target(payload: Dict[str, Any]) -> str:
    target = payload.get("target_point") or payload.get("target") or payload.get("goal")
    if isinstance(target, str) and target.strip():
        return target.strip()

    params = payload.get("params")
    if isinstance(params, dict):
        for key in ("target_point", "target", "goal", "bed"):
            value = params.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()

    return ""


def _normalize_skill_name(payload: Dict[str, Any]) -> str:
    for key in ("preferred_skill", "skill", "action"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _unwrap_gateway_payload(payload: Dict[str, Any]) -> Tuple[str, Dict[str, Any], str, bool]:
    tool = payload.get("tool")
    args = payload.get("args")
    session_key = payload.get("sessionKey") or payload.get("session_key") or "robot"
    dry_run = bool(payload.get("dryRun") or payload.get("dry_run"))

    tool_name = tool.strip() if isinstance(tool, str) else ""
    args_obj = args if isinstance(args, dict) else payload
    session = session_key.strip() if isinstance(session_key, str) and session_key.strip() else "robot"
    return tool_name, args_obj, session, dry_run


def _build_task_text(payload: Dict[str, Any], route: str, tool: str) -> Tuple[Optional[str], Optional[str]]:
    preferred_skill = _normalize_skill_name(payload)
    target_point = _extract_structured_target(payload)

    params = payload.get("params")
    params_obj = params if isinstance(params, dict) else {}

    instruction = _extract_text(payload)
    if not instruction:
        if preferred_skill in ("set_nav_goal", "set_nav_goal_mock") and target_point:
            instruction = f"请导航到{target_point}"
        elif preferred_skill == "speak":
            text = params_obj.get("text")
            if isinstance(text, str) and text.strip():
                instruction = text.strip()
        elif preferred_skill == "arm_start_motor":
            instruction = "请执行机械臂动作"

    event_name = payload.get("event")
    event = event_name.strip() if isinstance(event_name, str) and event_name.strip() else ""

    if route == "/reply" or tool == "robot_manual_reply" or event == "manual_reply":
        text = _extract_text(payload)
        if not text:
            return None, "text/message required"
        return f"人工回复事件：{text}", None

    if route == "/cancel" or tool == "robot_task_cancel" or event == "task_cancelled":
        task_id = str(payload.get("task_id") or "task-unknown")
        return f"取消机器人任务：task_id={task_id}。请只确认收到取消请求，暂时不要控制机器人运动。", None

    if route == "/event" or tool == "vision_event":
        if event:
            return f"收到视觉/系统事件：{json.dumps(payload, ensure_ascii=False)}。请分析事件含义，开发调试阶段只给出建议，不要控制机器人运动。", None
        return f"收到视觉/系统事件：{json.dumps(payload, ensure_ascii=False)}。开发调试阶段只分析，不要控制机器人运动。", None

    if instruction:
        task_id = str(payload.get("task_id") or f"lc-task-{int(time.time())}")
        details: Dict[str, Any] = {
            "task_id": task_id,
            "instruction": instruction,
        }
        if preferred_skill:
            details["preferred_skill"] = preferred_skill
        if target_point:
            details["target_point"] = target_point
        if params_obj:
            details["params"] = params_obj
        return f"收到机器人任务：{json.dumps(details, ensure_ascii=False)}。当前是 LightClaw 迁移开发调试阶段，请先理解任务并回复处理计划，不要直接控制机器人运动。", None

    return None, "instruction/message/text or structured payload required"


def _parse_sse_text(raw: str) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    current: Dict[str, Any] = {}
    data_lines: List[str] = []

    def flush() -> None:
        if not current and not data_lines:
            return
        item = dict(current)
        if data_lines:
            data = "\n".join(data_lines)
            try:
                item["data"] = json.loads(data)
            except Exception:
                item["data"] = data
        events.append(item)
        current.clear()
        data_lines.clear()

    for line in raw.splitlines():
        if not line.strip():
            flush()
            continue
        if line.startswith("event:"):
            current["event"] = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].strip())

    flush()
    return events


def _extract_assistant_text(events: List[Dict[str, Any]]) -> str:
    completed_text = ""
    deltas: List[str] = []

    for item in events:
        data = item.get("data")
        if not isinstance(data, dict):
            continue

        content = data.get("content")
        if isinstance(content, list):
            text_parts: List[str] = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    text = part.get("text")
                    if isinstance(text, str):
                        text_parts.append(text)
            if text_parts:
                completed_text = "".join(text_parts).strip()

        delta = data.get("delta")
        if isinstance(delta, dict) and delta.get("type") == "text":
            text = delta.get("text")
            if isinstance(text, str):
                deltas.append(text)

    if completed_text:
        return completed_text
    return "".join(deltas).strip()


def _summarize_sse_events(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    event_types: List[str] = []
    turn_id = ""
    message_id = ""

    for item in events:
        data = item.get("data")
        if not isinstance(data, dict):
            continue
        event_type = data.get("type")
        if isinstance(event_type, str):
            event_types.append(event_type)
        if not turn_id and isinstance(data.get("turn_id"), str):
            turn_id = data["turn_id"]
        if not message_id and isinstance(data.get("message_id"), str):
            message_id = data["message_id"]

    return {
        "event_count": len(events),
        "last_event_type": event_types[-1] if event_types else "",
        "turn_id": turn_id,
        "message_id": message_id,
    }


def _run_lightclaw_background(client: "LightClawClient", text: str, session_id: str, user_id: str, source: str) -> None:
    try:
        result = client.process(text=text, session_id=session_id, user_id=user_id, source=source)
        print(f"[lightclaw-bridge] background result ok={result.get('ok')} status={result.get('status')} turn_id={result.get('turn_id', '')}")
    except Exception as exc:
        print(f"[lightclaw-bridge] background error: {exc}")


def _sync_vision_to_robot_gateway(base_url: str, payload: Dict[str, Any], timeout_sec: float = 1.5) -> None:
    url = f"{base_url.rstrip('/')}/api/vision/update"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with request.urlopen(req, timeout=timeout_sec) as resp:
            print(f"[lightclaw-bridge] vision synced to robot_gateway status={resp.status} event={payload.get('event', '')}")
    except Exception as exc:
        print(f"[lightclaw-bridge] vision sync skipped: {exc}")


class LightClawClient:
    def __init__(self, base_url: str, password: str, timeout_sec: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.password = password
        self.timeout_sec = timeout_sec
        self.token = ""

    def login(self) -> str:
        if not self.password:
            raise RuntimeError("LightClaw password is required")

        payload = {"password": self.password}
        status, body = self._request_json("POST", "/api/auth/login", payload, token="")
        if status != 200:
            raise RuntimeError(f"LightClaw login failed: status={status} body={body}")
        token = body.get("token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise RuntimeError("LightClaw login response missing token")
        self.token = token.strip()
        return self.token

    def process(self, text: str, session_id: str, user_id: str, source: str) -> Dict[str, Any]:
        if not self.token:
            self.login()

        turn_request = {
            "inputs": [
                {
                    "role": "user",
                    "content": text,
                }
            ],
            "stream": False,
            "session_id": session_id,
            "user_id": user_id,
            "channel": "dashboard",
            "source": source,
        }

        status, body = self._request_raw("POST", "/api/agent/process", turn_request, self.token)
        if status == 401:
            self.login()
            status, body = self._request_raw("POST", "/api/agent/process", turn_request, self.token)

        if status < 200 or status >= 300:
            return {
                "ok": False,
                "status": status,
                "lightclaw_raw": body,
            }

        events = _parse_sse_text(body)
        summary = _summarize_sse_events(events)
        return {
            "ok": True,
            "status": status,
            "event_count": summary["event_count"],
            "last_event_type": summary["last_event_type"],
            "turn_id": summary["turn_id"],
            "message_id": summary["message_id"],
        }

    def _request_json(self, method: str, path: str, payload: Dict[str, Any], token: str) -> Tuple[int, Dict[str, Any]]:
        status, raw = self._request_raw(method, path, payload, token)
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw}
        return status, parsed if isinstance(parsed, dict) else {"value": parsed}

    def _request_raw(self, method: str, path: str, payload: Dict[str, Any], token: str) -> Tuple[int, str]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with request.urlopen(req, timeout=self.timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                return resp.status, raw
        except error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="ignore")
            return exc.code, raw


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = "LightClawBridge/1.0"

    def _json_response(self, status: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self) -> bool:
        token = self.server.bridge_token  # type: ignore[attr-defined]
        if not token:
            return True
        incoming = self.headers.get("X-Bridge-Token", "")
        return incoming == token

    def do_GET(self) -> None:
        route = self.path.split("?", 1)[0]
        if route == "/health":
            self._json_response(
                200,
                {
                    "ok": True,
                    "service": "lightclaw_bridge",
                    "lightclaw_url": self.server.lightclaw_client.base_url,  # type: ignore[attr-defined]
                },
            )
            return
        self._json_response(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        if not self._authorized():
            self._json_response(401, {"ok": False, "error": "unauthorized"})
            return

        payload, err = _read_json_body(self)
        if err:
            self._json_response(400, {"ok": False, "error": err})
            return
        payload = payload or {}

        route = self.path.split("?", 1)[0]
        if route in ("/event", "/task", "/reply", "/cancel", "/webhook", "/tools/invoke"):
            self._handle_forward(route, payload)
            return

        self._json_response(404, {"ok": False, "error": "not found"})

    def _handle_forward(self, route: str, payload: Dict[str, Any]) -> None:
        tool, args_obj, session_key, dry_run = _unwrap_gateway_payload(payload)
        action_route = route

        if route in ("/webhook", "/tools/invoke"):
            action = str(args_obj.get("type") or args_obj.get("action") or "").strip().lower()
            event = str(args_obj.get("event") or "").strip().lower()
            if tool == "robot_manual_reply" or action in ("reply", "say", "manual_reply") or event == "manual_reply":
                action_route = "/reply"
            elif tool == "robot_task_cancel" or action in ("cancel", "task_cancelled") or event == "task_cancelled":
                action_route = "/cancel"
            elif tool == "vision_event" or event:
                action_route = "/event"
            else:
                action_route = "/task"

        text, build_err = _build_task_text(args_obj, action_route, tool)
        if build_err or not text:
            self._json_response(400, {"ok": False, "error": build_err or "cannot build LightClaw request"})
            return

        if action_route == "/event":
            _sync_vision_to_robot_gateway(self.server.robot_gateway_url, args_obj)  # type: ignore[attr-defined]

        if dry_run:
            self._json_response(
                200,
                {
                    "ok": True,
                    "dryRun": True,
                    "service": "lightclaw_bridge",
                    "route": action_route,
                    "tool": tool,
                    "lightclaw_input": text,
                },
            )
            return

        client = self.server.lightclaw_client  # type: ignore[attr-defined]
        session_id = f"robot-{session_key}"
        user_id = session_key
        thread = threading.Thread(
            target=_run_lightclaw_background,
            args=(client, text, session_id, user_id, "lightclaw_bridge"),
            daemon=True,
        )
        thread.start()

        response = {
            "ok": True,
            "accepted": True,
            "service": "lightclaw_bridge",
            "route": action_route,
            "tool": tool,
            "session_id": session_id,
            "message": "accepted and forwarding to LightClaw in background",
        }
        self._json_response(202, response)

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[lightclaw-bridge] {self.address_string()} - {format % args}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="LightClaw bridge for robot CV/control events")
    parser.add_argument("--listen-host", default="0.0.0.0", help="HTTP bind host")
    parser.add_argument("--listen-port", type=int, default=5011, help="HTTP bind port")
    parser.add_argument("--lightclaw-url", default=os.environ.get("LIGHTCLAW_URL", LIGHTCLAW_DEFAULT_URL), help="LightClaw base URL")
    parser.add_argument("--lightclaw-password", default=os.environ.get("LIGHTCLAW_PASSWORD", ""), help="LightClaw login password")
    parser.add_argument("--timeout-sec", type=float, default=60.0, help="LightClaw request timeout seconds")
    parser.add_argument(
        "--bridge-token",
        default=os.environ.get("LIGHTCLAW_BRIDGE_TOKEN", ""),
        help="Optional shared token required in X-Bridge-Token",
    )
    parser.add_argument(
        "--robot-gateway-url",
        default=os.environ.get("ROBOT_GATEWAY_URL", ROBOT_GATEWAY_DEFAULT_URL),
        help="Robot gateway base URL for vision cache sync",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    client = LightClawClient(
        base_url=args.lightclaw_url,
        password=args.lightclaw_password,
        timeout_sec=args.timeout_sec,
    )

    server = ThreadingHTTPServer((args.listen_host, args.listen_port), BridgeHandler)
    server.lightclaw_client = client  # type: ignore[attr-defined]
    server.bridge_token = args.bridge_token  # type: ignore[attr-defined]
    server.robot_gateway_url = args.robot_gateway_url  # type: ignore[attr-defined]

    print(
        "[lightclaw-bridge] listening "
        f"http://{args.listen_host}:{args.listen_port} "
        f"-> {client.base_url}/api/agent/process"
    )
    print(f"[lightclaw-bridge] robot_gateway vision sync -> {args.robot_gateway_url}/api/vision/update")
    if args.bridge_token:
        print("[lightclaw-bridge] auth enabled: require X-Bridge-Token")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        print("[lightclaw-bridge] stopped")


if __name__ == "__main__":
    main()

