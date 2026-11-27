#!/bin/bash
# akcdn-auto 安装 / 卸载。Debian 12 / Ubuntu 22+ 上以 root 运行。
#
#   安装：bash run.sh <token> [node_id]
#   卸载：bash run.sh uninstall
#
# 只操作自己那张 nftables 表。不 flush，不碰 /etc/nftables.conf，
# 不接管 nftables.service，别人的规则一个字节都不动。

set -euo pipefail

BASE_URL=${BASE_URL:-https://raw.githubusercontent.com/azoway/akcdn_auto/main}

# 全都能被环境变量覆盖，测试靠这个把路径重定向到 /tmp。
: "${ENV_DIR:=/etc/default}"
: "${ENV_FILE:=$ENV_DIR/akcdn-auto}"
: "${STATE_DIR:=/var/lib/akcdn_auto}"
: "${LIB_DIR:=/usr/local/lib/akcdn_auto}"
: "${PY_INSTALLED:=$LIB_DIR/akcdn_auto.py}"
: "${BIN:=/usr/local/sbin/akcdn-auto}"
: "${UNIT:=/etc/systemd/system/akcdn-auto.service}"
: "${NFT_INCLUDE_DIR:=/etc/nftables.d}"
: "${NFT_INCLUDE:=$NFT_INCLUDE_DIR/akcdn_auto.nft}"
: "${NFT_TABLE:=akcdn_auto}"
: "${NFT_RESTORE_UNIT:=/etc/systemd/system/akcdn-auto-nft.service}"
: "${MARKER:=$STATE_DIR/.installed}"

SERVICE=akcdn-auto
NFT_SERVICE=akcdn-auto-nft

die() { printf '%s\n' "$1" >&2; exit 1; }
note() { printf '%s\n' "$1"; }
warn() { printf '!! %s\n' "$1" >&2; }

usage() {
  cat <<EOF
akcdn-auto — nftables 敲门更新 Akile CDN 白名单

用法:
  run.sh <token> [node_id]     安装或升级（node_id 默认 5）
  run.sh uninstall             卸载，保留 token
  run.sh uninstall --purge     卸载，连 token 一起删
  run.sh --help

例子:
  bash run.sh ak_xxxxxxxx... 5

环境变量:
  TOKEN=ak_xxx                 等价于第一个参数
  NODE_ID=5                    等价于第二个参数

没有配置文件。token 和 node_id 存在 ${ENV_FILE}（权限 600），
由 systemd 通过 EnvironmentFile 传进去，不会出现在 ps 里。
EOF
}

require_root() {
  # AKCDN_SKIP_ROOT=1 只给测试用。
  [ "${AKCDN_SKIP_ROOT:-0}" = "1" ] && return 0
  [ "$(id -u)" -eq 0 ] || die "需要 root"
}

require_debian() {
  [ -f /etc/debian_version ] || die "只处理 Debian/Ubuntu。别的发行版手动装 nftables + python3。"
  command -v systemctl >/dev/null 2>&1 || die "需要 systemd"
}

# ==========================================================================
# 安装
# ==========================================================================

install_packages() {
  export DEBIAN_FRONTEND=noninteractive
  note "==> 安装 nftables / python3 / curl"
  apt-get update -qq
  apt-get install -y -qq nftables python3 curl ca-certificates iproute2 >/dev/null
  command -v nft >/dev/null 2>&1 || die "nftables 装不上，检查 apt 源"
}

fetch_program() {
  install -d -m 0755 "$LIB_DIR" "$(dirname "$BIN")"
  local local_py=""
  if [ -n "${AKCDN_LOCAL_DIR:-}" ] && [ -f "$AKCDN_LOCAL_DIR/akcdn_auto.py" ]; then
    local_py=$AKCDN_LOCAL_DIR/akcdn_auto.py
  elif [ -f "$(pwd)/akcdn_auto.py" ]; then
    local_py=$(pwd)/akcdn_auto.py
  fi

  if [ -n "$local_py" ]; then
    note "==> 使用本地 $local_py"
    install -m 0755 "$local_py" "$PY_INSTALLED"
  else
    note "==> 下载 akcdn_auto.py"
    curl -fsSL --retry 3 --max-time 60 "$BASE_URL/akcdn_auto.py" -o "$PY_INSTALLED.tmp"
    install -m 0755 "$PY_INSTALLED.tmp" "$PY_INSTALLED"
    rm -f "$PY_INSTALLED.tmp"
  fi

  cat >"$BIN" <<EOF
#!/bin/sh
exec python3 "$PY_INSTALLED" "\$@"
EOF
  chmod 755 "$BIN"
  python3 "$PY_INSTALLED" --version >/dev/null || die "akcdn_auto.py 跑不起来"
}

write_env() {
  # token 放文件里而不是 ExecStart 参数里 —— systemd 的 ps 输出带完整命令行。
  install -d -m 0755 "$ENV_DIR" "$NFT_INCLUDE_DIR" "$STATE_DIR"

  if [ -z "${TOKEN:-}" ] && [ -f "$ENV_FILE" ]; then
    TOKEN=$(sed -n 's/^AKCDN_AUTO_TOKEN=//p' "$ENV_FILE" | head -1)
    note "==> 沿用 ${ENV_FILE} 里已有的 token"
  fi
  if [ -z "${NODE_ID:-}" ] && [ -f "$ENV_FILE" ]; then
    NODE_ID=$(sed -n 's/^AKCDN_AUTO_NODE_ID=//p' "$ENV_FILE" | head -1)
  fi
  NODE_ID=${NODE_ID:-5}

  case "$NODE_ID" in
    ''|*[!0-9]*) die "node_id 必须是数字: ${NODE_ID}" ;;
  esac
  [ "$NODE_ID" -ge 1 ] || die "node_id 必须 >= 1（默认 5）"
  [ -n "${TOKEN:-}" ] || die "没给 token。用法: bash run.sh <token> [node_id]"

  note "==> 写入 ${ENV_FILE}（node_id=${NODE_ID}）"
  umask 077
  cat >"$ENV_FILE" <<EOF2
# akcdn-auto 的运行参数。由 run.sh 生成，权限 600。
AKCDN_AUTO_TOKEN=$TOKEN
AKCDN_AUTO_NODE_ID=$NODE_ID
EOF2
  chmod 600 "$ENV_FILE"
  umask 022

  date +%s > "$MARKER" 2>/dev/null || true
}

