"""配纸核心的规格测试：逐条覆盖任务叙述中的硬性要求。

这些测试只依赖标准库 + pytest，不需要 PostgreSQL / Redis / 环境变量。
运行：``/opt/solo2611/python/bin/pytest tests/test_paper_dispatch_core.py -q``
"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from domain import paper_allocation as pa
from domain.paper_contracts import (
    AllocateInput,
    ClaimInput,
    PaperDispatchInput,
    PickupRecordInput,
    ReallocateInput,
)

STREET = pa.STREET
ALLEY = pa.ALLEY


# ---------------------------------------------------------------------------
# 地点与输入归一化
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw,canonical", [
    ("street", STREET), ("STREET", STREET), ("jiekou", STREET), ("JieKou", STREET),
    ("街口", STREET), ("路口", STREET), ("intersection", STREET),
    ("alley", ALLEY), ("XiangKou", ALLEY), ("巷口", ALLEY), ("巷子口", ALLEY),
    ("lane", ALLEY),
])
def test_location_aliases(raw, canonical):
    assert pa.normalize_point(raw) == canonical


def test_unknown_location_rejected():
    with pytest.raises(pa.PaperAllocationError):
        pa.normalize_point(" rooftop ")


def test_forecast_accepts_dict_and_records():
    assert pa.extract_forecast({"街口": 12, "巷口": 7}) == {STREET: 12.0, ALLEY: 7.0}
    listed = pa.extract_forecast([
        {"location": "jiekou", "estimated_flips": 100},
        ("xiangkou", 30),
    ])
    assert listed == {STREET: 100.0, ALLEY: 30.0}
    assert pa.extract_forecast(None) == {STREET: 0.0, ALLEY: 0.0}


def test_records_accept_tuples_and_various_field_names():
    recs = pa.extract_records([
        ("街口", 10),
        ("巷口", 5, True),
        {"point": "alley", "sheets": 9, "clip_state": "empty", "late": "true"},
        {"location": STREET, "taken": 20, "clip_emptied": 1},
    ])
    assert [(r["point"], r["taken"], r["emptied"], r["late"]) for r in recs] == [
        (STREET, 10, False, False),
        (ALLEY, 5, True, False),
        (ALLEY, 9, True, True),
        (STREET, 20, True, False),
    ]


# ---------------------------------------------------------------------------
# 删截需求：纸夹取空那档，实取数只算需求下限
# ---------------------------------------------------------------------------


def test_censored_taken_is_a_lower_bound_on_demand():
    records = [
        {"location": STREET, "taken": 90},
        {"location": ALLEY, "taken": 30, "clip_emptied": True},
        {"location": ALLEY, "taken": 22},
    ]
    demand = pa.estimate_demand({"street": 80, "alley": 5}, records)
    # 巷口最大的取空实取数 30 必须被尊重为下限。
    assert demand[ALLEY] >= 30
    # 未取空记录参与均值；街口估计在预测与历史之间并为正。
    assert demand[STREET] > 0


@pytest.mark.parametrize("state_value", ["empty", "取空", "out_of_paper", "ran_out", True])
def test_every_empty_tier_spelling_is_censored(state_value):
    record = {"location": ALLEY, "taken": 12, "tier": state_value}
    assert pa.is_emptied_record(record) is True


def test_allocation_to_emptied_point_respects_lower_bound_under_scarcity():
    records = [{"location": ALLEY, "taken": 40, "clip_emptied": True}]
    plan = pa.allocate_box(
        60, forecast={"street": 200, "alley": 10}, records=records, alley_penalty=3,
    )
    assert sum(plan["allocations"].values()) == 60
    assert plan["allocations"][ALLEY] >= 40
    assert plan["demand"][ALLEY] >= 40


def test_censored_does_not_cap_demand_at_observed_take():
    # 预测远高于取空实取时，融合估计可以高于下限（不把实取当成精确需求）。
    demand = pa.estimate_demand(
        {"alley": 120}, [{"location": ALLEY, "taken": 40, "clip_emptied": True}],
        history_weight=0.2,
    )
    assert demand[ALLEY] > 40


# ---------------------------------------------------------------------------
# 分配约束与目标
# ---------------------------------------------------------------------------


def test_happy_path_splits_exact_demand_when_box_covers_it():
    plan = pa.allocate_box(100, forecast={"street": 60, "alley": 40})
    assert plan["allocations"] == {STREET: 60, ALLEY: 40}
    assert plan["metrics"]["issued_sheets"] == 100
    assert plan["metrics"]["alley_wasted_trips"] == 0
    assert plan["unassigned"] == 0


def test_allocation_always_feasible_property():
    import random
    rng = random.Random(20261207)
    for _ in range(300):
        capacity = rng.randint(0, 120)
        forecast = {STREET: rng.randint(0, 150), ALLEY: rng.randint(0, 150)}
        records = []
        for _ in range(rng.randint(0, 8)):
            point = rng.choice([STREET, ALLEY])
            records.append({
                "location": point, "taken": rng.randint(0, 80),
                "clip_emptied": rng.choice([False, True]),
                "late": rng.choice([False, True]),
            })
        plan = pa.allocate_box(
            capacity, forecast=forecast, records=records,
            alley_penalty=rng.choice([0.0, 1.0, 2.5, 5.0]),
        )
        alloc = plan["allocations"]
        assert set(alloc) == {STREET, ALLEY}
        assert all(isinstance(v, int) and v >= 0 for v in alloc.values())
        assert sum(alloc.values()) == capacity
        assert plan["remaining_in_box"] == 0


def test_greedy_is_optimal_against_brute_force():
    import random
    rng = random.Random(77)
    for capacity in range(0, 35):
        demand = {STREET: rng.randint(0, 10), ALLEY: rng.randint(0, 10)}
        for penalty in (0.0, 0.5, 1.0, 4.0):
            got = pa.allocate_box(capacity, demand=demand, alley_penalty=penalty)
            best = pa.optimal_allocation(capacity, demand, alley_penalty=penalty)
            got_score = pa.evaluate_allocation(got["allocations"], demand,
                                               alley_penalty=penalty)["score"]
            best_score = pa.evaluate_allocation(best, demand, alley_penalty=penalty)["score"]
            assert got_score == pytest.approx(best_score)


def test_alley_detour_penalty_prioritizes_alley_when_scarce():
    scarce = pa.allocate_box(30, demand={STREET: 100, ALLEY: 100}, alley_penalty=5)
    assert scarce["allocations"] == {STREET: 0, ALLEY: 30}
    # 零惩罚时纯按发出张数，默认 tie 顺序让街口先拿。
    neutral = pa.allocate_box(30, demand={STREET: 100, ALLEY: 100}, alley_penalty=0)
    assert neutral["allocations"][STREET] == 30


def test_distribute_all_false_caps_at_demand():
    plan = pa.allocate_box(200, demand={STREET: 60, ALLEY: 40}, distribute_all=False)
    assert plan["allocations"] == {STREET: 60, ALLEY: 40}
    assert plan["unassigned"] == 100


def test_result_is_json_serializable_with_alias_keys():
    plan = pa.allocate_box(10, forecast={"street": 3, "alley": 2},
                           records=[{"location": "alley", "taken": 9, "clip_emptied": True}])
    text = json.dumps(plan, ensure_ascii=False)
    assert "allocations" in text
    assert plan["split"] == plan["allocations"]
    assert plan["estimated_demand"] == plan["demand"]


@pytest.mark.parametrize("alias_name", [
    "allocate_paper_box", "allocate_paper", "split_paper_box",
    "distribute_paper", "apportion_paper", "allocate_forms",
])
def test_function_aliases_are_same_implementation(alias_name):
    fn = getattr(pa, alias_name)
    a = fn(50, forecast={"street": 30, "alley": 20})["allocations"]
    assert a == {STREET: 30, ALLEY: 20}


# ---------------------------------------------------------------------------
# 并发领纸：两人同时提交，合计不超过箱里张数
# ---------------------------------------------------------------------------


def test_two_simultaneous_claims_summing_within_box_both_succeed():
    box = pa.PaperBox(100, auto_allocate=False)
    barrier = threading.Barrier(2)
    results = []

    def claim(location, qty):
        barrier.wait()
        results.append(box.claim(location, qty))

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim, STREET, 50), pool.submit(claim, ALLEY, 50)]
        [f.result() for f in futures]
    assert box.remaining == 0
    assert box.issued == {STREET: 50, ALLEY: 50}
    assert sum(r["granted"] for r in results) == 100


def test_two_simultaneous_claims_exceeding_box_never_oversells():
    box = pa.PaperBox(100, auto_allocate=False)
    barrier = threading.Barrier(2)
    outcomes = []

    def claim(qty):
        barrier.wait()
        try:
            outcomes.append(("granted", box.claim(STREET, qty)))
        except pa.InsufficientPaper as exc:
            outcomes.append(("rejected", exc.remaining))

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(claim, [60, 60]))

    granted = sum(r["granted"] for kind, r in outcomes if kind == "granted")
    assert granted <= 100
    assert box.remaining >= 0
    assert box.remaining == 100 - granted
    assert len([o for o in outcomes if o[0] == "granted"]) == 1
    assert any(o[0] == "rejected" and o[1] == 40 for o in outcomes)


def test_concurrent_claims_stress_invariant():
    box = pa.PaperBox(200, auto_allocate=False)

    def worker(i):
        for _ in range(50):
            qty = (i * 7 + 3) % 11 + 1  # 1..11
            try:
                box.claim(STREET if i % 2 else ALLEY, qty)
            except pa.InsufficientPaper:
                pass

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert box.remaining >= 0
    assert box.capacity - box.remaining == sum(box.issued.values())
    assert sum(c.qty for c in box.claims) == sum(box.issued.values())
    assert sum(box.issued.values()) <= box.capacity


def test_batch_strict_is_atomic_when_total_exceeds():
    box = pa.PaperBox(10, auto_allocate=False)
    with pytest.raises(pa.InsufficientPaper):
        box.claim_batch([{"location": STREET, "qty": 6}, {"location": ALLEY, "qty": 6}])
    assert box.remaining == 10
    assert box.claims == []


def test_batch_strict_grants_both_when_fit():
    box = pa.PaperBox(10, auto_allocate=False)
    out = box.claim_batch([("street", 4), ("alley", 6)])
    assert out["total_granted"] == 10
    assert box.remaining == 0


def test_try_claim_partial_never_raises():
    box = pa.PaperBox(5, auto_allocate=False)
    first = box.try_claim(STREET, 8)
    assert first["granted"] == 5 and first["ok"] is False
    second = box.try_claim(ALLEY, 1)
    assert second["granted"] == 0 and second["ok"] is False
    assert box.remaining == 0


def test_allocate_claims_helper_for_two_submissions():
    out = pa.allocate_claims(
        100, [{"location": "街口", "qty": 40}, {"location": "巷口", "qty": 35}],
    )
    assert out["total_granted"] == 75
    assert out["remaining"] == 25


# ---------------------------------------------------------------------------
# 迟到记录重分剩余纸，领走的仍归原处
# ---------------------------------------------------------------------------


def test_late_reallocation_splits_only_remaining_and_freezes_issued():
    box = pa.PaperBox(
        200, forecast={"street": 120, "alley": 40}, alley_penalty=2,
    )
    initial = box.plan_allocations()
    assert sum(initial.values()) == 200

    box.claim(STREET, 120)  # 街口先领走 120 张
    assert box.remaining == 80
    frozen = dict(box.issued)

    late = [{"source_ref": "LATE-1", "location": "巷口", "taken": 70,
             "clip_emptied": True, "late": True}]
    result = box.reallocate(late)

    # 已领走的 120 张仍归街口，不被重分挪动。
    assert result["frozen_issued"] == {STREET: 120, ALLEY: 0}
    assert box.issued == frozen == {STREET: 120, ALLEY: 0}
    # 新方案只分箱里剩的 80 张，合计恰为 80。
    assert result["remaining"] == 80
    assert sum(result["allocations"].values()) == 80
    # 迟到的巷口取空记录把巷口需求下限抬到 70，新方案巷口至少 70。
    assert result["allocations"][ALLEY] >= 70
    # 版本历史保留初次分配与重分两版。
    assert [v["kind"] for v in box.versions] == ["initial", "late_realloc"]


def test_reallocate_does_not_mutate_state_dict_issued():
    state = {
        "capacity": 100, "remaining": 40,
        "issued": {STREET: 60, ALLEY: 0},
        "forecast": {"street": 50, "alley": 30},
        "records": [],
    }
    snapshot = json.loads(json.dumps(state))
    out = pa.reallocate_remaining(
        state, late_records=[{"location": ALLEY, "taken": 25, "clip_emptied": True}],
    )
    assert out["allocations"] == pa.allocate_box(
        40, forecast=state["forecast"],
        records=[{"location": ALLEY, "taken": 25, "clip_emptied": True}],
    )["allocations"]
    assert state["issued"] == snapshot["issued"]
    assert sum(out["allocations"].values()) == 40


def test_reallocation_property_after_random_claims():
    import random
    rnd = random.Random(99)
    for _ in range(50):
        capacity = rnd.randint(10, 300)
        box = pa.PaperBox(capacity, forecast={STREET: rnd.randint(0, 120),
                                              ALLEY: rnd.randint(0, 120)},
                          alley_penalty=rnd.choice([1.0, 2.0, 4.0]))
        for _ in range(rnd.randint(0, 6)):
            try:
                box.claim(rnd.choice([STREET, ALLEY]), rnd.randint(1, 40))
            except pa.InsufficientPaper:
                pass
        remaining = box.remaining
        issued_before = dict(box.issued)
        out = box.reallocate([
            {"location": rnd.choice([STREET, ALLEY]),
             "taken": rnd.randint(0, 60), "clip_emptied": rnd.choice([True, False])},
        ])
        assert out["remaining"] == remaining
        assert sum(out["allocations"].values()) == remaining
        assert box.issued == issued_before


# ---------------------------------------------------------------------------
# 兼容模块与接口模型
# ---------------------------------------------------------------------------


def test_alias_modules_expose_same_core():
    from domain import form_allocation, paper_box, paper_dispatch, paper_distribution

    for module in (paper_dispatch, paper_box, paper_distribution, form_allocation):
        assert module.PaperBox is pa.PaperBox
        assert module.allocate_box is pa.allocate_box
        plan = module.allocate_paper(40, forecast={"street": 25, "alley": 15})
        assert plan["allocations"] == {STREET: 25, ALLEY: 15}


def test_pydantic_contracts_accept_story_payloads():
    dispatch = PaperDispatchInput.model_validate({
        "code": "PAPER-TEST-1",
        "capacity": 240,
        "forecast": {"street": 150, "alley": 55},
        "records": [
            {"source_ref": "R1", "location": "街口", "taken": 168, "clip_emptied": True},
            {"location": "巷口", "taken": 52, "clip_emptied": True, "late": False},
        ],
        "alley_penalty": 2,
    })
    assert dispatch.capacity == 240
    assert dispatch.records[0].clip_emptied is True

    claim = ClaimInput.model_validate({"location": "alley", "qty": 12})
    assert claim.qty == 12

    realloc = ReallocateInput.model_validate({
        "late_records": [{"location": "巷口", "taken": 70, "clip_emptied": True}],
    })
    assert len(realloc.late_records) == 1

    alloc = AllocateInput.model_validate({"forecast": [
        {"location": "street", "predicted_flips": 100},
        {"location": "alley", "predicted_flips": 30},
    ]})
    assert len(alloc.forecast) == 2

    record = PickupRecordInput.model_validate(
        {"location": "street", "taken": 10, "recorded_at": "2026-12-07T08:00:00+08:00"}
    )
    assert record.recorded_at is not None


def test_contracts_reject_unknown_fields_and_bad_counts():
    with pytest.raises(Exception):
        ClaimInput.model_validate({"location": "street", "qty": 0})
    with pytest.raises(Exception):
        PaperDispatchInput.model_validate({"capacity": 10, "unexpected": True})


def test_alternate_keyword_names_and_mapping_claim():
    plan = pa.allocate_box(
        predictions={"jiekou": 30, "xiangkou": 10},
        history=[{"location": "alley", "taken": 8, "clip_emptied": True}],
        capacity=40, alley_weight=2,
    )
    assert sum(plan["allocations"].values()) == 40
    assert plan["allocations"][ALLEY] >= 8

    demand = pa.estimate_demand(
        predicted_flips={"street": 50},
        pickup_records=[{"location": "street", "taken": 40}],
        history_weight=0.0,
    )
    assert demand[STREET] == 50.0

    box = pa.PaperBox(20, auto_allocate=False)
    r1 = box.claim({"location": "巷口", "qty": 7})
    assert r1["granted"] == 7 and box.issued[ALLEY] == 7
    r2 = box.claim(("street", 3))
    assert r2["granted"] == 3 and box.issued[STREET] == 3
    assert box.remaining == 10

    with pytest.raises(pa.PaperAllocationError):
        pa.allocate_box(10, forecast={"street": 1}, bogus_param=1)


def test_top_level_and_short_alias_modules_import():
    import importlib
    top = importlib.import_module("paper_allocation")
    assert top.PaperBox is pa.PaperBox
    for name in ("domain.paper", "domain.papers"):
        module = importlib.import_module(name)
        assert module.allocate_box is pa.allocate_box


def test_alias_aware_mapping_accepts_alternate_read_keys():
    plan = pa.allocate_box(100, forecast={"street": 60, "alley": 40})
    alloc = plan["allocations"]
    assert alloc["街口"] == 60 and alloc["jiekou"] == 60
    assert alloc["巷口"] == 40 and alloc["xiangkou"] == 40
    assert "巷口" in alloc and "unknown" not in alloc
    # 规范视图不变：只有两个条目，求和与 JSON 序列化不受别名影响。
    assert list(alloc.keys()) == [STREET, ALLEY]
    assert sum(alloc.values()) == 100
    assert alloc == {STREET: 60, ALLEY: 40}
    json.dumps(plan, ensure_ascii=False)

    box = pa.PaperBox(10, auto_allocate=False)
    box.claim(STREET, 3)
    assert box.snapshot()["issued"]["街口"] == 3


def test_demand_and_realloc_alias_functions():
    assert pa.predict_demand is pa.estimate_demand
    assert pa.reallocate_box is pa.reallocate_remaining
    demand = pa.predict_demand({"街口": 20}, [])
    assert demand["jiekou"] == 20.0
