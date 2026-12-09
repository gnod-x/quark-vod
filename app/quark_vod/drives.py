"""网盘分享身份与能力注册表。

搜索结果可以先识别所属网盘，但识别并不等于能够读取、转存或删除。
所有高风险流程都应先取得 :class:`ShareRef`，再按驱动声明的能力执行。
这样即使不同网盘复用了相同的分享 ID 或文件 ID，也不会共享缓存和身份记忆。
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from typing import Iterable
from urllib.parse import parse_qs, urlparse


class DriveError(ValueError):
    """网盘分享链接或驱动配置无效。"""


class UnsupportedDriveError(DriveError):
    """链接所属网盘已识别，但当前版本没有对应执行能力。"""


@dataclass(frozen=True)
class DriveCapabilities:
    """一个驱动在当前版本真正可以执行的操作。"""

    inspect: bool = False
    save: bool = False
    resume: bool = False
    playback: bool = False
    remove: bool = False


@dataclass(frozen=True)
class DriveDescriptor:
    """网盘的稳定标识、域名和能力声明。"""

    drive_id: str
    name: str
    hosts: tuple[str, ...]
    capabilities: DriveCapabilities


@dataclass(frozen=True)
class ShareRef:
    """不含凭据的分享引用；password 只在当前请求内存中使用。"""

    drive_id: str
    share_id: str
    canonical_url: str
    password: str = ""

    @property
    def scope_key(self) -> str:
        """返回可持久化的隔离键，不持久化提取码本身。"""
        payload = "|".join((self.drive_id, self.share_id, self.password))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


_SHARE_ID = re.compile(r"^/s/([A-Za-z0-9_-]{3,256})/?$")
_PASSWORD_KEYS = ("pwd", "passcode", "password")


def _host(value: str) -> str:
    parsed = urlparse(str(value or "").strip())
    return (parsed.hostname or "").casefold().rstrip(".")


def _matches(host: str, expected: Iterable[str]) -> bool:
    return any(host == item or host.endswith("." + item) for item in expected)


class DriveRegistry:
    """按主机解析分享，并在执行前校验驱动能力。"""

    def __init__(self, descriptors: Iterable[DriveDescriptor] = ()):
        self._by_id: dict[str, DriveDescriptor] = {}
        for descriptor in descriptors:
            self.register(descriptor)

    def register(self, descriptor: DriveDescriptor) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", descriptor.drive_id):
            raise DriveError("网盘标识无效")
        if descriptor.drive_id in self._by_id:
            raise DriveError("网盘标识重复")
        if not descriptor.hosts or any(not re.fullmatch(r"[a-z0-9.-]+", host) for host in descriptor.hosts):
            raise DriveError("网盘域名无效")
        self._by_id[descriptor.drive_id] = descriptor

    def descriptor(self, drive_id: str) -> DriveDescriptor:
        try:
            return self._by_id[drive_id]
        except KeyError:
            raise UnsupportedDriveError("网盘驱动未注册") from None

    def parse(self, value: str) -> ShareRef:
        raw = str(value or "").strip()
        parsed = urlparse(raw)
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
            raise DriveError("分享链接必须是普通 HTTP(S) 地址")
        host = _host(raw)
        descriptor = next((item for item in self._by_id.values() if _matches(host, item.hosts)), None)
        if descriptor is None:
            raise UnsupportedDriveError("未识别的网盘分享链接")
        match = _SHARE_ID.fullmatch(parsed.path)
        if not match:
            raise DriveError("无法解析网盘分享 ID")
        query = parse_qs(parsed.query)
        fragment = parse_qs(parsed.fragment.lstrip("?"))
        for key, values in fragment.items():
            query.setdefault(key, values)
        password = next((values[0].strip() for key in _PASSWORD_KEYS if (values := query.get(key)) and values[0].strip()), "")
        canonical_host = descriptor.hosts[0]
        canonical = f"https://{canonical_host}/s/{match.group(1)}"
        return ShareRef(descriptor.drive_id, match.group(1), canonical, password)

    def require(self, share: ShareRef | str, capability: str) -> DriveDescriptor:
        ref = self.parse(share) if isinstance(share, str) else share
        return self.require_id(ref.drive_id, capability)

    def require_id(self, drive_id: str, capability: str) -> DriveDescriptor:
        descriptor = self.descriptor(drive_id)
        if not getattr(descriptor.capabilities, capability, False):
            raise UnsupportedDriveError(f"{descriptor.name}暂不支持{capability}操作")
        return descriptor

    def ids(self) -> tuple[str, ...]:
        return tuple(self._by_id)


DRIVES = DriveRegistry(
    (
        DriveDescriptor(
            "quark",
            "夸克网盘",
            ("pan.quark.cn",),
            DriveCapabilities(inspect=True, save=True, resume=True, playback=True, remove=True),
        ),
        # 先识别并隔离阿里云盘链接；真实读取、转存和恢复驱动在后续批次实现。
        DriveDescriptor(
            "alipan",
            "阿里云盘",
            ("alipan.com", "aliyundrive.com"),
            DriveCapabilities(),
        ),
    )
)


def parse_share(value: str) -> ShareRef:
    return DRIVES.parse(value)


def require_drive(value: ShareRef | str, capability: str) -> DriveDescriptor:
    return DRIVES.require(value, capability)


def require_drive_id(drive_id: str, capability: str) -> DriveDescriptor:
    return DRIVES.require_id(drive_id, capability)


def driver_for_share(value: ShareRef | str, openlist_client=None, capability: str = "inspect"):
    """Return the executable driver for a share, or fail closed.

    The import stays lazy so the registry remains usable by search, cache and
    database code without importing the transfer implementation in reverse.
    """
    ref = parse_share(value) if isinstance(value, str) else value
    require_drive(ref, capability)
    if ref.drive_id == "quark":
        from .transfer import QuarkTransfer
        return QuarkTransfer(openlist_client)
    raise UnsupportedDriveError("网盘驱动尚未实现")


def driver_for_row(row, openlist_client=None, capability: str = "inspect"):
    """Select a driver from the persisted row; never use current defaults."""
    try:
        value = row["pan_type"]
    except (KeyError, IndexError, TypeError):
        value = None
    drive_id = str(value or "quark")
    require_drive_id(drive_id, capability)
    if drive_id == "quark":
        from .transfer import QuarkTransfer
        return QuarkTransfer(openlist_client)
    raise UnsupportedDriveError("网盘驱动尚未实现")


def share_scope(value: ShareRef | str) -> str:
    ref = parse_share(value) if isinstance(value, str) else value
    return ref.scope_key
