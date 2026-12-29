"""Shared bounded HTTP and exact path operations for native drive adapters."""
from __future__ import annotations

import hashlib
import time
from urllib.parse import quote
import zlib

import httpx

from quark_vod.infrastructure.config import config
from quark_vod.engine.drives.drive_protocol import DrivePaths, LeasedOperations, verify_destination
from quark_vod.domain.drive_paths import safe_name
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady
from quark_vod.domain.transfer_state import valid_remote_id
from quark_vod.infrastructure.http.api_http import parse_http_url
from quark_vod.infrastructure.http.request_context import request_context as _request_context
from quark_vod.infrastructure.storage import private

MAX_RESPONSE = 8 * 1024**2
_ENCODING_WINDOWS = {
    "gzip": zlib.MAX_WBITS + 16,
    "x-gzip": zlib.MAX_WBITS + 16,
    "deflate": zlib.MAX_WBITS,
}


def _read_response(response):
    encoding = response.headers.get("Content-Encoding", "").strip().lower()
    if encoding in ("", "identity"):
        decoder = None
    else:
        window = _ENCODING_WINDOWS.get(encoding)
        if window is None:
            raise ValueError("unsupported drive response encoding")
        decoder = zlib.decompressobj(window)
    raw = bytearray()
    received = 0
    for chunk in response.iter_raw(chunk_size=65536):
        received += len(chunk)
        if received > MAX_RESPONSE:
            raise ValueError("drive response exceeds wire limit")
        remaining = MAX_RESPONSE - len(raw)
        if decoder is not None:
            chunk = decoder.decompress(chunk, remaining + 1)
            if decoder.unconsumed_tail or decoder.unused_data:
                raise ValueError("invalid compressed drive response")
        if len(chunk) > remaining:
            raise ValueError("drive response exceeds decoded limit")
        raw.extend(chunk)
    # A complete stream has consumed its checksum and any bytes after it
    # would appear in unused_data. Do not flush an incomplete stream.
    if decoder is not None and not decoder.eof:
        raise ValueError("incomplete compressed drive response")
    return raw


def drive_url(url, hosts):
    """Validate the exact endpoint and send the canonical host to the transport."""
    try:
        parsed = parse_http_url(url)
        host = parsed.hostname.removesuffix(".")
        if parsed.scheme != "https" or parsed.port not in (None, 443) or host not in hosts:
            raise ValueError
    except ValueError:
        raise TransferFailed("网盘接口地址未通过校验") from None
    return parsed._replace(netloc=host).geturl()


class DriveHttp:
    """Only compiled provider hosts; never retry a mutation or follow redirects."""

    def __init__(self, hosts, transport=None):
        self.hosts = frozenset(host.lower().removesuffix(".") for host in hosts)
        self.transport = transport

    def request(self, method, url, *, json=None, data=None, headers=None):
        return self._request(method, url, json=json, data=data, headers=headers)

    def request_text(self, method, url, *, headers=None):
        return self._request(method, url, headers=headers, response_text=True)

    def _request(self, method, url, *, json=None, data=None, headers=None, response_text=False):
        url = drive_url(url, self.hosts)
        deadline = getattr(_request_context, "deadline", None)
        timeout = min(20.0, deadline-time.monotonic()) if deadline else 20.0
        if timeout <= 0:
            raise TransferNotReady("网盘请求预算耗尽")
        try:
            if self.transport is not None:
                if response_text:
                    result = self.transport.request_text(method, url, headers=headers)
                else:
                    result = self.transport.request(method, url, json=json, data=data, headers=headers)
            else:
                request_headers = httpx.Headers(headers)
                request_headers["Accept-Encoding"] = "identity"
                with httpx.Client(follow_redirects=False, trust_env=False, timeout=timeout) as client:
                    with client.stream(method, url, json=json, data=data, headers=request_headers) as response:
                        if not 200 <= response.status_code < 300:
                            raise ValueError
                        raw = _read_response(response)
                        result = raw.decode("utf-8") if response_text else private.parse_json(bytes(raw), MAX_RESPONSE)
            if response_text:
                if not isinstance(result, str) or len(result.encode()) > MAX_RESPONSE:
                    raise ValueError
                return result
            if not isinstance(result, dict):
                raise ValueError
            return result
        except Exception:
            # Network libraries often include credential-bearing URLs/bodies.
            raise TransferNotReady("网盘接口暂不可用，原操作结果需核验") from None


def inventory_size(value):
    if isinstance(value, str) and len(value) <= 19 and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or not 0 <= value < 2**63:
        raise TransferNotReady("目录数量或大小无法确认")
    return value


