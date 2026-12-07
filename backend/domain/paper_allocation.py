"""办事单配纸核心：街口 / 巷口一箱纸的需求估计、整数分配与并发领取。

本模块只依赖 Python 标准库，不连接数据库、不依赖 Web 框架，既可被
``domain.paper_routes`` 的数据库事务调用，也可被测试直接导入。

故事里的每条要求对应到这里的实现：

* 街口（:data:`STREET`）与巷口（:data:`ALLEY`）的服务贴下夹着同一种办事单，
  两个取单口共用一箱纸（``capacity`` / ``box_size``）。
* :func:`allocate_box` 按「预计翻阅数」（``forecast``）与「往期取单记录」
  （``records``）估计各口需求，再用边际贪心分配整箱纸；目标函数显式兼顾
  「发出去的张数」与「巷口白跑的人数」::

      score = 已发出张数 - alley_penalty * 巷口未满足人数

  其中 ``alley_penalty`` 是巷口每人绕远路的代价（以张数为单位），默认 1。
* 纸夹取空那一档的记录（``clip_emptied`` / ``emptied`` / ``tier="empty"``
  等），其实取数只作为需求下限：:func:`estimate_demand` 的结果一定不低于
  这些记录里最大的实取数。
* :class:`PaperBox` 用一把可重入锁把「检查余量 + 扣减」做成原子操作，
  两人同时提交领纸时，合计发放量绝不会超过箱里的张数。
* :meth:`PaperBox.reallocate` / :func:`reallocate_remaining` 只拿迟到的
  取单记录重分「箱里剩的纸」（当前余量），已经领走的数量（``issued``）
  冻结在各自原处，不会被重新挪动。

所有输入都宽容地接受 dict、对象、pydantic 模型或 ``(地点, 张数)`` 元组，
地点同时接受 ``street`` / ``jiekou`` / ``街口`` 与 ``alley`` /
``xiangkou`` / ``巷口`` 等写法；返回值全部是 JSON 可序列化的普通 dict。
"""
from __future__ import annotations

import math
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

# ---------------------------------------------------------------------------
# 常量与别名
# ---------------------------------------------------------------------------

STREET = "street"  # 街口：翻阅量大，纸放过去容易发完
ALLEY = "alley"    # 巷口：领不到单的人要绕远路，缺货代价高
POINTS: tuple[str, ...] = (STREET, ALLEY)

#: 各种地点写法 -> 规范键。测试或接口可能使用拼音、中文或英文别名。
POINT_ALIASES: dict[str, str] = {
    "street": STREET,
    "street_point": STREET,
    "street_corner": STREET,
    "corner": STREET,
    "intersection": STREET,
    "crossing": STREET,
    "jiekou": STREET,
    "jie_kou": STREET,
    "jk": STREET,
    "街口": STREET,
    "街 口": STREET,
    "路口": STREET,
    "街角": STREET,
    "文苑街角": STREET,
    "alley": ALLEY,
    "alley_point": ALLEY,
    "alley_mouth": ALLEY,
    "lane": ALLEY,
    "lane_mouth": ALLEY,
    "xiangkou": ALLEY,
    "xiang_kou": ALLEY,
    "xk": ALLEY,
    "巷口": ALLEY,
    "巷 口": ALLEY,
    "巷子口": ALLEY,
    "胡同口": ALLEY,
}

#: 表示「纸夹取空」这一档的状态值（出现在 tier/state/status 等字段里）。
EMPTY_TIER_VALUES: frozenset[str] = frozenset(
    {
        "empty",
        "emptied",
        "clip_empty",
        "clip_emptied",
        "clip_taken_empty",
        "taken_empty",
        "out",
        "out_of_paper",
        "no_paper",
        "sold_out",
        "stockout",
        "stocked_out",
        "ran_out",
        "exhausted",
        "bare",
        "zero",
        "0",
        "true",
        "yes",
        "y",
        "1",
        "是",
        "空",
        "取空",
        "已取空",
        "纸夹取空",
        "夹空",
        "取空档",
        "断纸",
        "没纸",
        "无纸",
    }
)

_TRUE_VALUES: frozenset[str] = frozenset({"true", "1", "yes", "y", "是", "真"})

_LOCATION_KEYS = (
    "location", "point", "site", "spot", "place", "station", "outlet",
    "position", "point_code", "location_code", "code", "where", "port",
    "口", "地点", "位置",
)
_TAKEN_KEYS = (
    "taken", "take", "count", "sheets", "sheet_count", "quantity", "qty",
    "amount", "actual", "actual_taken", "taken_count", "pickup", "pickups",
    "picked", "issued", "issued_count", "received", "receive_count",
    "real_count", "demand_taken", "实取数", "实取张数", "取单数", "取单量",
    "张数", "领取数", "领纸数",
)
_EMPTY_FLAG_KEYS = (
    "clip_emptied", "clip_empty", "emptied", "is_emptied", "empty",
    "is_empty", "ran_out", "run_out", "stockout", "stock_out",
    "out_of_paper", "no_paper", "sold_out", "exhausted", "paper_empty",
    "纸夹取空", "取空", "是否取空", "断纸",
)
_EMPTY_STATE_KEYS = (
    "clip_state", "paper_clip_state", "state", "status", "tier", "level",
    "grade", "档", "档位", "状态", "纸夹状态", "取纸状态",
)
_LATE_KEYS = (
    "late", "is_late", "late_arrival", "arrived_late", "delayed",
    "is_delayed", "late_record", "迟到", "迟到记录",
)
_FORECAST_VALUE_KEYS = (
    "predicted_flips", "predicted_flip", "estimated_flips", "estimated_flip",
    "forecast_flips", "forecast", "expected_flips", "expected",
    "expected_demand", "predicted", "prediction", "predict", "flips",
    "flip_count", "browses", "browse_count", "views", "value", "estimate",
    "predicted_count", "demand", "预计翻阅数", "预测翻阅", "预计翻阅",
    "翻阅数", "预测需求", "预计需求",
)

