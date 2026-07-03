# 医疗机器人 LightClaw 集成架构

## 目标

项目当前主线是复用 LightClaw 自带 Agent Runtime、TaskRegistry、Skill 与 Memory 能力，不再维护自建 Agent/message_bus 框架。Windows 侧只保留视觉、硬件执行网关和桥接服务。

## 模块划分

| 模块 | 文件/位置 | 职责 | 通信方式 |
|---|---|---|---|
| 视觉 GUI | `main.py` | 摄像头、人脸、物体、场景识别，产生视觉事件 | HTTP 到 LightClaw bridge |
| 视觉发送器 | `services/cv_event_sender.py` | 将视觉 payload 封装成 `/tools/invoke` 请求 | HTTP/UDP，当前推荐 HTTP |
| LightClaw bridge | `services/lightclaw_bridge.py` | Windows 事件转 LightClaw `/api/agent/process` | HTTP 入站，HTTP/SSE 出站 |
| LightClaw | WSL/Docker 中运行 | 自然语言理解、任务推理、Skill 调用、记忆和任务管理 | Web/API/Skill |
| medical-robot-control Skill | `lightclaw_skills/medical-robot-control/` | 描述机器人能力、触发规则、安全约束和命令示例 | LightClaw Skill |
| Skill 客户端 | `robot_gateway_client.py` | 从 LightClaw 调 Windows `robot_gateway.py` | HTTP |
| 机器人动作网关 | `services/robot_gateway.py` | 统一承接导航、机械臂、药箱、语音、视觉状态 API；当前 dry-run | HTTP |
| 终端调试入口 | `services/brain_console.py` | 手动输入任务或事件，调试 LightClaw bridge | HTTP/UDP |
| 一键启动 | `scripts/one_click_start_lightclaw.ps1` | 启动 gateway、bridge、main、brain_console | PowerShell |

## 关键接口

### Windows -> LightClaw

`services/lightclaw_bridge.py` 对外暴露：

```text
GET  /health
POST /tools/invoke
POST /event
POST /task
POST /reply
POST /cancel
POST /webhook
```

推荐入口是：

```text
POST http://127.0.0.1:5011/tools/invoke
```

视觉事件示例：

```json
{
  "tool": "vision_event",
  "args": {
    "event": "object_detected",
    "label": "person",
    "score": 0.93,
    "source": "object_detection_app"
  },
  "sessionKey": "vision",
  "dryRun": false
}
```

LightClaw bridge 会转换为自然语言输入，并调用：

```text
POST http://127.0.0.1:8088/api/agent/process
```

### LightClaw -> Windows

`services/robot_gateway.py` 对外暴露：

```text
GET  /health
GET  /api/state
GET  /api/vision/latest
POST /api/vision/update
POST /api/speech/say
POST /api/medicine_box/open
POST /api/medicine_box/close
POST /api/navigation/go_to
POST /api/navigation/stop
POST /api/arm/start_motor
POST /api/arm/stop
POST /api/arm/emergency_stop
```

当前全部为 dry-run 示例，后续开发者只需要把对应处理函数替换为真实硬件调用。

## 数据流 PlantUML

```plantuml
@startuml
skinparam componentStyle rectangle
skinparam shadowing false
skinparam packageStyle rectangle

actor User as user

node "Windows 主机" as windows {
  component "main.py\n视觉 GUI" as main
  component "CvEventSender\nservices/cv_event_sender.py" as sender
  component "LightClaw Bridge\nservices/lightclaw_bridge.py\n:5011" as bridge
  component "Robot Gateway\nservices/robot_gateway.py\n:5022 dry-run" as gateway
  component "Brain Console\nservices/brain_console.py" as console
  database "视觉/运行状态\n内存态" as local_state
}

node "Linux / WSL / Docker" as linux {
  component "LightClaw Web/API\n:8088" as lightclaw
  component "medical-robot-control\nSKILL.md" as skill
  component "robot_gateway_client.py" as client
  database "LightClaw Workspace\nskills / memory / sessions" as workspace
}

user --> lightclaw : 网页端自然语言\n例如：导航到 bed_3
user --> main : 操作视觉 GUI\n点击识别/注册
user --> console : 终端输入调试任务

main --> sender : 视觉事件 payload
sender --> bridge : POST /tools/invoke\ntool=vision_event
console --> bridge : POST /tools/invoke\ntool=robot_task/manual_reply
bridge --> lightclaw : POST /api/agent/process\n自然语言化事件
lightclaw --> workspace : 读写会话/记忆/skills

lightclaw --> skill : 根据自然语言选择 Skill
skill --> client : 执行命令示例\npython robot_gateway_client.py ...
client --> gateway : HTTP API\n/api/navigation/go_to 等
gateway --> local_state : 更新 dry-run 状态
gateway --> client : JSON {ok,dry_run,action,state}
client --> lightclaw : 命令输出 JSON
lightclaw --> user : 网页端回复

@enduml
```

## 主要时序 PlantUML

```plantuml
@startuml
skinparam shadowing false

actor User
participant "LightClaw Web" as Web
participant "LightClaw Runtime" as LC
participant "medical-robot-control\nSkill" as Skill
participant "robot_gateway_client.py" as Client
participant "robot_gateway.py\nWindows :5022" as Gateway

User -> Web : 输入“导航到 bed_3”
Web -> LC : /api/agent/process
LC -> Skill : 匹配 medical-robot-control
Skill -> Client : navigation.go_to --target bed_3
Client -> Gateway : POST /api/navigation/go_to\n{target:"bed_3"}
Gateway -> Gateway : 参数校验 + dry-run 状态更新
Gateway --> Client : {ok:true,dry_run:true,action:"navigation.go_to"}
Client --> LC : 输出 JSON
LC --> Web : 解释执行结果
Web --> User : 展示回复

@enduml
```

## 解耦说明

| 方向 | 解耦方式 | 说明 |
|---|---|---|
| 视觉到 LightClaw | `CvEventSender` + `lightclaw_bridge.py` | 视觉模块不直接依赖 LightClaw 代码，只发送 HTTP payload |
| LightClaw 到机器人 | Skill + `robot_gateway_client.py` + `robot_gateway.py` | LightClaw 不直接操作硬件，只调用 Windows 网关 |
| 真实硬件接入 | 替换 `robot_gateway.py` 内部处理函数 | 后续开发者无需改 LightClaw Runtime |
| Skill 扩展 | 修改 `SKILL.md` 和客户端脚本 | 后续能力以命令形式暴露给 LightClaw |
| 调试入口 | `brain_console.py` | 可以绕开 GUI 手动构造任务/事件 |

## 后续开发者扩展路径

新增一个机器人能力时，只需要：

1. 在 `services/robot_gateway.py` 新增 HTTP route 和处理函数。
2. 在 `lightclaw_skills/medical-robot-control/scripts/robot_gateway_client.py` 新增 CLI 子命令。
3. 在 `lightclaw_skills/medical-robot-control/SKILL.md` 增加自然语言触发规则和命令示例。
4. 同步 Skill 到 LightClaw 工作区或通过 Docker volume 挂载。
5. 先 dry-run 验证，再接真实硬件。

