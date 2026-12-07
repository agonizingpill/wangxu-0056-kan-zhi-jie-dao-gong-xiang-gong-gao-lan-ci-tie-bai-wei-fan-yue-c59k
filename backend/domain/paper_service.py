"""配纸领域的数据库编排：箱子、分配版本、并发领纸与迟到重分。

纯算法在 :mod:`domain.paper_allocation`（无数据库依赖）；本模块负责把
接口输入落到 ``paper_*`` 表，并在事务内用行锁保证并发领纸不超箱。
"""
import uuid
from typing import Any

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain import paper_allocation as pa
from domain.paper_contracts import AllocateInput


def _point(value: Any) -> str:
    try:
        return pa.normalize_point(value)
    except pa.PaperAllocationError as exc:
        raise DomainError(422, str(exc)) from None


def get_box(conn, code: str, *, lock: bool = False):
    query = "SELECT * FROM paper_boxes WHERE code=%s"
    if lock:
        query += " FOR UPDATE"
    row = conn.execute(query, (code,)).fetchone()
    if row is None:
        raise DomainError(404, f"配纸箱 {code} 不存在")
    return row


def list_boxes(conn):
    return conn.execute(
        "SELECT * FROM paper_boxes ORDER BY created_at DESC, code"
    ).fetchall()


def issued_summary(conn, code: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT location, COALESCE(SUM(qty), 0) AS qty FROM paper_claims "
        "WHERE box=%s GROUP BY location",
        (code,),
    ).fetchall()
    summary = {p: 0 for p in pa.POINTS}
    for row in rows:
        summary[_point(row["location"])] = int(row["qty"])
    return summary


def next_version(conn, code: str) -> int:
    return int(
        conn.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 AS v FROM paper_allocation_versions WHERE box=%s",
            (code,),
        ).fetchone()["v"]
    )


def insert_version(conn, code: str, version: int, kind: str, plan: dict,
                   actor: str, *, frozen_issued: dict | None = None,
                   note: str | None = None):
    return conn.execute(
        """
        INSERT INTO paper_allocation_versions
            (box, version, kind, allocations, demand, metrics, frozen_issued, note, created_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING *
        """,
        (
            code, version, kind,
            Jsonb(plan["allocations"]), Jsonb(plan["demand"]),
            Jsonb(plan.get("metrics", {})), Jsonb(frozen_issued or {}),
            note, actor,
        ),
    ).fetchone()


def insert_record(conn, code: str, record, actor: str, *, force_late: bool = False):
    """登记一条取单记录；source_ref 缺失时自动生成，冲突时幂等回读。"""
    data = record.model_dump() if hasattr(record, "model_dump") else dict(record)
    get_box(conn, code)
    source_ref = data.get("source_ref") or f"PICK-{code}-{uuid.uuid4().hex[:12]}"
    point = _point(data["location"])
    taken = int(data["taken"])
    emptied = bool(data.get("clip_emptied", False))
    late = bool(force_late or data.get("late", False))
    recorded_at = data.get("recorded_at")

    if recorded_at is not None:
        row = conn.execute(
            """
            INSERT INTO paper_pickup_records
                (source_ref, box, location, taken, clip_emptied, late, recorded_at, recorded_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (source_ref) DO NOTHING RETURNING *
            """,
            (source_ref, code, point, taken, emptied, late, recorded_at, actor),
        ).fetchone()
    else:
        row = conn.execute(
            """
            INSERT INTO paper_pickup_records
                (source_ref, box, location, taken, clip_emptied, late, recorded_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (source_ref) DO NOTHING RETURNING *
            """,
            (source_ref, code, point, taken, emptied, late, actor),
        ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM paper_pickup_records WHERE source_ref=%s", (source_ref,)
        ).fetchone()
    return row


def create_box(conn, body, actor: str):
    return conn.execute(
        """
        INSERT INTO paper_boxes(code, capacity, remaining, alley_penalty, created_by)
        VALUES (%s,%s,%s,%s,%s) RETURNING *
        """,
        (body.code, body.capacity, body.capacity, body.alley_penalty, actor),
    ).fetchone()


def _persist_forecast(conn, code: str, forecast, penalty: float) -> dict:
    normalized = pa.extract_forecast(forecast, pa.POINTS)
    conn.execute(
        "UPDATE paper_boxes SET forecast=%s, alley_penalty=%s WHERE code=%s",
        (Jsonb(normalized), penalty, code),
    )
    return normalized


def allocate(conn, code: str, body: AllocateInput, actor: str, *, kind: str = "initial"):
    """配纸接口核心：融合预测与往期记录，对整箱做整数分配并留版本。"""
    box = get_box(conn, code, lock=True)
    for record in body.records:
        insert_record(conn, code, record, actor)

    penalty = float(body.alley_penalty) if body.alley_penalty is not None \
        else float(box["alley_penalty"])
    forecast = body.forecast if body.forecast is not None else box["forecast"]

    records = conn.execute(
        "SELECT * FROM paper_pickup_records WHERE box=%s AND late=false "
        "ORDER BY created_at, source_ref",
        (code,),
    ).fetchall()
    plan = pa.allocate_box(
        box["capacity"], forecast=forecast, records=records,
        alley_penalty=penalty, history_weight=body.history_weight,
        distribute_all=body.distribute_all,
    )
    _persist_forecast(conn, code, forecast, penalty)

    version = next_version(conn, code)
    version_row = insert_version(
        conn, code, version, kind, plan, actor,
        frozen_issued=issued_summary(conn, code),
    )
    return {
        "box": code,
        "version": version,
        "kind": kind,
        "capacity": plan["box_size"],
        "allocations": plan["allocations"],
        "demand": plan["demand"],
        "demand_units": plan["demand_units"],
        "metrics": plan["metrics"],
        "score": plan["score"],
        "unassigned": plan["unassigned"],
        "alley_penalty": penalty,
        "algorithm": plan["algorithm"],
        "version_row": version_row,
    }


