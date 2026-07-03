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
    GET  /                    - 精美 HTML Dashboard (自动刷新)
    GET  /health              - 健康检查
    GET  /latest              - 获取最新读数
    GET  /status              - 获取设备连接 + 测量状态
    GET  /history?limit=N     - 获取历史记录 (默认20条)
    POST /connect             - 手动连接设备
    POST /start               - 启动测量
    POST /stop                - 停止测量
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

def classify_bp(systolic: int, diastolic: int) -> Dict[str, Any]:
    """根据 ACC/AHA 2017 标准对血压读数进行分级"""
    if systolic > 180 or diastolic > 120:
        return {"level": "hypertensive_crisis", "label_cn": "高血压危象", "color": "#e74c3c", "icon": "⚠️"}
    if systolic >= 140 or diastolic >= 90:
        return {"level": "stage_2", "label_cn": "2级高血压", "color": "#e67e22", "icon": "🟠"}
    if systolic >= 130 or diastolic >= 80:
        return {"level": "stage_1", "label_cn": "1级高血压", "color": "#f39c12", "icon": "🟡"}
    if systolic >= 120 and diastolic < 80:
        return {"level": "elevated", "label_cn": "血压升高", "color": "#2ecc71", "icon": "🟢"}
    return {"level": "normal", "label_cn": "正常", "color": "#27ae60", "icon": "✅"}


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
    dt = datetime.now()
    params = bytes([
        (dt.year >> 8) & 0xFF, dt.year & 0xFF,
        dt.month, dt.day, dt.hour, dt.minute, dt.second,
    ])
    return build_cmd_packet(CMD_TIME_SYNC, params)


