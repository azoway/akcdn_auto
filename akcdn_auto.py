#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""akcdn-auto — nftables 敲门，更新 Akile CDN 入口白名单。

服务器上一直跑着这个进程。nftables 把打到敲门端口的包记进内核日志并丢弃，
进程从日志里读出源 IP，再调 Akile CDN 开放接口，把对应规则的入口白名单
改成这个 IP。客户端先碰一下敲门端口，接着连 CDN 就通了。

敲门端口不用配：接口里每条规则的 listen_port 就是它。规则增删、端口变动，
每 300 秒自己跟上。

只需要 Python 3.8+ 标准库。nft 是外部命令，其余全部自带。
"""

import argparse
import errno
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1.0.0"

LOG = logging.getLogger("akcdn-auto")

# 定死的东西，没有配置入口。环境变量只给测试和特殊情况留口子。
API_BASE = os.environ.get("AKCDN_AUTO_API_BASE") or "https://cdnapi.akile.ai/api/open"
NFT_TABLE = os.environ.get("AKCDN_AUTO_TABLE") or "akcdn_auto"
NFT_RENDER_PATH = os.environ.get("AKCDN_AUTO_RENDER_PATH") or "/etc/nftables.d/akcdn_auto.nft"
NFT_BIN = os.environ.get("AKCDN_AUTO_NFT") or ""
STATE_PATH = os.environ.get("AKCDN_AUTO_STATE") or "/var/lib/akcdn_auto/state.json"

DEFAULT_NODE_ID = 5
API_TIMEOUT = 15
API_RATE_PER_MIN = 60
KNOCK_COOLDOWN = 15
RULES_REFRESH_SECONDS = 300
LOG_PREFIX = "akcdn_auto "
NFT_LOG_RATE = 20
NFT_LOG_BURST = 40

SRC_RE = re.compile(r"\bSRC=([0-9]{1,3}(?:\.[0-9]{1,3}){3})\b")
DPT_RE = re.compile(r"\bDPT=([0-9]{1,5})\b")

CGNAT = ipaddress.IPv4Network("100.64.0.0/10")
DOC_NETWORKS = (
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
)


class ConfigError(Exception):
    """参数不对，直接退出。"""


class NftError(Exception):
    """nft 命令失败。"""


class ApiError(Exception):
    """Akile 开放接口错误。"""

    def __init__(self, message, status=None):
        Exception.__init__(self, message)
        self.status = status


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------


def now():
    return time.time()


def as_int(value, name, low, high):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise ConfigError("%s 需要是整数，现在是 %r" % (name, value))
    if number < low or number > high:
        raise ConfigError("%s 需要在 %s 到 %s 之间，现在是 %s" % (name, low, high, number))
    return number


def parse_ipv4(value, name="IPv4"):
    text = str(value or "").strip()
    if text.endswith("/32"):
        text = text[:-3]
    try:
        addr = ipaddress.IPv4Address(text)
    except ipaddress.AddressValueError:
        raise ConfigError("%s 不是合法的 IPv4: %r" % (name, value))
    return str(addr)


def normalize_whitelist_value(value):
    """接口返回 "203.0.113.10/32"，比较前统一成裸 IP。

    不统一的话幂等判断永远不命中，每次敲门都白写一次接口。
    """
    text = str(value or "").strip()
    if text.endswith("/32"):
        text = text[:-3]
    return text


def is_public_ipv4(value):
    try:
        addr = ipaddress.IPv4Address(str(value).strip())
    except ipaddress.AddressValueError:
        return False
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or addr in CGNAT
    ):
        return False
    return not any(addr in net for net in DOC_NETWORKS)


def atomic_write(path, text, mode=0o600):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    if not os.path.isdir(directory):
        os.makedirs(directory, 0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-akcdn-")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.chmod(path, mode)


def human_duration(seconds):
    seconds = int(max(0, seconds))
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm%02ds" % (seconds // 60, seconds % 60)
    if seconds < 86400:
        return "%dh%02dm" % (seconds // 3600, (seconds % 3600) // 60)
    return "%dd%02dh" % (seconds // 86400, (seconds % 86400) // 3600)


def mask_token(token):
    text = str(token or "")
    if not text:
        return "(空)"
    if len(text) <= 8:
        return text[:2] + "****"
    return text[:6] + "****" + text[-4:]


# --------------------------------------------------------------------------
# 参数
# --------------------------------------------------------------------------


def load_config(token=None, node_id=None):
    """token 和 node_id 是本程序仅有的两个参数，其余全是常量。"""
    token = str(token or os.environ.get("AKCDN_AUTO_TOKEN") or "").strip()
    if node_id is None:
        node_id = os.environ.get("AKCDN_AUTO_NODE_ID") or DEFAULT_NODE_ID
    cfg = {
        "token": token,
        "node_id": as_int(node_id, "node_id", 1, 2 ** 31 - 1),
        "api_base": API_BASE,
        "api_timeout": API_TIMEOUT,
        "api_rate_per_min": API_RATE_PER_MIN,
        "state_path": STATE_PATH,
        "knock_cooldown": KNOCK_COOLDOWN,
        "rules_refresh_seconds": RULES_REFRESH_SECONDS,
        "log_prefix": LOG_PREFIX,
        "nft": {
            "table": NFT_TABLE,
            "binary": NFT_BIN,
            "log_rate": NFT_LOG_RATE,
            "log_burst": NFT_LOG_BURST,
            "render_path": NFT_RENDER_PATH,
        },
    }
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,31}$", cfg["nft"]["table"]):
        raise ConfigError("nft 表名只能是字母数字下划线，最长 32 位")
    return cfg


def require_token(cfg):
    if not cfg["token"]:
        raise ConfigError("没给 token。加 --token ak_xxx，或设环境变量 AKCDN_AUTO_TOKEN")
    try:
        cfg["token"].encode("ascii")
    except UnicodeEncodeError:
        raise ConfigError("token 里有非 ASCII 字符: %s" % mask_token(cfg["token"]))
    if not re.match(r"^[\x21-\x7e]+$", cfg["token"]):
        raise ConfigError("token 里不能有空格或控制字符")


# --------------------------------------------------------------------------
# 状态
# --------------------------------------------------------------------------


class State(object):
    """每条规则最后写入的 IP。只用来显示「多久前写的」，丢了不影响工作。"""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.rules = {}
        self.load()

    def load(self):
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as exc:
            LOG.warning("状态文件读不出来，从空状态开始: %s", exc)
            return
        if not isinstance(data, dict):
            return
        for key, value in (data.get("rules") or {}).items():
            if not isinstance(value, dict):
                continue
            ip = str(value.get("ip") or "").strip()
            try:
                ipaddress.IPv4Address(ip)
            except ipaddress.AddressValueError:
                continue
            self.rules[str(key)] = {
                "ip": ip,
                "at": float(value.get("at") or 0),
                "port": int(value.get("port") or 0),
            }

    def save(self):
        with self.lock:
            payload = {"version": 1, "rules": self.rules}
            try:
                atomic_write(self.path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
            except OSError as exc:
                LOG.warning("写状态文件失败 %s: %s", self.path, exc)

    def rule_entry(self, rule_id):
        return self.rules.get(str(rule_id))

    def set_rule(self, rule_id, ip, port):
        with self.lock:
            self.rules[str(rule_id)] = {"ip": ip, "at": now(), "port": int(port or 0)}
            self.save()


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------


class RateLimiter(object):
    def __init__(self, per_minute):
        self.rate = float(max(1, int(per_minute)))
        self.tokens = self.rate
        self.updated = time.monotonic()
        self.lock = threading.Lock()

    def take(self, timeout=60.0):
        deadline = time.monotonic() + timeout
        while True:
            with self.lock:
                current = time.monotonic()
                self.tokens = min(self.rate, self.tokens + (current - self.updated) * self.rate / 60.0)
                self.updated = current
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return True
                wait = (1.0 - self.tokens) * 60.0 / self.rate
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(max(wait, 0.05), 0.5))


class AkileApi(object):
    """Akile CDN 开放接口：列规则、改入口白名单。"""

    def __init__(self, cfg):
        self.base = cfg["api_base"]
        self.token = cfg["token"]
        self.timeout = cfg["api_timeout"]
        self.limiter = RateLimiter(cfg["api_rate_per_min"])
        self.ssl_context = None
        if self.base.startswith("https://"):
            import ssl

            self.ssl_context = ssl.create_default_context()

    def _request(self, method, path, body=None):
        try:
            self.token.encode("ascii")
        except UnicodeEncodeError:
            raise ApiError("token 里有非 ASCII 字符，HTTP 头塞不进去")
        if not self.limiter.take():
            raise ApiError("本地限速等待超时，稍后再试")

        url = self.base + path
        data = None
        headers = {
            "Accept": "application/json",
            "X-API-Key": self.token,
            "User-Agent": "akcdn-auto/%s" % VERSION,
        }
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout, context=self.ssl_context) as response:
                raw = response.read().decode("utf-8", "replace")
                code = int(getattr(response, "status", 200) or 200)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace") if exc.fp else ""
            code = int(exc.code)
        except Exception as exc:
            raise ApiError("连不上 %s: %s" % (url, exc))

        payload = None
        if raw.strip():
            try:
                payload = json.loads(raw)
            except ValueError:
                raise ApiError("接口返回的不是 JSON (HTTP %s): %s" % (code, raw[:200].replace("\n", " ")))

        if code < 200 or code >= 300:
            raise ApiError(describe_api_error(payload, code, raw), status=code)
        if isinstance(payload, dict) and payload.get("error") and payload.get("data") is None:
            raise ApiError(describe_api_error(payload, code, raw), status=code)
        if isinstance(payload, dict) and "data" in payload:
            return payload["data"]
        return payload

    def list_rules(self, node_id=None):
        """GET /rules。返回 {rule_id: rule}。"""
        path = "/rules"
        if node_id is not None:
            path += "?" + urllib.parse.urlencode({"node_id": int(node_id)})
        data = self._request("GET", path)
        index = {}
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict):
                continue
            try:
                index[int(item.get("id"))] = item
            except (TypeError, ValueError):
                continue
        return index

    def rule(self, rule_id):
        return self.list_rules().get(int(rule_id))

    def entry_whitelist(self, rule_id, node_id=None):
        """当前白名单，已去掉 /32。空字符串表示空。

        每次现读，不做缓存：白名单可能被人从控制台改，
        拿两分钟前的值做幂等判断就会漏掉一次必要的写入。频率由 Updater 的
        5 秒确认缓存兜住。
        """
        item = self.list_rules(node_id=node_id).get(int(rule_id))
        if not item:
            return None
        return normalize_whitelist_value(item.get("entry_whitelist"))

    def set_entry_whitelist(self, rule_id, ip):
        data = self._request("PUT", "/rules/%s/entry-whitelist" % int(rule_id), {"entry_whitelist": ip})
        merged = {"id": int(rule_id), "entry_whitelist": ip}
        if isinstance(data, dict):
            merged.update(data)
        if merged.get("entry_whitelist"):
            merged["entry_whitelist"] = normalize_whitelist_value(merged["entry_whitelist"])
        return merged


def describe_api_error(payload, code, raw):
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, str) and err:
            return err
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
        if isinstance(payload.get("message"), str) and payload["message"]:
            return payload["message"]
    return "HTTP %s: %s" % (code or "?", str(raw or "").strip()[:200].replace("\n", " "))


# --------------------------------------------------------------------------
# nftables
# --------------------------------------------------------------------------


class NftManager(object):
    """只做一件事：在敲门端口上留日志然后丢包。

    不放行任何东西，不管 SSH，不保护源站 —— 那些属于系统原有的防火墙。
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.options = cfg["nft"]
        self.table = self.options["table"]
        self.binary = self._resolve_binary()
        # 敲门端口由接口提供，sync_rules() 填进来。空集合也是合法状态。
        self.ports = []

    def _resolve_binary(self):
        override = self.options.get("binary") or ""
        if override:
            return override
        for path in ("/usr/sbin/nft", "/sbin/nft", "/usr/bin/nft"):
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
        return shutil.which("nft") or "nft"

    def missing_binary(self):
        return not (os.path.isfile(self.binary) and os.access(self.binary, os.X_OK))

    def describe(self):
        sets = [("knock_ports", "type inet_service; flags interval;", [str(p) for p in self.ports])]
        rules = [
            "ct state established,related accept",
            'iifname "lo" accept',
        ]
        # 敲门端口永远不接受连接，只记日志然后丢。
        for proto in ("tcp", "udp"):
            # TCP 只看新建连接，避免重传把日志刷满。UDP 没有状态，直接记。
            guard = " ct state new" if proto == "tcp" else ""
            rules.append(
                "%s dport @knock_ports%s limit rate %s/second burst %s packets "
                'log prefix "%s" level info'
                % (proto, guard, self.options["log_rate"], self.options["log_burst"], self.cfg["log_prefix"])
            )
            rules.append("%s dport @knock_ports drop" % proto)
        return sets, rules

    def render(self):
        """给 nft -f 的脚本，一次事务里重建整张表。"""
        table = self.table
        sets, rules = self.describe()
        lines = ["add table inet %s" % table]
        for name, definition, elements in sets:
            lines.append("add set inet %s %s { %s }" % (table, name, definition))
            if elements:
                lines.append("add element inet %s %s { %s }" % (table, name, ", ".join(elements)))
        lines.append("add chain inet %s input { type filter hook input priority -10; policy accept; }" % table)
        for statement in rules:
            lines.append("add rule inet %s input %s" % (table, statement))
        return "\n".join(lines) + "\n"

    def render_persist(self):
        """nftables.service 能直接读的完整表定义。"""
        table = self.table
        sets, rules = self.describe()
        lines = ["table inet %s {" % table]
        for name, definition, elements in sets:
            if elements:
                lines.append("    set %s { %s elements = { %s } }" % (name, definition, ", ".join(elements)))
            else:
                lines.append("    set %s { %s }" % (name, definition))
        lines.append("    chain input {")
        lines.append("        type filter hook input priority -10; policy accept;")
        for statement in rules:
            lines.append("        " + statement)
        lines.append("    }")
        lines.append("}")
        return "\n".join(lines) + "\n"

    def run(self, script, check=True):
        directory = tempfile.mkdtemp(prefix="akcdn-auto-")
        path = os.path.join(directory, "rules.nft")
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(script if script.endswith("\n") else script + "\n")
            result = subprocess.run(
                [self.binary, "-f", path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=30,
            )
        except FileNotFoundError:
            raise NftError("找不到 nft 命令: %s" % self.binary)
        except subprocess.TimeoutExpired:
            raise NftError("nft 执行超时")
        finally:
            try:
                os.unlink(path)
                os.rmdir(directory)
            except OSError:
                pass
        detail = ((result.stderr or "") + (result.stdout or "")).strip()
        if check and result.returncode != 0:
            raise NftError(detail or ("nft 退出码 %s" % result.returncode))
        return result.returncode, detail

    def _table_exists(self):
        try:
            result = subprocess.run(
                [self.binary, "list", "table", "inet", self.table],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    def apply(self):
        if self.missing_binary():
            raise NftError("找不到 nft 命令 (%s)。apt install nftables —— 没有它就没有敲门日志" % self.binary)
        script = self.render()
        if self._table_exists():
            script = "delete table inet %s\n" % self.table + script
        self.run(script)
        path = self.options.get("render_path") or ""
        if path:
            try:
                atomic_write(path, self.render_persist(), 0o644)
            except OSError as exc:
                LOG.warning("写 %s 失败: %s", path, exc)
        LOG.info(
            "nftables 已加载 table inet %s：敲门端口 %s",
            self.table,
            ",".join(str(p) for p in self.ports) or "(暂无，等接口同步)",
        )


# --------------------------------------------------------------------------
# 日志源
# --------------------------------------------------------------------------


def parse_log_line(line, prefix):
    if prefix not in line:
        return None
    source = SRC_RE.search(line)
    dport = DPT_RE.search(line)
    if not source or not dport:
        return None
    return source.group(1), int(dport.group(1))


def iter_kmsg(prefix, stop_event):
    """读 /dev/kmsg。非阻塞 + select 轮询，stop_event 能及时生效。"""
    import select

    fd = os.open("/dev/kmsg", os.O_RDONLY | os.O_NONBLOCK)
    try:
        try:
            os.lseek(fd, 0, os.SEEK_END)
        except OSError:
            pass
        buffer = ""
        while not stop_event.is_set():
            try:
                ready, _, _ = select.select([fd], [], [], 0.5)
            except (OSError, ValueError):
                if stop_event.is_set():
                    break
                raise
            if not ready:
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                if exc.errno == errno.EPIPE:
                    # ring buffer 覆盖时会报 EPIPE，重新定位就行
                    try:
                        os.lseek(fd, 0, os.SEEK_END)
                    except OSError:
                        pass
                    continue
                raise
            if not chunk:
                continue
            buffer += chunk.decode("utf-8", "replace")
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                item = parse_log_line(line, prefix)
                if item:
                    yield item
            if len(buffer) > 65536:
                buffer = buffer[-8192:]
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def iter_pipe(command, prefix, stop_event):
    while not stop_event.is_set():
        try:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                universal_newlines=True,
                bufsize=1,
            )
        except FileNotFoundError:
            raise RuntimeError("找不到命令: %s" % command[0])
        try:
            for line in process.stdout:
                if stop_event.is_set():
                    break
                item = parse_log_line(line, prefix)
                if item:
                    yield item
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
        if not stop_event.is_set():
            LOG.warning("日志源退出了，2 秒后重连: %s", " ".join(command))
            time.sleep(2)


def iter_sniff(ports, stop_event):
    """不靠内核日志，直接收 IPv4 包读目的端口。容器里也能用。

    ports 是可调用对象：端口集由接口同步，随时会变，这里不能拿固定快照。
    """
    proto = socket.htons(0x0800)
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, proto)
    sock.settimeout(1.0)
    try:
        while not stop_event.is_set():
            try:
                packet, _addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                if stop_event.is_set():
                    break
                raise
            if len(packet) < 20 or (packet[0] >> 4) != 4:
                continue
            header_len = (packet[0] & 0x0F) * 4
            if len(packet) < header_len + 4 or packet[9] not in (6, 17):
                continue
            source = "%s.%s.%s.%s" % (packet[12], packet[13], packet[14], packet[15])
            dport = struct.unpack("!H", packet[header_len + 2 : header_len + 4])[0]
            if dport in ports():
                yield source, dport
    finally:
        sock.close()


