#!/usr/bin/env python3

import os
import re
import sys
import time
import json
import base64
import random
import shutil
import socket
import logging
import tempfile
import threading
import subprocess
from pathlib import Path
from datetime import datetime
from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor, Future
from urllib.parse import urlparse, urlsplit, parse_qs, unquote
from typing import Dict, Any, List, Optional, Tuple

import requests
from seleniumbase import SB

# ====================== 配置 ======================
LOGIN_URL = "https://wispbyte.com/client"
DASHBOARD_URL = "https://wispbyte.com/client/dashboard"
CONSOLE_URL_TEMPLATE = "https://wispbyte.com/client/servers/{identifier}/console"
TURNSTILE_API_URL = "https://challenges.cloudflare.com/turnstile/v0/api.js"

MAX_LOGIN_ATTEMPTS = 3
POLL_TIMEOUT_SECONDS = 150
POLL_INTERVAL_FAST_SECONDS = 1.2
POLL_INTERVAL_SLOW_SECONDS = 2.5
RESTART_RECLICK_SECONDS = 6.5
RESTART_TRANSITION_GRACE_SECONDS = 16.0

# 按槽位确定性分配主流桌面分辨率（同一账号长期稳定，不同账号相互区分）
SLOT_RESOLUTIONS: List[Tuple[int, int]] = [
    (1920, 1080),
    (1680, 1050),
    (1600, 900),
    (1536, 864),
    (1440, 900),
    (1920, 1200),
    (1728, 1117),
    (1512, 982),
    (1470, 956),
    (1800, 1125),
]

WORKSPACE = os.environ.get("GITHUB_WORKSPACE", str(Path.cwd()))
OUTPUT_DIR = Path(WORKSPACE) / "output/screenshots"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("wispbyte_restart")

for _noisy in ("seleniumbase", "selenium", "urllib3", "undetected_chromedriver"):
    logging.getLogger(_noisy).setLevel(logging.ERROR)


@dataclass
class AccountTask:
    slot: int
    email: str
    password: str
    proxy_uris: List[str] = field(default_factory=list)


# ====================== 基础工具 ======================
def mask_email(email: str) -> str:
    if "@" not in email:
        return email[:1] + "***"
    local, domain = email.split("@", 1)
    masked_local = local[:1] + "***" if local else "***"
    if "." in domain:
        parts = domain.split(".")
        tld = parts[-1]
        masked_domain = f"{domain[0]}***.{tld}"
    else:
        masked_domain = domain[:1] + "***"
    return f"{masked_local}@{masked_domain}"


def mask_host(host: str) -> str:
    if not host:
        return "***"
    if len(host) <= 6:
        return host[:2] + "***"
    return host[:3] + "***" + host[-3:]


def mask_ip(ip: str) -> str:
    if not ip:
        return "unknown"
    if "." in ip:
        parts = ip.split(".")
        if len(parts) == 4:
            return f"{parts[0]}.{parts[1]}.*.*"
    if ":" in ip:
        parts = ip.split(":")
        return ":".join(parts[:2]) + ":****"
    return mask_host(ip)


def mask_server_id(identifier: str) -> str:
    if not identifier or len(identifier) <= 4:
        return "***"
    return identifier[:2] + "***" + identifier[-2:]


def log(msg: str, level: str = "INFO"):
    prefix = {"INFO": "[INFO]", "WARN": "[WARN]", "ERROR": "[ERROR]"}.get(level, "[INFO]")
    logger.info(f"{prefix} {msg}")


def get_slot_resolution(slot: int) -> Tuple[int, int]:
    idx = max(0, slot - 1) % len(SLOT_RESOLUTIONS)
    return SLOT_RESOLUTIONS[idx]


def _b64decode_str(data: str) -> str:
    s = data.strip().replace("\n", "").replace("\r", "")
    s += "=" * (-len(s) % 4)
    try:
        return base64.urlsafe_b64decode(s.encode("utf-8")).decode("utf-8")
    except Exception:
        return base64.b64decode(s.encode("utf-8")).decode("utf-8")


