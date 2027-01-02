#!/usr/bin/env python3
"""
OptikLink 自动登录脚本 v4.3-fixed（仅必要修复版）
- 修复 Discord 授权参数（使用硬编码后备值）
- 增加 /error/vpn 检测
- 增加 Quick Verification 处理（SeleniumBase UC 模式浏览器过 Turnstile）
- 保持原始 Dashboard 判断逻辑不变
- 到期时间自动从页面提取
"""

import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlparse, parse_qs, urlencode

import requests as _req  # 始终可用，cloudscraper 依赖它

# 优先使用 cloudscraper 绕过 Cloudflare
try:
    import cloudscraper
    USE_CLOUDSCRAPER = True
    print("[信息] 使用 cloudscraper 绕过 Cloudflare 人机验证")
except ImportError:
    USE_CLOUDSCRAPER = False
    print("[警告] cloudscraper 未安装，将使用普通 requests，可能无法绕过 Cloudflare")

# ─────────────────────────────────────────────────────────────
# 配置（环境变量）
# ─────────────────────────────────────────────────────────────
DISCORD_TOKEN       = os.environ.get("DISCORD_TOKEN", "")
TG_BOT_TOKEN        = os.environ.get("BOT_TOKEN", "")
TG_CHAT_ID          = os.environ.get("CHAT_ID", "")
EXPIRE_DATE_RAW     = os.environ.get("EXPIRE_DATE", "")
DISCORD_CLIENT_ID   = os.environ.get("DISCORD_CLIENT_ID", "1005764586547838976")
DISCORD_REDIRECT_URI = os.environ.get("DISCORD_REDIRECT_URI", "https://optiklink.net/callback")
PANEL_URL           = os.environ.get("PANEL_URL", "https://control.optiklink.net")
PANEL_API_KEY       = os.environ.get("PANEL_API_KEY", "")
PANEL_SERVER_ID     = os.environ.get("PANEL_SERVER_ID", "")
SERVER_START_WAIT   = int(os.environ.get("SERVER_START_WAIT", "60"))
PROXY_URL           = os.environ.get("PROXY_URL", "")
# 卡死检测：state=starting 时每隔 STUCK_CHECK_INTERVAL 秒探一次资源，
# 连续 STUCK_CHECK_ROUNDS 轮 CPU/内存全 0 就判定容器卡死，改发 restart。
STUCK_CHECK_INTERVAL = int(os.environ.get("STUCK_CHECK_INTERVAL", "15"))
STUCK_CHECK_ROUNDS   = int(os.environ.get("STUCK_CHECK_ROUNDS", "4"))
# 面板 resources 接口偶发 504（网关超时）时重试次数与间隔。
# 只对 5xx 重试；4xx 是 token/配置问题，重试没意义。
PANEL_RETRY_TIMES    = int(os.environ.get("PANEL_RETRY_TIMES", "3"))
PANEL_RETRY_DELAY    = int(os.environ.get("PANEL_RETRY_DELAY", "5"))
# 到期日后备文件：页面结构变了抓不到日期时，沿用上次写下的已知值。
EXPIRY_FILE         = os.environ.get("EXPIRY_FILE", "expiry.txt")


LAST_LOGIN_FILE = os.environ.get("LAST_LOGIN_FILE", "last_login.txt")

def load_last_login():
    """上次成功登录的 UTC 日期（date 对象）或 None。"""
    try:
        with open(LAST_LOGIN_FILE, "r", encoding="utf-8") as f:
            return datetime.strptime(f.read().strip()[:10], "%Y-%m-%d").date()
    except Exception:
        return None

def save_last_login():
    try:
        with open(LAST_LOGIN_FILE, "w", encoding="utf-8") as f:
            f.write(datetime.now(timezone.utc).date().isoformat() + "\n")
    except Exception as e:
        print(f"⚠️ 写 {LAST_LOGIN_FILE} 失败: {e}")

def keepalive_only():
    """今天不登录，只走面板 API 保活（不开浏览器、不走代理、不烧家宽流量）。"""
    print("\n========== 仅保活（今天不登录） ==========")
    info = {"logged_in": False, "username": "N/A",
            "expire_date": EXPIRE_DATE_RAW or load_expiry(),
            "expire_note": "", "running_servers": "N/A",
            "keepalive_only": True}
    try:
        server_result = check_and_start_server(panel_session())
    except Exception as e:
        print(f"❌ 保活失败: {e}")
        tg_send("❌ OptikLink 保活失败", build_report(info, {"skipped": False, "error": str(e)[:100]}))
        sys.exit(1)
    print(f"    保活结果: {server_result}")
    acted = (server_result.get("action_taken") not in (None, "none")) or ("error" in server_result)
    if acted:
        tg_send("🔄 OptikLink 保活", build_report(info, server_result))
    print("✅ 保活完成（未登录）")

def load_expiry():
    try:
        with open(EXPIRY_FILE, "r", encoding="utf-8") as f:
            v = f.read().strip()
        return v if re.match(r'^\d{2}\.\d{2}\.\d{4}$', v or "") else ""
    except Exception:
        return ""

def save_expiry(value):
    if not value:
        return
    try:
        with open(EXPIRY_FILE, "w", encoding="utf-8") as f:
            f.write(value)
    except Exception as e:
        print(f"    （到期日落盘失败: {e}）")

# 硬编码后备参数（从成功的登录链接中提取）
FALLBACK_CLIENT_ID = "933437142254887052"
FALLBACK_REDIRECT_URI = "https://optiklink.com/login"
FALLBACK_SCOPE = "guilds guilds.join identify email"

HEADERS_BROWSER = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

# ─────────────────────────────────────────────────────────────
# 工具函数
# ─────────────────────────────────────────────────────────────
def mask(value: str, keep: int = 4) -> str:
    if not value:
        return "***"
    if len(value) <= keep * 2:
        return "***"
    return value[:keep] + "***" + value[-keep:]

def mask_url(url: str) -> str:
    return re.sub(r'(code|token|access_token|refresh_token)=[^&]+', r'\1=***', url)

def create_session():
    """创建带有代理和浏览器头部的会话"""
    if USE_CLOUDSCRAPER:
        sess = cloudscraper.create_scraper()
    else:
        sess = _req.Session()
    if PROXY_URL:
        sess.proxies = {"http": PROXY_URL, "https": PROXY_URL}
        print(f"[信息] 使用代理: {PROXY_URL}")
    else:
        print("[信息] 直连（无代理）")
    sess.headers.update(HEADERS_BROWSER)
    return sess

_tg_session = None

def _html_escape(s: str) -> str:
    """Telegram HTML 模式只需转义 & < >，比 MarkdownV2 的 18 个字符稳得多。
    原实现用 parse_mode=Markdown，用户名里出现 _ * [ ] 就会 400 静默丢消息。"""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def tg_send(title: str, content: str):
    """发送 Telegram 消息（HTML 模式，全字段转义），带自动重试（3次）"""
    global _tg_session
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("[Telegram] 未配置 BOT_TOKEN / CHAT_ID，跳过推送")
        return
    if _tg_session is None:
        _tg_session = _req.Session()
        _tg_session.headers.update({"Content-Type": "application/json"})

    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    text = f"<b>{_html_escape(title)}</b>\n\n{_html_escape(content)}"
    payload = {"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": True}

    for attempt in range(3):
        try:
            resp = _tg_session.post(url, json=payload, timeout=15)
            result = resp.json()
            if result.get("ok"):
                print(f"[Telegram] 推送成功 | chat_id={mask(TG_CHAT_ID)}")
                return
            print(f"[Telegram] 推送失败: {result.get('description', 'unknown')}")
        except Exception as e:
            print(f"[Telegram] 请求异常 (第{attempt+1}次): {e}")
        if attempt < 2:
            time.sleep(2)
    print("[Telegram] 推送最终失败（重试耗尽）")