def choose_source():
    override = os.environ.get("AKCDN_AUTO_SOURCE", "").strip().lower()
    if override in ("kmsg", "journal", "sniff"):
        return override
    try:
        os.close(os.open("/dev/kmsg", os.O_RDONLY | os.O_NONBLOCK))
        return "kmsg"
    except OSError:
        pass
    if shutil.which("journalctl"):
        return "journal"
    return "sniff"


def iter_knocks(cfg, stop_event, port_source):
    source = choose_source()
    prefix = cfg["log_prefix"]
    LOG.info("敲门来源: %s", source)
    if source == "kmsg":
        for item in iter_kmsg(prefix, stop_event):
            yield item
        return
    if source == "journal":
        for item in iter_pipe(
            ["journalctl", "-k", "-f", "-n", "0", "-o", "cat", "--no-pager"], prefix, stop_event
        ):
            yield item
        return
    for item in iter_sniff(port_source, stop_event):
        yield item


# --------------------------------------------------------------------------
# 更新器
# --------------------------------------------------------------------------


class Updater(threading.Thread):
    """把敲门事件汇总成「每条规则最后一个 IP」，串行调接口。"""

    def __init__(self, app):
        threading.Thread.__init__(self, name="akcdn-updater")
        self.daemon = True
        self.app = app
        self.pending = {}
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.stop_event = threading.Event()
        # (rule_id, ip) -> 确认时刻。5 秒内同一个 IP 再敲直接跳过，
        # 不读接口也不发 PUT。代理客户端回落失败会连续重试，挡的就是那一波。
        self.confirmed = {}
        self.confirm_ttl = 5

    def enqueue(self, rule, ip, port):
        with self.cond:
            self.pending[rule["rule_id"]] = (ip, port)
            self.cond.notify()

    def stop(self):
        self.stop_event.set()
        with self.cond:
            self.cond.notify_all()

    def run(self):
        while not self.stop_event.is_set():
            with self.cond:
                while not self.pending and not self.stop_event.is_set():
                    self.cond.wait(timeout=1.0)
                if self.stop_event.is_set():
                    return
                batch, self.pending = self.pending, {}
            for rule_id, (ip, port) in batch.items():
                rule = self.app.rule_by_id(rule_id)
                if not rule:
                    continue
                try:
                    self.handle(rule, ip, port)
                except Exception:  # 一条失败不影响下一条
                    LOG.exception("处理规则 %s 失败", rule_id)

    def handle(self, rule, ip, port):
        app = self.app
        rule_id = rule["rule_id"]
        if not is_public_ipv4(ip):
            LOG.info("不是公网 IPv4，忽略: %s", ip)
            return

        key = (rule_id, ip)
        stamp = self.confirmed.get(key)
        if stamp is not None:
            if now() - stamp < self.confirm_ttl:
                return
            del self.confirmed[key]
        if len(self.confirmed) > 4096:
            cutoff = now() - self.confirm_ttl
            self.confirmed = {k: v for k, v in self.confirmed.items() if v >= cutoff}

        current = None
        try:
            current = app.api.entry_whitelist(rule_id, node_id=app.cfg["node_id"])
        except ApiError as exc:
            LOG.warning("读规则 %s 当前白名单失败: %s", rule_id, exc)
        if current == ip:
            entry = app.state.rule_entry(rule_id)
            age = (now() - entry["at"]) if entry and entry["ip"] == ip else None
            LOG.info(
                "规则 %s 白名单已经是 %s，跳过%s",
                rule_id,
                ip,
                "" if age is None else "（%s 前写的）" % human_duration(age),
            )
            app.state.set_rule(rule_id, ip, port)
            self.confirmed[key] = now()
            return

        last_error = None
        for attempt in range(1, 4):
            try:
                result = app.api.set_entry_whitelist(rule_id, ip)
            except ApiError as exc:
                last_error = exc
                if exc.status == 429:
                    LOG.warning("接口限速，等 60 秒再试")
                    time.sleep(60)
                    continue
                if exc.status and 400 <= exc.status < 500:
                    LOG.error("规则 %s 更新被拒绝: %s", rule_id, exc)
                    return
                LOG.warning("规则 %s 第 %s 次更新失败: %s", rule_id, attempt, exc)
                time.sleep(2 * attempt)
                continue
            previous = normalize_whitelist_value((result or {}).get("previous"))
            app.state.set_rule(rule_id, ip, port)
            self.confirmed[key] = now()
            LOG.info(
                "规则 %s(%s) 白名单 %s → %s",
                rule_id,
                rule["name"],
                previous or current or "(空)",
                ip,
            )
            return
        if last_error is not None:
            LOG.error("规则 %s 更新最终失败: %s", rule_id, last_error)


