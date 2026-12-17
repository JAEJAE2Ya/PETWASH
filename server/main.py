"""FastAPI 서버: MQTT 수신 → InfluxDB 저장 → WebSocket으로 브라우저에 실시간 전달

실행 (PET 폴더에서):  .venv\\Scripts\\python -m uvicorn server.main:app --port 8000
"""
import asyncio
import csv
import io
import json
import logging
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Literal

from fastapi import FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from . import ai, config, db
from .influx import InfluxStore
from .mqtt_bridge import MqttBridge
from .recommend import DecayTracker, recommend
from .tank_sensor import validate_tank_reading

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("server")


class WsManager:
    """접속한 브라우저(WebSocket) 목록을 관리하고 메시지를 한꺼번에 보낸다"""

    def __init__(self):
        self.clients: set[WebSocket] = set()

    async def broadcast(self, msg: dict):
        for ws in list(self.clients):
            try:
                await ws.send_json(msg)
            except Exception:
                self.clients.discard(ws)


# ---- 서버 전역 상태 (학생 프로젝트이므로 단순하게 메모리에 보관) ----
state = {
    "sensor": None,         # 마지막 센서 값
    "tank_readings": {},    # 출처와 수조별 최신 센서 값
    "device_status": None,  # 마지막 장치 상태(하트비트)
    "device_online": False,
    "last_setpoint": None,  # 마지막으로 보낸 목표값 + 장치 적용 결과
    "batch": None,          # 진행 중인 배치 (한 번에 1개)
    "recommendation": None, # 현재 점검 항목 (규칙 기반)
    "ai": None,             # 진행 중 배치의 최근 AI 제안 (요청 중 / 제안 / 오류)
}
decay_tracker = DecayTracker()
batch_lock = threading.Lock()  # 카메라 집계(MQTT 스레드)와 웹 요청이 동시에 배치를 바꾸지 않도록
ai_lock = threading.Lock()     # AI 제안 상태를 웹 요청·MQTT 스레드·AI 응답 스레드가 함께 바꾸므로
ai_alerts_seen: dict[str, set[str]] = {}  # 배치별로 이미 AI에게 알린 경고 종류 (같은 경고로 다시 부르지 않음)
AI_ALERT_KINDS = {"turbidity": "탁도 초과", "decay": "약품 소모 과다"}  # 세척 중에 뜨면 AI를 다시 부르는 경고
last_heartbeat = 0.0

# 장치 시간 시계: 시연용 가속(배속) 중에는 실제 시간보다 빨리 흐른다.
# 농도 감소 속도(%p/분)를 "장치 시간" 기준으로 계산해야 배속과 상관없이 같은 판단이 나온다.
device_clock = 0.0
last_sensor_real = None

ws_manager = WsManager()
influx = InfluxStore()
loop: asyncio.AbstractEventLoop | None = None


def push(msg: dict):
    """MQTT 스레드에서 호출: asyncio 루프로 넘겨서 브라우저에 전송"""
    if loop is not None:
        asyncio.run_coroutine_threadsafe(ws_manager.broadcast(msg), loop)


def on_mqtt_message(topic: str, payload: dict):
    global last_heartbeat, device_clock, last_sensor_real
    if topic == config.TOPIC_SENSOR:
        if not isinstance(payload, dict):
            log.warning("Malformed sensor payload")
            return
        if "tank_id" in payload or "source" in payload or "turbidity_raw" in payload:
            try:
                reading = validate_tank_reading(payload)
            except ValueError as exc:
                log.warning("Invalid tank reading: %s", exc)
                return
            if reading.get("turbidity_pct") is not None:  # 상대 탁도(%) → NTU (시뮬레이션과 같은 단위)
                reading["turbidity_ntu"] = round(reading["turbidity_pct"] * config.TURBIDITY_NTU_PER_PCT, 1)
            key = reading["source"] + ":" + reading["tank_id"]
            previous = state["tank_readings"].get(key)
            is_latest = previous is None or (
                datetime.fromisoformat(reading["ts"]) > datetime.fromisoformat(previous["ts"])
            )
            if is_latest:
                state["tank_readings"][key] = reading
            influx.write_tank_sensor(reading)
            if is_latest:
                message = {"type": "tank_sensor", "data": reading}
                if key == "real:A":
                    message["dosing"] = tank_a_concentration()
                push(message)
            return
        now = time.time()
        if last_sensor_real is not None:
            device_clock += (now - last_sensor_real) * payload.get("time_scale", 1)
        last_sensor_real = now
        state["sensor"] = payload
        influx.write_sensor(payload)
        push({"type": "sensor", "data": payload})
        track_decay(payload)
        update_recommendation()
    elif topic == config.TOPIC_CAMERA:
        if not record_bottle(payload):
            return  # 같은 병의 판정이 두 번 도착 (QoS 1 재전송) → 한 번만 집계
        influx.write_camera(payload)
        count_camera_result(payload)
    elif topic == config.TOPIC_STATUS:
        last_heartbeat = time.time()
        state["device_status"] = payload
        check_setpoint_result(payload)
        push({"type": "device_status", "data": payload})
        update_recommendation()  # 장치 적용 여부가 바뀌면 추천 화면도 바로 갱신
        # 설정한 세척 시간이 끝나면 배치를 종료해서 이력으로 넘긴다
        b = state["batch"]
        if b and payload.get("state") == "세척 완료" and payload.get("batch_id") == b["batch_id"]:
            try:
                end_batch(b["batch_id"])
            except HTTPException:
                pass  # 이미 다른 요청이 종료함


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def check_setpoint_result(status: dict):
    """장치 상태 회신을 보고 마지막 목표값이 적용됐는지/거부됐는지 기록"""
    sp = state["last_setpoint"]
    cmd = status.get("last_command")
    if not sp or sp["result"] != "전송됨" or not cmd or cmd.get("issued_at") != sp["issued_at"]:
        return
    sp["result"] = "적용됨" if cmd["accepted"] else "거부됨"
    sp["result_at"] = status.get("ts")
    sp["result_message"] = cmd.get("message", "")
    db.update_setpoint_result(sp["issued_at"], sp["result"], sp["result_at"], sp["result_message"])
    log.info("목표값 %s: %s", sp["result"], sp["result_message"])
    push({"type": "setpoint", "data": sp})


# ---------------- 배치 ----------------

def batch_view(b: dict | None) -> dict | None:
    """DB 배치 행에 화면에 필요한 값(총 개수, 오염 비율, 제안 근거)을 덧붙인다"""
    if b is None:
        return None
    b = dict(b)
    total = b["contaminated_n"] + b["clean_n"]
    b["total_n"] = total
    b["ratio_pct"] = round(b["contaminated_n"] / total * 100, 1) if total else None
    b["suggest_reason"] = None
    if total:
        thresholds = config.load_recipes()["grade_thresholds_pct"]
        b["suggested_grade"], b["suggest_reason"] = config.suggest_grade(b["ratio_pct"], thresholds)
    return b