# ─────────────────────────────────────────────────────────────
# 登录核心流程
# ─────────────────────────────────────────────────────────────
def request_with_retry(session, method, url, retries=3, delay=3, **kwargs):
    """对瞬态网络异常（如 ConnectionResetError）进行自动重试"""
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            return session.request(method, url, **kwargs)
        except (_req.exceptions.ConnectionError, _req.exceptions.Timeout) as e:
            last_err = e
            print(f"    ⚠️ 请求异常 (第{attempt}/{retries}次): {e}")
            if attempt < retries:
                time.sleep(delay)
    raise last_err

def discover_oauth_params(session):
    params = {
        "client_id": DISCORD_CLIENT_ID,
        "redirect_uri": DISCORD_REDIRECT_URI,
        "response_type": "code",
        "scope": "identify email guilds",
    }
    print("[A] 探测 OAuth 参数...")
    r = request_with_retry(session, "GET", "https://optiklink.net/auth", timeout=15, headers=HEADERS_BROWSER, allow_redirects=True)
    print(f"    状态码: {r.status_code} 最终URL: {mask_url(r.url)}")
    found = False
    for pat in [r'https?://discord\.com(?:/api)?/oauth2/authorize[^\s\'"<>\\]+']:
        m = re.search(pat, r.text)
        if m:
            raw_url = m.group(0).replace("&amp;", "&")
            qs = parse_qs(urlparse(raw_url).query)
            for k in ("client_id", "redirect_uri", "scope", "state"):
                if qs.get(k):
                    params[k] = qs[k][0]
            found = True
            break
    if not found and "discord.com" in r.url:
        qs = parse_qs(urlparse(r.url).query)
        for k in ("client_id", "redirect_uri", "scope", "state"):
            if qs.get(k):
                params[k] = qs[k][0]
        found = True
    if params["client_id"] != DISCORD_CLIENT_ID:
        new_cid = params["client_id"]
        print(f"    client_id 变更: {mask(DISCORD_CLIENT_ID)} → {mask(new_cid)}")
        github_output = os.environ.get("GITHUB_OUTPUT")
        if github_output:
            with open(github_output, "a") as f:
                f.write(f"new_client_id={new_cid}\n")
    return params

def discord_authorize(session, oauth_params):
    """Discord授权 - 使用探测参数或硬编码后备值"""
    print("[B] Discord 授权...")
    
    # 优先使用探测到的参数，如果无效则使用硬编码后备值
    client_id = oauth_params.get("client_id") or FALLBACK_CLIENT_ID
    redirect_uri = oauth_params.get("redirect_uri") or FALLBACK_REDIRECT_URI
    scope = oauth_params.get("scope") or FALLBACK_SCOPE
    
    if oauth_params.get("client_id"):
        print(f"    [来源: 自动探测]")
    else:
        print(f"    [来源: 硬编码后备]")
    
    print(f"    client_id: {mask(client_id)}")
    print(f"    redirect_uri: {redirect_uri}")
    
    post_params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
    }
    if "state" in oauth_params:
        post_params["state"] = oauth_params["state"]
    
    headers = {
        "Authorization": DISCORD_TOKEN,
        "Content-Type": "application/json",
        "User-Agent": HEADERS_BROWSER["User-Agent"],
        "Referer": "https://discord.com/oauth2/authorize?" + urlencode(post_params),
        "X-Super-Properties": "eyJvcyI6IldpbmRvd3MiLCJicm93c2VyIjoiQ2hyb21lIn0=",
    }
    
    r = request_with_retry(
        session, "POST", "https://discord.com/api/v10/oauth2/authorize",
        params=post_params,
        json={"authorize": True, "permissions": "0"},
        headers=headers, timeout=15, allow_redirects=False,
    )
    print(f"    Discord 状态: {r.status_code}")
    
    if r.status_code == 200:
        try:
            data = r.json()
            if "location" in data:
                return data["location"]
        except:
            pass
    
    if r.status_code in (301,302,303,307,308) and "Location" in r.headers:
        return r.headers["Location"]
    
    raise RuntimeError(f"Discord 授权失败 HTTP {r.status_code}")

# ─────────────────────────────────────────────────────────────
# 浏览器登录 + Quick Verification
# ─────────────────────────────────────────────────────────────
# /login?code= 现在会先返回 Quick Verification 页面：随机数学题 + 真实
# Cloudflare Turnstile（managed 模式，服务端校验 cf-turnstile-response）。
# 纯 HTTP 造不出令牌；无头浏览器也会被拦（自动化指纹，实测令牌始终为空）。
# 必须真实有头浏览器 + OS 级鼠标点击，所以这一步用 SeleniumBase UC 模式。
# math_answer 和 cf-turnstile-response 都正确才会放行。
# 算式是多操作数链（实测 "2 + 2 + 1"），只取前两个数会把答案算错
VERIFY_STRONG_RE = re.compile(r'<strong[^>]*>([^<]*)</strong>', re.I)
VERIFY_TEXT_RE = re.compile(r'What\s+is\s+([0-9+\-×*/÷\s]+?)\s*\?', re.I)
MATH_TOKEN_RE = re.compile(r'\d+|[+\-×*/÷]')
# 注意：这些脚本要能在两种模式下跑 —— UC 阶段走 WebDriver 的 execute_script
# （整个脚本被包成函数体，顶层 return 合法），sb.open() 重载后切成 CDP 模式，
# 那里只认「最后一行是 return <表达式>」的多行写法（单行 return 直接
# SyntaxError: Illegal return statement）。所以一律写成多行、return 独占最后一行。
TURNSTILE_TOKEN_JS = """
var e = document.querySelector('input[name="cf-turnstile-response"]');
return e ? String(e.value) : "";
""".strip()
TURNSTILE_MAX_RETRY = 3      # 同一张 widget 上最多点几次；被判死的 widget 点再多也不放行
TURNSTILE_POLL_STEP = 4       # 每轮轮询的等待秒数
VERIFY_PAGE_ATTEMPTS = 2     # Quick Verification 页最多换几次新 widget（重载整页）
LOGIN_FLOW_ATTEMPTS = 2      # 整条登录流程（新 Discord code + 新浏览器会话）最多跑几次
# 同样要 CDP 安全：不能有提前 return，最后一行才是 return
TURNSTILE_BOX_JS = """
var w = document.querySelector('.cf-turnstile');
var r = w ? w.getBoundingClientRect() : null;
return r ? (Math.round(r.width) + 'x' + Math.round(r.height)) : '';
""".strip()
CONSOLE_HOOK_JS = """
window.__tsLogs = [];
(function () {
  function push(kind, args) {
    try {
      var s = Array.prototype.slice.call(args).map(function (x) {
        return (typeof x === 'string') ? x : (function () { try { return JSON.stringify(x); } catch (e) { return String(x); } })();
      }).join(' ');
      window.__tsLogs.push(kind + ' ' + s);
      if (window.__tsLogs.length > 60) { window.__tsLogs.shift(); }
    } catch (e) {}
  }
  var ce = console.error, cw = console.warn, cl = console.log;
  console.error = function () { push('ERR', arguments); return ce.apply(console, arguments); };
  console.warn = function () { push('WARN', arguments); return cw.apply(console, arguments); };
  console.log = function () { push('LOG', arguments); return cl.apply(console, arguments); };
  window.addEventListener('error', function (e) { push('ONERROR', [e.message + ' @' + (e.filename || '') + ':' + e.lineno]); });
  window.addEventListener('unhandledrejection', function (e) { push('REJECT', [String((e.reason && e.reason.message) || e.reason)]); });
})();
""".strip()
TURNSTILE_LOG_JS = """
var a = window.__tsLogs || [];
return a.slice(-12).join(' | ').slice(0, 600);
""".strip()
TURNSTILE_PAGE_RECT_JS = """
var w = document.querySelector('.cf-turnstile');
var r = w ? w.getBoundingClientRect() : null;
return r ? (Math.round(r.left + window.scrollX) + ',' + Math.round(r.top + window.scrollY) + ',' + Math.round(r.width) + ',' + Math.round(r.height)) : '';
""".strip()
TURNSTILE_RECT_JS = """
var w = document.querySelector('.cf-turnstile');
var r = w ? w.getBoundingClientRect() : null;
return r ? (Math.round(r.left) + ',' + Math.round(r.top) + ',' + Math.round(r.width) + ',' + Math.round(r.height)) : '';
""".strip()
TURNSTILE_DIAG_JS = r"""
var w = document.querySelector('.cf-turnstile');
var e = document.querySelector('input[name="cf-turnstile-response"]');
var f = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
var o = {widget: !!w, token_len: e ? String(e.value).length : -1};
if (w) {
  o.state = w.getAttribute('data-state');
  o.size = w.getAttribute('data-size');
  o.appearance = w.getAttribute('data-appearance');
  o.sitekey = (w.getAttribute('data-sitekey') || '').slice(0, 10);
  var iw = w.querySelector('iframe');
  o.iframe_title = iw ? iw.getAttribute('title') : null;
}
o.iframe_src = f ? String(f.src).slice(0, 120) : null;
o.turnstile_lib = typeof window.turnstile;
o.iframes = Array.prototype.slice.call(document.querySelectorAll('iframe')).map(function(x){ return String(x.src).slice(0, 90); });
o.cf_res = (performance.getEntriesByType('resource') || []).filter(function(r){ return r.name.indexOf('cloudflare') >= 0; }).map(function(r){ return r.name.slice(0, 70) + ' size=' + r.transferSize + ' dur=' + Math.round(r.duration); });
o.box = w ? (Math.round(w.getBoundingClientRect().width) + 'x' + Math.round(w.getBoundingClientRect().height)) : null;
o.html = w ? String(w.outerHTML).slice(0, 400) : null;
o.text = (document.body.innerText || '').replace(/\s+/g, ' ').slice(0, 300);
return JSON.stringify(o);
""".strip()