# --------------------------------------------------------------------------
# 主进程
# --------------------------------------------------------------------------


class App(object):
    def __init__(self, cfg):
        self.cfg = cfg
        self.stop_event = threading.Event()
        self.state = State(cfg["state_path"])
        self.api = AkileApi(cfg)
        self.nft = NftManager(cfg)
        self.updater = Updater(self)
        self.last_knock = {}
        self.lock = threading.Lock()
        self.counters = {"knocks": 0, "ignored": 0}
        # {port: {rule_id, name, listen_port, node_id, node_name}}，完全由接口同步
        self.port_index = {}
        self.synced_at = 0.0
        self.sync_error = ""
        self.watcher = None

    def rule_by_id(self, rule_id):
        for rule in self.port_index.values():
            if rule["rule_id"] == int(rule_id):
                return rule
        return None

    def knock_ports(self):
        return set(self.port_index)

    def sync_rules(self, force=False):
        """从接口拉 node_id 下的规则，重建端口索引。

        返回 True 表示端口集合变了，调用方需要重建 nftables。
        """
        interval = self.cfg["rules_refresh_seconds"]
        with self.lock:
            if not force and (now() - self.synced_at) < interval and self.port_index:
                return False
        try:
            live = self.api.list_rules(node_id=self.cfg["node_id"])
        except ApiError as exc:
            self.sync_error = str(exc)
            # 已经有一份能用的索引就别清空 —— 接口抖一下不该让敲门全停
            if self.port_index:
                LOG.warning("同步规则失败，继续用上次的 %s 个端口: %s", len(self.port_index), exc)
            else:
                LOG.error("同步规则失败，还没有任何端口可用: %s", exc)
            return False

        index = {}
        skipped = []
        for rule_id, item in live.items():
            port = item.get("listen_port")
            if port is None:
                skipped.append((rule_id, "没有 listen_port"))
                continue
            if not item.get("enabled", True):
                skipped.append((rule_id, "规则已停用"))
                continue
            port = int(port)
            previous = index.get(port)
            if previous is not None:
                # 同一个端口挂两条规则：数据有问题，宁可跳过也不猜
                skipped.append((rule_id, "端口 %s 已被规则 %s 占用" % (port, previous["rule_id"])))
                continue
            index[port] = {
                "rule_id": rule_id,
                "name": str(item.get("name") or ("rule-%s" % rule_id)),
                "listen_port": port,
                "node_id": item.get("node_id"),
                "node_name": str(item.get("node_name") or ""),
            }

        for rule_id, reason in skipped:
            LOG.warning("跳过规则 %s：%s", rule_id, reason)

        with self.lock:
            changed = set(index) != set(self.port_index)
            self.port_index = index
            self.synced_at = now()
            self.sync_error = ""

        if not index:
            LOG.warning(
                "node_id=%s 下没有可用的转发规则（接口里共 %s 条）。敲什么都不会有反应。",
                self.cfg["node_id"],
                len(live),
            )
        elif changed:
            LOG.info(
                "规则已同步：%s 个端口 %s",
                len(index),
                ", ".join("%s→%s(%s)" % (p, r["rule_id"], r["name"]) for p, r in sorted(index.items())),
            )
        else:
            LOG.debug("规则已同步：%s 个端口，无变化", len(index))
        # nftables 的端口集永远跟着索引走，包括清空的情况
        self.nft.ports = sorted(index)
        return changed

    def accept_knock(self, ip, port):
        if not is_public_ipv4(ip):
            self.counters["ignored"] += 1
            return
        rule = self.port_index.get(int(port))
        if not rule:
            return
        key = (ip, port)
        with self.lock:
            previous = self.last_knock.get(key, 0)
            if KNOCK_COOLDOWN and previous and (now() - previous) < KNOCK_COOLDOWN:
                self.counters["ignored"] += 1
                return
            self.last_knock[key] = now()
            if len(self.last_knock) > 10000:
                cutoff = now() - 3600
                self.last_knock = {k: v for k, v in self.last_knock.items() if v > cutoff}
            self.counters["knocks"] += 1
        LOG.info("收到敲门 %s:%s → 规则 %s(%s)", ip, port, rule["rule_id"], rule["name"])
        self.updater.enqueue(rule, ip, port)

    def start(self):
        require_token(self.cfg)
        self.preflight()
        self.updater.start()
        self.sync_rules(force=True)
        self.nft.apply()
        if self.port_index and self.cfg["rules_refresh_seconds"] > 0:
            self.watcher = threading.Thread(target=self.watch_rules, name="akcdn-watch-rules")
            self.watcher.daemon = True
            self.watcher.start()
        LOG.info("akcdn-auto %s 已启动：node_id=%s", VERSION, self.cfg["node_id"])

    def watch_rules(self):
        """定期重读接口。控制台加了规则、换了端口，nftables 跟着变。"""
        while not self.stop_event.wait(self.cfg["rules_refresh_seconds"]):
            try:
                if self.sync_rules(force=True):
                    self.nft.apply()
            except (NftError, ConfigError) as exc:
                LOG.error("规则变了但重建 nftables 失败: %s", exc)

    def preflight(self):
        """启动前确认接口能读、token 能用、node_id 下真有规则。

        node_id 写错的话服务跑起来也永远更新不到任何白名单 ——
        那种状态比直接起不来糟糕得多。
        """
        try:
            live = self.api.list_rules(node_id=self.cfg["node_id"])
        except ApiError as exc:
            raise ConfigError("读规则列表失败，先跑 akcdn-auto verify 排查: %s" % exc)
        if not live:
            raise ConfigError(
                "node_id=%s 下没有任何转发规则。确认这个 id 对不对：akcdn-auto nodes"
                % self.cfg["node_id"]
            )
        for rule_id, item in sorted(live.items()):
            LOG.info(
                "规则 %s(%s) 监听端口 %s 当前白名单 %s%s",
                rule_id,
                item.get("name") or "?",
                item.get("listen_port") or "?",
                normalize_whitelist_value(item.get("entry_whitelist")) or "(空)",
                "" if item.get("enabled", True) else " [已停用]",
            )

    def reload(self):
        """SIGHUP：规则和端口重新同步一遍，nftables 重建。"""
        LOG.info("收到 SIGHUP，重新同步规则")
        try:
            self.sync_rules(force=True)
            self.nft.ports = sorted(self.port_index)
            self.nft.apply()
        except (NftError, ConfigError) as exc:
            LOG.error("重新加载失败，保持原样: %s", exc)

    def run(self):
        self.start()
        try:
            for ip, port in iter_knocks(self.cfg, self.stop_event, self.knock_ports):
                if self.stop_event.is_set():
                    break
                try:
                    self.accept_knock(ip, port)
                except Exception:  # 单个包处理失败不该拖垮进程
                    LOG.exception("处理敲门失败")
        except RuntimeError as exc:
            LOG.error("%s", exc)
            raise
        finally:
            self.stop_event.set()
            self.updater.stop()
            self.updater.join(timeout=5)
            self.state.save()


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------


