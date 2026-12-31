# -*- coding: utf-8 -*-
"""wb_web_session.py — Web 控制台会话 Cookie（按账号存储 + 校验）。

WorkBuddy 的网页控制台（`/console/client-login`）用 Cookie 维持会话，
部分网页侧能力（个人资料、成长中心、活动页）只认 Cookie 而不认 Bearer。
这里给每个账号保存一份独立的 Cookie（0600 文件，不导出、不打印），并
提供刷新/校验入口；校验失败会把该账号的 Cookie 清掉。
"""

import json
import os
import threading
import time

WEB_SESSION_FILE = ".wb-web-sessions.json"
WEB_LOGIN_PATH = "/console/client-login"
WEB_GROWTH_PATH = "/profile/growth-center"

_lock = threading.Lock()


def _path(accounts_dir):
    return os.path.join(str(accounts_dir or ""), WEB_SESSION_FILE)


def _load(accounts_dir):
    path = _path(accounts_dir)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(accounts_dir, data):
    if not accounts_dir:
        return False
    path = _path(accounts_dir)
    tmp = path + ".tmp.%d" % os.getpid()
    try:
        with _lock:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
        return True
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def cookie_for(accounts_dir, uid):
    row = (_load(accounts_dir).get(str(uid or "")) or {})
    return str(row.get("cookie") or "")


def session_status(accounts_dir, uid):
    row = (_load(accounts_dir).get(str(uid or "")) or {})
    return {
        "hasCookie": bool(row.get("cookie")),
        "updatedAt": int(row.get("updatedAt") or 0),
        "source": row.get("source") or "",
    }


def clear_cookie(accounts_dir, uid):
    data = _load(accounts_dir)
    if str(uid or "") in data:
        data.pop(str(uid or ""), None)
        _save(accounts_dir, data)
        return True
    return False


def _cookie_pairs(set_cookie_headers):
    """Extract `name=value` pairs from Set-Cookie headers (drop expired ones)."""
    pairs = []
    for raw in set_cookie_headers or ():
        first = str(raw or "").split(";", 1)[0].strip()
        if not first or "=" not in first:
            continue
        low = str(raw or "").lower()
        if "max-age=0" in low.replace(" ", "") and "max-age=0" in low:
            continue
        pairs.append(first)
    return pairs


def _store_cookie(accounts_dir, uid, cookie, source="client-login"):
    data = _load(accounts_dir)
    data[str(uid or "")] = {
        "cookie": cookie,
        "updatedAt": int(time.time()),
        "source": source,
    }
    return _save(accounts_dir, data)


def refresh_web_session(account, timeout=15):
    """GET /console/client-login with the account token and capture Set-Cookie."""
    import wb_accounts as W
    accounts_dir = getattr(account, "accounts_dir", "") or (
        os.path.dirname(account.path) if getattr(account, "path", "") else "")
    if not accounts_dir:
        return {"ok": False, "error": "no accounts dir", "uid": account.uid}
    origin = W.web_origin_for(getattr(account, "realm", "cn"))
    url = origin + WEB_LOGIN_PATH
    headers = {
        "Authorization": "Bearer " + str(account.access_token or ""),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "User-Agent": W.WEB_USER_AGENT,
        "X-Requested-With": "XMLHttpRequest",
        "Origin": origin,
        "Referer": origin + "/",
    }
    try:
        req = W.urllib.request.Request(url, method="GET", headers=headers)
        with W.urlopen(req, timeout=timeout, proxy=getattr(account, "proxy", "")) as resp:
            headers_obj = resp.headers
            raw_cookies = headers_obj.get_all("Set-Cookie") if hasattr(headers_obj, "get_all") else []
            pairs = _cookie_pairs(raw_cookies)
            if not pairs:
                # Some deployments answer JSON with a cookie/token field.
                try:
                    body = resp.read().decode("utf-8", "replace")
                    obj = json.loads(body)
                    data = obj.get("data") if isinstance(obj, dict) else {}
                    if isinstance(data, dict):
                        for key in ("cookie", "sessionCookie", "session_cookie"):
                            if data.get(key):
                                pairs = [str(data[key])]
                                break
                except Exception:
                    pass
        cookie = "; ".join(pairs)
        if not cookie:
            return {"ok": False, "uid": account.uid, "error": "no Set-Cookie from client-login"}
        _store_cookie(accounts_dir, account.uid, cookie)
        return {"ok": True, "uid": account.uid, "cookieLength": len(cookie),
                "updatedAt": int(time.time())}
    except Exception as exc:
        return {"ok": False, "uid": account.uid, "error": str(exc)[:200]}


def validate_web_session(account, timeout=15):
    """GET /profile/growth-center with the stored Cookie and check status."""
    import wb_accounts as W
    accounts_dir = getattr(account, "accounts_dir", "") or (
        os.path.dirname(account.path) if getattr(account, "path", "") else "")
    cookie = cookie_for(accounts_dir, account.uid)
    if not cookie:
        return {"ok": False, "uid": account.uid, "state": "missing",
                "error": "no web session cookie"}
    origin = W.web_origin_for(getattr(account, "realm", "cn"))
    headers = {
        "Cookie": cookie,
        "Accept": "application/json, text/plain, */*",
        "User-Agent": W.WEB_USER_AGENT,
        "X-Requested-With": "XMLHttpRequest",
        "Origin": origin,
        "Referer": origin + "/",
    }
    try:
        req = W.urllib.request.Request(origin + WEB_GROWTH_PATH, method="GET", headers=headers)
        with W.urlopen(req, timeout=timeout, proxy=getattr(account, "proxy", "")) as resp:
            status = int(getattr(resp, "status", 0) or 200)
            raw = resp.read().decode("utf-8", "replace")
        if status in (401, 403):
            clear_cookie(accounts_dir, account.uid)
            return {"ok": False, "uid": account.uid, "state": "revoked",
                    "httpStatus": status}
        try:
            obj = json.loads(raw) if raw else {}
        except Exception:
            obj = {}
        code = obj.get("code") if isinstance(obj, dict) else None
        if code not in (0, None, "0"):
            clear_cookie(accounts_dir, account.uid)
            return {"ok": False, "uid": account.uid, "state": "revoked",
                    "error": "code %s: %s" % (code, obj.get("msg") if isinstance(obj, dict) else "")}
        return {"ok": True, "uid": account.uid, "state": "active"}
    except Exception as exc:
        code = getattr(exc, "code", 0)
        if code in (401, 403):
            clear_cookie(accounts_dir, account.uid)
            return {"ok": False, "uid": account.uid, "state": "revoked", "httpStatus": code}
        return {"ok": False, "uid": account.uid, "state": "error", "error": str(exc)[:200]}
