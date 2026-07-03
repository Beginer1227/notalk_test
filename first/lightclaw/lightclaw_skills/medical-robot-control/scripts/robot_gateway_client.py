#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
robot_gateway_client.py - 医疗机器人网关客户端 (LightClaw 侧)

在参考版本基础上新增血压计相关子命令:
    blood_pressure.start     - 开始血压测量
    blood_pressure.stop      - 停止血压测量
    blood_pressure.status    - 查询血压计状态
    blood_pressure.latest    - 获取最新血压读数
    blood_pressure.history   - 获取血压测量历史
    blood_pressure.connect   - 连接血压计设备
    blood_pressure.disconnect- 断开血压计设备

用法:
    python robot_gateway_client.py health
    python robot_gateway_client.py blood_pressure.start --patient-id PT001
    python robot_gateway_client.py blood_pressure.latest
    python robot_gateway_client.py blood_pressure.history --limit 10
"""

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
            with request.urlopen(req, timeout=5.0) as resp:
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


def format_bp_reading(data: Dict[str, Any]) -> str:
    """格式化血压读数为人可读文本"""
    if not data:
        return "暂无血压数据"

    if data.get("error"):
        return f"测量错误: {data.get('error_msg', '未知错误')} (code={data.get('error_code', 'N/A')})"

    sys_val = data.get("systolic", 0)
    dia_val = data.get("diastolic", 0)
    pulse = data.get("pulse", 0)
    irregular = data.get("irregular", False)
    ts = data.get("timestamp_iso", "")

    # 血压分级
    if sys_val < 90 or dia_val < 60:
        level = "低血压"
    elif sys_val < 120 and dia_val < 80:
        level = "正常"
    elif sys_val < 140 and dia_val < 90:
        level = "正常高值"
    elif sys_val < 160 and dia_val < 100:
        level = "1级高血压(轻度)"
    elif sys_val < 180 and dia_val < 110:
        level = "2级高血压(中度)"
    else:
        level = "3级高血压(重度)"

    irregular_flag = " [心律不齐]" if irregular else ""
    return (f"收缩压: {sys_val} mmHg\n"
            f"舒张压: {dia_val} mmHg\n"
            f"脉搏: {pulse} 次/分\n"
            f"分级: {level}{irregular_flag}\n"
            f"时间: {ts}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Medical robot gateway client")
    sub = parser.add_subparsers(dest="command", required=True)

    # ---- 原有命令 ----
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

    # ---- 血压计命令 ----
    bp_start = sub.add_parser("blood_pressure.start", help="Start blood pressure measurement")
    bp_start.add_argument("--patient-id", default="", help="Patient ID (optional)")

    sub.add_parser("blood_pressure.stop", help="Stop blood pressure measurement")

    sub.add_parser("blood_pressure.status", help="Get blood pressure device status")

    sub.add_parser("blood_pressure.latest", help="Get latest blood pressure reading")

    bp_history = sub.add_parser("blood_pressure.history", help="Get blood pressure measurement history")
    bp_history.add_argument("--limit", type=int, default=20, help="Max records to return")

    sub.add_parser("blood_pressure.connect", help="Connect to blood pressure device")

    sub.add_parser("blood_pressure.disconnect", help="Disconnect blood pressure device")

    args = parser.parse_args()
    command = args.command

    # ---- 原有命令处理 ----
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

    # ---- 血压计命令处理 ----
    elif command == "blood_pressure.start":
        result = call_gateway("POST", "/api/blood_pressure/start", {"patient_id": args.patient_id})
        if result.get("ok"):
            print("=== 血压测量已启动 ===")
            print_json(result)
        else:
            print_json(result)

    elif command == "blood_pressure.stop":
        result = call_gateway("POST", "/api/blood_pressure/stop", {})
        print_json(result)

    elif command == "blood_pressure.status":
        result = call_gateway("GET", "/api/blood_pressure/status")
        print_json(result)

    elif command == "blood_pressure.latest":
        result = call_gateway("GET", "/api/blood_pressure/latest")
        if result.get("ok") and result.get("data"):
            print("=== 最新血压读数 ===")
            print(format_bp_reading(result["data"]))
            print()
            print_json(result)
        elif result.get("ok"):
            print("暂无血压数据，请先执行测量。")
            print_json(result)
        else:
            print_json(result)

    elif command == "blood_pressure.history":
        result = call_gateway("GET", f"/api/blood_pressure/history?limit={args.limit}")
        if result.get("ok"):
            history = result.get("data", [])
            print(f"=== 血压测量历史 ({len(history)} 条) ===")
            for i, record in enumerate(history, 1):
                print(f"\n--- 第 {i} 条 ---")
                print(format_bp_reading(record))
            if not history:
                print("暂无历史记录。")
        else:
            print_json(result)

    elif command == "blood_pressure.connect":
        result = call_gateway("POST", "/api/blood_pressure/connect", {})
        print_json(result)

    elif command == "blood_pressure.disconnect":
        result = call_gateway("POST", "/api/blood_pressure/disconnect", {})
        print_json(result)

    else:
        result = {"ok": False, "error": f"unknown command: {command}"}

    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
