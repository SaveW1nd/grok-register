"""
SuperGrok 3-day trial 单账号绑卡脚本

默认真实绑卡；`--dry-run` 仅导出 Stripe Checkout DOM 后退出。

流程：
  1. 读取 SSO，选代理（--proxy-url 或 --proxy-file 择一）
  2. 代理省份校验（ipinfo / ip-api / ifconfig.co），默认要求 US/MI
  3. 注入 SSO cookie，等 Cloudflare 通过
  4. 点击 "领取免费优惠"，跳 Stripe Hosted Checkout
  5. 填卡 + 账单地址（addr1/city/state/zip/country）并提交
  6. 3DS 时用 a.62-us.com 拉 SMS OTP，自动填入 iframe
  7. 结果写 logs/bind_<ts>_p<pid>.log

运行：
  ./venv/bin/python subscribe_bind.py --sso <path> \
    --proxy-url '<MI-sticky-5min-URL>' \
    --card ... --exp ... --cvv ... --name ... \
    --addr1 ... --city ... --state MI --zip ... \
    --phone ... --sms-key ...
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import socket
import sys
import tempfile
import time
from datetime import datetime

from DrissionPage import Chromium, ChromiumOptions

BASE_DIR = os.path.dirname(__file__)
sys.path.insert(0, BASE_DIR)
from proxy_auth_forwarder import start_proxy_auth_forwarder  # noqa: E402


# 卡信息——绑卡时从命令行参数接收，不写死
# 电话/接码来源也通过 --phone --sms-key 传入


def pick_proxy_from_url_or_file(proxy_url: str | None, proxy_file: str | None) -> str:
    url = str(proxy_url or "").strip()
    if url:
        return url
    path = str(proxy_file or "").strip()
    if not path:
        print("[Error] 必须指定 --proxy-url 或 --proxy-file 其一")
        raise SystemExit(10)
    if not os.path.isfile(path):
        print(f"[Error] 代理文件不存在: {path}")
        raise SystemExit(10)
    with open(path, "r", encoding="utf-8") as f:
        lines = [l.strip() for l in f if l.strip() and not l.strip().startswith("#")]
    if not lines:
        print(f"[Error] 代理文件为空: {path}")
        raise SystemExit(10)
    return random.choice(lines)


US_STATE_TO_CODE = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID",
    "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY", "district of columbia": "DC",
}


def _normalize_state(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if len(s) == 2 and s.upper() == s.upper():
        return s.upper()
    return US_STATE_TO_CODE.get(s.lower(), s.upper())


def _normalize_country(raw: str) -> str:
    s = str(raw or "").strip()
    if len(s) == 2:
        return s.upper()
    if s.lower() in {"united states", "united states of america", "usa", "us"}:
        return "US"
    return s.upper()


def verify_proxy_region(
    proxy_url: str,
    expect_country: str,
    expect_state: str,
    *,
    timeout: int = 15,
) -> dict:
    """通过代理依次访问多个地理 API 直到拿到有效 country+state。不匹配或全部失败 -> SystemExit(20)。"""
    import requests as _req
    import urllib3 as _u3
    _u3.disable_warnings(_u3.exceptions.InsecureRequestWarning)

    expect_country = _normalize_country(expect_country)
    expect_state = _normalize_state(expect_state)

    forwarder = start_proxy_auth_forwarder(proxy_url)
    local_url = forwarder.proxy_url if forwarder else proxy_url
    proxies = {"http": local_url, "https": local_url}

    endpoints = [
        ("ipinfo", "https://ipinfo.io/json", _parse_ipinfo),
        ("ip-api", "http://ip-api.com/json/?fields=status,country,countryCode,regionName,region,city,query", _parse_ipapi),
        ("ifconfig.co", "https://ifconfig.co/json", _parse_ifconfig),
    ]

    last_err = None
    try:
        for name, url, parser in endpoints:
            try:
                r = _req.get(url, proxies=proxies, timeout=timeout, verify=False)
                if r.status_code != 200:
                    last_err = f"{name} HTTP {r.status_code}"
                    continue
                info = parser(r.json())
                info["source"] = name
                country = _normalize_country(info.get("country", ""))
                state = _normalize_state(info.get("region", ""))
                if not country or not state:
                    last_err = f"{name} 返回缺字段: {info}"
                    continue
                if country != expect_country or state != expect_state:
                    print(f"[geo] 代理实际 {country}/{state} {info.get('city', '')} 与期望 {expect_country}/{expect_state} 不符 (via {name})")
                    raise SystemExit(20)
                info["country"] = country
                info["region"] = state
                return info
            except SystemExit:
                raise
            except Exception as e:
                last_err = f"{name} {e}"
                continue
        print(f"[geo] 所有地理 API 失败，最后错误: {last_err}")
        raise SystemExit(20)
    finally:
        if forwarder is not None:
            try:
                forwarder.stop()
            except Exception:
                pass


def _parse_ipinfo(data: dict) -> dict:
    return {
        "country": str(data.get("country") or "").strip(),
        "region": str(data.get("region") or "").strip(),
        "city": str(data.get("city") or "").strip(),
        "ip": str(data.get("ip") or "").strip(),
    }


def _parse_ipapi(data: dict) -> dict:
    if str(data.get("status") or "").lower() != "success":
        return {}
    return {
        "country": str(data.get("countryCode") or data.get("country") or "").strip(),
        "region": str(data.get("regionName") or data.get("region") or "").strip(),
        "city": str(data.get("city") or "").strip(),
        "ip": str(data.get("query") or "").strip(),
    }


def _parse_ifconfig(data: dict) -> dict:
    return {
        "country": str(data.get("country_iso") or data.get("country") or "").strip(),
        "region": str(data.get("region_name") or data.get("region_code") or "").strip(),
        "city": str(data.get("city") or "").strip(),
        "ip": str(data.get("ip") or "").strip(),
    }


def mask_proxy_url(proxy_url: str) -> str:
    return re.sub(r"://[^@]+@", "://***:***@", str(proxy_url or ""))


def append_bind_log(log_path: str, sso_prefix: str, proxy_masked: str, status: str, detail: str) -> None:
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    line = f"{datetime.now().isoformat(timespec='seconds')} | sso={sso_prefix} | proxy={proxy_masked} | status={status} | detail={detail}\n"
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(line)


class XHRCapture:
    """后台线程消费 DrissionPage page.listen 的 packets，按行 append 到 jsonl。"""

    def __init__(self, page, out_path: str, url_filters):
        self.page = page
        self.out_path = out_path
        self.url_filters = url_filters
        self._thread = None
        self._stop = False
        os.makedirs(os.path.dirname(out_path), exist_ok=True)

    def start(self) -> "XHRCapture":
        import threading
        try:
            self.page.listen.start(self.url_filters, method=["GET", "POST"])
        except Exception as e:
            print(f"[capture] listen.start 失败: {e}")
            return self
        self._thread = threading.Thread(target=self._consume, daemon=True)
        self._thread.start()
        print(f"[capture] XHR 捕获开启 -> {self.out_path} (filters={self.url_filters})")
        return self

    def _consume(self):
        import json as _j
        while not self._stop:
            try:
                packet = self.page.listen.wait(timeout=2)
            except Exception:
                packet = None
            if packet is None:
                continue
            try:
                req = packet.request
                res = packet.response
                entry = {
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "url": getattr(req, "url", "") or "",
                    "method": getattr(req, "method", "") or "",
                    "req_headers": dict(getattr(req, "headers", {}) or {}),
                    "req_body": None,
                    "status": getattr(res, "status", None) if res else None,
                    "res_headers": dict(getattr(res, "headers", {}) or {}) if res else {},
                    "res_body": None,
                }
                try:
                    entry["req_body"] = req.postData
                except Exception:
                    pass
                try:
                    if res is not None:
                        body = res.body
                        if isinstance(body, (bytes, bytearray)):
                            try:
                                body = body.decode("utf-8", errors="replace")
                            except Exception:
                                body = repr(body)[:2000]
                        entry["res_body"] = body if isinstance(body, (str, dict, list, int, float, bool)) or body is None else str(body)[:4000]
                except Exception:
                    pass
                with open(self.out_path, "a", encoding="utf-8") as f:
                    f.write(_j.dumps(entry, ensure_ascii=False, default=str) + "\n")
            except Exception as e:
                try:
                    with open(self.out_path, "a", encoding="utf-8") as f:
                        f.write(_j.dumps({"ts": datetime.now().isoformat(timespec="seconds"), "error": str(e)[:300]}) + "\n")
                except Exception:
                    pass

    def stop(self):
        self._stop = True
        try:
            self.page.listen.stop()
        except Exception:
            pass


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def read_sso(path_or_value: str) -> str:
    if os.path.isfile(path_or_value):
        with open(path_or_value, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    return line
        raise SystemExit(f"SSO 文件为空: {path_or_value}")
    return path_or_value.strip()


def build_browser(proxy_url: str):
    co = ChromiumOptions()
    co.auto_port()
    co.set_argument("--no-sandbox")
    co.set_argument("--disable-gpu")
    co.set_argument("--disable-dev-shm-usage")
    co.set_argument("--disable-software-rasterizer")

    import platform
    if platform.system() == "Darwin":
        mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        if os.path.isfile(mac):
            co.set_browser_path(mac)
    elif platform.system() == "Linux":
        for cand in ["/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"]:
            if os.path.isfile(cand):
                co.set_browser_path(cand)
                break

    co.set_timeouts(base=1)
    ext = os.path.join(BASE_DIR, "turnstilePatch")
    if os.path.isdir(ext):
        co.add_extension(ext)

    forwarder = start_proxy_auth_forwarder(proxy_url)
    co.set_proxy(forwarder.proxy_url if forwarder else proxy_url)

    profile = tempfile.mkdtemp(prefix="chrome_bind_")
    co.set_user_data_path(profile)
    co.set_local_port(_find_free_port())

    browser = Chromium(co)
    tabs = browser.get_tabs()
    page = tabs[-1] if tabs else browser.new_tab()
    return browser, page, forwarder


def inject_sso(page, sso: str) -> None:
    for domain in (".grok.com", "grok.com", ".x.ai", "accounts.x.ai"):
        try:
            page.set.cookies(
                {"name": "sso", "value": sso, "domain": domain, "path": "/", "secure": True}
            )
        except Exception:
            pass


def wait_cf(page, timeout: int = 30) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            t = (page.title or "").strip()
            if t and "请稍候" not in t and "Just a moment" not in t:
                try:
                    body_len = page.run_js(
                        "(() => (document.body && document.body.innerText || '').length)()",
                        as_expr=True,
                    )
                    if isinstance(body_len, (int, float)) and int(body_len) > 40:
                        return True
                except Exception:
                    return True
        except Exception:
            pass
        time.sleep(1)
    return False


def js_probe(page) -> dict:
    js = r"""