def turnstile_diag(sb):
    """读 Turnstile widget 当前状态 + 页面文字：是没挑战、报错、还是被判死。"""
    try:
        return mask_url(sb.execute_script(TURNSTILE_DIAG_JS))
    except Exception as e:
        return f"diag 读取失败: {e}"

MATH_VALUE_JS = """
var e = document.querySelector('input[name="math_answer"]');
return e ? String(e.value) : "";
""".strip()

def set_math_answer(sb, answer):
    """填数学答案并读回确认。
    update_text 偶尔填不进去，表面看不出——提交后才被服务端判成 wrong_answer。
    读回不一致就 JS 直设 value 兜底；仍不一致则抛真错误，别等到提交才知道。
    """
    want = str(answer)
    sb.update_text('input[name="math_answer"]', want)
    got = sb.execute_script(MATH_VALUE_JS)
    if got != want:
        js = (
            'var e=document.querySelector(\'input[name="math_answer"]\');'
            'e.value="' + want + '";'
            'e.dispatchEvent(new Event("input",{bubbles:true}));'
        )
        sb.execute_script(js)
        time.sleep(1)
        got = sb.execute_script(MATH_VALUE_JS)
    print(f"    答案填入读回: {got}")
    if got != want:
        raise RuntimeError(f"数学答案未填入（期望 {want}，实际 {got!r}）")

def uc_click_at(sb, x, y):
    """按 seleniumbase 自己的 UC 流程做 OS 级点击：断开 WebDriver 再点，点完重连。

    Turnstile 的挑战要在"没挂着自动化连接"的状态下点才算数（SB 的
    uc_gui_click_captcha 也是先 disconnect 再 _uc_gui_click_x_y）。
    我们只是把坐标来源从它的 iframe 查找换成自己算的 —— 因为新版 iframe
    在 closed shadow root 里，它查不到。
    """
    driver = sb.driver
    try:
        from seleniumbase.core.browser_launcher import _uc_gui_click_x_y
    except Exception as e:
        print(f"    ⚠️ 导入 _uc_gui_click_x_y 失败（{e}）")
        return
    reconnect_time = 2.0
    try:
        from seleniumbase.core import constants as _c
        reconnect_time = float(_c.UC.RECONNECT_TIME) + 0.2
    except Exception:
        pass
    try:
        from seleniumbase.core import page_actions
        page_actions.switch_to_window(driver, driver.current_window_handle, 2, uc_lock=False)
    except Exception:
        pass
    try:
        driver.disconnect()
    except Exception as e:
        print(f"    ⚠️ disconnect 失败（{e}），直接点")
    try:
        _uc_gui_click_x_y(driver, x, y, timeframe=0.32)
    except Exception as e:
        print(f"    ⚠️ pyautogui 点击异常: {e}")
    time.sleep(0.4)
    try:
        driver.reconnect(reconnect_time)
    except Exception as e:
        print(f"    ⚠️ reconnect 失败: {e}")


def click_turnstile_checkbox(sb):
    """点 Turnstile 的复选框（OS 级真实鼠标点击），返回是否点了。

    新版 api.js（17ee31ac63b7 起）把挑战 iframe 塞进 closed shadow root：
      <div class="cf-turnstile"><div><div><!-- shadow: iframe --></div><input hidden></div></div>
    DOM 里根本没有 iframe，sb.uc_gui_click_captcha 走 switch_to_frame 失败后直接
    return —— 一次都没点，令牌当然永远为空（日志里只剩一句"令牌未获取"）。
    所以按 widget 的屏幕坐标点：坐标换算复用 seleniumbase 的
    get_gui_element_position，偏移量用它给 Turnstile 用的 (+28, +32)。
    """
    try:
        box = str(sb.execute_script(TURNSTILE_BOX_JS) or "")
    except Exception:
        box = ""
    # 没渲染出来（0x0）就别乱点：widget 下面就是提交按钮，点到就是 Wrong Answer 页
    try:
        w, h = (int(v) for v in box.split("x"))
    except Exception:
        w, h = 0, 0
    if w < 100 or h < 20:
        print(f"    ⚠️ Turnstile widget 还没渲染出来（box={box or '?'}），跳过点击")
        return False
    try:
        rect = str(sb.execute_script(TURNSTILE_RECT_JS) or "")
        rx, ry = (int(v) for v in rect.split(",")[:2])
        print(f"    [probe] widget 内 (+28,+32) -> {js_probe_point(sb, rx + 28, ry + 32)}")
    except Exception:
        pass
    try:
        from seleniumbase.core.browser_launcher import get_gui_element_position
        i_x, i_y = get_gui_element_position(sb.driver, ".cf-turnstile")
        x, y = i_x + 28, i_y + 32
        print(f"    🖱️ 坐标点击 Turnstile: ({x:.0f},{y:.0f}) box={box}")
        uc_click_at(sb, x, y)
        return True
    except Exception as e:
        print(f"    ⚠️ 坐标点击失败（{e}），退回 uc_gui_click_captcha")
        try:
            sb.uc_gui_click_captcha()
        except Exception:
            pass
        return False


def js_probe_point(sb, px, py):
    """看看 viewport 坐标 (px,py) 上到底是什么元素 —— 点歪了立刻能看出来。"""
    try:
        js = ("var e = document.elementFromPoint(%d, %d);\n"
              "return e ? (e.tagName + '.' + (e.className || '') + '#' + (e.id || '')) : 'null';" % (px, py))
        return str(sb.execute_script(js))
    except Exception as e:
        return f"probe失败: {e}"


