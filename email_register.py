
from __future__ import annotations

from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
import imaplib
import json
import logging
import random
import re
import string
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from curl_cffi import requests as curl_requests
except ImportError:
    curl_requests = None

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ============================================================
# DuckMail 配置（从 config.json 加载）
# ============================================================

_config_path = Path(__file__).parent / "config.json"
_conf: Dict[str, Any] = {}
if _config_path.exists():
    with _config_path.open("r", encoding="utf-8") as _f:
        _conf = json.load(_f)

DUCKMAIL_API_BASE = str(_conf.get("duckmail_api_base", "https://api.duckmail.sbs"))
DUCKMAIL_BEARER = str(_conf.get("duckmail_bearer", ""))
DUCKMAIL_DOMAIN = str(_conf.get("duckmail_domain", "duckmail.sbs")).strip() or "duckmail.sbs"
# 某些机房 IP 读 Microsoft Graph 收件箱会被拒(HTTP 401)，但 IMAP 仍可用；置 true 直接走 IMAP。
OUTLOOK_USE_IMAP = bool(_conf.get("outlook_use_imap", False))
PROXY = str(_conf.get("proxy", ""))
EMAIL_PROVIDER = str(_conf.get("email_provider", "duckmail")).strip().lower() or "duckmail"


def _local_path(value: str, default_name: str) -> Path:
    raw = str(value or "").strip() or default_name
    path = Path(raw)
    if path.is_absolute():
        return path
    return Path(__file__).parent / path


ACCOUNTS_FILE = _local_path(
    str(_conf.get("accounts_file", "") or _conf.get("outlook_accounts_file", "")),
    "accounts.txt",
)
ACCOUNTS_STATE_FILE = _local_path(
    str(_conf.get("accounts_state_file", "") or _conf.get("outlook_state_file", "")),
    "accounts_state.json",
)
ACCOUNTS_POOL_LOCK = ACCOUNTS_STATE_FILE.with_suffix(ACCOUNTS_STATE_FILE.suffix + ".lock")


import fcntl
from contextlib import contextmanager


@contextmanager
def _pool_lock(timeout: float = 30.0):
    ACCOUNTS_POOL_LOCK.parent.mkdir(parents=True, exist_ok=True)
    fd = open(ACCOUNTS_POOL_LOCK, "a+")
    start = time.time()
    while True:
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.time() - start > timeout:
                fd.close()
                raise Exception(f"获取账号池锁超时 ({timeout}s): {ACCOUNTS_POOL_LOCK}")
            time.sleep(0.1)
    try:
        yield
    finally:
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
        finally:
            fd.close()

# ============================================================
# 适配层：为 DrissionPage_example.py 提供简单接口
# ============================================================

_temp_email_cache: Dict[str, str] = {}
_outlook_account_cache: Dict[str, Dict[str, str]] = {}


def get_email_and_token() -> Tuple[Optional[str], Optional[str]]:
    """
    创建/选取邮箱并返回 (email, mail_token)。
    供 DrissionPage_example.py 调用。
    """
    if EMAIL_PROVIDER == "outlook":
        account = pick_next_outlook_account()
        email = account["email"]
        _outlook_account_cache[_normalize_email(email)] = account
        print(f"[*] Outlook 邮箱已取出: {email}")
        return email, f"outlook:{_normalize_email(email)}"

    if EMAIL_PROVIDER != "duckmail":
        raise Exception(f"不支持的 email_provider: {EMAIL_PROVIDER}")

    email, _password, mail_token = create_temp_email()
    if email and mail_token:
        _temp_email_cache[email] = mail_token
        return email, mail_token
    return None, None


