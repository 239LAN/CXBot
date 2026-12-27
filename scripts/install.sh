#!/usr/bin/env bash
# CXBot 自解压安装脚本（Linux）
# 用法：sudo bash cxbot-install.sh [--prefix /opt/cxbot] [--user cxbot] [--no-start]

# 兼容被 sh 误调用的情况：自动切回 bash，避免 [[ 等 bash 语法报错
if [ -z "${BASH_VERSION:-}" ]; then
    if command -v bash >/dev/null 2>&1 && [ -f "$0" ]; then
        exec bash "$0" "$@"
    fi
    echo "本脚本需要 bash 运行，请改用：sudo bash $0" >&2
    exit 1
fi

set -Eeuo pipefail

APP_NAME="CXBot"
SERVICE_NAME="cxbot"
DEFAULT_PREFIX="/opt/cxbot"
DEFAULT_USER="cxbot"

PREFIX="$DEFAULT_PREFIX"
RUN_USER="$DEFAULT_USER"
START_SERVICE=1

usage() {
    cat <<'EOF'
用法：sudo bash cxbot-install.sh [选项]

选项：
  --prefix DIR   安装目录（默认 /opt/cxbot）
  --user NAME    运行服务的系统用户（默认 cxbot）
  --no-start     安装完成后不启动服务
  -h, --help     显示帮助

升级会保留已有的 config.yml、data/ 与 /etc/cxbot/env；旧版的 .env + config.py 会在首次启动时自动迁移。
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --prefix)
            PREFIX="${2:?--prefix 需要参数}"
            shift 2
            ;;
        --user)
            RUN_USER="${2:?--user 需要参数}"
            shift 2
            ;;
        --no-start)
            START_SERVICE=0
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "未知参数：$1" >&2
            usage
            exit 1
            ;;
    esac
done

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "请使用 root 运行：sudo bash $0" >&2
    exit 1
fi

PYTHON="${PYTHON:-python3}"
if ! command -v "$PYTHON" >/dev/null 2>&1; then
    echo "未找到 $PYTHON，请先安装 Python 3.10+。" >&2
    exit 1
fi
if ! "$PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "需要 Python 3.10 或更高版本，当前：$("$PYTHON" -V 2>&1)" >&2
    exit 1
fi
if ! command -v base64 >/dev/null 2>&1; then
    echo "未找到 base64 命令，请安装 coreutils。" >&2
    exit 1
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

PAYLOAD_LINE="$(awk '/^__PAYLOAD_BELOW__$/ { print NR + 1; exit }' "$0")"
if [[ -z "$PAYLOAD_LINE" ]]; then
    echo "安装包损坏：未找到内嵌源码。" >&2
    exit 1
fi

echo "==> 解压源码"
tail -n +"$PAYLOAD_LINE" "$0" | base64 -d > "$TMP_DIR/source.zip"
"$PYTHON" - "$TMP_DIR/source.zip" "$TMP_DIR/source" <<'PY'
import os
import sys
import zipfile

dest = sys.argv[2]
with zipfile.ZipFile(sys.argv[1]) as archive:
    for member in archive.infolist():
        name = member.filename
        if (
            not name
            or os.path.isabs(name)
            or name.startswith(("/", "\\"))
            or ".." in name.split("/")
        ):
            raise SystemExit(f"安装包包含非法路径：{name}")
        if (member.external_attr >> 16) & 0o170000 == 0o120000:
            raise SystemExit(f"安装包包含符号链接：{name}")
        archive.extract(member, dest)
PY

echo "==> 安装到 $PREFIX"
mkdir -p "$PREFIX"
cp -a "$TMP_DIR/source/." "$PREFIX/"

CREATED_CONFIG=0
if [[ ! -f "$PREFIX/config.yml" ]]; then
    if [[ -f "$PREFIX/.env" || -f "$PREFIX/config.py" ]]; then
        echo "==> 检测到旧版配置，自动迁移到 config.yml"
        PYTHONPATH="$PREFIX" "$PYTHON" -m services.config_migrate "$PREFIX" \
            || echo "配置迁移失败，请查看日志后手动处理" >&2
    fi
