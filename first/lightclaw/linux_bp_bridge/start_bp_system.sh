#!/bin/bash
# ==============================================
# 血压计 + LightClaw 系统 —— Linux 启动脚本
# 用法:
#   chmod +x start_bp_system.sh
#   ./start_bp_system.sh                          # 扫描 FSRKB_BT-001 (默认 hci0)
#   ./start_bp_system.sh -n FSRKB_BT-001          # 指定设备名
#   ./start_bp_system.sh -a XX:XX:XX:XX:XX:XX     # 指定 MAC 地址
#   ./start_bp_system.sh -i hci2                  # 指定蓝牙适配器 (VMware 多适配器时必用)
#   ./start_bp_system.sh --dry-run                # 模拟模式
# ==============================================

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# ---- 默认配置 ----
DEVICE_NAME="${BP_DEVICE_NAME:-FSRKB_BT-001}"
DEVICE_ADDR="${BP_DEVICE_ADDR:-}"
ADAPTER="hci0"
DRY_RUN=""
BP_HOST="${BP_BRIDGE_HOST:-127.0.0.1}"
GW_HOST="${ROBOT_GATEWAY_HOST:-127.0.0.1}"
BP_PORT=5033
GW_PORT=5022

# ---- 解析参数 ----
while [[ $# -gt 0 ]]; do
    case "$1" in
        -n|--device-name)
            DEVICE_NAME="$2"; shift 2 ;;
        -a|--device-addr)
            DEVICE_ADDR="$2"; shift 2 ;;
        -i|--adapter)
            ADAPTER="$2"; shift 2 ;;
        --dry-run)
            DRY_RUN="--dry-run"; shift ;;
        -h|--help)
            echo "用法: $0 [选项]"
            echo ""
            echo "选项:"
            echo "  -n, --device-name NAME    BLE 设备名 (默认: FSRKB_BT-001)"
            echo "  -a, --device-addr ADDR    BLE MAC 地址 (跳过扫描)"
            echo "  -i, --adapter HCI         蓝牙适配器 (默认: hci0, VMware 多适配器用)"
            echo "  --dry-run                 模拟模式，无需真实设备"
            echo "  -h, --help                显示帮助"
            exit 0 ;;
        *)
            echo "未知参数: $1"; exit 1 ;;
    esac
done

# ---- 清理函数 (Ctrl+C / kill 时执行) ----
cleanup() {
    echo ""
    echo "========================================"
    echo "  正在停止所有服务..."
    echo "========================================"

    # 停止 bp_ble_bridge（带超时）
    if [[ -n "$BP_PID" ]] && kill -0 "$BP_PID" 2>/dev/null; then
        kill "$BP_PID" 2>/dev/null || true
        local waited=0
        while kill -0 "$BP_PID" 2>/dev/null && [[ $waited -lt 5 ]]; do
            sleep 1
            waited=$((waited + 1))
        done
        if kill -0 "$BP_PID" 2>/dev/null; then
            echo "[launcher] bp_ble_bridge 未响应，强制终止..."
            kill -9 "$BP_PID" 2>/dev/null || true
        fi
        wait "$BP_PID" 2>/dev/null || true
        echo "[launcher] bp_ble_bridge 已停止"
    fi

    # 停止 robot_gateway（带超时）
    if [[ -n "$GW_PID" ]] && kill -0 "$GW_PID" 2>/dev/null; then
        kill "$GW_PID" 2>/dev/null || true
        local waited=0
        while kill -0 "$GW_PID" 2>/dev/null && [[ $waited -lt 5 ]]; do
            sleep 1
            waited=$((waited + 1))
        done
        if kill -0 "$GW_PID" 2>/dev/null; then
            echo "[launcher] robot_gateway 未响应，强制终止..."
            kill -9 "$GW_PID" 2>/dev/null || true
        fi
        wait "$GW_PID" 2>/dev/null || true
        echo "[launcher] robot_gateway 已停止"
    fi

    echo "[launcher] 所有服务已停止"
    echo ""
    exit 0
}
trap cleanup SIGINT SIGTERM

get_port_pid() {
    local port="$1"
    if command -v lsof >/dev/null 2>&1; then
        lsof -ti :"$port" 2>/dev/null | head -n 1
    elif command -v ss >/dev/null 2>&1; then
        ss -ltnp 2>/dev/null | awk -v port=":$port" '$4 ~ port {print $NF}' | sed -E 's/.*pid=([0-9]+).*/\1/' | head -n 1
    elif command -v fuser >/dev/null 2>&1; then
        fuser "$port/tcp" 2>/dev/null | awk '{print $1}' | head -n 1
    fi
}

