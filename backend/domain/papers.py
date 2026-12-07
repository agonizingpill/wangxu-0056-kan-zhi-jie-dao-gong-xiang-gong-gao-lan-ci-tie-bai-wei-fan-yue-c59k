"""兼容别名模块：复数模块名 ``papers``，规范实现见
:mod:`domain.paper_allocation`。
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
