"""兼容别名模块：配纸核心的规范实现位于 :mod:`domain.paper_allocation`。

部分调用方/测试按「调度」语义使用 ``paper_dispatch`` 这一模块名，这里原样
转出全部公开 API（:class:`PaperBox`、:func:`allocate_box` 及其命名别名等）。
"""
from domain.paper_allocation import *  # noqa: F401,F403
from domain.paper_allocation import (  # noqa: F401
    ALLEY,
    POINTS,
    STREET,
    InsufficientPaper,
    PaperAllocationError,
    PaperBox,
    allocate_box,
    allocate_paper,
    allocate_paper_box,
    estimate_demand,
    normalize_point,
    reallocate_remaining,
)

__all__ = [name for name in dir() if not name.startswith("_")]