def run_self_test():
    cfg = load_config(token="ak_test", node_id=7)
    assert cfg["token"] == "ak_test" and cfg["node_id"] == 7
    assert cfg["api_base"] == API_BASE
    assert cfg["nft"]["table"] == NFT_TABLE
    assert cfg["nft"]["render_path"] == NFT_RENDER_PATH
    assert load_config(token="ak_test")["node_id"] in (DEFAULT_NODE_ID, int(os.environ.get("AKCDN_AUTO_NODE_ID") or 0))

    # -- 命令行：--token 写在子命令前后都得认 --
    # 子解析器如果给这些 dest 写了默认值，会把前面的值覆盖成 None。
    for argv in (["--token", "ak_cli", "--node-id", "9", "status"], ["status", "--token", "ak_cli", "--node-id", "9"]):
        parsed = build_parser().parse_args(argv)
        assert parsed.token == "ak_cli", "%s 丢了 token" % argv
        assert parsed.node_id == 9, "%s 丢了 node_id" % argv
    parsed = build_parser().parse_args(["status"])
    assert parsed.token is None and parsed.node_id is None

    # -- nftables：端口来自运行时同步 --
    nft = NftManager(cfg)
    assert nft.ports == []
    empty_script = nft.render()
    assert "add set inet akcdn_auto knock_ports { type inet_service; flags interval; }" in empty_script
    assert "add element inet akcdn_auto knock_ports" not in empty_script

    nft.ports = [20001, 20002, 20003]
    script = nft.render()
    assert "add element inet akcdn_auto knock_ports { 20001, 20002, 20003 }" in script
    assert (
        'add rule inet akcdn_auto input tcp dport @knock_ports ct state new limit rate 20/second '
        'burst 40 packets log prefix "akcdn_auto " level info'
    ) in script
    assert "add rule inet akcdn_auto input tcp dport @knock_ports drop" in script
    assert "add rule inet akcdn_auto input udp dport @knock_ports drop" in script
    assert "policy accept" in script
    assert script.index("log prefix") < script.index("tcp dport @knock_ports drop")
    assert script.count("add set inet akcdn_auto") == 1

    persist = nft.render_persist()
    assert persist.startswith("table inet akcdn_auto {")
    assert "elements = { 20001, 20002, 20003 }" in persist
    assert persist.count("{") == persist.count("}")

    # -- 规则同步：端口索引完全由接口决定 --
    class FakeApi(object):
        def __init__(self, live):
            self.live = live
            self.fail = False

        def list_rules(self, node_id=None):
            if self.fail:
                raise ApiError("接口挂了", status=503)
            return {rid: item for rid, item in self.live.items() if node_id is None or item.get("node_id") == node_id}

    live = {
        101: {"id": 101, "name": "alpha", "node_id": 5, "listen_port": 20001, "entry_whitelist": "198.51.100.10/32", "enabled": True},
        102: {"id": 102, "name": "beta", "node_id": 5, "listen_port": 20002, "entry_whitelist": "", "enabled": True},
        103: {"id": 103, "name": "gamma", "node_id": 6, "listen_port": 20003, "entry_whitelist": "", "enabled": True},
    }
    app = App(load_config(token="ak_test", node_id=5))
    app.api = FakeApi(live)
    app.state = State(os.path.join(tempfile.mkdtemp(prefix="akcdn-selftest-"), "state.json"))
    app.nft = NftManager(cfg)

    assert app.sync_rules(force=True) is True
    assert sorted(app.port_index) == [20001, 20002]
    assert app.nft.ports == [20001, 20002]
    assert app.rule_by_id(101)["name"] == "alpha"
    assert app.rule_by_id(103) is None, "别的节点的规则不该进来"
    assert app.sync_rules(force=True) is False, "端口没变就不该算作变化"

    # 停用的规则跳过
    live[102]["enabled"] = False
    app.sync_rules(force=True)
    assert sorted(app.port_index) == [20001]

    # 撞端口：报错跳过，不猜
    live[102]["enabled"] = True
    live[102]["listen_port"] = 20001
    app.sync_rules(force=True)
    assert sorted(app.port_index) == [20001], "撞端口时只留一条"
    live[102]["listen_port"] = 20002

    # 接口失败：已有索引不能被清空
    before = dict(app.port_index)
    app.api.fail = True
    assert app.sync_rules(force=True) is False
    assert app.port_index == before, "接口失败时不该丢掉已有端口"
    assert "接口挂了" in app.sync_error
    app.api.fail = False

    # 规则全没了 → 端口清空，nftables 跟着清
    app.api = FakeApi({})
    app.sync_rules(force=True)
    assert app.knock_ports() == set() and app.nft.ports == []

    # -- 日志解析 --
    line = (
        "Dec 01 10:00:00 vps kernel: akcdn_auto knock IN=eth0 OUT= MAC=aa:bb "
        "SRC=1.2.3.4 DST=5.6.7.8 LEN=60 PROTO=TCP SPT=5000 DPT=20001 SYN URGP=0"
    )
    assert parse_log_line(line, "akcdn_auto ") == ("1.2.3.4", 20001)
    assert parse_log_line(line, "other ") is None
    assert parse_log_line("SRC=1.2.3.4 DPT=20001", "akcdn_auto ") is None
    kmsg = "6,991,1700000000,-;akcdn_auto knock IN=eth0 SRC=9.9.9.9 PROTO=UDP DPT=20002"
    assert parse_log_line(kmsg, "akcdn_auto ") == ("9.9.9.9", 20002)

    # -- 公网判断 --
    for bad_ip in ("10.1.1.1", "192.168.1.1", "127.0.0.1", "100.64.1.1", "169.254.1.1", "203.0.113.9"):
        assert not is_public_ipv4(bad_ip), bad_ip
    for good_ip in ("8.8.8.8", "1.2.3.4", "203.0.114.9"):
        assert is_public_ipv4(good_ip), good_ip

    # -- 状态往返 --
    state_path = os.path.join(tempfile.mkdtemp(prefix="akcdn-state-"), "state.json")
    State(state_path).set_rule(101, "1.2.3.4", 20001)
    assert State(state_path).rule_entry(101)["ip"] == "1.2.3.4"

    # -- 接口解析 --
    assert describe_api_error({"error": "密钥无效"}, 401, "") == "密钥无效"
    assert describe_api_error({"message": "规则不存在"}, 404, "") == "规则不存在"
    assert mask_token("ak_1234567890").startswith("ak_123")
    assert human_duration(90000).startswith("1d")
    assert normalize_whitelist_value("203.0.113.10/32") == "203.0.113.10"
    assert normalize_whitelist_value(None) == ""

    # -- 5 秒确认缓存 --
    class FakeWhiteApi(object):
        def __init__(self, current=""):
            self.current = current
            self.reads = 0
            self.writes = 0

        def entry_whitelist(self, rule_id, node_id=None):
            self.reads += 1
            return self.current

        def set_entry_whitelist(self, rule_id, ip):
            self.writes += 1
            self.current = ip
            return {"id": rule_id, "entry_whitelist": ip + "/32", "previous": ""}

    rule = {"rule_id": 999, "name": "hk", "listen_port": 14142}
    workdir = tempfile.mkdtemp(prefix="akcdn-cache-")

    # 接口上已经是这个 IP → 一次写入都不该发生
    api_a = FakeWhiteApi(current="1.2.3.4")
    app_a = App(cfg)
    app_a.api = api_a
    app_a.state = State(os.path.join(workdir, "a.json"))
    up_a = Updater(app_a)
    up_a.handle(rule, "1.2.3.4", 14142)
    assert api_a.writes == 0, "已经是这个 IP 还写了"
    up_a.handle(rule, "1.2.3.4", 14142)
    assert api_a.reads == 1, "5 秒内的重复敲门又读了接口"

    # 不是这个 IP → 写一次，窗口内不再读也不再写
    api_b = FakeWhiteApi(current="")
    app_b = App(cfg)
    app_b.api = api_b
    app_b.state = State(os.path.join(workdir, "b.json"))
    up_b = Updater(app_b)
    up_b.handle(rule, "1.2.3.4", 14142)
    assert api_b.writes == 1, "该写一次却没写"
    for _ in range(5):
        up_b.handle(rule, "1.2.3.4", 14142)
    assert api_b.writes == 1 and api_b.reads == 1, "5 秒窗口内重复敲门被放过去了"

    # 窗口过期后必须重新确认
    up_b.confirmed[(999, "1.2.3.4")] = now() - 6
    up_b.handle(rule, "1.2.3.4", 14142)
    assert api_b.reads == 2, "过了 5 秒还没重新读接口"

    print("self-test ok")
    return 0


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------


