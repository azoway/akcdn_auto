# akcdn_auto

[AKCDN IX CCN](https://cdn.akile.ai/?ref=48521618) 专线，10 元起可用，但加白名单 IP 很繁琐。这个项目用官方 API 让一台 VPS 自动加白。

---

一台没被墙的 Debian VPS 当「敲门员」：客户端碰一下 VPS 的某个端口，VPS 把这个客户端 IP 写进 Akile CDN 对应转发规则的入口白名单。客户端接着连 CDN 就通了。

不用登录控制台，不用手动复制 IP。没有配置文件，token 和 node_id 两个参数。

```
客户端 ──① 敲门──▶ VPS:20001        （不监听任何程序，只记日志）
                    │
                    │ ② 读到来源 IP
                    ▼
              PUT cdnapi.akile.ai/api/open/rules/101/entry-whitelist
                    │
客户端 ──③ 连 CDN──▶ 落地
```

`20001` 就是那条规则的 `listen_port`，CDN 边缘和 VPS 用同一个端口号。

---

## 它做什么

1. 启动时 `GET /rules?node_id=5`，把这个节点下所有 `listen_port` 抓出来当敲门端口。之后每 300 秒复查。
2. nftables 在敲门端口上挂 `log` + `drop`。端口不 bind，没有服务。客户端连它是超时或拒绝，正常。
3. 进程读内核日志（`/dev/kmsg`），拿到 `SRC=<IP> DPT=<端口>`。
4. 按端口查出 `rule_id`，`PUT` 改 `entry_whitelist`。写之前先看接口上是不是已经是这个 IP，是就不写。同一个 IP 5 秒内重复敲门直接跳过。

那张 nftables 表**只做传感器**：记日志、丢包。不放行任何东西，不管 SSH，不碰系统原有规则。

---

## 安装

需要一个 [Akile CDN](https://cdn.akile.ai/?ref=48521618) 账号，并在控制台建好转发规则。在「API 密钥」生成 token。

```bash
curl -fsSL https://raw.githubusercontent.com/azoway/akcdn_auto/main/run.sh \
  | bash -s -- ak_你的token 5
```

第一个参数是 token，第二个是 `node_id`，不写默认 `5`。

不知道 `node_id` 是几：

```bash
akcdn-auto nodes
```

```
node_id=5      🇭🇰示例节点 · HK  (3 条规则)  ← 当前配置
    id=101      alpha          敲门端口=20001  白名单=198.51.100.10
    id=102      beta           敲门端口=20003  白名单=198.51.100.11
```

装完直接可用。升级就是重跑同一条命令；不给 token 时沿用已有的，给了就覆盖。

### 服务器要求

- Debian 12 / Ubuntu 22.04+，x86_64 或 arm64
- root + systemd
- 能访问 `cdnapi.akile.ai`
- 主机商面板放行 SSH + 敲门端口（TCP **和** UDP）

不用装 Python 包，只用标准库 + `nft`。

---

## 参数

只有两个会变的东西：

| 参数 | 说明 |
|---|---|
| `--token` | Akile API 密钥。也可用环境变量 `AKCDN_AUTO_TOKEN` |
| `--node-id` | 跟踪哪个节点，默认 `5`。也可用 `AKCDN_AUTO_NODE_ID` |

两个参数写在子命令前后都行。安装时它们存进 `/etc/default/akcdn-auto`（权限 `600`），
由 systemd 通过 `EnvironmentFile` 传进去 —— 不进 `ExecStart`，`ps` 里看不到。

其余全是常量，没有配置入口：

| 常量 | 值 |
|---|---|
| `api_base` | `https://cdnapi.akile.ai/api/open` |
| `nft.table` | `akcdn_auto` |
| `nft.render_path` | `/etc/nftables.d/akcdn_auto.nft` |

### 端口从哪来

不用填。程序自己跟上接口：

- 控制台**新建**规则 → 300 秒内自动变成敲门端口
- **停用**规则 → 自动摘掉
- **改** `listen_port` → 自动跟着换
- 两条规则撞同一个 `listen_port` → 跳过后面那条，日志警告

---

## 命令

```
akcdn-auto verify                连接口核对 token 和 node_id    ← 装完先跑这个
akcdn-auto nodes                 列账号下的 node_id 和各自的规则
akcdn-auto ports                 只打印当前 node_id 的敲门端口
akcdn-auto rules [--json]        列该节点的规则和监听端口
akcdn-auto status                规则、白名单、当前端口
akcdn-auto watch                 前台跑守护进程（systemd 用这个）
akcdn-auto set <端口|id|名字> <IP>  手动改白名单
akcdn-auto clear <...> --yes     清空白名单（节点开启时会被拒）
akcdn-auto knock <host> <port>   从本机敲门
akcdn-auto render                打印 nftables 规则（不加载）
akcdn-auto apply                 生成并加载 nftables
akcdn-auto --self-test           跑内置自检
```

`verify` 的真实输出：

```
akcdn-auto 1.0.0 自检
接口      https://cdnapi.akile.ai/api/open
Token     ak_ab12****89ef
节点      node_id=5

node_id=5 下读到 3 条规则

规则 alpha        id=101      敲=20001  白名单=198.51.100.10    🇭🇰示例节点 · HK
规则 beta         id=102      敲=20003  白名单=(空)             🇭🇰示例节点 · HK

按敲门端口核对：
  20001  → alpha
  20003  → beta

全部对上了。
```

返回码：`0` 对上，`1` 有问题，`2` 参数错，`4` token 无效。
`watch` 启动时也做同样的核对；`node_id` 下没有规则就直接退出，不跑起来假装在工作。

改完控制台：`systemctl reload akcdn-auto`。

---

## 客户端怎么配合

核心技巧：**用一个永远连不上的假节点做健康检查**。

配两个节点指向同一个真实服务（同协议、同密码），只是地址不同：

- **敲门节点** → `VPS:20001`。永远连不上，因为那个端口没有服务
- **真实节点** → `CDN 入口:20001`

放进 `fallback`，敲门节点排前面。健康检查发现它挂了 → 自动切真实节点，
而**那个失败本身就是敲门**。下次检查再敲一次，白名单就一直是你当前 IP。

Clash：

```yaml
proxies:
  - name: "knock-hk"
    type: ss              # 或者 vmess / trojan / 你实际用的
    server: 203.0.113.10  # VPS 公网 IP
    port: 20001           # 敲门端口 = 该规则的 listen_port
    cipher: aes-128-gcm   # 随便填，反正连不上
    password: "knock"

  - name: "hk"
    type: ss
    server: hk.edge.example.com  # CDN 入口
    port: 20001
    cipher: aes-128-gcm
    password: "你的真实密码"

proxy-groups:
  - name: "AKCDN-hk"
    type: fallback
    proxies: ["knock-hk", "hk"]
    url: "http://cp.cloudflare.com/generate_204"
    interval: 60
    lazy: false        # 必须 false
```

`lazy: false` 是重点。`lazy: true` 时 Clash 不主动测速，敲门节点永远不被碰，整套是死的。

sing-box 用 `urltest`，`tolerance: 0`，按顺序回落。v2rayN / Shadowrocket 同一个思路。

手动敲一次：

```bash
akcdn-auto --token ak_xxx knock 203.0.113.10 20001
```

**敲门端口不监听任何程序**，`nc -vz` 报拒绝/超时都正常。服务器一两秒内更新白名单。

---

## 排障

**`verify` 说 node_id 下没有规则**

```bash
akcdn-auto nodes
```

挑一个有规则的数字重跑安装。一个都没有，说明还没在控制台建转发规则。

**敲门没反应**

```bash
nft list table inet akcdn_auto                 # 日志规则生效了吗
journalctl -k -f | grep akcdn_auto             # 服务器真收到包了吗
akcdn-auto --token ak_xxx knock <VPS_IP> <端口>  # 再敲一次
```

第三步无输出 → 包没到 VPS。查主机商安全组，敲门端口要 **UDP 和 TCP 都放行**。

**有日志但白名单没变**

```bash
journalctl -u akcdn-auto -n 50 --no-pager
```

- token 无效 → 日志里有 `密钥无效`
- IP 是私网 / CGNAT（`100.64.0.0/10`）→ 跳过。客户端在 NAT 后面，拿到的不是公网 IP

**客户端连不上 CDN**

- 对一下 CDN 规则的 `listen_port` 和客户端写的端口（`akcdn-auto status`）
- 白名单只放一个 IP。换网络（4G↔WiFi）就得重新敲门
- 敲门节点必须配成**永远连不上**。它能连上的话 fallback 就一直停在它上面

**容器里没有 `/dev/kmsg`**

```bash
AKCDN_AUTO_SOURCE=sniff akcdn-auto --token ak_xxx watch
```

直接抓包（需要 `CAP_NET_RAW`）。

---

## 和别人共存

这个程序**只操作自己那张表**：`table inet akcdn_auto`。docker、ufw、fail2ban、你手写的规则，全部原样保留。

- 加载时先 `delete table inet akcdn_auto` 再重建。删的是自己，不是 `flush ruleset`
- 自定义 chain 用 `priority -10`，排在其它 filter 链前面。敲门端口的 `log` + `drop` 先跑
- **不读也不写 `/etc/nftables.conf`**，不接管 `nftables.service`。开机恢复靠独立的 `akcdn-auto-nft.service`
- 装之前做只读冲突检查，有问题就停手，nftables 一个字节不动

### 装之前检查什么

| 检查 | 处理 |
|---|---|
| 敲门端口上已有程序 `listen` | **拦下**。端口被占内核不会记日志，敲门永远不生效 |
| `table inet akcdn_auto` 已存在但没有本程序痕迹 | **拦下**。可能你手建的，先看一眼 |
| `table inet akcdn_auto` 存在且是本程序装的 | 放行，当升级处理 |
| `include` 文件被别的内容占了 | 提示，覆盖 |
| ufw / firewalld 开着 | 只提示，不 flush 它们的表 |

### 卸载

```bash
bash run.sh uninstall              # 保留 token
bash run.sh uninstall --purge      # 连 token 一起删
```

只做这些：停两个 unit、`delete table inet akcdn_auto`、删自己写的文件。
**不 flush、不碰 `/etc/nftables.conf`、不动 `nftables.service`、不卸包**。
`--purge` 只删本地文件，真要吊销去 Akile 控制台作废密钥。

---

## 安全边界

- 接口只能改**已有**规则的入口白名单，规则本身还在控制台建
- 白名单只放**一个** IPv4，这是接口限制
- 不保护源站，不做回源过滤 —— 那是另一个问题
- 不给 token 装不上，不会出现「装完不知道自己配错」的状态

---

## 目录

```
run.sh                                  安装 / 卸载
akcdn_auto.py                           程序本体
tests/run.sh                            全部测试
tests/test_install_flow.sh              装→改 token→重装→卸载→purge
tests/test_nft_isolation.sh             只动自己那张表
tests/test_script_lint.sh               脚本静态检查
```

装完之后：

```
/etc/default/akcdn-auto                 token + node_id，600
/var/lib/akcdn_auto/state.json          每条规则最后写入的 IP
/etc/nftables.d/akcdn_auto.nft          自己那张表的持久化规则
/etc/systemd/system/akcdn-auto.service      主进程
/etc/systemd/system/akcdn-auto-nft.service  开机只加载自己那张表
/usr/local/lib/akcdn_auto/              程序本体
/usr/local/sbin/akcdn-auto              包装器
```

## 接口

- 鉴权：`X-API-Key: ak_...`
- `GET /rules?node_id=N` 返回 `id`、`listen_port`、当前 `entry_whitelist`
- `PUT /rules/:id/entry-whitelist` 只接受**一个** IPv4，可带 `/32`
- 响应里 `entry_whitelist` 带 `/32`，程序比较前统一成裸 IP，否则幂等判断永远不命中
- 节点开启白名单时**不能清空**，`clear` 检查 `node_name` 后拒绝
- 每个来源 IP 每分钟最多 120 次，程序本地限速 60/分

## License

GPL-3.0