fi
if [[ ! -f "$PREFIX/config.yml" ]]; then
    cp "$PREFIX/config.example.yml" "$PREFIX/config.yml"
    chmod 600 "$PREFIX/config.yml"
    CREATED_CONFIG=1
fi

ENV_FILE="/etc/cxbot/env"
if [[ ! -f "$ENV_FILE" ]]; then
    install -d -m 755 /etc/cxbot
    cat > "$ENV_FILE" <<'ENV_TEMPLATE'
# CXBot 密钥环境变量（权限 600，由 systemd EnvironmentFile 读取）
# 格式：变量名=值；与 config.yml 里的 *_env 字段对应
# QQ_CLIENT_SECRET=
# LLM_API_KEY=
# WEB_SEARCH_API_KEY=
# ASR_API_KEY=
# IMAGE_GEN_API_KEY=
ENV_TEMPLATE
    chmod 600 "$ENV_FILE"
fi

echo "==> 创建虚拟环境"
if [[ ! -x "$PREFIX/.venv/bin/python" ]]; then
    if ! "$PYTHON" -m venv "$PREFIX/.venv"; then
        echo "创建虚拟环境失败。Debian/Ubuntu 请先安装：apt install -y python3-venv" >&2
        exit 1
    fi
fi

echo "==> 安装依赖"
"$PREFIX/.venv/bin/python" -m pip install --upgrade pip
"$PREFIX/.venv/bin/python" -m pip install -r "$PREFIX/requirements.txt"

echo "==> 准备运行用户 $RUN_USER"
if ! id -u "$RUN_USER" >/dev/null 2>&1; then
    useradd --system --create-home --home-dir "$PREFIX" \
        --shell /usr/sbin/nologin --user-group "$RUN_USER"
fi
RUN_GROUP="$(id -gn "$RUN_USER")"
chown -R "$RUN_USER":"$RUN_GROUP" "$PREFIX"
chmod 600 "$PREFIX/config.yml" 2>/dev/null || true

echo "==> 写入 systemd 服务"
cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=${APP_NAME} QQ Bot
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=${RUN_USER}
Group=${RUN_GROUP}
WorkingDirectory=${PREFIX}
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=-/etc/cxbot/env
ExecStart=${PREFIX}/.venv/bin/python ${PREFIX}/main.py
Restart=always
RestartSec=3
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload

echo "==> 配置自动更新助手"
UPDATE_HELPER="/usr/local/lib/cxbot-update.sh"
UPDATE_DIR="$PREFIX/update"
install -d -m 755 "$UPDATE_DIR"
chown -R "$RUN_USER":"$RUN_GROUP" "$UPDATE_DIR"
cat > "$UPDATE_HELPER" <<'HELPER_TEMPLATE'
#!/bin/bash
# CXBot 后台更新助手：由 systemd path 单元触发，独立于机器人服务运行。
set -Eeuo pipefail
PENDING="__PENDING__"
LOG="/var/log/cxbot-update.log"
[ -f "$PENDING" ] || exit 0
if [ -L "$PENDING" ]; then
    echo "更新触发文件是符号链接，已拒绝：$PENDING" >>"$LOG"
    exit 1
fi
URL="$(head -n 1 "$PENDING" | tr -d '\r')"
rm -f "$PENDING"
NAME="${URL##*/}"
NAME="${NAME%%\?*}"
case "$URL" in
    https://github.com/239LAN/CXBot/releases/download/*) ;;
    *) echo "非法更新地址：$URL" >>"$LOG"; exit 1 ;;
esac
case "$NAME" in
    cxbot-*-install.sh) ;;
    *) echo "非法安装包名称：$NAME" >>"$LOG"; exit 1 ;;