def cmd_watch(cfg):
    require_token(cfg)
    app = App(cfg)

    def on_signal(signum, _frame):
        if signum == signal.SIGHUP:
            app.reload()
            return
        LOG.info("收到信号 %s，准备退出", signum)
        app.stop_event.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, on_signal)
    app.run()
    return 0


def cmd_status(cfg):
    require_token(cfg)
    state = State(cfg["state_path"])
    api = AkileApi(cfg)
    print("akcdn-auto %s" % VERSION)
    print("接口        %s" % cfg["api_base"])
    print("Token       %s" % mask_token(cfg["token"]))
    print("节点        node_id=%s" % cfg["node_id"])
    print("敲门来源    %s" % choose_source())
    print("nftables    table inet %s → %s" % (cfg["nft"]["table"], cfg["nft"]["render_path"]))
    print("")
    try:
        rules = api.list_rules(node_id=cfg["node_id"])
    except ApiError as exc:
        rules = {}
        print("读接口失败: %s" % exc)
    if not rules:
        print("node_id=%s 下没有规则" % cfg["node_id"])
        return 0
    for rule_id, item in sorted(rules.items()):
        entry = state.rule_entry(rule_id) or {}
        print(
            "规则 %-14s id=%-8s 敲门端口=%-6s 接口白名单=%s%s"
            % (
                item.get("name") or "-",
                rule_id,
                item.get("listen_port") or "-",
                normalize_whitelist_value(item.get("entry_whitelist")) or "(空)",
                "" if item.get("enabled", True) else " [已停用]",
            )
        )
        if entry:
            print("      本地记录 %s，%s 前更新" % (entry["ip"], human_duration(now() - entry["at"])))
    return 0