(() => {
  try {
    const btns = Array.from(document.querySelectorAll('button, a'))
      .filter(el => /免费试用|领取|升级到 SuperGrok|Start.*trial|Upgrade|Subscribe/i.test(el.innerText || ''))
      .map(el => ({
        text: (el.innerText || '').trim().slice(0, 100),
        href: el.href || '',
        tag: el.tagName,
        rect: el.getBoundingClientRect ? {x: el.getBoundingClientRect().x, y: el.getBoundingClientRect().y, w: el.offsetWidth, h: el.offsetHeight} : null,
        disabled: !!el.disabled,
      }));
    const iframes = Array.from(document.querySelectorAll('iframe')).map(f => ({src: f.src, title: f.title, name: f.name}));
    return JSON.stringify({
      title: document.title,
      url: location.href,
      btns, iframes,
      bodyLen: (document.body && document.body.innerText || '').length
    });
  } catch (e) { return JSON.stringify({error: String(e)}); }
})()
"""
    try:
        raw = page.run_js(js, as_expr=True)
        if isinstance(raw, str):
            return json.loads(raw)
        if isinstance(raw, dict):
            return raw
    except Exception as e:
        print(f"[probe] 失败: {e}")
    return {}


def click_trial_button(page) -> bool:
    """优先找 '领取免费优惠'，其次 '免费试用'。返回是否点到。"""
    js = r"""