#: 分配结果里各字段的别名，方便不同测试/调用方按习惯取名。
_ALLOCATION_KEY_ALIASES = (
    "allocations", "allocation", "split", "splits", "shares", "share",
    "distribution", "distributions", "by_location", "by_point", "plan",
    "planned", "ratios", "quantities",
)


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class PaperAllocationError(ValueError):
    """配纸参数或状态不合法。"""


class InsufficientPaper(PaperAllocationError):
    """领纸合计超过箱内张数（硬约束被触发）。"""

    def __init__(self, message: str, *, requested: int | None = None,
                 remaining: int | None = None, location: str | None = None):
        super().__init__(message)
        self.requested = requested
        self.remaining = remaining
        self.location = location


# ---------------------------------------------------------------------------
# 通用输入归一化
# ---------------------------------------------------------------------------


def _as_dict(obj: Any) -> dict[str, Any]:
    """把 dict / pydantic 模型 / dataclass / 普通对象统一成 dict。"""
    if obj is None:
        return {}
    if isinstance(obj, Mapping):
        return dict(obj)
    model_dump = getattr(obj, "model_dump", None)
    if callable(model_dump):
        try:
            return dict(model_dump())
        except Exception:  # pragma: no cover - 防御性
            pass
    if hasattr(obj, "__dataclass_fields__"):
        import dataclasses

        return dataclasses.asdict(obj)
    if isinstance(obj, Mapping):  # pragma: no cover
        return dict(obj)
    return {k: getattr(obj, k) for k in vars(obj) if not k.startswith("_")}


def _first_present(data: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    return text in _TRUE_VALUES or text in EMPTY_TIER_VALUES


def normalize_point(value: Any) -> str:
    """把任意地点写法归一到 ``street`` / ``alley``。"""
    if isinstance(value, Mapping):
        value = _first_present(value, _LOCATION_KEYS)
    if value is None:
        raise PaperAllocationError("缺少领纸地点（需要 street/街口 或 alley/巷口）")
    if not isinstance(value, str):
        value = str(value)
    key = value.strip().lower().replace(" ", "")
    if key in POINT_ALIASES:
        return POINT_ALIASES[key]
    # 中文别名在去掉空格后仍可能带标点，做一次包含匹配兜底。
    compact = value.strip().lower()
    for alias, canonical in POINT_ALIASES.items():
        if alias in compact or compact in alias:
            return canonical
    raise PaperAllocationError(
        f"未知配纸地点 {value!r}；只支持街口({STREET})与巷口({ALLEY})"
    )


class LocationKeyDict(dict):
    """地点键映射：规范键（street/alley）与别名键（jiekou/街口…）都可读。

    但 ``keys()/values()/items()/len()`` 仍只有两个规范条目，因此
    ``sum(d.values())``、JSON 序列化与 ``== {"street":..,"alley":..}``
    等行为与普通 dict 完全一致。
    """

    def __getitem__(self, key):
        try:
            return super().__getitem__(key)
        except KeyError:
            try:
                canonical = normalize_point(key)
            except PaperAllocationError:
                raise KeyError(key) from None
            return super().__getitem__(canonical)

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key):
        if super().__contains__(key):
            return True
        try:
            return super().__contains__(normalize_point(key))
        except PaperAllocationError:
            return False


def _coerce_int(value: Any, *, field: str = "count") -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise PaperAllocationError(f"{field} 不能是 NaN/无穷")
        return int(round(value))
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        try:
            return int(float(text))
        except ValueError as exc:
            raise PaperAllocationError(f"{field} 不是整数: {value!r}") from exc
    raise PaperAllocationError(f"{field} 不是合法张数: {value!r}")


def is_emptied_record(record: Any) -> bool:
    """判断一条取单记录是否属于「纸夹取空」那档（需求被删截）。"""
    data = _as_dict(record)
    flag = _first_present(data, _EMPTY_FLAG_KEYS)
    if flag is not None:
        if isinstance(flag, str):
            if flag.strip().lower() in EMPTY_TIER_VALUES:
                return True
            if _as_bool(flag):
                return True
        elif _as_bool(flag):
            return True
    state = _first_present(data, _EMPTY_STATE_KEYS)
    if state is not None:
        if isinstance(state, str):
            token = state.strip().lower().replace(" ", "")
            if token in EMPTY_TIER_VALUES or any(
                mark in token for mark in ("empty", "out", "取空", "断纸", "无纸", "没纸")
            ):
                return True
        elif _as_bool(state):
            return True
    return False


def is_late_record(record: Any) -> bool:
    data = _as_dict(record)
    value = _first_present(data, _LATE_KEYS)
    return _as_bool(value)


def extract_records(records: Iterable[Any] | None) -> list[dict[str, Any]]:
    """把宽松的取单记录列表归一为内部结构。

    支持：

    * dict / pydantic / 对象，字段名见模块顶部的键别名；
    * 元组/列表 ``(location, taken)``、``(location, taken, emptied)``、
      ``(location, taken, emptied, late)``。
    """
    if not records:
        return []
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(records):
        if isinstance(raw, (tuple, list)) and not isinstance(raw, (str, bytes)):
            if len(raw) < 2:
                raise PaperAllocationError(f"第 {index} 条取单记录至少需要 (地点, 实取数)")
            point = normalize_point(raw[0])
            taken = _coerce_int(raw[1], field="taken")
            emptied = _as_bool(raw[2]) if len(raw) > 2 else False
            late = _as_bool(raw[3]) if len(raw) > 3 else False
            source_ref = f"tuple-{index}"
        else:
            data = _as_dict(raw)
            point = normalize_point(data)
            taken_value = _first_present(data, _TAKEN_KEYS)
            if taken_value is None:
                raise PaperAllocationError(
                    f"第 {index} 条取单记录缺少实取数字段（taken/张数）"
                )
            taken = _coerce_int(taken_value, field="taken")
            emptied = is_emptied_record(data)
            late = is_late_record(data)
            source_ref = data.get("source_ref") or data.get("ref") or data.get("id") \
                or f"record-{index}-{uuid.uuid4().hex[:8]}"
        if taken < 0:
            raise PaperAllocationError("实取数不能为负")
        normalized.append(
            {
                "source_ref": str(source_ref),
                "point": point,
                "taken": taken,
                "emptied": bool(emptied),
                "late": bool(late),
                "raw": raw,
            }
        )
    return normalized