def get_oai_code(dev_token: str, email: str, timeout: int = 180) -> Optional[str]:
    """
    轮询邮箱获取 OTP 验证码。
    供 DrissionPage_example.py 调用。

    Returns:
        验证码字符串（去除连字符，如 "MM0SF3"）或 None
    """
    if EMAIL_PROVIDER == "outlook" or str(dev_token or "").startswith("outlook:"):
        account = _get_cached_or_file_outlook_account(email)
        code = wait_for_outlook_verification_code(account=account, timeout=timeout)
    else:
        code = wait_for_verification_code(mail_token=dev_token, timeout=timeout)
    if code:
        code = code.replace("-", "")
    return code


def mark_email_used(email: str) -> None:
    """注册成功后标记邮箱已使用；非 Outlook provider 下为 no-op。"""
    if EMAIL_PROVIDER == "outlook":
        mark_outlook_account_used(email)


# ============================================================
# Outlook / Hotmail 账号池
# ============================================================


def _normalize_email(email: str) -> str:
    return str(email or "").strip().lower()


def parse_outlook_account_line(line: str) -> Optional[Dict[str, str]]:
    """解析 `email----password----client_id----refresh_token` 行。"""
    raw = str(line or "").strip()
    if not raw or raw.startswith("#"):
        return None

    parts = [part.strip() for part in raw.split("----")]
    if len(parts) != 4 or not all(parts):
        return None

    return {
        "email": parts[0],
        "password": parts[1],
        "client_id": parts[2],
        "refresh_token": parts[3],
        "raw": raw,
    }


def serialize_outlook_account(account: Dict[str, str]) -> str:
    raw = str(account.get("raw", "") or "").strip()
    if parse_outlook_account_line(raw):
        return raw
    return "----".join(
        [
            str(account.get("email", "")).strip(),
            str(account.get("password", "")).strip(),
            str(account.get("client_id", "")).strip(),
            str(account.get("refresh_token", "")).strip(),
        ]
    )


