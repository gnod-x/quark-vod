"""Failure categories shared by drive adapters and transfer policy."""


class TransferNotReady(Exception):
    """网盘未授权或写能力未就绪。"""


class TransferTaskFailed(Exception):
    """The official task explicitly reported a terminal failure."""


class TransferNeedsReview(TransferNotReady):
    """An unidentifiable submission needs an explicit administrator decision."""


class TransferFailed(Exception):
    """转存过程失败。"""


class SaveRejected(TransferFailed):
    """The provider proved that the submission was not accepted."""


class ConfirmedNonVideo(TransferFailed):
    """A successful bounded read proved the saved object is not a video."""


REASONS = {
    'blocked': ('conflict', '文件已封禁'),
    'not_video': ('conflict', '不是视频文件'),
    'short': ('conflict', '时长或体积不足'),
    'metadata_conflict': ('conflict', '片库目录或作品资料不一致'),
    'selection_stale': ('conflict', '所选文件已变化，请重新查包'),
    'unknown_platform': ('needs_resolution', '发行平台尚未识别，请核对该文件'),
    'ambiguous_edition': ('needs_resolution', '无法确认版本，请单独核对该文件'),
    'multiple_unproven_features': ('needs_resolution', '包内有多个未能确认身份的正片，请逐个核对'),
    'variant': ('conflict', '版本不符'),
    'ambiguous_episode': ('conflict', '文件包含冲突或合并集数'),
    'issue': ('conflict', '期数或分段不符'),
    'issue_unknown': ('needs_resolution', '缺少正式期数映射'),
    'date': ('conflict', '播出日期不符'),
    'extras': ('conflict', '番外/花絮'),
    'directory': ('conflict', '作品目录含冲突内容'),
    'season': ('conflict', '季号不符'),
    'season_unknown': ('needs_resolution', '缺少目标季的明确证据'),
    'year': ('conflict', '年份不符'),
    'edition': ('conflict', '改编或剪辑版本不符'),
    'episode': ('conflict', '集数不符'),
    'episode_unknown': ('needs_resolution', '集数尚待确认'),
    'identity': ('needs_resolution', '作品身份尚待确认'),
}


MESSAGES = {
    **{code: row[1] for code, row in REASONS.items()},
    "context_incomplete": "缺少核验所需的作品资料，请刷新片目后重试",
    "target_missing": "分享内没有匹配的正片或目标集",
    "inventory_incomplete": "未能完整核对分享，请重新查包",
    "selection_busy": "暂时无法保存选片记录，请稍后重试",
    "save_intent_unconfirmed": "原转存尚未确认，本次选择未保存。请先核对原任务，再使用换源。",
}


class SelectionError(TransferFailed):
    def __init__(self, code):
        self.code = code
        super().__init__(MESSAGES[code])