def set_current_batch(b: dict | None):
    state["batch"] = batch_view(b)
    push({"type": "batch", "data": state["batch"]})
    if b is None:
        decay_tracker.reset()
    update_recommendation()


def _num(value, cast=float):
    """선택 항목 숫자 변환 (없거나 잘못된 값이면 None)"""
    try:
        return None if value is None else cast(value)
    except (TypeError, ValueError):
        return None


def record_bottle(msg: dict) -> bool:
    """실제 카메라 판정(bottle_id 있음)을 SQLite bottles 표에 기록한다.
    이미 받은 bottle_id면 False를 돌려준다. 시뮬레이터 판정(bottle_id 없음)은 기록 없이 True."""
    bottle_id = msg.get("bottle_id")
    if not bottle_id:
        return True
    return db.insert_bottle({
        "bottle_id": str(bottle_id),
        "ts": msg.get("ts") or now_iso(),
        "batch_id": msg.get("batch_id"),
        "label": "contaminated" if msg.get("label") == "contaminated" else "clean",
        "confidence": float(msg["confidence"]),
        "clean_score": _num(msg.get("clean_score")),
        "contaminated_score": _num(msg.get("contaminated_score")),
        "frames": _num(msg.get("frames"), int),
        "flips": _num(msg.get("flips"), int),
        "minority_pct": _num(msg.get("minority_pct")),
        "confused": msg.get("confused") or None,
        "model": msg.get("model"),
    })


def count_camera_result(msg: dict):
    """카메라 판정 1건을 진행 중 배치에 집계하고 제안 등급을 다시 계산"""
    with batch_lock:
        b = state["batch"]
        if b is None or msg.get("batch_id") != b["batch_id"]:
            return  # 진행 중 배치가 아니면 집계하지 않음 (InfluxDB에는 저장됨)
        # 배치의 판정 방식에 맞는 판정만 센다: 실제 카메라 판정에는 bottle_id가 있고, 시뮬레이터 판정에는 없다
        from_real_camera = bool(msg.get("bottle_id"))
        if from_real_camera != (b.get("camera_source") == "real"):
            return
        key = "contaminated_n" if msg.get("label") == "contaminated" else "clean_n"
        b[key] += 1
        b = batch_view(b)
        db.update_batch(b["batch_id"], contaminated_n=b["contaminated_n"], clean_n=b["clean_n"],
                        suggested_grade=b["suggested_grade"])
        state["batch"] = b
    push({"type": "batch", "data": b})


# ---------------- 추천 ----------------

def track_decay(sensor: dict):
    """장치가 현재 배치를 세척 중일 때만 농도 감소 속도 계산용 데이터를 모은다"""
    b, st = state["batch"], state["device_status"]
    if b and st and st.get("state") == "세척 중" and st.get("batch_id") == b["batch_id"]:
        decay_tracker.add(b["batch_id"], device_clock, sensor["concentration_pct"], sensor["pump_on"])


def compute_recommendation() -> dict:
    """점검 항목: 장치가 이 배치에 적용 중인 목표값과 센서 값을 비교한다 (목표값은 AI 제안을 승인해서 정함)"""
    b = state["batch"]
    if b is None:
        return {"available": False, "message": "진행 중인 배치가 없습니다."}
    if b["final_grade"] is None:
        hint = f" (시스템 제안 등급: {b['suggested_grade']})" if b["suggested_grade"] is not None else ""
        return {"available": False, "message": "배치 관리 화면에서 등급을 확정하면 세척 조건을 추천합니다." + hint}
    st = state["device_status"] or {}
    if st.get("state") == "세척 완료" and st.get("batch_id") == b["batch_id"]:
        return {"available": False, "message": "설정한 세척 시간이 끝났습니다. 배치 관리에서 배치를 종료하세요."}
    recipes = config.load_recipes()
    ap = st.get("applied") or {}
    target = None
    if state["device_online"] and st.get("state") == "세척 중" and ap.get("batch_id") == b["batch_id"]:
        target = {k: float(ap[k]) for k in ("target_concentration_pct", "target_temp_c", "wash_time_min")}
    rec = recommend(b["final_grade"], recipes, state["sensor"], decay_tracker.rate(), target)
    rec["batch_id"] = b["batch_id"]
    return rec


def update_recommendation():
    state["recommendation"] = compute_recommendation()
    push({"type": "recommendation", "data": state["recommendation"]})


def log_decision(decision: str, applied: dict | None, ai_state: dict | None = None):
    """작업자 결정을 SQLite에 기록. ai_state: 그때 화면에 있던 AI 제안 (없으면 None)"""
    b = state["batch"]
    p = (ai_state or {}).get("proposal") or {}
    db.insert_decision({
        "ts": now_iso(),
        "batch_id": b["batch_id"] if b else None,
        "grade": b["final_grade"] if b else None,
        "recommended": p.get("summary") or "-",
        "proposed_concentration_pct": p.get("target_concentration_pct"),
        "proposed_temp_c": p.get("target_temp_c"),
        "proposed_wash_time_min": p.get("wash_time_min"),
        "decision": decision,
        "applied_concentration_pct": applied and applied["target_concentration_pct"],
        "applied_temp_c": applied and applied["target_temp_c"],
        "applied_wash_time_min": applied and applied["wash_time_min"],
    })
    push({"type": "decision"})


# ---------------- AI 세척 조건 제안 ----------------
# 등급 확정 때, 세척 중 새 경고가 떴을 때, 작업자가 요청할 때 AI를 부른다.
# 응답은 10~30초 걸리므로 별도 스레드에서 기다리고, 오면 WebSocket으로 화면에 보낸다.

def push_ai():
    # 복사본을 보낸다 (전송은 나중에 다른 스레드에서 일어나므로)
    push({"type": "ai", "data": dict(state["ai"]) if state["ai"] else None})


def _round(v) -> float | None:
    return None if v is None else round(float(v), 3)