def load_outlook_accounts(path: Path = ACCOUNTS_FILE) -> List[Dict[str, str]]:
    path = Path(path)
    if not path.exists():
        raise Exception(f"Outlook 账号池文件不存在: {path}")

    accounts: List[Dict[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        account = parse_outlook_account_line(line)
        if account:
            accounts.append(account)

    if not accounts:
        raise Exception(f"Outlook 账号池为空或格式不正确: {path}")
    return accounts


def load_outlook_state(path: Path = ACCOUNTS_STATE_FILE) -> Dict[str, List[str]]:
    path = Path(path)
    if not path.exists():
        return {"used": [], "attempted": [], "used_accounts": [], "attempted_accounts": []}

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        raw = {}

    used_accounts = _normalize_outlook_account_lines(raw.get("used_accounts", []))
    attempted_accounts = _normalize_outlook_account_lines(raw.get("attempted_accounts", []))
    used = {
        _state_entry_email(x) for x in raw.get("used", []) if _state_entry_email(x)
    } | {_state_entry_email(x) for x in used_accounts if _state_entry_email(x)}
    attempted = {
        _state_entry_email(x) for x in raw.get("attempted", []) if _state_entry_email(x)
    } | {_state_entry_email(x) for x in attempted_accounts if _state_entry_email(x)}
    attempted = [x for x in attempted if x not in set(used)]
    used = sorted(used)
    attempted = sorted(attempted)
    used_set = set(used)
    attempted_set = set(attempted)
    used_accounts = [line for line in used_accounts if _state_entry_email(line) in used_set]
    attempted_accounts = [
        line for line in attempted_accounts if _state_entry_email(line) in attempted_set
    ]
    return {
        "used": used,
        "attempted": attempted,
        "used_accounts": used_accounts,
        "attempted_accounts": attempted_accounts,
    }


def _state_entry_email(entry: str) -> str:
    raw = str(entry or "").strip()
    account = parse_outlook_account_line(raw)
    if account:
        return _normalize_email(account.get("email", ""))
    return _normalize_email(raw)


def _normalize_outlook_account_lines(lines: List[str]) -> List[str]:
    result: List[str] = []
    seen = set()
    for line in lines or []:
        account = parse_outlook_account_line(str(line or ""))
        if not account:
            continue
        normalized = serialize_outlook_account(account)
        email = _normalize_email(account["email"])
        if email in seen:
            continue
        seen.add(email)
        result.append(normalized)
    return result


def save_outlook_state(state: Dict[str, List[str]], path: Path = ACCOUNTS_STATE_FILE) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    used_accounts = _normalize_outlook_account_lines(state.get("used_accounts", []))
    attempted_accounts = _normalize_outlook_account_lines(state.get("attempted_accounts", []))
    used_from_accounts = {_state_entry_email(x) for x in used_accounts if _state_entry_email(x)}
    attempted_from_accounts = {
        _state_entry_email(x) for x in attempted_accounts if _state_entry_email(x)
    }
    normalized = {
        "used": sorted(
            {_state_entry_email(x) for x in state.get("used", []) if _state_entry_email(x)}
            | used_from_accounts
        ),
        "attempted": sorted(
            {
                _state_entry_email(x)
                for x in state.get("attempted", [])
                if _state_entry_email(x)
            }
            | attempted_from_accounts
        ),
        "used_accounts": used_accounts,
        "attempted_accounts": attempted_accounts,
    }
    used_set = set(normalized["used"])
    normalized["attempted"] = [x for x in normalized["attempted"] if x not in used_set]
    attempted_set = set(normalized["attempted"])
    normalized["used_accounts"] = [
        line for line in normalized["used_accounts"] if _state_entry_email(line) in used_set
    ]
    normalized["attempted_accounts"] = [
        line
        for line in normalized["attempted_accounts"]
        if _state_entry_email(line) in attempted_set
    ]
    path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")


def pick_next_outlook_account(
    accounts_path: Path = ACCOUNTS_FILE,
    state_path: Path = ACCOUNTS_STATE_FILE,
) -> Dict[str, str]:
    with _pool_lock():
        accounts = load_outlook_accounts(accounts_path)
        state = load_outlook_state(state_path)
        blocked = set(state.get("used", [])) | set(state.get("attempted", []))

        for account in accounts:
            email = _normalize_email(account.get("email", ""))
            if email and email not in blocked:
                state.setdefault("attempted", []).append(email)
                state.setdefault("attempted_accounts", []).append(serialize_outlook_account(account))
                save_outlook_state(state, state_path)
                return account

        raise Exception("Outlook 账号池已用完：没有未尝试的邮箱")


def mark_outlook_account_used(
    email: str,
    state_path: Path = ACCOUNTS_STATE_FILE,
    accounts_path: Path = ACCOUNTS_FILE,
) -> None:
    normalized_email = _normalize_email(email)
    if not normalized_email:
        return

    with _pool_lock():
        state = load_outlook_state(state_path)
        used = set(state.get("used", []))
        attempted = set(state.get("attempted", []))
        used_accounts = list(state.get("used_accounts", []))
        attempted_accounts = [
            line
            for line in state.get("attempted_accounts", [])
            if _state_entry_email(line) != normalized_email
        ]
        account = _find_outlook_account_by_email(normalized_email, accounts_path)
        if account:
            account_line = serialize_outlook_account(account)
            used_accounts = [
                line for line in used_accounts if _state_entry_email(line) != normalized_email
            ]
            used_accounts.append(account_line)
            remove_outlook_account_from_pool(normalized_email, accounts_path)
        used.add(normalized_email)
        attempted.discard(normalized_email)
        save_outlook_state(
            {
                "used": sorted(used),
                "attempted": sorted(attempted),
                "used_accounts": used_accounts,
                "attempted_accounts": attempted_accounts,
            },
            state_path,
        )


def remove_outlook_account_from_pool(
    normalized_email: str,
    accounts_path: Path = ACCOUNTS_FILE,
) -> bool:
    path = Path(accounts_path)
    if not path.exists():
        return False

    changed = False
    kept_lines: List[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        account = parse_outlook_account_line(line)
        if account and _normalize_email(account.get("email", "")) == normalized_email:
            changed = True
            continue
        kept_lines.append(line)

    if changed:
        path.write_text("\n".join(kept_lines).rstrip() + "\n", encoding="utf-8")
    return changed


def _find_outlook_account_by_email(
    normalized_email: str,
    accounts_path: Path = ACCOUNTS_FILE,
) -> Optional[Dict[str, str]]:
    account = _outlook_account_cache.get(normalized_email)
    if account:
        return account

    try:
        accounts = load_outlook_accounts(accounts_path)
    except Exception:
        return None
    for account in accounts:
        if _normalize_email(account.get("email", "")) == normalized_email:
            return account
    return None


def _get_cached_or_file_outlook_account(email: str) -> Dict[str, str]:
    normalized_email = _normalize_email(email)
    account = _outlook_account_cache.get(normalized_email)
    if account:
        return account

    for account in load_outlook_accounts():
        if _normalize_email(account.get("email", "")) == normalized_email:
            _outlook_account_cache[normalized_email] = account
            return account

    raise Exception(f"Outlook 账号池中找不到邮箱: {email}")


def refresh_outlook_access_token_for_scope(account: Dict[str, str], scope: str) -> str:
    """使用 Outlook refresh_token 换取指定 scope 的 access token。"""
    token_url = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
    data = {
        "client_id": account["client_id"],
        "grant_type": "refresh_token",
        "refresh_token": account["refresh_token"],
        "scope": scope,
    }
    res = requests.post(token_url, data=data, timeout=25)
    if res.status_code != 200:
        try:
            error = res.json()
            detail = error.get("error_description") or error.get("error") or res.text
        except Exception:
            detail = res.text
        raise Exception(f"Outlook access token 刷新失败: HTTP {res.status_code} - {str(detail)[:240]}")

    payload = res.json()
    access_token = str(payload.get("access_token") or "").strip()
    if not access_token:
        raise Exception("Outlook access token 刷新失败: 响应中没有 access_token")

    new_refresh_token = str(payload.get("refresh_token") or "").strip()
    if new_refresh_token:
        account["refresh_token"] = new_refresh_token
    return access_token


GRAPH_MAIL_SCOPES = [
    "https://graph.microsoft.com/Mail.Read offline_access",
    "https://graph.microsoft.com/Mail.ReadWrite offline_access",
    "https://graph.microsoft.com/.default offline_access",
]


def refresh_outlook_access_token(account: Dict[str, str]) -> str:
    """使用 Outlook refresh_token 换取 Microsoft Graph access token。"""
    last_error: Optional[Exception] = None
    for scope in GRAPH_MAIL_SCOPES:
        try:
            return refresh_outlook_access_token_for_scope(account, scope)
        except Exception as e:
            last_error = e
    raise last_error or Exception("Outlook access token 刷新失败")


def refresh_outlook_imap_access_token(account: Dict[str, str]) -> str:
    """使用 Outlook refresh_token 换取 IMAP XOAUTH2 access token。"""
    return refresh_outlook_access_token_for_scope(
        account,
        "https://outlook.office.com/IMAP.AccessAsUser.All offline_access",
    )


def fetch_outlook_messages(access_token: str, top: int = 10) -> List[Dict[str, Any]]:
    url = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"
    headers = {"Authorization": f"Bearer {access_token}"}
    params = {
        "$top": str(max(1, min(int(top), 25))),
        "$select": "id,subject,bodyPreview,body,receivedDateTime,from",
        "$orderby": "receivedDateTime desc",
    }
    res = requests.get(url, headers=headers, params=params, timeout=25)
    if res.status_code != 200:
        raise Exception(f"Outlook 收件箱读取失败: HTTP {res.status_code} - {res.text[:240]}")
    data = res.json()
    rows = data.get("value") or []
    return [x for x in rows if isinstance(x, dict)]


def _message_received_after_start(message: Dict[str, Any], start_ts: float) -> bool:
    raw = str(message.get("receivedDateTime") or "").strip()
    if not raw:
        return True
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.timestamp() >= start_ts - 120
    except Exception:
        return True


def extract_code_from_outlook_message(message: Dict[str, Any]) -> Optional[str]:
    body = message.get("body") if isinstance(message.get("body"), dict) else {}
    content = "\n".join(
        [
            str(message.get("subject") or ""),
            str(message.get("bodyPreview") or ""),
            str(body.get("content") or ""),
        ]
    )
    return extract_verification_code(content)


def build_xoauth2_string(email_address: str, access_token: str) -> bytes:
    return f"user={email_address}\x01auth=Bearer {access_token}\x01\x01".encode("utf-8")


def _email_message_to_text(raw_message: bytes) -> Tuple[str, float]:
    msg = BytesParser(policy=policy.default).parsebytes(raw_message)
    parts: List[str] = [str(msg.get("Subject") or "")]

    received_ts = 0.0
    try:
        date_header = str(msg.get("Date") or "")
        if date_header:
            received_ts = parsedate_to_datetime(date_header).timestamp()
    except Exception:
        received_ts = 0.0

    if msg.is_multipart():
        for part in msg.walk():
            content_type = str(part.get_content_type() or "").lower()
            if content_type not in {"text/plain", "text/html"}:
                continue
            try:
                payload = part.get_content()
            except Exception:
                payload = ""
            if payload:
                parts.append(str(payload))
    else:
        try:
            payload = msg.get_content()
        except Exception:
            payload = ""
        if payload:
            parts.append(str(payload))

    return "\n".join(parts), received_ts


def fetch_outlook_imap_messages(account: Dict[str, str], access_token: str, limit: int = 10) -> List[Tuple[str, float]]:
    email_address = account["email"]
    messages: List[Tuple[str, float]] = []
    mail = imaplib.IMAP4_SSL("outlook.office365.com", 993)
    try:
        auth = build_xoauth2_string(email_address, access_token)
        mail.authenticate("XOAUTH2", lambda _challenge: auth)
        typ, _data = mail.select("INBOX", readonly=True)
        if typ != "OK":
            return []

        typ, data = mail.search(None, "ALL")
        if typ != "OK" or not data or not data[0]:
            return []

        ids = data[0].split()
        for msg_id in reversed(ids[-max(1, int(limit)):]):
            typ, msg_data = mail.fetch(msg_id, "(BODY.PEEK[])")
            if typ != "OK":
                continue
            raw = None
            for item in msg_data or []:
                if isinstance(item, tuple) and isinstance(item[1], bytes):
                    raw = item[1]
                    break
            if raw:
                messages.append(_email_message_to_text(raw))
    finally:
        try:
            mail.logout()
        except Exception:
            pass
    return messages


def wait_for_outlook_imap_verification_code(account: Dict[str, str], timeout: int = 120) -> Optional[str]:
    start_ts = time.time()
    deadline = start_ts + timeout
    access_token = refresh_outlook_imap_access_token(account)
    last_error: Optional[Exception] = None

    while time.time() < deadline:
        try:
            for content, received_ts in fetch_outlook_imap_messages(account, access_token, limit=10):
                if received_ts and received_ts < start_ts - 120:
                    continue
                code = extract_verification_code(content)
                if code:
                    print(f"[*] 从 Outlook IMAP 提取到验证码: {code}")
                    return code
        except Exception as e:
            last_error = e
        time.sleep(3)

    if last_error:
        print(f"[Warn] Outlook IMAP 验证码轮询最后一次错误: {last_error}")
    return None


def wait_for_outlook_verification_code(account: Dict[str, str], timeout: int = 120) -> Optional[str]:
    if OUTLOOK_USE_IMAP:
        return wait_for_outlook_imap_verification_code(account, timeout=timeout)

    start_ts = time.time()
    deadline = start_ts + timeout
    try:
        access_token = refresh_outlook_access_token(account)
    except Exception as graph_error:
        print(f"[Warn] Microsoft Graph 读信不可用，改用 Outlook IMAP: {graph_error}")
        return wait_for_outlook_imap_verification_code(account, timeout=timeout)

    last_error: Optional[Exception] = None
    graph_read_failures = 0

    while time.time() < deadline:
        try:
            messages = fetch_outlook_messages(access_token, top=10)
            for message in messages:
                if not _message_received_after_start(message, start_ts):
                    continue
                code = extract_code_from_outlook_message(message)
                if code:
                    print(f"[*] 从 Outlook 提取到验证码: {code}")
                    return code
        except Exception as e:
            last_error = e
            # Graph 读取持续失败(如机房 IP 被拒 401)，自动回退到 IMAP。
            graph_read_failures += 1
            if graph_read_failures >= 2:
                print(f"[Warn] Microsoft Graph 收件箱读取持续失败，改用 Outlook IMAP: {e}")
                remaining = max(15, int(deadline - time.time()))
                return wait_for_outlook_imap_verification_code(account, timeout=remaining)
        time.sleep(3)

    if last_error:
        print(f"[Warn] Outlook 验证码轮询最后一次错误: {last_error}")
    return None


# ============================================================
# DuckMail 核心函数
# ============================================================

def _create_duckmail_session():
    """创建 DuckMail 请求会话（优先 curl_cffi 绕 TLS 指纹）"""
    if curl_requests:
        session = curl_requests.Session()
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json",
            "Content-Type": "application/json",
        })
        if PROXY:
            session.proxies = {"http": PROXY, "https": PROXY}
        return session, True

    # fallback to requests
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    s = requests.Session()
    retry = Retry(total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504])
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json",
        "Content-Type": "application/json",
    })
    if PROXY:
        s.proxies = {"http": PROXY, "https": PROXY}
    return s, False


