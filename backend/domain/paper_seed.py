"""为配纸功能准备一组可演示的街口/巷口历史取单与首版分配。

数据是合成演示：街口翻阅量大、常有取空记录（删截下限）；巷口量小但
缺货代价高（``alley_penalty=2``）。幂等：箱子已存在时直接跳过。
"""
from psycopg.types.json import Jsonb

from domain import paper_allocation as pa

BOX_CODE = "PAPER-WY-01"
CAPACITY = 240
ALLEY_PENALTY = 2.0
FORECAST = {"street": 150.0, "alley": 55.0}

# (source_ref, location, taken, clip_emptied, late)
RECORDS = [
    ("PICK-SEED-S-01", "street", 132, False, False),
    ("PICK-SEED-S-02", "street", 145, False, False),
    ("PICK-SEED-S-03", "street", 168, True, False),   # 街口纸夹取空：168 只是需求下限
    ("PICK-SEED-S-04", "street", 120, False, False),
    ("PICK-SEED-A-01", "alley", 38, False, False),
    ("PICK-SEED-A-02", "alley", 44, False, False),
    ("PICK-SEED-A-03", "alley", 52, True, False),      # 巷口纸夹取空：52 只是需求下限
    ("PICK-SEED-A-04", "alley", 35, False, False),
]


def seed_paper(conn, actor: str = "operator") -> dict | None:
    exists = conn.execute(
        "SELECT 1 FROM paper_boxes WHERE code=%s", (BOX_CODE,)
    ).fetchone()
    if exists is not None:
        return None

    conn.execute(
        """
        INSERT INTO paper_boxes(code, capacity, remaining, alley_penalty, forecast, created_by)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT(code) DO NOTHING
        """,
        (BOX_CODE, CAPACITY, CAPACITY, ALLEY_PENALTY, Jsonb(FORECAST), actor),
    )
    conn.cursor().executemany(
        """
        INSERT INTO paper_pickup_records
            (source_ref, box, location, taken, clip_emptied, late, recorded_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(source_ref) DO NOTHING
        """,
        [(ref, BOX_CODE, point, taken, emptied, late, actor)
         for ref, point, taken, emptied, late in RECORDS],
    )

    rows = conn.execute(
        "SELECT * FROM paper_pickup_records WHERE box=%s ORDER BY source_ref",
        (BOX_CODE,),
    ).fetchall()
    plan = pa.allocate_box(
        CAPACITY, forecast=FORECAST, records=rows, alley_penalty=ALLEY_PENALTY,
        history_weight=0.5,
    )
    conn.execute(
        """
        INSERT INTO paper_allocation_versions
            (box, version, kind, allocations, demand, metrics, frozen_issued, created_by)
        VALUES (%s,1,'initial',%s,%s,%s,'{}'::jsonb,%s)
        ON CONFLICT(box, version) DO NOTHING
        """,
        (BOX_CODE, Jsonb(plan["allocations"]), Jsonb(plan["demand"]),
         Jsonb(plan["metrics"]), actor),
    )
    return {"box": BOX_CODE, "allocations": plan["allocations"],
            "demand": plan["demand"], "metrics": plan["metrics"]}