def cmd_rules(cfg, as_json):
    require_token(cfg)
    rules = AkileApi(cfg).list_rules(node_id=cfg["node_id"])
    if as_json:
        print(json.dumps(list(rules.values()), indent=2, ensure_ascii=False))
        return 0
    if not rules:
        print("接口里没有规则")
        return 0
    for rule_id, item in sorted(rules.items()):
        print(
            "id=%-8s %-20s 监听=%-6s 节点=%-14s 白名单=%s"
            % (
                rule_id,
                item.get("name") or "-",
                item.get("listen_port") or "-",
                item.get("node_name") or "-",
                normalize_whitelist_value(item.get("entry_whitelist")) or "(空)",
            )
        )
    return 0


def resolve_rule(cfg, needle):
    """把用户给的端口 / rule_id / 名字解析成接口里的一条规则。"""
    require_token(cfg)
    live = AkileApi(cfg).list_rules(node_id=cfg["node_id"])
    if not live:
        raise ConfigError("node_id=%s 下没有规则" % cfg["node_id"])

    text = str(needle).strip()
    if text.isdigit():
        wanted = int(text)
        by_port = [(rid, item) for rid, item in live.items() if int(item.get("listen_port") or 0) == wanted]
        if len(by_port) == 1:
            rid, item = by_port[0]
            return {"rule_id": rid, "name": item.get("name") or str(rid), "listen_port": wanted}
        if wanted in live:
            item = live[wanted]
            return {
                "rule_id": wanted,
                "name": item.get("name") or str(wanted),
                "listen_port": int(item.get("listen_port") or 0),
            }
        raise ConfigError("端口和 rule_id 里都没有 %s 这条规则" % needle)

    for rid, item in live.items():
        if str(item.get("name") or "") == text:
            return {"rule_id": rid, "name": text, "listen_port": int(item.get("listen_port") or 0)}
    for rid, item in live.items():
        if str(item.get("name") or "").lower() == text.lower():
            return {
                "rule_id": rid,
                "name": str(item.get("name")),
                "listen_port": int(item.get("listen_port") or 0),
            }

    names = ", ".join(
        "%s(端口 %s)" % (item.get("name") or rid, item.get("listen_port") or "?")
        for rid, item in sorted(live.items())
    )
    raise ConfigError("没有叫 %s 的规则。现有: %s" % (needle, names))