def build_ai_context(trigger: str, request_text: str) -> dict:
    """AI에게 보낼 자료: 지금 배치, 세척 중이면 적용 중인 값, 레시피·안전 한계, 검사 결과가 있는 지난 배치"""
    b = state["batch"]
    st = state["device_status"] or {}
    rec = state["recommendation"] or {}
    recipes = config.load_recipes()
    target = rec.get("target")
    remain = st.get("remaining_s") if target else None
    past = []
    for r in db.inspected_history():
        total = r["contaminated_n"] + r["clean_n"]
        past.append({
            "batch_id": r["batch_id"], "note": r["note"] or None, "ended_at": r["ended_at"],
            "contamination_ratio_pct": round(r["contaminated_n"] / total * 100, 1) if total else None,
            "final_grade": r["final_grade"],
            "applied": {"concentration_pct": r["applied_concentration_pct"], "temp_c": r["applied_temp_c"],
                        "wash_time_min": r["applied_wash_time_min"]},
            "avg_concentration_pct": _round(r["avg_concentration_pct"]), "avg_temp_c": _round(r["avg_temp_c"]),
            "avg_turbidity_ntu": _round(r["avg_turbidity_ntu"]), "max_turbidity_ntu": _round(r["max_turbidity_ntu"]),
            "defect_flake_pct": r["defect_flake_pct"], "quality": quality_of(r["defect_flake_pct"]),
        })
    return {
        "trigger": trigger,
        "operator_request": request_text or None,
        "batch": {
            "batch_id": b["batch_id"], "note": b["note"] or None,
            "camera_contaminated_n": b["contaminated_n"], "camera_clean_n": b["clean_n"],
            "contamination_ratio_pct": b["ratio_pct"],
            "suggested_grade": b["suggested_grade"], "final_grade": b["final_grade"],
        },
        "wash": {
            "applied": target,
            "elapsed_min": round(target["wash_time_min"] - remain / 60, 1) if target and remain is not None else None,
        },
        "recipes": {g: {k: r[k] for k in ("name", "concentration_pct", "temp_c", "wash_time_min")}
                    for g, r in recipes["grades"].items()},
        "safety_limits": recipes["safety"],
        "past_batches": past,
    }


def current_alert_kinds() -> set[str]:
    rec = state["recommendation"] or {}
    return {i["kind"] for i in rec.get("items", []) if i["level"] == "alert" and i["kind"] in AI_ALERT_KINDS}


def request_ai(trigger: str, request_text: str = "") -> str | None:
    """AI 제안을 백그라운드에서 받기 시작한다. 시작하지 못하면 그 이유(문장)를 돌려준다"""
    with ai_lock:
        b = state["batch"]
        if b is None:
            return "진행 중인 배치가 없습니다"
        if b["final_grade"] is None:
            return "배치 관리에서 등급을 먼저 확정하세요"
        if state["ai"] and state["ai"]["status"] == "running":
            return "AI가 이미 제안을 만드는 중입니다"
        context = build_ai_context(trigger, request_text)
        # 지금 떠 있는 경고는 이번 자료에 들어가므로, 같은 경고로 다시 자동 호출하지 않는다
        ai_alerts_seen.setdefault(b["batch_id"], set()).update(current_alert_kinds())
        db.set_ai_status(b["batch_id"], ("제안됨", "한계 밖"), "대체됨")
        requested_at = now_iso()
        pid = db.insert_ai_proposal({
            "requested_at": requested_at, "batch_id": b["batch_id"], "trigger": trigger,
            "request_text": request_text or None, "status": "요청 중",
            "context_json": json.dumps(context, ensure_ascii=False),
        })
        state["ai"] = {
            "proposal_id": pid, "batch_id": b["batch_id"], "status": "running", "trigger": trigger,
            "request_text": request_text or None, "requested_at": requested_at,
            "proposal": None, "limit_errors": [], "error": None, "decision": None, "model": None, "latency_s": None,
        }
        push_ai()
    log.info("AI 제안 요청 (%s): %s", trigger, b["batch_id"])
    threading.Thread(target=_run_ai, args=(pid, context), daemon=True).start()
    return None


def _run_ai(pid: int, context: dict):
    try:
        finish_ai(pid, out=ai.propose(context))
    except ai.AiError as e:
        finish_ai(pid, error=str(e))
    except Exception as e:  # 예상하지 못한 오류도 화면에 보이게 한다 (요청 중 상태로 멈추지 않도록)
        log.exception("AI 제안 실패")
        finish_ai(pid, error=f"AI 제안 중 오류: {e}")


def finish_ai(pid: int, out: dict | None = None, error: str | None = None):
    """AI 응답(또는 오류)을 기록하고, 아직 화면의 제안이면 화면에 보낸다"""
    with ai_lock:
        a = state["ai"]
        current = a is not None and a["proposal_id"] == pid  # 기다리는 동안 배치가 끝났으면 False
        if error:
            db.update_ai_proposal(pid, status="오류", error=error)
            log.warning("AI 제안 실패: %s", error)
            if current:
                a.update(status="error", error=error)
        else:
            p = out["proposal"]
            # 화면·장치 단위로 맞춘다 (농도 0.1%, 온도·시간 1 단위)
            p["target_concentration_pct"] = round(p["target_concentration_pct"], 1)
            p["target_temp_c"] = float(round(p["target_temp_c"]))
            p["wash_time_min"] = float(round(p["wash_time_min"]))
            limit_errors = config.check_setpoint(p["target_concentration_pct"], p["target_temp_c"],
                                                 p["wash_time_min"], config.load_recipes()["safety"])
            status = "한계 밖" if limit_errors else "제안됨" if current else "미사용"
            db.update_ai_proposal(
                pid, status=status, model=out["model"], summary=p["summary"],
                target_concentration_pct=p["target_concentration_pct"], target_temp_c=p["target_temp_c"],
                wash_time_min=p["wash_time_min"], response_json=json.dumps(p, ensure_ascii=False),
                latency_s=out["latency_s"], input_tokens=out["input_tokens"], output_tokens=out["output_tokens"],
                error="; ".join(limit_errors) or None)
            log.info("AI 제안 도착 (%.1f초, %s): %s", out["latency_s"], status, p["summary"])
            if current:
                a.update(status="ready", proposal=p, limit_errors=limit_errors, model=out["model"],
                         latency_s=out["latency_s"])
        if current:
            push_ai()


def check_ai_alerts(rec: dict):
    """세척 중에 새 경고(탁도 초과, 약품 소모 과다)가 뜨면 AI를 다시 부른다 (배치당 경고 종류별 한 번)"""
    if not rec.get("available") or rec.get("target") is None:
        return  # 세척 전에 뜬 경고는 등급 확정 때 AI에게 보낸 자료에 이미 들어 있다
    seen = ai_alerts_seen.get(rec["batch_id"], set())
    for i in rec["items"]:
        if i["level"] == "alert" and i["kind"] in AI_ALERT_KINDS and i["kind"] not in seen:
            # AI가 다른 제안을 만드는 중이면 시작하지 못하고, 다음 센서 값 때 다시 시도한다
            request_ai(f"경고: {AI_ALERT_KINDS[i['kind']]}")
            return


