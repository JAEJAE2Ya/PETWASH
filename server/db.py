"""SQLite 저장소 (배치, 목표값 전송 이력, 추천·승인 이력, 배치 요약, 카메라 병 판정, 학습용 사진 정보)"""
import sqlite3

from .config import DATA_DIR

DB_PATH = DATA_DIR / "petwash.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS setpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issued_at TEXT NOT NULL,          -- 서버가 보낸 시각 (ISO8601)
    batch_id TEXT,
    target_concentration_pct REAL NOT NULL,
    target_temp_c REAL NOT NULL,
    wash_time_min REAL NOT NULL,
    issued_by TEXT NOT NULL,          -- operator / auto
    result TEXT NOT NULL DEFAULT '전송됨',  -- 전송됨 / 적용됨 / 거부됨
    result_at TEXT,
    result_message TEXT
);

CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,        -- 예: B20261118-001
    created_at TEXT NOT NULL,
    started_at TEXT,
    ended_at TEXT,
    status TEXT NOT NULL DEFAULT '생성됨',  -- 생성됨 / 진행 중 / 종료
    note TEXT,
    contaminated_n INTEGER NOT NULL DEFAULT 0,  -- 카메라 판정: 오염 병 수
    clean_n INTEGER NOT NULL DEFAULT 0,         -- 카메라 판정: 비오염 병 수
    suggested_grade INTEGER,          -- 시스템 제안 등급
    final_grade INTEGER,              -- 작업자가 확정한 등급
    graded_at TEXT
);

CREATE TABLE IF NOT EXISTS decisions (    -- 추천에 대한 작업자 결정 이력
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    batch_id TEXT,
    grade INTEGER,
    recommended TEXT,                 -- 당시 추천 조치 요약 (조치가 필요한 항목만)
    proposed_concentration_pct REAL,  -- 추천 목표값
    proposed_temp_c REAL,
    proposed_wash_time_min REAL,
    decision TEXT NOT NULL,           -- 추천 승인 / 수동 수정 / 세척수 교체 지시
    applied_concentration_pct REAL,   -- 실제로 보낸 목표값
    applied_temp_c REAL,
    applied_wash_time_min REAL
);

CREATE TABLE IF NOT EXISTS batch_summaries (  -- 배치 종료 시 저장하는 요약 (InfluxDB는 긴 기간 조회가 어려우므로)
    batch_id TEXT PRIMARY KEY,
    wash_start TEXT,                  -- 요약 계산 시작 시각 (첫 목표값 적용 시각, 없으면 배치 시작)
    wash_end TEXT,
    samples INTEGER,                  -- 센서 측정 개수
    avg_concentration_pct REAL,
    avg_temp_c REAL,
    avg_turbidity_ntu REAL,
    max_turbidity_ntu REAL,
    pump_on_s REAL,                   -- 약품 투입(펌프 가동) 시간, 초
    heater_on_s REAL,                 -- 히터 가동 시간, 초
    applied_concentration_pct REAL,   -- 마지막으로 장치에 적용된 목표값
    applied_temp_c REAL,
    applied_wash_time_min REAL,
    setpoint_count INTEGER            -- 이 배치에서 적용된 목표값 개수
);

