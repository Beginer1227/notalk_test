============================================
  Blood Pressure + LightClaw System
  Linux 版快速指南
============================================

一、系统要求
-------------
- Ubuntu 20.04+ / Debian 11+ / Raspberry Pi OS
- Python 3.8+
- 蓝牙 4.0+ (BLE)

二、环境准备
-------------
1. 安装系统蓝牙依赖:
   sudo apt update
   sudo apt install -y bluetooth bluez python3-pip
   sudo systemctl enable bluetooth
   sudo systemctl start bluetooth

2. 安装 Python 依赖:
   cd linux_bp_bridge/
   pip3 install -r requirements.txt

3. 给启动脚本执行权限:
   chmod +x start_bp_system.sh

三、启动系统
-------------
# 自动扫描并连接 FSRKB_BT-001
./start_bp_system.sh

# 指定设备名
./start_bp_system.sh -n FSRKB_BT-001

# 指定 MAC 地址 (跳过扫描)
./start_bp_system.sh -a XX:XX:XX:XX:XX:XX

# 模拟模式 (无需真实设备)
./start_bp_system.sh --dry-run

四、测试 API
-------------
# 健康检查
curl http://127.0.0.1:5033/health
curl http://127.0.0.1:5022/health

# 查看中文测量结果
curl http://127.0.0.1:5033/latest?format=text

# 开始测量 (血压计上先按按钮也可)
curl -X POST http://127.0.0.1:5033/start

# 停止测量
curl -X POST http://127.0.0.1:5033/stop

# 通过网关获取数据
curl -X POST http://127.0.0.1:5022/api/blood_pressure/start
curl -X POST http://127.0.0.1:5022/api/blood_pressure/stop
curl http://127.0.0.1:5022/api/blood_pressure/latest
curl http://127.0.0.1:5022/api/blood_pressure/status

五、停止系统
-------------
按 Ctrl+C 即可优雅关闭所有服务。

六、故障排查
-------------
若蓝牙扫描失败:
  sudo rfkill unblock bluetooth
  sudo hciconfig hci0 up

查看蓝牙设备:
  sudo hcitool lescan

查看日志中有无权限错误，若提示 Permission denied，可能需要 root 权限:
  sudo ./start_bp_system.sh

七、文件说明
-------------
bp_ble_bridge.py    - BLE 桥接服务 (:5033)，连接血压计，提供 HTTP API
robot_gateway.py    - 统一动作网关 (:5022)，对接 LightClaw 框架
start_bp_system.sh  - 一键启动脚本
requirements.txt    - Python 依赖列表
