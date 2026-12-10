"""网盘分享身份与能力注册表。

搜索结果可以先识别所属网盘，但识别并不等于能够读取、转存或删除。
所有高风险流程都应先取得 :class:`ShareRef`，再按驱动声明的能力执行。
这样即使不同网盘复用了相同的分享 ID 或文件 ID，也不会共享缓存和身份记忆。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import re
from typing import Callable, Iterable, Protocol, runtime_checkable
from urllib.parse import parse_qs, urlparse

from .drive_protocol import Drive, DrivePaths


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
    share_prefix: str = "/s/"


@dataclass(frozen=True)
class ShareRef:
    """不含凭据的分享引用；password 只在当前请求内存中使用。"""

    drive_id: str
    share_id: str
    canonical_url: str
    password: str = field(default="", repr=False)

    @property
    def scope_key(self) -> str:
        """返回可持久化的隔离键，不持久化提取码本身。"""
        payload = "|".join((self.drive_id, self.share_id, self.password))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@runtime_checkable
class TransferDriver(Protocol):
    """公共业务层可调用的驱动入口。

    工厂返回共享 TransferService；底层网盘 API 的 Drive 协议见
    drive_protocol.py。QuarkTransfer 兼容入口也使用同一公共状态机。
    """

    drive: Drive
    drive_id: str
    paths: DrivePaths

    def is_ready(self) -> bool: ...

    def inspect_share_video(self, share_url, title, season=0, episode=0, **kwargs): ...

    def transfer(self, cat, title, season, episode, share_url, **kwargs): ...

    def list_remote(self, path) -> list: ...

    def remote_exists(self, path) -> bool: ...

    def playback_url(self, path) -> str: ...

    def delete_remote(self, path) -> bool: ...


_SHARE_ID = re.compile(r"^/s/([A-Za-z0-9_-]{1,256})/?$")
_PASSWORD_KEYS = ("pwd", "passcode", "password", "accessCode", "receive_code")
_SHARE_PATHS = {
    "cloud189": re.compile(r"^/t/([A-Za-z0-9_-]{1,256})/?$"),
}



def _host(value: str) -> str:
    parsed = urlparse(str(value or "").strip())
    return (parsed.hostname or "").casefold().rstrip(".")


def _matches(host: str, expected: Iterable[str]) -> bool:
    return any(host == item or host.endswith("." + item) for item in expected)


class DriveRegistry:
    """按主机解析分享，并在执行前校验驱动能力。"""

    def __init__(self, descriptors: Iterable[DriveDescriptor] = ()):
        self._by_id: dict[str, DriveDescriptor] = {}
        self._driver_factories: dict[str, Callable] = {}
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

    def _sync(self):
        if globals().get("DRIVES") is self:
            from .drive_plugins import sync_registry, DrivePluginError
            try:
                sync_registry(self)
            except DrivePluginError:
                raise UnsupportedDriveError("网盘驱动状态无法安全读取") from None

    def descriptor(self, drive_id: str) -> DriveDescriptor:
        self._sync()
        try:
            return self._by_id[drive_id]
        except KeyError:
            raise UnsupportedDriveError("网盘驱动未注册") from None

    def parse(self, value: str) -> ShareRef:
        self._sync()
        raw = str(value or "").strip()
        parsed = urlparse(raw)
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
            raise DriveError("分享链接必须是普通 HTTP(S) 地址")
        if ":" in parsed.netloc:
            raise DriveError("分享链接不能指定端口")
        host = _host(raw)
        descriptor = next((item for item in self._by_id.values() if _matches(host, item.hosts)), None)
        if descriptor is None:
            raise UnsupportedDriveError("未识别的网盘分享链接")
        pattern = _SHARE_PATHS.get(descriptor.drive_id)
        if pattern is None:
            pattern = re.compile("^" + re.escape(descriptor.share_prefix) + r"([A-Za-z0-9_-]{1,256})/?$")
        match = pattern.fullmatch(parsed.path)
        if not match:
            raise DriveError("无法解析网盘分享 ID")
        query = parse_qs(parsed.query, keep_blank_values=True)
        fragment = parse_qs(parsed.fragment.lstrip("?"), keep_blank_values=True)
        if descriptor.drive_id == "p115" and re.fullmatch(r"[A-Za-z0-9]{1,16}", parsed.fragment):
            fragment = {"pwd":[parsed.fragment]}
        for key, values in fragment.items():
            query.setdefault(key, []).extend(values)
        if any(key not in _PASSWORD_KEYS for key in query):
            raise DriveError("分享链接含不支持的参数")
        passwords = {value.strip() for values in query.values() for value in values if value.strip()}
        if len(passwords) > 1:
            raise DriveError("分享链接包含冲突的提取码")
        password = next(iter(passwords), "")
        if password and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", password):
            raise DriveError("分享提取码格式无效")
        canonical_host = descriptor.hosts[0]
        prefix = "t" if descriptor.drive_id == "cloud189" else descriptor.share_prefix.strip("/")
        canonical = f"https://{canonical_host}/{prefix}/{match.group(1)}"
        return ShareRef(descriptor.drive_id, match.group(1), canonical, password)

    def require(self, share: ShareRef | str, capability: str) -> DriveDescriptor:
        ref = self.parse(share) if isinstance(share, str) else share
        return self.require_id(ref.drive_id, capability)

    def require_id(self, drive_id: str, capability: str) -> DriveDescriptor:
        descriptor = self.descriptor(drive_id)
        if globals().get("DRIVES") is self:
            from .drive_plugins import require_active
            require_active(drive_id)
        from .drive_settings import providers
        if drive_id in providers():
            from .drive_settings import DriveSettingsError, effective
            from .runtime_settings import RuntimeSettingsError
            try:
                enabled = effective(drive_id).get("enabled")
            except (DriveSettingsError, RuntimeSettingsError):
                raise UnsupportedDriveError(f"{descriptor.name}配置不可用，请检查网盘设置") from None
            if not enabled:
                raise UnsupportedDriveError(f"{descriptor.name}尚未配置并启用")
        if not getattr(descriptor.capabilities, capability, False):
            raise UnsupportedDriveError(f"{descriptor.name}暂不支持{capability}操作")
        return descriptor

    def ids(self) -> tuple[str, ...]:
        self._sync()
        return tuple(self._by_id)

    def bind_driver(self, drive_id: str, factory: Callable) -> None:
        """Bind the executable adapter for a registered drive."""
        self.descriptor(drive_id)
        if not callable(factory):
            raise DriveError("网盘驱动工厂无效")
        self._driver_factories[drive_id] = factory

    def driver(self, value: ShareRef | str, openlist_client=None, *,
               capability: str = "inspect", preferred: TransferDriver | None = None):
        ref = self.parse(value) if isinstance(value, str) else value
        self.require(ref, capability)
        preferred_id = getattr(preferred, "drive_id", None)
        if not isinstance(preferred_id, str):
            preferred_id = "quark"  # Legacy injected Quark mocks.
        chosen = preferred if preferred is not None and ref.drive_id == preferred_id else None
        factory = self._driver_factories.get(ref.drive_id)
        if factory is None:
            raise UnsupportedDriveError("网盘驱动尚未实现")
        if globals().get("DRIVES") is self:
            from .drive_plugins import build_service
            from .drive_plugins import DrivePluginError
            try:
                return build_service(ref.drive_id, factory, openlist_client, chosen)
            except DrivePluginError:
                raise UnsupportedDriveError("网盘驱动暂不可用") from None
        return chosen if chosen is not None else factory(openlist_client)

    def driver_for_row(self, row, openlist_client=None, *, capability: str = "inspect",
                       preferred: TransferDriver | None = None):
        try:
            value = row["pan_type"]
        except (KeyError, IndexError, TypeError):
            value = None
        drive_id = str(value or "quark")
        self.require_id(drive_id, capability)
        preferred_id = getattr(preferred, "drive_id", None)
        if not isinstance(preferred_id, str):
            preferred_id = "quark"
        chosen = preferred if preferred is not None and drive_id == preferred_id else None
        factory = self._driver_factories.get(drive_id)
        if factory is None:
            raise UnsupportedDriveError("网盘驱动尚未实现")
        if globals().get("DRIVES") is self:
            from .drive_plugins import build_service
            from .drive_plugins import DrivePluginError
            try:
                service = build_service(drive_id, factory, openlist_client, chosen)
            except DrivePluginError:
                raise UnsupportedDriveError("网盘驱动暂不可用") from None
        else:
            service = chosen if chosen is not None else factory(openlist_client)
        from .drive_owners import require as require_owner
        require_owner(row, service)
        return service


DRIVES = DriveRegistry(
    (
        DriveDescriptor(
            "quark",
            "夸克网盘",
            ("pan.quark.cn",),
            DriveCapabilities(inspect=True, save=True, resume=True, playback=True, remove=True),
        ),
        # Implemented adapters remain disabled until the operator configures them.
        DriveDescriptor(
            "alipan",
            "阿里云盘",
            ("alipan.com", "aliyundrive.com"),
            DriveCapabilities(inspect=True, save=True, resume=True, playback=True, remove=True),
        ),
        DriveDescriptor("p115", "115 网盘", ("115.com", "115cdn.com", "anxia.com"),
            DriveCapabilities(inspect=True, save=True, resume=True, playback=True, remove=True)),
        DriveDescriptor("cloud189", "天翼云盘", ("cloud.189.cn",),
            DriveCapabilities(inspect=True, save=True, resume=True, playback=True, remove=True)),
        DriveDescriptor("baidu", "百度网盘", ("pan.baidu.com", "yun.baidu.com"),
            DriveCapabilities(inspect=True, save=True, resume=True, playback=True, remove=True)),
    )
)


def parse_share(value: str) -> ShareRef:
    return DRIVES.parse(value)


def require_drive(value: ShareRef | str, capability: str) -> DriveDescriptor:
    return DRIVES.require(value, capability)


def require_drive_id(drive_id: str, capability: str) -> DriveDescriptor:
    return DRIVES.require_id(drive_id, capability)


def driver_for_share(value: ShareRef | str, openlist_client=None, capability: str = "inspect", *,
                     preferred: TransferDriver | None = None):
    """Return the executable driver for a share, or fail closed.

    The import stays lazy so the registry remains usable by search, cache and
    database code without importing the transfer implementation in reverse.
    """
    return DRIVES.driver(value, openlist_client, capability=capability, preferred=preferred)


def driver_for_row(row, openlist_client=None, capability: str = "inspect", *,
                   preferred: TransferDriver | None = None):
    """Select a driver from the persisted row; never use current defaults."""
    return DRIVES.driver_for_row(row, openlist_client, capability=capability, preferred=preferred)


def _quark_factory(openlist_client=None):
    from .transfer import QuarkTransfer
    return QuarkTransfer(openlist_client)


# Bootstrap builtins without touching runtime files. A damaged runtime must
# still allow the application and authenticated diagnostic API to start.
DRIVES._driver_factories["quark"] = _quark_factory


def _native_factory(drive_id, openlist_client=None):
    from .transfer import TransferService
    if drive_id == "alipan":
        from .alipan_drive import AlipanDrive
        drive = AlipanDrive(openlist_client=openlist_client)
    elif drive_id == "p115":
        from .p115_drive import P115Drive
        drive = P115Drive(openlist_client=openlist_client)
    elif drive_id == "cloud189":
        from .cloud189_drive import Cloud189Drive
        drive = Cloud189Drive(openlist_client=openlist_client)
    elif drive_id == "baidu":
        from .baidu_drive import BaiduDrive
        drive = BaiduDrive(openlist_client=openlist_client)
    else:
        raise UnsupportedDriveError("网盘驱动未注册")
    return TransferService(drive)


for _drive_id in ("alipan", "p115", "cloud189", "baidu"):
    DRIVES._driver_factories[_drive_id] = lambda client=None, drive_id=_drive_id: _native_factory(drive_id, client)



def share_scope(value: ShareRef | str) -> str:
    ref = parse_share(value) if isinstance(value, str) else value
    from .drive_plugins import fingerprint
    epoch = fingerprint(ref.drive_id)
    return hashlib.sha256((ref.scope_key + epoch).encode()).hexdigest() if epoch else ref.scope_key
