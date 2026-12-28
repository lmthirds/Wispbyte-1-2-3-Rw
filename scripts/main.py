#!/usr/bin/env python3

import os
import sys
import time
import json
import shutil
import logging
import tempfile
import subprocess
from pathlib import Path
from datetime import datetime
from urllib.parse import urlparse
from typing import List, Tuple, Optional

import requests
from seleniumbase import SB

# ====================== 配置 ======================
LOGIN_URL = "https://wispbyte.com/client"
DASHBOARD_URL = "https://wispbyte.com/client/dashboard"
CONSOLE_URL_TEMPLATE = "https://wispbyte.com/client/servers/{identifier}/console"
REWARD_VIDEO_URL = "https://wispbyte.com/client/reward-video"
TURNSTILE_API_URL = "https://challenges.cloudflare.com/turnstile/v0/api.js"

WARP_PROXY_PORT = 40000
WARP_PROXY_URL = f"socks5://127.0.0.1:{WARP_PROXY_PORT}"

MAX_LOGIN_ATTEMPTS = 3
POLL_TIMEOUT_SECONDS = 150
POLL_INTERVAL_SECONDS = 3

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


# ====================== 工具函数 ======================
def mask_email(email: str) -> str:
    if '@' not in email:
        return email[:1] + "***"
    local, domain = email.split('@', 1)
    masked_local = local[:1] + "***" if local else "***"
    if '.' in domain:
        parts = domain.split('.')
        tld = parts[-1]
        first_char = domain[0]
        masked_domain = f"{first_char}***.{tld}"
    else:
        masked_domain = domain[:1] + "***"
    return f"{masked_local}@{masked_domain}"


def mask_server_id(identifier: str) -> str:
    if not identifier:
        return "***"
    if len(identifier) <= 4:
        return "***"
    return identifier[:2] + "***" + identifier[-2:]


def log(msg: str, level: str = "INFO"):
    prefix = {"INFO": "[INFO]", "WARN": "[WARN]", "ERROR": "[ERROR]"}.get(level, "[INFO]")
    logger.info(f"{prefix} {msg}")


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
    """检测当前 Linux 环境是否具备 Xvfb + PyAutoGUI/Tkinter GUI 点击条件"""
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
    """确保 UC + Xvfb 模式下 chromedriver 处于连接存活状态，防止 Connection refused"""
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
    """安全获取当前 URL（自动处理 UC 断连）"""
    ensure_driver_connected(sb)
    try:
        return sb.get_current_url()
    except Exception:
        ensure_driver_connected(sb)
        try:
            return sb.driver.current_url
        except Exception:
            return ""


def safe_open(sb, url: str, reconnect_time: float = 2.5):
    """在 UC + Xvfb 模式下安全导航到目标 URL，并强制重连 chromedriver"""
    try:
        sb.uc_open_with_reconnect(url, reconnect_time=reconnect_time)
    except Exception as e:
        log(f"uc_open_with_reconnect 异常 ({e})，尝试重连后常规打开...", "WARN")
        ensure_driver_connected(sb)
        try:
            sb.driver.get(url)
            time.sleep(reconnect_time)
        except Exception as e2:
            log(f"常规打开 URL 异常: {e2}", "WARN")
    ensure_driver_connected(sb)


def get_current_ip(timeout: int = 4, use_proxy: bool = False) -> str:
    """快速获取当前出口公网 IP（支持检测 WARP SOCKS5 代理出口）"""
    if use_proxy:
        for api in ("https://api.ipify.org", "https://icanhazip.com"):
            try:
                res = subprocess.run(
                    ["curl", "-fsS", "--max-time", str(timeout), "-x", f"socks5h://127.0.0.1:{WARP_PROXY_PORT}", api],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=timeout + 2,
                    check=False,
                )
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip()
            except Exception:
                continue
        return ""

    for api in ("https://api.ipify.org", "https://icanhazip.com", "https://ifconfig.me/ip"):
        try:
            resp = requests.get(api, timeout=timeout)
            if resp.status_code == 200 and resp.text.strip():
                return resp.text.strip()
        except Exception:
            continue
    return ""


def check_turnstile_via_proxy(timeout: int = 5) -> bool:
    """通过 curl 检测 WARP SOCKS5 代理能否正常拉取 Turnstile 脚本"""
    try:
        res = subprocess.run(
            ["curl", "-fsS", "--max-time", str(timeout), "-x", f"socks5h://127.0.0.1:{WARP_PROXY_PORT}", TURNSTILE_API_URL],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout + 2,
            check=False,
        )
        return res.returncode == 0 and len(res.stdout) > 100
    except Exception:
        return False