(() => {
  const keywords = ['领取免费优惠', '领取', '免费试用', 'Start.*trial', 'Try.*free'];
  for (const kw of keywords) {
    const re = new RegExp(kw, 'i');
    const el = Array.from(document.querySelectorAll('button, a'))
      .find(e => re.test(e.innerText || '') && !e.disabled && e.offsetWidth > 0);
    if (el) {
      el.click();
      return 'clicked: ' + (el.innerText || '').trim().slice(0, 60);
    }
  }
  return null;
})()
"""
    try:
        res = page.run_js(js, as_expr=True)
        if res:
            print(f"[click] {res}")
            return True
    except Exception as e:
        print(f"[click] 失败: {e}")
    return False


def _type_input(page, selector: str, value: str, delay_ms: int = 30) -> str:
    """通过 JS 模拟 input 输入，返回 'ok' / 'not_found' / 'err'。"""
    import json as _j
    js = r"""
(function() {
  const sel = __SEL__;
  const val = __VAL__;
  const el = document.querySelector(sel);
  if (!el) return 'not_found';
  el.focus();
  const nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
  nativeSetter.call(el, val);
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  el.blur();
  return 'ok';
})()
""".replace("__SEL__", _j.dumps(selector)).replace("__VAL__", _j.dumps(value))
    try:
        r = page.run_js(js, as_expr=True)
        if r in ("ok", "not_found"):
            return r
        return "err"
    except Exception as e:
        print(f"[type] {selector} 失败: {e}")
        return "err"


def _select_option(page, selector: str, value: str) -> str:
    """设置 <select> 的值，先试 value，后按 option text / UPPER 匹配。返回 'ok:<v>' / 'miss' / 'not_found' / 'err'。"""
    import json as _j
    js = r"""
(function() {
  const sel = __SEL__;
  const v = __VAL__;
  const s = document.querySelector(sel);
  if (!s) return 'not_found';
  s.value = v;
  if (String(s.value) === String(v)) {
    s.dispatchEvent(new Event('input', {bubbles: true}));
    s.dispatchEvent(new Event('change', {bubbles: true}));
    return 'ok:' + s.value;
  }
  const needle = String(v).trim().toUpperCase();
  for (let i = 0; i < s.options.length; i++) {
    const o = s.options[i];
    const ov = String(o.value || '').trim().toUpperCase();
    const ot = String(o.text || '').trim().toUpperCase();
    if (ov === needle || ot === needle) {
      o.selected = true;
      s.selectedIndex = i;
      s.dispatchEvent(new Event('input', {bubbles: true}));
      s.dispatchEvent(new Event('change', {bubbles: true}));
      return 'ok:' + s.value;
    }
  }
  return 'miss';
})()
""".replace("__SEL__", _j.dumps(selector)).replace("__VAL__", _j.dumps(value))
    try:
        r = page.run_js(js, as_expr=True)
        if isinstance(r, str) and (r.startswith("ok:") or r in ("miss", "not_found")):
            return r
        return "err"
    except Exception as e:
        print(f"[select] {selector} 失败: {e}")
        return "err"


def _type_with_fallback(page, primary_selector: str, fallback_selector: str, value: str) -> str:
    r = _type_input(page, primary_selector, value)
    if r == "not_found" and fallback_selector:
        r2 = _type_input(page, fallback_selector, value)
        return r2 if r2 != "not_found" else "not_found"
    return r


def _select_with_fallback(page, primary_selector: str, fallback_selector: str, value: str) -> str:
    r = _select_option(page, primary_selector, value)
    if r == "not_found" and fallback_selector:
        r2 = _select_option(page, fallback_selector, value)
        return r2 if r2 != "not_found" else "not_found"
    return r


def click_usd_if_available(page) -> str:
    """grok.com Stripe Checkout 默认 CNY，尝试点击 USD 按钮切币种。"""
    js = r"""