env_value() {
  [ -f "$ENV_FILE" ] || return 0
  sed -n "s/^$1=//p" "$ENV_FILE" | head -1
}

py() {
  # 统一带上表名和规则文件路径，测试靠这两个变量重定向。
  AKCDN_AUTO_TABLE="$NFT_TABLE" AKCDN_AUTO_RENDER_PATH="$NFT_INCLUDE" \
    AKCDN_AUTO_STATE="${AKCDN_AUTO_STATE:-$STATE_DIR/state.json}" \
    python3 "$PY_INSTALLED" "$@"
}

verify_config() {
  local token node_id
  token=$(env_value AKCDN_AUTO_TOKEN)
  node_id=$(env_value AKCDN_AUTO_NODE_ID)
  note "==> 连接口核对 token 和 node_id=${node_id}"
  local out
  if out=$(py verify --token "$token" --node-id "${node_id}" 2>&1); then
    printf '%s\n' "$out"
    return 0
  fi
  printf '%s\n' "$out" >&2
  warn ""
  warn "核对没过。常见原因：token 失效、node_id 不对（跑 $BIN nodes）、该节点下没有规则。"
  warn "配置不对时服务不会启动 —— 它跑起来也永远更新不到任何规则。"
  return 1
}

config_ports() {
  # 敲门端口来自接口，本地不存。没 token 就返回空，冲突检查跳过端口那两项。
  local token node_id
  token=$(env_value AKCDN_AUTO_TOKEN)
  [ -n "$token" ] || return 0
  node_id=$(env_value AKCDN_AUTO_NODE_ID)
  py ports --token "$token" --node-id "${node_id}" 2>/dev/null || true
}

