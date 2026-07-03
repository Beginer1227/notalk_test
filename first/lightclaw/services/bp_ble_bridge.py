#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
bp_ble_bridge.py - 血压计 BLE 桥接服务

连接京东京造 CP-S226 血压计 (广播名 FSRKB_BT-001)，通过 HTTP API 暴露测量数据。
协议: 辰浩医疗蓝牙串口协议 V1.3 (D0 C2 响应前缀 / BE B0 命令前缀 / CRC8 校验)

架构:
    CP-S226 (BLE)  <--->  bp_ble_bridge.py (asyncio + bleak, HTTP :5033)
                                    ^
                                    | HTTP 调用
                          robot_gateway.py (:5022)

依赖:
    pip install bleak

用法:
    python bp_ble_bridge.py --device-name FSRKB_BT-001
    python bp_ble_bridge.py --device-addr XX:XX:XX:XX:XX:XX
    python bp_ble_bridge.py --dry-run   # 不连接真实设备，返回模拟数据

HTTP API:
    GET  /health              - 健康检查
    POST /start               - 开始测量
    POST /stop                - 停止测量
    GET  /latest              - 获取最新读数
    GET  /status              - 获取设备连接 + 测量状态
    GET  /history?limit=N     - 获取历史记录 (默认20条)
    POST /connect             - 手动连接设备
    POST /disconnect          - 断开设备
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse


# ==================== 协议常量 ====================

# BLE UUID (16-bit 0xFFF0/0xFFF6 -> 128-bit)
SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
WRITE_CHAR_UUID = "0000fff6-0000-1000-8000-00805f9b34fb"
NOTIFY_CHAR_UUID = "0000fff6-0000-1000-8000-00805f9b34fb"

# 辰浩医疗蓝牙串口协议 V1.3
# 命令包标识 (主机 → 血压计)
CMD_PREFIX = bytes([0xBE, 0xB0])
# 响应包标识 (血压计 → 主机)
RSP_PREFIX = bytes([0xD0, 0xC2])

# 命令码 (从 protocol.py 同步)
CMD_HANDSHAKE      = 0xB0   # 握手查询
CMD_TIME_SYNC      = 0xB1   # 时间同步
CMD_START_MEASURE  = 0xC0   # 启动测量
CMD_STOP_MEASURE   = 0xC1   # 终止测量
CMD_REALTIME_DATA  = 0xCB   # 实时气压+心跳 (从机→主机)
CMD_RESULT         = 0xCC   # 测量结果 (从机→主机)

# 预计算命令包 (含 CRC8)
_PKT_HANDSHAKE     = bytes.fromhex("BE B0 01 B0 CE")
_PKT_START_MEASURE = bytes.fromhex("BE B0 01 C0 36")
_PKT_STOP_MEASURE  = bytes.fromhex("BE B0 01 C1 68")

# 错误码
ERROR_MESSAGES = {
    1:  "传感器震荡异常", 2: "检测不到足够心跳/算不出血压",
    3:  "测量结果异常", 4: "袖带过松或漏气",
    5:  "气管被堵住", 6: "测量时压力波动大",
    7:  "压力超过上限", 8: "传感器未标定",
    9:  "心率值>199", 10: "心率值<40",
    30: "肘部开关未按下", 31: "测量过程中开关按键被按下",
}

# 测量状态
STATE_IDLE = 0
STATE_INFLATING = 1
STATE_MEASURING = 2
STATE_DEFLATING = 3
STATE_COMPLETE = 4
STATE_ERROR = 5

STATE_NAMES = {
    STATE_IDLE: "idle",
    STATE_INFLATING: "inflating",
    STATE_MEASURING: "measuring",
    STATE_DEFLATING: "deflating",
    STATE_COMPLETE: "complete",
    STATE_ERROR: "error",
}


# ==================== CRC8 & 协议解析 ====================