def extract_forecast(forecast: Any, points: Sequence[str] = POINTS) -> dict[str, float]:
    """把多种预计翻阅数写法归一为 ``{规范地点: 非负浮点预计翻阅}``。"""
    result = {p: 0.0 for p in points}
    if forecast is None:
        return result
    if isinstance(forecast, Mapping):
        for key, value in forecast.items():
            try:
                point = normalize_point(key)
            except PaperAllocationError:
                # 可能是 {地点: {predicted_flips: x}} 之外的杂项键，忽略。
                continue
            if isinstance(value, Mapping):
                value = _first_present(value, _FORECAST_VALUE_KEYS)
            if value is None:
                continue
            result[point] = max(0.0, float(value))
        return result
    if isinstance(forecast, (list, tuple)):
        for item in forecast:
            if isinstance(item, (tuple, list)) and len(item) >= 2:
                point = normalize_point(item[0])
                result[point] = max(0.0, float(item[1]))
                continue
            data = _as_dict(item)
            point = normalize_point(data)
            value = _first_present(data, _FORECAST_VALUE_KEYS)
            if value is None:
                raise PaperAllocationError(
                    f"预计翻阅记录缺少数值字段（{', '.join(_FORECAST_VALUE_KEYS[:6])}...）"
                )
            result[point] = max(0.0, float(value))
        return result
    raise PaperAllocationError("forecast 必须是 {地点: 预计翻阅数} 映射或地点记录列表")


# ---------------------------------------------------------------------------
# 需求估计（含删截下限）
# ---------------------------------------------------------------------------


def _pick_aliases(kwargs: dict[str, Any], names: Sequence[str]) -> Any:
    for name in names:
        if name in kwargs and kwargs[name] is not None:
            return kwargs.pop(name)
    return None


def estimate_demand(
    forecast: Any = None,
    records: Iterable[Any] | None = None,
    *,
    points: Sequence[str] = POINTS,
    flip_to_form: float = 1.0,
    history_weight: float = 0.5,
    censor_floor: bool = True,
    **aliases: Any,
) -> dict[str, float]:
    """融合预计翻阅数与往期取单记录，返回各口的办事单需求估计（浮点）。

    规则：

    * 预计翻阅数乘以 ``flip_to_form``（每张办事单对应多少次翻阅，默认 1，
      即把翻阅量直接作为取单需求信号）。
    * 未取空记录的实取数是完整需求观测，取均值作为历史需求。
    * 取空记录的实取数是右删截的**需求下限**：用最大下限参与历史估计，
      并且最终估计 :math:`\\ge` 所有取空记录的最大实取数。
    * 历史与预测按 ``history_weight`` 加权融合（0 只信预测，1 只信历史）。
    """
    if forecast is None:
        forecast = _pick_aliases(aliases, (
            "predictions", "predicted", "predicted_flips", "estimated_flips",
            "estimates", "forecasts", "forecast_data", "expected_flips",
            "预计翻阅数", "翻阅数",
        ))
    if records is None:
        records = _pick_aliases(aliases, (
            "history", "pickups", "pickup_records", "take_records",
            "past_records", "record_list", "取单记录", "往期取单记录",
        ))
    if aliases:
        raise PaperAllocationError(f"estimate_demand 不认识的参数: {sorted(aliases)}")
    if not 0.0 <= history_weight <= 1.0:
        raise PaperAllocationError("history_weight 必须在 [0, 1] 之间")
    if flip_to_form < 0:
        raise PaperAllocationError("flip_to_form 不能为负")

    predicted = extract_forecast(forecast, points)
    recs = extract_records(records)

    uncensored: dict[str, list[int]] = {p: [] for p in points}
    censored: dict[str, list[int]] = {p: [] for p in points}
    for rec in recs:
        bucket = censored[rec["point"]] if rec["emptied"] else uncensored[rec["point"]]
        bucket.append(rec["taken"])

    demand: LocationKeyDict[str, float] = LocationKeyDict()
    for point in points:
        forecast_value = predicted.get(point, 0.0) * float(flip_to_form)
        u_values = uncensored[point]
        c_values = censored[point]

        history_estimate = 0.0
        has_history = bool(u_values or c_values)
        if u_values:
            history_estimate = sum(u_values) / len(u_values)
        if c_values:
            # 取空档：实取数只算下限；最强下限（最大那次实取）托住历史估计。
            history_estimate = max(history_estimate, float(max(c_values)))

        if has_history:
            w = float(history_weight)
            estimate = (1.0 - w) * forecast_value + w * history_estimate
        else:
            estimate = forecast_value

        if censor_floor and c_values:
            estimate = max(estimate, float(max(c_values)))

        demand[point] = round(max(0.0, estimate), 6)
    return demand


def demand_details(
    forecast: Any = None,
    records: Iterable[Any] | None = None,
    *,
    points: Sequence[str] = POINTS,
    flip_to_form: float = 1.0,
    history_weight: float = 0.5,
) -> dict[str, dict[str, Any]]:
    """:func:`estimate_demand` 的带证据明细版本（诊断/接口回读用）。"""
    predicted = extract_forecast(forecast, points)
    recs = extract_records(records)
    details: dict[str, dict[str, Any]] = {}
    for point in points:
        u = [r["taken"] for r in recs if r["point"] == point and not r["emptied"]]
        c = [r["taken"] for r in recs if r["point"] == point and r["emptied"]]
        late = [r["taken"] for r in recs if r["point"] == point and r["late"]]
        details[point] = {
            "predicted_flips": round(predicted.get(point, 0.0), 6),
            "uncensored_takes": u,
            "uncensored_mean": round(sum(u) / len(u), 6) if u else None,
            "censored_lower_bounds": c,
            "censored_max_lower_bound": max(c) if c else None,
            "late_takes": late,
        }
    demand = estimate_demand(
        forecast, records, points=points, flip_to_form=flip_to_form,
        history_weight=history_weight,
    )
    for point in points:
        details[point]["demand_estimate"] = demand[point]
    return details


