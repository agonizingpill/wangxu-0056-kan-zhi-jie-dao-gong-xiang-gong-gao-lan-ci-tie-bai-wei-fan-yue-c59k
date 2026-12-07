"""兼容别名模块：以「一箱纸台账」命名的入口，规范实现见
:mod:`domain.paper_allocation`。

``PaperBox`` 是线程安全的箱内余量台账，``allocate_box`` 是分配优化入口。
"""
from domain.paper_allocation import *  # noqa: F401,F403
from domain.paper_allocation import (  # noqa: F401
    ALLEY,
    POINTS,
    STREET,
    InsufficientPaper,
    PaperAllocationError,
    PaperBox,
    PaperInventory,
    PaperStock,
    allocate_box,
    claim_papers,
    reallocate_remaining,
)

__all__ = [name for name in dir() if not name.startswith("_")]