esac
TMP="$(mktemp /tmp/cxbot-update-XXXXXX.sh)"
trap 'rm -f "$TMP"' EXIT
curl -fsSL --retry 3 -o "$TMP" "$URL"
bash -n "$TMP"
echo "=== 开始更新 $(date -Is)：$URL" >>"$LOG"
bash "$TMP" >>"$LOG" 2>&1
echo "=== 更新结束 $(date -Is)" >>"$LOG"
HELPER_TEMPLATE
chmod 755 "$UPDATE_HELPER"
sed -i "s|__PENDING__|$UPDATE_DIR/pending|" "$UPDATE_HELPER"

cat > /etc/systemd/system/cxbot-update.service <<EOF
[Unit]
Description=CXBot auto update
After=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/bash $UPDATE_HELPER
EOF

cat > /etc/systemd/system/cxbot-update.path <<EOF
[Unit]
Description=Watch CXBot update trigger

[Path]
PathExists=$UPDATE_DIR/pending
Unit=cxbot-update.service

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now cxbot-update.path >/dev/null 2>&1 || true

echo "==> 配置沙箱出网过滤"
SANDBOX_NET_HELPER="/usr/local/lib/cxbot-sandbox-net.sh"
RUN_UID="$(id -u "$RUN_USER" 2>/dev/null || echo 0)"
cat > "$SANDBOX_NET_HELPER" <<'SBX_TEMPLATE'
#!/bin/bash
# CXBot 沙箱出网过滤：只放行公网，拦截回环、内网、链路本地与 CGNAT。
# 仅作用于运行用户（机器人 + 沙箱），默认网关与本机 DNS 例外。
set -Eeuo pipefail
RUN_UID="__RUN_UID__"
TAG="CXBOT_SBX"
V6TAG="CXBOT_SBX6"

apply_v4() {
    command -v iptables >/dev/null 2>&1 || return 0
    iptables -N "$TAG" 2>/dev/null || true
    iptables -F "$TAG"
    iptables -C OUTPUT -j "$TAG" 2>/dev/null || iptables -A OUTPUT -j "$TAG"
    GW="$(ip route show default 2>/dev/null | awk '{print $3; exit}')"
    if [ -n "$GW" ]; then
        iptables -A "$TAG" -m owner --uid-owner "$RUN_UID" -d "$GW" -j ACCEPT
    fi
    for dns in 127.0.0.53 127.0.0.54; do
        iptables -A "$TAG" -m owner --uid-owner "$RUN_UID" -d "$dns" -p udp --dport 53 -j ACCEPT
        iptables -A "$TAG" -m owner --uid-owner "$RUN_UID" -d "$dns" -p tcp --dport 53 -j ACCEPT
    done
    for net in 127.0.0.0/8 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.64.0.0/10 0.0.0.0/8; do
        iptables -A "$TAG" -m owner --uid-owner "$RUN_UID" -d "$net" -j REJECT
    done
}

apply_v6() {
    command -v ip6tables >/dev/null 2>&1 || return 0
    ip6tables -N "$V6TAG" 2>/dev/null || true
    ip6tables -F "$V6TAG"
    ip6tables -C OUTPUT -j "$V6TAG" 2>/dev/null || ip6tables -A OUTPUT -j "$V6TAG"
    ip6tables -A "$V6TAG" -m owner --uid-owner "$RUN_UID" -d ::1/128 -p udp --dport 53 -j ACCEPT
    ip6tables -A "$V6TAG" -m owner --uid-owner "$RUN_UID" -d ::1/128 -p tcp --dport 53 -j ACCEPT
    for net in ::1/128 fc00::/7 fe80::/10; do
        ip6tables -A "$V6TAG" -m owner --uid-owner "$RUN_UID" -d "$net" -j REJECT
    done
}