def send_tg_photo(token: str, chat_id: str, photo_path: str, caption: str):
    if not token or not chat_id:
        return
    if not photo_path or not os.path.exists(photo_path):
        log(f"截图文件不存在: {photo_path}", "WARN")
        return
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    try:
        with open(photo_path, "rb") as f:
            resp = requests.post(
                url,
                data={"chat_id": chat_id, "caption": caption},
                files={"photo": f},
                timeout=25
            )
        resp.raise_for_status()
        log("Telegram 图片通知发送成功")
    except Exception as e:
        log(f"Telegram 通知异常: {e}", "ERROR")


def _safe_warp_cmd(args: List[str], timeout: int = 10) -> bool:
    """带超时与非交互保护的 warp-cli 调用"""
    try:
        res = subprocess.run(
            ["sudo", "warp-cli", "--accept-tos"] + args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False
        )
        return res.returncode == 0
    except subprocess.TimeoutExpired:
        log(f"warp-cli {' '.join(args)} 超时 ({timeout}s)，跳过...", "WARN")
        return False
    except Exception as e:
        log(f"warp-cli {' '.join(args)} 异常: {e}", "WARN")
        return False


def restart_warp_proxy(avoid_ip: str = "") -> Optional[str]:
    """
    以本地 SOCKS5 代理模式启动/重置 WARP（避免全局 TUN 网卡干扰 Chrome 加载 Turnstile）。
    成功返回代理地址 'socks5://127.0.0.1:40000'，失败返回 None（回退直连）。
    """
    log("正在以 SOCKS5 代理模式重置 WARP...")
    _safe_warp_cmd(["disconnect"], timeout=8)
    time.sleep(0.4)

    _safe_warp_cmd(["registration", "delete"], timeout=8)
    time.sleep(0.4)

    if not _safe_warp_cmd(["registration", "new"], timeout=12):
        log("注册新 WARP 节点失败，尝试重启 warp-svc 服务...", "WARN")
        try:
            subprocess.run(
                ["sudo", "systemctl", "restart", "warp-svc"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
                check=False
            )
            time.sleep(2)
            _safe_warp_cmd(["registration", "new"], timeout=12)
        except Exception:
            pass

    _safe_warp_cmd(["mode", "proxy"], timeout=8)
    _safe_warp_cmd(["proxy", "port", str(WARP_PROXY_PORT)], timeout=8)
    time.sleep(0.3)
    _safe_warp_cmd(["connect"], timeout=10)

    new_ip = ""
    for _ in range(6):
        time.sleep(1.5)
        ip = get_current_ip(timeout=4, use_proxy=True)
        if ip:
            new_ip = ip
            if not avoid_ip or new_ip != avoid_ip:
                break

    if new_ip and check_turnstile_via_proxy(timeout=5):
        log(f"✅ WARP SOCKS5 代理就绪 ({WARP_PROXY_URL})，出口 IP: {new_ip}")
        return WARP_PROXY_URL

    log("WARP SOCKS5 代理不可用或无法连通 Turnstile，本次回退直连模式", "WARN")
    _safe_warp_cmd(["disconnect"], timeout=8)
    return None


def take_screenshot(sb, account_index: int, suffix: str) -> str:
    timestamp = datetime.now().strftime("%H%M%S")
    filename = f"acc{account_index}-{suffix}-{timestamp}.png"
    filepath = str(OUTPUT_DIR / filename)
    try:
        if hasattr(sb, "cdp") and sb.is_cdp_swap_needed():
            sb.cdp.save_screenshot(filepath)
        else:
            ensure_driver_connected(sb)
            sb.save_screenshot(filepath)
        log(f"📸 截图保存: {filepath}")
        return filepath
    except Exception:
        try:
            ensure_driver_connected(sb)
            sb.save_screenshot(filepath)
            log(f"📸 截图保存: {filepath}")
            return filepath
        except Exception as e:
            log(f"截图失败: {e}", "WARN")
            return ""


# ====================== 广告弹窗、宣传弹窗与停机通知遮罩清理 ======================
def block_ads_modals(sb):
    """
    屏蔽干扰性弹窗，并自动点击关闭：
    - Cookie 隐私遮罩 (#qc-cmp2-container)
    - 新手引导 (Skip / 跳过)
    - 活动宣传弹窗如 Fallen Star (Not now)
    - 系统停机通知弹窗如 Server Stopped due to high CPU (Got it)
    （严禁触碰 .wisp-start-captcha-modal 验证弹窗）
    """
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
            time.sleep(0.4)
    except Exception as e:
        log(f"清理弹窗遮罩异常: {e}", "WARN")


# ====================== Turnstile 处理 ======================
def check_turnstile_solved(sb) -> bool:
    """检查当前页面/弹窗中的 Turnstile 是否已完成（标准 WebDriver 模式）"""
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


def _cdp_check_turnstile_solved(sb) -> bool:
    """在 CDP Mode 下检查 Turnstile 是否已通过（不重连 chromedriver）"""
    try:
        return bool(sb.cdp.evaluate('''
            (() => {
                const inputs = document.querySelectorAll('input[name="cf-turnstile-response"]');
                for (const inp of inputs) {
                    if (inp.value && inp.value.length > 20) return true;
                }
                const iframe = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
                if (iframe && iframe.getAttribute("data-state") === "solved") return true;
                const success = document.getElementById('success');
                return !!(success && getComputedStyle(success).display !== 'none');
            })()
        '''))
    except Exception:
        return False


def _cdp_center_turnstile(sb):
    """在 CDP Mode 下将 Turnstile 区域滚至视口中央"""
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


def _cdp_wait_and_solve_turnstile(sb, timeout: int = 36) -> bool:
    """在 CDP Mode 下处理登录页 Turnstile，点击后静默等待校验完成"""
    log("等待 Turnstile 验证 (CDP Mode)...")
    _cdp_center_turnstile(sb)
    time.sleep(2.5)

    start = time.time()
    max_clicks = 4
    clicks = 0

    while time.time() - start < timeout:
        if _cdp_check_turnstile_solved(sb):
            log("✅ Turnstile 验证成功 (CDP Mode)")
            return True

        if clicks < max_clicks:
            _cdp_center_turnstile(sb)
            clicks += 1
            log(f"触发 Turnstile 验证 (CDP 第 {clicks}/{max_clicks} 次)")
            try:
                if hasattr(sb.cdp, "solve_captcha"):
                    sb.cdp.solve_captcha()
                elif hasattr(sb.cdp, "gui_click_captcha"):
                    sb.cdp.gui_click_captcha()
                else:
                    sb.uc_gui_click_captcha()
            except Exception as e:
                log(f"CDP 点击 Turnstile 异常: {e}", "WARN")
            # 静默等待 5 秒让 Cloudflare 完成后台校验
            time.sleep(5.0)
        else:
            time.sleep(1.5)

    if _cdp_check_turnstile_solved(sb):
        log("✅ Turnstile 验证成功 (CDP Mode)")
        return True

    log("⏰ Turnstile 验证超时 (CDP Mode)", "WARN")
    return False


def _center_turnstile_widget(sb):
    """将 Turnstile 容器滚动到视口中央并移出输入框焦点"""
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
    """检查启动/重启时的 .wisp-start-captcha-modal 是否正处于显示状态"""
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


def handle_restart_turnstile_modal(sb, wait_appear: float = 4.0, timeout: int = 75) -> bool:
    """处理点击 Start/Restart 后弹出的 CF Turnstile 验证弹窗"""
    start = time.time()
    modal_appeared = False

    while time.time() - start < wait_appear:
        if is_start_captcha_modal_visible(sb):
            modal_appeared = True
            log("CF Turnstile 弹窗已出现")
            break
        time.sleep(0.5)

    if not modal_appeared:
        return True

    last_click = 0.0
    while time.time() - start < timeout:
        try:
            if not is_start_captcha_modal_visible(sb):
                log("✅ CF Turnstile 弹窗已关闭，验证完成")
                return True

            if check_turnstile_solved(sb):
                log("弹窗内 Turnstile 已通过，等待弹窗关闭...")
                for _ in range(16):
                    if not is_start_captcha_modal_visible(sb):
                        log("✅ 弹窗已自动关闭")
                        return True
                    time.sleep(0.5)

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
                    time.sleep(1)
                except Exception:
                    pass
                return True

            now = time.time()
            if now - last_click >= 5.5:
                _center_turnstile_widget(sb)
                try:
                    sb.uc_gui_click_captcha()
                    time.sleep(4.5)
                    ensure_driver_connected(sb)
                    last_click = time.time()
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
                        last_click = time.time()
                        log("CF弹窗内点击 Turnstile (JS)")
                    except Exception as e:
                        last_click = time.time()
                        log(f"CF弹窗 Turnstile 点击失败: {e}", "WARN")

        except Exception as e:
            log(f"CF Turnstile 弹窗处理异常: {e}", "WARN")

        time.sleep(0.8)

    if not is_start_captcha_modal_visible(sb) or check_turnstile_solved(sb):
        return True

    log("CF Turnstile 弹窗处理超时", "WARN")
    return False


# ====================== 登录流程 (CDP Mode) ======================
def _cdp_find_visible_selector(sb, selectors: List[str], timeout: float = 12.0) -> Optional[str]:
    start = time.time()
    while time.time() - start < timeout:
        for sel in selectors:
            try:
                if sb.cdp.is_element_visible(sel):
                    return sel
            except Exception:
                continue
        time.sleep(0.4)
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


def login(sb, email: str, password: str) -> bool:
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
    time.sleep(3.5)

    try:
        if "/dashboard" in sb.cdp.get_current_url():
            log("✅ 当前会话已处于仪表盘")
            sb.reconnect()
            block_ads_modals(sb)
            return True
    except Exception:
        pass

    email_sel = _cdp_find_visible_selector(sb, EMAIL_SELECTORS, timeout=14.0)
    if not email_sel:
        log("首次加载未出现登录框，刷新一次...", "WARN")
        sb.cdp.open(LOGIN_URL)
        time.sleep(4.0)
        email_sel = _cdp_find_visible_selector(sb, EMAIL_SELECTORS, timeout=10.0)

    if not email_sel:
        log("未找到邮箱输入框", "ERROR")
        return False

    pwd_sel = _cdp_find_visible_selector(sb, PASSWORD_SELECTORS, timeout=6.0)
    if not pwd_sel:
        log("未找到密码输入框", "ERROR")
        return False

    log(f"✅ 找到登录表单 (email={email_sel}, password={pwd_sel})")
    sb.cdp.click(email_sel)
    sb.cdp.type(email_sel, email)
    time.sleep(0.3)
    sb.cdp.click(pwd_sel)
    sb.cdp.type(pwd_sel, password)
    time.sleep(0.4)

    if not _cdp_wait_and_solve_turnstile(sb, timeout=36):
        log("当前出口登录页 Turnstile 未通过", "WARN")
        return False

    log("提交登录...")
    if not _cdp_click_login_submit(sb, pwd_sel):
        log("提交登录按钮点击失败", "WARN")
        return False

    log("等待跳转到仪表盘...")
    redirected = False
    for _ in range(36):
        try:
            cur_url = sb.cdp.get_current_url()
            if "/dashboard" in cur_url or "/client/dashboard" in cur_url:
                redirected = True
                break
        except Exception:
            pass
        time.sleep(0.5)

    if not redirected:
        log("提交后未成功跳转到仪表盘", "WARN")
        return False

    # 登录完成后重连 WebDriver，交回后续控制台操作
    sb.reconnect()
    ensure_driver_connected(sb)
    block_ads_modals(sb)
    log("✅ 登录成功并进入仪表盘")
    return True


# ====================== 服务器 API 状态查询 ======================
def get_servers(sb) -> List[str]:
    log("通过 fetch 请求服务器列表...")
    ensure_driver_connected(sb)
    try:
        result = sb.execute_async_script('''
            var callback = arguments[arguments.length - 1];
            var ctrl = new AbortController();
            var timer = setTimeout(function() { ctrl.abort(); }, 8000);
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
    """查询单台服务器当前的 current_state (running / starting / stopping / offline)"""
    ensure_driver_connected(sb)
    try:
        state = sb.execute_async_script(f'''
            var callback = arguments[arguments.length - 1];
            var serverId = {json.dumps(identifier)};
            var ctrl = new AbortController();
            var timer = setTimeout(function() {{ ctrl.abort(); }}, 8000);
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
        return 'unknown'

    if is_ad_or_reward_url(current_url):
        return 'reward'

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
        return 'console'

    return 'unknown'


def _dismiss_alert_if_present(sb) -> bool:
    ensure_driver_connected(sb)
    try:
        alert = sb.driver.switch_to.alert
        alert_text = alert.text
        log(f"发现 Alert/Confirm 弹窗: {alert_text[:100]}")
        alert.accept()
        log("✅ Alert/Confirm 弹窗已确认关闭")
        time.sleep(0.5)
        return True
    except Exception:
        return False


def _accept_confirm_modals(sb) -> bool:
    """确认页面内可能弹出的二次确认对话框（如强制终止 Kill 确认框）"""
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
        time.sleep(2)
        return True
    except Exception as e:
        log(f"点击 'Check again' 失败: {e}", "WARN")
        return False


def _wait_for_reward_btn_ready(sb, timeout: int = 90) -> bool:
    log(f"等待广告视频加载就绪（最长 {timeout}s）...")
    start = time.time()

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

            if result and result.get('ready'):
                log("✅ 广告已就绪，Watch ad 按钮可点击")
                return True
            elif elapsed > 0 and elapsed % 12 == 0:
                reason = result.get('reason', '?') if result else '?'
                status_text = result.get('statusText', '') if result else ''
                log(f"广告加载中... [{elapsed}s] reason={reason} status='{status_text[:60]}'")

        except Exception:
            pass

        time.sleep(1)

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
                time.sleep(0.5)
                return True
        except Exception as e:
            log(f"广告按钮点击方式{i}失败: {e}", "WARN")

    log("❌ 所有广告按钮点击方式均失败", "ERROR")
    return False


def _wait_for_ad_completion(sb, identifier: str, timeout: int = 300) -> bool:
    safe_id = mask_server_id(identifier)
    log(f"广告开始播放，等待完成（最长 {timeout}s）: {safe_id}")
    start = time.time()

    while time.time() - start < timeout:
        elapsed = int(time.time() - start)
        try:
            if _dismiss_alert_if_present(sb):
                log(f"✅ 广告播放期间处理了 Alert 弹窗: {safe_id}")
                time.sleep(1.5)

            current_url = safe_get_current_url(sb)

            if "rewardDone=1" in current_url:
                log(f"✅ 广告完成 [rewardDone=1]: {safe_id}")
                time.sleep(1.5)
                return True

            if is_console_url(current_url, identifier):
                log(f"✅ 广告完成 [已跳转回控制台]: {safe_id}")
                time.sleep(1)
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
                if status_info and status_info.get('visible'):
                    text = status_info.get('text', '').lower()
                    if any(kw in text for kw in ['starting', 'saving', 'returning', 'session', 'complete', 'redirect']):
                        log(f"✅ 广告完成 [embedStatus='{text[:50]}']: {safe_id}")
                        for _ in range(20):
                            if is_console_url(safe_get_current_url(sb), identifier):
                                log("✅ 已自动跳转回控制台")
                                break
                            time.sleep(0.5)
                        return True
            except Exception:
                pass

            if not is_ad_or_reward_url(current_url) and elapsed > 8:
                situation = _get_page_situation(sb, identifier)
                if situation not in ('reward', 'adblocker', 'unknown'):
                    log(f"✅ 广告完成 [页面已跳转到: {current_url[:80]}]: {safe_id}")
                    return True

            if elapsed > 0 and elapsed % 15 == 0:
                path_only = urlparse(current_url).path
                log(f"正在观看广告... [{elapsed}s] 当前路径={path_only}")

        except Exception as e:
            log(f"广告完成检测异常: {e}", "WARN")

        time.sleep(1.5)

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
        return True

    if _dismiss_alert_if_present(sb):
        return True

    if not _click_watch_ad_btn(sb):
        return True

    _wait_for_ad_completion(sb, identifier, timeout=300)
    _dismiss_alert_if_present(sb)
    log(f"广告流程结束: {safe_id}")
    return True


def handle_post_power_gates(
    sb,
    identifier: str,
    console_url: str,
    prev_state: Optional[str] = None,
    max_gate_wait: float = 6.0
) -> bool:
    """快速检测点击 Start / Restart 后的前置关卡（激励广告页 / Alert / CF Turnstile 弹窗）"""
    safe_id = mask_server_id(identifier)
    start = time.time()
    entered_ad = False
    last_state_check = 0.0

    while time.time() - start < max_gate_wait:
        if _dismiss_alert_if_present(sb):
            log("✅ 已处理无广告 Alert 弹窗")
            break

        situation = _get_page_situation(sb, identifier)

        if situation == 'reward':
            entered_ad = True
            _execute_reward_ad_watch(sb, identifier)
            break

        if situation == 'adblocker':
            _handle_adblocker_page(sb)
            continue

        if situation == 'captcha_modal':
            log("检测到 CF Turnstile 验证弹窗，开始验证...")
            handle_restart_turnstile_modal(sb, wait_appear=1.0, timeout=75)
            block_ads_modals(sb)
            return True

        now = time.time()
        if situation == 'console' and (now - start >= 1.5) and (now - last_state_check >= 1.5):
            last_state_check = now
            cur_state = get_server_state(sb, identifier)
            if cur_state in ('starting', 'stopping') or (prev_state in ('offline', 'stopped') and cur_state == 'running'):
                log(f"⚡ 服务器后端状态已响应 ({cur_state})，直接进入状态监控: {safe_id}")
                block_ads_modals(sb)
                return True

        time.sleep(0.5)

    _dismiss_alert_if_present(sb)

    current_url = safe_get_current_url(sb)
    if not is_console_url(current_url, identifier) or is_ad_or_reward_url(current_url):
        log(f"返回控制台页面: {safe_id}")
        safe_open(sb, console_url, reconnect_time=2.5)
        _wait_console_interactive(sb, timeout=4.0)

    block_ads_modals(sb)

    if entered_ad:
        handle_restart_turnstile_modal(sb, wait_appear=6.0, timeout=75)
    elif is_start_captcha_modal_visible(sb):
        handle_restart_turnstile_modal(sb, wait_appear=1.0, timeout=75)

    block_ads_modals(sb)
    return True


# ====================== 控制台就绪与电源按钮操作 ======================
def _wait_console_interactive(sb, timeout: float = 5.0):
    """动态等待页面主体与按钮渲染完成"""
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
                time.sleep(0.3)
                return
        except Exception:
            pass
        time.sleep(0.4)


def try_click_power_button(sb, prefer_action: str = "any", identifier: str = "") -> bool:
    """点击启动或重启按钮 (prefer_action: 'start' | 'restart' | 'any')"""
    ensure_driver_connected(sb)
    block_ads_modals(sb)

    start_candidates = [
        ('button#start-btn', 'Start(#start-btn)'),
        ('[data-action="start"]', 'Start(data-action)'),
    ]
    restart_candidates = [
        ('button#restart-btn', 'Restart(#restart-btn)'),
        ('[data-action="restart"]', 'Restart(data-action)'),
    ]

    if prefer_action == "restart":
        ordered = restart_candidates + start_candidates
    elif prefer_action == "start":
        ordered = start_candidates + restart_candidates
    else:
        ordered = start_candidates + restart_candidates

    for btn_sel, btn_name in ordered:
        try:
            if sb.is_element_visible(btn_sel):
                is_disabled = sb.execute_script(
                    f'var b = document.querySelector({json.dumps(btn_sel)}); return !!(b && b.disabled);'
                )
                if not is_disabled:
                    try:
                        sb.click(btn_sel)
                    except Exception:
                        sb.execute_script(
                            f'var b = document.querySelector({json.dumps(btn_sel)}); if (b) b.click();'
                        )
                    log(f"✅ 已点击 {btn_name} 按钮")
                    return True
        except Exception:
            continue

    ensure_driver_connected(sb)
    try:
        res = sb.execute_async_script(f'''
            var done = arguments[arguments.length - 1];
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
                done({{clicked: true, target: pool[0].name, allButtons: debugBtns.slice(0, 20)}});
            }} else {{
                done({{clicked: false, target: null, allButtons: debugBtns.slice(0, 20)}});
            }}
        ''')
        if res and res.get("clicked"):
            log(f"✅ 已通过 DOM 匹配点击电源按钮: {res.get('target')}")
            return True
        else:
            all_btns = res.get("allButtons", []) if isinstance(res, dict) else []
            log(f"当前页面可见可用按钮列表: {all_btns}", "INFO")
    except Exception as e:
        log(f"查找电源按钮异常: {e}", "WARN")

    return False


def try_click_kill_button(sb, identifier: str) -> bool:
    """当容器卡在 stopping 时，主动发送强制终止 (Kill) 信号"""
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
            time.sleep(0.5)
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


# ====================== 重启服务器（提速状态机） ======================
def restart_server(sb, identifier: str) -> bool:
    console_url = CONSOLE_URL_TEMPLATE.format(identifier=identifier)
    safe_id = mask_server_id(identifier)
    log(f"{'─'*40}")
    log(f"重启服务器: {safe_id}")
    log(f"{'─'*40}")

    log(f"导航到控制台: {safe_id}")
    safe_open(sb, console_url, reconnect_time=2.5)
    _wait_console_interactive(sb, timeout=4.0)
    block_ads_modals(sb)

    initial_state = get_server_state(sb, identifier)
    log(f"服务器 {safe_id} 当前初始状态: {initial_state or '未知'}")

    if initial_state not in ("stopping", "starting"):
        prefer = "restart" if initial_state == "running" else "start"
        clicked = try_click_power_button(sb, prefer_action=prefer, identifier=identifier)

        if not clicked:
            time.sleep(2.0)
            block_ads_modals(sb)
            clicked = try_click_power_button(sb, prefer_action=prefer, identifier=identifier)

        if not clicked:
            log("控制台未找到可用按钮，返回仪表盘尝试点击对应服务器的快捷按钮...")
            safe_open(sb, DASHBOARD_URL, reconnect_time=2.5)
            _wait_console_interactive(sb, timeout=4.0)
            block_ads_modals(sb)
            clicked = try_click_power_button(sb, prefer_action=prefer, identifier=identifier)

        if not clicked:
            log("未找到可用的 Start/Restart 按钮", "ERROR")
            return False

        handle_post_power_gates(sb, identifier, console_url, prev_state=initial_state, max_gate_wait=6.0)
    else:
        log(f"服务器已处于过渡状态 ({initial_state})，直接进入状态监控与恢复流程")

    log(f"开始轮询服务器状态（最长 {POLL_TIMEOUT_SECONDS} 秒）: {safe_id}")
    start_poll = time.time()
    deadline = start_poll + POLL_TIMEOUT_SECONDS

    stopping_since: Optional[float] = time.time() if initial_state == "stopping" else None
    kill_threshold = 25.0 if initial_state == "stopping" else 55.0
    kill_attempts = 0
    offline_start_attempts = 0

    while time.time() < deadline:
        status = get_server_state(sb, identifier)

        if status and "running" in status:
            log(f"✅ 服务器 {safe_id} 状态: {status}，重启/续期成功！")
            return True

        if status == "stopping":
            if stopping_since is None:
                stopping_since = time.time()
            stop_elapsed = int(time.time() - stopping_since)
            log(f"当前状态: stopping（已持续 {stop_elapsed}s），{POLL_INTERVAL_SECONDS}s 后重试...")

            if stop_elapsed >= kill_threshold and kill_attempts == 0:
                log(f"⚠️ stopping 已达 {stop_elapsed}s，主动触发强制终止 (Kill)...", "WARN")
                if not is_console_url(safe_get_current_url(sb), identifier):
                    safe_open(sb, console_url, reconnect_time=2.5)
                    _wait_console_interactive(sb, timeout=4.0)
                block_ads_modals(sb)
                try_click_kill_button(sb, identifier)
                kill_attempts += 1
            elif stop_elapsed >= (kill_threshold + 30) and kill_attempts == 1:
                log("⚠️ stopping 仍未结束，刷新控制台再次发送 Kill...", "WARN")
                safe_open(sb, console_url, reconnect_time=2.5)
                _wait_console_interactive(sb, timeout=4.0)
                block_ads_modals(sb)
                try_click_kill_button(sb, identifier)
                kill_attempts += 1

        elif status in ("offline", "stopped"):
            stopping_since = None
            if offline_start_attempts < 2:
                offline_start_attempts += 1
                log(f"ℹ️ 服务器状态为 {status}，立即执行第 {offline_start_attempts} 次 Start 拉起...")
                if not is_console_url(safe_get_current_url(sb), identifier):
                    safe_open(sb, console_url, reconnect_time=2.5)
                    _wait_console_interactive(sb, timeout=4.0)
                else:
                    time.sleep(1.5)
                block_ads_modals(sb)

                started = try_click_power_button(sb, prefer_action="start", identifier=identifier)
                if not started:
                    safe_open(sb, console_url, reconnect_time=2.5)
                    _wait_console_interactive(sb, timeout=4.0)
                    block_ads_modals(sb)
                    started = try_click_power_button(sb, prefer_action="start", identifier=identifier)

                if started:
                    handle_post_power_gates(sb, identifier, console_url, prev_state="offline", max_gate_wait=6.0)
                    deadline = max(deadline, time.time() + 60)
            else:
                log(f"当前状态: {status}，{POLL_INTERVAL_SECONDS}s 后重试...")

        else:
            stopping_since = None
            if status == "starting" and (deadline - time.time() < 20):
                deadline = min(start_poll + POLL_TIMEOUT_SECONDS + 35, time.time() + 30)
            log(f"当前状态: {status or '未知'}，{POLL_INTERVAL_SECONDS}s 后重试...")

        time.sleep(POLL_INTERVAL_SECONDS)

    final_status = get_server_state(sb, identifier)
    if final_status and "running" in final_status:
        log(f"✅ 最终检查成功: {safe_id} 状态: {final_status}")
        return True

    log(f"❌ 轮询超时，最终状态: {final_status or '未知'}", "ERROR")
    return False


# ====================== 账号处理 ======================
def process_account(
    idx: int,
    email: str,
    password: str,
    tg_token: str,
    tg_chat: str,
    initial_runner_ip: str = "",
    initial_proxy: Optional[str] = None
):
    log(f"{'='*50}")
    log(f"开始处理账号 {idx} | {mask_email(email)}")
    log(f"{'='*50}")

    use_xvfb = _can_use_xvfb()
    if use_xvfb:
        log("启用虚拟显示器 (Xvfb) GUI 模式")

    last_fail_shot = ""
    proxy_url = initial_proxy

    for attempt in range(1, MAX_LOGIN_ATTEMPTS + 1):
        if attempt > 1:
            log(f"🔄 账号 {idx} 第 {attempt}/{MAX_LOGIN_ATTEMPTS} 次登录重试，重新获取 WARP SOCKS5 代理...", "WARN")
            proxy_url = restart_warp_proxy(avoid_ip=initial_runner_ip)

        user_data_dir = tempfile.mkdtemp(prefix=f"wisp_usr_{idx}_try{attempt}_")
        sb_kwargs = dict(
            uc=True,
            test=True,
            locale="en",
            user_data_dir=user_data_dir,
            chromium_arg="--disable-quic",
        )
        if proxy_url:
            sb_kwargs["proxy"] = proxy_url
        if use_xvfb:
            sb_kwargs["xvfb"] = True
            sb_kwargs["xvfb_metrics"] = "1920,1080"
        else:
            sb_kwargs["headed"] = False

        try:
            with SB(**sb_kwargs) as sb:
                if not login(sb, email, password):
                    last_fail_shot = take_screenshot(sb, idx, f"login-fail-try{attempt}")
                    if attempt < MAX_LOGIN_ATTEMPTS:
                        continue
                    send_tg_photo(
                        tg_token,
                        tg_chat,
                        last_fail_shot,
                        f"❌ 登录失败（已重试 {MAX_LOGIN_ATTEMPTS} 次）\n账号: {mask_email(email)}\n\nWispbyte Auto Restart"
                    )
                    return

                servers = get_servers(sb)
                if not servers:
                    screenshot = take_screenshot(sb, idx, "no-server")
                    send_tg_photo(
                        tg_token,
                        tg_chat,
                        screenshot,
                        f"❌ 未找到服务器\n账号: {mask_email(email)}\n\nWispbyte Auto Restart"
                    )
                    return

                for si, server_id in enumerate(servers, start=1):
                    success = restart_server(sb, server_id)
                    suffix = f"done-{si}" if len(servers) > 1 else "done"
                    screenshot = take_screenshot(sb, idx, suffix)
                    status_icon = "✅" if success else "❌"
                    status_text = "重启成功" if success else "重启失败"
                    caption = (
                        f"{status_icon} {status_text}\n\n"
                        f"账号: {mask_email(email)}\n"
                        f"服务器: {server_id}\n\n"
                        f"Wispbyte Auto Restart"
                    )
                    send_tg_photo(tg_token, tg_chat, screenshot, caption)
                return

        except Exception as e:
            log(f"账号 {idx} 第 {attempt} 次执行异常: {e}", "ERROR")
            if attempt >= MAX_LOGIN_ATTEMPTS:
                send_tg_photo(
                    tg_token,
                    tg_chat,
                    last_fail_shot,
                    f"❌ 脚本异常\n账号: {mask_email(email)}\n信息: {str(e)[:200]}\n\nWispbyte Auto Restart"
                )
        finally:
            shutil.rmtree(user_data_dir, ignore_errors=True)


# ====================== 账号加载 ======================
def load_accounts() -> List[Tuple[str, str]]:
    accounts = []
    for i in range(1, 11):
        raw = os.environ.get(f"WISPBYTE_{i}")
        if not raw:
            continue
        parts = raw.split("-----")
        if len(parts) >= 2:
            email = parts[0].strip()
            password = "-----".join(parts[1:]).strip()
            if email and password:
                accounts.append((email, password))
                log(f"加载账号 WISPBYTE_{i}: {mask_email(email)}")
            else:
                log(f"WISPBYTE_{i} 格式不正确（邮箱或密码为空）", "WARN")
        else:
            log(f"WISPBYTE_{i} 格式错误，期望 '邮箱-----密码'", "WARN")
    return accounts


def parse_target_emails(raw: str) -> List[str]:
    if not raw or not raw.strip():
        return []
    seen = set()
    result = []
    for part in raw.split(","):
        email = part.strip().lower()
        if not email:
            continue
        if "@" not in email:
            log(f"无效的邮箱格式: '{email}'，已跳过", "WARN")
            continue
        if email in seen:
            log(f"重复邮箱: '{email}'，已跳过", "WARN")
            continue
        seen.add(email)
        result.append(email)
    return result


# ====================== 入口 ======================
def main():
    tg_token = os.environ.get("TG_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TG_CHAT_ID", "").strip()
    if not tg_token or not tg_chat:
        log("缺少 TG_BOT_TOKEN 或 TG_CHAT_ID，通知功能将不可用", "WARN")

    all_accounts = load_accounts()
    if not all_accounts:
        log("未找到任何有效账号，请检查 Secrets 设置", "ERROR")
        sys.exit(1)

    target_raw = os.environ.get("INPUT_ACCOUNTS", "").strip()
    target_emails = parse_target_emails(target_raw)

    if target_emails:
        all_email_map = {
            email.lower(): (idx, email, password)
            for idx, (email, password) in enumerate(all_accounts, start=1)
        }
        selected = []
        for target in target_emails:
            if target in all_email_map:
                selected.append(all_email_map[target])
            else:
                log(f"邮箱 '{mask_email(target)}' 未在已配置账号中找到，已跳过", "WARN")
        if not selected:
            log("指定的邮箱全部无效，退出", "ERROR")
            sys.exit(1)
        log(f"指定运行账号: {[mask_email(e) for _, e, _ in selected]}")
    else:
        selected = [
            (idx, email, password)
            for idx, (email, password) in enumerate(all_accounts, start=1)
        ]
        log("未指定账号，运行全部账号")

    initial_runner_ip = get_current_ip(timeout=4)
    if initial_runner_ip:
        log(f"Runner 初始原生 IP: {initial_runner_ip}")

    for idx, email, password in selected:
        proxy_url = restart_warp_proxy(avoid_ip=initial_runner_ip)
        process_account(
            idx,
            email,
            password,
            tg_token,
            tg_chat,
            initial_runner_ip=initial_runner_ip,
            initial_proxy=proxy_url
        )

    log("所有账号处理完毕")


if __name__ == "__main__":
    main()
