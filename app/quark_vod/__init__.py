"""Quark-VOD package metadata and public module exports.

模块划分：
  config           配置单一事实来源（.env 注入 cookie）
  db               SQLite 状态库（转存/播放/清理）
  openlist_client  OpenList 操作（mkdir/list/remove/直链）
  transfer         多网盘转存协调
  strm_manager     strm 三态管理（pending/live/还原）
  server           播放任务与缓存协调
  cleanup          定时清理任务
"""

__all__ = [
    "config", "db", "openlist_client", "transfer", "drive_protocol", "drives",
    "strm_manager", "server", "cleanup",
]

__version__ = '4.0.0'