clear_rules() {
    command -v iptables >/dev/null 2>&1 || return 0
    iptables -D OUTPUT -j "$TAG" 2>/dev/null || true
    iptables -F "$TAG" 2>/dev/null || true
    iptables -X "$TAG" 2>/dev/null || true
    if command -v ip6tables >/dev/null 2>&1; then
        ip6tables -D OUTPUT -j "$V6TAG" 2>/dev/null || true
        ip6tables -F "$V6TAG" 2>/dev/null || true
        ip6tables -X "$V6TAG" 2>/dev/null || true
    fi
}

case "${1:-apply}" in
    apply) apply_v4; apply_v6 ;;
    clear) clear_rules ;;
esac
SBX_TEMPLATE
chmod 755 "$SANDBOX_NET_HELPER"
sed -i "s|__RUN_UID__|$RUN_UID|" "$SANDBOX_NET_HELPER"

cat > /etc/systemd/system/cxbot-sandbox-net.service <<EOF
[Unit]
Description=CXBot sandbox network filter
After=network-online.target
Wants=network-online.target
Before=$SERVICE_NAME

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/bash $SANDBOX_NET_HELPER apply
ExecStop=/bin/bash $SANDBOX_NET_HELPER clear

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now cxbot-sandbox-net.service >/dev/null 2>&1 || \
    echo "警告：沙箱出网过滤未启用（可手动执行 $SANDBOX_NET_HELPER apply）"

NEEDS_CONFIG=0
if [[ "$CREATED_CONFIG" -eq 1 ]]; then
    NEEDS_CONFIG=1
elif ! (cd "$PREFIX" && PYTHONPATH="$PREFIX" "$PREFIX/.venv/bin/python" -c "import config; config.Config.load()" >/dev/null 2>&1); then
    NEEDS_CONFIG=1
fi

ENABLED=0
if [[ "$START_SERVICE" -eq 0 ]]; then
    echo "==> 已安装，按 --no-start 未启动服务"
elif [[ "$NEEDS_CONFIG" -eq 1 ]]; then
    echo "==> 已安装，请先填写 $PREFIX/config.yml 与 /etc/cxbot/env 后再启动"
else
    echo "==> 启动服务并设置开机自启"
    systemctl enable "$SERVICE_NAME" >/dev/null 2>&1
    systemctl restart "$SERVICE_NAME"
    ENABLED=1
fi

if command -v bwrap >/dev/null 2>&1; then
    echo "==> 已检测到 bubblewrap，命令沙箱可用"
else
    echo "警告：未检测到 bubblewrap，在线命令执行将不可用（避免无隔离读取宿主文件）"
    echo "  建议安装：apt install -y bubblewrap；如确需降级（不推荐）可设置 SANDBOX_MODE=plain"
fi

if [[ "$ENABLED" -eq 1 ]]; then
    AUTOSTART_LINE="已启用（崩溃后自动重启）"
else
    AUTOSTART_LINE="未启用，完成配置后执行 systemctl enable --now $SERVICE_NAME"
fi

cat <<EOF

安装完成。
  配置文件：$PREFIX/config.yml
  密钥文件：/etc/cxbot/env
  数据目录：$PREFIX/data
  查看状态：systemctl status $SERVICE_NAME
  实时日志：journalctl -u $SERVICE_NAME -f
  重启服务：systemctl restart $SERVICE_NAME
  开机自启：$AUTOSTART_LINE
EOF

if [[ "$NEEDS_CONFIG" -eq 1 ]]; then
    cat <<EOF

下一步：
  1) 编辑 $PREFIX/config.yml 填写 bot.app_id 等配置，在 /etc/cxbot/env 填写 QQ_CLIENT_SECRET、LLM_API_KEY 等密钥
  2) 启动并设置开机自启：systemctl enable --now $SERVICE_NAME
EOF
elif [[ "$ENABLED" -eq 0 ]]; then
    cat <<EOF

下一步：
  启动并设置开机自启：systemctl enable --now $SERVICE_NAME
EOF
fi

exit 0

__PAYLOAD_BELOW__