# ---- 环境检查 ----
echo "========================================"
echo "  Blood Pressure + LightClaw System"
echo "  (Linux Edition)"
echo "========================================"
echo ""

# ---- 杀掉上次残留的进程（避免端口占用） ----
for port in $BP_PORT $GW_PORT; do
    old_pid=$(get_port_pid "$port")
    if [[ -n "$old_pid" ]]; then
        echo "[launcher] 检测到端口 $port 被占用 (PID=$old_pid)，正在清理..."
        kill -9 "$old_pid" 2>/dev/null || true
        # 循环验证端口释放（最多等待 3 秒）
        waited=0
        while [[ $waited -lt 6 ]]; do
            sleep 0.5
            waited=$((waited + 1))
            if [[ -z "$(get_port_pid "$port")" ]]; then
                echo "[launcher] 端口 $port 已释放"
                break
            fi
        done
        if [[ -n "$(get_port_pid "$port")" ]]; then
            echo "[launcher] 警告: 端口 $port 仍被占用，继续启动可能失败"
        fi
    fi
done

# 检查 Python
if ! command -v python3 &>/dev/null; then
    echo "[错误] 未找到 python3，请先安装: sudo apt install python3"
    exit 1
fi
echo "[launcher] Python: $(python3 --version)"

# 检查 bleak
if ! python3 -c "import bleak" 2>/dev/null; then
    echo "[launcher] bleak 未安装，正在安装..."
    pip3 install -r "$SCRIPT_DIR/requirements.txt"
fi

if [[ "$GW_HOST" != "127.0.0.1" && "$GW_HOST" != "localhost" && -z "${ROBOT_GATEWAY_TOKEN:-}" ]]; then
    echo "[launcher] 警告: Robot Gateway 将监听 $GW_HOST 且未设置 ROBOT_GATEWAY_TOKEN"
    echo "[launcher] 建议设置 ROBOT_GATEWAY_TOKEN，或保持默认仅监听 127.0.0.1"
fi

# ---- 启动 bp_ble_bridge ----
echo "[launcher] 启动 bp_ble_bridge ..."
# 注意: 下面的 BP_CMD 变量仅用于日志显示，切勿用 eval 执行（存在命令注入风险）
BP_CMD="python3 $SCRIPT_DIR/bp_ble_bridge.py --host $BP_HOST --port $BP_PORT --adapter $ADAPTER --device-name \"$DEVICE_NAME\""
if [[ -n "$DEVICE_ADDR" ]]; then
    BP_CMD="$BP_CMD --device-addr \"$DEVICE_ADDR\""
fi
if [[ -n "$DRY_RUN" ]]; then
    BP_CMD="$BP_CMD $DRY_RUN"
fi
echo "[launcher]   $BP_CMD"

python3 "$SCRIPT_DIR/bp_ble_bridge.py" \
    --host "$BP_HOST" \
    --port "$BP_PORT" \
    --adapter "$ADAPTER" \
    --device-name "$DEVICE_NAME" \
    ${DEVICE_ADDR:+--device-addr "$DEVICE_ADDR"} \
    ${DRY_RUN:-} &
BP_PID=$!
echo "[launcher]   PID=$BP_PID"

sleep 2

# ---- 启动 robot_gateway ----
echo "[launcher] 启动 robot_gateway ..."
python3 "$SCRIPT_DIR/robot_gateway.py" \
    --host "$GW_HOST" \
    --port "$GW_PORT" \
    --bp-bridge-url "http://127.0.0.1:$BP_PORT" &
GW_PID=$!
echo "[launcher]   PID=$GW_PID"

sleep 1

# ---- 完成 ----
echo ""
echo "========================================"
echo "  所有服务已启动！"
echo "========================================"
echo ""
echo "  BP BLE Bridge:    http://$BP_HOST:$BP_PORT"
echo "  Robot Gateway:    http://$GW_HOST:$GW_PORT"
echo ""
echo "  测试命令:"
echo "    xdg-open http://127.0.0.1:$BP_PORT          # 精美 Dashboard"
echo "    curl http://127.0.0.1:$BP_PORT/health"
echo "    curl http://127.0.0.1:$BP_PORT/latest?format=text"
echo "    curl http://127.0.0.1:$GW_PORT/health"
echo "    curl http://127.0.0.1:$GW_PORT/api/blood_pressure/latest"
echo ""
echo "  按血压计物理按钮开始测量，数据自动推送到 Dashboard"
echo ""
echo "  按 Ctrl+C 停止所有服务"
echo ""

# 等待子进程
wait