(() => {
  const btns = Array.from(document.querySelectorAll('button'));
  const usd = btns.find(b => (b.innerText || '').trim().toUpperCase() === 'USD' && !b.disabled);
  if (!usd) return 'no_usd_button';
  usd.click();
  return 'clicked';
})()
"""
    try:
        return str(page.run_js(js, as_expr=True) or "none")
    except Exception as e:
        return f"err:{e}"


def fill_stripe_checkout(page, args) -> bool:
    """在 grok.com 的 Stripe Checkout 填字段：币种(USD)/国家/卡号/有效期/CVV/姓名/ZIP/电话。addr1/city/state 字段不存在。"""
    usd = click_usd_if_available(page)
    print(f"[currency] USD: {usd}")
    time.sleep(1)

    # 确保国家是 US
    import json as _j
    sel_country = r"""
(function(){
  const v = __VAL__;
  const s = document.querySelector('select#billingCountry, select[autocomplete="billing country"]');
  if (!s) return 'no_country_select';
  s.value = v;
  s.dispatchEvent(new Event('change', {bubbles:true}));
  return 'ok:' + s.value;
})()
""".replace("__VAL__", _j.dumps(args.country))
    try:
        r = page.run_js(sel_country, as_expr=True)
        print(f"[country] {r}")
    except Exception as e:
        print(f"[country] 失败: {e}")
    time.sleep(1)

    print(f"[*] 填卡号 {args.card[:4]}****{args.card[-4:]}")
    r_card = _type_input(page, "input#cardNumber", args.card)
    print(f"[*] 填有效期 {args.exp}")
    r_exp = _type_input(page, "input#cardExpiry", args.exp)
    print(f"[*] 填 CVV")
    r_cvv = _type_input(page, "input#cardCvc", args.cvv)
    print(f"[*] 填姓名 {args.name}")
    r_name = _type_input(page, "input#billingName", args.name)
    print(f"[*] 填 ZIP {args.zipcode}")
    r_zip = _type_input(page, "input#billingPostalCode", args.zipcode)

    r_phone = "skip"
    if args.phone:
        print(f"[*] 填电话 {args.phone}")
        r_phone = _type_input(page, "input#phoneNumber", args.phone)

    results = {
        "card": r_card, "exp": r_exp, "cvv": r_cvv, "name": r_name,
        "zip": r_zip, "phone": r_phone,
    }
    print(f"[fill] 结果: {results}")

    required_ok = all(results[k] == "ok" for k in ("card", "exp", "cvv", "name", "zip"))
    return required_ok


def submit_stripe_checkout(page) -> bool:
    """点击 Stripe Checkout 的订阅 / Subscribe 按钮。"""
    js = r"""
(() => {
  const btn = Array.from(document.querySelectorAll('button'))
    .find(b => /subscribe|start.*trial|start.*free|try.*free|claim|pay\b|订阅|开始试用|领取免费|立即购买|支付/i.test(b.innerText || '') && !b.disabled && b.offsetWidth > 0);
  if (!btn) return null;
  btn.click();
  return (btn.innerText || '').trim().slice(0, 80);
})()
"""
    try:
        r = page.run_js(js, as_expr=True)
        print(f"[submit] clicked: {r}")
        if not r:
            return False
    except Exception as e:
        print(f"[submit] 失败: {e}")
        return False

    # 点击后 3s 探查：URL 变化 + 是否出现 3DS iframe
    time.sleep(3)
    try:
        after_url = page.url or ""
        print(f"[submit] 3s 后 url={after_url[:140]}")
    except Exception:
        after_url = ""
    try:
        srcs = page.run_js(
            r"""