def restore_ai_state():
    """서버를 다시 켰을 때 진행 중 배치의 최근 AI 제안을 화면에 다시 띄운다"""
    db.fail_unfinished_ai_proposals()
    b = state["batch"]
    r = db.latest_ai_proposal(b["batch_id"]) if b else None
    # 작업자가 특이사항을 보내서 받은 추천만 다시 띄운다
    if r is None or r["status"] in ("대체됨", "미사용") or r["trigger"] != "작업자 요청":
        return
    p = json.loads(r["response_json"]) if r["response_json"] else None
    if r["status"] != "오류" and p is None:
        return
    state["ai"] = {
        "proposal_id": r["id"], "batch_id": r["batch_id"], "status": "error" if r["status"] == "오류" else "ready",
        "trigger": r["trigger"], "request_text": r["request_text"], "requested_at": r["requested_at"],
        "proposal": p, "error": r["error"] if r["status"] == "오류" else None,
        "limit_errors": config.check_setpoint(p["target_concentration_pct"], p["target_temp_c"], p["wash_time_min"],
                                              config.load_recipes()["safety"]) if p else [],
        "decision": r["status"] if r["status"] in ("승인", "수정 후 전송") else None,
        "model": r["model"], "latency_s": r["latency_s"],
    }


async def watch_heartbeat():
    """하트비트가 15초 이상 없으면 장치 연결 끊김으로 표시 + MQTT/InfluxDB 상태 변화 알림"""
    last_health = None
    while True:
        online = (time.time() - last_heartbeat) < config.HEARTBEAT_TIMEOUT_S
        if online != state["device_online"]:
            state["device_online"] = online
            log.info("장치 연결 상태: %s", "연결됨" if online else "끊김")
            await ws_manager.broadcast({"type": "device_online", "online": online})
        health = (mqtt_bridge.connected, influx.last_error)
        if health != last_health:
            last_health = health
            await ws_manager.broadcast({"type": "health", "mqtt_connected": health[0], "influx_error": health[1]})
        await asyncio.sleep(1)


mqtt_bridge = MqttBridge(on_mqtt_message)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global loop
    loop = asyncio.get_running_loop()
    db.init_db()
    recent = db.recent_setpoints(1)
    state["last_setpoint"] = recent[0] if recent else None
    state["batch"] = batch_view(db.running_batch())  # 서버 재시작 시 진행 중 배치 복원
    restore_ai_state()
    state["recommendation"] = compute_recommendation()
    mqtt_bridge.start()
    task = asyncio.create_task(watch_heartbeat())
    yield
    task.cancel()
    mqtt_bridge.stop()


app = FastAPI(title="PETWASH", lifespan=lifespan)


def snapshot() -> dict:
    return {
        **state,
        "tank_readings": state["tank_readings"].copy(),
        "dosing": tank_a_concentration(),
        "mqtt_connected": mqtt_bridge.connected,
        "influx_error": influx.last_error,
        "recipes": config.load_recipes(),
    }


@app.get("/api/state")
def get_state():
    return snapshot()


def tank_a_concentration():
    dosing = db.tank_a_dosing()
    if dosing is None:
        return None
    reading = state["tank_readings"].get("real:A")
    volume_ml = None
    if reading and reading["level_pct"] is not None:
        age = time.time() - datetime.fromisoformat(reading["ts"]).timestamp()
        if 0 <= age < config.HEARTBEAT_TIMEOUT_S:
            volume_ml = dosing["full_volume_ml"] * reading["level_pct"] / 100
    percentage = None
    if volume_ml and dosing["dosed_ml"] <= volume_ml:
        percentage = round(100 * dosing["dosed_ml"] / volume_ml, 2)
    return {**dosing, "volume_ml": volume_ml, "estimated_pct": percentage}


class TankADosingConfig(BaseModel):
    full_volume_ml: float = Field(gt=0, allow_inf_nan=False)
    dose_ml: float = Field(gt=0, allow_inf_nan=False)


@app.put("/api/tank-a/dosing")
def set_tank_a_dosing(body: TankADosingConfig):
    db.configure_tank_a_dosing(body.full_volume_ml, body.dose_ml)
    return tank_a_concentration()


@app.post("/api/tank-a/dosing/{action}")
def record_tank_a_dose(action: Literal["add", "reset"]):
    if not db.update_tank_a_dose(reset=action == "reset"):
        raise HTTPException(409, "먼저 최대 수위 부피와 1회 투입량을 저장하세요.")
    return tank_a_concentration()


@app.get("/api/sensor/history")
def sensor_history(minutes: int = 10):
    return influx.recent_sensor(minutes)


class SetpointIn(BaseModel):
    batch_id: str | None = None
    target_concentration_pct: float
    target_temp_c: float
    wash_time_min: float
    issued_by: Literal["operator", "auto"] = "operator"
    ai_proposal_id: int | None = None  # AI 제안을 수동 조절로 고쳐서 보낼 때 그 제안 번호 (장치로는 보내지 않음)


def send_setpoint(sp_in: SetpointIn) -> dict:
    """안전 한계를 검사한 뒤 MQTT로 목표값을 장치에 보낸다"""
    recipes = config.load_recipes()
    errors = config.check_setpoint(
        sp_in.target_concentration_pct, sp_in.target_temp_c, sp_in.wash_time_min, recipes["safety"]
    )
    if errors:
        raise HTTPException(status_code=400, detail=errors)
    if not mqtt_bridge.connected:
        raise HTTPException(status_code=503, detail=["MQTT 브로커에 연결되지 않아 보낼 수 없습니다"])

    sp = sp_in.model_dump(exclude={"ai_proposal_id"})
    # 배치를 지정하지 않으면 진행 중 배치로 보낸다 (없으면 "수동")
    sp["batch_id"] = sp["batch_id"] or (state["batch"]["batch_id"] if state["batch"] else "수동")
    sp["issued_at"] = now_iso()  # 장치가 회신할 때 이 값으로 어떤 명령인지 구분
    mqtt_bridge.publish(config.TOPIC_SETPOINT, sp)
    db.insert_setpoint(sp)
    state["last_setpoint"] = {**sp, "result": "전송됨", "result_at": None, "result_message": ""}
    push({"type": "setpoint", "data": state["last_setpoint"]})
    return state["last_setpoint"]


@app.post("/api/setpoint")
def post_setpoint(sp: SetpointIn):
    """작업자가 슬라이더로 값을 직접 정해서 보냄.
    AI 제안을 고쳐서 보낸 것이면 'AI 제안 수정 후 전송', 아니면 '수동 수정'으로 기록 (등급 확정된 배치일 때)"""
    result = send_setpoint(sp)
    if state["recommendation"] and state["recommendation"].get("available"):
        with ai_lock:
            a = state["ai"]
            from_ai = (a is not None and sp.ai_proposal_id is not None and a["proposal_id"] == sp.ai_proposal_id
                       and a["status"] == "ready" and not a["decision"])
            if from_ai:
                a["decision"] = "수정 후 전송"
                db.update_ai_proposal(a["proposal_id"], status="수정 후 전송", decided_at=now_iso())
                push_ai()
            log_decision("AI 추천 수정 후 전송" if from_ai else "수동 수정", result, a)
    return result


@app.get("/api/recommendation")
def get_recommendation():
    """점검 항목 (규칙 기반)"""
    return compute_recommendation()