def _do_request(session, use_cffi, method, url, **kwargs):
    """统一请求，curl_cffi 加 impersonate 参数"""
    if use_cffi:
        kwargs.setdefault("impersonate", "chrome131")
    return getattr(session, method)(url, **kwargs)


def _generate_password(length=14):
    lower = string.ascii_lowercase
    upper = string.ascii_uppercase
    digits = string.digits
    special = "!@#$%"
    pwd = [random.choice(lower), random.choice(upper),
           random.choice(digits), random.choice(special)]
    all_chars = lower + upper + digits + special
    pwd += [random.choice(all_chars) for _ in range(length - 4)]
    random.shuffle(pwd)
    return "".join(pwd)


def create_temp_email() -> Tuple[str, str, str]:
    """创建 DuckMail 临时邮箱，返回 (email, password, mail_token)"""
    if not DUCKMAIL_BEARER:
        raise Exception("duckmail_bearer 未设置，无法创建临时邮箱")

    chars = string.ascii_lowercase + string.digits
    length = random.randint(8, 13)
    email_local = "".join(random.choice(chars) for _ in range(length))
    email = f"{email_local}@{DUCKMAIL_DOMAIN}"
    password = _generate_password()

    api_base = DUCKMAIL_API_BASE.rstrip("/")
    bearer_headers = {"Authorization": f"Bearer {DUCKMAIL_BEARER}"}
    session, use_cffi = _create_duckmail_session()

    try:
        # 1. 创建账号
        res = _do_request(session, use_cffi, "post",
                          f"{api_base}/accounts",
                          json={"address": email, "password": password},
                          headers=bearer_headers, timeout=15)
        if res.status_code not in (200, 201):
            raise Exception(f"创建邮箱失败: {res.status_code} - {res.text[:200]}")

        # 2. 获取 mail token
        time.sleep(0.5)
        token_res = _do_request(session, use_cffi, "post",
                                f"{api_base}/token",
                                json={"address": email, "password": password},
                                timeout=15)
        if token_res.status_code == 200:
            mail_token = token_res.json().get("token")
            if mail_token:
                print(f"[*] DuckMail 临时邮箱创建成功: {email}")
                return email, password, mail_token

        raise Exception(f"获取邮件 Token 失败: {token_res.status_code}")
    except Exception as e:
        raise Exception(f"DuckMail 创建邮箱失败: {e}")