def cmd_set(cfg, needle, ip, touch):
    require_token(cfg)
    rule = resolve_rule(cfg, needle)
    target = parse_ipv4(ip, "白名单")
    result = AkileApi(cfg).set_entry_whitelist(rule["rule_id"], target)
    previous = normalize_whitelist_value((result or {}).get("previous"))
    print("规则 %s(%s) 白名单 %s → %s" % (rule["rule_id"], rule["name"], previous or "(空)", target))
    if touch:
        State(cfg["state_path"]).set_rule(rule["rule_id"], target, 0)
    return 0


def cmd_clear(cfg, needle, confirmed):
    require_token(cfg)
    rule = resolve_rule(cfg, needle)
    item = AkileApi(cfg).rule(rule["rule_id"]) or {}
    # 接口文档：节点开启白名单时不可清空
    if item.get("node_name"):
        print(
            "规则 %s(%s) 挂了节点 %s，接口不允许清空白名单。"
            % (rule["rule_id"], rule["name"], item["node_name"])
        )
        print("要换 IP 就直接 akcdn-auto set %s <新IP>。" % rule["rule_id"])
        return 1
    if not confirmed:
        print("清空白名单会让规则对所有人关闭。确认要清就加 --yes。")
        return 1
    try:
        AkileApi(cfg).set_entry_whitelist(rule["rule_id"], "")
    except ApiError as exc:
        print("接口拒绝清空: %s" % exc)
        return 1
    print("规则 %s(%s) 白名单已清空" % (rule["rule_id"], rule["name"]))
    return 0


def cmd_knock(host, ports, udp, count, interval, timeout):
    sent = 0
    for index in range(count):
        for port in ports:
            if udp:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.settimeout(timeout)
                try:
                    sock.sendto(b"akcdn-auto", (host, port))
                    print("UDP 敲门 %s:%s" % (host, port))
                    sent += 1
                except OSError as exc:
                    print("UDP 敲门 %s:%s 失败: %s" % (host, port, exc))
                finally:
                    sock.close()
            else:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(timeout)
                try:
                    code = sock.connect_ex((host, port))
                    print(
                        "TCP 敲门 %s:%s → %s"
                        % (host, port, "连上了（对面有服务）" if code == 0 else "已发出，无回应是正常的")
                    )
                    sent += 1
                except OSError as exc:
                    print("TCP 敲门 %s:%s 失败: %s" % (host, port, exc))
                finally:
                    sock.close()
        if index + 1 < count:
            time.sleep(interval)
    if sent:
        print("已发送 %s 次。服务器那边一两秒内更新白名单。" % sent)
    return 0 if sent else 1


def cmd_ports(cfg):
    """只打印该 node_id 下的敲门端口，空格分隔。给 run.sh 做冲突检查用。"""
    try:
        app = App(cfg)
        app.sync_rules(force=True)
    except (ConfigError, ApiError) as exc:
        LOG.debug("读端口失败: %s", exc)
        return 1
    if app.port_index:
        print(" ".join(str(p) for p in sorted(app.port_index)))
    return 0


def cmd_nodes(cfg):
    """按 node_id 分组列出账号下所有规则，帮用户挑该用哪个。"""
    require_token(cfg)
    try:
        live = AkileApi(cfg).list_rules()
    except ApiError as exc:
        print("读规则列表失败: %s" % exc)
        return 4
    if not live:
        print("账号下没有转发规则，先去控制台建一个。")
        return 1
    grouped = {}
    for rule_id, item in live.items():
        grouped.setdefault(item.get("node_id"), []).append((rule_id, item))
    for node_id in sorted(grouped, key=lambda x: (x is None, x)):
        rules = grouped[node_id]
        mark = "  ← 当前配置" if cfg["node_id"] == node_id else ""
        print(
            "node_id=%-6s %s  (%s 条规则)%s"
            % (node_id, rules[0][1].get("node_name") or "?", len(rules), mark)
        )
        for rule_id, item in sorted(rules):
            print(
                "    id=%-8s %-14s 敲门端口=%-6s 白名单=%s"
                % (
                    rule_id,
                    item.get("name") or "-",
                    item.get("listen_port") or "-",
                    normalize_whitelist_value(item.get("entry_whitelist")) or "(空)",
                )
            )
    return 0