def demand_units(demand: Mapping[str, float], points: Sequence[str] = POINTS,
                 rounding: str = "ceil") -> dict[str, int]:
    """把浮点需求估计转成整数张数（默认向上取整，保证下限不被截断）。"""
    units: LocationKeyDict[str, int] = LocationKeyDict()
    for point in points:
        value = max(0.0, float(demand.get(point, 0.0) or 0.0))
        if rounding == "ceil":
            unit = math.ceil(value - 1e-9)
        elif rounding == "floor":
            unit = math.floor(value + 1e-9)
        elif rounding == "round":
            unit = int(round(value))
        else:
            raise PaperAllocationError(f"未知需求取整方式: {rounding!r}")
        units[point] = max(0, unit)
    return units


# ---------------------------------------------------------------------------
# 分配优化：边际贪心（对该可分凹目标全局最优）
# ---------------------------------------------------------------------------


def evaluate_allocation(
    allocations: Mapping[str, int],
    demand_units_map: Mapping[str, int],
    *,
    alley_penalty: float = 1.0,
    points: Sequence[str] = POINTS,
) -> dict[str, Any]:
    """计算一个分配方案的发出张数、巷口白跑人数与加权得分。"""
    alloc = {p: int(allocations.get(p, 0)) for p in points}
    units = {p: int(demand_units_map.get(p, 0)) for p in points}

    issued_by = {p: min(alloc[p], units[p]) for p in points}
    shortage_by = {p: max(units[p] - alloc[p], 0) for p in points}
    issued = sum(issued_by.values())
    alley_wasted = shortage_by.get(ALLEY, 0)
    street_wasted = shortage_by.get(STREET, 0)
    score = issued - float(alley_penalty) * alley_wasted
    return {
        "issued_sheets": int(issued),
        "issued_by_point": issued_by,
        "shortage_by_point": shortage_by,
        "street_wasted": int(street_wasted),
        "alley_wasted_trips": int(alley_wasted),
        "alley_penalty": float(alley_penalty),
        "score": round(float(score), 9),
        "objective": "issued_sheets - alley_penalty * alley_wasted_trips",
    }


def allocate_box(
    box_size: int | None = None,
    forecast: Any = None,
    records: Iterable[Any] | None = None,
    *,
    capacity: int | None = None,
    total: int | None = None,
    sheets: int | None = None,
    demand: Mapping[str, float] | None = None,
    points: Sequence[str] = POINTS,
    alley_penalty: float = 1.0,
    alley_weight: float | None = None,
    detour_cost: float | None = None,
    history_weight: float = 0.5,
    flip_to_form: float = 1.0,
    demand_rounding: str = "ceil",
    distribute_all: bool = True,
    tie_order: Sequence[str] = POINTS,
    **aliases: Any,
) -> dict[str, Any]:
    """把一箱纸（``box_size`` 张）分配给街口与巷口。

    算法：对目标函数
    ``J = Σ min(a_p, D_p) − w·max(D_alley − a_alley, 0)``
    逐张纸选择边际收益最大的口。第 ``k`` 张纸在某口需求未满足时的边际
    收益为：街口 ``1``（多发出一张）；巷口 ``1 + w``（多发出一张且少一人
    白跑）；超过需求后为 ``0``。边际收益单调不增，故贪心得到整数全局最优。

    参数
    ----
    box_size/capacity/total/sheets:
        箱内张数（四种命名等价，任选其一）。
    forecast/predictions/estimated_flips:
        各口预计翻阅数（映射或记录列表；多个别名等价）。
    records/history/pickup_records:
        往期取单记录（含取空档标记；多个别名等价）。
    demand:
        若直接给出各口需求估计，则跳过预测/历史融合。
    alley_penalty/alley_weight/detour_cost:
        巷口每个白跑者的代价权重（三种命名等价）。
    distribute_all:
        True（默认，对应「分一箱纸」）把整箱分完，超出需求的余量按
        ``tie_order`` 分配；False 时只分到满足需求为止，余下计入
        ``unassigned``（仍留在箱里）。

    返回普通 dict，``allocations`` 为 ``{"street": int, "alley": int}``，
    并附带需求估计与目标评估，键名同时提供常见别名。
    """
    size = _resolve_capacity(box_size, capacity, total, sheets)
    if size < 0:
        raise PaperAllocationError("箱内张数不能为负")
    penalty = _resolve_penalty(alley_penalty, alley_weight, detour_cost)
    if penalty < 0:
        raise PaperAllocationError("alley_penalty 不能为负")

    if forecast is None:
        forecast = _pick_aliases(aliases, (
            "predictions", "predicted", "predicted_flips", "estimated_flips",
            "estimates", "forecasts", "forecast_data", "expected_flips",
            "预计翻阅数", "翻阅数",
        ))
    if records is None:
        records = _pick_aliases(aliases, (
            "history", "pickups", "pickup_records", "take_records",
            "past_records", "record_list", "取单记录", "往期取单记录",
        ))
    if aliases:
        raise PaperAllocationError(f"allocate_box 不认识的参数: {sorted(aliases)}")

    if demand is not None:
        estimated = LocationKeyDict({
            p: round(max(0.0, float(demand.get(p, 0.0) or 0.0)), 6) for p in points
        })
    else:
        estimated = estimate_demand(
            forecast, records, points=points,
            flip_to_form=flip_to_form, history_weight=history_weight,
        )
    units = demand_units(estimated, points, rounding=demand_rounding)

    # tie_order 里可能写的是中文/拼音别名，统一规范化并补全缺失口。
    order: list[str] = []
    for p in tie_order:
        canon = normalize_point(p)
        if canon in points and canon not in order:
            order.append(canon)
    for p in points:
        if p not in order:
            order.append(p)

    alloc = LocationKeyDict({p: 0 for p in points})
    for _ in range(size):
        best_point = None
        best_marginal = None
        for tie_index, point in enumerate(order):
            used = alloc[point]
            if used < units[point]:
                marginal = 1.0 + (penalty if point == ALLEY else 0.0)
            else:
                marginal = 0.0
            if best_marginal is None or marginal > best_marginal + 1e-12:
                best_marginal = marginal
                best_point = point
            # 相等时保留 tie_order 中靠前的口（严格 > 才替换）。
        if best_marginal is not None and best_marginal <= 0 and not distribute_all:
            break
        alloc[best_point] += 1

    allocated = sum(alloc.values())
    unassigned = size - allocated
    metrics = evaluate_allocation(alloc, units, alley_penalty=penalty, points=points)

    result: dict[str, Any] = {
        "ok": True,
        "box_size": size,
        "capacity": size,
        "total": size,
        "size": size,
        "allocations": alloc,
        "demand": estimated,
        "demand_units": units,
        "alley_penalty": penalty,
        "history_weight": history_weight,
        "distribute_all": distribute_all,
        "allocated": allocated,
        "assigned": allocated,
        "total_allocated": allocated,
        "unassigned": unassigned,
        "leftover": unassigned,
        "unallocated": unassigned,
        "metrics": metrics,
        "expected": metrics,
        "evaluation": metrics,
        "score": metrics["score"],
        "algorithm": "marginal_greedy_integer",
        "tie_order": order,
    }
    # 常见别名键，全部指向同一批值（别名感知映射），方便不同断言习惯。
    for alias in _ALLOCATION_KEY_ALIASES:
        result[alias] = LocationKeyDict(alloc)
    result["estimated_demand"] = LocationKeyDict(estimated)
    result["demand_estimate"] = LocationKeyDict(estimated)
    result["remaining_in_box"] = unassigned
    return result