def dispatch_once(conn, body, actor: str):
    """一站式配纸：无 code 时自动建档，随后立即分一箱纸。"""
    code = body.code or f"PAPER-{uuid.uuid4().hex[:12].upper()}"
    existing = conn.execute("SELECT * FROM paper_boxes WHERE code=%s", (code,)).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO paper_boxes(code, capacity, remaining, alley_penalty, created_by) "
            "VALUES (%s,%s,%s,%s,%s)",
            (code, body.capacity, body.capacity, body.alley_penalty, actor),
        )
    elif int(existing["capacity"]) != body.capacity:
        raise DomainError(
            409,
            f"配纸箱 {code} 已存在且容量为 {existing['capacity']}，与请求的 {body.capacity} 不一致",
        )
    alloc_body = AllocateInput(
        forecast=body.forecast,
        records=body.records,
        alley_penalty=body.alley_penalty,
        history_weight=body.history_weight,
        distribute_all=body.distribute_all,
    )
    return allocate(conn, code, alloc_body, actor)


def claim(conn, code: str, body, actor: str):
    """登记一笔领纸；行锁 + 余量校验保证并发合计不超过箱内张数。"""
    point = _point(body.location)
    box = conn.execute(
        "SELECT code, capacity, remaining FROM paper_boxes WHERE code=%s FOR UPDATE",
        (code,),
    ).fetchone()
    if box is None:
        raise DomainError(404, f"配纸箱 {code} 不存在")
    if body.qty > int(box["remaining"]):
        raise DomainError(
            409,
            f"箱内只剩 {box['remaining']} 张，本次领纸 {body.qty} 张；"
            "两人同时提交领纸的合计不能超过箱里的张数",
        )

    conn.execute(
        "UPDATE paper_boxes SET remaining = remaining - %s WHERE code=%s",
        (body.qty, code),
    )
    claim_row = conn.execute(
        """
        INSERT INTO paper_claims(box, location, qty, requested_qty, request_ref, claimed_by)
        VALUES (%s,%s,%s,%s,%s,%s) RETURNING *
        """,
        (code, point, body.qty, body.qty, body.request_ref, actor),
    ).fetchone()
    remaining = conn.execute(
        "SELECT remaining FROM paper_boxes WHERE code=%s", (code,)
    ).fetchone()["remaining"]
    return {
        "claim": claim_row,
        "location": point,
        "granted": int(body.qty),
        "box": {"code": code, "capacity": int(box["capacity"]), "remaining": int(remaining)},
        "issued": issued_summary(conn, code),
    }


def register_record(conn, code: str, body, actor: str):
    return insert_record(conn, code, body, actor)


def reallocate(conn, code: str, body, actor: str):
    """迟到记录驱动的剩余纸重分；已领走份额冻结。"""
    box = get_box(conn, code, lock=True)
    for record in body.late_records:
        insert_record(conn, code, record, actor, force_late=True)

    late_rows = conn.execute(
        "SELECT * FROM paper_pickup_records WHERE box=%s AND late=true "
        "ORDER BY recorded_at, source_ref",
        (code,),
    ).fetchall()
    ontime_rows = conn.execute(
        "SELECT * FROM paper_pickup_records WHERE box=%s AND late=false "
        "ORDER BY created_at, source_ref",
        (code,),
    ).fetchall()

    penalty = float(body.alley_penalty) if body.alley_penalty is not None \
        else float(box["alley_penalty"])
    forecast = body.forecast if body.forecast is not None else box["forecast"]
    frozen_issued = issued_summary(conn, code)

    state = {
        "capacity": int(box["capacity"]),
        "remaining": int(box["remaining"]),
        "issued": frozen_issued,
        "forecast": forecast,
    }
    result = pa.reallocate_remaining(
        state,
        late_records=late_rows,
        records=ontime_rows,
        forecast=forecast,
        alley_penalty=penalty,
        history_weight=body.history_weight,
    )
    _persist_forecast(conn, code, forecast, penalty)

    version = next_version(conn, code)
    version_row = insert_version(
        conn, code, version, "late_realloc", result["plan"], actor,
        frozen_issued=frozen_issued,
        note=f"late_records={len(late_rows)}",
    )
    return {
        "box": code,
        "version": version,
        "kind": "late_realloc",
        "remaining": int(box["remaining"]),
        "allocations": result["allocations"],
        "demand": result["demand"],
        "metrics": result["metrics"],
        "frozen_issued": frozen_issued,
        "issued": frozen_issued,
        "late_record_count": len(late_rows),
        "version_row": version_row,
    }


def detail(conn, code: str):
    box = get_box(conn, code)
    versions = conn.execute(
        """
        SELECT version, kind, allocations, demand, metrics, frozen_issued,
               note, created_by, created_at
        FROM paper_allocation_versions WHERE box=%s ORDER BY version
        """,
        (code,),
    ).fetchall()
    claims = conn.execute(
        "SELECT * FROM paper_claims WHERE box=%s ORDER BY id", (code,)
    ).fetchall()
    records = conn.execute(
        "SELECT * FROM paper_pickup_records WHERE box=%s "
        "ORDER BY created_at DESC, source_ref LIMIT 500",
        (code,),
    ).fetchall()
    latest = versions[-1] if versions else None
    return {
        "box": box,
        "latest_version": latest["version"] if latest else None,
        "latest_allocation": latest["allocations"] if latest else None,
        "versions": versions,
        "issued": issued_summary(conn, code),
        "claims": claims,
        "records": records,
    }