def complete_page(items, total, offset):
    """A page can prove completion only with a noncontradictory explicit total."""
    total = inventory_size(total)
    if (not isinstance(items, list) or type(offset) is not int or offset < 0
            or total > 10000 or total < offset + len(items) or not items and offset < total):
        raise TransferNotReady("目录分页总数不一致")
    return offset + len(items) == total


class PageEvidence:
    """Cross-check optional totals against each provider's own terminal signal."""

    def __init__(self, limit):
        self.limit = limit
        self.total = None

    def check(self, metadata, count, *, finished, keys=("total",)):
        for key in keys:
            if key in metadata:
                total = inventory_size(metadata[key])
                if total > self.limit or self.total not in (None, total):
                    raise TransferNotReady("目录总数变化或超过上限")
                self.total = total
        if self.total is not None and (count > self.total
                                       or finished is not None and finished != (count == self.total)):
            raise TransferNotReady("目录分页终态与总数不一致")


def page_finished(metadata, length, key):
    """A full page without a continuation field requires one further read."""
    if key not in metadata:
        return True if length < 100 else None
    more = metadata[key]
    if type(more) not in (int, bool) or more not in (0, 1) or more and not length:
        raise TransferNotReady("目录分页状态无法确认")
    return not more


class MountedDrive(LeasedOperations):
    """One account/root per configured provider; inventories use native IDs."""

    drive_id = ""
    hosts = ()
    credential_fields = ()
    default_mount = ""

    def __init__(self, settings=None, openlist_client=None, *, transport=None):
        self._config_bound = settings is None
        if settings is None:
            from quark_vod.engine.drives.drive_settings import effective
            settings = effective(self.drive_id)
        self.settings = dict(settings)
        self._playback_backend = (config.OPENLIST_API, config.OPENLIST_PUBLIC,
                                  config.OPENLIST_ADMIN_USER)
        self.ol = openlist_client
        self.http = DriveHttp(self.hosts, transport)
        mount = self.settings.get("write_mount") or self.default_mount
        root = self.settings.get("write_root") or mount+"/点播"
        play_mount = self.settings.get("play_mount") or mount
        play_root = self.settings.get("play_root") or play_mount+"/点播"
        self.paths = DrivePaths(root, mount, play_mount, play_root)
        self.root_id = str(self.settings.get("root_id") or "")
        self._share_scope = None

    def is_ready(self):
        return bool(self.settings.get("enabled") and self.settings.get("account_id")
                    and self.root_id and all(self.settings.get(key) for key in self.credential_fields))

    def _check_settings_snapshot(self):
        if self._config_bound:
            from quark_vod.engine.drives.drive_settings import DriveSettingsError, effective
            try:
                current = effective(self.drive_id)
            except (DriveSettingsError, OSError, ValueError):
                raise TransferNotReady("网盘配置无法安全读取，原任务已保留") from None
            if current != self.settings:
                raise TransferNotReady("网盘配置在任务执行期间已变化，请核验原任务")

    def _check_playback_context(self):
        self._check_settings_snapshot()
        current = (config.OPENLIST_API, config.OPENLIST_PUBLIC, config.OPENLIST_ADMIN_USER)
        if current != self._playback_backend:
            raise TransferNotReady("播放后端配置在任务执行期间已变化，请重新核验")
        client_base = getattr(self.ol, "base", None)
        if isinstance(client_base, str) and client_base != self._playback_backend[0]:
            raise TransferNotReady("播放客户端不属于当前后端配置")

    def ensure_ready(self):
        self._check_settings_snapshot()
        if not self.is_ready():
            raise TransferNotReady("该网盘尚未配置账号、授权或点播目录")

    def check_write_ready(self):
        self.ensure_ready()

    def account_scope(self):
        identity = (self.drive_id, str(self.settings.get("account_id") or ""))
        return hashlib.sha256(repr(identity).encode()).hexdigest()

    def inventory_scope(self, share_id):
        scope = self._share_scope or str(share_id)
        from quark_vod.infrastructure.drives.runtime import fingerprint
        return (self.drive_id, scope, fingerprint(self.drive_id)), self.account_scope().encode()

    def prepare_save(self, share_url, token, share_id, selected):
        self.ensure_ready()
        return token, share_id, selected

    def ensure_root(self):
        self.ensure_ready()
        self.list_folder(self.root_id)
        return self.root_id

    def folder_identity(self, folder):
        """Baidu overrides this to verify its path against the stable native folder ID."""
        if not valid_remote_id(folder):
            raise TransferNotReady("原生目录身份无法确认")
        return folder

    def folder_id(self, path):
        normalized = self.paths.write(path).rstrip("/")
        if normalized == self.paths.root.rstrip("/"):
            return self.root_id
        if not self.paths.contains(normalized):
            raise TransferFailed("目录不属于该网盘点播范围")
        parts = normalized[len(self.paths.root.rstrip("/"))+1:].split("/")
        current = self.root_id
        for part in parts:
            matches = [item for item in self.list_folder(current) if item["name"] == part]
            if len(matches) > 1:
                raise TransferNotReady("网盘目录同名对象不唯一")
            if not matches:
                return None
            if not matches[0]["is_dir"]:
                raise TransferNotReady("预期目录是其它文件对象")
            current = str(matches[0]["fid"])
        return current

    def list_path(self, path):
        ident = self.folder_id(path)
        if ident is None:
            raise TransferNotReady("点播目录不存在，需核验原任务")
        return self.list_folder(ident)

    def mkdir(self, path):
        self.ensure_ready()
        normalized = self.paths.write(path).rstrip("/")
        if normalized == self.paths.root.rstrip("/"):
            return bool(self.ensure_root())
        if not self.paths.contains(normalized):
            raise TransferFailed("创建目录超出点播范围")
        parent, name = normalized.rsplit("/", 1)
        if not safe_name(name):
            raise TransferFailed("目录名无法确认")
        parent_id = self.folder_id(parent)
        if parent_id is None:
            raise TransferNotReady("上级点播目录不存在")
        entries = [item for item in self.list_folder(parent_id) if item["name"] == name]
        if len(entries) == 1 and entries[0]["is_dir"]:
            return True
        if entries:
            raise TransferNotReady("目标目录已有不明确的同名对象")
        created = self.create_folder(parent_id, name)
        if not created:
            raise TransferNotReady("网盘未确认创建目录")
        return self.folder_id(normalized) == str(created)

    def exists(self, path):
        normalized = self.paths.write(path)
        if not self.paths.contains(normalized):
            raise TransferFailed("文件不属于该网盘点播范围")
        parent, name = normalized.rsplit("/", 1)
        ident = self.folder_id(parent)
        if ident is None:
            return False
        matches = [item for item in self.list_folder(ident) if item["name"] == name]
        if not matches:
            return False
        if len(matches) != 1 or matches[0]["is_dir"] is not False:
            raise TransferNotReady("同名对象无法确认为唯一文件")
        return True

    def media_url(self, path):
        if not self.paths.contains(path):
            raise TransferFailed("播放路径不属于该网盘")
        self._check_playback_context()
        self.check_write_ready()  # Native account verification does not mutate files.
        self._check_playback_context()
        return self._playback_backend[1] + "/d" + quote(self.paths.play(path))

    def direct_url(self, playback_path):
        if not self.paths.contains(playback_path):
            raise TransferFailed("播放路径不属于该网盘")
        self._check_playback_context()
        self.check_write_ready()
        self._check_playback_context()
        if self.ol is None:
            from quark_vod.integrations.openlist.openlist_client import OpenListClient
            self.ol = OpenListClient()
        self._check_playback_context()
        result = self.ol.direct_url(playback_path)
        self._check_playback_context()
        return result

    def refresh_playback(self, playback_path):
        if not self.paths.contains(playback_path):
            raise TransferFailed("播放刷新路径不属于该网盘")
        self._check_playback_context()
        if self.ol is not None:
            result = self.ol.refresh_path_tree(playback_path)
            self._check_playback_context()
            return result
        return False

    def remove(self, path, *, expected_fid=None, expected_size=None, destination=None):
        self.ensure_ready()
        normalized = self.paths.write(path)
        if not self.paths.leaf_parts(normalized):
            raise TransferFailed("仅允许删除点播槽位内的精确文件")
        parent, name = normalized.rsplit("/", 1)
        parent_id = self.folder_id(parent)
        if parent_id is None:
            raise TransferNotReady("删除目录身份不存在")
        exact = [item for item in self.list_folder(parent_id) if item["name"] == name]
        if (len(exact) != 1 or exact[0]["is_dir"] is not False
                or not valid_remote_id(exact[0].get("fid"))):
            raise TransferNotReady("删除文件身份不唯一")
        if expected_fid is not None and str(exact[0]["fid"]) != str(expected_fid):
            raise TransferNotReady("删除目标标识已变化，停止清理")
        if expected_size is not None and (type(expected_size) is not int or expected_size <= 0
                                          or type(exact[0].get("size")) is not int
                                          or exact[0]["size"] != expected_size):
            raise TransferNotReady("删除目标大小已变化，停止清理")
        if destination is not None:
            verify_destination({"destination": destination}, parent, self.folder_identity(parent_id))
        self._check_settings_snapshot()
        if self.remove_file(str(exact[0]["fid"]), parent_id) is not True:
            raise TransferNotReady("网盘未确认文件删除")
        return True

    def check_capacity(self, need_bytes=0):
        raise TransferNotReady("该网盘容量尚未核验")