class AiRequestIn(BaseModel):
    request: str = Field(default="", max_length=500)  # 작업자 요청 문장 (없어도 됨)


class AiApproveIn(BaseModel):
    proposal_id: int


@app.post("/api/recipe/approve")
def recipe_approve():
    """확정 등급의 레시피(추천 조건)를 그대로 장치로 보낸다"""
    b = state["batch"]
    if b is None:
        raise HTTPException(status_code=409, detail=["진행 중인 배치가 없습니다"])
    if b["final_grade"] is None:
        raise HTTPException(status_code=409, detail=["배치 관리에서 등급을 먼저 확정하세요"])
    r = config.load_recipes()["grades"][b["final_grade"]]
    result = send_setpoint(SetpointIn(
        batch_id=b["batch_id"], issued_by="operator", target_concentration_pct=r["concentration_pct"],
        target_temp_c=r["temp_c"], wash_time_min=r["wash_time_min"]))
    db.insert_decision({
        "ts": now_iso(), "batch_id": b["batch_id"], "grade": b["final_grade"],
        "recommended": f"등급 {b['final_grade']} 레시피",
        "proposed_concentration_pct": r["concentration_pct"], "proposed_temp_c": r["temp_c"],
        "proposed_wash_time_min": r["wash_time_min"], "decision": "등급 조건 적용",
        "applied_concentration_pct": result["target_concentration_pct"],
        "applied_temp_c": result["target_temp_c"], "applied_wash_time_min": result["wash_time_min"],
    })
    push({"type": "decision"})
    return result


@app.post("/api/ai/propose")
def ai_propose(body: AiRequestIn):
    """작업자가 요청 메모를 적어 AI에게 조건 조정을 묻는다. 응답은 WebSocket 'ai' 메시지로 온다"""
    if not body.request.strip():
        raise HTTPException(status_code=400, detail=["요청 내용을 적어 주세요"])
    reason = request_ai("작업자 요청", body.request.strip())
    if reason:
        raise HTTPException(status_code=409, detail=[reason])
    return {"ok": True}


@app.post("/api/ai/approve")
def ai_approve(body: AiApproveIn):
    """AI 제안을 승인해서 장치로 보낸다 (안전 한계는 send_setpoint에서 한 번 더 검사)"""
    with ai_lock:
        a = state["ai"]
        if a is None or a["proposal_id"] != body.proposal_id or a["status"] != "ready":
            raise HTTPException(status_code=409, detail=["지금 승인할 수 있는 제안이 아닙니다. 화면을 새로 고쳐 보세요"])
        if a["decision"]:
            raise HTTPException(status_code=409, detail=[f"이미 처리한 제안입니다 ({a['decision']})"])
        if a["limit_errors"]:
            raise HTTPException(status_code=400, detail=a["limit_errors"])
        b = state["batch"]
        if b is None or b["batch_id"] != a["batch_id"]:
            raise HTTPException(status_code=409, detail=["진행 중인 배치의 제안이 아닙니다"])
        p = a["proposal"]
        result = send_setpoint(SetpointIn(
            batch_id=a["batch_id"], issued_by="operator", target_concentration_pct=p["target_concentration_pct"],
            target_temp_c=p["target_temp_c"], wash_time_min=p["wash_time_min"]))
        a["decision"] = "승인"
        db.update_ai_proposal(a["proposal_id"], status="승인", decided_at=now_iso())
        log_decision("AI 추천 적용", result, a)
        push_ai()
    return result


@app.get("/api/ai/proposals")
def get_ai_proposals(limit: int = 50, batch_id: str | None = None, include_context: bool = False):
    """AI 제안 기록 (최근 순). include_context=true 이면 AI에게 보낸 자료도 함께"""
    rows = db.list_ai_proposals(max(1, min(limit, 1000)), batch_id)
    for r in rows:
        r["response"] = json.loads(r.pop("response_json") or "null")
        context = r.pop("context_json")
        if include_context:
            r["context"] = json.loads(context or "null")
    return rows


class SpeedIn(BaseModel):
    speed: Literal[1, 10]


@app.post("/api/device/speed")
def set_speed(body: SpeedIn):
    """(테스트) 시연용 가속: 시뮬레이터 안의 시간을 10배 빠르게 / 실제 시간으로"""
    require_mqtt()
    mqtt_bridge.publish(config.TOPIC_SIM, {"speed": body.speed, "ts": now_iso()})
    log.info("시연용 배속 요청: x%d", body.speed)
    return {"ok": True, "speed": body.speed}


@app.post("/api/device/replace_water")
def replace_water():
    """세척수 교체 지시 (시뮬레이터는 농도·탁도·온도를 새 물 상태로 되돌림)"""
    require_mqtt()
    mqtt_bridge.publish(config.TOPIC_BATCH, {
        "batch_id": state["batch"]["batch_id"] if state["batch"] else None,
        "action": "replace_water", "ts": now_iso(),
    })
    decay_tracker.reset()  # 새 물이므로 감소 속도도 다시 계산
    log_decision("세척수 교체 지시", None, state["ai"])
    return {"ok": True}


@app.get("/api/decisions")
def get_decisions(limit: int = 10, batch_id: str | None = None):
    return db.recent_decisions(limit, batch_id)


@app.get("/api/setpoints")
def get_setpoints(limit: int = 10):
    return db.recent_setpoints(limit)


class BatchIn(BaseModel):
    note: str = ""


class GradeIn(BaseModel):
    grade: int


def require_mqtt():
    if not mqtt_bridge.connected:
        raise HTTPException(status_code=503, detail=["MQTT 브로커에 연결되지 않았습니다"])


def get_batch_or_404(batch_id: str) -> dict:
    b = db.get_batch(batch_id)
    if b is None:
        raise HTTPException(status_code=404, detail=["배치를 찾을 수 없습니다"])
    return b


@app.get("/api/batches")
def get_batches(limit: int = 30):
    return [batch_view(b) for b in db.list_batches(limit)]


@app.post("/api/batches")
def create_batch(body: BatchIn):
    # 배치 번호: B + 오늘 날짜 + 일련번호 (예: B20261118-001)
    prefix = "B" + datetime.now().strftime("%Y%m%d") + "-"
    batch_id = f"{prefix}{db.count_batches_with_prefix(prefix) + 1:03d}"
    b = db.create_batch(batch_id, now_iso(), body.note)
    push({"type": "batch", "data": state["batch"]})  # 목록 갱신 알림
    return batch_view(b)


class BatchStartIn(BaseModel):
    camera: Literal["sim", "real"] = "sim"  # sim: 시뮬레이터 랜덤 판정 / real: 실제 카메라 판정


