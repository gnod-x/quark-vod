# 集成设置与识别记忆

本页描述3.3候选的已实现接口。所有接口要求共享管理Bearer；页面令牌仅留内存。
密钥继续使用显式环境或对应凭据文件，本设置接口不接受AI/Jellyfin/机器人密钥。
原通知页面独立的write-only Telegram token流程保持原约定。

## 非密钥集成设置

GET/PUT `/api/admin/workbench/settings` 管理revision、公开RSS URL、
豆瓣公开feed列表、Telegram接收者白名单、企业微信corp ID和四个宿主同源入口。
GET还返回effective=next_task、凭据存在布尔值和warning，不返回密钥。
PUT必须包含当前revision及所有可写字段，冲突409保留旧文件和浏览器输入。

设置存于 `VOD_DATA_DIR/workbench-settings.json`，0600、跨进程锁、
fsync和原子替换。GET不建目录/锁、不发网络探针；符号链接、特殊文件、
非私有权限和坏文件停止读取。32KiB上限，未知字段/类型拒绝。

- rss_url只允许HTTPS且域名由服务端VOD_WEB_FEED_HOSTS或既有显式feed origin允许。
  默认kkpans.com/www.kkpans.com；禁止userinfo、query、fragment、IP和本地域。
- douban_feeds至多10项，只接受现有引擎验证的官方公开feed。
- telegram_allowed_chat_ids至多50个唯一数字ID；wecom_corp_id不接受密钥或脚本。
- integrations精确为jellyfin_href/cinema_href/iptv_href/danmaku_href，
  仅同源绝对路径，拒绝协议相对、转义、查询、片段和目录逃逸。

原环境feed若包含私密部分，public响应不回显，改为warning要求服务器检查。
任务启动时冻结这份非密钥设置到子进程；RSS/豆瓣/心愿单原引擎读取同一快照。
保存不会触发一次订阅、通知或网络验证，也不恢复任何定时计划。

## 未来识别记忆

GET/PUT/DELETE `/api/admin/workbench/memory` 操作现有AI_CACHE_DB_PATH
（默认data/ai_cache.db）的media_ai_cache，不是另一份记忆副本。
GET支持query/limit，只读mode=ro，未建库时不创建业务数据。
revision是有界记录的SHA256快照；写入BEGIN IMMEDIATE后重新校验，旧revision409。

PUT item字段为raw_name、clean_title、year、media_type、season、episode、
tags、is_ad；media_type为movie/tv/collection，内部tv映射原series，
保留历史collection，不将合集改成电影。写入manual_override=1。
DELETE只删除精确raw_name，SQL参数化；不执行刮削、同步、文件修改或云写。
新库0600，既有文件验证owner/regular/nlink/父级非symlink，拒FIFO/hardlink。

效果仅为未来识别结果。它不修改已有STRM/NFO、不重算文件名episode规则缓存，
不代表已有影视库已经校准；现有NFO季集修正使用单独受保护的nfo_identity操作。