def cdp_click_turnstile(sb, dx=28, dy=32):
    """用 CDP 的鼠标事件点 widget（viewport 坐标）。

    不依赖窗口焦点和屏幕坐标换算，pyautogui 那条路没反应时用它兜底。
    """
    try:
        rect = str(sb.execute_script(TURNSTILE_RECT_JS) or "")
        x, y, w, h = (int(v) for v in rect.split(","))
    except Exception as e:
        print(f"    ⚠️ CDP 点击跳过（{e}）")
        return False
    if w < 100 or h < 20:
        return False
    px, py = x + dx, y + dy
    print(f"    [probe] ({px},{py}) -> {js_probe_point(sb, px, py)}")
    try:
        drv = sb.driver
        for ev in ("mouseMoved", "mousePressed", "mouseReleased"):
            drv.execute_cdp_cmd("Input.dispatchMouseEvent", {
                "type": ev, "x": px, "y": py, "button": "left", "clickCount": 1})
            time.sleep(0.06)
        print(f"    🖱️ CDP 点击 Turnstile: ({px},{py}) box={w}x{h}")
        return True
    except Exception as e:
        print(f"    ⚠️ CDP 点击失败（{e}）")
        return False


def read_turnstile_iframe_text(sb):
    """用 CDP 开 isolated world 进 Turnstile 的跨域 iframe，读里面的字和链接。

    closed shadow root 里那个 iframe 是跨域的，页面 JS 进不去；
    但 CDP 不受同源策略限制，能看到 "Error 300xxx" / Troubleshoot 链接。
    """
    out = []
    try:
        drv = sb.driver
        tree = drv.execute_cdp_cmd("Page.getFrameTree", {})
        frames = []

        def walk(node):
            frames.append(node.get("frame", {}))
            for c in (node.get("childFrames") or []):
                walk(c)

        walk(tree.get("frameTree", {}))
        for fr in frames:
            url = fr.get("url", "")
            if "challenges.cloudflare.com" not in url:
                continue
            ctx = drv.execute_cdp_cmd("Page.createIsolatedWorld",
                                      {"frameId": fr["id"], "worldName": "tsprobe"})
            cid = ctx["executionContextId"]
            res = drv.execute_cdp_cmd("Runtime.evaluate", {
                "contextId": cid, "returnByValue": True,
                "expression": ("var t = document.body ? document.body.innerText.slice(0, 200) : '(no body)';"
                               "var ls = Array.prototype.slice.call(document.querySelectorAll('a'))"
                               ".map(function (a) { return a.href; }).join(' ');"
                               "t + ' || ' + ls")})
            out.append(url[:90] + " => " + str(res.get("result", {}).get("value"))[:400])
    except Exception as e:
        out.append(f"iframe 读取失败: {e}")
    return out


def dump_turnstile_shot(sb, tag="shot", full=True):
    """截图打进日志（base64）：一张 widget 区域（页面坐标裁剪）+ 一张整屏。

    新版 iframe 在 closed shadow root 里，JS 读不到里面的字（"Verification failed"、
    错误码 300xxx 等），只能看图。整屏那张是兜底：裁剪坐标万一算错，还有全图。
    """
    try:
        rect = str(sb.execute_script(TURNSTILE_PAGE_RECT_JS) or "")
        x, y, w, h = (int(v) for v in rect.split(","))
        clip = {"x": max(0, x - 20), "y": max(0, y - 20),
                "width": max(80, w + 40), "height": max(60, h + 40), "scale": 1}
        res = sb.driver.execute_cdp_cmd("Page.captureScreenshot", {
            "format": "png", "clip": clip, "captureBeyondViewport": True})
        print(f"    [截图裁剪 {tag}] {(res or {}).get('data', '')}")
    except Exception as e:
        print(f"    ⚠️ 裁剪截图失败: {e}")
    if not full:
        return
    try:
        res = sb.driver.execute_cdp_cmd("Page.captureScreenshot", {"format": "png"})
        print(f"    [截图全屏 {tag}] {(res or {}).get('data', '')}")
    except Exception as e:
        print(f"    ⚠️ 全屏截图失败: {e}")


def turnstile_click_until_token(sb):
    """在同一张 Turnstile widget 上点最多 TURNSTILE_MAX_RETRY 次，返回拿到的令牌。

    拿不到返回 ""。一张 widget 一旦被判死，再点只是重复同一个失败挑战 ——
    所以调用方拿到 "" 后必须换新 widget（重载页面），而不是继续点。
    """
    token = ""
    for t in range(1, TURNSTILE_MAX_RETRY + 1):
        if t == 1:
            click_turnstile_checkbox(sb)        # pyautogui 屏幕坐标点击（UC 原生那条路）
        elif t == 2:
            cdp_click_turnstile(sb, 28, 32)     # 没反应就换 CDP 鼠标事件再试
        else:
            cdp_click_turnstile(sb, 150, 36)    # 还没反应就点 widget 正中
        if t == 1:
            time.sleep(3)
            dump_turnstile_shot(sb, "afterclick", full=False)
        for _ in range(10):
            time.sleep(TURNSTILE_POLL_STEP)
            token = sb.execute_script(TURNSTILE_TOKEN_JS)
            if len(token) > 50:
                return token
        print(f"    ⚠️ Turnstile 未放行（第 {t}/{TURNSTILE_MAX_RETRY} 次），再点一次...")
    return token

def sb_proxy():
    """requests 用的 socks5h:// 换成 Chrome --proxy-server 认识的 socks5://"""
    return PROXY_URL.replace("socks5h://", "socks5://") or None

def solve_math(a, op, b):
    a, b = int(a), int(b)
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op in ("*", "×"):
        return a * b
    if op in ("/", "÷"):
        # 题面可能除不尽（"7 ÷ 2"），别用 // 硬截断
        return a / b
    raise ValueError(f"未知运算符 {op}")

def read_math_question(html):
    """取出算式原文。
    优先从含 "What is" 的那段里找 <strong>，避免被导航栏/标题里的 <strong> 抢走
    （原实现直接 search 全文第一个 <strong>，页面上有别的加粗就会把 "OptikLink" 当算式）。
    """
    m = VERIFY_TEXT_RE.search(re.sub(r'<[^>]+>', ' ', html))
    if m:
        return re.sub(r'\s+', ' ', m.group(1)).strip()
    # 兜底：算式本身在 <strong> 里，但句子被标签切碎
    for sm in VERIFY_STRONG_RE.finditer(html):
        cand = re.sub(r'\s+', ' ', sm.group(1)).strip()
        if MATH_TOKEN_RE.search(cand) and any(c.isdigit() for c in cand):
            return cand
    raise RuntimeError("验证页未找到数学题")

def solve_math_expr(expr):
    """按四则运算优先级求值：'2 + 3 * 4' → 14。
    原实现从左到右硬算（2+3=5, 5*4=20），遇到 "a + b * c" 就答错，
    答错后服务端返回 wrong_answer 页面，脚本会误判成 Turnstile 被拒，浪费整整 5 轮重试。
    """
    tokens = MATH_TOKEN_RE.findall(expr)
    if len(tokens) < 3 or not tokens[0].isdigit():
        raise ValueError(f"算式不完整: {expr!r}")
    # 两趟：先 * / 后 + -
    vals = [tokens[0]]
    ops = []
    for i in range(1, len(tokens) - 1, 2):
        op, num = tokens[i], tokens[i + 1]
        if not num.isdigit():
            raise ValueError(f"算式不完整: {expr!r}")
        if op in ("*", "×", "/", "÷"):
            vals[-1] = solve_math(vals[-1], op, num)
        else:
            ops.append(op)
            vals.append(num)
    acc = float(vals[0])
    for op, num in zip(ops, vals[1:]):
        acc = solve_math(acc, op, num)
    # 整数结果就返回整数，避免 "5.0" 这种答案被服务端判错
    return int(acc) if float(acc).is_integer() else acc