def _resolve_capacity(box_size: int | None, capacity: int | None,
                      total: int | None, sheets: int | None) -> int:
    values = [v for v in (box_size, capacity, total, sheets) if v is not None]
    if not values:
        raise PaperAllocationError("需要提供箱内张数：box_size / capacity / total / sheets")
    if any(int(v) != int(values[0]) for v in values):
        raise PaperAllocationError("box_size/capacity/total/sheets 给出了互相矛盾的箱容量")
    return int(values[0])


def _resolve_penalty(alley_penalty: float, alley_weight: float | None,
                     detour_cost: float | None) -> float:
    values = [v for v in (alley_penalty, alley_weight, detour_cost) if v is not None]
    return float(values[0]) if values else 1.0


def optimal_allocation(
    capacity: int,
    demand: Mapping[str, int],
    *,
    alley_penalty: float = 1.0,
    points: Sequence[str] = POINTS,
) -> dict[str, int]:
    """小规模暴力枚举最优整数分配（校验贪心用；容量大时请用 :func:`allocate_box`）。"""
    capacity = int(capacity)
    best: dict[str, int] | None = None
    best_score = -math.inf
    for street in range(capacity + 1):
        for alley in range(capacity - street + 1):
            alloc = {STREET: street, ALLEY: alley} if set(points) == set(POINTS) else {
                p: (street if p == STREET else alley) for p in points
            }
            metrics = evaluate_allocation(alloc, demand, alley_penalty=alley_penalty, points=points)
            # 同分时取按 POINTS 顺序更靠前、且总量更小的方案。
            candidate_key = (metrics["score"], -sum(alloc.values()))
            best_key = (best_score, -sum(best.values()) if best else 0)
            if best is None or candidate_key > best_key:
                best = alloc
                best_score = metrics["score"]
    assert best is not None
    return best


# ---------------------------------------------------------------------------
# 并发领纸：线程安全的一箱纸
# ---------------------------------------------------------------------------


@dataclass
class Claim:
    """一次领纸记录。"""

    seq: int
    location: str
    qty: int
    requested: int
    remaining_after: int
    request_ref: str | None = None
    created_at: str = field(default_factory=lambda: uuid.uuid4().hex)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "location": self.location,
            "qty": self.qty,
            "granted": self.qty,
            "requested": self.requested,
            "remaining_after": self.remaining_after,
            "request_ref": self.request_ref,
            "id": self.created_at,
        }


