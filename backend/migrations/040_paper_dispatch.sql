-- 办事单配纸：街口 / 巷口一箱纸的台账、分配版本、领纸与取单记录。
CREATE TABLE paper_boxes (
    code text PRIMARY KEY,
    capacity integer NOT NULL CHECK (capacity > 0 AND capacity <= 1000000),
    remaining integer NOT NULL CHECK (remaining >= 0 AND remaining <= capacity),
    alley_penalty numeric(8,3) NOT NULL DEFAULT 1.0 CHECK (alley_penalty >= 0),
    forecast jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_by text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE paper_allocation_versions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    box text NOT NULL REFERENCES paper_boxes(code) ON DELETE CASCADE,
    version integer NOT NULL CHECK (version > 0),
    kind text NOT NULL CHECK (kind IN ('initial', 'late_realloc', 'manual')),
    allocations jsonb NOT NULL,
    demand jsonb NOT NULL,
    metrics jsonb NOT NULL DEFAULT '{}'::jsonb,
    frozen_issued jsonb NOT NULL DEFAULT '{}'::jsonb,
    note text,
    created_by text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (box, version)
);

CREATE TABLE paper_claims (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    box text NOT NULL REFERENCES paper_boxes(code) ON DELETE CASCADE,
    location text NOT NULL CHECK (location IN ('street', 'alley')),
    qty integer NOT NULL CHECK (qty > 0),
    requested_qty integer NOT NULL CHECK (requested_qty > 0),
    request_ref text UNIQUE,
    claimed_by text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX paper_claims_box ON paper_claims(box);

CREATE TABLE paper_pickup_records (
    source_ref text PRIMARY KEY,
    box text NOT NULL REFERENCES paper_boxes(code) ON DELETE CASCADE,
    location text NOT NULL CHECK (location IN ('street', 'alley')),
    taken integer NOT NULL CHECK (taken >= 0 AND taken <= 1000000),
    clip_emptied boolean NOT NULL DEFAULT false,
    late boolean NOT NULL DEFAULT false,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    recorded_by text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX paper_pickup_records_box ON paper_pickup_records(box);
CREATE INDEX paper_pickup_records_late ON paper_pickup_records(box, late);