@app.post("/api/batches/{batch_id}/start")
def start_batch(batch_id: str, body: BatchStartIn | None = None):
    camera = body.camera if body else "sim"
    require_mqtt()
    with batch_lock:
        b = get_batch_or_404(batch_id)
        if b["status"] != "생성됨":
            raise HTTPException(status_code=409, detail=[f"'{b['status']}' 상태의 배치는 시작할 수 없습니다"])
        if state["batch"] is not None:
            raise HTTPException(status_code=409, detail=[f"진행 중인 배치({state['batch']['batch_id']})를 먼저 종료하세요"])
        db.update_batch(batch_id, status="진행 중", started_at=now_iso(), camera_source=camera)
        set_current_batch(db.get_batch(batch_id))
    # 장치에 배치 시작 알림 → 시뮬레이션 배치면 시뮬레이터가 랜덤 판정을 보낸다
    mqtt_bridge.publish(config.TOPIC_BATCH, {"batch_id": batch_id, "action": "start", "camera": camera,
                                             "ts": now_iso()})
    log.info("배치 시작: %s (%s)", batch_id, "실제 카메라" if camera == "real" else "시뮬레이션")
    return state["batch"]


@app.post("/api/batches/{batch_id}/grade")
def set_grade(batch_id: str, body: GradeIn):
    if body.grade not in config.load_recipes()["grades"]:
        raise HTTPException(status_code=400, detail=["등급은 0~3 중 하나여야 합니다"])
    with batch_lock:
        b = get_batch_or_404(batch_id)
        if b["status"] != "진행 중":
            raise HTTPException(status_code=409, detail=["진행 중인 배치만 등급을 입력할 수 있습니다"])
        db.update_batch(batch_id, final_grade=body.grade, graded_at=now_iso())
        set_current_batch(db.get_batch(batch_id))
    log.info("배치 %s 등급 확정: %d", batch_id, body.grade)
    return state["batch"]


@app.post("/api/batches/{batch_id}/end")
def end_batch(batch_id: str):
    with batch_lock:
        b = get_batch_or_404(batch_id)
        if b["status"] != "진행 중":
            raise HTTPException(status_code=409, detail=["진행 중인 배치만 종료할 수 있습니다"])
        db.update_batch(batch_id, status="종료", ended_at=now_iso())
        set_current_batch(None)
        with ai_lock:  # 결정하지 않은 AI 제안은 쓰이지 않은 것으로 남긴다
            db.set_ai_status(batch_id, ("제안됨", "한계 밖"), "미사용")
            state["ai"] = None
            ai_alerts_seen.pop(batch_id, None)
            push_ai()
    # 장치에 배치 종료 알림 → 펌프·히터 정지 (MQTT가 끊겨 있으면 알림만 생략)
    if mqtt_bridge.connected:
        mqtt_bridge.publish(config.TOPIC_BATCH, {"batch_id": batch_id, "action": "stop", "ts": now_iso()})
    log.info("배치 종료: %s", batch_id)
    summarize_batch(batch_id)
    return batch_view(db.get_batch(batch_id))


def summarize_batch(batch_id: str) -> dict:
    """배치 요약을 계산해서 SQLite에 저장 (세척 구간 = 첫 목표값 적용 ~ 배치 종료)"""
    b = db.get_batch(batch_id)
    applied = db.applied_setpoints(batch_id)
    start = applied[0]["issued_at"] if applied else b["started_at"]
    end = b["ended_at"]
    summary = {"batch_id": batch_id, "wash_start": start, "wash_end": end, "setpoint_count": len(applied)}
    if applied:
        last = applied[-1]
        summary.update(applied_concentration_pct=last["target_concentration_pct"],
                       applied_temp_c=last["target_temp_c"],
                       applied_wash_time_min=last["wash_time_min"])
    stats = influx.summarize(start, end, config.SENSOR_INTERVAL_S) if start and end else None
    if stats:
        summary.update(stats)
    else:
        log.warning("배치 %s: 요약할 센서 데이터가 없습니다", batch_id)
    db.save_summary(summary)
    push({"type": "history"})
    return summary


@app.post("/api/batches/{batch_id}/summary")
def recompute_summary(batch_id: str):
    """종료된 배치의 요약을 다시 계산 (InfluxDB에 데이터가 남아 있을 때만 가능)"""
    b = get_batch_or_404(batch_id)
    if b["status"] != "종료":
        raise HTTPException(status_code=409, detail=["종료된 배치만 요약할 수 있습니다"])
    return summarize_batch(batch_id)


# ---------------- 이력·CSV ----------------

# 샘플링 검사 결과 열: 내보낸 CSV에 채워서 다시 올리면, 배치 열로 행을 찾아 이 두 열만 DB에 반영한다
BATCH_COL, INSPECTED_COL, DEFECT_COL = "배치", "검사 여부", "불량 플레이크 비율(%)"

HISTORY_COLUMNS = [  # (키, CSV 머리글)
    ("batch_id", BATCH_COL), ("note", "메모"), ("started_at", "시작"), ("ended_at", "종료"),
    ("contaminated_n", "오염 판정 수"), ("clean_n", "비오염 판정 수"), ("ratio_pct", "오염 비율(%)"),
    ("suggested_grade", "제안 등급"), ("final_grade", "확정 등급"),
    ("applied_concentration_pct", "적용 농도(%)"), ("applied_temp_c", "적용 온도(°C)"),
    ("applied_wash_time_min", "적용 세척 시간(분)"), ("setpoint_count", "목표값 적용 횟수"),
    ("avg_concentration_pct", "평균 농도(%)"), ("avg_temp_c", "평균 온도(°C)"),
    ("avg_turbidity_ntu", "평균 탁도(NTU)"), ("max_turbidity_ntu", "최대 탁도(NTU)"),
    ("pump_on_s", "약품 투입 시간(초)"), ("heater_on_s", "가열장치 가동 시간(초)"), ("samples", "센서 측정 수"),
    ("inspected_label", INSPECTED_COL), ("defect_flake_pct", DEFECT_COL), ("quality", "품질"),
]

# 불량 플레이크 비율(%) → 품질 (이하이면 그 등급)
QUALITY_LEVELS = [(1.0, "아주 좋음"), (2.0, "좋음"), (4.0, "보통"), (7.0, "나쁨")]


def quality_of(defect_pct: float | None) -> str | None:
    if defect_pct is None:
        return None
    for limit, name in QUALITY_LEVELS:
        if defect_pct <= limit:
            return name
    return "아주 나쁨"


def history_rows() -> list[dict]:
    rows = []
    for r in db.history():
        total = r["contaminated_n"] + r["clean_n"]
        r["ratio_pct"] = round(r["contaminated_n"] / total * 100, 1) if total else None
        r["inspected_label"] = "예" if r["inspected"] else "아니오"
        r["quality"] = quality_of(r["defect_flake_pct"]) if r["inspected"] else None
        rows.append(r)
    return rows


@app.get("/api/history")
def get_history():
    return history_rows()


class InspectionIn(BaseModel):
    defect_flake_pct: float | None = Field(default=None, ge=0, le=100)  # None이면 검사 결과 삭제