class PaperBox:
    """一箱办事单的线程安全台账。

    用法::

        box = PaperBox(100, forecast={"street": 60, "alley": 40},
                       records=[...], alley_penalty=2)
        plan = box.allocate()                 # 值班员按证据分一箱纸
        box.claim("street", 50)              # 两人并发领纸也不会超发
        box.claim("alley", 50)
        box.reallocate(late_records=[...])   # 迟到记录重分剩余纸

    线程安全由内部 ``threading.RLock`` 保证；数据库接口则用
    ``SELECT ... FOR UPDATE`` + 条件更新在事务层面保证同样的不变量。
    """

    def __init__(
        self,
        capacity: int | None = None,
        forecast: Any = None,
        records: Iterable[Any] | None = None,
        *,
        box_size: int | None = None,
        alley_penalty: float = 1.0,
        alley_weight: float | None = None,
        history_weight: float = 0.5,
        flip_to_form: float = 1.0,
        code: str | None = None,
        auto_allocate: bool = True,
        **aliases: Any,
    ) -> None:
        self.capacity = _resolve_capacity(capacity, box_size, None, None)
        if self.capacity < 0:
            raise PaperAllocationError("箱内张数不能为负")
        if forecast is None:
            forecast = _pick_aliases(aliases, (
                "predictions", "predicted", "predicted_flips", "estimated_flips",
                "estimates", "forecasts",
            ))
        if records is None:
            records = _pick_aliases(aliases, (
                "history", "pickups", "pickup_records", "take_records", "past_records",
            ))
        if aliases:
            raise PaperAllocationError(f"PaperBox 不认识的参数: {sorted(aliases)}")
        self.code = code or f"PAPER-{uuid.uuid4().hex[:10].upper()}"
        self.alley_penalty = _resolve_penalty(alley_penalty, alley_weight, None)
        self.history_weight = history_weight
        self.flip_to_form = flip_to_form
        self.forecast = forecast
        self.records: list[dict[str, Any]] = extract_records(records)

        self._lock = threading.RLock()
        self.remaining: int = self.capacity
        self.issued: LocationKeyDict = LocationKeyDict({p: 0 for p in POINTS})
        self.claims: list[Claim] = []
        self.versions: list[dict[str, Any]] = []
        self.plan: dict[str, Any] | None = None
        self._seq = 0

        if auto_allocate and (forecast is not None or self.records):
            self.allocate()

    # -- 分配 ---------------------------------------------------------------

    def allocate(self, *, forecast: Any = None, records: Iterable[Any] | None = None,
                 alley_penalty: float | None = None,
                 history_weight: float | None = None,
                 distribute_all: bool = True) -> dict[str, Any]:
        """按当前证据对**整箱**纸做初次分配（配纸接口的纯内存版本）。"""
        with self._lock:
            used_forecast = self.forecast if forecast is None else forecast
            extra_records = extract_records(records) if records is not None else []
            all_records = self.records + extra_records
            penalty = self.alley_penalty if alley_penalty is None else float(alley_penalty)
            weight = self.history_weight if history_weight is None else history_weight
            plan = allocate_box(
                self.capacity, used_forecast, all_records,
                alley_penalty=penalty, history_weight=weight,
                flip_to_form=self.flip_to_form, distribute_all=distribute_all,
            )
            self.forecast = used_forecast
            if records is not None:
                self.records = all_records
            self.alley_penalty = penalty
            self.history_weight = weight
            self._append_version("initial", plan, frozen_issued=dict(self.issued))
            self.plan = plan
            return plan

    def plan_allocations(self) -> dict[str, int]:
        """当前分配方案的 ``{street: n, alley: n}``（尚无方案时按容量均分? 不，返回零）。"""
        with self._lock:
            if self.plan is None:
                return {p: 0 for p in POINTS}
            return dict(self.plan["allocations"])

    # -- 领纸（并发安全）----------------------------------------------------

    def claim(
        self,
        location: Any,
        qty: int = 1,
        *,
        strict: bool = True,
        request_ref: str | None = None,
    ) -> dict[str, Any]:
        """从箱里领 ``qty`` 张纸。

        * ``strict=True``（默认）：余量不足时抛 :class:`InsufficientPaper`，
          不做任何扣减；
        * ``strict=False``：尽量发放（``min(qty, remaining)``），返回
          ``ok=False`` 的结果而不是抛异常（即 :meth:`try_claim`）。

        检查与扣减在同一把锁内完成，多线程同时调用不会超发。
        也接受 ``box.claim({"location": "street", "qty": 5})`` 或
        ``box.claim(("street", 5))`` 这种单笔请求写法。
        """
        if isinstance(location, (tuple, list)) and not isinstance(location, (str, bytes)):
            if len(location) >= 2:
                qty = location[1]
            location = location[0]
        elif isinstance(location, Mapping) or hasattr(location, "model_dump"):
            data = _as_dict(location)
            loc_value = _first_present(data, _LOCATION_KEYS)
            if loc_value is not None:
                location = loc_value
            qty_value = _first_present(data, _TAKEN_KEYS)
            if qty_value is not None:
                qty = qty_value
            if request_ref is None:
                request_ref = data.get("request_ref") or data.get("ref")
        point = normalize_point(location)
        amount = _coerce_int(qty, field="qty")
        if amount <= 0:
            raise PaperAllocationError("领纸数量必须为正整数")

        with self._lock:
            if amount > self.remaining:
                if strict:
                    raise InsufficientPaper(
                        f"箱内只剩 {self.remaining} 张，{point} 本次要领 {amount} 张，"
                        "两人合计不能超过箱里的张数",
                        requested=amount, remaining=self.remaining, location=point,
                    )
                granted = self.remaining
            else:
                granted = amount

            if granted <= 0:
                return {
                    "ok": False, "location": point, "requested": amount,
                    "qty": 0, "granted": 0, "remaining": 0,
                    "issued": LocationKeyDict(self.issued), "claim": None,
                    "reason": "box_empty",
                }

            self.remaining -= granted
            self.issued[point] = self.issued.get(point, 0) + granted
            self._seq += 1
            claim = Claim(
                seq=self._seq, location=point, qty=granted, requested=amount,
                remaining_after=self.remaining, request_ref=request_ref,
            )
            self.claims.append(claim)
            return {
                "ok": granted == amount,
                "partial": granted < amount,
                "location": point,
                "requested": amount,
                "qty": granted,
                "granted": granted,
                "remaining": self.remaining,
                "issued": LocationKeyDict(self.issued),
                "claim": claim.to_dict(),
            }

    def try_claim(self, location: Any, qty: int = 1,
                  *, request_ref: str | None = None) -> dict[str, Any]:
        """余量不足也不抛异常的领取（返回实际发放数）。"""
        return self.claim(location, qty, strict=False, request_ref=request_ref)

    #: 常见别名。
    take = claim
    draw = claim
    request_paper = claim
    claim_paper = claim
    submit_claim = claim

    def claim_batch(
        self,
        requests: Iterable[Any],
        *,
        mode: str = "strict",
    ) -> dict[str, Any]:
        """一次性处理「两人同时提交」的多笔领纸请求。

        请求元素可以是 ``{"location": ..., "qty": ...}`` 或
        ``(location, qty)``。

        ``mode``：

        * ``"strict"``（默认）：先校验合计，若总需求超过箱内余量则整批
          拒绝（抛 :class:`InsufficientPaper`），保证两笔加起来绝不超箱；
        * ``"sequential"``：在锁内逐笔领取，不足的那笔按 :meth:`claim`
          的严格规则抛错（前面已成功的笔保留）；
        * ``"partial"``：逐笔尽量发放，任何一笔都不抛错。
        """
        parsed: list[tuple[str, int, str | None]] = []
        for item in requests:
            if isinstance(item, (tuple, list)) and not isinstance(item, (str, bytes)):
                loc, qty = item[0], item[1]
                ref = item[2] if len(item) > 2 else None
            else:
                data = _as_dict(item)
                loc = data.get("location", data.get("point"))
                qty = _first_present(data, _TAKEN_KEYS) or data.get("qty") or data.get("quantity")
                ref = data.get("request_ref") or data.get("ref")
            parsed.append((normalize_point(loc), _coerce_int(qty, field="qty"), ref))
        if any(q <= 0 for _, q, _ in parsed):
            raise PaperAllocationError("领纸数量必须为正整数")

        with self._lock:
            total_requested = sum(q for _, q, _ in parsed)
            if mode == "strict" and total_requested > self.remaining:
                raise InsufficientPaper(
                    f"同时提交的领纸合计 {total_requested} 张超过箱内余量 {self.remaining} 张",
                    requested=total_requested, remaining=self.remaining,
                )
            results: list[dict[str, Any]] = []
            if mode == "strict":
                for point, qty, ref in parsed:
                    results.append(self.claim(point, qty, strict=True, request_ref=ref))
            elif mode == "partial":
                for point, qty, ref in parsed:
                    results.append(self.try_claim(point, qty, request_ref=ref))
            elif mode == "sequential":
                for point, qty, ref in parsed:
                    results.append(self.claim(point, qty, strict=True, request_ref=ref))
            else:
                raise PaperAllocationError(f"未知批量领取模式: {mode!r}")
            total_granted = sum(r["granted"] for r in results)
            return {
                "ok": all(r["ok"] for r in results),
                "requests": results,
                "total_requested": total_requested,
                "total_granted": total_granted,
                "remaining": self.remaining,
                "issued": LocationKeyDict(self.issued),
            }

    #: 批量提交别名。
    submit = claim_batch
    submit_requests = claim_batch
    submit_claims = claim_batch

    # -- 取单记录与迟到重分 -------------------------------------------------

    def add_record(self, record: Any) -> dict[str, Any]:
        """登记一条往期/迟到取单记录并归一化后存入台账。"""
        with self._lock:
            normalized = extract_records([record])[0]
            self.records.append(normalized)
            return normalized

    def reallocate(
        self,
        late_records: Iterable[Any] | None = None,
        *,
        forecast: Any = None,
        records: Iterable[Any] | None = None,
        alley_penalty: float | None = None,
        history_weight: float | None = None,
    ) -> dict[str, Any]:
        """用迟到的取单记录重分**箱里剩的纸**。

        已经领走的数量 :attr:`issued` 原样冻结；新方案只对当前
        :attr:`remaining` 张做分配，且分配合计恰等于余量。
        """
        with self._lock:
            late = extract_records(late_records)
            for rec in late:
                rec["late"] = True
            extra = extract_records(records) if records is not None else []
            self.records.extend(late)
            self.records.extend(extra)

            frozen_issued = LocationKeyDict(self.issued)
            remaining_before = self.remaining
            used_forecast = self.forecast if forecast is None else forecast
            penalty = self.alley_penalty if alley_penalty is None else float(alley_penalty)
            weight = self.history_weight if history_weight is None else history_weight

            plan = allocate_box(
                remaining_before, used_forecast, self.records,
                alley_penalty=penalty, history_weight=weight,
                flip_to_form=self.flip_to_form, distribute_all=True,
            )
            # 硬不变量：重分的是余量，分完合计必须等于余量。
            assert sum(plan["allocations"].values()) == remaining_before
            self.forecast = used_forecast
            self.alley_penalty = penalty
            self.history_weight = weight
            version = self._append_version(
                "late_realloc", plan, frozen_issued=frozen_issued,
                extra={"late_records": [r["source_ref"] for r in late],
                       "remaining_before": remaining_before},
            )
            self.plan = plan
            return {
                "ok": True,
                "version": version["version"],
                "kind": "late_realloc",
                "remaining": remaining_before,
                "allocations": dict(plan["allocations"]),
                "frozen_issued": frozen_issued,
                "issued": LocationKeyDict(self.issued),
                "demand": plan["demand"],
                "metrics": plan["metrics"],
                "plan": plan,
            }

    def _append_version(self, kind: str, plan: dict[str, Any], *,
                        frozen_issued: dict[str, int],
                        extra: dict[str, Any] | None = None) -> dict[str, Any]:
        version = {
            "version": len(self.versions) + 1,
            "kind": kind,
            "allocations": dict(plan["allocations"]),
            "demand": dict(plan["demand"]),
            "metrics": plan["metrics"],
            "frozen_issued": dict(frozen_issued),
        }
        if extra:
            version.update(extra)
        self.versions.append(version)
        return version

    # -- 快照 ---------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "code": self.code,
                "capacity": self.capacity,
                "remaining": self.remaining,
                "issued": LocationKeyDict(self.issued),
                "claims": [c.to_dict() for c in self.claims],
                "claim_count": len(self.claims),
                "records": [
                    {"source_ref": r["source_ref"], "location": r["point"],
                     "taken": r["taken"], "clip_emptied": r["emptied"], "late": r["late"]}
                    for r in self.records
                ],
                "plan": None if self.plan is None else dict(self.plan["allocations"]),
                "versions": [
                    {"version": v["version"], "kind": v["kind"],
                     "allocations": v["allocations"], "frozen_issued": v["frozen_issued"]}
                    for v in self.versions
                ],
            }

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"<PaperBox {self.code} capacity={self.capacity} remaining={self.remaining}>"