def crc8(data: bytes) -> int:
    """辰浩医疗协议 CRC8: 多项式 0x8C, 反向"""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x01:
                crc = (crc >> 1) ^ 0x8C
            else:
                crc >>= 1
    return crc & 0xFF


def build_cmd_packet(cmd: int, params: bytes = b"") -> bytes:
    """构建命令包: BE B0 [len] [CMD] [params...] [CRC8]"""
    length = 1 + len(params)
    payload = bytes([length, cmd]) + params
    full = CMD_PREFIX + payload
    return full + bytes([crc8(full)])


def build_time_sync_packet() -> bytes:
    """构建时间同步命令"""
    from datetime import datetime
    dt = datetime.now()
    params = bytes([
        (dt.year >> 8) & 0xFF, dt.year & 0xFF,
        dt.month, dt.day, dt.hour, dt.minute, dt.second,
    ])
    return build_cmd_packet(CMD_TIME_SYNC, params)


def parse_packet(raw: bytes) -> Optional[Dict[str, Any]]:
    """
    解析 D0 C2 响应包: D0 C2 [len] [CMD] [params...] [CRC8]
    返回 {"cmd": int, "data": bytes} 或 None
    """
    if len(raw) < 5:
        return None

    # 查找 D0 C2 前缀
    idx = -1
    for i in range(len(raw) - 1):
        if raw[i] == 0xD0 and raw[i + 1] == 0xC2:
            idx = i
            break
    if idx < 0:
        return None

    packet = raw[idx:]
    if len(packet) < 5:
        return None

    data_len = packet[2]  # 包含 CMD 字节的长度
    total_len = 3 + data_len + 1  # prefix(2) + len(1) + payload + crc8(1)
    if len(packet) < total_len:
        return None

    cmd = packet[3]
    params = packet[4:4 + data_len - 1]  # 减掉 CMD 本身

    # 校验 CRC8
    crc_data = packet[:total_len - 1]
    expected_crc = packet[total_len - 1]
    if crc8(crc_data) != expected_crc:
        return None

    return {"cmd": cmd, "data": params, "raw": packet[:total_len]}


def parse_realtime_data(data: bytes) -> Dict[str, Any]:
    """实时数据 (0xCB): [pressH] [pressL] [heartbeat]"""
    if len(data) < 3:
        return {"cuff_pressure": 0, "state": STATE_IDLE, "heartbeat": False}

    pressure = (data[0] << 8) | data[1]
    heartbeat = data[2] == 1
    if heartbeat:
        state = STATE_MEASURING
    elif pressure > 0:
        state = STATE_INFLATING
    else:
        state = STATE_IDLE
    return {"cuff_pressure": pressure, "state": state, "heartbeat": heartbeat}


def parse_final_result(data: bytes) -> Dict[str, Any]:
    """
    测量结果 (0xCC): [systolic] [diastolic] [pulse] [anomaly]
                     [yearH] [yearL] [month] [day] [hour] [min] [sec]
    """
    if len(data) < 4:
        return {"systolic": 0, "diastolic": 0, "pulse": 0, "irregular": False, "error": True}

    systolic = data[0]
    diastolic = data[1]
    pulse = data[2]
    anomaly = data[3]

    # 判断错误帧: diastolic/pulse/anomaly 全为0 且 systolic 是已知错误码
    is_error = (diastolic == 0 and pulse == 0 and anomaly == 0 and systolic in ERROR_MESSAGES)
    error_msg = ERROR_MESSAGES.get(systolic, "") if is_error else ""

    result = {
        "systolic": systolic,
        "diastolic": diastolic,
        "pulse": pulse,
        "irregular": anomaly == 1,
        "error": is_error,
        "error_msg": error_msg,
    }

    # 解析时间戳
    if len(data) >= 11:
        try:
            year = (data[4] << 8) | data[5]
            month = data[6]
            day = data[7]
            hour = data[8]
            minute = data[9]
            second = data[10]
            result["timestamp_iso"] = (
                f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}+00:00"
            )
        except Exception:
            pass

    return result