(() => JSON.stringify(Array.from(document.querySelectorAll('iframe')).map(f => (f.src||''))))()
""",
            as_expr=True,
        )
        import json as _j
        arr = _j.loads(srcs) if isinstance(srcs, str) else (srcs or [])
        iframes_3ds = [s for s in arr if "hcs.stripe.com" in s or "three_d_secure" in s.lower() or "/challenge" in s.lower()]
        print(f"[submit] 3s 后 iframe 总数={len(arr)}, 3DS 相关={len(iframes_3ds)}")
        for s in iframes_3ds:
            print(f"   · {s[:140]}")
    except Exception:
        pass
    return True


def _get_3ds_frame(page):
    """尝试拿到 3DS iframe 对应的 ChromiumFrame，失败返回 None。"""
    xpaths = [
        'xpath://iframe[contains(@src,"hcs.stripe.com")]',
        'xpath://iframe[contains(@src,"three_d_secure")]',
        'xpath://iframe[contains(@src,"challenge")]',
    ]
    for xp in xpaths:
        try:
            frame = page.get_frame(xp, timeout=1)
            if frame:
                return frame
        except Exception:
            continue
    return None


def _poll_sms_otp(sms_key: str, *, poll_timeout: int = 90, interval: int = 6):
    """轮询 SMS API 直到拿到 4-8 位 OTP，或超时。"""
    import requests as _req
    deadline = time.time() + poll_timeout
    last_err = None
    while time.time() < deadline:
        try:
            r = _req.get(
                f"http://a.62-us.com/api/get_sms?key={sms_key}", timeout=10
            )
            txt = r.text or ""
            # 匹配 4–8 位连续数字；优先挑最长的
            cands = re.findall(r"\b(\d{4,8})\b", txt)
            if cands:
                cands.sort(key=len, reverse=True)
                return cands[0]
        except Exception as e:
            last_err = e
        time.sleep(interval)
    if last_err:
        print(f"[otp] poll 最后一次错误: {last_err}")
    return None


def _fill_otp_in_frame(frame, otp: str) -> bool:
    """在 3DS iframe 里找 OTP input 并填入。"""
    selectors = [
        'css:input[autocomplete="one-time-code"]',
        'css:input[inputmode="numeric"]',
        'css:input[type="tel"]',
        'css:input[type="text"]',
    ]
    for sel in selectors:
        try:
            el = frame.ele(sel, timeout=3)
            if el:
                el.input(otp)
                print(f"[3ds] OTP 已填入 ({sel})")
                return True
        except Exception:
            continue
    print("[3ds] 没找到 OTP input（可能 OOB 挑战）")
    return False


def _click_submit_in_frame(frame) -> bool:
    """在 3DS iframe 里点击提交按钮。"""
    selectors = [
        ('xpath', '//button[contains(translate(., "SUBMIT", "submit"), "submit")]'),
        ('xpath', '//button[contains(translate(., "VERIFY", "verify"), "verify")]'),
        ('xpath', '//button[contains(translate(., "CONTINUE", "continue"), "continue")]'),
        ('xpath', '//button[contains(., "确认")]'),
        ('xpath', '//button[contains(., "继续")]'),
        ('css', 'button[type="submit"]'),
        ('css', 'input[type="submit"]'),
    ]
    for kind, sel in selectors:
        try:
            el = frame.ele(f"{kind}:{sel}", timeout=2)
            if el:
                el.click()
                print(f"[3ds] 提交按钮已点击 ({kind}:{sel[:50]})")
                return True
        except Exception:
            continue
    print("[3ds] 没找到提交按钮")
    return False


def wait_for_completion(page, *, phone=None, sms_key=None, timeout=240) -> str:
    """
    等回跳 grok.com（success）或处理 3DS iframe 挑战。

    状态：
      - success: 回到 grok.com 且离开 checkout.stripe.com
      - declined: Stripe Checkout 页出现拒付/错误文案
      - timeout: 超时
      - 3ds_no_input: 检测到 3DS 但找不到 OTP 输入框（疑似 OOB）
      - sms_timeout: OTP poll 超时
    """
    deadline = time.time() + timeout
    handled_otp = False
    no_input_warned = False
    last_error_text = ""

    # 拒付/错误关键词。前半是英文（Stripe 默认），后半是中文（grok.com 中文站）
    error_patterns = [
        "card was declined", "card has been declined", "declined", "不允许使用该卡",
        "insufficient funds", "余额不足",
        "incorrect", "invalid", "无效", "错误",
        "authentication failed", "未通过验证", "verification failed",
        "try another", "尝试其他", "尝试使用其他",
        "not supported", "不支持",
        "do not honor", "未获授权",
        "risk", "风险",
    ]

    while time.time() < deadline:
        try:
            url = page.url or ""
        except Exception:
            url = ""

        if url and "grok.com" in url and "checkout.stripe.com" not in url:
            print(f"[*] 已回跳 grok.com: {url[:120]}")
            return "success"

        # 扫 Stripe Checkout 页面错误文案（iframe 之外的主页面，拒付的错误通常渲染在这里）
        if "checkout.stripe.com" in url:
            try:
                body_text = page.run_js(
                    "(() => (document.body && document.body.innerText || '').slice(-1200))()",
                    as_expr=True,
                ) or ""
                body_low = str(body_text).lower()
                hit = next((p for p in error_patterns if p.lower() in body_low), None)
                if hit:
                    if body_text != last_error_text:
                        print(f"[*] 检测到 Stripe 错误文案（命中 {hit!r}）: {str(body_text)[-400:]}")
                        last_error_text = body_text
                    return "declined"
            except Exception:
                pass

        # 扫 iframe
        frames_js = r"""