CREATE TABLE IF NOT EXISTS bottles (      -- 실제 카메라가 판정한 병 1개 = 1행 (bottle_id가 있는 판정만, 시뮬레이터 판정은 없음)
    bottle_id TEXT PRIMARY KEY,       -- 예: P20261215-093012-00001 (카메라 프로그램 시작 시각 + 일련번호)
    ts TEXT NOT NULL,                 -- 판정 시각 (병이 판정선을 지난 시각)
    batch_id TEXT,                    -- 판정 당시 진행 중이던 배치 (없으면 NULL)
    label TEXT NOT NULL,              -- contaminated / clean
    confidence REAL NOT NULL,         -- 최종 판정 점수 (프레임 평균, 0~1)
    clean_score REAL,                 -- clean 점수의 프레임 평균
    contaminated_score REAL,          -- contaminated 점수의 프레임 평균
    frames INTEGER,                   -- 판정에 쓴 프레임 수
    flips INTEGER,                    -- 프레임별 판정이 clean↔contaminated 로 바뀐 횟수
    minority_pct REAL,                -- 적은 쪽 판정이 나온 프레임 비율(%)
    confused TEXT,                    -- 헷갈린 이유 (신뢰도 낮음 / 판정 바뀜 / 신뢰도 낮음+판정 바뀜), 아니면 NULL
    model TEXT                        -- 판정한 모델 파일 이름
);
CREATE INDEX IF NOT EXISTS idx_bottles_batch ON bottles(batch_id);