# ==================== BLE 管理器 ====================

class BpBleManager:
    """血压计 BLE 连接管理器 (asyncio)"""

    def __init__(self, device_name: str, device_addr: str, dry_run: bool) -> None:
        self.device_name = device_name
        self.device_addr = device_addr
        self.dry_run = dry_run

        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._client = None
        self._connected = False
        self._connect_lock = asyncio.Lock()

        # 测量状态
        self.measuring = False
        self.measurement_state = STATE_IDLE
        self.cuff_pressure = 0

        # 最新读数
        self.latest_reading: Optional[Dict[str, Any]] = None

        # 历史记录 (最多100条)
        self.history: List[Dict[str, Any]] = []
        self._history_lock = threading.Lock()

        # 接收缓冲区
        self._recv_buffer = bytearray()

        # 模拟数据计数器 (dry-run 模式)
        self._dry_run_step = 0

    async def connect(self) -> Tuple[bool, str]:
        """连接血压计"""
        if self.dry_run:
            self._connected = True
            return True, "dry-run mode, simulated connection"

        if self._connected:
            return True, "already connected"

        try:
            from bleak import BleakClient, BleakScanner
        except ImportError:
            return False, "bleak not installed, run: pip install bleak"

        async with self._connect_lock:
            # 如果没给地址，先扫描
            if not self.device_addr:
                print(f"[bp-bridge] scanning for device '{self.device_name}'...")
                try:
                    device = await BleakScanner.find_device_by_name(
                        self.device_name, timeout=15.0
                    )
                except Exception as exc:
                    return False, f"scan failed: {exc}"

                if device is None:
                    return False, f"device '{self.device_name}' not found"
                self.device_addr = device.address
                print(f"[bp-bridge] found device: {self.device_addr}")

            # 连接
            print(f"[bp-bridge] connecting to {self.device_addr}...")
            self._client = BleakClient(self.device_addr, timeout=15.0)
            try:
                await self._client.connect()
            except Exception as exc:
                self._client = None
                return False, f"connect failed: {exc}"

            # 订阅通知
            try:
                await self._client.start_notify(NOTIFY_CHAR_UUID, self._notification_handler)
            except Exception as exc:
                await self._client.disconnect()
                self._client = None
                return False, f"subscribe notify failed: {exc}"

            # 发送握手 + 时间同步
            await asyncio.sleep(0.3)
            try:
                await self._client.write_gatt_char(WRITE_CHAR_UUID, _PKT_HANDSHAKE, response=False)
                print("[bp-bridge] sent handshake")
                await asyncio.sleep(0.5)
                ts_pkt = build_time_sync_packet()
                await self._client.write_gatt_char(WRITE_CHAR_UUID, ts_pkt, response=False)
                print("[bp-bridge] sent time sync")
            except Exception as exc:
                print(f"[bp-bridge] handshake/time-sync error: {exc}")

            self._connected = True
            print(f"[bp-bridge] connected to {self.device_addr}")
            return True, f"connected to {self.device_addr}"

    async def disconnect(self) -> Tuple[bool, str]:
        """断开连接"""
        if self.dry_run:
            self._connected = False
            return True, "dry-run mode, disconnected"

        if self._client and self._connected:
            try:
                await self._client.stop_notify(NOTIFY_CHAR_UUID)
                await self._client.disconnect()
            except Exception as exc:
                print(f"[bp-bridge] disconnect error: {exc}")
        self._client = None
        self._connected = False
        self.measuring = False
        self.measurement_state = STATE_IDLE
        return True, "disconnected"

    async def start_measurement(self, patient_id: str = "") -> Tuple[bool, str]:
        """开始测量"""
        if not self._connected and not self.dry_run:
            ok, msg = await self.connect()
            if not ok:
                return False, msg

        if self.measuring:
            return False, "measurement already in progress"

        if self.dry_run:
            self.measuring = True
            self.measurement_state = STATE_INFLATING
            self.cuff_pressure = 0
            self._dry_run_step = 0
            print("[bp-bridge] dry-run: started simulated measurement")
            return True, "dry-run: measurement started"

        # 发送开始测量命令 (预计算包 BE B0 01 C0 36)
        try:
            await self._client.write_gatt_char(WRITE_CHAR_UUID, _PKT_START_MEASURE, response=False)
        except Exception as exc:
            return False, f"send start command failed: {exc}"

        self.measuring = True
        self.measurement_state = STATE_INFLATING
        self.cuff_pressure = 0
        print("[bp-bridge] measurement started")
        return True, "measurement started"

    async def stop_measurement(self) -> Tuple[bool, str]:
        """停止测量"""
        if not self.measuring:
            return True, "not measuring"

        if self.dry_run:
            self.measuring = False
            self.measurement_state = STATE_IDLE
            return True, "dry-run: measurement stopped"

        # 发送停止命令 (预计算包 BE B0 01 C1 68)
        try:
            await self._client.write_gatt_char(WRITE_CHAR_UUID, _PKT_STOP_MEASURE, response=False)
        except Exception as exc:
            print(f"[bp-bridge] send stop command error: {exc}")

        self.measuring = False
        self.measurement_state = STATE_IDLE
        return True, "measurement stopped"

    # 协议分片调试 — 是否已完成至少一次成功解析
    _parser_initialized = False

    def _notification_handler(self, sender, data: bytearray) -> None:
        """BLE 通知回调 (由 bleak 在事件循环中调用)"""
        self._recv_buffer.extend(data)

        # 调试: 打印每次收到的原始字节 (前20次通知)
        if not self._parser_initialized:
            print(f"[bp-bridge] NOTIFY raw({len(data)}B): {data.hex(' ')}  buf={len(self._recv_buffer)}B")

        # 尝试从缓冲区解析完整包
        parsed_count = 0
        while len(self._recv_buffer) >= 5:
            parsed = parse_packet(bytes(self._recv_buffer))
            if parsed is None:
                # 可能是前缀不匹配，丢弃第一个字节重试
                if len(self._recv_buffer) >= 2 and (self._recv_buffer[0] != 0xD0 or self._recv_buffer[1] != 0xC2):
                    if not self._parser_initialized:
                        print(f"[bp-bridge]   skip byte 0x{self._recv_buffer[0]:02X} (looking for D0C2)")
                    del self._recv_buffer[0]
                    continue
                # 包头正确但长度不够，等待更多数据
                break

            # 移除已处理的包
            consumed = len(parsed["raw"])
            del self._recv_buffer[:consumed]
            parsed_count += 1

            if not self._parser_initialized:
                print(f"[bp-bridge]   PARSED cmd=0x{parsed['cmd']:02X} data={parsed['data'].hex(' ')} checksum={parsed.get('checksum_valid', 'ok')}")
                if parsed_count >= 3:
                    self._parser_initialized = True
                    print(f"[bp-bridge] parser working — disabling raw debug (parsed {parsed_count} packets)")

            # 处理包
            self._handle_packet(parsed)

    def _handle_packet(self, parsed: Dict[str, Any]) -> None:
        """处理解析后的协议包 (基于辰浩医疗 V1.3 协议)"""
        cmd = parsed["cmd"]
        data = parsed["data"]

        if cmd == CMD_REALTIME_DATA:
            rt = parse_realtime_data(data)
            self.cuff_pressure = rt["cuff_pressure"]
            self.measurement_state = rt["state"]
            hb_str = "+HB" if rt.get("heartbeat") else ""
            print(f"[bp-bridge] realtime: pressure={self.cuff_pressure}mmHg state={STATE_NAMES.get(rt['state'], 'unknown')} {hb_str}")

        elif cmd == CMD_RESULT:
            result = parse_final_result(data)
            result["timestamp"] = int(time.time() * 1000)
            if "timestamp_iso" not in result:
                result["timestamp_iso"] = datetime.now(timezone.utc).isoformat()
            result["patient_id"] = ""
            result["source"] = "CP-S226"

            self.latest_reading = result
            self.measurement_state = STATE_COMPLETE if not result["error"] else STATE_ERROR
            self.measuring = False
            self.cuff_pressure = 0

            with self._history_lock:
                self.history.append(dict(result))
                if len(self.history) > 100:
                    self.history = self.history[-100:]

            if result["error"]:
                print(f"[bp-bridge] error: {result['error_msg']}")
            else:
                print(f"[bp-bridge] result: sys={result['systolic']} dia={result['diastolic']} pulse={result['pulse']} irregular={result['irregular']}")

        elif cmd == CMD_HANDSHAKE:
            if len(data) >= 2:
                status = (data[0] << 8) | data[1]
                print(f"[bp-bridge] handshake response: status=0x{status:04X}")

    def get_status(self) -> Dict[str, Any]:
        """获取当前状态"""
        return {
            "device_connected": self._connected,
            "device_name": self.device_name,
            "device_addr": self.device_addr,
            "dry_run": self.dry_run,
            "measuring": self.measuring,
            "measurement_state": STATE_NAMES.get(self.measurement_state, "unknown"),
            "cuff_pressure": self.cuff_pressure,
            "has_latest": self.latest_reading is not None,
        }

    def get_latest(self) -> Optional[Dict[str, Any]]:
        """获取最新读数"""
        return self.latest_reading

    def get_history(self, limit: int = 20) -> List[Dict[str, Any]]:
        """获取历史记录"""
        with self._history_lock:
            return list(reversed(self.history[-limit:]))

    async def _dry_run_tick(self) -> None:
        """dry-run 模式下模拟测量过程"""
        if not self.measuring:
            return

        self._dry_run_step += 1
        steps = self._dry_run_step

        if steps <= 15:
            # 充气阶段: 0 -> 160 mmHg
            self.cuff_pressure = min(steps * 11, 160)
            self.measurement_state = STATE_INFLATING
        elif steps <= 30:
            # 测量阶段: 缓慢放气
            self.cuff_pressure = max(160 - (steps - 15) * 8, 60)
            self.measurement_state = STATE_MEASURING
        elif steps <= 38:
            # 快速放气
            self.cuff_pressure = max(60 - (steps - 30) * 8, 0)
            self.measurement_state = STATE_DEFLATING
        else:
            # 测量完成
            import random
            result = {
                "systolic": random.randint(110, 130),
                "diastolic": random.randint(70, 85),
                "pulse": random.randint(65, 80),
                "map": 0,
                "irregular": False,
                "error": False,
                "cuff_loose": False,
                "motion_artifact": False,
                "timestamp": int(time.time() * 1000),
                "timestamp_iso": datetime.now(timezone.utc).isoformat(),
                "patient_id": "",
                "source": "CP-S226 (dry-run)",
            }
            result["map"] = (result["systolic"] + 2 * result["diastolic"]) // 3
            self.latest_reading = result
            self.measurement_state = STATE_COMPLETE
            self.measuring = False
            self.cuff_pressure = 0

            with self._history_lock:
                self.history.append(dict(result))
                if len(self.history) > 100:
                    self.history = self.history[-100:]

            print(f"[bp-bridge] dry-run result: sys={result['systolic']} dia={result['diastolic']} pulse={result['pulse']}")

    async def run_dry_run_loop(self) -> None:
        """dry-run 模式下的定时模拟循环"""
        while True:
            await asyncio.sleep(1.0)
            await self._dry_run_tick()