(() => {
  const fs = Array.from(document.querySelectorAll('iframe')).map(f => (f.src||''));
  return JSON.stringify(fs);
})()
"""
        srcs = []
        try:
            raw = page.run_js(frames_js, as_expr=True)
            import json as _j
            srcs = _j.loads(raw) if isinstance(raw, str) else (raw or [])
        except Exception:
            pass
        has_3ds = any(
            ("hcs.stripe.com" in s) or ("three_d_secure" in s.lower()) or ("/challenge" in s.lower())
            for s in srcs
        )

        if has_3ds and not handled_otp:
            print("[*] 检测到 3DS iframe")
            # 给 iframe 2s 挂载内容
            time.sleep(3)
            frame = _get_3ds_frame(page)
            if not frame:
                print("[3ds] get_frame 失败，稍后重试")
                time.sleep(3)
                continue

            if not sms_key:
                print("[3ds] 未提供 --sms-key，无法取 OTP；等回跳超时")
                handled_otp = True
                continue

            print("[3ds] 开始 poll SMS OTP...")
            otp = _poll_sms_otp(sms_key, poll_timeout=90)
            if not otp:
                print("[3ds] SMS 超时，未拿到 OTP")
                return "sms_timeout"
            print(f"[3ds] 拿到 OTP: {otp}")

            if not _fill_otp_in_frame(frame, otp):
                if not no_input_warned:
                    print("[3ds] 疑似 OOB（银行 app 确认）。若卡确实是 OOB 型，等超时失败")
                    no_input_warned = True
                # 继续外层循环等超时
                handled_otp = True
                continue

            # 点提交
            if not _click_submit_in_frame(frame):
                # OTP 填了但按钮没点到，继续等可能自动提交
                print("[3ds] 未点到提交按钮，等待自动提交或超时")
            handled_otp = True

        time.sleep(2)

    if handled_otp and not no_input_warned:
        # 填了 OTP 但没回跳
        return "3ds_failed"
    if no_input_warned:
        return "3ds_no_input"
    return "timeout"


def main():
    parser = argparse.ArgumentParser(description="SuperGrok 3-day trial 绑卡")
    parser.add_argument("--sso", required=True, help="SSO token 或 sso 文件路径")
    parser.add_argument("--dry-run", action="store_true",
                        help="仅 dump Stripe Checkout DOM 后退出（默认关，真实填卡）")
    parser.add_argument("--proxy-url", help="完整代理 URL（含 user:pass），优先级高于 --proxy-file")
    parser.add_argument("--proxy-file", help="代理列表文件，一行一个 URL，随机选一个")
    parser.add_argument("--expect-region", default="US", help="期望代理国家代码（默认 US）")
    parser.add_argument("--expect-state", default="MI", help="期望代理州 2 字母代码（默认 MI，与卡账单地址对齐）")
    parser.add_argument("--skip-geo-check", action="store_true", help="跳过代理省份校验（调试用，绑卡时别用）")
    parser.add_argument("--card", help="卡号，绑卡时传入")
    parser.add_argument("--exp", help="有效期 MM/YY，例如 06/30")
    parser.add_argument("--cvv", help="CVV")
    parser.add_argument("--name", help="持卡人姓名")
    parser.add_argument("--addr1", help="账单地址第一行")
    parser.add_argument("--city", help="城市")
    parser.add_argument("--state", help="州 2 字母代码，例如 MI")
    parser.add_argument("--zip", dest="zipcode", help="ZIP")
    parser.add_argument("--country", default="US", help="国家代码（默认 US）")
    parser.add_argument("--phone", help="接码手机号（3DS OTP 用）")
    parser.add_argument("--sms-key", dest="sms_key", help="a.62-us.com API key")
    parser.add_argument("--capture-xhr", action="store_true", help="把 grok.com / stripe.com 的 XHR dump 到 logs/stripe_xhr_<ts>.jsonl（用于协议分析）")
    args = parser.parse_args()

    log_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(BASE_DIR, "logs", f"bind_{log_ts}_p{os.getpid()}.log")

    sso = read_sso(args.sso)
    sso_prefix = sso[:16]
    print(f"[*] SSO 前 16 字符: {sso_prefix}...")

    proxy = pick_proxy_from_url_or_file(args.proxy_url, args.proxy_file)
    masked = mask_proxy_url(proxy)
    print(f"[*] 使用代理: {masked}")

    if not args.skip_geo_check:
        info = verify_proxy_region(proxy, args.expect_region, args.expect_state)
        print(f"[geo] {info.get('country')}/{info.get('region')} {info.get('city', '')} ip={info.get('ip', '')} (via {info.get('source', '')})")
    else:
        print("[geo] 跳过省份校验")

    bind_status = None
    bind_detail = ""
    browser, page, forwarder = build_browser(proxy)
    capture = None
    if args.capture_xhr:
        xhr_path = os.path.join(BASE_DIR, "logs", f"stripe_xhr_{log_ts}_p{os.getpid()}.jsonl")
        capture = XHRCapture(page, xhr_path, ["stripe.com", "grok.com", "x.ai"]).start()
    try:
        print("[*] 打开 https://grok.com/")
        try:
            page.get("https://grok.com/")
        except Exception as e:
            print(f"[Warn] 打开异常: {e}")

        inject_sso(page, sso)
        print("[*] 重新跳到 https://grok.com/")
        page.get("https://grok.com/")

        print("[*] 等 Cloudflare...")
        if not wait_cf(page, timeout=30):
            print("[Error] Cloudflare 30s 仍未通过，放弃")
            bind_status, bind_detail = "cf_timeout", "cloudflare 30s 未通过"
            return 1
        print("[*] CF 通过")

        # 等 React 水合
        time.sleep(6)
        info = js_probe(page)
        print(f"[*] page={info.get('url')} title={info.get('title')!r} bodyLen={info.get('bodyLen')}")
        btns = info.get("btns") or []
        print(f"[*] 找到 {len(btns)} 个相关按钮:")
        for b in btns[:10]:
            print(f"   · [{b.get('tag')}] {b.get('text')!r} visible={b.get('rect')}")

        if not click_trial_button(page):
            print("[Error] 没找到可点击的试用/领取按钮（第一次点击）")
            bind_status, bind_detail = "no_trial_button", "首页找不到试用按钮"
            return 2

        # 第一次点击打开 modal（URL 变成 #subscribe）。等 modal 渲染
        time.sleep(5)
        info2 = js_probe(page)
        print(f"[*] modal 打开后 url={info2.get('url')}")

        # modal 里再点"领取免费优惠"才会跳 Stripe Checkout
        click_js = r"""
