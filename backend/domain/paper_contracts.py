"""配纸接口的请求/响应模型（与 ``domain.contracts`` 同样的严格输入风格）。"""
from typing import Annotated

from pydantic import AwareDatetime, Field

from domain.contracts import Code, Input


class ForecastPoint(Input):
    """单个取单口的预计翻阅数（NB 预测或值班员核对后的估计）。"""

    location: Annotated[str, Field(min_length=1, max_length=40)]
    predicted_flips: float = Field(ge=0, le=1_000_000)


ForecastInput = dict[str, float] | list[ForecastPoint] | None


class PickupRecordInput(Input):
    """一条往期取单记录。

    ``clip_emptied=True`` 表示「纸夹取空」那一档：此时 ``taken`` 只是
    需求下限，核心估计会按删截观测处理。``late=True`` 表示迟到记录，
    只用于重分箱里剩余的纸。
    """

    source_ref: Code | None = None
    location: Annotated[str, Field(min_length=1, max_length=40)]
    taken: int = Field(ge=0, le=1_000_000)
    clip_emptied: bool = False
    late: bool = False
    recorded_at: AwareDatetime | None = None


class BoxCreateInput(Input):
    code: Code
    capacity: int = Field(gt=0, le=1_000_000)
    alley_penalty: float = Field(default=1.0, ge=0, le=100)


class AllocateInput(Input):
    """按预计翻阅数与往期取单记录给已有箱子做初次分纸。"""

    forecast: ForecastInput = None
    records: list[PickupRecordInput] = Field(default_factory=list)
    alley_penalty: float | None = Field(default=None, ge=0, le=100)
    history_weight: float = Field(default=0.5, ge=0, le=1)
    distribute_all: bool = True


class PaperDispatchInput(Input):
    """一站式「配纸接口」：建档一箱纸并立即按证据分完。"""

    code: Code | None = None
    capacity: int = Field(gt=0, le=1_000_000)
    forecast: ForecastInput = None
    records: list[PickupRecordInput] = Field(default_factory=list)
    alley_penalty: float = Field(default=1.0, ge=0, le=100)
    history_weight: float = Field(default=0.5, ge=0, le=1)
    distribute_all: bool = True


class ClaimInput(Input):
    """一个人提交的一笔领纸（两人并发时各发一个请求）。"""

    location: Annotated[str, Field(min_length=1, max_length=40)]
    qty: int = Field(gt=0, le=1_000_000)
    request_ref: Code | None = None


class ReallocateInput(Input):
    """迟到取单记录到位后，重分箱里剩的纸；已领走的份额不动。"""

    late_records: list[PickupRecordInput] = Field(default_factory=list)
    forecast: ForecastInput = None
    alley_penalty: float | None = Field(default=None, ge=0, le=100)
    history_weight: float = Field(default=0.5, ge=0, le=1)
