"""Share identity is independent of accounts, runtime state and executable adapters."""

from dataclasses import dataclass, field
import hashlib
import html
import re
from types import MappingProxyType
from typing import Iterable
from urllib.parse import parse_qs, urlparse, urlsplit

class DriveError(ValueError):
    """网盘分享链接或驱动配置无效。"""


class UnsupportedDriveError(DriveError):
    """链接所属网盘已识别，但当前版本没有对应执行能力。"""


CAPABILITIES = ("inspect", "save", "resume", "playback", "remove")
_ALL = frozenset(CAPABILITIES)


@dataclass(frozen=True, slots=True)
class DriveDescriptor:
    drive_id: str
    name: str
    hosts: tuple[str, ...]
    capabilities: frozenset[str]
    share_prefix: str = "/s/"
    pansou_type: str = ""


BUILTINS = MappingProxyType({
    entry.drive_id: entry
    for entry in (
        DriveDescriptor("quark", "夸克网盘", ("pan.quark.cn",), _ALL, pansou_type="quark"),
        DriveDescriptor("alipan", "阿里云盘", ("alipan.com", "aliyundrive.com"), _ALL, pansou_type="aliyun"),
        DriveDescriptor("p115", "115 网盘", ("115.com", "115cdn.com", "anxia.com"), _ALL, pansou_type="115"),
        DriveDescriptor("cloud189", "天翼云盘", ("cloud.189.cn",), _ALL, "/t/", "tianyi"),
        DriveDescriptor("baidu", "百度网盘", ("pan.baidu.com", "yun.baidu.com"), _ALL, pansou_type="baidu"),
    )
})


@dataclass(frozen=True, slots=True)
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


_PASSWORD_KEYS = ("pwd", "passcode", "password", "accessCode", "receive_code")


def matches_host(host: str, expected: Iterable[str]) -> bool:
    return any(host == item or host.endswith("." + item) for item in expected)


def parse_reference(value: str, descriptors: Iterable[DriveDescriptor]) -> ShareRef:
    raw = str(value or "").strip()
    try:
        parsed = urlparse(raw)
    except ValueError:
        raise DriveError("分享链接格式无效") from None
    if parsed.scheme not in ("http", "https") or parsed.username is not None or parsed.password is not None:
        raise DriveError("分享链接必须是普通 HTTP(S) 地址")
    if ":" in parsed.netloc:
        raise DriveError("分享链接不能指定端口")
    host = (parsed.hostname or "").casefold().rstrip(".")
    descriptor = next((item for item in descriptors if matches_host(host, item.hosts)), None)
    if descriptor is None:
        raise UnsupportedDriveError("未识别的网盘分享链接")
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
    prefix = descriptor.share_prefix.strip("/")
    canonical = f"https://{canonical_host}/{prefix}/{match.group(1)}"
    return ShareRef(descriptor.drive_id, match.group(1), canonical, password)


def canonical_quark_share(url):
    raw = html.unescape(url or '').strip()
    try:
        parsed = urlsplit(raw)
        if (parsed.scheme.lower() not in {'http', 'https'} or
                parsed.hostname is None or parsed.hostname.casefold() != 'pan.quark.cn' or
                parsed.username is not None or parsed.password is not None or
                parsed.port is not None):
            return ''
    except ValueError:
        return ''
    match = re.fullmatch(r'/s/([a-zA-Z0-9]+)', parsed.path)
    if not match:
        return ''

    query_password = ''
    if parsed.query:
        query_match = re.fullmatch(r'pwd=([a-zA-Z0-9]{4})', parsed.query)
        if not query_match:
            return ''
        query_password = query_match.group(1)
    fragment_password = ''
    if parsed.fragment:
        fragment_match = re.fullmatch(r'pwd=([a-zA-Z0-9]{4})', parsed.fragment)
        if not fragment_match:
            return ''
        fragment_password = fragment_match.group(1)
    if query_password and fragment_password and query_password != fragment_password:
        return ''
    return 'https://pan.quark.cn/s/' + match.group(1)
