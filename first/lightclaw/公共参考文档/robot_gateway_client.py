from __future__ import annotations

import argparse
import json
import os
import subprocess
from typing import Any, Dict, List
from urllib import error, request


def gateway_candidates() -> List[str]:
    env_url = os.environ.get("ROBOT_GATEWAY_URL", "").strip()
    if env_url:
        return [env_url.rstrip("/")]

    urls = ["http://127.0.0.1:5022", "http://localhost:5022"]
    try:
        raw = subprocess.check_output(
            ["sh", "-lc", "ip route | awk '/default/ {print $3; exit}'"],
            text=True,
        ).strip()
        if raw and raw not in ("127.0.0.1", "localhost"):
            urls.append(f"http://{raw}:5022")
    except Exception:
        pass
    return urls


def call_gateway(method: str, path: str, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    headers = {"Content-Type": "application/json; charset=utf-8"}
    token = os.environ.get("ROBOT_GATEWAY_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    errors = []
    for base_url in gateway_candidates():
        url = f"{base_url}{path}"
        req = request.Request(url, data=data, headers=headers, method=method)
        try:
            with request.urlopen(req, timeout=3.0) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                result = json.loads(raw) if raw else {"ok": True}
                if isinstance(result, dict):
                    result.setdefault("gateway_url", base_url)
                return result
        except error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="ignore")
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = {"raw": raw}
            body.setdefault("ok", False)
            body.setdefault("status", exc.code)
            body.setdefault("gateway_url", base_url)
            return body
        except Exception as exc:
            errors.append({"url": url, "error": str(exc)})

    return {"ok": False, "error": "all gateway candidates failed", "candidates": errors}


def print_json(data: Dict[str, Any]) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description="Medical robot gateway client")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("health")
    sub.add_parser("state")
    sub.add_parser("vision.latest")
    sub.add_parser("medicine_box.close")
    sub.add_parser("navigation.stop")
    sub.add_parser("arm.stop")

    speech = sub.add_parser("speech.say")
    speech.add_argument("--text", required=True)

    open_box = sub.add_parser("medicine_box.open")
    open_box.add_argument("--reason", default="")

    nav = sub.add_parser("navigation.go_to")
    nav.add_argument("--target", required=True)

    arm_start = sub.add_parser("arm.start_motor")
    arm_start.add_argument("--motor-id", required=True)

    emergency = sub.add_parser("arm.emergency_stop")
    emergency.add_argument("--reason", default="user_requested")

    args = parser.parse_args()
    command = args.command

    if command == "health":
        result = call_gateway("GET", "/health")
    elif command == "state":
        result = call_gateway("GET", "/api/state")
    elif command == "vision.latest":
        result = call_gateway("GET", "/api/vision/latest")
    elif command == "speech.say":
        result = call_gateway("POST", "/api/speech/say", {"text": args.text})
    elif command == "medicine_box.open":
        result = call_gateway("POST", "/api/medicine_box/open", {"reason": args.reason})
    elif command == "medicine_box.close":
        result = call_gateway("POST", "/api/medicine_box/close", {})
    elif command == "navigation.go_to":
        result = call_gateway("POST", "/api/navigation/go_to", {"target": args.target})
    elif command == "navigation.stop":
        result = call_gateway("POST", "/api/navigation/stop", {})
    elif command == "arm.start_motor":
        result = call_gateway("POST", "/api/arm/start_motor", {"motor_id": args.motor_id})
    elif command == "arm.stop":
        result = call_gateway("POST", "/api/arm/stop", {})
    elif command == "arm.emergency_stop":
        result = call_gateway("POST", "/api/arm/emergency_stop", {"reason": args.reason})
    else:
        result = {"ok": False, "error": f"unknown command: {command}"}

    print_json(result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

