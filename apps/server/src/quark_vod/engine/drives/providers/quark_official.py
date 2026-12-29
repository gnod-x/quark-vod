"""Minimal client for Quark Drive's official Open API.

The official Skill uses OAuth credentials and signed Open API requests.  This
module deliberately contains only the transfer operations needed by the VOD
write path; share inspection and authoritative file listing remain in
``transfer.py`` so the existing identity and recovery checks stay unchanged.
"""

from __future__ import annotations

import hashlib
import json
import datetime
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.http import api_http
from quark_vod.infrastructure.http.upstream_diagnostics import diagnostic, safe_diagnostic


OPEN_API_BASE = "https://open-api-drive.quark.cn"
CLIENT_ID = "third_party_agent"
# This is the public signing key shipped by the official Skill.  It is not a
# user credential; the user's OAuth access token is never bundled here.
SIGN_KEY = "cf134812e2de4032bd1cb7c3727e84b3"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_refresh_lock = threading.Lock()


def _rejection(result, allowed):
    """Only explicit, internally consistent provider rejections release a save intent."""
    return (isinstance(result, dict)
            and type(result.get("status")) is int
            and type(result.get("errno")) is int
            and (result["status"], result["errno"]) in allowed
            and result.get("data") in (None, {})
            and "task_id" not in result)


def _task_identifier(value):
    if type(value) is int and value > 0:
        return str(value)
    if (isinstance(value, str) and 0 < len(value) <= 256 and value == value.strip()
            and value.isprintable() and value != "0"):
        return value
    return None


class OfficialQuarkError(Exception):
    """An official API failure with an explicit outcome classification."""

    def __init__(self, message, *, uncertain=False, terminal=False, code=None, diagnostic=None):
        super().__init__(message)
        self.uncertain = bool(uncertain)
        self.terminal = bool(terminal)
        self.code = code
        self.diagnostic = diagnostic or {}


