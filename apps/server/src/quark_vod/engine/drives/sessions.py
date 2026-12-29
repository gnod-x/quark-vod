"""Bind a checked registration to an adapter and its operation surface under one lease."""

from __future__ import annotations

import json
from types import MappingProxyType
from typing import Self

from quark_vod.domain.shares import ShareRef, UnsupportedDriveError
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady
from quark_vod.domain.transfer_state import persisted_drive_id
from quark_vod.engine.drives import drive_owners, drive_plugin_bundle
from quark_vod.engine.drives.admission import require_drive, require_drive_id
from quark_vod.engine.drives.drive_protocol import Drive, LeasedOperations
from quark_vod.engine.drives.providers.alipan_drive import AlipanDrive
from quark_vod.engine.drives.providers.baidu_drive import BaiduDrive
from quark_vod.engine.drives.providers.cloud189_drive import Cloud189Drive
from quark_vod.engine.drives.providers.p115_drive import P115Drive
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.infrastructure.drives import runtime
from quark_vod.infrastructure.drives.catalogue import Registration

_NATIVE = MappingProxyType({
    "quark": QuarkDrive,
    "alipan": AlipanDrive,
    "p115": P115Drive,
    "cloud189": Cloud189Drive,
    "baidu": BaiduDrive,
})


def _adapter(entry: Registration, client):
    ident = entry.descriptor.drive_id
    if ident in _NATIVE:
        factory = _NATIVE[ident]
    else:
        factory = drive_plugin_bundle.load_class({
            "bundle": entry.handle.bundle, "digest": entry.handle.digest, "manifest": json.loads(entry.handle.manifest),
        }, generation=entry.handle.generation)
    return factory(openlist_client=client)


class DriveSession(LeasedOperations):
    """Drive operations that need no knowledge of file selection or transfer scheduling."""

    @classmethod
    def for_share(cls, value: ShareRef | str, openlist_client=None, capability="inspect", *,
                  preferred=None) -> Self:
        entry = require_drive(value, capability)
        try:
            return cls._mount(entry, openlist_client, preferred)
        except runtime.DrivePluginError:
            raise UnsupportedDriveError("网盘驱动暂不可用") from None

    @classmethod
    def for_row(cls, row, openlist_client=None, capability="inspect", *, preferred=None) -> Self:
        entry = require_drive_id(persisted_drive_id(row), capability)
        try:
            return cls._mount(entry, openlist_client, preferred, row=row)
        except runtime.DrivePluginError:
            raise UnsupportedDriveError("网盘驱动暂不可用") from None

    @classmethod
    def _mount(cls, entry: Registration, client, preferred, *, row=None) -> Self:
        with runtime.lease(entry.handle):
            ident = entry.descriptor.drive_id
            if isinstance(preferred, cls) and preferred.drive_id == ident:
                session = preferred
            else:
                session = cls._create(entry, client)
            if session.drive_id != ident:
                raise runtime.DrivePluginError("网盘服务与登记的驱动不符", 409)
            runtime.bind(entry.handle, session, session.drive)
            if row is not None:
                drive_owners.require(row, session)
            return session

    @classmethod
    def _create(cls, entry, client):
        return cls(_adapter(entry, client))

    def __init__(self, drive: Drive):
        self.drive = drive

    @property
    def drive_id(self):
        return self.drive.drive_id

    @property
    def paths(self):
        return self.drive.paths

    @property
    def ol(self):
        return self.drive.ol

    def is_ready(self):
        return self.drive.is_ready() is True

    def resolve_share(self, share_url, *, account="scout"):
        if account == "scout":
            return self.drive.resolve_share(share_url)
        return self.drive.resolve_share(share_url, account=account)

    def list_remote(self, path):
        if self.drive.paths.write(path) != self.drive.paths.root and not self.drive.paths.contains(path):
            raise TransferFailed("远端目录超出所属网盘点播根目录")
        return self.drive.list_path(path)

    def playback_url(self, path):
        if not self.drive.paths.contains(path):
            raise TransferFailed("播放路径超出所属网盘点播根目录")
        return self.drive.media_url(path)

    def remote_exists(self, path):
        if not self.drive.paths.contains(path):
            raise TransferFailed("文件路径超出所属网盘点播根目录")
        result = self.drive.exists(path)
        if type(result) is not bool:
            raise TransferNotReady("远端文件存在性尚未确认")
        return result

    def delete_remote(self, path, *, expected_fid=None, expected_size=None, destination=None):
        if not self.drive.paths.contains(path):
            raise TransferFailed("删除路径超出所属网盘点播根目录")
        options = {}
        if expected_fid is not None:
            options.update(expected_fid=expected_fid, expected_size=expected_size, destination=destination)
        if self.drive.remove(path, **options) is not True:
            raise TransferNotReady("所属网盘未确认删除，保存状态已保留")
        return True