check_nft_conflicts() {
  # 装之前把现场看清楚：只报告，不改任何东西。
  local problems=0

  # 同名表已存在：可能是上次安装留下的，也可能是别人手建的
  if nft list table inet "$NFT_TABLE" >/dev/null 2>&1; then
    if [ -f "$MARKER" ] || [ -f "$PY_INSTALLED" ]; then
      note "==> 已有 table inet ${NFT_TABLE}（本程序上次装的），会被覆盖重建"
    else
      warn "table inet $NFT_TABLE 已存在，但找不到本程序的安装痕迹。"
      warn "继续装会删掉并重建它。先看一眼：nft list table inet $NFT_TABLE"
      problems=1
    fi
  fi

  if [ -f "$NFT_INCLUDE" ] && ! grep -q "$NFT_TABLE" "$NFT_INCLUDE" 2>/dev/null; then
    warn "$NFT_INCLUDE 已存在但内容不像我们的，会被覆盖。"
  fi

  # 敲门端口上已经有程序在 listen —— 内核不会打日志，敲门永远不生效
  local ports busy=""
  ports=$(config_ports)
  if [ -n "$ports" ] && command -v ss >/dev/null 2>&1; then
    busy=$(ss -H -lntup 2>/dev/null | awk -v ports="$ports" '
      BEGIN { n = split(ports, want, " "); for (i = 1; i <= n; i++) w[want[i]] = 1 }
      { local = $5; sub(/.*:/, "", local); if (local in w) print local }' | sort -u || true)
  fi
  if [ -n "$busy" ]; then
    warn "这些敲门端口上已经有程序在监听：$busy"
    warn "端口被占着内核不会记我们的日志，敲门不会生效。在控制台换一组 listen_port。"
    problems=1
  fi

  if systemctl is-active --quiet "$SERVICE" 2>/dev/null; then
    note "==> $SERVICE 已经在跑，这次是升级"
  fi

  return "$problems"
}

write_unit() {
  note "==> 写入 ${UNIT}"
  cat >"$UNIT" <<EOF
[Unit]
Description=akcdn-auto — nftables knock to Akile CDN whitelist
Documentation=https://github.com/azoway/akcdn_auto
After=network-online.target nftables.service
Wants=network-online.target

[Service]
Type=simple
# token 从文件读，不进命令行（ps 里看不到）
EnvironmentFile=$ENV_FILE
ExecStart=$BIN watch
# systemctl reload 重新同步规则并重建 nftables
ExecReload=/bin/kill -HUP \$MAINPID
Restart=always
RestartSec=5
# 参数错误（退出码 2）不会自己好，别无限重启刷日志
RestartPreventExitStatus=2
# 调 nft 需要 CAP_NET_ADMIN
CapabilityBoundingSet=CAP_NET_ADMIN CAP_NET_RAW CAP_DAC_READ_SEARCH
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
}

check_firewall() {
  if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "^Status: active"; then
    warn "ufw 开着。akcdn_auto 只动自己的 inet 表，不 flush ufw 的。两个都配容易看花眼。"
  fi
  if systemctl is-active --quiet firewalld 2>/dev/null; then
    warn "firewalld 开着，建议 systemctl disable --now firewalld"
  fi
}

load_nft() {
  note "==> 生成并加载 nftables 规则"
  local token node_id
  token=$(env_value AKCDN_AUTO_TOKEN)
  node_id=$(env_value AKCDN_AUTO_NODE_ID)
  if ! py apply --token "$token" --node-id "${node_id}"; then
    warn "nftables 加载失败。先跑：$BIN verify"
    warn "不修好之前敲门不会被检测到 —— 日志规则没生效。"
    return 1
  fi
}

persist_nft() {
  # 程序自己会把持久化规则写到 render_path，也就是 $NFT_INCLUDE
  [ -f "$NFT_INCLUDE" ] || return 0

  # 不用 /etc/nftables.conf，也不碰 nftables.service —— 那个文件属于系统，
  # 往里写 flush ruleset 会把别人的规则全清掉。只加载自己那张表。
  note "==> 写 ${NFT_RESTORE_UNIT}（只加载 table inet ${NFT_TABLE}）"
  cat >"$NFT_RESTORE_UNIT" <<EOF
[Unit]
Description=akcdn-auto: 加载自己的 nftables 表
Documentation=https://github.com/azoway/akcdn_auto
DefaultDependencies=no
After=nftables.service
Before=network-pre.target $SERVICE.service

[Service]
Type=oneshot
RemainAfterExit=yes
# 只 delete 自己那张表，绝不 flush。
ExecStart=/usr/sbin/nft delete table inet $NFT_TABLE
ExecStart=-/usr/sbin/nft -f $NFT_INCLUDE

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable "$NFT_SERVICE" >/dev/null 2>&1 || true
}

start_service() {
  note "==> 启动 $SERVICE"
  systemctl enable "$SERVICE" >/dev/null 2>&1 || true
  systemctl restart "$SERVICE"
  sleep 2
  if systemctl is-active --quiet "$SERVICE"; then
    note "==> 起来了"
    return 0
  fi
  warn "没起来。原因："
  journalctl -u "$SERVICE" -n 25 --no-pager >&2 || true
  return 1
}

port_hint() {
  local ports node_id
  node_id=$(env_value AKCDN_AUTO_NODE_ID)
  ports=$(config_ports | tr ' ' ',')
  cat <<EOF

================ 接下来 ================
1. 主机商面板 / 云安全组放行这些端口的 UDP 和 TCP：
     ${ports:-<接口里暂时没有规则，加一条再跑 $BIN ports>}
   同时放行 SSH 和你真实的业务端口。

2. 客户端配回落：回落地址指向这台 VPS，端口填上面任意一个。
   客户端连它连不上 —— 那只是敲门。敲完，VPS 就把你的公网 IP 写进
   node_id=${node_id} 下对应规则的 CDN 白名单。

3. 排查：
     $BIN status        规则、白名单、当前端口
     $BIN verify        连接口核对一遍
     journalctl -u $SERVICE -f

换 token / node_id：重跑 run.sh 带新参数。
改敲门端口：在 Akile 控制台改 listen_port，服务 300 秒内自己跟上。
=======================================

EOF
}

do_install() {
  require_root
  require_debian
  install_packages
  fetch_program
  write_env
  write_unit
  check_firewall

  # 只读检查，放在真正改 nftables 之前：有问题就停，表还没被动过。
  check_nft_conflicts || {
    warn ""
    warn "上面这些问题先处理掉再装。nftables 一个字节都没改。"
    exit 1
  }

  local ok=1
  local ready=0

  load_nft || ok=0
  persist_nft
  if verify_config; then
    ready=1
  else
    ok=0
  fi

  [ "$ready" -eq 1 ] && { start_service || ok=0; }

  port_hint

  if [ "$ok" -eq 0 ]; then
    warn "有一步没成功，往上翻看提示。"
    exit 1
  fi
}

# ==========================================================================
# 卸载
# ==========================================================================

remove_file() {
  [ -e "$1" ] || return 0
  note "==> 删 $1"
  rm -f "$1"
}

do_uninstall() {
  local keep_secret=1
  local arg
  for arg in "$@"; do
    case "$arg" in
      --purge) keep_secret=0 ;;
      *) die "不认识的参数: ${arg}（用法见 run.sh --help）" ;;
    esac
  done

  require_root

  if systemctl list-unit-files "$SERVICE.service" >/dev/null 2>&1; then
    note "==> 停 $SERVICE"
    systemctl disable --now "$SERVICE" >/dev/null 2>&1 || true
  fi
  if systemctl list-unit-files "$NFT_SERVICE.service" >/dev/null 2>&1; then
    note "==> 停 $NFT_SERVICE"
    systemctl disable --now "$NFT_SERVICE" >/dev/null 2>&1 || true
  fi

  # 只删自己那张表。不是 flush ruleset —— 别人的表全留着。
  if command -v nft >/dev/null 2>&1; then
    if nft list table inet "$NFT_TABLE" >/dev/null 2>&1; then
      note "==> 删除 table inet $NFT_TABLE"
      nft delete table inet "$NFT_TABLE" \
        || warn "删表失败，手动跑：nft delete table inet $NFT_TABLE"
    else
      note "==> table inet $NFT_TABLE 不存在，跳过"
    fi

    local left
    left=$(nft list tables 2>/dev/null || true)
    if [ -n "$left" ]; then
      note ""
      note "==> 卸载后仍然存在的表（都不是我们建的）："
      printf '%s\n' "$left" | sed 's/^/    /'
      note ""
    fi
  fi

  remove_file "$UNIT"
  remove_file "$NFT_RESTORE_UNIT"
  remove_file "$NFT_INCLUDE"
  remove_file "$BIN"
  remove_file "$MARKER"

  if [ -d "$LIB_DIR" ]; then
    remove_file "$PY_INSTALLED"
    rm -rf "$LIB_DIR/__pycache__" 2>/dev/null || true
    rmdir "$LIB_DIR" 2>/dev/null || true
  fi

  [ -d "$STATE_DIR" ] && { note "==> 删 $STATE_DIR"; rm -rf "$STATE_DIR"; }

  if [ -f "$ENV_FILE" ]; then
    if [ "$keep_secret" -eq 1 ]; then
      note "==> 保留 ${ENV_FILE}（含 token，自己看着办）"
    else
      note "==> 删 ${ENV_FILE}"
      rm -f "$ENV_FILE"
    fi
  fi

  systemctl daemon-reload
  systemctl reset-failed "$SERVICE.service" 2>/dev/null || true
  systemctl reset-failed "$NFT_SERVICE.service" 2>/dev/null || true

  note ""
  note "==> 卸载完成"
  note ""
  note "没动的东西：/etc/nftables.conf、nftables.service、别人的 nft 表和规则、nftables/python3 包。"
  if [ "$keep_secret" -eq 0 ]; then
    note "token 已删。记得去 Akile 控制台把那个密钥作废 —— 删本地文件不等于吊销。"
  fi
}

# ==========================================================================
# 入口
# ==========================================================================

main() {
  case "${1:-}" in
    ""|install)
      shift || true
      local token="" node_id=""
      [ $# -gt 0 ] && { token=$1; shift; }
      [ $# -gt 0 ] && { node_id=$1; shift; }
      [ $# -eq 0 ] || die "参数多了: $*（用法见 run.sh --help）"
      [ -z "$token" ] || TOKEN=$token
      [ -z "$node_id" ] || NODE_ID=$node_id
      do_install
      ;;
    uninstall|remove)
      shift || true
      do_uninstall "$@"
      ;;
    -h|--help|help)
      usage
      ;;
    -*)
      usage >&2
      die "不认识的选项: $1"
      ;;
    *)
      # 第一个参数不是子命令，那就是 token
      TOKEN=$1
      shift
      [ $# -gt 0 ] && { NODE_ID=$1; shift; }
      [ $# -eq 0 ] || die "参数多了: $*（用法见 run.sh --help）"
      do_install
      ;;
  esac
}

[ "${AKCDN_LIB_ONLY:-0}" = "1" ] || main "$@"