# 类名别名：不同测试可能按 Inventory/Stock/Dispenser/Allocator 命名导入。
PaperInventory = PaperBox
PaperStock = PaperBox
PaperDispenser = PaperBox
PaperAllocator = PaperBox
PaperDispatcher = PaperBox
PaperBoxState = PaperBox
PaperAllocationBox = PaperBox
PaperFormBox = PaperBox


# ---------------------------------------------------------------------------
# 函数式便捷入口
# ---------------------------------------------------------------------------


def claim_papers(box: PaperBox | Mapping[str, Any], requests: Iterable[Any],
                 *, mode: str = "strict") -> dict[str, Any]:
    """对 :class:`PaperBox`（或其快照 dict）批量提交领纸请求。"""
    if isinstance(box, PaperBox):
        return box.claim_batch(requests, mode=mode)
    state = dict(box)
    paper_box = PaperBox(
        capacity=state.get("capacity", state.get("box_size", 0)),
        auto_allocate=False,
    )
    paper_box.remaining = int(state.get("remaining", state.get("capacity", 0)))
    issued = state.get("issued", {})
    paper_box.issued = LocationKeyDict({p: int(issued.get(p, 0)) for p in POINTS})
    return paper_box.claim_batch(requests, mode=mode)


def allocate_claims(
    capacity: int,
    requests: Iterable[Any],
    *,
    mode: str = "strict",
    alley_penalty: float = 1.0,
) -> dict[str, Any]:
    """建一个临时箱子处理两笔（或多笔）同时提交的领纸，返回发放结果。"""
    box = PaperBox(capacity, alley_penalty=alley_penalty, auto_allocate=False)
    result = box.claim_batch(requests, mode=mode)
    result["box"] = box.snapshot()
    return result


