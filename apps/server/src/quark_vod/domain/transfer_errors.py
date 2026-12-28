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