def fetch_emails(mail_token: str) -> List[Dict[str, Any]]:
    """获取 DuckMail 邮件列表"""
    try:
        api_base = DUCKMAIL_API_BASE.rstrip("/")
        headers = {"Authorization": f"Bearer {mail_token}"}
        session, use_cffi = _create_duckmail_session()
        res = _do_request(session, use_cffi, "get",
                          f"{api_base}/messages",
                          headers=headers, timeout=15)
        if res.status_code == 200:
            data = res.json()
            return data.get("hydra:member") or data.get("member") or data.get("data") or []
    except Exception:
        pass
    return []


def fetch_email_detail(mail_token: str, msg_id: str) -> Optional[Dict]:
    """获取 DuckMail 单封邮件详情"""
    try:
        api_base = DUCKMAIL_API_BASE.rstrip("/")
        headers = {"Authorization": f"Bearer {mail_token}"}
        session, use_cffi = _create_duckmail_session()

        if isinstance(msg_id, str) and msg_id.startswith("/messages/"):
            msg_id = msg_id.split("/")[-1]

        res = _do_request(session, use_cffi, "get",
                          f"{api_base}/messages/{msg_id}",
                          headers=headers, timeout=15)
        if res.status_code == 200:
            return res.json()
    except Exception:
        pass
    return None


