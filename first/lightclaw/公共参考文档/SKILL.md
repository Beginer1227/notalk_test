---
name: medical-robot-control
description: 控制医疗机器人 dry-run 网关。用户要求导航、机械臂、药箱、语音播报、急停或查询视觉状态时使用。
metadata:
  lightclaw:
    emoji: "🤖"
---

# Medical Robot Control

你负责通过 Windows 侧 `robot_gateway.py` 控制医疗机器人。当前网关默认是 dry-run 模式，只返回动作确认，不直接控制真实硬件。

## 安全规则

- 涉及导航、机械臂、药箱开关前，必须确认目标和意图明确。
- 用户说停止、危险、急停、不要动时，优先调用 `arm.emergency_stop`。
- 不允许执行没有目标的导航。
- 不允许执行没有 `motor_id` 的机械臂启动。
- 不允许把视觉识别结果当作患者身份确认的唯一依据。
- 如果患者、床位、药品、目标点不明确，先询问，不要执行动作。
- 如果网关返回 `ok=false`，向用户解释失败原因，不要重复执行危险动作。

## 网关配置

默认从环境变量读取：

```bash
ROBOT_GATEWAY_URL
ROBOT_GATEWAY_TOKEN
```

如果 `ROBOT_GATEWAY_URL` 未设置，脚本会尝试使用 WSL 默认网关地址访问 Windows：

```text
http://<windows-host-ip>:5022
```

## 可用命令

### 健康检查

```bash
python {baseDir}/scripts/robot_gateway_client.py health
```

### 语音播报

```bash
python {baseDir}/scripts/robot_gateway_client.py speech.say --text "请注意，我将开始移动"
```

### 打开药箱

```bash
python {baseDir}/scripts/robot_gateway_client.py medicine_box.open --reason "患者确认完成"
```

### 关闭药箱

```bash
python {baseDir}/scripts/robot_gateway_client.py medicine_box.close
```

### 导航到目标

```bash
python {baseDir}/scripts/robot_gateway_client.py navigation.go_to --target "bed_3"
```

### 停止导航

```bash
python {baseDir}/scripts/robot_gateway_client.py navigation.stop
```

### 启动机械臂电机

```bash
python {baseDir}/scripts/robot_gateway_client.py arm.start_motor --motor-id "joint_1"
```

### 停止机械臂

```bash
python {baseDir}/scripts/robot_gateway_client.py arm.stop
```

### 急停

```bash
python {baseDir}/scripts/robot_gateway_client.py arm.emergency_stop --reason "user_requested"
```

### 查询最新视觉状态

```bash
python {baseDir}/scripts/robot_gateway_client.py vision.latest
```

### 查询机器人状态

```bash
python {baseDir}/scripts/robot_gateway_client.py state
```

## 调用策略

- 用户要求“去 3 床”“导航到某处”时，调用 `navigation.go_to`。
- 用户要求“打开药箱”“给患者取药”且身份和目标明确时，调用 `medicine_box.open`。
- 用户要求“关闭药箱”时，调用 `medicine_box.close`。
- 用户要求“说一句话”“提醒患者”时，调用 `speech.say`。
- 用户要求“启动电机”“机械臂动一下”且给出明确电机 ID 时，调用 `arm.start_motor`。
- 用户要求“停下”“急停”“别动了”时，调用 `arm.emergency_stop`。
- 用户询问“现在看到了什么”时，调用 `vision.latest`。

