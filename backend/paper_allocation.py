"""顶层兼容入口：允许 ``import paper_allocation``（backend 在 sys.path 上时）。

规范实现位于 :mod:`domain.paper_allocation`；本文件只做转出，避免与
``domain`` 包内的规范模块产生两份状态。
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
    estimate_demand,
    reallocate_remaining,
)

__all__ = [name for name in dir() if not name.startswith("_")]