def wait_for_verification_code(mail_token: str, timeout: int = 120) -> Optional[str]:
    """轮询 DuckMail 等待验证码邮件"""
    start = time.time()
    seen_ids = set()

    while time.time() - start < timeout:
        messages = fetch_emails(mail_token)
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            msg_id = msg.get("id") or msg.get("@id")
            if not msg_id or msg_id in seen_ids:
                continue
            seen_ids.add(msg_id)

            detail = fetch_email_detail(mail_token, str(msg_id))
            if detail:
                content = detail.get("text") or detail.get("html") or ""
                code = extract_verification_code(content)
                if code:
                    print(f"[*] 从 DuckMail 提取到验证码: {code}")
                    return code
        time.sleep(3)
    return None


def extract_verification_code(content: str) -> Optional[str]:
    """
    从邮件内容提取验证码。
    Grok/x.ai 格式：MM0-SF3（3位-3位字母数字混合）或 6 位纯数字。
    """
    if not content:
        return None

    # 模式 1: Grok 格式 XXX-XXX
    m = re.search(r"(?<![A-Z0-9-])([A-Z0-9]{3}-[A-Z0-9]{3})(?![A-Z0-9-])", content)
    if m:
        return m.group(1)

    # 模式 2: 带标签的验证码
    m = re.search(r"(?:verification code|验证码|your code)[:\s]*[<>\s]*([A-Z0-9]{3}-[A-Z0-9]{3})\b", content, re.IGNORECASE)
    if m:
        return m.group(1)

    # 模式 3: HTML 样式包裹
    m = re.search(r"background-color:\s*#F3F3F3[^>]*>[\s\S]*?([A-Z0-9]{3}-[A-Z0-9]{3})[\s\S]*?</p>", content)
    if m:
        return m.group(1)

    # 模式 4: Subject 行 6 位数字
    m = re.search(r"Subject:.*?(\d{6})", content)
    if m and m.group(1) != "177010":
        return m.group(1)

    # 模式 5: HTML 标签内 6 位数字
    for code in re.findall(r">\s*(\d{6})\s*<", content):
        if code != "177010":
            return code

    # 模式 6: 独立 6 位数字
    for code in re.findall(r"(?<![&#\d])(\d{6})(?![&#\d])", content):
        if code != "177010":
            return code

    return None