def cmd_verify(cfg):
    """连真接口核对：token 能用吗、node_id 下规则齐不齐、端口会不会撞。"""
    problems = []
    print("akcdn-auto %s 自检" % VERSION)
    print("接口      %s" % cfg["api_base"])
    print("Token     %s" % mask_token(cfg["token"]))
    print("节点      node_id=%s" % cfg["node_id"])
    print("")
    try:
        require_token(cfg)
    except ConfigError as exc:
        print("Token     ✗ %s" % exc)
        return 2

    try:
        live = AkileApi(cfg).list_rules(node_id=cfg["node_id"])
    except ApiError as exc:
        print("读规则列表失败：%s" % exc)
        if exc.status in (401, 403):
            print("  → 密钥无效或被删了，去控制台「API 密钥」重新建一个")
        return 4

    print("node_id=%s 下读到 %s 条规则" % (cfg["node_id"], len(live)))
    if not live:
        print("")
        print("! 这个节点下没有任何规则。先跑 akcdn-auto nodes 看看你账号里有什么。")
        return 1

    live_ports = {}
    for rule_id, item in live.items():
        if item.get("listen_port") is not None:
            live_ports.setdefault(int(item["listen_port"]), []).append(rule_id)

    print("")
    for rule_id, item in sorted(live.items()):
        name = item.get("name") or str(rule_id)
        listen_port = item.get("listen_port")
        flags = []
        if listen_port is None:
            flags.append("没有 listen_port，不会敲门")
            problems.append("规则 %s 没有 listen_port" % rule_id)
        elif len(live_ports[int(listen_port)]) > 1:
            others = [r for r in live_ports[int(listen_port)] if r != rule_id]
            flags.append("端口 %s 也被规则 %s 用着" % (listen_port, others))
            problems.append("端口 %s 被多条规则共用" % listen_port)
        if not item.get("enabled", True):
            flags.append("已停用，不会敲门")
        print(
            "规则 %-12s id=%-8s 敲=%-6s 白名单=%-16s %s"
            % (
                name,
                rule_id,
                listen_port if listen_port is not None else "?",
                normalize_whitelist_value(item.get("entry_whitelist")) or "(空)",
                item.get("node_name") or "?",
            )
        )
        for flag in flags:
            print("       ! %s" % flag)

    print("")
    print("按敲门端口核对：")
    for port in sorted(live_ports):
        names = [str(live[r].get("name") or r) for r in live_ports[port]]
        print("  %-6s → %s" % (port, ", ".join(names)))

    print("")
    if problems:
        print("发现 %s 个问题：" % len(problems))
        for item in problems:
            print("  - %s" % item)
        return 1
    print("全部对上了。")
    return 0


def cmd_render(cfg):
    print(NftManager(cfg).render(), end="")
    return 0


def cmd_apply(cfg):
    NftManager(cfg).apply()
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="akcdn-auto",
        description="nftables 敲门 → 更新 Akile CDN 入口白名单",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""常用:
  akcdn-auto --token ak_xxx nodes       列账号下的 node_id，挑一个
  akcdn-auto --token ak_xxx verify      连接口核对 node_id 和规则
  akcdn-auto --token ak_xxx watch       前台跑守护进程（systemd 用这个）
  akcdn-auto --token ak_xxx status      看规则、白名单、当前端口
  akcdn-auto knock 1.2.3.4 20001        手动敲一次门

token 也可以用环境变量 AKCDN_AUTO_TOKEN，node_id 用 AKCDN_AUTO_NODE_ID。
""",
    )
    # default=SUPPRESS 很关键：子解析器不给这几个 dest 写默认值，
    # 否则写在子命令前面的 --token 会被子解析器的 None 覆盖掉。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--token", default=argparse.SUPPRESS, help="Akile API 密钥（也可用 AKCDN_AUTO_TOKEN）"
    )
    common.add_argument(
        "--node-id", type=int, default=argparse.SUPPRESS, help="跟踪哪个节点，默认 %s" % DEFAULT_NODE_ID
    )
    common.add_argument(
        "--verbose", "-v", action="store_true", default=argparse.SUPPRESS, help="打印调试日志"
    )
    parser.add_argument("--token", dest="token", help="Akile API 密钥（也可用 AKCDN_AUTO_TOKEN）")
    parser.add_argument(
        "--node-id", dest="node_id", type=int, help="跟踪哪个节点，默认 %s" % DEFAULT_NODE_ID
    )
    parser.add_argument("--verbose", "-v", dest="verbose", action="store_true", help="打印调试日志")
    parser.set_defaults(token=None, node_id=None, verbose=False)

    sub = parser.add_subparsers(dest="command")
    sub.add_parser("watch", parents=[common], help="守护进程（默认）")
    sub.add_parser("status", parents=[common], help="运行状态")
    sub.add_parser("nodes", parents=[common], help="列出账号下的 node_id 和各自的规则")
    sub.add_parser("ports", parents=[common], help="只打印该 node_id 下的敲门端口")
    rules = sub.add_parser("rules", parents=[common], help="列出接口里的转发规则")
    rules.add_argument("--json", action="store_true")
    setter = sub.add_parser("set", parents=[common], help="手动改某条规则的白名单")
    setter.add_argument("rule", help="规则端口、id 或名字")
    setter.add_argument("ip", help="IPv4")
    setter.add_argument("--no-touch", action="store_true", help="不更新本地状态文件")
    clearer = sub.add_parser("clear", parents=[common], help="清空某条规则的白名单（节点开启时会被拒绝）")
    clearer.add_argument("rule")
    clearer.add_argument("--yes", action="store_true")
    knock = sub.add_parser("knock", parents=[common], help="从本机敲门")
    knock.add_argument("target", help="host 或 host:port")
    knock.add_argument("ports", nargs="*", type=int, help="端口，可写多个")
    knock.add_argument("--udp", action="store_true")
    knock.add_argument("--count", type=int, default=1)
    knock.add_argument("--interval", type=float, default=2.0)
    knock.add_argument("--timeout", type=float, default=3.0)
    sub.add_parser("render", parents=[common], help="打印 nftables 规则")
    sub.add_parser("apply", parents=[common], help="加载 nftables 规则后退出")
    sub.add_parser("verify", parents=[common], help="连真接口核对 token 和 node_id")
    return parser


def main(argv):
    if len(argv) > 1 and argv[1] in ("--self-test", "selftest"):
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
        return run_self_test()
    if len(argv) > 1 and argv[1] in ("--version", "-V"):
        print("akcdn-auto %s" % VERSION)
        return 0

    parser = build_parser()
    args = parser.parse_args(argv[1:])
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    try:
        cfg = load_config(token=args.token, node_id=args.node_id)
        command = args.command or "watch"
        if command == "watch":
            return cmd_watch(cfg)
        if command == "status":
            return cmd_status(cfg)
        if command == "nodes":
            return cmd_nodes(cfg)
        if command == "ports":
            return cmd_ports(cfg)
        if command == "rules":
            return cmd_rules(cfg, args.json)
        if command == "set":
            return cmd_set(cfg, args.rule, args.ip, not args.no_touch)
        if command == "clear":
            return cmd_clear(cfg, args.rule, args.yes)
        if command == "knock":
            if ":" in args.target and not args.ports:
                host, port = args.target.rsplit(":", 1)
                if not port.isdigit():
                    raise ConfigError("端口要写数字: %s" % args.target)
                return cmd_knock(host, [int(port)], args.udp, args.count, args.interval, args.timeout)
            if not args.ports:
                raise ConfigError("要给端口，例如：akcdn-auto knock %s 20001" % args.target)
            return cmd_knock(args.target, args.ports, args.udp, args.count, args.interval, args.timeout)
        if command == "render":
            return cmd_render(cfg)
        if command == "apply":
            return cmd_apply(cfg)
        if command == "verify":
            return cmd_verify(cfg)
        parser.print_help()
        return 2
    except ConfigError as exc:
        LOG.error("%s", exc)
        return 2
    except NftError as exc:
        LOG.error("%s", exc)
        return 3
    except ApiError as exc:
        LOG.error("%s", exc)
        return 4
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv))