class OfficialQuarkApi:
    """Signed OAuth client for the official share-save and task APIs."""

    def __init__(self, access_token, *, base_url=OPEN_API_BASE, opener=None,
                 clock=None, request_id=None):
        token = str(access_token or "").strip()
        if not token:
            raise OfficialQuarkError("官方夸克 OAuth token 未配置")
        self.access_token = token
        self.base_url = str(base_url or OPEN_API_BASE).rstrip("/")
        if opener is None and self.base_url != OPEN_API_BASE:
            raise OfficialQuarkError("夸克官方接口地址无效")
        self.opener = opener or api_http.urlopen
        self.clock = clock or (lambda: int(time.time() * 1000))
        self.request_id = request_id or (lambda: str(uuid.uuid4()))

    @classmethod
    def from_config(cls):
        """Return the configured client, or ``None`` when official writes are off."""
        backend = getattr(config, "QUARK_SAVE_BACKEND", "auto")
        token = getattr(config, "QUARK_OFFICIAL_ACCESS_TOKEN", "")
        if backend == "legacy":
            return None
        if not token:
            if backend == "official":
                raise OfficialQuarkError("已指定官方转存，但 OAuth token 未配置")
            return None
        client = cls(token)
        if getattr(config, "QUARK_OFFICIAL_TOKEN_SOURCE", "none") == "server":
            client._refresh_if_needed()
            return cls(getattr(config, "QUARK_OFFICIAL_ACCESS_TOKEN", "") or token)
        return client

    @staticmethod
    def _expiry_epoch(value):
        text = str(value or "").strip()
        if not text:
            return 0.0
        if text.isdecimal():
            number = float(text)
            return number / 1000 if number > 10**11 else number
        try:
            return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError):
            return 0.0

    def _refresh_if_needed(self):
        refresh = getattr(config, "QUARK_OFFICIAL_REFRESH_TOKEN", "")
        device_id = getattr(config, "QUARK_OFFICIAL_DEVICE_ID", "")
        expiry = self._expiry_epoch(getattr(config, "QUARK_OFFICIAL_ACCESS_TOKEN_EXPIRES_AT", ""))
        if not refresh or not device_id or not expiry or expiry > time.time() + 60:
            return
        with _refresh_lock:
            expiry = self._expiry_epoch(getattr(config, "QUARK_OFFICIAL_ACCESS_TOKEN_EXPIRES_AT", ""))
            if expiry and expiry > time.time() + 60:
                return
            refresh = getattr(config, "QUARK_OFFICIAL_REFRESH_TOKEN", "")
            device_id = getattr(config, "QUARK_OFFICIAL_DEVICE_ID", "")
            expected = (getattr(config, "QUARK_OFFICIAL_ACCESS_TOKEN", ""), refresh, device_id)
            if not refresh or not device_id:
                raise OfficialQuarkError("官方授权已变化，请重新授权")
            credentials = self.rotate_access_token(refresh, device_id)
            self._persist_rotation(credentials, expected)

    def _persist_rotation(self, credentials, expected):
        from quark_vod.infrastructure.config import runtime_settings
        try:
            runtime_settings.save_official_oauth(**credentials, expected_credentials=expected)
        except runtime_settings.RuntimeSettingsError as exc:
            if exc.code != "runtime_settings_conflict":
                raise
            # Another process may have authorized or cleared the account while
            # the rotation was in flight. Never overwrite its committed state.
            config.apply_runtime_settings()
            current = getattr(config, "QUARK_OFFICIAL_ACCESS_TOKEN", "")
            if (getattr(config, "QUARK_OFFICIAL_TOKEN_SOURCE", "none") != "server"
                    or not current or current == expected[0]):
                raise OfficialQuarkError("官方授权已变化，请重新授权") from None
            self.access_token = current
            return
        self.access_token = credentials["access_token"]

    def _url(self, path, **extra):
        query = {"req_id": self.request_id(), "access_token": self.access_token}
        query.update({key: value for key, value in extra.items() if value is not None})
        return f"{self.base_url}{path}?{urllib.parse.urlencode(query)}"

    def _headers(self, method, path):
        timestamp = str(self.clock())
        raw = f"{method.upper()}&{path}&{timestamp}&{SIGN_KEY}".encode("utf-8")
        signature = hashlib.sha256(raw).hexdigest()
        return {
            "x-pan-client-id": CLIENT_ID,
            "x-pan-tm": timestamp,
            "x-pan-token": signature,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "quark-vod-official-api/1",
        }

    def _request(self, path, *, method="POST", payload=None, timeout=30,
                 query=None):
        retryable = path in {"/open/v1/share/saveas", "/open/v1/task/query"}
        failed_token = self.access_token
        try:
            return self._request_once(path, method=method, payload=payload,
                                      timeout=timeout, query=query)
        except OfficialQuarkError as exc:
            if not (retryable and exc.code == 11001 and not exc.uncertain):
                raise
            try:
                self._force_refresh_after_11001(failed_token)
            except Exception:
                raise self._expired_oauth_error(exc.diagnostic) from None
            try:
                return self._request_once(path, method=method, payload=payload,
                                          timeout=timeout, query=query)
            except OfficialQuarkError as retry_exc:
                if retry_exc.code == 11001:
                    raise self._expired_oauth_error(retry_exc.diagnostic) from None
                raise

    def _force_refresh_after_11001(self, failed_token):
        if getattr(config, "QUARK_OFFICIAL_TOKEN_SOURCE", "none") != "server":
            raise OfficialQuarkError("官方授权续期不可用")
        with _refresh_lock:
            current_token = getattr(config, "QUARK_OFFICIAL_ACCESS_TOKEN", "")
            if current_token and current_token != failed_token:
                self.access_token = current_token
                return
            refresh = getattr(config, "QUARK_OFFICIAL_REFRESH_TOKEN", "")
            device_id = getattr(config, "QUARK_OFFICIAL_DEVICE_ID", "")
            if not refresh or not device_id:
                raise OfficialQuarkError("官方授权续期不可用")
            expected = (current_token, refresh, device_id)
            try:
                credentials = self.rotate_access_token(refresh, device_id)
                self._persist_rotation(credentials, expected)
            except Exception:
                raise OfficialQuarkError("官方授权续期失败") from None

    @staticmethod
    def _expired_oauth_error(details=None):
        safe = safe_diagnostic(details)
        safe.setdefault("endpoint", "official_save")
        return OfficialQuarkError(
            "官方夸克授权已过期且自动续期失败，请重新授权",
            uncertain=False, code=11001,
            diagnostic={**safe, "business_errno": 11001, "rejection": "oauth_invalid"},
        )

    def _request_once(self, path, *, method="POST", payload=None, timeout=30,
                     query=None):
        endpoint = {"/open/v1/share/saveas": "official_save",
                    "/open/v1/task/query": "official_task",
                    "/open/v1/user/info": "official_user"}.get(path, "official_oauth")
        body = None if payload is None else json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        request = urllib.request.Request(
            self._url(path, **(query or {})),
            data=body,
            method=method.upper(),
            headers=self._headers(method, path),
        )
        try:
            with self.opener(request, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise OfficialQuarkError("官方夸克响应超过大小限制", uncertain=True)
        except OfficialQuarkError:
            raise
        except urllib.error.HTTPError as exc:
            # Only a documented save validation rejection proves non-acceptance.
            # An arbitrary 4xx/5xx or proxy body still leaves a POST uncertain.
            try:
                rejected = exc.read(MAX_RESPONSE_BYTES + 1)
                result = json.loads(rejected) if len(rejected) <= MAX_RESPONSE_BYTES else None
            except (ValueError, OSError):
                result = None
            finally:
                exc.close()
            if (path in {"/open/v1/share/saveas", "/open/v1/task/query"} and exc.code == 400
                    and _rejection(result, {(-1, 11001)})):
                raise OfficialQuarkError("官方授权已过期", uncertain=False, code=11001,
                                         diagnostic=diagnostic(endpoint, exc.code, result)) from None
            if (path == "/open/v1/share/saveas" and exc.code == 400
                    and _rejection(result, {(-1, 41020)})):
                raise OfficialQuarkError("官方转存文件 token 校验失败", code=41020,
                                         diagnostic=diagnostic(endpoint, exc.code, result)) from None
            raise OfficialQuarkError(
                f"官方夸克接口 HTTP {exc.code}", uncertain=True, code=exc.code,
                diagnostic=diagnostic(endpoint, exc.code, result)
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise OfficialQuarkError("官方夸克接口网络异常，转存结果待确认", uncertain=True) from None
        try:
            result = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise OfficialQuarkError("官方夸克接口返回格式异常", uncertain=True) from None
        if not isinstance(result, dict):
            raise OfficialQuarkError("官方夸克接口返回格式异常", uncertain=True)
        return result

    def _request_oauth(self, path, *, method="GET", payload=None, query=None, timeout=30):
        """Call the public OAuth bootstrap API without putting secrets in URLs."""
        body = None if payload is None else json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        params = {"req_id": self.request_id()}
        params.update({key: value for key, value in (query or {}).items() if value is not None})
        request = urllib.request.Request(
            f"{self.base_url}{path}?{urllib.parse.urlencode(params)}",
            data=body, method=method.upper(), headers=self._headers(method, path),
        )
        try:
            with self.opener(request, timeout=timeout) as response:
                raw = response.read(128 * 1024 + 1)
                if len(raw) > 128 * 1024:
                    raise OfficialQuarkError("夸克授权响应超过大小限制")
        except urllib.error.HTTPError as exc:
            try:
                raw_error = exc.read(128 * 1024 + 1)
                if len(raw_error) > 128 * 1024:
                    raise ValueError
                error_result = json.loads(raw_error.decode("utf-8"))
                if not isinstance(error_result, dict):
                    error_result = None
            except (ValueError, RecursionError, OSError):
                error_result = None
            finally:
                exc.close()
            raise OfficialQuarkError(
                "夸克授权接口暂时不可用，请稍后重试", code=exc.code,
                diagnostic=diagnostic("official_oauth", exc.code, error_result),
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise OfficialQuarkError("夸克授权接口暂时不可用，请稍后重试",
                                     diagnostic=diagnostic("official_oauth")) from None
        try:
            result = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise OfficialQuarkError("夸克授权接口返回格式异常",
                                     diagnostic=diagnostic("official_oauth")) from None
        if not isinstance(result, dict):
            raise OfficialQuarkError("夸克授权接口返回格式异常",
                                     diagnostic=diagnostic("official_oauth"))
        if (result.get("status") not in (None, 0)
                or result.get("code") not in (None, 0)
                or result.get("errno") not in (None, 0)):
            error = self._error(result, "夸克授权请求失败")
            error.diagnostic = diagnostic("official_oauth", 200, result)
            raise error
        return result

    @staticmethod
    def _oauth_data(result):
        data = result.get("data", result)
        return data if isinstance(data, dict) else {}

    def get_authorize_page_url(self, *, client_device_id="", device_name="Quark-VOD",
                               agent_id="quark-vod", client_id=CLIENT_ID, work_dir=""):
        result = self._request_oauth(
            "/agent/v1/get_authorize_page_url", method="POST",
            payload={
                "client_device_id": str(client_device_id), "device_name": str(device_name),
                "agent_id": str(agent_id), "client_id": str(client_id), "work_dir": str(work_dir),
                "is_cloud_agent": "false", "is_unsure_agent": "false",
            },
        )
        data = self._oauth_data(result)
        url = data.get("authorize_page_url") or data.get("page_url") or result.get("authorize_page_url")
        page_code = data.get("page_code") or result.get("page_code")
        device_id = data.get("device_id") or result.get("device_id") or ""
        if not isinstance(url, str) or not isinstance(page_code, str) or not page_code:
            raise OfficialQuarkError("夸克未返回有效授权页面")
        try:
            parsed = api_http.parse_http_url(url)
        except ValueError:
            raise OfficialQuarkError("夸克授权页面地址无效") from None
        hostname = parsed.hostname
        if (parsed.scheme != "https" or parsed.port not in (None, 443)
                or not (hostname == "quark.cn" or hostname.endswith(".quark.cn"))):
            raise OfficialQuarkError("夸克授权页面地址无效")
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if any(key.lower() in {"access_token", "refresh_token", "cookie", "authorization"} for key in query):
            raise OfficialQuarkError("夸克授权页面参数无效")
        query.update({
            "client_id": [CLIENT_ID],
            "scope": ["clouddrive.base clouddrive.netdisk"],
            "redirect_uri": [""],
            "client_device_id": [str(client_device_id)],
            "device_name": [str(device_name)],
            "agent_id": [str(agent_id)],
        })
        if device_id and "device_id" not in query:
            query["device_id"] = [str(device_id)]
        authorize_url = urllib.parse.urlunsplit((
            parsed.scheme, parsed.netloc, parsed.path,
            urllib.parse.urlencode(query, doseq=True), parsed.fragment,
        ))
        return authorize_url, page_code, str(device_id)

    def get_authorization_code(self, page_code):
        result = self._request_oauth(
            "/agent/v1/oauth/get_aac_by_pagecode", method="GET",
            query={"page_code": str(page_code)}, timeout=20,
        )
        data = self._oauth_data(result)
        state = data.get("status") or data.get("state")
        authorization_value = data.get("agent_auth_code") or data.get("auth_code")
        if state == "success" and isinstance(authorization_value, str) and authorization_value:
            return authorization_value
        if state in (None, "pending", "wait", "waiting", 1, 100):
            return None
        raise OfficialQuarkError("授权尚未完成")

    def exchange_authorization_code(self, auth_code, *, client_device_id="", device_name="Quark-VOD",
                                    agent_id="quark-vod", work_dir=""):
        result = self._request_oauth(
            "/agent/v1/oauth/agent_auth_code", method="GET",
            query={"agent_auth_code": str(auth_code), "client_device_id": str(client_device_id),
                   "device_name": str(device_name), "agent_id": str(agent_id), "work_dir": str(work_dir)}, timeout=20,
        )
        data = self._oauth_data(result)
        access = data.get("access_token")
        refresh = data.get("refresh_token")
        if not isinstance(access, str) or not isinstance(refresh, str) or not access or not refresh:
            raise OfficialQuarkError("夸克授权未返回有效令牌")
        return {
            "access_token": access,
            "refresh_token": refresh,
            "expires_at": str(data.get("access_token_expires_at") or data.get("expires_at") or ""),
            "device_id": str(data.get("device_id") or data.get("deviceId") or ""),
        }

    def rotate_access_token(self, refresh_token, device_id=""):
        result = self._request_oauth(
            "/agent/v1/oauth/access_token/rotate", method="POST",
            payload={"refresh_token": str(refresh_token), "device_id": str(device_id or "")}, timeout=20,
        )
        data = self._oauth_data(result)
        access = data.get("access_token")
        refresh = data.get("refresh_token") or refresh_token
        if not isinstance(access, str) or not access:
            raise OfficialQuarkError("夸克令牌续期失败")
        return {"access_token": access, "refresh_token": str(refresh),
                "expires_at": str(data.get("access_token_expires_at") or data.get("expires_at") or data.get("access_token_expire_time") or ""),
                "device_id": str(data.get("device_id") or data.get("deviceId") or device_id or "")}

    @staticmethod
    def _error(result, fallback):
        code = result.get("errno")
        # Upstream text may repeat file tokens or signed URLs. Keep only a
        # numeric code and fixed local copy in exceptions, state and reports.
        code = code if isinstance(code, int) else None
        detail = "官方转存文件 token 校验失败" if code == 41020 else fallback
        return OfficialQuarkError(detail + (f"（业务码 {code}）" if code is not None else ""), code=code,
                                  diagnostic=diagnostic("official_save", 200, result))

    def save_as(self, *, pwd_id, stoken, fid, fid_token="", to_pdir_fid=""):
        """Submit one exact share file to a destination directory."""
        return self.save_as_files(
            pwd_id=pwd_id,
            stoken=stoken,
            fids=[fid],
            fid_tokens=[fid_token],
            to_pdir_fid=to_pdir_fid,
        )

    def save_as_files(self, *, pwd_id, stoken, fids, fid_tokens=(), to_pdir_fid=""):
        """Submit an exact list of share files as one atomic task."""
        fids = [str(value) for value in fids]
        fid_tokens = [str(value or "") for value in fid_tokens]
        if not fids:
            raise OfficialQuarkError("官方转存文件列表为空")
        payload = {
            "pwd_id": str(pwd_id),
            "stoken": str(stoken),
            "fid_list": fids,
        }
        if len(fid_tokens) == len(fids) and all(fid_tokens):
            payload["fid_token_list"] = fid_tokens
        if to_pdir_fid:
            payload["to_pdir_fid"] = str(to_pdir_fid)
        result = self._request("/open/v1/share/saveas", payload=payload, timeout=30)
        if _rejection(result, {(-1, 41020), (-1, 11001), (1, 32003)}):
            raise self._error(result, "官方转存请求被拒绝")
        if (type(result.get("status")) is not int or result["status"] != 0
                or type(result.get("errno", 0)) is not int or result.get("errno", 0) != 0):
            raise OfficialQuarkError("官方转存响应无法确认，保留原提交", uncertain=True,
                                     diagnostic=diagnostic("official_save", 200, result))
        data = result.get("data")
        if not isinstance(data, dict):
            raise OfficialQuarkError("官方转存响应缺少任务信息", uncertain=True)
        task_id = _task_identifier(data.get("task_id"))
        if not task_id or ("task_id" in result and _task_identifier(result["task_id"]) != task_id):
            # A successful response without a task ID cannot be safely resumed.
            raise OfficialQuarkError("官方转存响应未返回任务 ID", uncertain=True)
        return str(task_id), data

    def query_task(self, task_id):
        result = self._request(
            "/open/v1/task/query",
            payload={"task_id": str(task_id)},
            timeout=20,
        )
        if (type(result.get("status")) is not int or result["status"] != 0
                or type(result.get("errno", 0)) is not int or result.get("errno", 0) != 0):
            raise OfficialQuarkError("官方转存任务查询未确认", uncertain=True)
        data = result.get("data")
        if (not isinstance(data, dict) or type(data.get("status")) is not int
                or any("task_id" in source and _task_identifier(source["task_id"]) != str(task_id)
                       for source in (result, data))):
            raise OfficialQuarkError("官方转存任务响应格式异常", uncertain=True)
        return data

    def wait_task(self, task_id, *, timeout=180, interval=1):
        deadline = time.monotonic() + max(1, float(timeout))
        for _ in range(180):
            if time.monotonic() >= deadline:
                break
            try:
                data = self.query_task(task_id)
            except OfficialQuarkError as exc:
                # Once a task ID exists, even an auth/network query error leaves
                # the outcome unresolved and must not cause a second submission.
                if exc.terminal:
                    raise
                exc.uncertain = True
                raise
            status = data.get("status")
            if status == 2:
                return data
            if status == 3:
                raise OfficialQuarkError("官方夸克转存任务失败", terminal=True)
            if status == 4:
                raise OfficialQuarkError("官方夸克转存任务已暂停，保留原任务", uncertain=True)
            time.sleep(min(float(interval), max(0, deadline - time.monotonic())))
        raise OfficialQuarkError("官方夸克转存任务仍未完成，结果待确认", uncertain=True)