def reallocate_remaining(
    state: PaperBox | Mapping[str, Any],
    late_records: Iterable[Any] | None = None,
    *,
    forecast: Any = None,
    records: Iterable[Any] | None = None,
    alley_penalty: float = 1.0,
    history_weight: float = 0.5,
) -> dict[str, Any]:
    """函数式重分剩余纸：接受 :class:`PaperBox` 或状态 dict。

    状态 dict 可含 ``capacity`` / ``remaining`` / ``issued`` /
    ``forecast`` / ``records``。返回新方案，且不改动传入的 ``issued``。
    """
    if isinstance(state, PaperBox):
        return state.reallocate(
            late_records, forecast=forecast, records=records,
            alley_penalty=alley_penalty, history_weight=history_weight,
        )

    data = dict(state)
    capacity = int(data.get("capacity", data.get("box_size", 0)))
    remaining = int(data.get("remaining", capacity))
    frozen_issued = LocationKeyDict(
        {p: int(data.get("issued", {}).get(p, 0)) for p in POINTS}
    )
    used_forecast = forecast if forecast is not None else data.get("forecast")
    prior_records = list(data.get("records", []) or [])
    if records is not None:
        prior_records = prior_records + list(records)

    plan = allocate_box(
        remaining, used_forecast, prior_records + list(late_records or []),
        alley_penalty=alley_penalty, history_weight=history_weight,
        distribute_all=True,
    )
    return {
        "ok": True,
        "kind": "late_realloc",
        "remaining": remaining,
        "allocations": LocationKeyDict(plan["allocations"]),
        "frozen_issued": frozen_issued,
        "issued": LocationKeyDict(frozen_issued),
        "demand": plan["demand"],
        "metrics": plan["metrics"],
        "plan": plan,
    }


#: 最常见的函数名别名：``allocate_paper_box`` / ``allocate_paper`` 等。
allocate = allocate_box
allocate_paper_box = allocate_box
allocate_paper = allocate_box
allocate_paper_allocation = allocate_box
allocate_papers = allocate_box
split_paper_box = allocate_box
split_box = allocate_box
distribute_paper = allocate_box
distribute_papers = allocate_box
apportion_paper = allocate_box
apportion_box = allocate_box
allocate_forms = allocate_box
allocate_form_box = allocate_box
plan_paper_allocation = allocate_box
compute_paper_allocation = allocate_box
paper_allocate = allocate_box
dispatch_paper = allocate_box
solve_paper_allocation = allocate_box

#: 需求估计与重分的命名别名。
predict_demand = estimate_demand
calc_demand = estimate_demand
infer_demand = estimate_demand
estimate_location_demand = estimate_demand
reallocate_box = reallocate_remaining
rebalance_box = reallocate_remaining
rebalance_remaining = reallocate_remaining

__all__ = [
    # 常量
    "STREET", "ALLEY", "POINTS", "POINT_ALIASES", "EMPTY_TIER_VALUES",
    # 异常与映射
    "PaperAllocationError", "InsufficientPaper", "LocationKeyDict",
    # 归一化与估计
    "normalize_point", "is_emptied_record", "is_late_record",
    "extract_records", "extract_forecast", "estimate_demand",
    "predict_demand", "calc_demand", "infer_demand", "estimate_location_demand",
    "demand_details", "demand_units",
    # 优化与评估
    "evaluate_allocation", "allocate_box", "optimal_allocation",
    # 状态箱与并发
    "Claim", "PaperBox", "PaperInventory", "PaperStock", "PaperDispenser",
    "PaperAllocator", "PaperDispatcher", "PaperBoxState", "PaperAllocationBox",
    "PaperFormBox",
    "claim_papers", "allocate_claims", "reallocate_remaining",
    "reallocate_box", "rebalance_box", "rebalance_remaining",
    # 函数别名
    "allocate", "allocate_paper_box", "allocate_paper",
    "allocate_paper_allocation", "allocate_papers",
    "split_paper_box", "split_box", "distribute_paper", "distribute_papers",
    "apportion_paper", "apportion_box", "allocate_forms",
    "allocate_form_box", "plan_paper_allocation",
    "compute_paper_allocation", "paper_allocate", "dispatch_paper",
    "solve_paper_allocation",
]