def browser_login(callback_url):
    """浏览器打开回调链接、解掉 Quick Verification，返回 (首页HTML, 最终URL)"""
    try:
        from seleniumbase import SB
    except ImportError:
        raise RuntimeError("缺少 seleniumbase：pip install seleniumbase（并需本机装有 Chrome）")
    print(f"[C] 浏览器登录: {mask_url(callback_url)}")

    # raise_test_failure=True：test 模式下 SB 默认吞掉块内异常（只打印 traceback），
    # 真错误会被换成 "cannot unpack non-iterable NoneType object"，TG 报告全是错的。
    kwargs = {"uc": True, "test": True, "locale": "en", "raise_test_failure": True}
    proxy = sb_proxy()
    if proxy:
        print(f"    代理: {proxy}")
        kwargs["proxy"] = proxy

    with SB(**kwargs) as sb:
        try:
            sb.driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument",
                                      {"source": CONSOLE_HOOK_JS})
        except Exception as e:
            print(f"    ⚠️ 注入 console 钩子失败: {e}")
        sb.uc_open_with_reconnect(callback_url, reconnect_time=5.0)
        time.sleep(3)

        for attempt in range(1, VERIFY_PAGE_ATTEMPTS + 1):
            if not sb.is_element_present('input[name="math_answer"]'):
                break          # 没有验证页，登录已直接完成
            print(f"[C2] Quick Verification（第 {attempt} 次）...")

            expr = read_math_question(sb.get_page_source())
            answer = solve_math_expr(expr)
            print(f"    题目 {expr} = {answer}")

            set_math_answer(sb, answer)
            sb.execute_script("document.querySelector('.cf-turnstile').scrollIntoView({block:'center'})")
            time.sleep(1)

            # 令牌失败就重试：CF 偶发不给放行（今天两次 schedule 都死在这），
            # 一次拿不到直接 raise 会让整次运行白挂。重试 N 轮，全失败才抛。
            token = turnstile_click_until_token(sb)
            if len(token) <= 50:
                # 一张 widget 被判死之后再点它永远不放行 —— 必须换一张新挑战。
                # 诊断先打出来（state/iframe/页面文字），别让下次只剩一句"令牌未获取"。
                print(f"    [诊断] Turnstile: {turnstile_diag(sb)}")
                if attempt < VERIFY_PAGE_ATTEMPTS:
                    print("    ↻ widget 已判死，重载页面换新挑战...")
                    try:
                        sb.open(sb.get_current_url())
                    except Exception as e:
                        print(f"    ⚠️ 重载当前页失败（{e}），改 refresh")
                        try:
                            sb.refresh()
                        except Exception:
                            pass
                    time.sleep(4)
                    if not sb.is_element_present('input[name="math_answer"]'):
                        print("    ↻ 重载后没有验证表单，改回原始回调链接")
                        try:
                            sb.open(callback_url)
                        except Exception as e:
                            print(f"    ⚠️ 打开回调链接失败: {e}")
                        time.sleep(3)
                    continue
                for _line in read_turnstile_iframe_text(sb):
                    print(f"    [诊断] iframe: {_line}")
                try:
                    print(f"    [诊断] console: {sb.execute_script(TURNSTILE_LOG_JS)}")
                except Exception as _e:
                    print(f"    ⚠️ console 读取失败: {_e}")
                dump_turnstile_shot(sb, "final")
                try:
                    print("    [诊断] 验证页 HTML: "
                          + mask_url(re.sub(r"\s+", " ", sb.get_page_source())[:1500]))
                except Exception:
                    pass
                raise RuntimeError("Turnstile 令牌未获取")
            print(f"    Turnstile 令牌长度 {len(token)}，提交中...")
            # 错误页把「答案错」和「令牌被拒」混在同一页面，提交前再读一次答案好区分
            before = sb.execute_script(MATH_VALUE_JS)
            if before != str(answer):
                print(f"    ⚠️ 提交前答案已不是 {answer}: {before!r}")

            sb.click('button[type="submit"]')
            time.sleep(3)

        final_url = sb.get_current_url()
        print(f"    验证后URL: {mask_url(final_url)}")
        if '/error/vpn' in final_url:
            raise RuntimeError("访问被拦截 (VPN error page)")
        if '/error/' in final_url:
            raise RuntimeError(f"登录失败: {final_url}")

        sb.open("https://optiklink.net/")
        sb.wait_for_ready_state_complete()
        time.sleep(2)
        return sb.get_page_source(), sb.get_current_url()

def check_dashboard_html(html, final_url):
    """Dashboard 检测。

    原实现: `"DASHBOARD" in html.upper()` —— 太松。Cloudflare 拦截页、未登录首页的
    导航栏里只要有 "Dashboard" 三个字母就算登录成功，签到实际上失败了还报 ✅。
    现在要求同时满足: (a) 出现真正的欢迎句 或 (b) DASHBOARD 且页面明显是后台
    （含 server/expire/username 之类的内容词），并且 (c) 不是 CF 拦截页。
    """
    info = {"logged_in": False, "username": "N/A", "expire_date": EXPIRE_DATE_RAW or load_expiry(),
            "expire_note": "", "running_servers": "N/A"}

    blocked = ("Attention Required", "Sorry, you have been blocked",
               "Just a moment", "Enable JavaScript and cookies")
    if any(b.lower() in html.lower() for b in blocked):
        print("    页面是 Cloudflare 拦截页，判定未登录")
        return info

    has_dashboard = "DASHBOARD" in html.upper()
    m = re.search(r'Welcome\s+<[^>]+>([^<]+)</[^>]+>\s+to\s+your\s+Dashboard', html, re.I)
    strong = bool(m)
    weak = has_dashboard and any(
        k in html.lower() for k in ("logout", "log out", "sign out", "my servers", "your servers"))

    if "/error/" in final_url:
        return info
    if not (strong or weak):
        return info

    info["logged_in"] = True
    if m:
        info["username"] = m.group(1).strip()

    m2 = re.search(r'(\d+)\s+servers?', html, re.I)
    if m2:
        info["running_servers"] = m2.group(1)

    # 诊断：把 SERVICE EXPIRE / Discord 成员相关的条款原文抠出来
    # （面板写明「离开 Discord 成员资格会删除服务器」，必须确认账号还在群里）
    _txt = re.sub(r"<script.*?</script>", " ", html, flags=re.S | re.I)
    _txt = re.sub(r"<style.*?</style>", " ", _txt, flags=re.S | re.I)
    _txt = re.sub(r"<[^>]+>", " ", _txt)
    _txt = re.sub(r"\s+", " ", _txt)
    for kw in ("SERVICE EXPIRE", "Discord"):
        for m in list(re.finditer(re.escape(kw), _txt, flags=re.I))[:4]:
            seg = _txt[max(0, m.start() - 220):m.start() + 320].strip()
            print(f"    [诊断] 条款<{kw}>: {seg}")

    # 诊断：Dashboard 里有没有自助 reinstall / renew 按钮（有就能绕开坏掉的节点）
    hits = [kw for kw in ("reinstall", "renew", "reboot", "reset", "expire", "suspend")
            if kw in html.lower()]
    print(f"    [诊断] Dashboard 关键词命中: {hits}")
    if hits:
        low = html.lower()
        for kw in hits:
            i = low.find(kw)
            print(f"    [诊断] ...{re.sub(r'<[^>]+>', ' ', html[max(0,i-160):i+160])[:240]}...")

    # 到期日提取。多策略 + 合理性校验，理由见 extract_expiry()。
    raw, note = extract_expiry(html)
    if raw:
        info["expire_date"] = raw
        info["expire_note"] = note
        print(f"    提取到期日期: {raw}（{note}）")
    elif info["expire_date"]:
        print(f"    ⚠️ 页面未识别到到期日，沿用上次已知值: {info['expire_date']}")
    else:
        print("    ⚠️ 页面未识别到到期日")
    return info

