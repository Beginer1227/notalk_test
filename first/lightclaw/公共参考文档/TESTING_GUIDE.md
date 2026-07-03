# 当前 LightClaw 集成测试指南

## 目标

验证以下链路：

```text
LightClaw 网页端自然语言
  ↓
medical-robot-control Skill
  ↓
robot_gateway_client.py
  ↓
Windows services/robot_gateway.py
```

以及：

```text
main.py 视觉事件
  ↓
services/cv_event_sender.py
  ↓
services/lightclaw_bridge.py
  ↓
LightClaw /api/agent/process
```

## 1. 启动 LightClaw

### WSL 方式

```bash
lightclaw run --host 0.0.0.0 --port 8088
```

### Docker 方式

```powershell
cd <项目目录>\\medical_robot_cv_system\docker\lightclaw
docker compose up -d --build
```

确认可访问：

```text
http://127.0.0.1:8088
```

## 2. 启动 Windows 侧服务

```powershell
cd <项目目录>\\medical_robot_cv_system
.\scripts\one_click_start_lightclaw.ps1
```

脚本会检查 LightClaw，并启动：

```text
robot_gateway.py
lightclaw_bridge.py
main.py
brain_console.py
```

## 3. 验证 robot_gateway

Windows 本机：

```powershell
Invoke-RestMethod http://127.0.0.1:5022/health
```

WSL 中：

```bash
python3 ~/.lightclaw/workspace/skills/medical-robot-control/scripts/robot_gateway_client.py health
```

预期包含：

```json
{
  "ok": true,
  "dry_run": true
}
```

## 4. 验证 LightClaw 网页端 Skill 调用

在 LightClaw 网页端输入：

```text
请使用 medical-robot-control skill 查询机器人网关健康状态。
```

再输入：

```text
请使用 medical-robot-control skill 让机器人导航到 bed_3，当前只是 dry-run。
```

预期：

```text
LightClaw 会调用 medical-robot-control Skill，并返回 robot_gateway 的 dry-run JSON。
```

## 5. 验证视觉事件上行

启动 `main.py` 后点击人脸、物体或场景识别按钮。

预期：

```text
main.py 显示已发送事件
lightclaw_bridge.py 窗口出现 POST /tools/invoke
LightClaw 收到视觉/系统事件并给出分析回复
```

## 6. 验证 brain_console 调试入口

在 `brain_console.py` 窗口输入：

```text
/task 请确认收到这个测试任务，当前不要移动机器人
```

预期：

```text
lightclaw_bridge.py 接收任务
LightClaw 在后台处理任务
```

## 7. 常见问题

### Skill 提示网关不可达

先确认 Windows 侧 `robot_gateway.py` 是否运行：

```powershell
Invoke-RestMethod http://127.0.0.1:5022/health
```

如果 WSL 不能访问 Windows，可在 LightClaw 环境中设置：

```bash
export ROBOT_GATEWAY_URL=http://127.0.0.1:5022
```

Docker 环境默认使用：

```text
http://host.docker.internal:5022
```

### Skill 未出现

确认目录存在：

```text
~/.lightclaw/workspace/skills/medical-robot-control/SKILL.md
```

如果修改了 Skill 但网页端没刷新，重启 LightClaw。

## 8. 当前验收标准

满足以下条件即可说明框架链路可交付：

```text
1. LightClaw 能发现 medical-robot-control Skill
2. 网页端自然语言能触发 Skill
3. Skill 能调用 Windows robot_gateway.py
4. robot_gateway 返回 dry-run 动作结果
5. main.py 视觉事件能通过 lightclaw_bridge.py 上行到 LightClaw
6. docs/ARCHITECTURE.md 能说明模块、接口和数据流
```

