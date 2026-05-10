"""
SuperGrok 订阅 POC — 单账号、半自动、仅调研。

流程：
1. 读取一个 SSO token（命令行或 --sso-file 指定）
2. 启动浏览器（和注册脚本一致，使用代理 + 可选扩展）
3. 打开 https://grok.com/，把 SSO 作为 cookie 注入后刷新
4. 跳到升级页（默认 /pricing，按实际结构再调整），用户观察 UI
5. 保持浏览器不退出，给用户 15 分钟手动操作或 Ctrl+C 结束

绑卡流程（filling Stripe iframe、3DS 处理等）在 POC 成功后再做自动化。
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import tempfile
import time

from DrissionPage import Chromium, ChromiumOptions

BASE_DIR = os.path.dirname(__file__)
sys.path.insert(0, BASE_DIR)

from proxy_pool import (  # noqa: E402
    choose_working_proxy,
    is_proxy_working,
    load_proxy_pool_from_config,
    mask_proxy_url,
)
from proxy_auth_forwarder import start_proxy_auth_forwarder  # noqa: E402


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def load_app_config() -> dict:
    import json
    p = os.path.join(BASE_DIR, "config.json")
    if os.path.isfile(p):
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def build_browser(proxy_url: str) -> tuple[Chromium, object, object]:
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

    forwarder = None
    effective_proxy = ""
    if proxy_url:
        forwarder = start_proxy_auth_forwarder(proxy_url)
        effective_proxy = forwarder.proxy_url if forwarder else proxy_url
        co.set_proxy(effective_proxy)
        print(f"[*] 使用代理: {effective_proxy} -> {mask_proxy_url(proxy_url)}")

    profile = tempfile.mkdtemp(prefix="chrome_sub_")
    co.set_user_data_path(profile)
    co.set_local_port(_find_free_port())

    browser = Chromium(co)
    tabs = browser.get_tabs()
    page = tabs[-1] if tabs else browser.new_tab()
    return browser, page, forwarder


def read_sso(path_or_value: str) -> str:
    if os.path.isfile(path_or_value):
        with open(path_or_value, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    return line
        raise SystemExit(f"文件为空: {path_or_value}")
    return path_or_value.strip()


def inject_sso(page, sso: str) -> None:
    for domain in (".grok.com", "grok.com", ".x.ai", "accounts.x.ai"):
        try:
            page.set.cookies(
                {
                    "name": "sso",
                    "value": sso,
                    "domain": domain,
                    "path": "/",
                    "secure": True,
                }
            )
        except Exception as e:
            print(f"[Warn] 注入 cookie 到 {domain} 失败: {e}")
    print("[*] SSO cookie 已注入。")


def diagnose(page, *, deep: bool = False) -> None:
    """Print page title + login state + relevant cookies. deep=True also dumps iframes and prices."""
    try:
        title = ""
        try:
            title = page.title or ""
        except Exception:
            pass
        cookies = []
        try:
            cookies = page.cookies(all_domains=True, all_info=True) or []
        except Exception as e:
            print(f"[diag] cookies 读取失败: {e}")

        relevant = []
        for c in cookies:
            if isinstance(c, dict):
                name = str(c.get("name", ""))
                dom = str(c.get("domain", ""))
                val = str(c.get("value", ""))
            else:
                name = str(getattr(c, "name", ""))
                dom = str(getattr(c, "domain", ""))
                val = str(getattr(c, "value", ""))
            if any(d in dom for d in ("grok.com", "x.ai", "x.com")):
                relevant.append((name, dom, val[:20] + "..." if len(val) > 20 else val))

        js = r"""