CREATE TABLE IF NOT EXISTS images (       -- 학습용 사진: 파일은 data/images/날짜/ 에 두고 여기에는 찾는 데 필요한 정보만 기록
    image_id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,                 -- 촬영 시각
    batch_id TEXT,                    -- 촬영 당시 진행 중이던 배치 (없으면 NULL)
    reason TEXT NOT NULL,             -- 저장 이유: 주기 / 신뢰도 낮음 / 판정 바뀜 / 신뢰도 낮음+판정 바뀜
    bottle_id TEXT,                   -- 헷갈린 병 때문에 저장한 사진이면 그 병 (주기 사진은 NULL)
    path TEXT NOT NULL,               -- data 폴더 기준 경로 (예: images/20261215/xxx.jpg)
    width INTEGER,
    height INTEGER,
    model TEXT,                       -- 판정한 모델 파일 이름
    detections TEXT,                  -- 사진 속 모든 박스 (JSON 목록): bottle_id, label, score, clean_score, contaminated_score, box
    received_at TEXT NOT NULL         -- 서버가 받은 시각
);
CREATE INDEX IF NOT EXISTS idx_images_batch ON images(batch_id);
CREATE INDEX IF NOT EXISTS idx_images_reason ON images(reason);
"""

BOTTLE_COLUMNS = ("bottle_id", "ts", "batch_id", "label", "confidence", "clean_score", "contaminated_score",
                  "frames", "flips", "minority_pct", "confused", "model")
IMAGE_COLUMNS = ("image_id", "ts", "batch_id", "reason", "bottle_id", "path", "width", "height", "model",
                 "detections", "received_at")


def connect() -> sqlite3.Connection:
    # 호출할 때마다 새 연결을 연다 (MQTT 스레드와 웹 요청 스레드에서 함께 써도 안전)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    DATA_DIR.mkdir(exist_ok=True)
    with connect() as conn:
        conn.executescript(SCHEMA)


def insert_setpoint(sp: dict) -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO setpoints (issued_at, batch_id, target_concentration_pct, target_temp_c,"
            " wash_time_min, issued_by) VALUES (?, ?, ?, ?, ?, ?)",
            (sp["issued_at"], sp["batch_id"], sp["target_concentration_pct"],
             sp["target_temp_c"], sp["wash_time_min"], sp["issued_by"]),
        )
        return cur.lastrowid


def update_setpoint_result(issued_at: str, result: str, at: str, message: str = ""):
    with connect() as conn:
        conn.execute(
            "UPDATE setpoints SET result = ?, result_at = ?, result_message = ? WHERE issued_at = ?",
            (result, at, message, issued_at),
        )


def recent_setpoints(limit: int = 10) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM setpoints ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


# ---------------- 배치 ----------------

def create_batch(batch_id: str, created_at: str, note: str = "") -> dict:
    with connect() as conn:
        conn.execute("INSERT INTO batches (batch_id, created_at, note) VALUES (?, ?, ?)",
                     (batch_id, created_at, note))
    return get_batch(batch_id)


def get_batch(batch_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
    return dict(row) if row else None


def update_batch(batch_id: str, **fields):
    cols = ", ".join(f"{k} = ?" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE batches SET {cols} WHERE batch_id = ?", (*fields.values(), batch_id))


def list_batches(limit: int = 30) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM batches ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def running_batch() -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM batches WHERE status = '진행 중' LIMIT 1").fetchone()
    return dict(row) if row else None


def count_batches_with_prefix(prefix: str) -> int:
    with connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM batches WHERE batch_id LIKE ?", (prefix + "%",)).fetchone()[0]


# ---------------- 추천 결정 이력 ----------------

def insert_decision(d: dict):
    cols = ", ".join(d.keys())
    marks = ", ".join("?" for _ in d)
    with connect() as conn:
        conn.execute(f"INSERT INTO decisions ({cols}) VALUES ({marks})", tuple(d.values()))


def recent_decisions(limit: int = 10, batch_id: str | None = None) -> list[dict]:
    with connect() as conn:
        if batch_id:
            rows = conn.execute("SELECT * FROM decisions WHERE batch_id = ? ORDER BY id DESC LIMIT ?",
                                (batch_id, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


# ---------------- 배치 요약·이력 ----------------

def applied_setpoints(batch_id: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM setpoints WHERE batch_id = ? AND result = '적용됨' ORDER BY id",
                            (batch_id,)).fetchall()
    return [dict(r) for r in rows]


def save_summary(summary: dict):
    cols = ", ".join(summary.keys())
    marks = ", ".join("?" for _ in summary)
    with connect() as conn:
        conn.execute(f"INSERT OR REPLACE INTO batch_summaries ({cols}) VALUES ({marks})", tuple(summary.values()))


def history(limit: int = 200) -> list[dict]:
    """종료된 배치 + 요약 (요약이 없으면 요약 칸은 비어 있음)"""
    with connect() as conn:
        rows = conn.execute(
            "SELECT b.*, s.* , b.batch_id AS batch_id FROM batches b "
            "LEFT JOIN batch_summaries s ON s.batch_id = b.batch_id "
            "WHERE b.status = '종료' ORDER BY b.ended_at DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


# ---------------- 카메라 병 판정·학습용 사진 ----------------

def _insert_ignore(table: str, columns: tuple, row: dict) -> bool:
    """정해진 열만 넣는다. 같은 기본키가 이미 있으면 넣지 않고 False"""
    cols = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    with connect() as conn:
        cur = conn.execute(f"INSERT OR IGNORE INTO {table} ({cols}) VALUES ({marks})",
                           tuple(row.get(c) for c in columns))
        return cur.rowcount == 1


def insert_bottle(row: dict) -> bool:
    """병 판정 1건 기록. 같은 bottle_id가 이미 있으면 False (MQTT QoS 1은 같은 메시지가 두 번 올 수 있음)"""
    return _insert_ignore("bottles", BOTTLE_COLUMNS, row)


def list_bottles(limit: int = 50, batch_id: str | None = None) -> list[dict]:
    with connect() as conn:
        if batch_id:
            rows = conn.execute("SELECT * FROM bottles WHERE batch_id = ? ORDER BY ts DESC LIMIT ?",
                                (batch_id, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM bottles ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def insert_image(row: dict) -> bool:
    return _insert_ignore("images", IMAGE_COLUMNS, row)


def get_image(image_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM images WHERE image_id = ?", (image_id,)).fetchone()
    return dict(row) if row else None


def list_images(limit: int = 50, batch_id: str | None = None, reason: str | None = None) -> list[dict]:
    where, args = [], []
    if batch_id:
        where.append("batch_id = ?")
        args.append(batch_id)
    if reason:
        where.append("reason = ?")
        args.append(reason)
    sql = "SELECT * FROM images" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY ts DESC LIMIT ?"
    with connect() as conn:
        rows = conn.execute(sql, (*args, limit)).fetchall()
    return [dict(r) for r in rows]