DATE_RE = r'(\d{1,2}[./-]\d{1,2}[./-]\d{4}|\d{4}[./-]\d{1,2}[./-]\d{1,2})'  # 11.12.2026 / 2026-12-11 / 2026.12.11

# 到期日关键词：面板文案可能变，"expire" 不保证还在，所以多备几个
EXPIRE_KEYWORDS = (r'expir\w*|renew\w*|valid\s+until|until|deadline|billing'
                   r'|subscription|free\s+server|service\s+end|end\s+of')

def _norm_date(raw):
    """统一成 DD.MM.YYYY，认得 DD.MM.YYYY / YYYY-MM-DD / YYYY.MM.DD。"""
    raw = raw.replace("-", ".").replace("/", ".")
    parts = raw.split(".")
    if len(parts[0]) == 4:                       # YYYY.MM.DD -> DD.MM.YYYY
        return f"{int(parts[2]):02d}.{int(parts[1]):02d}.{parts[0]}"
    return f"{int(parts[0]):02d}.{int(parts[1]):02d}.{parts[2]}"

def _parse_date(raw):
    try:
        return datetime.strptime(_norm_date(raw), "%d.%m.%Y")
    except Exception:
        return None

def extract_expiry(html, today=None):
    """从 Dashboard HTML 提取到期日，返回 (DD.MM.YYYY 或 '', 说明)。

    历史教训：早先版本只做「关键词邻近匹配 + 抓不到就拿全页第一个日期」。
    12-11 起面板页面里先出现的日期变成了「今天」，于是报告一路显示
    「到期日 = 当天 / 剩余 -1 天」，纯假数据。这里改成多策略 + 合理性校验：

      1) 关键词邻近（关键词前后都找，窗口放宽到 300 字符）
      2) 全部候选日期里最晚的那个未来日期
      3) 都不中就沿用上次写进 expiry.txt 的已知值

    抓到的日期如果正好等于当天，判定为「页面当天日期」而非到期日。
    """
    today = today or datetime.now(timezone.utc).date()
    candidates = []                              # (pos, raw)
    for m in re.finditer(DATE_RE, html):
        candidates.append((m.start(), m.group(1)))
    if not candidates:
        return "", "无候选日期"

    def future_days(raw):
        d = _parse_date(raw)
        if not d:
            return None
        return (d.date() - today).days

    # 1) 关键词邻近（前后两个方向）
    best = None
    for pos, raw in candidates:
        window = html[max(0, pos - 300):pos + 300]
        if re.search(EXPIRE_KEYWORDS, window, re.I):
            fd = future_days(raw)
            if fd is None or fd < 0:
                continue          # 解析不了或已是过去日期 —— 不是到期日
            if best is None or fd > best[0]:
                best = (fd, raw, "关键词邻近匹配")
    if best:
        fd = best[0]
        if fd == 0:
            alt = [c for c in candidates if (future_days(c[1]) or -1) > 0]
            if alt:
                alt.sort(key=lambda c: future_days(c[1]) or 0)
                raw = alt[-1][1]
                return _norm_date(raw), f"关键词邻近但等于当天，回退到最晚未来日期 {raw}"
            return "", "关键词邻近命中的日期等于当天，判为无效"
        return _norm_date(best[1]), best[2]

    # 2) 未来日期里最晚的一个
    fut = [(future_days(raw), raw) for _, raw in candidates]
    fut = [(fd, raw) for fd, raw in fut if fd is not None and fd > 0]
    if fut:
        fut.sort()
        return _norm_date(fut[-1][1]), f"全页最晚未来日期 {fut[-1][1]}"

    return "", "页面无有效未来日期"


# ─────────────────────────────────────────────────────────────
# 服务器保活（Pterodactyl）
# ─────────────────────────────────────────────────────────────
def panel_headers():
    # Pterodactyl Client API 要求带 Accept 头，否则返回 406/422
    return {"Authorization": f"Bearer {PANEL_API_KEY}",
            "Accept": "application/vnd.pterodactyl.v1+json",
            "Content-Type": "application/json"}

def panel_session():
    """面板 API 必须走代理 —— control.optiklink.net 对机房 IP 直接返回
    Cloudflare 403「you have been blocked」，GitHub runner 的直连必然失败，
    保活会静默跳过（check_and_start_server 把异常吞进 result["error"]）。
    实测经住宅/REALITY 节点出口可达，返回正常的 401（缺 token）而不是 403。
    用 socks5h 让 DNS 也在代理解析，避免本地解析出 CF 的 IPv6 后绕过代理。"""
    s = _req.Session()
    s.headers.update(HEADERS_BROWSER)
    if PROXY_URL:
        s.proxies.update({"http": PROXY_URL, "https": PROXY_URL})
    return s

def get_server_identifier(session):
    if PANEL_SERVER_ID:
        return PANEL_SERVER_ID
    r = session.get(f"{PANEL_URL}/api/client", headers=panel_headers(), timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"获取服务器列表失败 HTTP {r.status_code}")
    servers = r.json().get("data", [])
    if not servers:
        raise RuntimeError("无服务器")
    return servers[0]["attributes"]["identifier"]

def get_server_state_only(session, identifier):
    """只读面板数据库里的服务器状态（降级通道）。

    /resources 端点要现场问节点上的 Wings 代理，Wings 卡死或不可达时面板网关
    直接返回 504（12-15 OPT-EU 连续 3 次 504 就是这个）。
    /servers/{id} 只读面板库记录的 current_state，不依赖节点在线，能兜住状态查询。
    """
    r = session.get(f"{PANEL_URL}/api/client/servers/{identifier}",
                    headers=panel_headers(), timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"面板状态查询失败 HTTP {r.status_code}")
    data = r.json() or {}
    attrs = data.get("attributes") or {}
    # 不同 Pterodactyl 版本把状态放在不同位置，逐个试：
    #   attributes.current_state        —— 面板库记录的 current_state
    #   attributes.state
    #   attributes.utilization.state    —— 客户端资源里的嵌套字段
    #   state / utilization.state       —— 顶层字段
    for path in (("attributes", "current_state"),
                 ("attributes", "state"),
                 ("attributes", "status"),
                 ("attributes", "utilization", "state"),
                 ("state",),
                 ("utilization", "state"),
                 ("meta", "status")):
        cur = data
        for key in path:
            if not isinstance(cur, dict):
                cur = None
                break
            cur = cur.get(key)
        # 有些版本把状态包在 dict 里：{"value": "online"} / {"state": "online"}
        if isinstance(cur, dict):
            for sub in ("value", "state", "status", "current_state"):
                if isinstance(cur.get(sub), str) and cur[sub].strip():
                    cur = cur[sub]
                    break
        if isinstance(cur, str) and cur.strip():
            return cur.strip()
    print(f"    [调试] 面板状态响应字段: top={list(data.keys())}")
    print(f"    [调试] attributes 状态候选: current_state={attrs.get('current_state')!r} "
          f"state={attrs.get('state')!r} status={attrs.get('status')!r} "
          f"utilization={attrs.get('utilization')!r}")
    print(f"    [调试] meta={data.get('meta')!r}")
    # 诊断：把关键属性和节点信息打出来（不打印 sftp_details 等敏感字段）
    diag = {k: v for k, v in attrs.items()
            if k not in ("sftp_details", "description", "invocation", "docker_image",
                         "feature_limits", "limits", "egg_features", "relationships")}
    print(f"    [诊断] attributes = {diag}")
    print(f"    [诊断] node = {attrs.get('node')!r}")
    try:
        rn = session.get(f"{PANEL_URL}/api/client/nodes", headers=panel_headers(), timeout=15)
        if rn.status_code == 200:
            for nd in (rn.json().get("data") or []):
                na = nd.get("attributes") or {}
                print(f"    [诊断] 节点 {na.get('name')!r} 在线={na.get('online')!r} "
                      f"可用资源={na.get('available_memory')} 可用磁盘={na.get('available_disk')}")
        else:
            print(f"    [诊断] 节点列表 HTTP {rn.status_code}")
    except Exception as e:
        print(f"    [诊断] 节点列表异常 {e}")
    # 最后再试列表端点：/api/client 里每台机器也带 attributes.current_state
    try:
        r2 = session.get(f"{PANEL_URL}/api/client", headers=panel_headers(), timeout=15)
        if r2.status_code == 200:
            servers = (r2.json().get("data") or [])
            print(f"    [诊断] 面板账号下共 {len(servers)} 台服务器")
            for srv in servers:
                a = srv.get("attributes") or {}
                st = a.get("current_state") or a.get("state") or a.get("status")
                print(f"    [诊断] 服务器 {a.get('name')!r} id={a.get('identifier')!r} "
                      f"node={a.get('node')!r} state={st!r} suspended={a.get('is_suspended')!r} "
                      f"installing={a.get('is_installing')!r}")
                if st:
                    print(f"    [调试] 列表端点给出状态: {st}")
                    return st
        else:
            print(f"    [诊断] 列表端点 HTTP {r2.status_code}")
    except Exception as e:
        print(f"    [诊断] 列表端点异常 {e}")
    return "unknown"


