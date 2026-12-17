"""SQLite 저장소 (배치·샘플링 검사 결과, 목표값 전송 이력, 작업자 결정 이력, 배치 요약, AI 제안, 카메라 병 판정, 학습용 사진 정보)"""
from contextlib import closing
import sqlite3

from .config import DATA_DIR

DB_PATH = DATA_DIR / "petwash.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tank_a_dosing (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    full_volume_ml REAL NOT NULL,
    dose_ml REAL NOT NULL,
    dose_count INTEGER NOT NULL DEFAULT 0,
    dosed_ml REAL NOT NULL DEFAULT 0
);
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
    graded_at TEXT,
    -- 샘플링 검사 결과: 배치 종료 뒤 일부 배치만 검사하므로, 나중에 이력 CSV로 올려서 채운다
    inspected INTEGER NOT NULL DEFAULT 0,  -- 검사 여부 (0: 미검사, 1: 검사함)
    defect_flake_pct REAL,            -- 불량 플레이크 비율(%), 검사한 배치만
    inspected_at TEXT                 -- 검사 결과를 입력한 시각
);

CREATE TABLE IF NOT EXISTS decisions (    -- 작업자 결정 이력
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    batch_id TEXT,
    grade INTEGER,
    recommended TEXT,                 -- 당시 AI 제안 요약 (예전 기록은 규칙 추천 조치 요약)
    proposed_concentration_pct REAL,  -- 당시 AI 제안 값 (예전 기록은 등급 레시피 값)
    proposed_temp_c REAL,
    proposed_wash_time_min REAL,
    decision TEXT NOT NULL,           -- AI 제안 승인 / AI 제안 수정 후 전송 / 수동 수정 / 세척수 교체 지시 (예전: 추천 승인)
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

CREATE TABLE IF NOT EXISTS ai_proposals (  -- AI 세척 조건 제안 1번 = 1행. 나중에 검사 결과와 비교하려고 승인 여부까지 남긴다
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    requested_at TEXT NOT NULL,
    batch_id TEXT,
    trigger TEXT NOT NULL,            -- 등급 확정 / 경고: (경고 내용) / 작업자 요청
    request_text TEXT,                -- 작업자가 적은 요청 문장
    status TEXT NOT NULL,             -- 요청 중 / 제안됨 / 한계 밖 / 오류 / 승인 / 수정 후 전송 / 대체됨 / 미사용
    model TEXT,                       -- 실제로 답한 모델
    target_concentration_pct REAL,    -- 제안 값 (화면 단위로 반올림한 값)
    target_temp_c REAL,
    wash_time_min REAL,
    summary TEXT,                     -- 한 줄 요약
    response_json TEXT,               -- AI 응답 전체 (근거, 참고 배치, 예상, 주의점, 세척수 교체 권장)
    context_json TEXT,                -- AI에게 보낸 자료
    error TEXT,
    latency_s REAL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    decided_at TEXT                   -- 승인 / 수정 후 전송한 시각
);
CREATE INDEX IF NOT EXISTS idx_ai_batch ON ai_proposals(batch_id);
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


# 나중에 추가한 칸. 예전에 만든 petwash.db에는 CREATE TABLE IF NOT EXISTS가 칸을 더해 주지 않으므로
# 서버가 시작할 때 없는 칸만 추가한다 (정의는 위 SCHEMA와 같아야 함)
ADDED_COLUMNS = {
    "batches": [
        ("inspected", "INTEGER NOT NULL DEFAULT 0"),
        ("defect_flake_pct", "REAL"),
        ("inspected_at", "TEXT"),
        ("camera_source", "TEXT"),  # 병 판정 방식: sim(시뮬레이터 랜덤 판정) / real(실제 카메라)
    ],
}


def init_db():
    DATA_DIR.mkdir(exist_ok=True)
    with closing(connect()) as conn, conn:
        conn.executescript(SCHEMA)
        for table, columns in ADDED_COLUMNS.items():
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in columns:
                if name not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def tank_a_dosing():
    with closing(connect()) as conn:
        row = conn.execute("SELECT * FROM tank_a_dosing WHERE id = 1").fetchone()
        return dict(row) if row else None


def configure_tank_a_dosing(full_volume_ml: float, dose_ml: float):
    with closing(connect()) as conn, conn:
        conn.execute(
            "INSERT INTO tank_a_dosing (id, full_volume_ml, dose_ml) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET full_volume_ml = excluded.full_volume_ml, "
            "dose_ml = excluded.dose_ml",
            (full_volume_ml, dose_ml),
        )


def update_tank_a_dose(reset: bool) -> bool:
    with closing(connect()) as conn, conn:
        sql = ("UPDATE tank_a_dosing SET dose_count = 0, dosed_ml = 0 WHERE id = 1" if reset else
               "UPDATE tank_a_dosing SET dose_count = dose_count + 1, dosed_ml = dosed_ml + dose_ml WHERE id = 1")
        return conn.execute(sql).rowcount == 1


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
    """그날 배치 중 가장 큰 일련번호 (중간 번호가 지워져도 겹치지 않게 개수 대신 최댓값을 쓴다)"""
    with connect() as conn:
        ids = [r[0] for r in conn.execute("SELECT batch_id FROM batches WHERE batch_id LIKE ?", (prefix + "%",))]
    return max((int(i[len(prefix):]) for i in ids if i[len(prefix):].isdigit()), default=0)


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


def batches_by_id() -> dict[str, dict]:
    """모든 배치의 상태와 검사 결과 (검사 결과 CSV를 확인할 때 사용)"""
    with connect() as conn:
        rows = conn.execute("SELECT batch_id, status, inspected, defect_flake_pct FROM batches").fetchall()
    return {r["batch_id"]: dict(r) for r in rows}


def set_inspections(changes: list[dict], at: str) -> int:
    """검사 결과를 한 번에 기록한다 (중간에 실패하면 모두 취소).
    changes: batch_id, inspected(0/1), defect_flake_pct. 값이 그대로인 배치는 입력 시각도 바꾸지 않는다.
    실제로 바뀐 배치 수를 돌려준다."""
    n = 0
    with connect() as conn:
        for c in changes:
            cur = conn.execute(
                "UPDATE batches SET inspected = ?, defect_flake_pct = ?, inspected_at = ? "
                "WHERE batch_id = ? AND (inspected IS NOT ? OR defect_flake_pct IS NOT ?)",
                (c["inspected"], c["defect_flake_pct"], at if c["inspected"] else None,
                 c["batch_id"], c["inspected"], c["defect_flake_pct"]))
            n += cur.rowcount
    return n


def inspected_history(limit: int = 100) -> list[dict]:
    """샘플링 검사 결과가 있는 종료 배치 + 세척 요약 (AI에게 보내는 지난 자료, 최근 순)"""
    with connect() as conn:
        rows = conn.execute(
            "SELECT b.*, s.*, b.batch_id AS batch_id FROM batches b "
            "LEFT JOIN batch_summaries s ON s.batch_id = b.batch_id "
            "WHERE b.status = '종료' AND b.inspected = 1 ORDER BY b.ended_at DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def count_uninspected() -> int:
    with connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM batches WHERE status = '종료' AND inspected = 0").fetchone()[0]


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


# ---------------- AI 제안 ----------------

def insert_ai_proposal(row: dict) -> int:
    cols = ", ".join(row.keys())
    marks = ", ".join("?" for _ in row)
    with connect() as conn:
        return conn.execute(f"INSERT INTO ai_proposals ({cols}) VALUES ({marks})", tuple(row.values())).lastrowid


def update_ai_proposal(proposal_id: int, **fields):
    cols = ", ".join(f"{k} = ?" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE ai_proposals SET {cols} WHERE id = ?", (*fields.values(), proposal_id))


def set_ai_status(batch_id: str, from_status: tuple[str, ...], to_status: str):
    """배치의 제안 중 from_status 상태인 것을 to_status로 (예: 새 제안이 오면 이전 제안은 대체됨)"""
    marks = ", ".join("?" for _ in from_status)
    with connect() as conn:
        conn.execute(f"UPDATE ai_proposals SET status = ? WHERE batch_id = ? AND status IN ({marks})",
                     (to_status, batch_id, *from_status))


def fail_unfinished_ai_proposals():
    """서버가 AI 응답을 기다리다 꺼졌으면 그 요청은 오류로 남긴다 (서버 시작 시)"""
    with connect() as conn:
        conn.execute("UPDATE ai_proposals SET status = '오류', error = '서버가 다시 시작되어 응답을 받지 못했습니다' "
                     "WHERE status = '요청 중'")


def latest_ai_proposal(batch_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM ai_proposals WHERE batch_id = ? ORDER BY id DESC LIMIT 1",
                           (batch_id,)).fetchone()
    return dict(row) if row else None


def list_ai_proposals(limit: int = 50, batch_id: str | None = None) -> list[dict]:
    with connect() as conn:
        if batch_id:
            rows = conn.execute("SELECT * FROM ai_proposals WHERE batch_id = ? ORDER BY id DESC LIMIT ?",
                                (batch_id, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM ai_proposals ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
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