def parse_packet(raw: bytes) -> Optional[Dict[str, Any]]:
    """
    解析 D0 C2 响应包: D0 C2 [len] [CMD] [params...] [CRC8]
    返回 {"cmd": int, "data": bytes}、{"error": str, "raw": bytes} 或 None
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
        print(f"[bp-bridge] CRC8 mismatch: expected=0x{expected_crc:02X} computed=0x{crc8(crc_data):02X} data={crc_data.hex(' ')}")
        return {"error": "crc_mismatch", "raw": raw[:idx + total_len]}

    return {"cmd": cmd, "data": params, "raw": raw[:idx + total_len]}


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


# ==================== HTML Dashboard ====================

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>血压监测 · BP Monitor</title>
<style>
:root{--normal:#27ae60;--elevated:#2ecc71;--stage1:#f39c12;--stage2:#e67e22;--crisis:#e74c3c}
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#f0f4f8;color:#2c3e50;min-height:100vh}
.container{max-width:720px;margin:0 auto;padding:16px}
.header{text-align:center;padding:24px 0 16px}
.header h1{font-size:1.8rem;font-weight:700}
.header .sub{color:#7f8c8d;font-size:0.85rem;margin-top:2px}
.card{background:#fff;border-radius:16px;padding:20px;margin-bottom:14px;box-shadow:0 2px 10px rgba(0,0,0,.06)}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px}
.dot.online{background:#27ae60;box-shadow:0 0 6px #27ae6077}
.dot.offline{background:#e74c3c}
.reading-row{display:flex;justify-content:space-around;flex-wrap:wrap;text-align:center}
.reading-item{flex:1;min-width:100px;padding:8px}
.reading-value{font-size:2.6rem;font-weight:700;line-height:1.1}
.reading-unit{font-size:.8rem;color:#7f8c8d;margin-top:2px}
.reading-label{font-size:.75rem;color:#95a5a6;text-transform:uppercase;letter-spacing:.5px}
.badge{display:inline-block;padding:6px 18px;border-radius:16px;font-weight:600;color:#fff;font-size:.9rem}
.waiting{text-align:center;padding:32px 16px;color:#95a5a6}
.waiting .icon{font-size:3.5rem;animation:pulse 1.5s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.4;transform:scale(1.08)}}
.waiting h2{font-size:1.1rem;margin-top:8px;color:#7f8c8d}
.waiting p{font-size:.85rem;margin-top:4px}
table{width:100%;border-collapse:collapse}
th,td{padding:8px 6px;text-align:center;border-bottom:1px solid #ecf0f1;font-size:.85rem}
th{background:#f8f9fa;font-weight:600;color:#7f8c8d;font-size:.75rem}
.mini-badge{display:inline-block;padding:2px 8px;border-radius:10px;font-size:.7rem;color:#fff;white-space:nowrap}
.refresh{text-align:center;font-size:.72rem;color:#bdc3c7;margin-top:16px;padding-bottom:8px}
.warn{background:#fff3cd;border-left:3px solid #f39c12;padding:10px 14px;border-radius:6px;margin-top:10px;font-size:.85rem}
.error-banner{background:#fdf2f2;border-left:3px solid #e74c3c;padding:10px 14px;border-radius:6px;margin-top:10px;font-size:.85rem;color:#c0392b}
.card-title{font-size:1rem;font-weight:600;margin-bottom:12px}
</style>
</head>
<body>
<div class="container">
<div class="header"><h1>❤️ 血压监测</h1><div class="sub">Blood Pressure Monitor</div></div>

<div class="card">
<div style="display:flex;justify-content:space-between;align-items:center">
<span><strong>📡 设备状态</strong></span>
<span><span class="dot" id="sdot"></span><span id="stxt">检查中...</span></span>
</div>
<div style="margin-top:6px;font-size:.78rem;color:#95a5a6" id="sdetail"></div>
</div>

<div class="card waiting" id="wcard">
<div class="icon">💛</div>
<h2>等待测量数据...</h2>
<p>请按下血压计上的 <b>物理按钮</b> 开始测量</p>
<p style="font-size:.78rem">测量完成后数据将自动显示</p>
</div>

<div class="card" id="rcard" style="display:none">
<div style="text-align:center;margin-bottom:10px;font-size:.78rem;color:#95a5a6">📅 <span id="rtime"></span></div>
<div class="reading-row">
<div class="reading-item">
<div class="reading-label">收缩压 (高压)</div>
<div class="reading-value" id="rsys" style="color:#e74c3c">--</div>
<div class="reading-unit">mmHg</div>
</div>
<div class="reading-item">
<div class="reading-label">舒张压 (低压)</div>
<div class="reading-value" id="rdia" style="color:#3498db">--</div>
<div class="reading-unit">mmHg</div>
</div>
<div class="reading-item">
<div class="reading-label">心率</div>
<div class="reading-value" id="rpulse" style="color:#27ae60">--</div>
<div class="reading-unit">BPM</div>
</div>
</div>
<div style="text-align:center;margin-top:14px"><span class="badge" id="badge">--</span></div>
<div class="warn" id="irreg" style="display:none">⚠️ 检测到心律不齐，建议咨询医生</div>
<div class="error-banner" id="errb" style="display:none"></div>
</div>

<div class="card">
<div class="card-title">📊 最近测量记录</div>
<div style="overflow-x:auto"><table>
<thead><tr><th>时间</th><th>收缩压</th><th>舒张压</th><th>心率</th><th>等级</th></tr></thead>
<tbody id="htbody"><tr><td colspan="5" style="color:#bdc3c7">暂无记录</td></tr></tbody>
</table></div>
</div>
<div class="refresh" id="refinfo"></div>
</div>

<script>
function classifyBP(s,d){
 if(s>180||d>120) return {l:'hypertensive_crisis',t:'高血压危象',c:'#e74c3c'};
 if(s>=140||d>=90) return {l:'stage_2',t:'2级高血压',c:'#e67e22'};
 if(s>=130||d>=80) return {l:'stage_1',t:'1级高血压',c:'#f39c12'};
 if(s>=120&&d<80) return {l:'elevated',t:'血压升高',c:'#2ecc71'};
 return {l:'normal',t:'正常',c:'#27ae60'};
}
var lastTs=null;
var sd=document.getElementById('sdot'),st=document.getElementById('stxt'),sx=document.getElementById('sdetail');
var wc=document.getElementById('wcard'),rc=document.getElementById('rcard');
var rs=document.getElementById('rsys'),rd=document.getElementById('rdia'),rp=document.getElementById('rpulse');
var rt=document.getElementById('rtime'),bd=document.getElementById('badge');
var ir=document.getElementById('irreg'),er=document.getElementById('errb');
var hb=document.getElementById('htbody'),rf=document.getElementById('refinfo');

async function poll(){
 try{
  var lr=await fetch('/latest');var ld=await lr.json();
  var sr=await fetch('/status');var sd2=await sr.json();
  var hr=await fetch('/history?limit=10');var hd=await hr.json();
  updStatus(sd2);
  updReading(ld);
  updHistory(hd);
  rf.textContent='自动刷新 · '+new Date().toLocaleTimeString('zh-CN');
 }catch(e){rf.textContent='刷新失败 · 重试中...'}
}
function updStatus(d){
 var s=d.status||{};
 var conn=s.device_connected;
 sd.className='dot '+(conn?'online':'offline');
 st.textContent=conn?'已连接':'未连接';
 var parts=[];
 if(s.device_addr) parts.push('设备: '+s.device_addr);
 if(s.device_name) parts.push('名称: '+s.device_name);
 if(s.dry_run) parts.push('模式: 模拟');
 if(s.measuring) parts.push('状态: 测量中...');
 if(s.measurement_state&&!s.measuring) parts.push('状态: '+s.measurement_state);
 sx.textContent=parts.join(' · ')||'等待设备...';
}
function updReading(d){
 var data=d.data;
 if(!data){wc.style.display='';rc.style.display='none';return}
 wc.style.display='none';rc.style.display='';
 if(data.error){er.style.display='';er.textContent='⚠️ 测量异常: '+(data.error_msg||'未知错误');return}
 er.style.display='none';
 rs.textContent=data.systolic||'--';
 rd.textContent=data.diastolic||'--';
 rp.textContent=data.pulse||'--';
 var cl=classifyBP(data.systolic||0,data.diastolic||0);
 bd.textContent=cl.t;bd.style.background=cl.c;
 ir.style.display=data.irregular?'':'none';
 var ts=data.timestamp_iso||'';
 rt.textContent=ts.replace('T',' ').replace('+00:00','');
}
function updHistory(d){
 var items=d.data||[];
 if(!items.length){hb.innerHTML='<tr><td colspan="5" style="color:#bdc3c7">暂无记录</td></tr>';return}
 var rows=items.slice(0,10).map(function(it){
  var cl=classifyBP(it.systolic||0,it.diastolic||0);
  var ts=(it.timestamp_iso||'').replace('T',' ').replace('+00:00','');
  ts=ts.substring(11,19)||ts;
  var warn=it.irregular?' ⚠':'';
  return '<tr><td>'+ts+'</td><td>'+it.systolic+'</td><td>'+it.diastolic+'</td><td>'+it.pulse+warn+'</td><td><span class="mini-badge" style="background:'+cl.c+'">'+cl.t+'</span></td></tr>';
 });
 hb.innerHTML=rows.join('');
}
poll();setInterval(poll,3000);
</script>
</body>
</html>"""

