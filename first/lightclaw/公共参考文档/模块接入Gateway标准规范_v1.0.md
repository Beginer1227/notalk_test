# 模块接入 Gateway 标准规范 v1.0

> **文档状态**：草案（Draft）  
> **作者**：任昭南  
> **审核**：刘韶辉  
> **发布日期**：2026-06-15  
> **对应框架**：LightClaw `medical-robot-control` Skill + Windows `robot_gateway.py`

---

## 目录

1. [第1章：概述（Overview）](#第1章概述overview)
2. [第2章：接口设计规范（API Design Rules）](#第2章接口设计规范api-design-rules)
3. [第3章：通用数据结构（Common Data Schemas）](#第3章通用数据结构common-data-schemas)
4. [第4章：各模块接口定义（Module API Definitions）](#第4章各模块接口定义module-api-definitions)
5. [第5章：错误码定义（Error Codes）](#第5章错误码定义error-codes)

---

## 第1章：概述（Overview）

### 1.1 Gateway 的定位

`robot_gateway.py` 是护理机器人系统的**统一动作网关**，部署在 Windows 侧（机器人上位机），承担以下职责：

```
┌──────────────────────────────────────────────────────────┐
│                    LightClaw 框架                        │
│  (Linux/WSL/Docker)                                    │
│                                                          │
│  medical-robot-control Skill                            │
│         │                                              │
│         │ HTTP POST (JSON)                              │
│         ▼                                              │
└──────────────────────────────────────────────────────────┘
                   │
                   │ http://windows-ip:8080/api/...
                   ▼
┌──────────────────────────────────────────────────────────┐
│              robot_gateway.py (Windows)                 │
│          FastAPI / Python 3.10+                        │
│                                                          │
│  /health  /status  /vision  /speak  /mediciner_box     │
│  /navigation  /arm  /emergency_stop                    │
│         │                                              │
│         │ 调用真实硬件 或  dry-run 模拟                  │
│         ▼                                              │
│  导航模块 / 机械臂模块 / 药箱模块 / 语音模块 / 视觉模块  │
└──────────────────────────────────────────────────────────┘
```

### 1.2 为什么需要 Gateway

| 问题 | Gateway 的解法 |
|------|----------------|
| LightClaw 在 Linux/WSL，硬件在 Windows | Gateway 提供 HTTP 接口，跨平台无关 |
| 各模块直接暴露接口，难以统一管理 | Gateway 统一入口，便于鉴权、日志、限流 |
| 真实硬件未就绪时无法测试 | Gateway 支持 `dry_run=True` 模拟模式 |
| 多个模块异常处理逻辑重复 | Gateway 统一错误码和错误响应格式 |

### 1.3 模块接入流程

```
模块负责人开发 → 在 robot_gateway.py 中添加路由 → 替换 dry-run 为真实实现
→ 单模块测试 → 提 PR → Code Review → 合并到 main → 联调验证
```

### 1.4 当前支持的模块（v1.0）

| 模块 | 路径前缀 | 状态 |
|------|---------|------|
| 健康检查 | `/health` | ✅ 已实现 |
| 系统状态 | `/status` | ✅ 已实现 |
| 视觉查询 | `/vision` | ✅ dry-run |
| 语音播报 | `/speak` | ✅ dry-run |
| 药箱控制 | `/mediciner_box` | ✅ dry-run |
| 导航控制 | `/navigation` | ✅ dry-run |
| 机械臂 | `/arm` | ✅ dry-run |
| 急停 | `/emergency_stop` | ✅ dry-run |

---

## 第2章：接口设计规范（API Design Rules）

### 2.1 基础规范

**协议**：HTTP/1.1 或 HTTP/2  
**数据格式**：`Content-Type: application/json`  
**字符编码**：UTF-8  
**Base URL**：`http://{windows_ip}:8080`

### 2.2 URL 设计规范

```
POST /api/{module}/{action}
```

| 部分 | 规则 | 示例 |
|------|------|------|
| `module` | 小写字母+下划线，与模块名一致 | `mediciner_box` |
| `action` | 小写字母+下划线，表示动作 | `dispense_pill` |

**错误示例**（禁止使用）：
- ❌ `/API/MedicinerBox/DispensePill`（大写、驼峰）
- ❌ `/medicinerBox/dispensePill`（驼峰）
- ❌ `/api/mediciner-box/dispense-pill`（连字符）

### 2.3 请求格式规范

```json
POST /api/mediciner_box/dispense_pill
Content-Type: application/json

{
  "request_id": "req_20260615_001",
  "timestamp_ms": 1718448000000,
  "module": "mediciner_box",
  "action": "dispense_pill",
  "params": {
    "pill_id": "P001",
    "slot_index": 3
  },
  "timeout_sec": 30,
  "dry_run": false
}
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `request_id` | string | ✅ | 请求唯一ID，用于追踪和幂等 |
| `timestamp_ms` | int64 | ✅ | 请求发出时的时间戳（毫秒） |
| `module` | string | ✅ | 模块名，与 URL 中的 module 一致 |
| `action` | string | ✅ | 动作名，与 URL 中的 action 一致 |
| `params` | object | ✅ | 动作参数，各模块自定义 |
| `timeout_sec` | int | ❌ | 超时时间（秒），默认 30 |
| `dry_run` | bool | ❌ | 是否干跑模式，默认 false |

### 2.4 响应格式规范

```json
HTTP/1.1 200 OK
Content-Type: application/json

{
  "request_id": "req_20260615_001",
  "timestamp_ms": 1718448001500,
  "status": "success",
  "error": null,
  "data": {
    "pill_id": "P001",
    "slot_index": 3,
    "dispense_result": "ok",
    "remaining_count": 47
  },
  "metrics": {
    "latency_ms": 150,
    "module_latency_ms": 120
  }
}
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `request_id` | string | ✅ | 回显请求ID |
| `timestamp_ms` | int64 | ✅ | 响应时间（毫秒） |
| `status` | string | ✅ | `success` / `error` / `timeout` |
| `error` | object/null | ✅ | 错误信息，成功时为 null |
| `data` | object | ❌ | 业务数据，各模块自定义 |
| `metrics` | object | ❌ | 性能指标 |

### 2.5 错误响应格式

```json
HTTP/1.1 200 OK  （注意：业务错误也返回 200，错误码在 body 中）
Content-Type: application/json

{
  "request_id": "req_20260615_001",
  "timestamp_ms": 1718448001500,
  "status": "error",
  "error": {
    "code": "MB_ERR_PILL_NOT_FOUND",
    "message": "药片 P001 在药箱中未找到",
    "details": {
      "pill_id": "P001",
      "available_pills": ["P002", "P003"]
    }
  },
  "data": null,
  "metrics": {
    "latency_ms": 50
  }
}
```

### 2.6 HTTP 状态码使用规范

| 场景 | HTTP Status | 说明 |
|------|-------------|------|
| 请求成功处理 | 200 | 业务结果在 `status` 字段 |
| 请求格式错误（JSON 解析失败） | 400 | 不进入业务层 |
| 路径不存在 | 404 | 路由未注册 |
| 方法不支持（如 GET 访问 POST 接口） | 405 | |
| Gateway 内部错误 | 500 | 代码异常未捕获 |

> **重要**：业务错误（如药箱缺药、导航失败）**不使用** 4xx/5xx HTTP 状态码，统一返回 200，通过 `status=error` + `error.code` 表达。

### 2.7 幂等性规范

所有写操作（非 GET）**必须**支持幂等：
- 使用 `request_id` 去重
- Gateway 缓存最近 1000 个 `request_id` 的响应（TTL 5 分钟）
- 重复 `request_id` 直接返回缓存响应，不重复执行

### 2.8 超时规范

| 层级 | 超时值 | 说明 |
|------|--------|------|
| 默认超时 | 30s | 可通过请求 `timeout_sec` 覆盖 |
| 导航类 | 300s | 路径规划+执行，时间较长 |
| 语音类 | 60s | TTS 生成+播放 |
| 药箱类 | 120s | 机械动作，含重试 |
| 急停类 | 5s | 必须快速响应 |

超时后 Gateway 返回 `status=timeout`，`error.code=TIMEOUT`。

---

## 第3章：通用数据结构（Common Data Schemas）

### 3.1 通用请求头（Request Envelope）

```json
{
  "request_id": "string",       // 必填，格式：{module}_{action}_{YYYYMMDD}_{seq}
  "timestamp_ms": 1718448000000, // 必填，Unix 毫秒时间戳
  "module": "string",           // 必填，模块名
  "action": "string",           // 必填，动作名
  "params": {},                // 必填，动作参数（各模块定义）
  "timeout_sec": 30,           // 选填，超时秒数，默认30
  "dry_run": false,            // 选填，干跑模式，默认false
  "priority": 5                // 选填，优先级 1-10，默认5（10最高）
}
```

### 3.2 通用响应信封（Response Envelope）

```json
{
  "request_id": "string",       // 必填，回显请求ID
  "timestamp_ms": 1718448000000, // 必填，响应时间戳
  "status": "success",          // 必填：success | error | timeout | rejected
  "error": null,               // 选填，错误时非空
  "data": {},                  // 选填，业务数据
  "metrics": {                 // 选填，性能指标
    "latency_ms": 150,
    "module_latency_ms": 120,
    "queue_depth": 0
  }
}
```

### 3.3 错误对象（Error Object）

```json
{
  "code": "STRING_ERR_CODE",   // 必填，错误码，见第5章
  "message": "人类可读错误信息", // 必填
  "details": {}               // 选填，错误详情，各错误自定义
}
```

### 3.4 状态码枚举（Status Enum）

| 值 | 说明 |
|-----|------|
| `success` | 请求成功处理 |
| `error` | 业务错误（参数错误、资源不足、硬件故障等） |
| `timeout` | 模块执行超时 |
| `rejected` | 请求被拒绝（优先级低、队列满、急停中） |

### 3.5 优先级（Priority）

| 值 | 含义 | 典型场景 |
|-----|------|----------|
| 10 | 最高 | 急停、紧急停止 |
| 8-9 | 高 | 医护人员语音指令 |
| 5-7 | 中 | 正常任务执行 |
| 1-4 | 低 | 后台巡检、非紧急任务 |

### 3.6 时间戳规范

所有时间戳字段**必须使用 Unix 毫秒时间戳**（int64），不使用 ISO 8601 字符串。

---

## 第4章：各模块接口定义（Module API Definitions）

### 4.1 健康检查模块 `/health`

#### GET `/health`

**说明**：检查 Gateway 是否存活，无业务逻辑。

**请求**：无 body（GET 请求）

**响应**：
```json
{
  "request_id": "health_20260615_000",
  "timestamp_ms": 1718448000000,
  "status": "success",
  "error": null,
  "data": {
    "gateway_status": "running",
    "version": "1.0.0",
    "uptime_sec": 3600
  },
  "metrics": {}
}
```

---

### 4.2 系统状态模块 `/status`

#### GET `/status`

**说明**：获取 Gateway 及所有模块的运行状态。

**请求**：无 body

**响应 `data` 结构**：
```json
{
  "gateway": { "status": "running", "uptime_sec": 3600 },
  "modules": {
    "mediciner_box": { "status": "ready", "last_health_check": 1718447990000 },
    "navigation": { "status": "idle", "current_task": null },
    "arm": { "status": "ready", "position": [0.0, 0.0, 0.0] },
    "speak": { "status": "idle", "queue_length": 0 },
    "vision": { "status": "running", "fps": 30 }
  }
}
```

---

### 4.3 视觉模块 `/vision`

#### POST `/api/vision/detect_face`

**说明**：请求视觉系统检测当前画面中的人脸。

**请求 `params`**：
```json
{
  "camera_id": "front_top",
  "return_image": false,
  "max_faces": 5
}
```

**响应 `data`**：
```json
{
  "faces": [
    {
      "face_id": "F001",
      "Confidence": 0.95,
      "bounding_box": [100, 200, 300, 400],
      "is_staff": true
    }
  ],
  "image_base64": null
}
```

#### POST `/api/vision/recognize_scene`

**说明**：识别当前场景类型（病房/走廊/护士站等）。

**请求 `params`**：
```json
{ "camera_id": "front_top" }
```

**响应 `data`**：
```json
{
  "scene_type": "patient_room",
  "Confidence": 0.88,
  "objects": [
    { "class": "bed", "Confidence": 0.92, "bbox": [50, 50, 200, 150] }
  ]
}
```

---

### 4.4 语音模块 `/speak`

#### POST `/api/speak/tts`

**说明**：文本转语音并播放。

**请求 `params`**：
```json
{
  "text": "您好，我是护理机器人，请问有什么可以帮您？",
  "language": "zh-CN",
  "speed": 1.0,
  "priority": 8
}
```

**响应 `data`**：
```json
{
  "tts_task_id": "tts_20260615_001",
  "estimated_duration_sec": 5,
  "play_status": "playing"
}
```

#### POST `/api/speak/stop`

**说明**：停止当前语音播放。

**请求 `params`**：`{}`

---

### 4.5 药箱模块 `/mediciner_box`

#### POST `/api/mediciner_box/dispense_pill`

**说明**：出药（指定药格）。

**请求 `params`**：
```json
{
  "pill_id": "P001",
  "slot_index": 3,
  "patient_id": "PT001",
  "force": false
}
```

**响应 `data`**：
```json
{
  "dispense_result": "ok",
  "slot_index": 3,
  "remaining_count": 47,
  "next_maintenance_in": 500
}
```

**错误码**：`MB_ERR_PILL_NOT_FOUND`、`MB_ERR_SLOT_JAMMED`、`MB_ERR_LOW_INVENTORY`

#### POST `/api/mediciner_box/check_inventory`

**说明**：查询药箱库存。

**请求 `params`**：
```json
{ "pill_id": null }
```
（`pill_id` 为 null 时返回全部库存）

**响应 `data`**：
```json
{
  "inventory": [
    { "pill_id": "P001", "name": "布洛芬", "count": 47, "slot_index": 3 },
    { "pill_id": "P002", "name": "对乙酰氨基酚", "count": 23, "slot_index": 7 }
  ]
}
```

#### POST `/api/mediciner_box/emergency_open`

**说明**：紧急开门（全部药格），用于医护紧急取药。

**请求 `params`**：
```json
{ "reason": "emergency", "staff_id": "S001" }
```

---

### 4.6 导航模块 `/navigation`

#### POST `/api/navigation/navigate`

**说明**：导航到指定目标点。

**请求 `params`**：
```json
{
  "target_type": "bed",
  "target_id": "bed_03",
  "target_xyz": [10.5, 3.2, 0.0],
  "target_quat": [0.0, 0.0, 0.0, 1.0],
  "planning_mode": "teb",
  "max_velocity": 0.5
}
```

**响应 `data`**：
```json
{
  "task_id": "nav_20260615_001",
  "status": "planning",
  "estimated_duration_sec": 45,
  "path_length_m": 12.3
}
```

#### POST `/api/navigation/cancel`

**说明**：取消当前导航任务。

**请求 `params`**：
```json
{ "task_id": "nav_20260615_001", "reason": "user_request" }
```

#### POST `/api/navigation/get_status`

**说明**：获取当前导航状态。

**请求 `params`**：`{}`

**响应 `data`**：
```json
{
  "navigation_status": "moving",
  "current_pose": { "x": 8.2, "y": 2.1, "theta": 0.5 },
  "target_pose": { "x": 10.5, "y": 3.2, "theta": 0.0 },
  "remaining_distance_m": 2.5,
  "estimated_time_sec": 8
}
```

#### POST `/api/navigation/emergency_stop`

**说明**：紧急停止导航（等同于全局急停，但仅停导航）。

---

### 4.7 机械臂模块 `/arm`

#### POST `/api/arm/move_to`

**说明**：控制机械臂移动到指定位置。

**请求 `params`**：
```json
{
  "target_type": "joint_angles",
  "joint_angles_deg": [0, 30, -45, 60, 0, 0],
  "gripper_state": "open",
  "speed": 50
}
```

**响应 `data`**：
```json
{
  "move_task_id": "arm_20260615_001",
  "status": "moving",
  "current_angles": [0, 25, -40, 55, 0, 0]
}
```

#### POST `/api/arm/gripper_control`

**说明**：控制夹爪。

**请求 `params`**：
```json
{ "action": "close", "force": 50, "wait_completion": true }
```

#### POST `/api/arm/stop`

**说明**：停止机械臂运动。

---

### 4.8 急停模块 `/emergency_stop`

#### POST `/api/emergency_stop/trigger`

**说明**：触发全局急停（最高优先级，立即生效）。

**请求 `params`**：
```json
{
  "stop_source": "web_console",
  "reason": "用户手动急停",
  "password": "123456"
}
```

**响应 `data`**：
```json
{
  "stop_id": "es_20260615_001",
  "stop_status": "active",
  "affected_modules": ["navigation", "arm", "mediciner_box"]
}
```

#### POST `/api/emergency_stop/release`

**说明**：解除急停（需要密码）。

**请求 `params`**：
```json
{
  "stop_id": "es_20260615_001",
  "password": "123456",
  "reason": "故障排除完成"
}
```

#### GET `/api/emergency_stop/status`

**说明**：查询急停状态。

**响应 `data`**：
```json
{
  "is_stopped": true,
  "stop_id": "es_20260615_001",
  "stop_time": 1718448000000,
  "stop_source": "web_console",
  "reason": "用户手动急停"
}
```

---

## 第5章：错误码定义（Error Codes）

### 5.1 错误码命名规范

```
{模块前缀}_ERR_{错误名称}
```

| 模块 | 前缀 | 示例 |
|------|------|------|
| Gateway 通用 | `GW_ERR_` | `GW_ERR_INVALID_REQUEST` |
| 药箱模块 | `MB_ERR_` | `MB_ERR_PILL_NOT_FOUND` |
| 导航模块 | `NV_ERR_` | `NV_ERR_PATH_PLANNING_FAILED` |
| 机械臂模块 | `AR_ERR_` | `AR_ERR_MOTOR_OVERHEAT` |
| 语音模块 | `SP_ERR_` | `SP_ERR_TTS_FAILED` |
| 视觉模块 | `VS_ERR_` | `VS_ERR_CAMERA_DISCONNECTED` |
| 急停模块 | `ES_ERR_` | `ES_ERR_INVALID_PASSWORD` |

### 5.2 Gateway 通用错误码（GW_ERR_）

| 错误码 | HTTP状态 | 说明 | 处理建议 |
|--------|----------|------|----------|
| `GW_ERR_INVALID_REQUEST` | 400 | 请求格式错误（JSON解析失败） | 检查请求格式 |
| `GW_ERR_MISSING_FIELD` | 400 | 缺少必填字段 | 检查 `request_id`/`module`/`action`/`params` |
| `GW_ERR_UNKNOWN_MODULE` | 404 | 模块不存在 | 检查 URL 路径 |
| `GW_ERR_UNKNOWN_ACTION` | 404 | 动作不存在 | 检查 action 名称 |
| `GW_ERR_METHOD_NOT_ALLOWED` | 405 | HTTP 方法不支持 | 使用 POST |
| `GW_ERR_TIMEOUT` | 200 | 模块执行超时 | 增加 `timeout_sec` 或优化模块性能 |
| `GW_ERR_REJECTED` | 200 | 请求被拒绝（队列满/优先级低/急停中） | 降低发送频率或提升优先级 |
| `GW_ERR_INTERNAL` | 500 | Gateway 内部错误 | 联系框架负责人 |
| `GW_ERR_DUPLICATE_REQUEST` | 200 | 重复请求（幂等） | 使用新的 `request_id` |

### 5.3 药箱模块错误码（MB_ERR_）

| 错误码 | 说明 | 处理建议 |
|--------|------|----------|
| `MB_ERR_PILL_NOT_FOUND` | 药片ID不存在 | 检查 `pill_id` |
| `MB_ERR_SLOT_JAMMED` | 药格卡住 | 人工干预后重试 |
| `MB_ERR_LOW_INVENTORY` | 库存不足（<5粒） | 提醒补药 |
| `MB_ERR_DISPENSE_TIMEOUT` | 出药超时 | 检查机械结构 |
| `MB_ERR_INVALID_SLOT` | 药格索引无效 | 检查 `slot_index`（0-69） |
| `MB_ERR_EMERGENCY_OPEN_FAIL` | 紧急开门失败 | 人工介入 |

### 5.4 导航模块错误码（NV_ERR_）

| 错误码 | 说明 | 处理建议 |
|--------|------|----------|
| `NV_ERR_PATH_PLANNING_FAILED` | 路径规划失败 | 检查目标点是否可达 |
| `NV_ERR_GOAL_UNREACHABLE` | 目标不可达 | 更换目标点或检查地图 |
| `NV_ERR_ROBOT_STUCK` | 机器人卡住 | 人工辅助或重新规划 |
| `NV_ERR_MOTOR_ERROR` | 电机错误 | 检查底盘 |
| `NV_ERR_MAP_NOT_LOADED` | 地图未加载 | 先加载地图 |
| `NV_ERR_NAVIGATION_CANCELLED` | 导航被取消 | 无需处理 |
| `NV_ERR_OBSTACLE_DETECTED` | 检测到障碍物 | 等待或重新规划 |

### 5.5 机械臂模块错误码（AR_ERR_）

| 错误码 | 说明 | 处理建议 |
|--------|------|----------|
| `AR_ERR_MOTOR_OVERHEAT` | 电机过热 | 等待冷却 |
| `AR_ERR_OUT_OF_RANGE` | 超出运动范围 | 检查目标位置 |
| `AR_ERR_GRIPPER_FAIL` | 夹爪失败 | 检查物体是否可抓取 |
| `AR_ERR_HOME_FAILED` | 回零失败 | 人工检查 |
| `AR_ERR_COMMUNICATION_LOST` | 通信中断 | 检查连接 |

### 5.6 语音模块错误码（SP_ERR_）

| 错误码 | 说明 | 处理建议 |
|--------|------|----------|
| `SP_ERR_TTS_FAILED` | TTS 合成失败 | 检查文本或 TTS 服务 |
| `SP_ERR_PLAY_FAILED` | 播放失败 | 检查音频设备 |
| `SP_ERR_QUEUE_FULL` | 语音队列满 | 等待或取消低优先级语音 |

### 5.7 视觉模块错误码（VS_ERR_）

| 错误码 | 说明 | 处理建议 |
|--------|------|----------|
| `VS_ERR_CAMERA_DISCONNECTED` | 摄像头断开 | 检查摄像头连接 |
| `VS_ERR_NO_FACE_DETECTED` | 未检测到人脸 | 调整摄像头角度 |
| `VS_ERR_RECOGNITION_FAILED` | 识别失败 | 检查人脸库 |
| `VS_ERR_SCENE_UNKNOWN` | 场景无法识别 | 检查摄像头画面 |

### 5.8 急停模块错误码（ES_ERR_）

| 错误码 | 说明 | 处理建议 |
|--------|------|----------|
| `ES_ERR_INVALID_PASSWORD` | 急停密码错误 | 使用正确密码 |
| `ES_ERR_ALREADY_STOPPED` | 已经处于急停状态 | 无需重复触发 |
| `ES_ERR_NOT_STOPPED` | 未处于急停状态（无法解除） | 先触发急停 |

---

## 附录A：完整错误码速查表

| 错误码 | 模块 | 说明 |
|--------|------|------|
| `GW_ERR_INVALID_REQUEST` | Gateway | 请求格式错误 |
| `GW_ERR_MISSING_FIELD` | Gateway | 缺少必填字段 |
| `GW_ERR_UNKNOWN_MODULE` | Gateway | 模块不存在 |
| `GW_ERR_UNKNOWN_ACTION` | Gateway | 动作不存在 |
| `GW_ERR_TIMEOUT` | Gateway | 超时 |
| `GW_ERR_REJECTED` | Gateway | 请求被拒绝 |
| `GW_ERR_INTERNAL` | Gateway | 内部错误 |
| `GW_ERR_DUPLICATE_REQUEST` | Gateway | 重复请求 |
| `MB_ERR_PILL_NOT_FOUND` | 药箱 | 药片不存在 |
| `MB_ERR_SLOT_JAMMED` | 药箱 | 药格卡住 |
| `MB_ERR_LOW_INVENTORY` | 药箱 | 库存不足 |
| `MB_ERR_DISPENSE_TIMEOUT` | 药箱 | 出药超时 |
| `MB_ERR_INVALID_SLOT` | 药箱 | 药格索引无效 |
| `MB_ERR_EMERGENCY_OPEN_FAIL` | 药箱 | 紧急开门失败 |
| `NV_ERR_PATH_PLANNING_FAILED` | 导航 | 路径规划失败 |
| `NV_ERR_GOAL_UNREACHABLE` | 导航 | 目标不可达 |
| `NV_ERR_ROBOT_STUCK` | 导航 | 机器人卡住 |
| `NV_ERR_MOTOR_ERROR` | 导航 | 电机错误 |
| `NV_ERR_MAP_NOT_LOADED` | 导航 | 地图未加载 |
| `NV_ERR_NAVIGATION_CANCELLED` | 导航 | 导航被取消 |
| `NV_ERR_OBSTACLE_DETECTED` | 导航 | 障碍物检测 |
| `AR_ERR_MOTOR_OVERHEAT` | 机械臂 | 电机过热 |
| `AR_ERR_OUT_OF_RANGE` | 机械臂 | 超出范围 |
| `AR_ERR_GRIPPER_FAIL` | 机械臂 | 夹爪失败 |
| `AR_ERR_HOME_FAILED` | 机械臂 | 回零失败 |
| `AR_ERR_COMMUNICATION_LOST` | 机械臂 | 通信中断 |
| `SP_ERR_TTS_FAILED` | 语音 | TTS失败 |
| `SP_ERR_PLAY_FAILED` | 语音 | 播放失败 |
| `SP_ERR_QUEUE_FULL` | 语音 | 队列满 |
| `VS_ERR_CAMERA_DISCONNECTED` | 视觉 | 摄像头断开 |
| `VS_ERR_NO_FACE_DETECTED` | 视觉 | 未检测到人脸 |
| `VS_ERR_RECOGNITION_FAILED` | 视觉 | 识别失败 |
| `VS_ERR_SCENE_UNKNOWN` | 视觉 | 场景未知 |
| `ES_ERR_INVALID_PASSWORD` | 急停 | 密码错误 |
| `ES_ERR_ALREADY_STOPPED` | 急停 | 已急停 |
| `ES_ERR_NOT_STOPPED` | 急停 | 未急停 |

---

## 附录B：模块接入检查清单

模块负责人完成开发后，按此清单自查，然后提 PR：

- [ ] 路由已注册在 `robot_gateway.py` 中
- [ ] 请求/响应格式符合第2、3章规范
- [ ] 错误码使用第5章定义（不自行发明新错误码）
- [ ] `dry_run=True` 时有模拟实现，返回合理模拟数据
- [ ] `dry_run=False` 时有真实硬件调用（或清晰的错误提示）
- [ ] 超时处理：模块执行超过 `timeout_sec` 时返回 `GW_ERR_TIMEOUT`
- [ ] 幂等性：`request_id` 去重逻辑已实现
- [ ] 单元测试：覆盖 success/error/timeout 三种场景
- [ ] 文档：在 `docs/` 下添加了模块接口说明（可选，建议有）
- [ ] 与 LightClaw Skill 联调通过（端到端测试）

---

*文档版本 v1.0 | 2026-06-15 | 任昭南 编制*