(() => {
  const el = Array.from(document.querySelectorAll('button, a'))
    .find(e => /领取免费优惠|Start.*free.*trial|Claim/i.test(e.innerText || '') && !e.disabled && e.offsetWidth > 0);
  if (el) { el.click(); return 'clicked: ' + (el.innerText || '').trim().slice(0, 80); }
  return null;
})()
"""
        try:
            res = page.run_js(click_js, as_expr=True)
            print(f"[click2] {res}")
            if not res:
                print("[Error] modal 里没找到 '领取免费优惠' 按钮")
                bind_status, bind_detail = "no_modal_button", "modal 找不到领取按钮"
                return 3
        except Exception as e:
            print(f"[Error] 第二次点击失败: {e}")
            bind_status, bind_detail = "modal_click_err", str(e)[:200]
            return 3

        # 等 Stripe Checkout 跳转完
        print("[*] 等待 Stripe Checkout 加载...")
        checkout_deadline = time.time() + 30
        while time.time() < checkout_deadline:
            try:
                url = page.url or ""
                if "checkout.stripe.com" in url:
                    break
            except Exception:
                pass
            time.sleep(1)
        url = page.url
        print(f"[*] 当前 url: {url[:140]}")
        if "checkout.stripe.com" not in url:
            print("[Error] 未跳到 Stripe Checkout")
            bind_status, bind_detail = "no_checkout", f"url={url[:140]}"
            return 4

        # 等页面就绪（Stripe Checkout SPA，React 水合可能很慢）
        print("[*] 等 Stripe Checkout 就绪（#cardNumber 可见）...")
        ready = False
        for i in range(90):
            time.sleep(1)
            try:
                stat = page.run_js(
                    r"""
(() => JSON.stringify({
  card: !!document.querySelector('input#cardNumber'),
  inputs: document.querySelectorAll('input').length,
  selects: document.querySelectorAll('select').length,
  iframes: document.querySelectorAll('iframe').length,
}))()
""",
                    as_expr=True,
                )
                import json as _j
                s = _j.loads(stat) if isinstance(stat, str) else (stat or {})
                if s.get("card"):
                    ready = True
                    break
                if (i + 1) % 10 == 0:
                    print(f"[*] Checkout 等待 {i+1}s: inputs={s.get('inputs')} selects={s.get('selects')} iframes={s.get('iframes')} card={s.get('card')}")
            except Exception as e:
                if (i + 1) % 10 == 0:
                    print(f"[*] Checkout 等待 {i+1}s: run_js 错误 {str(e)[:120]}")
        print(f"[*] Checkout 就绪: ready={ready}")
        if not ready:
            print(f"[Warn] Stripe Checkout 90s 未就绪")
            if not args.dry_run:
                bind_status, bind_detail = "checkout_not_ready", "cardNumber 未出现"
                return 5
        else:
            print("[*] Stripe Checkout 就绪")

        if args.dry_run:
            dump_js = r"""
