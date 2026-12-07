"""兼容别名模块：按「纸张分发」命名的入口，规范实现见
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
    distribute_paper,
    distribute_papers,
    split_paper_box,
)

__all__ = [name for name in dir() if not name.startswith("_")]