@app.post("/api/batches/{batch_id}/inspection")
def set_inspection(batch_id: str, body: InspectionIn):
    """이력 화면에서 배치 하나의 검사 결과(불량 플레이크 비율)를 바로 입력한다"""
    b = get_batch_or_404(batch_id)
    if b["status"] != "종료":
        raise HTTPException(status_code=409, detail=["종료된 배치만 검사 결과를 입력할 수 있습니다"])
    pct = None if body.defect_flake_pct is None else round(body.defect_flake_pct, 1)
    db.set_inspections([{"batch_id": batch_id, "inspected": 0 if pct is None else 1, "defect_flake_pct": pct}],
                       now_iso())
    push({"type": "history"})
    return {"ok": True, "defect_flake_pct": pct, "quality": quality_of(pct)}


@app.get("/api/history.csv")
def get_history_csv():
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([title for _, title in HISTORY_COLUMNS])
    for r in history_rows():
        writer.writerow(["" if r.get(k) is None else r.get(k) for k, _ in HISTORY_COLUMNS])
    # utf-8-sig: 엑셀에서 열었을 때 한글이 깨지지 않도록 BOM을 붙인다
    filename = f"petwash_history_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
    return Response(buf.getvalue().encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


# 검사 여부 칸에 적을 수 있는 값 → inspected (None = 검사 결과 삭제)
INSPECTED_VALUES = {"예": 1, "o": 1, "y": 1, "아니오": 0, "아니요": 0, "x": 0, "n": 0, "": 0, "삭제": None}
MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_CSV_ERRORS = 20  # 화면에 보여 줄 오류 줄 수


def decode_csv(data: bytes) -> str:
    """엑셀은 'CSV UTF-8'로 저장하면 UTF-8, 그냥 'CSV'로 저장하면 한글 윈도우 인코딩(cp949)이다"""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp949")


def read_inspection_csv(text: str, batches: dict[str, dict]) -> tuple[list[dict], list[str]]:
    """검사 결과 CSV에서 배치·검사 여부·불량 비율 열만 읽어, DB에 반영할 내용과 오류 목록을 돌려준다.
    다른 열은 엑셀에서 고쳐도 읽지 않는다. 이미 DB와 같은 행은 반영할 내용에 넣지 않는다."""
    reader = csv.reader(io.StringIO(text))
    header = [h.strip() for h in next(reader, [])]
    missing = [c for c in (BATCH_COL, INSPECTED_COL, DEFECT_COL) if c not in header]
    if missing:
        return [], [f"CSV 첫 줄에 {', '.join(missing)} 열이 없습니다. 이력 화면에서 내보낸 CSV를 고쳐서 올리세요"]
    i_batch, i_insp, i_defect = (header.index(c) for c in (BATCH_COL, INSPECTED_COL, DEFECT_COL))

    changes, errors, seen = [], [], set()
    for row in reader:
        if not any(c.strip() for c in row):
            continue  # 빈 줄 (엑셀이 끝에 남기기도 함)
        cell = lambda i: row[i].strip() if i < len(row) else ""
        batch_id, insp_text, defect_text = cell(i_batch), cell(i_insp), cell(i_defect)
        where = f"{reader.line_num}번째 줄({batch_id or '배치 번호 없음'})"
        b = batches.get(batch_id)
        if b is None:
            errors.append(f"{where}: 없는 배치입니다")
            continue
        if batch_id in seen:
            errors.append(f"{where}: 같은 배치가 앞에도 있습니다")
            continue
        seen.add(batch_id)
        if b["status"] != "종료":
            errors.append(f"{where}: 종료된 배치만 검사 결과를 넣을 수 있습니다")
            continue
        if insp_text.lower() not in INSPECTED_VALUES:
            errors.append(f"{where}: {INSPECTED_COL}는 예 / 아니오 / 삭제 중 하나로 적으세요 ('{insp_text}')")
            continue
        inspected = INSPECTED_VALUES[insp_text.lower()]

        if inspected == 1:
            try:
                # 엑셀에서 백분율 서식을 쓰면 "3.50%"처럼 저장되므로 %는 떼고 읽는다
                defect = float(defect_text.removesuffix("%").strip())
            except ValueError:
                errors.append(f"{where}: {INSPECTED_COL}가 '예'이면 {DEFECT_COL}에 숫자를 적으세요 ('{defect_text}')")
                continue
            if not 0 <= defect <= 100:  # NaN도 여기서 걸린다
                errors.append(f"{where}: {DEFECT_COL}은 0~100 사이여야 합니다 ({defect_text})")
                continue
            change = {"batch_id": batch_id, "inspected": 1, "defect_flake_pct": defect}
        elif inspected == 0 and defect_text:
            errors.append(f"{where}: {DEFECT_COL}을 적었으면 {INSPECTED_COL}를 '예'로 적으세요")
            continue
        elif inspected == 0 and b["inspected"]:
            # 결과를 넣기 전에 내보낸 CSV를 다시 올리면 결과가 지워지므로 막는다
            errors.append(f"{where}: DB에는 검사 결과({b['defect_flake_pct']}%)가 있는데 CSV에는 '아니오'입니다. "
                          f"예전에 내보낸 CSV가 아닌지 확인하세요. 결과를 지우려면 {INSPECTED_COL}에 '삭제'를 적으세요")
            continue
        else:
            change = {"batch_id": batch_id, "inspected": 0, "defect_flake_pct": None}

        if (change["inspected"], change["defect_flake_pct"]) != (b["inspected"], b["defect_flake_pct"]):
            changes.append(change)
    return changes, errors


@app.post("/api/history/inspections")
def upload_inspections(file: UploadFile = File(...)):
    """이력 CSV에 채운 샘플링 검사 결과(검사 여부, 불량 플레이크 비율)를 DB에 반영한다.
    한 줄이라도 잘못되어 있으면 아무것도 반영하지 않는다."""
    data = file.file.read(MAX_CSV_BYTES + 1)
    if len(data) > MAX_CSV_BYTES:
        raise HTTPException(status_code=413, detail=["CSV 파일이 너무 큽니다"])
    if data.startswith(b"PK"):  # .xlsx는 zip 파일이다
        raise HTTPException(status_code=400, detail=["엑셀 파일(.xlsx)은 받지 않습니다. 엑셀에서 CSV로 저장해서 올리세요"])
    try:
        changes, errors = read_inspection_csv(decode_csv(data), db.batches_by_id())
    except (UnicodeDecodeError, csv.Error):
        raise HTTPException(status_code=400, detail=["CSV 파일을 읽을 수 없습니다. 엑셀에서 'CSV UTF-8' 또는 'CSV'로 저장해서 올리세요"])
    if errors:
        more = len(errors) - MAX_CSV_ERRORS
        raise HTTPException(status_code=400, detail=errors[:MAX_CSV_ERRORS] + ([f"그 밖에 {more}줄 더"] if more > 0 else []))
    updated = db.set_inspections(changes, now_iso())
    log.info("검사 결과 CSV 반영: %d개 배치", updated)
    if updated:
        push({"type": "history"})
    return {"ok": True, "updated": updated}


# ---------------- 카메라 병 판정·학습용 사진 ----------------

IMAGE_REASONS = Literal["주기", "신뢰도 낮음", "판정 바뀜", "신뢰도 낮음+판정 바뀜"]


class Detection(BaseModel):
    """사진 속 박스 1개 (카메라 프로그램의 모델 판정)"""
    bottle_id: str | None = None
    label: Literal["contaminated", "clean"]
    score: float
    clean_score: float | None = None
    contaminated_score: float | None = None
    box: list[float] = Field(min_length=4, max_length=4)  # x1, y1, x2, y2 (픽셀)


class ImageMeta(BaseModel):
    image_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")  # 파일 이름으로 쓰므로 영문·숫자·_·- 만
    ts: datetime
    batch_id: str | None = None
    reason: IMAGE_REASONS
    bottle_id: str | None = None
    width: int | None = None
    height: int | None = None
    model: str | None = None
    detections: list[Detection] = []


@app.post("/api/images")
def upload_image(file: UploadFile = File(...), meta: str = Form(...)):
    """카메라 프로그램이 학습용 사진을 올린다.
    사진은 data/images/날짜/<image_id>.jpg 로 저장하고, 찾는 데 필요한 정보는 SQLite images 표에 기록한다.
    같은 image_id를 다시 올리면 (재전송) 저장하지 않고 성공으로 응답한다."""
    try:
        m = ImageMeta.model_validate_json(meta)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=[f"{'.'.join(map(str, err['loc']))}: {err['msg']}"
                                                     for err in e.errors()])
    data = file.file.read(config.MAX_IMAGE_BYTES + 1)
    if len(data) > config.MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail=["사진이 너무 큽니다"])
    if not data.startswith(b"\xff\xd8"):
        raise HTTPException(status_code=400, detail=["JPEG 사진만 받습니다"])
    if db.get_image(m.image_id):
        return {"ok": True, "image_id": m.image_id, "duplicate": True}

    ts = m.ts if m.ts.tzinfo else m.ts.replace(tzinfo=timezone.utc)
    rel = f"images/{ts.astimezone():%Y%m%d}/{m.image_id}.jpg"
    path = config.DATA_DIR / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.replace(path)  # 다 쓴 뒤에 이름을 바꿔서, 쓰다 만 파일이 남지 않게
    db.insert_image({
        "image_id": m.image_id, "ts": ts.isoformat(), "batch_id": m.batch_id, "reason": m.reason,
        "bottle_id": m.bottle_id, "path": rel, "width": m.width, "height": m.height, "model": m.model,
        "detections": json.dumps([d.model_dump() for d in m.detections], ensure_ascii=False),
        "received_at": now_iso(),
    })
    return {"ok": True, "image_id": m.image_id, "path": rel}