def get_server_resources(session, identifier):
    """返回 (state, memory_bytes, cpu_absolute)。
    Pterodactyl 的 resources 接口同时给出状态和实时资源。
    面板偶发 504（网关超时）时重试 —— 单次 504 不该直接判保活失败。"""
    last = None
    for attempt in range(1, PANEL_RETRY_TIMES + 1):
        try:
            r = session.get(f"{PANEL_URL}/api/client/servers/{identifier}/resources",
                            headers=panel_headers(), timeout=15)
        except Exception as e:
            last = f"请求异常 {e}"
            print(f"      状态查询第 {attempt}/{PANEL_RETRY_TIMES} 次异常: {e}")
            time.sleep(PANEL_RETRY_DELAY)
            continue
        if r.status_code == 200:
            a = r.json()["attributes"]
            res = a.get("resources") or {}
            return (a.get("current_state", "unknown"),
                    res.get("memory_bytes", 0) or 0,
                    res.get("cpu_absolute", 0) or 0)
        last = f"状态查询失败 HTTP {r.status_code}"
        if r.status_code >= 500:                     # 5xx 才重试，4xx 是配置问题
            print(f"      状态查询第 {attempt}/{PANEL_RETRY_TIMES} 次: HTTP {r.status_code}，{PANEL_RETRY_DELAY}s 后重试")
            time.sleep(PANEL_RETRY_DELAY)
        else:
            break
    raise RuntimeError(last or "状态查询失败")

def send_power_action(session, identifier, action):
    """发电源指令。

    节点 Wings 失联时面板对 /power 会返回 504/5xx（指令发不到节点）。
    这里对 5xx 和网络异常重试 PANEL_RETRY_TIMES 次再判失败：
    瞬时抖动不该直接判保活死，但全失败说明节点确实不可达。
    4xx（指令非法/无权限）不重试，那是配置问题，重试也没用。
    """
    last = ""
    for attempt in range(1, PANEL_RETRY_TIMES + 1):
        try:
            r = session.post(f"{PANEL_URL}/api/client/servers/{identifier}/power",
                             headers=panel_headers(), json={"signal": action}, timeout=15)
        except Exception as e:
            last = f"电源指令请求异常 {e}"
            print(f"      电源指令第 {attempt}/{PANEL_RETRY_TIMES} 次: {last}，{PANEL_RETRY_DELAY}s 后重试")
            time.sleep(PANEL_RETRY_DELAY)
            continue
        if r.status_code in (200, 204):
            return
        last = f"电源指令失败 HTTP {r.status_code}"
        if r.status_code >= 500:
            print(f"      电源指令第 {attempt}/{PANEL_RETRY_TIMES} 次: {last}，{PANEL_RETRY_DELAY}s 后重试")
            time.sleep(PANEL_RETRY_DELAY)
            continue
        break
    raise RuntimeError(last or "电源指令失败")

def check_and_start_server(session):
    result = {"skipped": True, "server_id": "", "status_before": "unknown", "status_after": "unknown",
              "action_taken": "none", "state_source": ""}
    if not PANEL_API_KEY:
        print("[E] 服务器保活: 未配置 PANEL_API_KEY，跳过")
        return result
    result["skipped"] = False
    print("[E] 服务器保活: 查询状态...")
    try:
        identifier = get_server_identifier(session)
        result["server_id"] = identifier
        mem, cpu = 0, 0
        try:
            state, mem, cpu = get_server_resources(session, identifier)
            result["state_source"] = "resources"
            print(f"    服务器 {identifier} 当前状态: {state} (mem={mem/1024**2:.0f}MB cpu={cpu:.1f}%)")
        except Exception as e:
            # 节点资源接口 5xx：改用面板库状态兜底，别让整次保活直接判死。
            print(f"    ⚠️ {e} —— 改查面板数据库状态")
            state = get_server_state_only(session, identifier)
            mem, cpu = 0, 0
            result["state_source"] = "panel_db"
            print(f"    服务器 {identifier} 面板状态: {state}")

        result["status_before"] = state

        if state.lower() == "offline":
            print("    ▶️ 检测到 offline，发送 start 指令...")
            send_power_action(session, identifier, "start")
            result["action_taken"] = "start"
        elif state.lower() == "starting":
            # 卡死判定：state=starting 但内存/CPU 长时间全 0，说明容器根本没跑起来。
            # 常见成因是上一轮内存打满被 OOM，Pterodactyl 停在 starting 不动，
            # 里面的 agent（如哪吒）自然起不来。只发 start 对已卡住的容器无效，
            # 必须 restart 才能重新拉起。
            if result.get("state_source") == "panel_db":
                # 节点资源接口不可达，连探活都做不了，直接判卡死重启。
                print("    ⚠️ starting 且节点资源接口不可达 —— 直接发送 restart...")
                send_power_action(session, identifier, "restart")
                result["action_taken"] = "restart"
            else:
                stuck = True
                for i in range(STUCK_CHECK_ROUNDS):
                    time.sleep(STUCK_CHECK_INTERVAL)
                    s2, m2, c2 = get_server_resources(session, identifier)
                    print(f"      探活 {i+1}/{STUCK_CHECK_ROUNDS}: state={s2} mem={m2/1024**2:.0f}MB cpu={c2:.1f}%")
                    if s2.lower() == "running" or m2 > 0 or c2 > 0:
                        stuck = False
                        break
                    if s2.lower() == "offline":
                        break
                if stuck:
                    print("    ⚠️ starting 但资源全 0 —— 判定容器卡死，发送 restart...")
                    send_power_action(session, identifier, "restart")
                    result["action_taken"] = "restart"
                else:
                    print("    ✅ 正在启动中，资源已动，等待完成")
                    result["status_after"] = "starting"
        elif (state.lower() == "running" and result.get("state_source") == "resources"
              and mem < 1024 ** 2 and cpu <= 0):
            # 资源接口能通，但面板报 running 而内存/CPU 全 0：容器其实没真跑起来
            # （agent 起不来）。跟 state=starting 卡死是同一类问题，必须 restart。
            # 注意只能对 state_source=resources 生效：panel_db 兜底时 mem/cpu 恒为 0，
            # 那是"接口不可达"造成的，不代表容器假运行。
            print("    ⚠️ running 但资源全 0 —— 判定容器假运行，发送 restart...")
            send_power_action(session, identifier, "restart")
            result["action_taken"] = "restart"
            result["restart_reason"] = "容器假运行（running 但资源全 0）"
        elif state.lower() == "stopping":
            # 容器停在「停止中」：这不是在线状态。Pterodactyl 的 stopping
            # 表示 docker 正在停这个容器且没停完（多半是上一次 kill 卡住，
            # 或者重启后卡在收尾）。此时发 start 会被面板拒（状态非法），
            # 直接 restart 让面板把容器重新拉起来。
            print("    ⚠️ 状态 stopping —— 容器停在停止中，发送 restart...")
            send_power_action(session, identifier, "restart")
            result["action_taken"] = "restart"
            result["restart_reason"] = "容器停在 stopping（停止中未完成）"
        elif state.lower() in ("unknown", "unavailable", "none"):
            # 面板库也拿不到状态：Wings 失联时 Pterodactyl 就会记成 unknown，
            # 这台机器实际上等于掉了。直接 restart 把它拉起来。
            print("    ⚠️ 状态 unknown —— 判定节点失联，发送 restart...")
            result["restart_reason"] = "节点侧失联（Wings 无响应）"
            send_power_action(session, identifier, "restart")
            result["action_taken"] = "restart"
        else:
            result["status_after"] = state
            if result.get("state_source") == "panel_db":
                print(f"    ✅ 面板显示 {state}（节点资源接口异常，状态以面板为准）")
            else:
                print("    ✅ 服务器在线，无需启动")

        if result["action_taken"] in ("start", "restart"):
            deadline = time.time() + SERVER_START_WAIT
            new_state = ""
            while time.time() < deadline:
                time.sleep(5)
                try:
                    new_state, _, _ = get_server_resources(session, identifier)
                except Exception as e:
                    # 节点资源接口还是不通时，退回面板库状态，别把整次保活打掉
                    print(f"      轮询状态异常: {e}")
                    try:
                        new_state = get_server_state_only(session, identifier)
                    except Exception:
                        new_state = ""
                if new_state and new_state.lower() in ("starting", "running"):
                    break
            if not new_state:
                try:
                    new_state = get_server_state_only(session, identifier)
                except Exception:
                    new_state = "unknown"
            result["status_after"] = new_state
            print(f"    操作后状态: {result['status_after']}")
    except Exception as e:
        result["error"] = str(e)
        # 判定责任方：节点侧失联（面板/Wings 不响应）还是脚本自身判定失败。
        # 5xx / unknown 状态都指向平台侧，不是脚本逻辑问题。
        msg = str(e)
        if re.search(r"HTTP 4\d\d", msg):
            # 4xx：指令非法/无权限，是配置问题，重试无用 → 脚本侧
            result["node_unreachable"] = False
        elif re.search(r"HTTP 5\d\d", msg) or result.get("status_before", "").lower() in ("unknown", "unavailable", "none"):
            result["node_unreachable"] = True
        print(f"    ❌ 保活失败: {e}")
    return result

