from __future__ import annotations

import os
import random
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional
from urllib.parse import urlsplit, urlunsplit


DEFAULT_PROXY_CHECK_URL = "https://api.ipify.org?format=json"


def normalize_proxy_url(raw_proxy: str) -> str:
    raw = str(raw_proxy or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "http://" + raw
    return raw


def mask_proxy_url(proxy_url: str) -> str:
    normalized = normalize_proxy_url(proxy_url)
    parsed = urlsplit(normalized)
    if not parsed.username:
        return normalized
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    return urlunsplit((parsed.scheme, f"***:***@{host}{port}", parsed.path, parsed.query, parsed.fragment))


def _dedupe_preserving_order(values: Iterable[str]) -> list[str]:
    seen = set()
    result = []
    for value in values:
        normalized = normalize_proxy_url(value)
        if not normalized or normalized.startswith("#") or normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)
    return result


@dataclass
class ProxyPool:
    proxies: list[str]
    source_file: Optional[str] = None
    mode: str = "random"
    remove_bad: bool = True
    bad_file: Optional[str] = None
    _cursor: int = field(default=0, init=False, repr=False)

    def __post_init__(self) -> None:
        self.proxies = _dedupe_preserving_order(self.proxies)
        if self.bad_file is None and self.source_file:
            self.bad_file = self.source_file + ".bad"

    def choose(self) -> str:
        if not self.proxies:
            raise RuntimeError("代理池为空")
        if self.mode == "sequential":
            proxy = self.proxies[self._cursor % len(self.proxies)]
            self._cursor += 1
            return proxy
        return random.choice(self.proxies)

    def mark_bad(self, proxy: str) -> None:
        normalized = normalize_proxy_url(proxy)
        if not normalized:
            return
        self.proxies = [candidate for candidate in self.proxies if candidate != normalized]
        if self.bad_file:
            with open(self.bad_file, "a", encoding="utf-8") as f:
                f.write(normalized + "\n")
        if self.remove_bad and self.source_file:
            self.persist()

    def persist(self) -> None:
        if not self.source_file:
            return
        with open(self.source_file, "w", encoding="utf-8") as f:
            for proxy in self.proxies:
                f.write(proxy + "\n")


def load_proxy_pool_from_config(config: dict, base_dir: str) -> ProxyPool:
    proxy_file = str(config.get("browser_proxy_file", "") or "").strip()
    mode = str(config.get("browser_proxy_mode", "random") or "random").strip().lower()
    remove_bad = bool(config.get("browser_proxy_remove_bad", True))

    proxies: list[str] = []
    source_file = None

    if proxy_file:
        source_file = proxy_file if os.path.isabs(proxy_file) else os.path.join(base_dir, proxy_file)
        if os.path.isfile(source_file):
            with open(source_file, "r", encoding="utf-8") as f:
                proxies.extend(line.strip() for line in f)

    if not proxies:
        configured = config.get("browser_proxies")
        if isinstance(configured, list):
            proxies.extend(str(item).strip() for item in configured)

    if not proxies:
        fallback = str(config.get("browser_proxy", "") or config.get("proxy", "") or "").strip()
        if fallback:
            proxies.append(fallback)

    return ProxyPool(proxies, source_file=source_file, mode=mode, remove_bad=remove_bad)


def is_proxy_working(
    proxy_url: str,
    check_url: str = DEFAULT_PROXY_CHECK_URL,
    timeout: int = 12,
) -> bool:
    import requests
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    normalized = normalize_proxy_url(proxy_url)
    try:
        response = requests.get(
            check_url,
            proxies={"http": normalized, "https": normalized},
            timeout=timeout,
            verify=False,
        )
        return 200 <= response.status_code < 400
    except Exception:
        return False


def choose_working_proxy(
    pool: ProxyPool,
    checker: Optional[Callable[[str], bool]] = None,
    max_attempts: int = 5,
) -> str:
    if checker is None:
        checker = is_proxy_working

    attempts = 0
    limit = max_attempts if max_attempts > 0 else len(pool.proxies)
    while pool.proxies and attempts < limit:
        attempts += 1
        proxy = pool.choose()
        if checker(proxy):
            return proxy
        pool.mark_bad(proxy)

    raise RuntimeError("代理池没有可用代理")