# ==================== BLE 管理器 ====================

class BpBleManager:
    """血压计 BLE 连接管理器 (asyncio)"""

    def __init__(self, device_name: str, device_addr: str, dry_run: bool, adapter: str = "hci0") -> None:
        self.device_name = device_name
        self.device_addr = device_addr
        self.dry_run = dry_run
        self.adapter = adapter

        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._client = None
        self._connected = False
        self._connect_lock: Optional[asyncio.Lock] = None  # 延迟创建，避免在事件循环外初始化
        self._connect_lock_init = threading.Lock()  # 保护 _connect_lock 的初始化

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
        """连接血压计 (带详细过程日志)"""
        print("[bp-bridge] ═══════════════════════════════════")
        print("[bp-bridge]   开始 BLE 设备连接流程")
        print("[bp-bridge] ═══════════════════════════════════")

        if self.dry_run:
            self._connected = True
            print("[bp-bridge] [1/3] 模式: dry-run (跳过真实蓝牙)")
            print("[bp-bridge] [2/3] ✓ 虚拟连接已建立")
            print("[bp-bridge] [3/3] ✓ 设备就绪")
            return True, "dry-run mode, simulated connection"

        if self._connected:
            print("[bp-bridge] ✓ 已经连接，跳过")
            return True, "already connected"

        try:
            from bleak import BleakClient, BleakScanner
        except ImportError:
            return False, "bleak not installed, run: pip install bleak"

        # 线程安全地初始化 asyncio.Lock
        if self._connect_lock is None:
            with self._connect_lock_init:
                if self._connect_lock is None:
                    self._connect_lock = asyncio.Lock()
        async with self._connect_lock:
            # ── 第一步: 扫描设备 (scanner 必须保持活跃直到连接完成) ──
            if not self.device_addr:
                print("")
                print(f"[bp-bridge] ── 第 1 步: BLE 扫描 ──")
                print(f"[bp-bridge]   搜索设备名: '{self.device_name}'")
                print(f"[bp-bridge]   使用适配器: {self.adapter}")
                print(f"[bp-bridge]   正在扫描...")

                device = None
                scan_ok = False
                last_err = ""

                # 策略: scanner 必须在连接期间保持活跃，否则 BlueZ 会清除设备 D-Bus 对象
                # 参考: bp_ble_driver/ble_driver.py 的成功模式

                # 尝试 1: 指定适配器
                try:
                    print(f"[bp-bridge]   尝试按适配器 {self.adapter} 扫描...")
                    async with BleakScanner(bluez={"adapter": self.adapter}) as scanner:
                        await asyncio.sleep(3.0)
                        for _ in range(12):
                            devs = scanner.discovered_devices_and_advertisement_data
                            for addr, (d, adv) in devs.items():
                                name = adv.local_name or d.name or "(无名)"
                                if self.device_name in str(name):
                                    device = d
                                    break
                            if device is not None:
                                break
                            await asyncio.sleep(1.0)

                        if device is not None:
                            self.device_addr = device.address
                            print(f"[bp-bridge]   ✓ 找到设备: {self.device_addr} (RSSI≈{adv.rssi if hasattr(adv,'rssi') and adv.rssi else '?'}dBm)")
                            print(f"[bp-bridge]   扫描完成, 发现 {len(devs)} 台 BLE 设备 (仅显示目标):")
                            for addr, (d2, adv2) in devs.items():
                                name2 = adv2.local_name or d2.name or "(无名)"
                                if self.device_name in str(name2):
                                    rssi2 = adv2.rssi if adv2.rssi is not None else "?"
                                    print(f"[bp-bridge]     {addr}  RSSI={rssi2:>4}dBm  {name2} ← 目标!")

                            # ── 第二步: scanner 仍在活跃，立即连接 ──
                            print("")
                            print(f"[bp-bridge] ── 第 2 步: 建立 BLE 连接 ──")
                            print(f"[bp-bridge]   连接地址: {self.device_addr}")
                            print(f"[bp-bridge]   正在连接...")

                            try:
                                self._client = BleakClient(device, timeout=15.0)
                                await self._client.connect()
                                print(f"[bp-bridge]   ✓ BLE 连接建立成功")
                            except Exception as conn_exc:
                                self._client = None
                                device = None  # 标记失败
                                last_err = f"connect: {conn_exc}"
                                print(f"[bp-bridge]   ✗ 连接失败: {conn_exc}")
                        else:
                            last_err = f"device '{self.device_name}' not found"
                    scan_ok = True
                except Exception as exc:
                    last_err = str(exc)
                    print(f"[bp-bridge]   ⚠ 适配器扫描失败: {last_err}")

                # 尝试 2: 不指定适配器
                if not scan_ok or device is None:
                    if device is None and scan_ok:
                        print(f"[bp-bridge]   → 尝试不指定适配器...")
                    elif not scan_ok:
                        print(f"[bp-bridge]   → 尝试不指定适配器自动检测...")
                    try:
                        async with BleakScanner() as scanner:
                            await asyncio.sleep(3.0)
                            for _ in range(12):
                                devs = scanner.discovered_devices_and_advertisement_data
                                for addr, (d, adv) in devs.items():
                                    name = adv.local_name or d.name or "(无名)"
                                    if self.device_name in str(name):
                                        device = d
                                        break
                                if device is not None:
                                    break
                                await asyncio.sleep(1.0)

                            if device is not None:
                                self.device_addr = device.address
                                print(f"[bp-bridge]   ✓ 找到设备: {self.device_addr}")

                                print("")
                                print(f"[bp-bridge] ── 第 2 步: 建立 BLE 连接 ──")
                                print(f"[bp-bridge]   连接地址: {self.device_addr}")
                                print(f"[bp-bridge]   正在连接...")

                                try:
                                    self._client = BleakClient(device, timeout=15.0)
                                    await self._client.connect()
                                    print(f"[bp-bridge]   ✓ BLE 连接建立成功")
                                except Exception as conn_exc:
                                    self._client = None
                                    device = None
                                    last_err = f"connect: {conn_exc}"
                                    print(f"[bp-bridge]   ✗ 连接失败: {conn_exc}")
                            else:
                                last_err = f"device '{self.device_name}' not found"
                        scan_ok = True
                    except Exception as exc:
                        last_err = str(exc)
                        print(f"[bp-bridge]   ✗ 扫描失败: {last_err}")

                # 检查最终结果
                if device is None:
                    print(f"[bp-bridge]   ✗ 无法连接设备!")
                    err_lower = last_err.lower()
                    if "not found" in err_lower:
                        print(f"[bp-bridge]   → 请确认: 1) 血压计已开机 2) 蓝牙指示灯闪烁")
                        print(f"[bp-bridge]   → 可在手机上用 nRF Connect 验证设备是否在广播")
                    elif "org.bluez" in err_lower or "d-bus" in err_lower:
                        print(f"[bp-bridge]   ✗ 原因: BLE 权限不足")
                        print(f"[bp-bridge]   → 解决: sudo setcap 'cap_net_admin,cap_net_raw+eip' $(readlink -f $(which python3))")
                    elif "adapter" in err_lower:
                        print(f"[bp-bridge]   → 适配器 '{self.adapter}' 不存在或不可用")
                        print(f"[bp-bridge]   → 查看可用适配器: hciconfig -a | grep '^hci'")
                    else:
                        print(f"[bp-bridge]   ✗ 错误: {last_err}")
                        print(f"[bp-bridge]   → 检查蓝牙状态: sudo hciconfig {self.adapter} up")
                    return False, f"connect failed: {last_err}"
            else:
                # ── 已指定地址: 直接连接（无扫描）──
                print("")
                print(f"[bp-bridge] ── 第 1 步: BLE 扫描 (跳过, 已指定地址) ──")
                print(f"[bp-bridge]   目标地址: {self.device_addr}")

                print("")
                print(f"[bp-bridge] ── 第 2 步: 建立 BLE 连接 ──")
                print(f"[bp-bridge]   连接地址: {self.device_addr}")
                print(f"[bp-bridge]   正在连接...")

                # 指定地址时也先做个短暂扫描激活 BlueZ，然后连接
                connected = False
                last_conn_err = ""
                try:
                    async with BleakScanner(bluez={"adapter": self.adapter}) as scanner:
                        await asyncio.sleep(1.0)
                        for attempt in range(3):
                            if attempt > 0:
                                print(f"[bp-bridge]   重试 {attempt + 1}/3...")
                                await asyncio.sleep(1.5)
                            try:
                                self._client = BleakClient(self.device_addr, timeout=15.0, bluez={"adapter": self.adapter})
                                await self._client.connect()
                                connected = True
                                break
                            except Exception as exc:
                                last_conn_err = str(exc)
                except Exception as exc:
                    last_conn_err = str(exc)

                if not connected:
                    self._client = None
                    err_msg = last_conn_err
                    print(f"[bp-bridge]   ✗ 连接失败!")
                    if "org.bluez" in err_msg or "not authorized" in err_msg.lower():
                        print(f"[bp-bridge]   ✗ 错误: {err_msg}")
                        print(f"[bp-bridge]   → 解决: sudo setcap 'cap_net_admin,cap_net_raw+eip' $(readlink -f $(which python3))")
                    else:
                        print(f"[bp-bridge]   ✗ 错误: {err_msg}")
                    return False, f"connect failed: {err_msg}"

                print(f"[bp-bridge]   ✓ BLE 连接建立成功 (target={self.device_addr})")

            # ── 第三步: 订阅通知 + 握手 ──
            print("")
            print(f"[bp-bridge] ── 第 3 步: 订阅通知 & 握手 ──")
            try:
                print(f"[bp-bridge]   订阅特征: {NOTIFY_CHAR_UUID}")
                await self._client.start_notify(NOTIFY_CHAR_UUID, self._notification_handler)
                print(f"[bp-bridge]   ✓ 通知订阅成功")
            except Exception as exc:
                print(f"[bp-bridge]   ✗ 通知订阅失败: {exc}")
                await self._client.disconnect()
                self._client = None
                return False, f"subscribe notify failed: {exc}"

            await asyncio.sleep(0.3)
            try:
                await self._client.write_gatt_char(WRITE_CHAR_UUID, _PKT_HANDSHAKE, response=False)
                print(f"[bp-bridge]   ✓ 握手命令已发送 (BE B0 01 B0 CE)")
            except Exception as exc:
                print(f"[bp-bridge]   ⚠ 握手发送异常 (可忽略): {exc}")

            await asyncio.sleep(0.5)
            try:
                ts_pkt = build_time_sync_packet()
                await self._client.write_gatt_char(WRITE_CHAR_UUID, ts_pkt, response=False)
                print(f"[bp-bridge]   ✓ 时间同步已发送")
            except Exception as exc:
                print(f"[bp-bridge]   ⚠ 时间同步发送异常 (可忽略): {exc}")

            self._connected = True
            print("")
            print(f"[bp-bridge] ═══════════════════════════════════")
            print(f"[bp-bridge]   ✓ 全部完成! 设备已连接: {self.device_addr}")
            print(f"[bp-bridge] ═══════════════════════════════════")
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

    async def start_measure(self) -> Tuple[bool, str]:
        """启动一次血压测量"""
        if self.dry_run:
            self._dry_run_step = 0
            self._dry_run_cooldown = 0
            self.measuring = True
            self.measurement_state = STATE_INFLATING
            self.cuff_pressure = 0
            return True, "dry-run measurement started"

        if not self._client or not self._connected:
            return False, "device not connected"

        try:
            await self._client.write_gatt_char(
                WRITE_CHAR_UUID,
                build_cmd_packet(CMD_START_MEASURE),
                response=False,
            )
            self.measuring = True
            self.measurement_state = STATE_INFLATING
            return True, "measurement start command sent"
        except Exception as exc:
            return False, f"start measurement failed: {exc}"

    async def stop_measure(self) -> Tuple[bool, str]:
        """停止当前血压测量"""
        if self.dry_run:
            self.measuring = False
            self.measurement_state = STATE_IDLE
            self.cuff_pressure = 0
            return True, "dry-run measurement stopped"

        if not self._client or not self._connected:
            return False, "device not connected"

        try:
            await self._client.write_gatt_char(
                WRITE_CHAR_UUID,
                build_cmd_packet(CMD_STOP_MEASURE),
                response=False,
            )
            self.measuring = False
            self.measurement_state = STATE_IDLE
            self.cuff_pressure = 0
            return True, "measurement stop command sent"
        except Exception as exc:
            return False, f"stop measurement failed: {exc}"

    # 协议分片调试 — 是否已完成至少一次成功解析
    _parser_initialized = False

    def _notification_handler(self, sender, data: bytearray) -> None:
        """BLE 通知回调 (由 bleak 在事件循环中调用)"""
        self._recv_buffer.extend(data)

        # 防止缓冲区无限增长 (超过 1024 字节则查找最后的有效前缀)
        if len(self._recv_buffer) > 1024:
            print(f"[bp-bridge] WARNING: recv buffer overflow ({len(self._recv_buffer)}B), searching for last valid D0C2 prefix")
            # 从后往前查找最后一个 D0 C2 前缀，保留有效数据
            last_prefix_idx = -1
            for i in range(len(self._recv_buffer) - 2, -1, -1):
                if self._recv_buffer[i] == 0xD0 and self._recv_buffer[i + 1] == 0xC2:
                    last_prefix_idx = i
                    break
            if last_prefix_idx >= 0:
                self._recv_buffer = self._recv_buffer[last_prefix_idx:]
                print(f"[bp-bridge] retained {len(self._recv_buffer)}B from last D0C2 prefix")
            else:
                self._recv_buffer = bytearray()
                print(f"[bp-bridge] no valid prefix found, flushed all")

        # 调试: 打印每次收到的原始字节 (前20次通知)
        if not self._parser_initialized:
            print(f"[bp-bridge] NOTIFY raw({len(data)}B): {data.hex(' ')}  buf={len(self._recv_buffer)}B")

        # 尝试从缓冲区解析完整包 (限制单次回调最多处理 10 个包，防止阻塞)
        parsed_count = 0
        max_packets_per_callback = 10
        while len(self._recv_buffer) >= 5 and parsed_count < max_packets_per_callback:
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

            if parsed.get("error"):
                consumed = max(1, len(parsed.get("raw", b"")))
                del self._recv_buffer[:consumed]
                print(f"[bp-bridge] dropped invalid packet ({parsed['error']}), consumed={consumed}B")
                continue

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
            if rt["cuff_pressure"] > 0 or rt.get("heartbeat"):
                self.measuring = True  # 被动监听: 从实际数据推断测量状态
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
        """dry-run 模式下自动循环模拟测量过程 (被动监听模式)"""
        # 未在测量中: 等待冷却后自动开始新一轮
        if not self.measuring:
            if self._dry_run_step > 0:
                # 上一轮完成后等待 5 秒冷却
                self._dry_run_cooldown = getattr(self, '_dry_run_cooldown', 0) + 1
                if self._dry_run_cooldown < 5:
                    self.measurement_state = STATE_IDLE
                    return
                self._dry_run_cooldown = 0
                self._dry_run_step = 0
                print("[bp-bridge] dry-run: starting new simulated measurement")
            self.measuring = True
            self.measurement_state = STATE_INFLATING
            self.cuff_pressure = 0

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

    def _send_html(self, status: int, html: str) -> None:
        raw = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _format_reading_cn(self, data: dict) -> str:
        """把测量数据格式化成中文可读文本 (Unicode 美化版)"""
        if data is None:
            return "\n  💛  暂无测量数据\n      请按下血压计上的物理按钮开始测量\n"

        sep = "━" * 46
        systolic = data.get("systolic", 0)
        diastolic = data.get("diastolic", 0)
        pulse = data.get("pulse", 0)
        irregular = data.get("irregular", False)
        bp_class = classify_bp(systolic, diastolic)

        lines = [
            sep,
            f"  ❤️  血压测量结果",
            sep,
            "",
            f"  ◆ 收缩压 (高压):   {systolic:>4} mmHg",
            f"  ◆ 舒张压 (低压):   {diastolic:>4} mmHg",
            f"  ◆ 心率:           {pulse:>4} 次/分",
            "",
            f"  ◆ 心律:           {'⚠️ 心律不齐' if irregular else '✅ 正常'}",
            f"  ◆ 血压等级:       {bp_class['icon']} {bp_class['label_cn']}",
        ]

        ts = data.get("timestamp_iso", "")
        if ts:
            clean_ts = ts.replace("T", " ").replace("+00:00", "")
            lines.append(f"\n  📅 {clean_ts} UTC")

        if data.get("error"):
            lines.append(f"\n  ⚠️ 测量异常: {data.get('error_msg', '未知错误')}")

        lines.append("")
        lines.append(sep)
        return "\n".join(lines)

    def do_GET(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        qs = parse_qs(parsed_url.query)

        if path in ("/", "/dashboard"):
            self._send_html(200, DASHBOARD_HTML)
            return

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

        if path == "/connect":
            ok, msg = self._run_async(self.ble_manager.connect())
            self._send_json(200 if ok else 500, {"ok": ok, "message": msg})
            return

        if path == "/start":
            ok, msg = self._run_async(self.ble_manager.start_measure())
            self._send_json(200 if ok else 409, {"ok": ok, "message": msg})
            return

        if path == "/stop":
            ok, msg = self._run_async(self.ble_manager.stop_measure())
            self._send_json(200 if ok else 409, {"ok": ok, "message": msg})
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
            return future.result(timeout=60.0)
        except Exception as exc:
            return False, str(exc)

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[bp-bridge-http] {self.address_string()} {self.command} {self.path}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Blood pressure BLE bridge service")
    parser.add_argument("--host", default=os.environ.get("BP_BRIDGE_HOST", "127.0.0.1"), help="HTTP bind host")
    parser.add_argument("--port", type=int, default=5033, help="HTTP bind port")
    parser.add_argument("--device-name", default=os.environ.get("BP_DEVICE_NAME", "FSRKB_BT-001"),
                        help="BLE device name to scan for")
    parser.add_argument("--device-addr", default=os.environ.get("BP_DEVICE_ADDR", ""),
                        help="BLE device address (skip scan if provided)")
    parser.add_argument("--adapter", default="hci0",
                        help="Bluetooth adapter (e.g. hci0, hci1). Default: hci0")
    parser.add_argument("--dry-run", action="store_true",
                        help="Dry-run mode (no real BLE device needed)")
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    ble_manager = BpBleManager(
        device_name=args.device_name,
        device_addr=args.device_addr,
        dry_run=args.dry_run,
        adapter=args.adapter,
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
    print(f"  GET  /              - beautiful HTML dashboard (auto-refreshing)")
    print(f"  GET  /health        - health check")
    print(f"  GET  /status        - device + measurement status")
    print(f"  GET  /latest        - latest reading (add ?format=text for Unicode display)")
    print(f"  GET  /history       - measurement history")
    print(f"  POST /connect       - connect device")
    print(f"  POST /start         - start measurement")
    print(f"  POST /stop          - stop measurement")
    print(f"  POST /disconnect    - disconnect device")

    # Linux: serve_forever 跑在 daemon 线程，主线程用 Event.wait() 等 Ctrl+C
    # （不能直接在信号处理器里调 server.shutdown()——会跟 serve_forever 死锁）
    _stop_event = threading.Event()

    def _run_http() -> None:
        server.serve_forever()

    http_thread = threading.Thread(target=_run_http, daemon=True, name="http-server")
    http_thread.start()

    try:
        _stop_event.wait()   # 主线程阻塞在此，可被 Ctrl+C/SIGTERM 打断
    except KeyboardInterrupt:
        pass

    # ==== 关闭流程 ====
    print("\n[bp-bridge] shutting down...")

    # 1. 停止 HTTP（shutdown 从主线程调用，此时 serve_forever 在另一个线程，不会死锁）
    server.shutdown()
    server.server_close()
    http_thread.join(timeout=3.0)

    # 2. 断开 BLE（有超时）
    if ble_manager._connected:
        future = asyncio.run_coroutine_threadsafe(ble_manager.disconnect(), loop)
        try:
            future.result(timeout=2.0)
        except Exception as exc:
            print(f"[bp-bridge] disconnect error: {exc}")
        ble_manager._connected = False
        ble_manager._client = None  # 清理客户端对象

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