# ==================== HTTP API 服务 ====================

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
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None, "invalid JSON body"
    if not isinstance(data, dict):
        return None, "JSON body must be an object"
    return data, None


class BpBridgeHandler(BaseHTTPRequestHandler):
    ble_manager: BpBleManager = None  # type: ignore

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_text(self, status: int, text: str) -> None:
        raw = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _format_reading_cn(self, data: dict) -> str:
        """把测量数据格式化成中文可读文本"""
        if data is None:
            return "[暂无测量数据]"
        lines = [
            "════════════════════════",
            "  血压测量结果",
            "════════════════════════",
            "",
            f"  收缩压 (高压):  {data.get('systolic', '?')} mmHg",
            f"  舒张压 (低压):  {data.get('diastolic', '?')} mmHg",
            f"  心率:          {data.get('pulse', '?')} 次/分",
            "",
            f"  心律不齐:      {'⚠️ 是' if data.get('irregular') else '✅ 否'}",
        ]
        ts = data.get("timestamp_iso", "")
        if ts:
            lines.append(f"  测量时间:      {ts.replace('T', ' ').replace('+00:00', '')} UTC")
        lines.append("")
        lines.append("════════════════════════")
        return "\n".join(lines)

    def do_GET(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        qs = parse_qs(parsed_url.query)

        if path == "/health":
            self._send_json(200, {
                "ok": True,
                "service": "bp_ble_bridge",
                "dry_run": self.ble_manager.dry_run,
                "device_connected": self.ble_manager._connected,
                "timestamp": _now_ms(),
            })
            return

        if path == "/status":
            self._send_json(200, {"ok": True, "status": self.ble_manager.get_status()})
            return

        if path == "/latest":
            fmt = qs.get("format", ["json"])[0]
            latest = self.ble_manager.get_latest()
            if fmt == "text":
                self._send_text(200, self._format_reading_cn(latest))
            elif latest is None:
                self._send_json(200, {"ok": True, "data": None, "message": "no reading yet"})
            else:
                self._send_json(200, {"ok": True, "data": latest})
            return

        if path == "/history":
            limit_str = qs.get("limit", ["20"])[0]
            try:
                limit = int(limit_str)
            except ValueError:
                limit = 20
            history = self.ble_manager.get_history(limit)
            self._send_json(200, {"ok": True, "data": history, "count": len(history)})
            return

        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path

        body, err = _read_json_body(self)
        if err:
            self._send_json(400, {"ok": False, "error": err})
            return
        body = body or {}

        if path == "/start":
            patient_id = str(body.get("patient_id", ""))
            ok, msg = self._run_async(self.ble_manager.start_measurement(patient_id))
            self._send_json(200 if ok else 409, {"ok": ok, "message": msg, "status": self.ble_manager.get_status()})
            return

        if path == "/stop":
            ok, msg = self._run_async(self.ble_manager.stop_measurement())
            self._send_json(200, {"ok": ok, "message": msg})
            return

        if path == "/connect":
            ok, msg = self._run_async(self.ble_manager.connect())
            self._send_json(200 if ok else 500, {"ok": ok, "message": msg})
            return

        if path == "/disconnect":
            ok, msg = self._run_async(self.ble_manager.disconnect())
            self._send_json(200, {"ok": ok, "message": msg})
            return

        self._send_json(404, {"ok": False, "error": "not found"})

    def _run_async(self, coro) -> Tuple[bool, str]:
        """在 BLE 事件循环中执行协程，同步等待结果"""
        loop = self.ble_manager.loop
        if loop is None or not loop.is_running():
            return False, "BLE event loop not running"
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result(timeout=20.0)
        except Exception as exc:
            return False, str(exc)

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[bp-bridge-http] {self.address_string()} {self.command} {self.path}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Blood pressure BLE bridge service")
    parser.add_argument("--host", default="0.0.0.0", help="HTTP bind host")
    parser.add_argument("--port", type=int, default=5033, help="HTTP bind port")
    parser.add_argument("--device-name", default=os.environ.get("BP_DEVICE_NAME", "FSRKB_BT-001"),
                        help="BLE device name to scan for")
    parser.add_argument("--device-addr", default=os.environ.get("BP_DEVICE_ADDR", ""),
                        help="BLE device address (skip scan if provided)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Dry-run mode (no real BLE device needed)")
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    ble_manager = BpBleManager(
        device_name=args.device_name,
        device_addr=args.device_addr,
        dry_run=args.dry_run,
    )
    BpBridgeHandler.ble_manager = ble_manager

    # 在单独线程中运行 asyncio 事件循环
    loop = asyncio.new_event_loop()
    ble_manager.loop = loop

    def run_loop() -> None:
        asyncio.set_event_loop(loop)
        if args.dry_run:
            loop.create_task(ble_manager.run_dry_run_loop())
        loop.run_forever()

    ble_thread = threading.Thread(target=run_loop, daemon=True, name="ble-event-loop")
    ble_thread.start()

    # 自动连接设备（dry-run 或真实蓝牙）
    print(f"[bp-bridge] auto-connecting (dry_run={args.dry_run})...")
    future = asyncio.run_coroutine_threadsafe(ble_manager.connect(), loop)
    ok, msg = future.result(timeout=20.0)
    print(f"[bp-bridge] connect result: ok={ok} msg={msg}")

    # 主线程运行 HTTP 服务
    server = ThreadingHTTPServer((args.host, args.port), BpBridgeHandler)
    mode = "DRY-RUN" if args.dry_run else "LIVE"
    print(f"[bp-bridge] listening http://{args.host}:{args.port} mode={mode}")
    print(f"[bp-bridge] device_name={args.device_name} device_addr={args.device_addr or '(auto-scan)'}")
    print(f"[bp-bridge] HTTP API:")
    print(f"  GET  /health        - health check")
    print(f"  GET  /status        - device + measurement status")
    print(f"  POST /start         - start measurement")
    print(f"  POST /stop          - stop measurement")
    print(f"  GET  /latest        - latest reading (add ?format=text for Chinese display)")
    print(f"  GET  /history       - measurement history")
    print(f"  POST /connect       - connect device")
    print(f"  POST /disconnect    - disconnect device")

    # HTTP 服务不用 serve_forever（Windows 上 Ctrl+C 不可靠）
    # 改用 handle_request 轮询 + Event 控制，主线程 sleep 可被 Ctrl+C 打断
    _http_stop = threading.Event()

    def _run_http_loop() -> None:
        server.timeout = 0.5  # handle_request 超时，让循环能检查 stop 标志
        while not _http_stop.is_set():
            server.handle_request()

    http_thread = threading.Thread(target=_run_http_loop, daemon=True, name="http-server")
    http_thread.start()

    try:
        while True:
            time.sleep(1)   # time.sleep 在所有平台都能被 Ctrl+C 打断
    except KeyboardInterrupt:
        pass

    # ==== 关闭流程 ====
    print("\n[bp-bridge] shutting down...")

    # 1. 停止 HTTP 服务
    _http_stop.set()
    server.server_close()
    http_thread.join(timeout=2.0)

    # 2. 断开 BLE（有超时）
    if ble_manager._connected:
        future = asyncio.run_coroutine_threadsafe(ble_manager.disconnect(), loop)
        try:
            future.result(timeout=2.0)
        except Exception as exc:
            print(f"[bp-bridge] disconnect error: {exc}")
        ble_manager._connected = False

    # 3. 停止事件循环
    loop.call_soon_threadsafe(loop.stop)
    ble_thread.join(timeout=2.0)

    # 4. 兜底关闭
    try:
        loop.close()
    except Exception:
        pass

    print("[bp-bridge] stopped")


if __name__ == "__main__":
    main()