(() => {
  function snap(ctx) {
    return {
      url: ctx.location.href, title: ctx.document.title,
      inputs: Array.from(ctx.document.querySelectorAll('input')).map(i => ({
        name: i.name, id: i.id, type: i.type, placeholder: i.placeholder,
        autocomplete: i.autocomplete, ariaLabel: i.getAttribute('aria-label'),
      })),
      selects: Array.from(ctx.document.querySelectorAll('select')).map(s => ({
        name: s.name, id: s.id, autocomplete: s.autocomplete,
        options: Array.from(s.options).slice(0, 60).map(o => ({value: o.value, text: o.text})),
      })),
      iframes: Array.from(ctx.document.querySelectorAll('iframe')).map(f => ({
        src: (f.src||'').slice(0,250), title: f.title, name: f.name, id: f.id, w: f.offsetWidth, h: f.offsetHeight,
      })),
      btns: Array.from(ctx.document.querySelectorAll('button')).slice(0, 20).map(b => ({
        text: (b.innerText||'').trim().slice(0, 80), type: b.type, disabled: b.disabled,
      })),
      bodyText: (ctx.document.body?.innerText || '').slice(0, 2000),
    };
  }
  const out = { main: snap(window), sameOriginFrames: [] };
  for (const f of Array.from(document.querySelectorAll('iframe'))) {
    try {
      if (f.contentDocument) {
        out.sameOriginFrames.push({ src: f.src, title: f.title, name: f.name, id: f.id, snap: snap(f.contentWindow) });
      }
    } catch (e) { /* cross-origin */ }
  }
  return JSON.stringify(out);
})()
"""
            try:
                import json as _j
                raw = page.run_js(dump_js, as_expr=True)
                d = _j.loads(raw) if isinstance(raw, str) else raw
                print("\n========== Stripe Checkout DOM dump ==========")
                def _print_snap(label, s):
                    print(f"\n>>> {label}")
                    print(f"  URL: {str(s.get('url', ''))[:160]}")
                    print(f"  Title: {s.get('title')}")
                    print(f"  inputs ({len(s.get('inputs') or [])}):")
                    for i in s.get("inputs") or []:
                        print(f"    · name={i.get('name')!r} id={i.get('id')!r} type={i.get('type')!r} "
                              f"autocomplete={i.get('autocomplete')!r} placeholder={i.get('placeholder')!r}")
                    print(f"  selects ({len(s.get('selects') or [])}):")
                    for sel in s.get("selects") or []:
                        print(f"    · name={sel.get('name')!r} id={sel.get('id')!r} autocomplete={sel.get('autocomplete')!r}")
                        for o in (sel.get("options") or [])[:6]:
                            print(f"        - {o.get('value')!r} = {o.get('text')!r}")
                    print(f"  iframes ({len(s.get('iframes') or [])}):")
                    for f in s.get("iframes") or []:
                        print(f"    · id={f.get('id')!r} name={f.get('name')!r} title={f.get('title')!r} {f.get('w')}x{f.get('h')} src={str(f.get('src') or '')[:180]}")
                    print(f"  buttons ({len(s.get('btns') or [])}):")
                    for b in s.get("btns") or []:
                        print(f"    · [{b.get('type')}] {b.get('text')!r} disabled={b.get('disabled')}")
                    print(f"  body[:800]: {(s.get('bodyText') or '')[:800]}")

                _print_snap("main", d.get("main") or {})
                for fr in d.get("sameOriginFrames") or []:
                    _print_snap(f"iframe id={fr.get('id')!r} src={str(fr.get('src') or '')[:100]}", fr.get("snap") or {})
                print("=" * 48)
            except Exception as e:
                print(f"[dump] 失败: {e}")

            print("\n[*] dry-run：已到 Stripe Checkout。不填卡，保留 120s 观察。")
            bind_status, bind_detail = "dry_run", "dumped"
            time.sleep(120)
            return 0

        # 必填字段检查（grok.com Stripe Checkout：卡号/有效期/CVV/姓名/ZIP/国家；phone 可选但建议填）
        required = {
            "card": args.card, "exp": args.exp, "cvv": args.cvv,
            "name": args.name, "zip": args.zipcode,
        }
        missing = [k for k, v in required.items() if not v]
        if missing:
            print(f"[Error] 以下参数缺失，无法填卡: {missing}")
            bind_status, bind_detail = "args_missing", ",".join(missing)
            return 6

        print(
            f"[CONFIRM] 即将提交 | 卡末四={args.card[-4:]} | "
            f"ZIP={args.zipcode} | phone={args.phone or '<none>'} | "
            f"接码={(args.sms_key or '')[:8]}*** | 5s 后继续 (Ctrl+C 中止)"
        )
        time.sleep(5)

        if not fill_stripe_checkout(page, args):
            print("[Error] 填表失败")
            bind_status, bind_detail = "fill_failed", "必填字段未全部成功"
            return 7

        if not submit_stripe_checkout(page):
            print("[Error] 提交失败")
            bind_status, bind_detail = "submit_failed", "提交按钮未点到"
            return 8

        # 3DS 或等订阅激活
        final_status = wait_for_completion(page, phone=args.phone, sms_key=args.sms_key, timeout=240)
        print(f"[*] 最终状态: {final_status}")
        bind_status = final_status
        bind_detail = f"wait_for_completion={final_status}"
        return 0 if final_status == "success" else 9

    finally:
        if capture is not None:
            try:
                capture.stop()
                print(f"[capture] XHR 捕获已停止 -> {capture.out_path}")
            except Exception:
                pass
        try:
            browser.quit()
        except Exception:
            pass
        if forwarder is not None:
            try:
                forwarder.stop()
            except Exception:
                pass
        if bind_status is not None:
            try:
                append_bind_log(log_path, sso_prefix, masked, bind_status, bind_detail)
                print(f"[log] 写入 {log_path}")
            except Exception as e:
                print(f"[log] 写入失败: {e}")


if __name__ == "__main__":
    sys.exit(main() or 0)
