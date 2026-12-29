"""Native Alipan share/file adapter.

Protocol facts and limitations are recorded in docs/providers/alipan.md.
Device keys and share tokens remain in process memory. Config-backed native
refresh-token rotation uses the private settings compare-and-swap hook.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from collections import OrderedDict
import hashlib
import re
import secrets
import threading
import time
import uuid

from quark_vod.infrastructure.config import config
from quark_vod.engine.drives.drive_common import MountedDrive, PageEvidence, safe_name
from quark_vod.domain.shares import DriveError
from quark_vod.infrastructure.drives.catalogue import parse_share
from quark_vod.domain.transfer_errors import SaveRejected, TransferFailed, TransferNotReady, TransferTaskFailed
from quark_vod.infrastructure.http.request_context import request_context as _request_context

API = "https://api.alipan.com"
AUTH = "https://auth.alipan.com/v2/account/token"
CAPACITY = "https://api.aliyundrive.com/adrive/v1/user/driveCapacityDetails"
# Public native-client application identifier, never an OAuth client secret.
NATIVE_APP_ID = "5dde4e1bdf9e4966b387ba58f4b3fdc3"
SECP256K1_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_MAX_PAGES = 50
_MAX_ITEMS = 10000


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise TransferNotReady("阿里云盘对象标识无法确认")
    return value


def _number(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TransferNotReady("阿里云盘数量或大小无法确认")
    return value


def _secret_text(value):
    return (isinstance(value, str) and 0 < len(value) <= 65536
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


@dataclass(repr=False)
class _ShareSession:
    share_id: str
    token: str
    scope: str
    account: str
    verified: tuple | None = field(default=None)

    def __repr__(self):
        return "<AlipanShareSession>"


@dataclass(repr=False)
class _AccountSession:
    refresh_token: str
    device_id: str
    app_id: str
    access_token: str = ""
    expires_at: float = 0.0
    verified_user: str = ""
    private_key: object = None
    device_signature: str = ""
    device_ready: bool = False
    lock: object = field(default_factory=threading.RLock)


_AUTH_SESSIONS = OrderedDict()
_AUTH_LOCK = threading.RLock()
_AUTH_LIMIT = 32


def _session_key(settings, refresh_token=None):
    fields = (str(settings.get("account_id") or ""),
              str(settings.get("drive_id") or ""),
              str(settings.get("refresh_token") or "")
              if refresh_token is None else refresh_token,
              str(settings.get("device_id") or ""),
              str(settings.get("app_id") or NATIVE_APP_ID))
    return hashlib.sha256(repr(fields).encode()).digest()


def _cache_session(key, state):
    with _AUTH_LOCK:
        existing = _AUTH_SESSIONS.get(key)
        if existing is not None and existing is not state:
            # A racing adapter may already own this credential generation.
            # Preserve that mapping instead of replacing its active session.
            return existing
        _AUTH_SESSIONS[key] = state
        _AUTH_SESSIONS.move_to_end(key)
        while len(_AUTH_SESSIONS) > _AUTH_LIMIT:
            _AUTH_SESSIONS.popitem(last=False)
        return state


def _account_session(settings):
    # Old and newly rotated explicit credential generations may alias the same
    # in-memory state. Rebuilding a factory after private CAS must retain it.
    key = _session_key(settings)
    with _AUTH_LOCK:
        state = _AUTH_SESSIONS.get(key)
        if state is None:
            state = _AccountSession(
                str(settings.get("refresh_token") or ""),
                str(settings.get("device_id") or uuid.uuid4().hex),
                str(settings.get("app_id") or NATIVE_APP_ID))
        return _cache_session(key, state)


class AlipanDrive(MountedDrive):
    """One explicitly configured native account and existing playback root.

    Alipan Open OAuth credentials belong to a different API. This adapter uses
    the native refresh-token/device-session protocol; it never calls an external
    token or signature relay.
    """

    drive_id = "alipan"
    hosts = ("api.alipan.com", "auth.alipan.com", "api.aliyundrive.com")
    credential_fields = ("refresh_token", "drive_id")
    default_mount = "/阿里云盘"

    def __init__(self, settings=None, openlist_client=None, *, transport=None):
        self._from_config = settings is None
        self._rotation_attempt = None
        super().__init__(settings, openlist_client, transport=transport)
        self._auth = _account_session(self.settings)
        self._native_drive_id = str(self.settings.get("drive_id") or "")
        self._local = threading.local()

    @staticmethod
    def _headers():
        return {
            "Content-Type": "application/json",
            "Origin": "https://www.alipan.com",
            "Referer": "https://www.alipan.com/",
            "User-Agent": "Quark-VOD",
        }

    @staticmethod
    def _check_result(result, *, mutation=False):
        code = result.get("code")
        if (code is not None and type(code) not in (str, int)
                or result.get("success", True) is not True or result.get("error")):
            raise TransferNotReady("阿里云盘接口结果无法确认")
        if code not in (None, "", 0):
            if mutation:
                rejected = code in {
                    "AccessTokenInvalid", "AccessTokenExpired",
                    "DeviceSessionSignatureInvalid", "ShareLinkTokenInvalid",
                    "QuotaExhausted.Drive", "Forbidden", "AlreadyExist",
                } or isinstance(code, str) and code.startswith("InvalidParameter")
                if rejected:
                    raise SaveRejected("阿里云盘明确拒绝了本次请求")
                raise TransferNotReady("阿里云盘请求结果仍需核验，请勿重复提交")
            raise TransferNotReady("阿里云盘接口返回拒绝状态，需核验授权或分享")
        return result

    def _sync_configured_refresh(self):
        if not self._from_config:
            return
        from quark_vod.engine.drives.drive_settings import effective
        latest = effective(self.drive_id)
        stable = lambda item: {key: value for key, value in item.items()
                               if key != "refresh_token"}
        if stable(latest) != stable(self.settings):
            raise TransferNotReady("阿里云盘账号或点播配置已变化，请核验原任务")
        if latest.get("refresh_token") != self.settings.get("refresh_token"):
            self.settings = dict(latest)
            self._auth = _account_session(self.settings)

    def ensure_ready(self):
        # Accept only credential rotation before the shared configuration guard.
        # Account/root/device/application changes require a fresh operation.
        self._sync_configured_refresh()
        super().ensure_ready()
        _identifier(self._native_drive_id)
        _identifier(self._auth.device_id)
        _identifier(self._auth.app_id)
        if not _secret_text(self._auth.refresh_token):
            raise TransferNotReady("阿里云盘原生授权未配置或格式无效")
        with self._auth.lock:
            expected = str(self.settings.get("account_id") or "")
            if self._auth.verified_user and self._auth.verified_user != expected:
                raise TransferNotReady("阿里云盘配置账号已变化，需重新建立授权")
            if not self._auth.access_token or time.monotonic() >= self._auth.expires_at:
                self._refresh_and_identify(expected)
            # A previous explicit/in-memory instance may have rotated this
            # shared session before a config-backed factory was constructed.
            self._persist_rotation(
                str(self.settings.get("refresh_token") or ""),
                self._auth.refresh_token)
            if not self._auth.device_ready:
                self._create_device_session()

    def _refresh_and_identify(self, expected):
        # Native refresh responses never enter diagnostics. Only the new
        # refresh token may be CAS-rotated in the explicit private settings.
        previous_refresh = self._auth.refresh_token
        result = self.http.request("POST", AUTH, json={
            "grant_type": "refresh_token", "refresh_token": previous_refresh,
        }, headers=self._headers())
        self._check_result(result)
        access = result.get("access_token")
        refresh = result.get("refresh_token") or self._auth.refresh_token
        if not _secret_text(access) or not _secret_text(refresh):
            raise TransferNotReady("阿里云盘未返回可用的原生授权")
        headers = self._headers()
        headers["Authorization"] = "Bearer " + access
        identity = self.http.request("POST", API + "/v2/user/get", json={}, headers=headers)
        self._check_result(identity)
        actual = identity.get("user_id")
        if not isinstance(actual, str) or not actual or actual != expected:
            self._auth.access_token = ""
            self._auth.device_ready = False
            raise TransferNotReady("阿里云盘认证账号与配置账号不一致")
        issued_user = result.get("user_id")
        if issued_user is not None and issued_user != actual:
            raise TransferNotReady("阿里云盘认证用户证据不一致")
        lifetime = result.get("expires_in", 3600)
        if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or lifetime < 60:
            raise TransferNotReady("阿里云盘授权有效期无法确认")
        self._auth.access_token, self._auth.refresh_token = access, refresh
        self._auth.verified_user = actual
        self._auth.expires_at = time.monotonic() + min(float(lifetime), 86400) - 30
        self._auth.device_ready = False
        _cache_session(_session_key(self.settings, refresh), self._auth)
        self._persist_rotation(previous_refresh, refresh)

    def _persist_rotation(self, old, new):
        if not self._from_config or old == new:
            return
        attempt = hashlib.sha256(repr((old, new)).encode()).digest()
        if attempt == self._rotation_attempt:
            return
        try:
            from quark_vod.engine.drives.drive_settings import rotate_secret
            persisted = rotate_secret(self.drive_id, "refresh_token", old, new)
        except Exception:
            # Keep the issued token in memory; do not replay authentication or
            # expose exception messages that may contain settings contents.
            raise TransferNotReady("阿里云盘轮换凭据未能安全保存，请核验私密配置") from None
        self._rotation_attempt = attempt
        if persisted:
            self.settings["refresh_token"] = new

    def _new_signature(self):
        try:
            from cryptography.hazmat.primitives.asymmetric import ec
        except ImportError:
            raise TransferNotReady("阿里云盘设备签名需要安装 cryptography") from None
        curve = ec.SECP256K1()
        if self._auth.private_key is None:
            self._auth.private_key = ec.generate_private_key(curve)
        key_value = self._auth.private_key.private_numbers().private_value
        public = self._auth.private_key.public_key().public_numbers()
        public_hex = public.x.to_bytes(32, "big").hex() + public.y.to_bytes(32, "big").hex()
        message = f"{self._auth.app_id}:{self._auth.device_id}:{self._auth.verified_user}:0".encode()
        digest = int.from_bytes(hashlib.sha256(message).digest(), "big")
        # Standard recoverable ECDSA: cryptography/OpenSSL computes the secret
        # nonce point; the wire encoding is r || low-S || recovery-id.
        while True:
            nonce = secrets.randbelow(SECP256K1_ORDER - 1) + 1
            point = ec.derive_private_key(nonce, curve).public_key().public_numbers()
            r = point.x % SECP256K1_ORDER
            s = (pow(nonce, -1, SECP256K1_ORDER) * (digest + r * key_value)) % SECP256K1_ORDER
            if r and s:
                break
        recovery = (point.y & 1) | (2 if point.x >= SECP256K1_ORDER else 0)
        if s > SECP256K1_ORDER // 2:
            s = SECP256K1_ORDER - s
            recovery ^= 1
        signature = r.to_bytes(32, "big") + s.to_bytes(32, "big") + bytes((recovery,))
        return public_hex, signature.hex()

    def _auth_headers(self):
        headers = self._headers()
        headers.update({
            "Authorization": "Bearer " + self._auth.access_token,
            "X-Device-Id": self._auth.device_id,
            "X-Signature": self._auth.device_signature,
            "X-Canary": "client=Android,app=adrive,version=v4.1.0",
            "X-Request-Id": uuid.uuid4().hex,
        })
        return headers

    def _create_device_session(self):
        public, signature = self._new_signature()
        self._auth.device_signature = signature
        result = self.http.request("POST", API + "/users/v1/users/device/create_session",
            json={"deviceName": "Quark-VOD", "modelName": "Quark-VOD",
                  "nonce": 0, "pubKey": public, "refreshToken": self._auth.refresh_token},
            headers=self._auth_headers())
        self._check_result(result)
        if result.get("success") is False or result.get("result") is False:
            raise TransferNotReady("阿里云盘未确认设备会话")
        self._auth.device_ready = True

    def _request(self, path, payload, *, session=None, mutation=False, absolute=False):
        self.ensure_ready()
        headers = self._auth_headers()
        if session is not None:
            self._validate_session(session)
            headers["X-Share-Token"] = session.token
        url = path if absolute else API + path
        result = self.http.request("POST", url, json=payload, headers=headers)
        if result.get("code") == "DeviceSessionSignatureInvalid":
            self._auth.device_ready = False
        elif result.get("code") in ("AccessTokenInvalid", "AccessTokenExpired"):
            self._auth.expires_at = 0.0
        return self._check_result(result, mutation=mutation)

    def check_write_ready(self):
        self.ensure_ready()
        if self._auth.verified_user != str(self.settings.get("account_id") or ""):
            raise TransferNotReady("阿里云盘账号身份尚未核验")

    def _validate_session(self, session, share_id=None):
        if (not isinstance(session, _ShareSession)
                or session.account != self.account_scope()
                or (share_id is not None and session.share_id != share_id)
                or not _secret_text(session.token)):
            raise TransferNotReady("阿里云盘分享会话所属账号或分享不一致")

    def _session_for(self, ref):
        result = self.http.request("POST", API + "/v2/share_link/get_share_token",
            json={"share_id": ref.share_id, "share_pwd": ref.password}, headers=self._headers())
        self._check_result(result)
        token = result.get("share_token")
        if not _secret_text(token):
            raise TransferNotReady("阿里云盘未返回分享会话")
        session = _ShareSession(ref.share_id, token, ref.scope_key, self.account_scope())
        self._share_scope = ref.scope_key
        self._local.share_scope = ref.scope_key
        return session

    def resolve_share(self, share_url, *, account="scout"):
        self.ensure_ready()
        try:
            ref = parse_share(share_url)
        except DriveError:
            raise TransferFailed("阿里云盘分享地址无效") from None
        if ref.drive_id != self.drive_id:
            raise TransferFailed("分享地址不属于阿里云盘")
        session = self._session_for(ref)
        return session, ref.share_id, self.list_share_children(session, ref.share_id, "root")

    def inventory_scope(self, share_id):
        from quark_vod.infrastructure.drives.runtime import fingerprint
        scope = getattr(self._local, "share_scope", None) or str(share_id)
        epoch = fingerprint(self.drive_id)
        # Preserve the original namespace until the built-in is managed.
        key = (self.drive_id, scope, epoch) if epoch else (self.drive_id, scope)
        return key, self.account_scope().encode()

    @staticmethod
    def _entry(raw):
        if not isinstance(raw, dict):
            raise TransferNotReady("阿里云盘目录条目格式无法确认")
        ident = _identifier(raw.get("file_id"))
        name = raw.get("name")
        if not safe_name(name) or raw.get("type") not in ("file", "folder"):
            raise TransferNotReady("阿里云盘目录文件身份无法确认")
        directory = raw["type"] == "folder"
        size = _number(raw.get("size", 0) if directory else raw.get("size"))
        value = {"fid": ident, "file_name": name, "dir": directory, "size": size}
        if raw.get("punish_flag") not in (None, 0, ""):
            value["bad_content"] = True
        return value

    def _pages(self, path, payload, *, session=None):
        marker, markers, seen, entries = "", set(), set(), []
        evidence = PageEvidence(_MAX_ITEMS)
        for _ in range(_MAX_PAGES):
            body = dict(payload, marker=marker, limit=200, order_by="name", order_direction="ASC")
            if session is None:
                result = self._request(path, body)
            else:
                self._validate_session(session, body.get("share_id"))
                headers = self._headers()
                headers["X-Share-Token"] = session.token
                result = self.http.request("POST", API + path, json=body, headers=headers)
                self._check_result(result)
            raw_items = result.get("items")
            next_marker = result.get("next_marker")
            if (not isinstance(raw_items, list) or len(raw_items) > 200
                    or not isinstance(next_marker, str) or len(next_marker) > 4096
                    or next_marker != next_marker.strip() or not next_marker.isprintable()):
                raise TransferNotReady("阿里云盘目录分页完整性无法确认")
            evidence.check(result, len(entries) + len(raw_items), finished=not next_marker,
                           keys=("total", "total_count"))
            if marker and not raw_items:
                raise TransferNotReady("阿里云盘游标未返回后续记录")
            for raw in raw_items:
                if not isinstance(raw, dict):
                    raise TransferNotReady("阿里云盘目录条目格式无法确认")
                expected_drive = payload.get("drive_id")
                if raw.get("parent_file_id", payload["parent_file_id"]) != payload["parent_file_id"]:
                    raise TransferNotReady("阿里云盘文件不属于请求的父目录")
                if expected_drive and raw.get("drive_id") not in (None, expected_drive):
                    raise TransferNotReady("阿里云盘目录返回了其它网盘的对象")
                if session and raw.get("share_id") not in (None, session.share_id):
                    raise TransferNotReady("阿里云盘目录返回了其它分享的对象")
                item = self._entry(raw)
                if item["fid"] in seen or len(entries) >= _MAX_ITEMS:
                    raise TransferNotReady("阿里云盘目录分页重复或超过上限")
                seen.add(item["fid"])
                entries.append(item)
            if not next_marker:
                return entries
            if not raw_items or next_marker in markers or next_marker == marker:
                raise TransferNotReady("阿里云盘目录分页未前进")
            markers.add(next_marker)
            marker = next_marker
        raise TransferNotReady("阿里云盘目录分页未完成")

    def list_share_children(self, session, share_id, parent):
        self._validate_session(session, share_id)
        parent = "root" if parent in ("0", 0) else _identifier(parent)
        return self._pages("/adrive/v3/file/list", {
            "share_id": _identifier(share_id), "parent_file_id": parent,
        }, session=session)

    def list_folder(self, ident):
        rows = self._pages("/v2/file/list", {
            "drive_id": self._native_drive_id, "parent_file_id": _identifier(ident),
        })
        return [{"fid": row["fid"], "name": row["file_name"], "is_dir": row["dir"],
                 "size": row["size"]} for row in rows]

    @staticmethod
    def _selection(item):
        if (not isinstance(item, dict) or item.get("dir")
                or item.get("bad_content") or item.get("ban")
                or not safe_name(item.get("file_name"))):
            raise TransferFailed("阿里云盘只允许保存已核验的单个文件")
        return (_identifier(item.get("fid")), item["file_name"], _number(item.get("size")))

    def prepare_save(self, share_url, session, share_id, selected):
        self.check_write_ready()
        self._validate_session(session, share_id)
        try:
            ref = parse_share(share_url)
        except DriveError:
            raise TransferFailed("阿里云盘分享地址无效") from None
        if (ref.drive_id != self.drive_id or ref.share_id != share_id
                or ref.scope_key != session.scope):
            raise TransferFailed("阿里云盘保存来源与已核验分享不一致")
        expected = self._selection(selected)
        renewed = self._session_for(ref)
        parent = selected.get("parent_fid") or "root"
        entries = self.list_share_children(renewed, share_id, parent)
        exact = [item for item in entries if item["fid"] == expected[0]]
        if len(exact) != 1 or self._selection(exact[0]) != expected:
            raise TransferFailed("阿里云盘源文件已变化，停止保存")
        renewed.verified = expected
        return renewed, share_id, dict(selected)

    def submit_save(self, session, share_id, selected, destination_id):
        self.check_write_ready()
        self._validate_session(session, share_id)
        expected = self._selection(selected)
        if session.verified != expected:
            raise TransferFailed("阿里云盘源文件未经保存前复核")
        source_id, _, _ = expected
        response = self._request("/adrive/v2/batch", {
            "requests": [{
                "id": source_id, "method": "POST", "url": "/file/copy",
                "headers": {"Content-Type": "application/json"},
                "body": {
                    "share_id": share_id, "file_id": source_id,
                    "to_drive_id": self._native_drive_id,
                    "to_parent_file_id": _identifier(destination_id), "auto_rename": False,
                },
            }], "resource": "file",
        }, session=session, mutation=True)
        results = response.get("responses")
        if not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], dict):
            raise TransferNotReady("阿里云盘转存提交结果无法确认")
        item = results[0]
        if item.get("id") != source_id:
            raise TransferNotReady("阿里云盘转存响应文件身份不一致")
        body = item.get("body")
        status = item.get("status")
        if not isinstance(body, dict) or isinstance(status, bool) or not isinstance(status, int):
            raise TransferNotReady("阿里云盘转存响应无法确认")
        if 400 <= status < 500 and body.get("code"):
            self._check_result(body, mutation=True)
        if status not in (200, 201, 202) or body.get("code") not in (None, "", 0):
            raise TransferNotReady("阿里云盘单文件转存结果仍需核验")
        if body.get("drive_id") != self._native_drive_id:
            raise TransferNotReady("阿里云盘转存目标盘身份无法确认")
        _identifier(body.get("file_id"))
        task_id = body.get("async_task_id")
        return _identifier(task_id) if task_id else None

    def wait_task(self, task_id):
        task_id = _identifier(task_id)
        deadline = min(time.monotonic() + config.TRANSFER_TIMEOUT,
                       getattr(_request_context, "deadline", None) or float("inf"))
        for _ in range(180):
            if time.monotonic() >= deadline:
                break
            result = self._request("/v2/async_task/get", {"async_task_id": task_id})
            if result.get("async_task_id") != task_id:
                raise TransferNotReady("阿里云盘任务响应身份不一致")
            state = result.get("state")
            if state == "Succeed":
                punished = result.get("punished_file_count", 0)
                if _number(punished):
                    raise TransferTaskFailed("阿里云盘任务含被限制的文件")
                return
            if state == "Failed":
                raise TransferTaskFailed("阿里云盘转存任务已明确失败")
            if state != "Running":
                raise TransferNotReady("阿里云盘任务状态无法确认")
            if deadline - time.monotonic() <= 1:
                break
            time.sleep(1)
        raise TransferNotReady("阿里云盘原转存任务尚未确认，请勿重复提交")

    def check_capacity(self, need_bytes=0):
        need = _number(need_bytes)
        result = self._request(CAPACITY, {}, absolute=True)
        total, used = _number(result.get("drive_total_size")), _number(result.get("drive_used_size"))
        if used > total:
            raise TransferNotReady("阿里云盘容量数据不一致")
        free = total - used
        return free >= max(need, 500 * 1024**2), free

    def create_folder(self, parent, name):
        self.check_write_ready()
        if not safe_name(name):
            raise TransferFailed("阿里云盘目录名无效")
        result = self._request("/adrive/v2/file/createWithFolders", {
            "drive_id": self._native_drive_id, "parent_file_id": _identifier(parent),
            "name": name, "type": "folder", "check_name_mode": "refuse",
        }, mutation=True)
        ident = _identifier(result.get("file_id"))
        if result.get("type") not in (None, "folder"):
            raise TransferNotReady("阿里云盘创建目录类型无法确认")
        return ident

    def remove_file(self, ident, parent):
        self.check_write_ready()
        ident, parent = _identifier(ident), _identifier(parent)
        matches = [row for row in self.list_folder(parent) if row["fid"] == ident]
        if len(matches) != 1 or matches[0]["is_dir"]:
            raise TransferNotReady("阿里云盘删除对象不是精确单文件")
        result = self._request("/v2/recyclebin/trash", {
            "drive_id": self._native_drive_id, "file_id": ident,
        }, mutation=True)
        # A synchronous trash can return {}. Only the subsequent inventory
        # can prove disappearance, and contradictory receipts stop here.
        if (result.get("file_id", ident) != ident or result.get("async_task_id")
                or result.get("drive_id", self._native_drive_id) != self._native_drive_id
                or result.get("failed_file_count", 0) != 0):
            raise TransferNotReady("阿里云盘回收结果与目标文件不一致")
        if any(row["fid"] == ident for row in self.list_folder(parent)):
            raise TransferNotReady("阿里云盘尚未确认删除精确文件")
        return True

    def rename_file(self, ident, name):
        self.check_write_ready()
        if not safe_name(name):
            raise TransferFailed("阿里云盘新文件名无效")
        result = self._request("/v3/file/update", {
            "drive_id": self._native_drive_id, "file_id": _identifier(ident),
            "name": name, "check_name_mode": "refuse",
        }, mutation=True)
        if (result.get("file_id") != ident or result.get("name") != name
                or result.get("drive_id", self._native_drive_id) != self._native_drive_id
                or result.get("async_task_id")):
            raise TransferNotReady("阿里云盘未确认精确文件重命名")
        return True