def _find_free_local_port(preferred: int = 10808) -> int:
    for port in (preferred, 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
                return int(s.getsockname()[1])
        except OSError:
            continue
    return 10808


def _parse_bool_param(val: Optional[str]) -> bool:
    if not val:
        return False
    return val.strip().lower() in ("1", "true", "yes", "on")


def _parse_int_prefix(val: Optional[str]) -> Optional[int]:
    if not val:
        return None
    m = re.search(r"\d+", str(val))
    if not m:
        return None
    num = int(m.group(0))
    return num if num > 0 else None


def is_ad_or_reward_url(url: str) -> bool:
    """判断当前 URL 的主路径是否为广告/奖励视频页面（忽略 ?return= 参数）"""
    if not url:
        return False
    path = urlparse(url).path.lower()
    return any(kw in path for kw in ("reward-video", "reward_video", "venatus-reward", "reward"))


def is_console_url(url: str, identifier: str) -> bool:
    """判断当前 URL 的主路径是否真正回到了控制台页面（忽略 ?return= 参数）"""
    if not url or not identifier:
        return False
    path = urlparse(url).path
    return f"/servers/{identifier}/console" in path


def _can_use_xvfb() -> bool:
    if sys.platform != "linux":
        return False
    if not shutil.which("Xvfb"):
        return False
    try:
        import tkinter  # noqa: F401
        return True
    except Exception:
        return False


def ensure_driver_connected(sb) -> bool:
    try:
        if hasattr(sb, "is_connected") and not sb.is_connected():
            sb.connect()
    except Exception:
        pass

    try:
        _ = sb.driver.current_url
        return True
    except Exception:
        for reconnect_fn in (
            getattr(sb, "reconnect", None),
            getattr(sb, "connect", None),
            getattr(sb.driver, "connect", None),
        ):
            if callable(reconnect_fn):
                try:
                    reconnect_fn()
                    _ = sb.driver.current_url
                    return True
                except Exception:
                    continue
        return False


def safe_get_current_url(sb) -> str:
    ensure_driver_connected(sb)
    try:
        return sb.get_current_url()
    except Exception:
        ensure_driver_connected(sb)
        try:
            return sb.driver.current_url
        except Exception:
            return ""


def safe_open(sb, url: str, reconnect_time: float = 1.2):
    try:
        sb.uc_open_with_reconnect(url, reconnect_time=reconnect_time)
    except Exception as e:
        log(f"uc_open_with_reconnect 异常 ({e})，尝试重连后常规打开...", "WARN")
        ensure_driver_connected(sb)
        try:
            sb.driver.get(url)
            time.sleep(min(reconnect_time, 1.0))
        except Exception as e2:
            log(f"常规打开 URL 异常: {e2}", "WARN")
    ensure_driver_connected(sb)


def get_current_ip(timeout: int = 4, proxy_http_url: Optional[str] = None) -> str:
    """获取当前出口公网 IP（支持走 sing-box 本地 HTTP 代理验证）"""
    proxies = {"http": proxy_http_url, "https": proxy_http_url} if proxy_http_url else None
    apis = (
        "https://api.ipify.org",
        "https://icanhazip.com",
        "https://ifconfig.me/ip",
    )
    for api in apis:
        try:
            resp = requests.get(api, proxies=proxies, timeout=timeout)
            if resp.status_code == 200 and resp.text.strip():
                return resp.text.strip()
        except Exception:
            continue
    return ""


def get_proxy_geo_info(proxy_http_url: str, timeout: int = 3) -> Dict[str, str]:
    """通过代理获取出口 IP 的 IANA 时区、国家代码与 IP（短超时防拖慢启动）"""
    proxies = {"http": proxy_http_url, "https": proxy_http_url}
    headers = {"User-Agent": "Mozilla/5.0"}

    try:
        resp = requests.get("https://ipwho.is/", proxies=proxies, headers=headers, timeout=timeout)
        if resp.status_code == 200:
            data = resp.json()
            if data.get("success", True):
                tz_obj = data.get("timezone")
                tz = tz_obj.get("id", "") if isinstance(tz_obj, dict) else str(tz_obj or "")
                cc = str(data.get("country_code") or "").upper()
                ip = str(data.get("ip") or "").strip()
                if tz and "/" in tz:
                    return {"timezone": tz, "country_code": cc, "ip": ip}
    except Exception:
        pass

    try:
        resp = requests.get("https://ipapi.co/json/", proxies=proxies, headers=headers, timeout=timeout)
        if resp.status_code == 200:
            data = resp.json()
            tz = str(data.get("timezone") or "")
            cc = str(data.get("country_code") or "").upper()
            ip = str(data.get("ip") or "").strip()
            if tz and "/" in tz:
                return {"timezone": tz, "country_code": cc, "ip": ip}
    except Exception:
        pass

    return {}


def check_turnstile_via_proxy(proxy_http_url: str, timeout: int = 7) -> bool:
    """验证代理节点能否正常拉取 Cloudflare Turnstile 脚本"""
    proxies = {"http": proxy_http_url, "https": proxy_http_url}
    try:
        resp = requests.get(
            TURNSTILE_API_URL,
            proxies=proxies,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/135.0.0.0 Safari/537.36"},
            timeout=timeout,
        )
        return resp.status_code == 200 and len(resp.text) > 100
    except Exception:
        return False


def send_tg_photo(token: str, chat_id: str, photo_path: str, caption: str):
    if not token or not chat_id:
        return
    if not photo_path or not os.path.exists(photo_path):
        send_tg_message(token, chat_id, caption)
        return
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    try:
        with open(photo_path, "rb") as f:
            resp = requests.post(
                url,
                data={"chat_id": chat_id, "caption": caption},
                files={"photo": f},
                timeout=20
            )
        resp.raise_for_status()
        log("Telegram 图片通知发送成功")
    except Exception as e:
        log(f"Telegram 图片通知异常: {e}", "ERROR")


def send_tg_message(token: str, chat_id: str, text: str):
    if not token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        resp = requests.post(
            url,
            data={"chat_id": chat_id, "text": text},
            timeout=15
        )
        resp.raise_for_status()
        log("Telegram 文本通知发送成功")
    except Exception as e:
        log(f"Telegram 文本通知异常: {e}", "ERROR")


def _spawn_tg_photo(token: str, chat_id: str, photo_path: str, caption: str) -> Optional[threading.Thread]:
    if not token or not chat_id:
        return None
    t = threading.Thread(
        target=send_tg_photo,
        args=(token, chat_id, photo_path, caption),
        daemon=False,
    )
    t.start()
    return t


def _sanitize_sensitive_env():
    """在账号加载进内存后清理敏感环境变量，防止浏览器/代理子进程继承凭据"""
    keys_to_drop = {
        "CURRENT_ACCOUNT",
        "CURRENT_PROXY",
        "PROXIES",
        "TG_BOT_TOKEN",
        "TG_CHAT_ID",
    }
    for k in list(os.environ.keys()):
        if k in keys_to_drop or k.startswith("WISPBYTE_") or k.startswith("PROXY_"):
            os.environ.pop(k, None)


# ====================== sing-box 多协议节点解析与管理 ======================
def _build_transport(net: str, path: str, host: str, service_name: str) -> Optional[Dict[str, Any]]:
    net = (net or "tcp").strip().lower()
    if net in ("", "tcp", "raw", "none"):
        return None

    if net == "ws":
        raw_path = path or "/"
        max_ed = None
        if "?ed=" in raw_path:
            base_path, ed_part = raw_path.split("?ed=", 1)
            raw_path = base_path or "/"
            max_ed = _parse_int_prefix(ed_part)
        t: Dict[str, Any] = {"type": "ws", "path": raw_path}
        if host:
            t["headers"] = {"Host": host.split(",")[0].strip()}
        if max_ed:
            t["max_early_data"] = max_ed
            t["early_data_header_name"] = "Sec-WebSocket-Protocol"
        return t

    if net == "grpc":
        svc = (service_name or path or "").strip().lstrip("/")
        return {"type": "grpc", "service_name": svc}

    if net in ("h2", "http"):
        t = {"type": "http", "path": path or "/"}
        if host:
            t["host"] = [h.strip() for h in host.split(",") if h.strip()]
        return t

    if net == "httpupgrade":
        t = {"type": "httpupgrade", "path": path or "/"}
        if host:
            t["host"] = host.split(",")[0].strip()
        return t

    return None


def parse_proxy_uri_to_outbound(uri: str, tag: str = "proxy") -> Dict[str, Any]:
    """
    将主流代理分享链接或 sing-box outbound JSON 转换为 sing-box 1.12~1.14+ 兼容 outbound 配置。
    支持: hy2/hysteria2, vless (含 Reality/Vision), vmess, trojan, ss, tuic, anytls, socks5, http/https, 原始 JSON。
    """
    raw = uri.strip()
    if not raw:
        raise ValueError("代理配置为空")

    if raw.startswith("{"):
        data = json.loads(raw)
        if isinstance(data, dict) and "outbounds" in data and isinstance(data["outbounds"], list):
            for ob in data["outbounds"]:
                if isinstance(ob, dict) and ob.get("type") not in ("direct", "block", "dns", "selector", "urltest"):
                    out = dict(ob)
                    out["tag"] = tag
                    return out
            raise ValueError("JSON 配置中未找到有效代理 outbound")
        if isinstance(data, dict) and data.get("type"):
            out = dict(data)
            out["tag"] = tag
            return out
        raise ValueError("无效的 sing-box JSON 代理对象")

    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    qs = parse_qs(parsed.query, keep_blank_values=True)

    def q(key: str, default: str = "") -> str:
        vals = qs.get(key)
        if not vals:
            for k, v in qs.items():
                if k.lower() == key.lower() and v:
                    return unquote(v[0]).strip()
            return default
        return unquote(vals[0]).strip()

    if scheme in ("hy2", "hysteria2"):
        server = parsed.hostname
        if not server:
            raise ValueError("Hysteria2 节点缺少服务器地址")
        port = parsed.port or 443
        if parsed.username is not None and parsed.password is not None:
            password = f"{unquote(parsed.username)}:{unquote(parsed.password)}"
        elif parsed.username is not None:
            password = unquote(parsed.username)
        else:
            password = q("auth")

        tls: Dict[str, Any] = {"enabled": True}
        sni = q("sni") or q("peer")
        if sni:
            tls["server_name"] = sni
        if _parse_bool_param(q("insecure") or q("allowInsecure") or q("skip-cert-verify")):
            tls["insecure"] = True
        alpn = q("alpn")
        if alpn:
            tls["alpn"] = [x.strip() for x in alpn.split(",") if x.strip()]

        outbound: Dict[str, Any] = {
            "type": "hysteria2",
            "tag": tag,
            "server": server,
            "server_port": port,
            "password": password,
            "tls": tls,
        }

        obfs_type = q("obfs").lower()
        if obfs_type and obfs_type != "none":
            outbound["obfs"] = {
                "type": obfs_type,
                "password": q("obfs-password") or q("obfs_password"),
            }

        up_mbps = _parse_int_prefix(q("upmbps") or q("up"))
        down_mbps = _parse_int_prefix(q("downmbps") or q("down"))
        if up_mbps:
            outbound["up_mbps"] = up_mbps
        if down_mbps:
            outbound["down_mbps"] = down_mbps
        return outbound

    if scheme == "vless":
        server = parsed.hostname
        if not server:
            raise ValueError("VLESS 节点缺少服务器地址")
        port = parsed.port or 443
        uuid = unquote(parsed.username or "")
        if not uuid:
            raise ValueError("VLESS 节点缺少 UUID")

        outbound = {
            "type": "vless",
            "tag": tag,
            "server": server,
            "server_port": port,
            "uuid": uuid,
            "packet_encoding": "xudp",
        }
        flow = q("flow")
        if flow and flow.lower() != "none":
            outbound["flow"] = flow

        security = (q("security") or "none").lower()
        if security in ("tls", "reality"):
            tls = {"enabled": True}
            raw_host = q("host")
            sni = q("sni") or q("servername") or q("peer") or (raw_host.split(",")[0].strip() if raw_host else "")
            if sni:
                tls["server_name"] = sni
            if _parse_bool_param(q("insecure") or q("allowInsecure")):
                tls["insecure"] = True
            alpn = q("alpn")
            if alpn:
                tls["alpn"] = [x.strip() for x in alpn.split(",") if x.strip()]
            fp = q("fp") or q("fingerprint")
            if security == "reality":
                pbk = q("pbk") or q("publicKey")
                if not pbk:
                    raise ValueError("VLESS Reality 节点缺少公钥 pbk/publicKey")
                tls["utls"] = {"enabled": True, "fingerprint": fp or "chrome"}
                tls["reality"] = {
                    "enabled": True,
                    "public_key": pbk,
                    "short_id": q("sid") or q("shortId"),
                }
            elif fp:
                tls["utls"] = {"enabled": True, "fingerprint": fp}
            outbound["tls"] = tls

        transport = _build_transport(
            q("type") or q("net") or "tcp",
            q("path") or "/",
            q("host"),
            q("serviceName") or q("service_name"),
        )
        if transport:
            outbound["transport"] = transport
        return outbound

    if scheme == "vmess":
        b64_part = raw[len("vmess://"):].split("#", 1)[0].strip()
        cfg = json.loads(_b64decode_str(b64_part))
        server = str(cfg.get("add", "")).strip()
        port = int(str(cfg.get("port") or "443").strip())
        uuid = str(cfg.get("id", "")).strip()
        if not server or not uuid:
            raise ValueError("VMess 节点缺少 add 或 id")

        outbound = {
            "type": "vmess",
            "tag": tag,
            "server": server,
            "server_port": port,
            "uuid": uuid,
            "security": str(cfg.get("scy") or "auto"),
            "alter_id": int(str(cfg.get("aid") or "0").strip()),
        }

        tls_flag = str(cfg.get("tls", "")).strip().lower()
        if tls_flag in ("tls", "1", "true"):
            tls = {"enabled": True}
            raw_host = str(cfg.get("host") or "").strip()
            sni = str(cfg.get("sni") or "").strip() or (raw_host.split(",")[0].strip() if raw_host else "")
            if sni:
                tls["server_name"] = sni
            if _parse_bool_param(str(cfg.get("allowInsecure") or cfg.get("skip-cert-verify") or "")):
                tls["insecure"] = True
            alpn = str(cfg.get("alpn") or "").strip()
            if alpn:
                tls["alpn"] = [x.strip() for x in alpn.split(",") if x.strip()]
            fp = str(cfg.get("fp") or "").strip()
            if fp:
                tls["utls"] = {"enabled": True, "fingerprint": fp}
            outbound["tls"] = tls

        vmess_path = str(cfg.get("path") or "/")
        transport = _build_transport(
            str(cfg.get("net") or "tcp"),
            vmess_path,
            str(cfg.get("host") or ""),
            vmess_path.lstrip("/"),
        )
        if transport:
            outbound["transport"] = transport
        return outbound

    if scheme == "trojan":
        server = parsed.hostname
        if not server:
            raise ValueError("Trojan 节点缺少服务器地址")
        port = parsed.port or 443
        password = unquote(parsed.username or "")
        outbound = {
            "type": "trojan",
            "tag": tag,
            "server": server,
            "server_port": port,
            "password": password,
        }

        security = (q("security") or "tls").lower()
        if security != "none":
            tls = {"enabled": True}
            raw_host = q("host")
            sni = q("sni") or q("peer") or (raw_host.split(",")[0].strip() if raw_host else "")
            if sni:
                tls["server_name"] = sni
            if _parse_bool_param(q("insecure") or q("allowInsecure")):
                tls["insecure"] = True
            alpn = q("alpn")
            if alpn:
                tls["alpn"] = [x.strip() for x in alpn.split(",") if x.strip()]
            fp = q("fp") or q("fingerprint")
            if security == "reality":
                pbk = q("pbk") or q("publicKey")
                if not pbk:
                    raise ValueError("Trojan Reality 节点缺少公钥 pbk/publicKey")
                tls["utls"] = {"enabled": True, "fingerprint": fp or "chrome"}
                tls["reality"] = {
                    "enabled": True,
                    "public_key": pbk,
                    "short_id": q("sid") or q("shortId"),
                }
            elif fp:
                tls["utls"] = {"enabled": True, "fingerprint": fp}
            outbound["tls"] = tls

        transport = _build_transport(
            q("type") or q("net") or "tcp",
            q("path") or "/",
            q("host"),
            q("serviceName") or q("service_name"),
        )
        if transport:
            outbound["transport"] = transport
        return outbound

    if scheme == "ss":
        body = raw[len("ss://"):].split("#", 1)[0]
        if "@" in body:
            userinfo_raw, hostport_raw = body.rsplit("@", 1)
            hostport_clean = hostport_raw.split("?", 1)[0].rstrip("/")
            hp = urlsplit(f"ss://{hostport_clean}")
            server = hp.hostname
            port = hp.port
            userinfo = unquote(userinfo_raw)
            if ":" not in userinfo:
                userinfo = _b64decode_str(userinfo)
            method, password = userinfo.split(":", 1)
        else:
            decoded = _b64decode_str(body.split("?", 1)[0].rstrip("/"))
            cred, hostport = decoded.rsplit("@", 1)
            method, password = cred.split(":", 1)
            hp = urlsplit(f"ss://{hostport.rstrip('/')}")
            server = hp.hostname
            port = hp.port

        if not server or not port or not method:
            raise ValueError("Shadowsocks 节点缺少服务器地址、端口或加密方式")
        return {
            "type": "shadowsocks",
            "tag": tag,
            "server": server,
            "server_port": int(port),
            "method": method,
            "password": password,
        }

    if scheme == "tuic":
        server = parsed.hostname
        if not server:
            raise ValueError("TUIC 节点缺少服务器地址")
        port = parsed.port or 443
        uuid = unquote(parsed.username or "")
        password = unquote(parsed.password or "")

        tls = {"enabled": True}
        sni = q("sni")
        if sni:
            tls["server_name"] = sni
        if _parse_bool_param(q("insecure") or q("allow_insecure") or q("allowInsecure")):
            tls["insecure"] = True
        alpn = q("alpn")
        tls["alpn"] = [x.strip() for x in alpn.split(",") if x.strip()] if alpn else ["h3"]

        return {
            "type": "tuic",
            "tag": tag,
            "server": server,
            "server_port": port,
            "uuid": uuid,
            "password": password,
            "congestion_control": q("congestion_control") or "bbr",
            "udp_relay_mode": q("udp_relay_mode") or "native",
            "tls": tls,
        }

    if scheme == "anytls":
        server = parsed.hostname
        if not server:
            raise ValueError("AnyTLS 节点缺少服务器地址")
        port = parsed.port or 443
        password = unquote(parsed.username or "")
        tls = {"enabled": True}
        sni = q("sni")
        if sni:
            tls["server_name"] = sni
        if _parse_bool_param(q("insecure") or q("allowInsecure")):
            tls["insecure"] = True
        fp = q("fp") or q("fingerprint")
        if fp:
            tls["utls"] = {"enabled": True, "fingerprint": fp}
        alpn = q("alpn")
        if alpn:
            tls["alpn"] = [x.strip() for x in alpn.split(",") if x.strip()]
        return {
            "type": "anytls",
            "tag": tag,
            "server": server,
            "server_port": port,
            "password": password,
            "tls": tls,
        }

    if scheme in ("socks5", "socks", "socks5h"):
        if not parsed.hostname or not parsed.port:
            raise ValueError("SOCKS5 代理缺少主机或端口")
        outbound = {
            "type": "socks",
            "tag": tag,
            "version": "5",
            "server": parsed.hostname,
            "server_port": int(parsed.port),
        }
        if parsed.username:
            outbound["username"] = unquote(parsed.username)
        if parsed.password:
            outbound["password"] = unquote(parsed.password)
        return outbound

    if scheme in ("http", "https"):
        if not parsed.hostname or not parsed.port:
            raise ValueError("HTTP(S) 代理缺少主机或端口")
        outbound = {
            "type": "http",
            "tag": tag,
            "server": parsed.hostname,
            "server_port": int(parsed.port),
        }
        if parsed.username:
            outbound["username"] = unquote(parsed.username)
        if parsed.password:
            outbound["password"] = unquote(parsed.password)
        if scheme == "https":
            outbound["tls"] = {"enabled": True}
        return outbound

    raise ValueError(f"不支持的代理协议: {scheme}")


class SingBoxManager:
    """单账号独立 sing-box 进程管理器（并行探测 + 同节点重试复用）"""

    def __init__(self, slot: int):
        self.slot = slot
        self.port: int = _find_free_local_port(10800 + slot)
        self.proc: Optional[subprocess.Popen] = None
        self.config_path: Optional[str] = None
        self.log_path: Optional[str] = None
        self._current_uri: str = ""
        self.protocol: str = ""
        self.exit_ip: str = ""
        self.timezone: str = ""
        self.country_code: str = ""

    @property
    def http_proxy_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def chrome_proxy_arg(self) -> str:
        return f"127.0.0.1:{self.port}"

    def is_alive_for(self, proxy_uri: str) -> bool:
        return (
            self.proc is not None
            and self.proc.poll() is None
            and self._current_uri == proxy_uri
            and bool(self.exit_ip)
        )

    def start(self, proxy_uri: str, avoid_ip: str = "", avoid_ip_future: Optional[Future] = None) -> bool:
        # 同一节点已存活且健康时直接复用，省去重试阶段重复建连与探测
        if self.is_alive_for(proxy_uri):
            log(f"♻️ 复用已就绪 sing-box 代理 [{self.protocol}] | 127.0.0.1:{self.port} | 出口 IP: {mask_ip(self.exit_ip)}")
            return True

        self.stop()
        self.port = _find_free_local_port(10800 + self.slot)

        sb_bin = shutil.which("sing-box") or str(Path.home() / ".local/bin/sing-box")
        if not os.path.isfile(sb_bin) or not os.access(sb_bin, os.X_OK):
            log("未检测到 sing-box 可执行文件，请检查安装步骤", "ERROR")
            return False

        try:
            outbound = parse_proxy_uri_to_outbound(proxy_uri, tag="proxy")
        except Exception as e:
            log(f"代理节点解析失败: {e}", "ERROR")
            return False

        self.protocol = str(outbound.get("type", "unknown"))
        masked_srv = mask_host(str(outbound.get("server", "")))
        srv_port = outbound.get("server_port", "")
        log(f"账号 {self.slot} 正在启动 sing-box 节点 [{self.protocol}] {masked_srv}:{srv_port} -> 127.0.0.1:{self.port}")

        config = {
            "log": {"level": "warn", "timestamp": True},
            "dns": {
                "servers": [{"type": "local", "tag": "local-dns"}],
                "final": "local-dns",
            },
            "inbounds": [
                {
                    "type": "mixed",
                    "tag": "mixed-in",
                    "listen": "127.0.0.1",
                    "listen_port": self.port,
                }
            ],
            "outbounds": [
                outbound,
                {"type": "direct", "tag": "direct"},
            ],
            "route": {
                "default_domain_resolver": "local-dns",
                "final": "proxy",
            },
        }

        fd, cfg_path = tempfile.mkstemp(prefix=f"sb_acc{self.slot}_", suffix=".json")
        os.chmod(cfg_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
        self.config_path = cfg_path

        chk = subprocess.run(
            [sb_bin, "check", "-c", self.config_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=False,
        )
        if chk.returncode != 0:
            err_msg = (chk.stderr or chk.stdout or "").strip()[:300]
            log(f"sing-box 配置校验失败: {err_msg}", "ERROR")
            self.stop()
            return False

        log_fd, log_path = tempfile.mkstemp(prefix=f"sb_log_acc{self.slot}_", suffix=".log")
        os.close(log_fd)
        self.log_path = log_path

        log_fp = open(self.log_path, "w", encoding="utf-8")
        try:
            self.proc = subprocess.Popen(
                [sb_bin, "run", "-c", self.config_path],
                stdin=subprocess.DEVNULL,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
            )
        finally:
            log_fp.close()

        # 50ms 细粒度等待本地端口就绪
        port_ready = False
        for _ in range(80):
            if self.proc.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.3):
                    port_ready = True
                    break
            except OSError:
                time.sleep(0.05)

        if not port_ready:
            self._dump_recent_log()
            log("sing-box 本地端口启动超时或进程异常退出", "ERROR")
            self.stop()
            return False

        # 并行执行三项代理探测：出口 IP + Turnstile 连通性 + 归属时区
        proxy_url = self.http_proxy_url
        with ThreadPoolExecutor(max_workers=3) as pool:
            ip_fut = pool.submit(get_current_ip, 5, proxy_url)
            ts_fut = pool.submit(check_turnstile_via_proxy, proxy_url, 7)
            geo_fut = pool.submit(get_proxy_geo_info, proxy_url, 3)

            exit_ip = ip_fut.result()
            ts_ok = ts_fut.result()
            try:
                # 若前两项已就绪，最多再给地理接口 1.2s，绝不拖慢启动
                geo = geo_fut.result(timeout=1.2)
            except Exception:
                geo = {}

        if not exit_ip and geo.get("ip"):
            exit_ip = geo["ip"]

        if not exit_ip:
            self._dump_recent_log()
            log(f"节点 [{self.protocol}] 无法连通外网获取出口 IP", "WARN")
            self.stop()
            return False

        if not avoid_ip and avoid_ip_future is not None:
            try:
                avoid_ip = avoid_ip_future.result(timeout=1.0) or ""
            except Exception:
                avoid_ip = ""

        if avoid_ip and exit_ip == avoid_ip:
            log(f"节点出口 IP ({mask_ip(exit_ip)}) 与 Runner 原生 IP 相同，代理未生效", "WARN")
            self.stop()
            return False

        if not ts_ok:
            log(f"节点 [{self.protocol}] 出口 IP={mask_ip(exit_ip)}，但无法连通 challenges.cloudflare.com", "WARN")
            self.stop()
            return False

        self._current_uri = proxy_uri
        self.exit_ip = exit_ip
        self.timezone = geo.get("timezone", "")
        self.country_code = geo.get("country_code", "")

        geo_desc = f"{self.country_code or '?'} / {self.timezone or 'UTC'}"
        log(
            f"✅ sing-box 代理就绪 [{self.protocol}] | 本地: 127.0.0.1:{self.port} | "
            f"出口 IP: {mask_ip(exit_ip)} | 地区/时区: {geo_desc} | Turnstile 连通正常"
        )
        return True

    def _dump_recent_log(self):
        if self.log_path and os.path.exists(self.log_path):
            try:
                with open(self.log_path, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read().strip()
                if content:
                    tail = "\n".join(content.splitlines()[-8:])
                    log(f"sing-box 日志片段:\n{tail}", "WARN")
            except Exception:
                pass

    def stop(self):
        if self.proc is not None:
            try:
                if self.proc.poll() is None:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
            except Exception:
                pass
            self.proc = None

        for p in (self.config_path, self.log_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass
        self.config_path = None
        self.log_path = None
        self._current_uri = ""
        self.protocol = ""
        self.exit_ip = ""
        self.timezone = ""
        self.country_code = ""


# ====================== 截图与弹窗清理 ======================
def take_screenshot(sb, account_index: int, suffix: str) -> str:
    timestamp = datetime.now().strftime("%H%M%S")
    filename = f"acc{account_index}-{suffix}-{timestamp}.png"
    filepath = str(OUTPUT_DIR / filename)

    try:
        if hasattr(sb, "cdp") and hasattr(sb, "is_cdp_swap_needed") and sb.is_cdp_swap_needed():
            try:
                sb.cdp.save_screenshot(filename, folder=str(OUTPUT_DIR))
            except TypeError:
                sb.cdp.save_screenshot(filepath)
            if os.path.exists(filepath):
                log(f"📸 截图保存 (CDP): {filepath}")
                return filepath
    except Exception as e:
        log(f"CDP 截图异常 ({e})，回退 WebDriver 截图...", "WARN")

    try:
        ensure_driver_connected(sb)
        sb.driver.save_screenshot(filepath)
        if os.path.exists(filepath):
            log(f"📸 截图保存: {filepath}")
            return filepath
    except Exception as e:
        log(f"截图失败: {e}", "WARN")
    return ""


def block_ads_modals(sb):
    """屏蔽干扰性弹窗，自动关闭提示遮罩（严禁触碰 .wisp-start-captcha-modal）"""
    ensure_driver_connected(sb)
    css = """
    .wisp-offer-modal, .instagram-modal, .qc-cmp2-summary-section,
    #qc-cmp2-container, .qc-cmp2-container {
        display: none !important;
    }
    """
    try:
        dismissed = sb.execute_script(f'''
            if (!document.getElementById('wisp-adblock-style')) {{
                var style = document.createElement('style');
                style.id = 'wisp-adblock-style';
                style.textContent = {json.dumps(css)};
                document.head.appendChild(style);
            }}
            var cmp = document.getElementById('qc-cmp2-container');
            if (cmp) cmp.remove();

            var dismissTexts = ['skip', '跳过', 'not now', 'got it', 'maybe later', 'no thanks', 'dismiss'];
            var clickedList = [];
            var btns = document.querySelectorAll('button, a, [role="button"], span');

            for (var i = 0; i < btns.length; i++) {{
                var el = btns[i];
                if (el.closest && el.closest('.wisp-start-captcha-modal')) continue;
                var st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden' || (!el.offsetWidth && !el.offsetHeight)) continue;

                var t = (el.innerText || el.textContent || '').trim().toLowerCase();
                if (dismissTexts.indexOf(t) !== -1) {{
                    el.click();
                    clickedList.push(t);
                }}
            }}
            return clickedList;
        ''')
        if dismissed:
            log(f"✅ 已自动关闭弹窗遮罩按钮: {dismissed}")
            time.sleep(0.2)
    except Exception as e:
        log(f"清理弹窗遮罩异常: {e}", "WARN")


# ====================== Turnstile 处理 ======================
def check_turnstile_solved(sb) -> bool:
    ensure_driver_connected(sb)
    try:
        return bool(sb.execute_script('''
            var inputs = document.querySelectorAll('input[name="cf-turnstile-response"]');
            for (var i = 0; i < inputs.length; i++) {
                if (inputs[i].value && inputs[i].value.length > 20) return true;
            }
            var iframe = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
            if (iframe && iframe.getAttribute("data-state") === "solved") return true;
            var success = document.getElementById('success');
            return !!(success && getComputedStyle(success).display !== 'none');
        '''))
    except Exception:
        return False


def _cdp_get_turnstile_state(sb) -> Dict[str, Any]:
    """在 CDP Mode 下检测 Turnstile 状态（是否通过 / iframe 是否加载 / 是否报错）"""
    try:
        res = sb.cdp.evaluate('''
            (() => {
                const inputs = document.querySelectorAll('input[name="cf-turnstile-response"]');
                let solved = false;
                for (const inp of inputs) {
                    if (inp.value && inp.value.length > 20) {
                        solved = true;
                        break;
                    }
                }
                const iframe = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
                if (iframe && iframe.getAttribute("data-state") === "solved") solved = true;
                const success = document.getElementById('success');
                if (success && getComputedStyle(success).display !== 'none') solved = true;

                const bodyText = (document.body ? document.body.innerText : '').toLowerCase();
                const loadError = (
                    bodyText.includes("human check couldn't load") ||
                    bodyText.includes("turn off blockers for challenges.cloudflare.com")
                );
                const widgetPresent = !!(
                    iframe ||
                    document.querySelector('.cf-turnstile iframe, [data-sitekey] iframe')
                );
                return { solved, loadError, widgetPresent };
            })()
        ''')
        if isinstance(res, dict):
            return res
    except Exception:
        pass
    return {"solved": False, "loadError": False, "widgetPresent": False}


def _cdp_center_turnstile(sb):
    try:
        sb.cdp.evaluate('''
            (() => {
                if (document.activeElement && document.activeElement.blur) {
                    document.activeElement.blur();
                }
                const target = document.querySelector(
                    '.cf-turnstile, [data-sitekey], input[name="cf-turnstile-response"]'
                );
                if (target && target.scrollIntoView) {
                    target.scrollIntoView({block: 'center', inline: 'center'});
                }
            })()
        ''')
    except Exception:
        pass


def _cdp_wait_and_solve_turnstile(sb, timeout: int = 40) -> str:
    """
    在 CDP Mode 下处理登录页 Turnstile（高频主动轮询，通过即刻返回）。
    返回值: 'solved' | 'load_error' | 'timeout'
    """
    log("等待 Turnstile 验证组件渲染 (CDP Mode)...")
    _cdp_center_turnstile(sb)

    # 1. 等待组件加载或自动静默通过
    wait_widget_start = time.time()
    while time.time() - wait_widget_start < 10:
        st = _cdp_get_turnstile_state(sb)
        if st.get("solved"):
            log("✅ Turnstile 自动静默验证成功 (CDP Mode)")
            return "solved"
        if st.get("loadError"):
            log("⚠️ 页面提示 Turnstile 未能加载 (human check couldn't load)", "WARN")
            return "load_error"
        if st.get("widgetPresent"):
            log("✅ Turnstile iframe 已加载")
            # 给静默验证留 1.2s 窗口，但每 0.3s 检测一次，通过即退出
            for _ in range(4):
                time.sleep(0.3)
                st2 = _cdp_get_turnstile_state(sb)
                if st2.get("solved"):
                    log("✅ Turnstile 自动静默验证成功 (CDP Mode)")
                    return "solved"
                if st2.get("loadError"):
                    return "load_error"
            break
        time.sleep(0.3)

    # 2. 需要交互点击时执行 GUI 点击 + 主动轮询结果
    start = time.time()
    max_clicks = 4
    clicks = 0
    last_click = 0.0

    while time.time() - start < timeout:
        st = _cdp_get_turnstile_state(sb)
        if st.get("solved"):
            log("✅ Turnstile 验证成功 (CDP Mode)")
            return "solved"
        if st.get("loadError"):
            log("⚠️ 检测到 Turnstile 加载失败提示", "WARN")
            return "load_error"

        now = time.time()
        if clicks < max_clicks and (clicks == 0 or now - last_click >= 4.2):
            _cdp_center_turnstile(sb)
            clicks += 1
            last_click = time.time()
            log(f"触发 Turnstile 验证 (CDP 第 {clicks}/{max_clicks} 次)")
            try:
                if hasattr(sb.cdp, "solve_captcha"):
                    sb.cdp.solve_captcha()
                elif hasattr(sb.cdp, "gui_click_captcha"):
                    sb.cdp.gui_click_captcha()
                else:
                    log("当前 SeleniumBase CDP 对象缺少 solve_captcha/gui_click_captcha 方法", "WARN")
            except Exception as e:
                log(f"CDP 点击 Turnstile 异常: {e}", "WARN")
            time.sleep(0.5)
        else:
            time.sleep(0.35)

    if _cdp_get_turnstile_state(sb).get("solved"):
        log("✅ Turnstile 验证成功 (CDP Mode)")
        return "solved"

    log("⏰ Turnstile 验证超时 (CDP Mode)", "WARN")
    return "timeout"


def _center_turnstile_widget(sb):
    ensure_driver_connected(sb)
    try:
        sb.execute_script('''
            if (document.activeElement && document.activeElement.blur) {
                document.activeElement.blur();
            }
            var target = document.querySelector(
                '.wisp-start-captcha-modal .cf-turnstile, ' +
                '.wisp-start-captcha-modal [data-sitekey], ' +
                '.cf-turnstile, ' +
                '[data-sitekey], ' +
                'input[name="cf-turnstile-response"]'
            );
            if (target && target.scrollIntoView) {
                target.scrollIntoView({block: 'center', inline: 'center'});
            }
        ''')
    except Exception:
        pass


def is_start_captcha_modal_visible(sb) -> bool:
    ensure_driver_connected(sb)
    try:
        return bool(sb.execute_script('''
            var el = document.querySelector('.wisp-start-captcha-modal');
            if (!el) return false;
            var st = window.getComputedStyle(el);
            return st.display !== 'none' && st.visibility !== 'hidden' && (el.offsetWidth > 0 || el.offsetHeight > 0);
        '''))
    except Exception:
        return False


def _is_modal_turnstile_rendered(sb) -> bool:
    ensure_driver_connected(sb)
    try:
        return bool(sb.execute_script('''
            var modal = document.querySelector('.wisp-start-captcha-modal');
            if (!modal) return false;
            return !!modal.querySelector('iframe[src*="challenges.cloudflare.com"], .cf-turnstile iframe');
        '''))
    except Exception:
        return False


def handle_restart_turnstile_modal(sb, wait_appear: float = 3.5, timeout: int = 75) -> Tuple[bool, bool]:
    """
    处理点击 Start/Restart 后弹出的 CF Turnstile 验证弹窗（主动轮询，无盲等）。
    返回 (modal_appeared, verified_ok)
    """
    start = time.time()
    modal_appeared = False

    while time.time() - start < wait_appear:
        if is_start_captcha_modal_visible(sb):
            modal_appeared = True
            log("CF Turnstile 弹窗已出现")
            break
        time.sleep(0.25)

    if not modal_appeared:
        return (False, True)

    # 等待弹窗内 Turnstile iframe 渲染或自动通过
    render_wait_start = time.time()
    while time.time() - render_wait_start < 2.5:
        if not is_start_captcha_modal_visible(sb):
            log("✅ CF Turnstile 弹窗已自动关闭")
            return (True, True)
        if check_turnstile_solved(sb):
            break
        if _is_modal_turnstile_rendered(sb):
            time.sleep(0.5)
            break
        time.sleep(0.25)

    last_click = 0.0
    while time.time() - start < timeout:
        try:
            if not is_start_captcha_modal_visible(sb):
                log("✅ CF Turnstile 弹窗已关闭，验证完成")
                return (True, True)

            if check_turnstile_solved(sb):
                log("弹窗内 Turnstile 已通过，等待弹窗关闭...")
                for _ in range(20):
                    if not is_start_captcha_modal_visible(sb):
                        log("✅ 弹窗已自动关闭")
                        return (True, True)
                    time.sleep(0.25)

                try:
                    ensure_driver_connected(sb)
                    sb.execute_script('''
                        var btns = document.querySelectorAll(
                            '.wisp-start-captcha-modal button, .wisp-start-captcha-modal [role="button"]'
                        );
                        for (var i = 0; i < btns.length; i++) {
                            var b = btns[i];
                            var act = (b.getAttribute('data-action') || '').toLowerCase();
                            var txt = (b.innerText || '').trim().toLowerCase();
                            if (act === 'cancel' || txt.includes('cancel') || txt.includes('取消') || txt.includes('close')) {
                                continue;
                            }
                            b.click();
                            return true;
                        }
                        return false;
                    ''')
                    time.sleep(0.5)
                except Exception:
                    pass
                return (True, True)

            now = time.time()
            if now - last_click >= 4.5:
                _center_turnstile_widget(sb)
                last_click = time.time()
                try:
                    sb.uc_gui_click_captcha()
                    time.sleep(0.6)
                    ensure_driver_connected(sb)
                    log("CF弹窗内点击 Turnstile (uc_gui)")
                except Exception:
                    ensure_driver_connected(sb)
                    try:
                        sb.execute_script('''
                            var ts = document.querySelector(
                                '.wisp-start-captcha-modal .cf-turnstile,' +
                                '.wisp-start-captcha-modal iframe'
                            );
                            if (ts) ts.click();
                        ''')
                        log("CF弹窗内点击 Turnstile (JS)")
                    except Exception as e:
                        log(f"CF弹窗 Turnstile 点击失败: {e}", "WARN")

        except Exception as e:
            log(f"CF Turnstile 弹窗处理异常: {e}", "WARN")

        time.sleep(0.35)

    if not is_start_captcha_modal_visible(sb) or check_turnstile_solved(sb):
        return (True, True)

    log("CF Turnstile 弹窗处理超时", "WARN")
    return (True, False)


# ====================== 登录流程 (CDP Mode) ======================
def _cdp_wait_login_or_dashboard(sb, email_selectors: List[str], timeout: float = 14.0) -> Tuple[str, Optional[str]]:
    """统一轮询：检测是否已在仪表盘，或邮箱输入框已就绪"""
    start = time.time()
    while time.time() - start < timeout:
        try:
            cur_url = sb.cdp.get_current_url()
            if "/dashboard" in cur_url:
                return ("dashboard", None)
        except Exception:
            pass
        for sel in email_selectors:
            try:
                if sb.cdp.is_element_visible(sel):
                    return ("form", sel)
            except Exception:
                continue
        time.sleep(0.25)
    return ("none", None)


def _cdp_find_visible_selector(sb, selectors: List[str], timeout: float = 8.0) -> Optional[str]:
    start = time.time()
    while time.time() - start < timeout:
        for sel in selectors:
            try:
                if sb.cdp.is_element_visible(sel):
                    return sel
            except Exception:
                continue
        time.sleep(0.25)
    return None


def _cdp_click_login_submit(sb, pwd_sel: str) -> bool:
    for sel in ('button[type="submit"]', 'button.login-btn', 'form button[type="submit"]'):
        try:
            if sb.cdp.is_element_visible(sel):
                sb.cdp.click(sel)
                log(f"✅ 已点击登录按钮 ({sel})")
                return True
        except Exception:
            continue

    try:
        clicked = sb.cdp.evaluate('''
            (() => {
                const btns = document.querySelectorAll('button, input[type="submit"]');
                for (const el of btns) {
                    const st = window.getComputedStyle(el);
                    if (el.disabled || st.display === 'none' || st.visibility === 'hidden') continue;
                    const txt = (el.innerText || el.value || '').trim().toLowerCase();
                    if (txt === 'log in' || txt === 'login' || txt === 'sign in') {
                        el.click();
                        return true;
                    }
                }
                const form = document.querySelector('form');
                if (form) {
                    if (form.requestSubmit) form.requestSubmit();
                    else form.submit();
                    return true;
                }
                return false;
            })()
        ''')
        if clicked:
            log("✅ 已通过文本/表单提交登录")
            return True
    except Exception:
        pass

    try:
        sb.cdp.press_keys(pwd_sel, "\n")
        log("✅ 已通过回车提交登录")
        return True
    except Exception:
        return False


def _cdp_detect_fatal_login_error(sb) -> str:
    """检测登录页是否出现账号密码错误/封禁类不可重试错误"""
    try:
        text = sb.cdp.evaluate('''
            (() => {
                const nodes = document.querySelectorAll(
                    '.alert, .error, [role="alert"], .text-danger, .text-red-500, .invalid-feedback'
                );
                let out = [];
                for (const n of nodes) {
                    const st = window.getComputedStyle(n);
                    if (st.display === 'none' || st.visibility === 'hidden') continue;
                    const t = (n.innerText || n.textContent || '').trim();
                    if (t) out.push(t);
                }
                return out.join(' | ');
            })()
        ''') or ""
        low = str(text).lower()
        fatal_keywords = (
            "invalid credentials",
            "incorrect password",
            "wrong password",
            "invalid email or password",
            "do not match our records",
            "account suspended",
            "account banned",
            "account disabled",
            "too many login attempts",
        )
        for kw in fatal_keywords:
            if kw in low:
                return str(text)[:140]
    except Exception:
        pass
    return ""


def login(sb, email: str, password: str) -> str:
    """
    登录 Wispbyte。
    返回值: 'ok' | 'fatal_auth' | 'retryable'
    """
    EMAIL_SELECTORS = [
        'input[type="email"]',
        'input#email',
        'input[name="email"]',
        'input[autocomplete="email"]',
        'input[autocomplete="username"]',
        'input[placeholder*="email" i]',
        'form input[type="text"]',
    ]
    PASSWORD_SELECTORS = [
        'input[type="password"]',
        'input#password',
        'input[name="password"]',
        'input[autocomplete="current-password"]',
    ]

    log("通过 CDP Mode 访问登录页...")
    sb.activate_cdp_mode(LOGIN_URL)
    time.sleep(0.8)

    pwd_sel: Optional[str] = None

    for page_try in range(1, 3):
        state, email_sel = _cdp_wait_login_or_dashboard(sb, EMAIL_SELECTORS, timeout=14.0)
        if state == "dashboard":
            log("✅ 当前会话已处于仪表盘")
            sb.reconnect()
            block_ads_modals(sb)
            return "ok"

        if not email_sel:
            log("首次加载未出现登录框，刷新一次...", "WARN")
            sb.cdp.open(LOGIN_URL)
            time.sleep(1.5)
            state, email_sel = _cdp_wait_login_or_dashboard(sb, EMAIL_SELECTORS, timeout=10.0)
            if state == "dashboard":
                sb.reconnect()
                block_ads_modals(sb)
                return "ok"

        if not email_sel:
            log("未找到邮箱输入框", "ERROR")
            return "retryable"

        pwd_sel = _cdp_find_visible_selector(sb, PASSWORD_SELECTORS, timeout=5.0)
        if not pwd_sel:
            log("未找到密码输入框", "ERROR")
            return "retryable"

        log(f"✅ 找到登录表单 (email={email_sel}, password={pwd_sel})")
        sb.cdp.click(email_sel)
        sb.cdp.type(email_sel, email)
        time.sleep(0.15)
        sb.cdp.click(pwd_sel)
        sb.cdp.type(pwd_sel, password)
        time.sleep(0.2)

        ts_status = _cdp_wait_and_solve_turnstile(sb, timeout=40)
        if ts_status == "solved":
            break
        if ts_status in ("load_error", "timeout") and page_try == 1:
            log(f"Turnstile 未通过 ({ts_status})，刷新登录页重试一次...", "WARN")
            sb.cdp.open(LOGIN_URL)
            time.sleep(1.5)
            continue

        log(f"当前出口登录页 Turnstile 未通过 (status={ts_status})", "WARN")
        return "retryable"

    if not pwd_sel:
        return "retryable"

    log("提交登录...")
    if not _cdp_click_login_submit(sb, pwd_sel):
        log("提交登录按钮点击失败", "WARN")
        return "retryable"

    log("等待跳转到仪表盘...")
    redirected = False
    for step in range(64):
        try:
            cur_url = sb.cdp.get_current_url()
            if "/dashboard" in cur_url or "/client/dashboard" in cur_url:
                redirected = True
                break
        except Exception:
            pass
        if step in (10, 24, 42):
            fatal_err = _cdp_detect_fatal_login_error(sb)
            if fatal_err:
                log(f"❌ 登录被明确拒绝（停止重试以防锁号）: {fatal_err}", "ERROR")
                return "fatal_auth"
        time.sleep(0.25)

    if not redirected:
        fatal_err = _cdp_detect_fatal_login_error(sb)
        if fatal_err:
            log(f"❌ 登录被明确拒绝（停止重试以防锁号）: {fatal_err}", "ERROR")
            return "fatal_auth"
        log("提交后未成功跳转到仪表盘", "WARN")
        return "retryable"

    sb.reconnect()
    ensure_driver_connected(sb)
    block_ads_modals(sb)
    log("✅ 登录成功并进入仪表盘")
    return "ok"


# ====================== 服务器 API 状态查询 ======================
def get_servers(sb) -> List[str]:
    log("通过 fetch 请求服务器列表...")
    ensure_driver_connected(sb)
    try:
        result = sb.execute_async_script('''
            var callback = arguments[arguments.length - 1];
            var ctrl = new AbortController();
            var timer = setTimeout(function() { ctrl.abort(); }, 6000);
            fetch('/client/api/servers/status', {
                method: 'GET',
                headers: { 'Accept': 'application/json' },
                signal: ctrl.signal
            })
            .then(function(res) { clearTimeout(timer); return res.json(); })
            .then(function(data) {
                if (data && data.servers) {
                    callback(data.servers.map(function(s) { return s.identifier; }));
                } else {
                    callback([]);
                }
            })
            .catch(function() { clearTimeout(timer); callback([]); });
        ''')
        if result and isinstance(result, list):
            ids = [str(i) for i in result if i]
            if ids:
                masked = [mask_server_id(i) for i in ids]
                log(f"成功获取服务器列表，共 {len(ids)} 台: {masked}")
                return ids
    except Exception as e:
        log(f"fetch 请求失败: {e}", "ERROR")

    ensure_driver_connected(sb)
    try:
        dom_ids = sb.execute_script('''
            var cards = document.querySelectorAll(
                '[data-server-id], .server-card, .server-item, a[href*="/client/servers/"]'
            );
            var out = [];
            cards.forEach(function(el) {
                var sid = el.getAttribute('data-server-id');
                if (!sid && el.href) {
                    var m = el.href.match(/\\/servers\\/([a-zA-Z0-9_-]+)/);
                    if (m) sid = m[1];
                }
                if (sid && out.indexOf(sid) === -1) out.push(sid);
            });
            return out;
        ''')
        if dom_ids:
            masked = [mask_server_id(i) for i in dom_ids]
            log(f"从 DOM 提取到服务器，共 {len(dom_ids)} 台: {masked}")
            return list(dom_ids)
    except Exception as e:
        log(f"DOM 提取失败: {e}", "WARN")

    log("未能获取任何服务器标识符", "ERROR")
    return []


def get_server_state(sb, identifier: str) -> Optional[str]:
    ensure_driver_connected(sb)
    try:
        state = sb.execute_async_script(f'''
            var callback = arguments[arguments.length - 1];
            var serverId = {json.dumps(identifier)};
            var ctrl = new AbortController();
            var timer = setTimeout(function() {{ ctrl.abort(); }}, 6000);
            fetch('/client/api/servers/status', {{
                method: 'GET',
                headers: {{ 'Accept': 'application/json' }},
                signal: ctrl.signal
            }})
            .then(function(res) {{ clearTimeout(timer); return res.json(); }})
            .then(function(data) {{
                if (!data || !data.servers) {{ callback(null); return; }}
                var server = data.servers.find(function(s) {{
                    return s.identifier === serverId;
                }});
                callback(server && server.current_state ? String(server.current_state).toLowerCase() : null);
            }})
            .catch(function() {{ clearTimeout(timer); callback(null); }});
        ''')
        return str(state).lower().strip() if state else None
    except Exception as e:
        log(f"获取服务器状态异常: {e}", "WARN")
        return None


# ====================== 广告页面处理 ======================
def _get_page_situation(sb, identifier: str = "") -> str:
    current_url = safe_get_current_url(sb)
    if not current_url:
        return "unknown"

    if is_ad_or_reward_url(current_url):
        return "reward"

    try:
        info = sb.execute_script('''
            var box = document.querySelector('.check-box');
            var title = document.querySelector('.check-title');
            if (box || (title && title.textContent.toLowerCase().includes('adblocker'))) {
                return 'adblocker';
            }
            if (document.getElementById('embedWatchBtn') || document.getElementById('embedPlayBtn')) {
                return 'reward';
            }
            var modal = document.querySelector('.wisp-start-captcha-modal');
            if (modal) {
                var st = window.getComputedStyle(modal);
                if (st.display !== 'none' && st.visibility !== 'hidden' && (modal.offsetWidth > 0 || modal.offsetHeight > 0)) {
                    return 'captcha_modal';
                }
            }
            return '';
        ''')
        if info:
            return info
    except Exception:
        pass

    if identifier and is_console_url(current_url, identifier):
        return "console"

    return "unknown"


def _dismiss_alert_if_present(sb) -> bool:
    ensure_driver_connected(sb)
    try:
        alert = sb.driver.switch_to.alert
        alert_text = alert.text
        log(f"发现 Alert/Confirm 弹窗: {alert_text[:100]}")
        alert.accept()
        log("✅ Alert/Confirm 弹窗已确认关闭")
        time.sleep(0.25)
        return True
    except Exception:
        return False


def _accept_confirm_modals(sb) -> bool:
    ensure_driver_connected(sb)
    try:
        clicked = sb.execute_script('''
            var modals = document.querySelectorAll(
                '.modal, [role="dialog"], .swal2-container, [class*="confirm-modal"], [class*="wisp-"][class*="modal"]'
            );
            for (var i = 0; i < modals.length; i++) {
                var m = modals[i];
                if (m.classList.contains('wisp-start-captcha-modal') || m.classList.contains('wisp-offer-modal')) continue;
                var st = window.getComputedStyle(m);
                if (st.display === 'none' || st.visibility === 'hidden' || (!m.offsetWidth && !m.offsetHeight)) continue;
                var btns = m.querySelectorAll('button, [role="button"]');
                for (var j = 0; j < btns.length; j++) {
                    var b = btns[j];
                    var txt = (b.innerText || '').trim().toLowerCase();
                    var act = (b.getAttribute('data-action') || '').toLowerCase();
                    if (txt.includes('cancel') || txt.includes('close') || txt === 'no' || txt.includes('取消') || act === 'cancel') {
                        continue;
                    }
                    if (
                        txt.includes('kill') || txt.includes('confirm') || txt.includes('force') ||
                        txt.includes('yes') || txt === 'ok' || txt.includes('确认') || txt.includes('确定') ||
                        act === 'confirm' || act === 'kill' || b.className.toLowerCase().includes('danger')
                    ) {
                        b.click();
                        return true;
                    }
                }
            }
            return false;
        ''')
        if clicked:
            log("✅ 已点击页面二次确认弹窗按钮")
        return bool(clicked)
    except Exception:
        return False


def _handle_adblocker_page(sb) -> bool:
    log("检测到广告拦截器页面，尝试点击 'Check again'...")
    ensure_driver_connected(sb)
    try:
        sb.execute_script('''
            var btn = document.getElementById('recheck-btn');
            if (btn) btn.click();
        ''')
        time.sleep(1.0)
        return True
    except Exception as e:
        log(f"点击 'Check again' 失败: {e}", "WARN")
        return False


def _wait_for_reward_btn_ready(sb, timeout: int = 90) -> bool:
    log(f"等待广告视频加载就绪（最长 {timeout}s）...")
    start = time.time()
    last_log_sec = 0

    while time.time() - start < timeout:
        elapsed = int(time.time() - start)
        ensure_driver_connected(sb)
        try:
            result = sb.execute_script('''
                var btn = document.getElementById('embedWatchBtn');
                var panel = document.getElementById('embedPlayBtn');
                var status = document.getElementById('embedStatus');

                if (!btn || !panel) return {ready: false, reason: 'no_element'};

                var panelDisplay = window.getComputedStyle(panel).display;
                var btnDisplay = window.getComputedStyle(btn).display;
                var btnVis = window.getComputedStyle(btn).visibility;

                if (panelDisplay === 'none') {
                    var statusText = status ? status.textContent : '';
                    return {ready: false, reason: 'panel_hidden', statusText: statusText};
                }

                return {
                    ready: btnDisplay !== 'none' && btnVis !== 'hidden',
                    reason: 'ok'
                };
            ''')

            if result and result.get("ready"):
                log("✅ 广告已就绪，Watch ad 按钮可点击")
                return True
            elif elapsed >= last_log_sec + 12:
                last_log_sec = elapsed
                reason = result.get("reason", "?") if result else "?"
                status_text = result.get("statusText", "") if result else ""
                log(f"广告加载中... [{elapsed}s] reason={reason} status='{status_text[:60]}'")

        except Exception:
            pass

        time.sleep(0.5)

    log(f"⏰ 广告按钮等待超时 ({timeout}s)", "WARN")
    return False


def _click_watch_ad_btn(sb) -> bool:
    log("点击 'Watch ad to continue' 按钮...")
    ensure_driver_connected(sb)
    methods = [
        lambda: sb.execute_script('''
            var btn = document.getElementById('embedWatchBtn');
            if (!btn) return false;
            btn.click();
            return true;
        '''),
        lambda: (sb.click('#embedWatchBtn') or True),
        lambda: sb.execute_script('''
            var btn = document.getElementById('embedWatchBtn');
            if (!btn) return false;
            btn.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
            return true;
        '''),
    ]

    for i, method in enumerate(methods, 1):
        try:
            ensure_driver_connected(sb)
            if method():
                log(f"✅ 广告按钮点击成功（方式{i}）")
                time.sleep(0.3)
                return True
        except Exception as e:
            log(f"广告按钮点击方式{i}失败: {e}", "WARN")

    log("❌ 所有广告按钮点击方式均失败", "ERROR")
    return False


def _wait_for_ad_completion(sb, identifier: str, timeout: int = 300) -> bool:
    safe_id = mask_server_id(identifier)
    log(f"广告开始播放，等待完成（最长 {timeout}s）: {safe_id}")
    start = time.time()
    last_log_sec = 0

    while time.time() - start < timeout:
        elapsed = int(time.time() - start)
        try:
            if _dismiss_alert_if_present(sb):
                log(f"✅ 广告播放期间处理了 Alert 弹窗: {safe_id}")
                time.sleep(0.6)

            current_url = safe_get_current_url(sb)

            if "rewardDone=1" in current_url:
                log(f"✅ 广告完成 [rewardDone=1]: {safe_id}")
                time.sleep(0.5)
                return True

            if is_console_url(current_url, identifier):
                log(f"✅ 广告完成 [已跳转回控制台]: {safe_id}")
                time.sleep(0.4)
                return True

            try:
                status_info = sb.execute_script('''
                    var st = document.getElementById('embedStatus');
                    if (!st) return {visible: false, text: ''};
                    var display = window.getComputedStyle(st).display;
                    return {
                        visible: display !== 'none',
                        text: st.textContent || ''
                    };
                ''')
                if status_info and status_info.get("visible"):
                    text = status_info.get("text", "").lower()
                    if any(kw in text for kw in ["starting", "saving", "returning", "session", "complete", "redirect"]):
                        log(f"✅ 广告完成 [embedStatus='{text[:50]}']: {safe_id}")
                        for _ in range(24):
                            if is_console_url(safe_get_current_url(sb), identifier):
                                log("✅ 已自动跳转回控制台")
                                break
                            time.sleep(0.3)
                        return True
            except Exception:
                pass

            if not is_ad_or_reward_url(current_url) and elapsed > 6:
                situation = _get_page_situation(sb, identifier)
                if situation not in ("reward", "adblocker", "unknown"):
                    log(f"✅ 广告完成 [页面已跳转到: {urlparse(current_url).path}]: {safe_id}")
                    return True

            if elapsed >= last_log_sec + 15:
                last_log_sec = elapsed
                path_only = urlparse(current_url).path
                log(f"正在观看广告... [{elapsed}s] 当前路径={path_only}")

        except Exception as e:
            log(f"广告完成检测异常: {e}", "WARN")

        time.sleep(0.8)

    log(f"⚠️ 广告等待超时 ({timeout}s): {safe_id}", "WARN")
    return False


def _execute_reward_ad_watch(sb, identifier: str) -> bool:
    safe_id = mask_server_id(identifier)
    log(f"进入广告观看流程: {safe_id}")

    btn_ready = _wait_for_reward_btn_ready(sb, timeout=90)
    if not btn_ready:
        if _dismiss_alert_if_present(sb):
            return True
        if not is_ad_or_reward_url(safe_get_current_url(sb)):
            return True
        return False

    if _dismiss_alert_if_present(sb):
        return True

    if not _click_watch_ad_btn(sb):
        time.sleep(1.2)
        if not _click_watch_ad_btn(sb):
            return False

    completed = _wait_for_ad_completion(sb, identifier, timeout=300)
    _dismiss_alert_if_present(sb)
    log(f"广告流程结束 (completed={completed}): {safe_id}")
    return completed


def handle_post_power_gates(
    sb,
    identifier: str,
    console_url: str,
    prev_state: Optional[str] = None,
    max_gate_wait: float = 4.5
) -> Dict[str, bool]:
    safe_id = mask_server_id(identifier)
    start = time.time()
    result = {
        "entered_ad": False,
        "handled_captcha": False,
        "saw_transition": False,
    }
    last_state_check = 0.0

    while time.time() - start < max_gate_wait:
        if _dismiss_alert_if_present(sb):
            log("✅ 已处理无广告 Alert 弹窗")
            result["entered_ad"] = True
            break

        situation = _get_page_situation(sb, identifier)

        if situation == "reward":
            ad_ok = _execute_reward_ad_watch(sb, identifier)
            result["entered_ad"] = ad_ok
            break

        if situation == "adblocker":
            _handle_adblocker_page(sb)
            continue

        if situation == "captcha_modal":
            log("检测到 CF Turnstile 验证弹窗，开始验证...")
            appeared, ok = handle_restart_turnstile_modal(sb, wait_appear=1.0, timeout=75)
            if appeared and ok:
                result["handled_captcha"] = True
            block_ads_modals(sb)
            return result

        now = time.time()
        if situation == "console" and (now - start >= 0.8) and (now - last_state_check >= 1.0):
            last_state_check = now
            cur_state = get_server_state(sb, identifier)
            if cur_state in ("starting", "stopping") or (prev_state in ("offline", "stopped") and cur_state == "running"):
                log(f"⚡ 服务器后端状态已响应 ({cur_state})，直接进入状态监控: {safe_id}")
                result["saw_transition"] = True
                block_ads_modals(sb)
                return result

        time.sleep(0.25)

    _dismiss_alert_if_present(sb)

    current_url = safe_get_current_url(sb)
    if not is_console_url(current_url, identifier) or is_ad_or_reward_url(current_url):
        log(f"返回控制台页面: {safe_id}")
        safe_open(sb, console_url, reconnect_time=1.2)
        _wait_console_interactive(sb, timeout=3.5)

    block_ads_modals(sb)

    if result["entered_ad"]:
        appeared, ok = handle_restart_turnstile_modal(sb, wait_appear=4.5, timeout=75)
        if appeared and ok:
            result["handled_captcha"] = True
    elif is_start_captcha_modal_visible(sb):
        appeared, ok = handle_restart_turnstile_modal(sb, wait_appear=1.0, timeout=75)
        if appeared and ok:
            result["handled_captcha"] = True

    block_ads_modals(sb)
    return result


# ====================== 控制台就绪与电源按钮操作 ======================
def _wait_console_interactive(sb, timeout: float = 4.0):
    start = time.time()
    while time.time() - start < timeout:
        ensure_driver_connected(sb)
        try:
            ready = sb.execute_script('''
                if (document.readyState !== 'complete') return false;
                return !!(
                    document.querySelector('button#start-btn, button#restart-btn, [data-action="start"], [data-action="restart"]') ||
                    document.querySelectorAll('button').length >= 3
                );
            ''')
            if ready:
                time.sleep(0.15)
                return
        except Exception:
            pass
        time.sleep(0.2)


def try_click_power_button(sb, prefer_action: str = "any", identifier: str = "") -> bool:
    ensure_driver_connected(sb)
    block_ads_modals(sb)

    start_candidates = [
        ("button#start-btn", "Start(#start-btn)"),
        ('[data-action="start"]', "Start(data-action)"),
    ]
    restart_candidates = [
        ("button#restart-btn", "Restart(#restart-btn)"),
        ('[data-action="restart"]', "Restart(data-action)"),
    ]

    ordered = (
        restart_candidates + start_candidates
        if prefer_action == "restart"
        else start_candidates + restart_candidates
    )

    for btn_sel, btn_name in ordered:
        try:
            clicked = sb.execute_script(f'''
                var serverId = {json.dumps(identifier)};
                var scope = document;
                if (serverId) {{
                    var card = document.querySelector('[data-server-id="' + serverId + '"]');
                    if (card) scope = card;
                }}
                var list = scope.querySelectorAll({json.dumps(btn_sel)});
                for (var i = 0; i < list.length; i++) {{
                    var b = list[i];
                    var st = window.getComputedStyle(b);
                    if (b.disabled || st.display === 'none' || st.visibility === 'hidden' || (!b.offsetWidth && !b.offsetHeight)) {{
                        continue;
                    }}
                    b.click();
                    return true;
                }}
                return false;
            ''')
            if clicked:
                log(f"✅ 已点击 {btn_name} 按钮")
                return True
        except Exception:
            continue

    ensure_driver_connected(sb)
    try:
        res = sb.execute_script(f'''
            var prefer = {json.dumps(prefer_action)};
            var serverId = {json.dumps(identifier)};

            var scope = document;
            if (serverId) {{
                var card = document.querySelector('[data-server-id="' + serverId + '"]');
                if (card) scope = card;
            }}

            var els = Array.from(scope.querySelectorAll('button, a, [role="button"]'));
            var startMatches = [];
            var restartMatches = [];
            var debugBtns = [];

            for (var i = 0; i < els.length; i++) {{
                var el = els[i];
                if (el.closest && el.closest('.wisp-start-captcha-modal')) continue;
                var st = window.getComputedStyle(el);
                if (el.disabled || st.display === 'none' || st.visibility === 'hidden' || (!el.offsetWidth && !el.offsetHeight)) continue;

                var id = (el.id || '').toLowerCase();
                var cls = (typeof el.className === 'string' ? el.className : '').toLowerCase();
                var txt = (el.innerText || el.textContent || '').trim().toLowerCase();
                var title = (
                    el.getAttribute('title') ||
                    el.getAttribute('aria-label') ||
                    el.getAttribute('data-action') || ''
                ).toLowerCase();
                var html = (el.innerHTML || '').toLowerCase();

                if (el.tagName === 'BUTTON') {{
                    debugBtns.push(el.tagName + '#' + id + '.' + cls.split(' ')[0] + '(' + txt.slice(0, 14) + ')');
                }}

                if (
                    txt === 'skip' || txt === '跳过' || txt === 'not now' || txt === 'got it' ||
                    txt.includes('stop') || txt.includes('kill') || txt.includes('watch the film')
                ) continue;

                var isRestart = (
                    id.includes('restart') || title.includes('restart') || title.includes('重启') ||
                    txt === 'restart' || txt === '重启' || txt.includes('restart server')
                );
                var isStart = (
                    (!isRestart) && (
                        id.includes('start') || title.includes('start') || title.includes('启动') ||
                        txt === 'start' || txt === '启动' || txt.includes('start server') ||
                        html.includes('fa-play') || html.includes('bi-play') ||
                        (el.tagName === 'BUTTON' && html.includes('<polygon')) ||
                        (el.tagName === 'BUTTON' && html.includes('m8 5v14l11-7z')) ||
                        (el.tagName === 'BUTTON' && html.includes('5 3 19 12 5 21'))
                    )
                );

                if (isRestart) restartMatches.push({{el: el, name: txt || title || id || 'restart-btn'}});
                else if (isStart) startMatches.push({{el: el, name: txt || title || id || 'start-btn'}});
            }}

            var pool = (prefer === 'restart')
                ? restartMatches.concat(startMatches)
                : startMatches.concat(restartMatches);

            if (pool.length > 0) {{
                pool[0].el.click();
                return {{clicked: true, target: pool[0].name, allButtons: debugBtns.slice(0, 20)}};
            }}
            return {{clicked: false, target: null, allButtons: debugBtns.slice(0, 20)}};
        ''')
        if res and res.get("clicked"):
            log(f"✅ 已通过 DOM 匹配点击电源按钮: {res.get('target')}")
            return True
        all_btns = res.get("allButtons", []) if isinstance(res, dict) else []
        log(f"当前页面可见可用按钮列表: {all_btns}", "INFO")
    except Exception as e:
        log(f"查找电源按钮异常: {e}", "WARN")

    return False


def try_click_kill_button(sb, identifier: str) -> bool:
    safe_id = mask_server_id(identifier)
    log(f"尝试对卡在 stopping 的服务器发送强制终止 (Kill) 信号: {safe_id}")
    ensure_driver_connected(sb)

    clicked_dom = False
    try:
        res = sb.execute_script('''
            var els = Array.from(document.querySelectorAll('button, a, [role="button"]'));
            for (var i = 0; i < els.length; i++) {
                var el = els[i];
                var st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden') continue;
                var id = (el.id || '').toLowerCase();
                var txt = (el.innerText || el.textContent || '').trim().toLowerCase();
                var act = (
                    el.getAttribute('data-action') ||
                    el.getAttribute('title') ||
                    el.getAttribute('aria-label') || ''
                ).toLowerCase();

                if (
                    id.includes('kill') || act.includes('kill') ||
                    txt === 'kill' || txt.includes('kill') || txt.includes('force stop') || txt.includes('强制')
                ) {
                    if (el.disabled) el.disabled = false;
                    el.click();
                    return 'kill-btn:' + (txt || id || act);
                }
            }
            for (var j = 0; j < els.length; j++) {
                var b = els[j];
                var bst = window.getComputedStyle(b);
                if (bst.display === 'none' || bst.visibility === 'hidden') continue;
                var bid = (b.id || '').toLowerCase();
                var btxt = (b.innerText || b.textContent || '').trim().toLowerCase();
                var bact = (b.getAttribute('data-action') || '').toLowerCase();
                if (bid.includes('stop') || bact === 'stop' || btxt === 'stop') {
                    if (b.disabled) b.disabled = false;
                    b.click();
                    return 'stop-btn:' + (btxt || bid || bact);
                }
            }
            return null;
        ''')
        if res:
            clicked_dom = True
            log(f"✅ 已触发控制台强制停止按钮 ({res})")
            time.sleep(0.35)
            _dismiss_alert_if_present(sb)
            _accept_confirm_modals(sb)
    except Exception as e:
        log(f"DOM 触发 Kill 异常: {e}", "WARN")

    ensure_driver_connected(sb)
    try:
        api_sent = sb.execute_async_script(f'''
            var done = arguments[arguments.length - 1];
            var sid = {json.dumps(identifier)};
            var csrfMeta = document.querySelector('meta[name="csrf-token"]');
            var headers = {{
                'Accept': 'application/json',
                'Content-Type': 'application/json'
            }};
            if (csrfMeta && csrfMeta.content) {{
                headers['X-CSRF-TOKEN'] = csrfMeta.content;
            }}
            var endpoints = [
                ['/client/api/servers/' + sid + '/power', {{signal: 'kill', action: 'kill'}}],
                ['/api/client/servers/' + sid + '/power', {{signal: 'kill'}}]
            ];
            Promise.all(endpoints.map(function(ep) {{
                return fetch(ep[0], {{
                    method: 'POST',
                    headers: headers,
                    body: JSON.stringify(ep[1])
                }}).then(function(r) {{ return r.ok; }}).catch(function() {{ return false; }});
            }})).then(function(results) {{
                done(results.some(Boolean));
            }});
        ''')
        if api_sent:
            log("✅ 已通过面板 Power API 发送 kill 信号")
            return True
    except Exception:
        pass

    return clicked_dom


# ====================== 重启服务器 ======================
def restart_server(sb, identifier: str) -> bool:
    console_url = CONSOLE_URL_TEMPLATE.format(identifier=identifier)
    safe_id = mask_server_id(identifier)
    log(f"{'─'*40}")
    log(f"重启服务器: {safe_id}")
    log(f"{'─'*40}")

    log(f"导航到控制台: {safe_id}")
    safe_open(sb, console_url, reconnect_time=1.2)
    _wait_console_interactive(sb, timeout=3.5)
    block_ads_modals(sb)

    initial_state = get_server_state(sb, identifier)
    log(f"服务器 {safe_id} 当前初始状态: {initial_state or '未知'}")

    gate_info = {"entered_ad": False, "handled_captcha": False, "saw_transition": False}

    if initial_state not in ("stopping", "starting"):
        prefer = "restart" if initial_state == "running" else "start"
        clicked = try_click_power_button(sb, prefer_action=prefer, identifier=identifier)

        if not clicked:
            time.sleep(1.0)
            block_ads_modals(sb)
            clicked = try_click_power_button(sb, prefer_action=prefer, identifier=identifier)

        if not clicked:
            log("控制台未找到可用按钮，返回仪表盘尝试点击对应服务器的快捷按钮...")
            safe_open(sb, DASHBOARD_URL, reconnect_time=1.2)
            _wait_console_interactive(sb, timeout=3.5)
            block_ads_modals(sb)
            clicked = try_click_power_button(sb, prefer_action=prefer, identifier=identifier)

        if not clicked:
            log("未找到可用的 Start/Restart 按钮", "ERROR")
            return False

        gate_info = handle_post_power_gates(sb, identifier, console_url, prev_state=initial_state, max_gate_wait=4.5)
    else:
        log(f"服务器已处于过渡状态 ({initial_state})，直接进入状态监控与恢复流程")
        gate_info["saw_transition"] = True

    confirmed_activity = (
        (initial_state != "running")
        or gate_info["entered_ad"]
        or gate_info["handled_captcha"]
        or gate_info["saw_transition"]
    )

    log(f"开始轮询服务器状态（最长 {POLL_TIMEOUT_SECONDS} 秒）: {safe_id}")
    start_poll = time.time()
    deadline = start_poll + POLL_TIMEOUT_SECONDS

    stopping_since: Optional[float] = time.time() if initial_state == "stopping" else None
    kill_threshold = 25.0 if initial_state == "stopping" else 55.0
    kill_attempts = 0
    offline_start_attempts = 0
    reclicked_running = False

    while time.time() < deadline:
        elapsed_poll = time.time() - start_poll
        poll_sleep = POLL_INTERVAL_FAST_SECONDS if elapsed_poll < 25 else POLL_INTERVAL_SLOW_SECONDS

        status = get_server_state(sb, identifier)

        if status and "running" in status:
            if confirmed_activity:
                log(f"✅ 服务器 {safe_id} 状态: {status}，重启/续期成功！（耗时 {elapsed_poll:.1f}s）")
                return True

            if not reclicked_running and elapsed_poll >= RESTART_RECLICK_SECONDS:
                reclicked_running = True
                log("⚠️ 点击 Restart 后仍停留在 running，补点一次 Restart 确认...", "WARN")
                if not is_console_url(safe_get_current_url(sb), identifier):
                    safe_open(sb, console_url, reconnect_time=1.2)
                    _wait_console_interactive(sb, timeout=3.5)
                block_ads_modals(sb)
                if try_click_power_button(sb, prefer_action="restart", identifier=identifier):
                    retry_gate = handle_post_power_gates(
                        sb, identifier, console_url, prev_state="running", max_gate_wait=4.5
                    )
                    if retry_gate["entered_ad"] or retry_gate["handled_captcha"] or retry_gate["saw_transition"]:
                        confirmed_activity = True
                continue

            if elapsed_poll >= RESTART_TRANSITION_GRACE_SECONDS:
                log(
                    f"❌ 服务器 {safe_id} 在点击 Restart 后始终停留在 running，未检测到状态跃迁或广告/验证流程，判定重启未生效",
                    "ERROR",
                )
                return False

            log(f"等待重启状态跃迁（当前仍为 running，已等待 {elapsed_poll:.1f}s）...")
            time.sleep(poll_sleep)
            continue

        if status in ("stopping", "offline", "stopped", "starting"):
            confirmed_activity = True

        if status == "stopping":
            if stopping_since is None:
                stopping_since = time.time()
            stop_elapsed = int(time.time() - stopping_since)
            log(f"当前状态: stopping（已持续 {stop_elapsed}s），{poll_sleep}s 后重试...")

            if stop_elapsed >= kill_threshold and kill_attempts == 0:
                log(f"⚠️ stopping 已达 {stop_elapsed}s，主动触发强制终止 (Kill)...", "WARN")
                if not is_console_url(safe_get_current_url(sb), identifier):
                    safe_open(sb, console_url, reconnect_time=1.2)
                    _wait_console_interactive(sb, timeout=3.5)
                block_ads_modals(sb)
                try_click_kill_button(sb, identifier)
                kill_attempts += 1
            elif stop_elapsed >= (kill_threshold + 30) and kill_attempts == 1:
                log("⚠️ stopping 仍未结束，刷新控制台再次发送 Kill...", "WARN")
                safe_open(sb, console_url, reconnect_time=1.2)
                _wait_console_interactive(sb, timeout=3.5)
                block_ads_modals(sb)
                try_click_kill_button(sb, identifier)
                kill_attempts += 1

        elif status in ("offline", "stopped"):
            stopping_since = None
            if offline_start_attempts < 2:
                offline_start_attempts += 1
                log(f"ℹ️ 服务器状态为 {status}，立即执行第 {offline_start_attempts} 次 Start 拉起...")
                if not is_console_url(safe_get_current_url(sb), identifier):
                    safe_open(sb, console_url, reconnect_time=1.2)
                    _wait_console_interactive(sb, timeout=3.5)
                else:
                    time.sleep(0.6)
                block_ads_modals(sb)

                started = try_click_power_button(sb, prefer_action="start", identifier=identifier)
                if not started:
                    safe_open(sb, console_url, reconnect_time=1.2)
                    _wait_console_interactive(sb, timeout=3.5)
                    block_ads_modals(sb)
                    started = try_click_power_button(sb, prefer_action="start", identifier=identifier)

                if started:
                    handle_post_power_gates(sb, identifier, console_url, prev_state="offline", max_gate_wait=4.5)
                    deadline = max(deadline, time.time() + 60)
            else:
                log(f"当前状态: {status}，{poll_sleep}s 后重试...")

        else:
            stopping_since = None
            if status == "starting" and (deadline - time.time() < 20):
                deadline = min(start_poll + POLL_TIMEOUT_SECONDS + 35, time.time() + 30)
            log(f"当前状态: {status or '未知'}，{poll_sleep}s 后重试...")

        time.sleep(poll_sleep)

    final_status = get_server_state(sb, identifier)
    if final_status and "running" in final_status and confirmed_activity:
        log(f"✅ 最终检查成功: {safe_id} 状态: {final_status}")
        return True

    log(f"❌ 轮询超时或重启未生效，最终状态: {final_status or '未知'}", "ERROR")
    return False


# ====================== 独立单账号执行 ======================
def _start_account_proxy(
    mgr: SingBoxManager,
    proxy_uris: List[str],
    start_idx: int,
    avoid_ip: str = "",
    avoid_ip_future: Optional[Future] = None,
) -> bool:
    """在账号专属节点列表中尝试启动可用节点（支持多备用节点轮换）"""
    if not proxy_uris:
        return False
    total = len(proxy_uris)
    for offset in range(total):
        idx = (start_idx + offset) % total
        if total > 1:
            log(f"尝试账号 {mgr.slot} 专属节点 {idx + 1}/{total}...")
        if mgr.start(proxy_uris[idx], avoid_ip=avoid_ip, avoid_ip_future=avoid_ip_future):
            return True
    return False


def process_account(
    task: AccountTask,
    tg_token: str,
    tg_chat: str,
    require_proxy: bool,
    native_ip_future: Optional[Future] = None,
) -> bool:
    account_start = time.time()
    res_w, res_h = get_slot_resolution(task.slot)
    log(f"{'='*55}")
    log(
        f"开始独立处理账号 #{task.slot} | {mask_email(task.email)} | "
        f"专属节点数: {len(task.proxy_uris)} | 窗口指纹: {res_w}x{res_h}"
    )
    log(f"{'='*55}")

    if not task.proxy_uris:
        if require_proxy:
            msg = (
                f"❌ 账号 #{task.slot} ({mask_email(task.email)}) 未配置专属代理节点 (PROXY_{task.slot})，"
                f"为防直连触发风控已中止执行。"
            )
            log(msg, "ERROR")
            send_tg_message(tg_token, tg_chat, f"{msg}\n\nWispbyte Auto Restart")
            return False
        log(f"账号 #{task.slot} 未配置代理且 REQUIRE_PROXY=false，将以直连模式运行", "WARN")

    use_xvfb = _can_use_xvfb()
    if use_xvfb:
        log(f"启用虚拟显示器 (Xvfb) GUI 模式 ({res_w}x{res_h})")

    sb_mgr = SingBoxManager(slot=task.slot)
    last_fail_shot = ""
    attempts = max(MAX_LOGIN_ATTEMPTS, len(task.proxy_uris)) if task.proxy_uris else MAX_LOGIN_ATTEMPTS
    orig_tz = os.environ.get("TZ")
    tg_threads: List[threading.Thread] = []

    try:
        for attempt in range(1, attempts + 1):
            proxy_arg: Optional[str] = None

            if task.proxy_uris:
                if not _start_account_proxy(
                    sb_mgr,
                    task.proxy_uris,
                    attempt - 1,
                    avoid_ip_future=native_ip_future,
                ):
                    if require_proxy:
                        err = (
                            f"❌ 账号 #{task.slot} 专属 sing-box 代理节点全部不可用（或无法连通 Turnstile），"
                            f"已拒绝回退直连以防风控。"
                        )
                        log(err, "ERROR")
                        send_tg_message(
                            tg_token,
                            tg_chat,
                            f"{err}\n账号: {mask_email(task.email)}\n\nWispbyte Auto Restart",
                        )
                        return False
                    log("所有代理节点不可用，因 REQUIRE_PROXY=false 回退直连模式", "WARN")
                else:
                    proxy_arg = sb_mgr.chrome_proxy_arg

            # 将浏览器原生时区同步为代理出口 IP 所在时区
            if sb_mgr.timezone:
                os.environ["TZ"] = sb_mgr.timezone
                log(f"🕒 已同步浏览器时区至代理所在地: {sb_mgr.timezone}")
            elif orig_tz is not None:
                os.environ["TZ"] = orig_tz
            else:
                os.environ.pop("TZ", None)

            user_data_dir = tempfile.mkdtemp(prefix=f"wisp_acc{task.slot}_try{attempt}_")
            sb_kwargs: Dict[str, Any] = dict(
                uc=True,
                test=True,
                locale="en",
                user_data_dir=user_data_dir,
                window_size=f"{res_w},{res_h}",
                chromium_arg="--disable-quic,--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            )
            if proxy_arg:
                sb_kwargs["proxy"] = proxy_arg
            if use_xvfb:
                sb_kwargs["xvfb"] = True
                sb_kwargs["xvfb_metrics"] = f"{res_w},{res_h}"
            else:
                sb_kwargs["headed"] = False

            try:
                with SB(**sb_kwargs) as sb:
                    login_res = login(sb, task.email, task.password)
                    if login_res != "ok":
                        last_fail_shot = take_screenshot(sb, task.slot, f"login-fail-try{attempt}")
                        if login_res == "fatal_auth":
                            send_tg_photo(
                                tg_token,
                                tg_chat,
                                last_fail_shot,
                                (
                                    f"❌ 登录凭据错误或账号受限（已中止重试以防锁号）\n"
                                    f"账号 #{task.slot}: {mask_email(task.email)}\n"
                                    f"代理协议: {sb_mgr.protocol or 'direct'}\n\n"
                                    f"Wispbyte Auto Restart"
                                ),
                            )
                            return False
                        if attempt < attempts:
                            log(f"🔄 账号 #{task.slot} 第 {attempt}/{attempts} 次登录失败，准备重试...", "WARN")
                            continue
                        send_tg_photo(
                            tg_token,
                            tg_chat,
                            last_fail_shot,
                            (
                                f"❌ 登录失败（已重试 {attempts} 次）\n"
                                f"账号 #{task.slot}: {mask_email(task.email)}\n"
                                f"代理协议: {sb_mgr.protocol or 'direct'}\n\n"
                                f"Wispbyte Auto Restart"
                            ),
                        )
                        return False

                    servers = get_servers(sb)
                    if not servers:
                        screenshot = take_screenshot(sb, task.slot, "no-server")
                        send_tg_photo(
                            tg_token,
                            tg_chat,
                            screenshot,
                            f"❌ 未找到服务器\n账号 #{task.slot}: {mask_email(task.email)}\n\nWispbyte Auto Restart",
                        )
                        return False

                    all_ok = True
                    exit_label = (
                        f"{sb_mgr.protocol} ({sb_mgr.country_code or '?'} / {mask_ip(sb_mgr.exit_ip)})"
                        if sb_mgr.protocol
                        else "direct"
                    )
                    for si, server_id in enumerate(servers, start=1):
                        success = restart_server(sb, server_id)
                        all_ok = all_ok and success
                        suffix = f"done-{si}" if len(servers) > 1 else "done"
                        screenshot = take_screenshot(sb, task.slot, suffix)
                        status_icon = "✅" if success else "❌"
                        status_text = "重启成功" if success else "重启失败"
                        caption = (
                            f"{status_icon} {status_text}\n\n"
                            f"账号 #{task.slot}: {mask_email(task.email)}\n"
                            f"服务器: {server_id}\n"
                            f"出口节点: {exit_label}\n"
                            f"耗时: {time.time() - account_start:.1f}s\n\n"
                            f"Wispbyte Auto Restart"
                        )
                        t = _spawn_tg_photo(tg_token, tg_chat, screenshot, caption)
                        if t is not None:
                            tg_threads.append(t)

                    log(f"⏱️ 账号 #{task.slot} 保活流程总耗时: {time.time() - account_start:.1f}s")
                    return all_ok

            except Exception as e:
                log(f"账号 #{task.slot} 第 {attempt} 次执行异常: {e}", "ERROR")
                if attempt >= attempts:
                    send_tg_photo(
                        tg_token,
                        tg_chat,
                        last_fail_shot,
                        (
                            f"❌ 脚本异常\n"
                            f"账号 #{task.slot}: {mask_email(task.email)}\n"
                            f"信息: {str(e)[:200]}\n\n"
                            f"Wispbyte Auto Restart"
                        ),
                    )
                    return False
            finally:
                shutil.rmtree(user_data_dir, ignore_errors=True)
                # 多备用节点时切换下一节点；单节点重试保持代理存活以节省重启耗时
                if len(task.proxy_uris) > 1 or attempt >= attempts:
                    sb_mgr.stop()
    finally:
        for t in tg_threads:
            t.join(timeout=20)
        sb_mgr.stop()
        if orig_tz is not None:
            os.environ["TZ"] = orig_tz
        else:
            os.environ.pop("TZ", None)

    return False


# ====================== 账号与专属代理加载 ======================
def _split_proxy_lines(raw: str) -> List[str]:
    if not raw or not raw.strip():
        return []
    text = raw.strip()
    if text.startswith("{"):
        return [text]
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _parse_positional_pool(raw: str) -> List[str]:
    if not raw or not raw.strip():
        return []
    text = raw.strip()
    if text.startswith("{"):
        return [text]
    out: List[str] = []
    for line in raw.splitlines():
        s = line.strip()
        out.append("" if (not s or s.startswith("#")) else s)
    return out


def load_account_tasks() -> List[AccountTask]:
    pool_lines = _parse_positional_pool(os.environ.get("PROXIES", ""))
    only_slot_raw = os.environ.get("ACCOUNT_SLOT", "").strip()
    slots_to_scan = [int(only_slot_raw)] if only_slot_raw.isdigit() else list(range(1, 11))

    tasks: List[AccountTask] = []
    for slot in slots_to_scan:
        raw = ""
        if only_slot_raw.isdigit() and int(only_slot_raw) == slot:
            raw = os.environ.get("CURRENT_ACCOUNT", "").strip()
        if not raw:
            raw = os.environ.get(f"WISPBYTE_{slot}", "").strip()
        if not raw:
            continue

        parts = raw.split("-----", 2)
        if len(parts) < 2:
            log(f"WISPBYTE_{slot} 格式错误，期望 '邮箱-----密码'", "WARN")
            continue

        email = parts[0].strip()
        password = parts[1].strip()
        inline_proxy = parts[2].strip() if len(parts) >= 3 else ""

        if not email or not password:
            log(f"WISPBYTE_{slot} 邮箱或密码为空，跳过", "WARN")
            continue

        proxy_raw = ""
        if only_slot_raw.isdigit() and int(only_slot_raw) == slot:
            proxy_raw = os.environ.get("CURRENT_PROXY", "").strip()
        if not proxy_raw:
            proxy_raw = os.environ.get(f"PROXY_{slot}", "").strip()

        proxy_uris = _split_proxy_lines(proxy_raw)
        if not proxy_uris and inline_proxy:
            proxy_uris = _split_proxy_lines(inline_proxy)
        if not proxy_uris and 0 <= (slot - 1) < len(pool_lines) and pool_lines[slot - 1]:
            proxy_uris = [pool_lines[slot - 1]]

        tasks.append(AccountTask(slot=slot, email=email, password=password, proxy_uris=proxy_uris))
        log(f"加载账号 WISPBYTE_{slot}: {mask_email(email)}（已绑定 {len(proxy_uris)} 个专属代理节点）")

    return tasks


def main():
    tg_token = os.environ.get("TG_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TG_CHAT_ID", "").strip()
    if not tg_token or not tg_chat:
        log("缺少 TG_BOT_TOKEN 或 TG_CHAT_ID，通知功能将不可用", "WARN")

    require_proxy = _parse_bool_param(os.environ.get("REQUIRE_PROXY", "true"))
    total_slots = _parse_int_prefix(os.environ.get("TOTAL_SLOTS", "0")) or 0
    explicit_jitter = _parse_bool_param(os.environ.get("EXPLICIT_JITTER", "false"))
    jitter_max = _parse_int_prefix(os.environ.get("JITTER_MAX_SECONDS", "0")) or 0

    tasks = load_account_tasks()
    _sanitize_sensitive_env()

    if not tasks:
        log("未找到任何有效账号，请检查 Secrets 设置", "ERROR")
        sys.exit(1)

    # 后台异步探测 Runner 原生 IP，零额外等待
    bg_pool = ThreadPoolExecutor(max_workers=1)
    native_ip_future = bg_pool.submit(get_current_ip, 4)

    try:
        # 仅在多账号并发或用户显式指定时执行防关联启动抖动，单账号直接 0 秒跳过
        if jitter_max > 0 and (explicit_jitter or total_slots != 1):
            delay = random.randint(5, max(5, jitter_max))
            log(f"防关联随机启动延迟: 等待 {delay} 秒...")
            time.sleep(delay)

        all_success = True
        for task in tasks:
            ok = process_account(
                task=task,
                tg_token=tg_token,
                tg_chat=tg_chat,
                require_proxy=require_proxy,
                native_ip_future=native_ip_future,
            )
            all_success = all_success and ok

        log("当前任务处理完毕")
        if not all_success:
            sys.exit(1)
    finally:
        bg_pool.shutdown(wait=False)


if __name__ == "__main__":
    main()