@app.get("/api/images")
def get_images(limit: int = 50, batch_id: str | None = None, reason: str | None = None):
    """학습용 사진 정보 (최근 순). reason으로 저장 이유별로 골라 볼 수 있다"""
    rows = db.list_images(max(1, min(limit, 1000)), batch_id, reason)
    for r in rows:
        r["detections"] = json.loads(r["detections"] or "[]")
    return rows


@app.get("/api/images/{image_id}/file")
def get_image_file(image_id: str):
    r = db.get_image(image_id)
    if r is None or not (config.DATA_DIR / r["path"]).exists():
        raise HTTPException(status_code=404, detail=["사진을 찾을 수 없습니다"])
    return FileResponse(config.DATA_DIR / r["path"], media_type="image/jpeg")


@app.get("/api/bottles")
def get_bottles(limit: int = 50, batch_id: str | None = None):
    """실제 카메라의 병 판정 기록 (최근 순)"""
    return db.list_bottles(max(1, min(limit, 1000)), batch_id)


# ---------------- 설정 (레시피·임계값) ----------------

class GradeRecipe(BaseModel):
    name: str = Field(min_length=1)
    concentration_pct: float
    temp_c: float
    wash_time_min: float
    expected_decay_pct_per_min: float = Field(gt=0)


class SettingsIn(BaseModel):
    grades: dict[int, GradeRecipe]
    grade_thresholds_pct: list[float]
    tolerance: dict[str, float]
    turbidity_limit_ntu: float = Field(gt=0)
    decay_alert_factor: float = Field(gt=1)


@app.get("/api/settings")
def get_settings():
    return config.load_recipes()


@app.put("/api/settings")
def put_settings(body: SettingsIn):
    current = config.load_recipes()
    errors = []
    if sorted(body.grades) != [0, 1, 2, 3]:
        errors.append("등급 0~3의 레시피가 모두 있어야 합니다")
    for g, r in body.grades.items():
        # 레시피도 안전 한계 안이어야 한다 (안전 한계 자체는 장치와 맞춰야 하므로 화면에서 바꾸지 않음)
        errors += [f"등급 {g}: {e}" for e in
                   config.check_setpoint(r.concentration_pct, r.temp_c, r.wash_time_min, current["safety"])]
    t = body.grade_thresholds_pct
    if len(t) != 3 or not (0 < t[0] < t[1] < t[2] < 100):
        errors.append("등급 기준은 0 < 기준1 < 기준2 < 기준3 < 100 이어야 합니다")
    if set(body.tolerance) != {"concentration_pct", "temp_c"} or min(body.tolerance.values()) <= 0:
        errors.append("허용오차(농도·온도)는 0보다 커야 합니다")
    if errors:
        raise HTTPException(status_code=400, detail=errors)

    data = body.model_dump()
    data["grades"] = {g: data["grades"][g] for g in sorted(data["grades"])}
    data["safety"] = current["safety"]
    config.save_recipes(data)
    log.info("설정 저장됨")
    # 등급 제안·추천을 새 설정으로 다시 계산하고 브라우저에 알린다
    with batch_lock:
        if state["batch"]:
            set_current_batch(db.get_batch(state["batch"]["batch_id"]))
    update_recommendation()
    push({"type": "recipes", "data": config.load_recipes()})
    return config.load_recipes()


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    ws_manager.clients.add(ws)
    await ws.send_json({"type": "snapshot", "data": snapshot()})
    try:
        while True:
            await ws.receive_text()  # 브라우저 → 서버 메시지는 쓰지 않음 (연결 유지용)
    except WebSocketDisconnect:
        ws_manager.clients.discard(ws)


# 정적 웹 파일은 API 경로 뒤에 마운트해야 /api, /ws가 가려지지 않는다
app.mount("/", StaticFiles(directory=config.WEB_DIR, html=True), name="web")