# ─────────────────────────────────────────────────────────────
# 构建简洁报告
# ─────────────────────────────────────────────────────────────
def build_report(info, server_result):
    now = datetime.now(timezone.utc)
    if info["logged_in"]:
        status = "✅ 登录成功"
    elif info.get("keepalive_only"):
        status = "✅ 保活成功（今日免登录）"
    else:
        status = "❌ 登录失败"
    days_left = "N/A"
    try:
        # 用「日期差」而不是「时间戳差」：原来用 midnight 的到期时间减当前时间，
        # 在到期当天算出 -1 天，看着像已过期。
        expire = datetime.strptime(info["expire_date"], "%d.%m.%Y").replace(tzinfo=timezone.utc)
        days_left = str((expire.date() - now.date()).days)
    except:
        pass

    lines = [
        f"## OptikLink 自动登录报告",
        f"**状态**: {status}",
        *([] if info.get("keepalive_only") else [f"**用户名**: {info['username']}"]),
        f"**服务到期**: {info['expire_date']}" + (f"（{info['expire_note']}）" if info.get("expire_note") else ""),
        f"**剩余天数**: {days_left} 天",
        f"**执行时间**: {now.strftime('%Y-%m-%d %H:%M:%S')} UTC",
    ]
    if info.get("logged_in"):
        lines.append("**续期**: ✅ 已完成（登录 dashboard 即续期，每 7 天登录一次）")
    if not server_result.get("skipped"):
        if "error" in server_result:
            lines.append(f"**服务器保活**: ❌ {server_result['error'][:100]}")
            if server_result.get("node_unreachable"):
                lines.append("**判定归因**: ⚠️ 节点侧失联（面板/Wings 无响应），非脚本故障")
            else:
                lines.append("**判定归因**: 脚本侧判定失败")
        else:
            lines.append(f"**服务器ID**: {server_result['server_id']}")
            lines.append(f"**启动前状态**: {server_result['status_before']}")
            lines.append(f"**启动后状态**: {server_result['status_after']}")
            if server_result['action_taken'] == 'start':
                lines.append("**操作**: ▶️ 已自动启动")
            elif server_result['action_taken'] == 'restart':
                reason = server_result.get("restart_reason")
                if not reason:
                    reason = "节点失联" if server_result.get("status_before", "").lower() == "unknown" else "容器卡死"
                lines.append(f"**操作**: ♻️ 已自动重启（{reason}）")
            if server_result.get("state_source") == "panel_db":
                lines.append("**状态来源**: 面板数据库（节点资源接口 5xx，降级查询）")
    return "\n".join(lines)

# ─────────────────────────────────────────────────────────────
# 主函数（含重试逻辑）
# ─────────────────────────────────────────────────────────────
def main():
    print("="*55)
    print("OptikLink 自动登录 v6.0 (浏览器过 Turnstile 版)")
    print("="*55)

    if os.environ.get("KEEPALIVE_ONLY") == "1":
        keepalive_only()
        return

    _last = load_last_login()
    if _last:
        print(f"[信息] 上次成功登录: {_last.isoformat()}（{(datetime.now(timezone.utc).date() - _last).days} 天前）")

    print("\n========== 开始执行 ==========")
    session = create_session()
    info = {"logged_in": False, "username": "N/A", "expire_date": EXPIRE_DATE_RAW or load_expiry(),
            "expire_note": "", "running_servers": "N/A"}
    server_result = {"skipped": True}

    try:
        for flow_try in range(1, LOGIN_FLOW_ATTEMPTS + 1):
            try:
                oauth_params = discover_oauth_params(session)
                callback_url = discord_authorize(session, oauth_params)
                html, final_url = browser_login(callback_url)
                break
            except RuntimeError as e:
                # 只有 Turnstile 没放行才重走整条流程（新 Discord code + 新浏览器会话）：
                # 同 IP 上光重载页面救不回来时，换个会话常常能过。
                if "Turnstile 令牌未获取" not in str(e) or flow_try >= LOGIN_FLOW_ATTEMPTS:
                    raise
                print(f"⚠️ 第 {flow_try}/{LOGIN_FLOW_ATTEMPTS} 次登录流程失败（{e}），重走 Discord 授权再试...")
                time.sleep(10)
        print(f"[D] Dashboard... 最终URL: {mask_url(final_url)}")
        info = check_dashboard_html(html, final_url)
        if info.get("expire_date"):
            save_expiry(info["expire_date"])
        # 面板保活用直连 session（见 panel_session 注释）
        server_result = check_and_start_server(panel_session())

        if not info["logged_in"]:
            raise RuntimeError("Dashboard 未识别为登录状态")
    except Exception as e:
        error_msg = str(e)
        print(f"❌ 执行失败: {error_msg}")
        report = build_report(info, server_result)
        tg_send("❌ OptikLink 签到失败", report)
        print("\n❌ 最终失败，退出。")
        sys.exit(1)

    print("✅ 执行成功！")
    save_last_login()
    report = build_report(info, server_result)
    tg_send("✅ OptikLink 签到成功", report)

if __name__ == "__main__":
    main()