(() => {
  try {
    const bt = document.body ? (document.body.innerText || '').slice(0, 600) : '';
    const btns = Array.from(document.querySelectorAll('button, a'))
      .filter(el => /log\s*in|sign\s*in|sign\s*up|登录|注册|subscribe|upgrade|plan|SuperGrok|trial|免费|试用|开通|升级/i.test(el.innerText || ''))
      .slice(0, 15)
      .map(el => ({text: (el.innerText || '').trim().slice(0, 80), href: el.href || '', tag: el.tagName}));
    const iframes = Array.from(document.querySelectorAll('iframe')).map(f => ({src: f.src, title: f.title, name: f.name}));
    const prices = Array.from(document.querySelectorAll('*'))
      .filter(el => /\$\d|USD|每月|per month|\/mo|Free|免费/i.test(el.innerText || '') && (el.innerText || '').length < 120)
      .slice(0, 15)
      .map(el => (el.innerText || '').trim().slice(0, 120));
    return JSON.stringify({title: document.title, url: location.href, bodyText: bt, interestingLinks: btns, iframes: iframes, prices: prices});
  } catch (e) { return JSON.stringify({error: String(e)}); }
})()
"""
        probe = None
        try:
            probe = page.run_js(js, as_expr=True)
        except Exception as e:
            print(f"[diag] DOM probe 失败: {e}")

        print(f"[diag] title={title!r} cookies(x.ai/grok)={len(relevant)}")
        for name, dom, val in relevant:
            print(f"   · {name} @ {dom} = {val}")
        print(f"[diag] probe type={type(probe).__name__} value={str(probe)[:80]!r}")
        if probe is not None:
            import json as _json
            d = None
            if isinstance(probe, str):
                try:
                    d = _json.loads(probe)
                except Exception:
                    print(f"[diag] probe raw (str): {probe[:300]}")
            elif isinstance(probe, dict):
                d = probe
            else:
                print(f"[diag] probe raw ({type(probe).__name__}): {str(probe)[:300]}")
            if d:
                print(f"[diag] interesting links:")
                for lk in d.get("interestingLinks") or []:
                    print(f"   · [{lk.get('tag')}] {lk.get('text')!r} -> {lk.get('href')}")
                if deep:
                    print(f"[diag] iframes:")
                    for f in d.get("iframes") or []:
                        print(f"   · {f.get('name')!r} title={f.get('title')!r} src={f.get('src')}")
                    print(f"[diag] price-like texts:")
                    for p in d.get("prices") or []:
                        print(f"   · {p}")
                bt = d.get("bodyText") or ""
                if bt:
                    print(f"[diag] body snippet: {bt[:500]}...")
    except Exception as e:
        print(f"[diag] 诊断整体失败: {e}")


def pick_proxy(app_config: dict) -> str:
    pool = load_proxy_pool_from_config(app_config, BASE_DIR)
    if not pool.proxies:
        return str(app_config.get("browser_proxy", "") or "")

    check = app_config.get("proxy_check", {}) or {}
    if not bool(check.get("enabled", app_config.get("browser_proxy_check", True))):
        return pool.choose()

    check_url = str(check.get("url", "") or "").strip() or None
    timeout = int(check.get("timeout", 12) or 12)

    def ok(proxy_url: str) -> bool:
        kwargs = {"timeout": timeout}
        if check_url:
            kwargs["check_url"] = check_url
        return is_proxy_working(proxy_url, **kwargs)

    return choose_working_proxy(pool, checker=ok, max_attempts=int(check.get("max_attempts", 8) or 8))


def main():
    parser = argparse.ArgumentParser(description="SuperGrok 订阅 POC")
    parser.add_argument("--sso", required=True, help="SSO token 字符串或 sso 文件路径")
    parser.add_argument(
        "--start-url",
        default="https://grok.com/",
        help="首次访问的 URL（注入 cookie 前，为了设置域名上下文）",
    )
    parser.add_argument(
        "--post-url",
        default="https://grok.com/",
        help="注入 SSO 后跳转的 URL（先留首页，观察 UI 后再填升级页）",
    )
    parser.add_argument(
        "--keep-open",
        type=int,
        default=900,
        help="打开后保留多久（秒）让用户手动操作或观察（默认 900s=15min）",
    )
    parser.add_argument(
        "--probe-urls",
        default="https://grok.com/plans,https://grok.com/subscription,https://grok.com/settings,https://grok.com/pricing,https://accounts.x.ai/subscribe,https://accounts.x.ai/billing",
        help="逗号分隔的候选 URL，逐一访问并打印重定向结果",
    )
    args = parser.parse_args()

    sso = read_sso(args.sso)
    print(f"[*] SSO 前 16 字符: {sso[:16]}...")

    app_config = load_app_config()
    proxy_url = pick_proxy(app_config)
    if not proxy_url:
        print("[Warn] 未配置代理，将直连，可能触发 Cloudflare/region block")

    browser, page, forwarder = build_browser(proxy_url)
    try:
        print(f"[*] 打开 {args.start_url}")
        try:
            page.get(args.start_url)
        except Exception as e:
            print(f"[Warn] 首次打开异常: {e}，继续注入 cookie")

        inject_sso(page, sso)
        print(f"[*] 跳到 {args.post_url}")
        page.get(args.post_url)
        time.sleep(3)
        diagnose(page)

        # 探测候选升级 URL
        for candidate in [u.strip() for u in args.probe_urls.split(",") if u.strip()]:
            print(f"\n[*] 探测 {candidate}")
            try:
                page.get(candidate)
            except Exception as e:
                print(f"[Warn] 访问失败: {e}")
                continue
            # 等 Cloudflare Turnstile 过挑战，最多 25s
            cf_deadline = time.time() + 25
            while time.time() < cf_deadline:
                try:
                    t = (page.title or "").strip()
                    if t and "请稍候" not in t and "Just a moment" not in t:
                        break
                except Exception:
                    pass
                time.sleep(1)
            try:
                print(f"[*] 到达 url={page.url}")
            except Exception:
                pass
            diagnose(page, deep=True)

        print(
            f"[*] 浏览器保持打开 {args.keep_open}s，观察 URL/网络/DOM；"
            "到时自动退出或 Ctrl+C 提前结束。"
        )
        deadline = time.time() + max(30, args.keep_open)
        last_url = None
        while time.time() < deadline:
            try:
                time.sleep(5)
                url = page.url
                if url != last_url:
                    print(f"  [tick] url={url}")
                    diagnose(page)
                    last_url = url
                else:
                    print(f"  [tick] url={url}")
            except KeyboardInterrupt:
                print("[*] 用户中断")
                break
            except Exception:
                pass
    finally:
        try:
            browser.quit()
        except Exception:
            pass
        if forwarder is not None:
            try:
                forwarder.stop()
            except Exception:
                pass


if __name__ == "__main__":
    main()
