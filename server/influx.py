"""InfluxDB 3 Core 저장·조회 (시계열: 센서 값, 카메라 판정)"""
import logging
import os
from datetime import datetime, timezone

from influxdb_client_3 import InfluxDBClient3, Point

log = logging.getLogger("influx")

SENSOR_FIELDS = ("concentration_pct", "temp_c", "turbidity_ntu", "level_pct")


class InfluxStore:
    def __init__(self):
        host = os.getenv("INFLUX_HOST", "http://localhost:8181")
        token = os.getenv("INFLUX_TOKEN")
        self.database = os.getenv("INFLUX_DB", "petwash")
        self.client = None
        self.last_error = None
        if not token or token.startswith("여기에"):
            self.last_error = ".env에 INFLUX_TOKEN이 없습니다"
            log.warning(self.last_error + " → InfluxDB 저장을 건너뜁니다")
            return
        # write_no_sync=True: InfluxDB 3가 디스크(WAL)에 기록할 때까지(약 1초) 기다리지 않고 바로 응답받는다.
        # 기다리면 MQTT 메시지 처리가 1초에 1건으로 밀린다. no_sync는 v3 쓰기 API에서만 되므로 v2 API를 끈다.
        self.client = InfluxDBClient3(host=host, token=token, database=self.database,
                                      write_no_sync=True, write_use_v2_api=False)

    def _write(self, point: Point):
        if self.client is None:
            return
        try:
            self.client.write(record=point)
            self.last_error = None
        except Exception as e:  # DB가 꺼져 있어도 서버는 계속 동작
            if self.last_error != str(e):
                log.error("InfluxDB 쓰기 실패: %s", e)
            self.last_error = str(e)

    def write_sensor(self, d: dict):
        p = Point("wash_sensor").time(datetime.fromisoformat(d["ts"]))
        for f in SENSOR_FIELDS:
            p = p.field(f, float(d[f]))
        p = p.field("pump_on", bool(d["pump_on"])).field("heater_on", bool(d["heater_on"]))
        self._write(p)

    def write_tank_sensor(self, d: dict):
        fields = ("temp_c", "turbidity_raw", "turbidity_pct", "turbidity_ntu", "level_pct", "distance_cm")
        if all(d.get(f) is None for f in fields):
            return
        p = (
            Point("wash_tank_sensor")
            .tag("tank_id", d["tank_id"])
            .tag("source", d["source"])
            .time(datetime.fromisoformat(d["ts"]))
        )
        for f in fields:
            if d.get(f) is not None:
                p = p.field(f, int(d[f]) if f == "turbidity_raw" else float(d[f]))
        self._write(p)

    def write_camera(self, d: dict):
        p = Point("camera_result")
        if d.get("batch_id"):  # 진행 중 배치가 없을 때의 판정은 batch_id 태그 없이 저장
            p = p.tag("batch_id", str(d["batch_id"]))
        p = (
            p.field("label", d["label"])
            .field("contaminated", d["label"] == "contaminated")
            .field("confidence", float(d["confidence"]))
            .time(datetime.fromisoformat(d["ts"]))
        )
        if d.get("bottle_id"):  # 실제 카메라 판정: SQLite bottles 표·학습용 사진과 연결하는 번호
            p = p.field("bottle_id", str(d["bottle_id"]))
        self._write(p)

    def query(self, sql: str) -> list[dict]:
        """SQL 조회 결과를 dict 목록으로 돌려준다 (실패하면 빈 목록)"""
        if self.client is None:
            return []
        try:
            table = self.client.query(sql, language="sql")
            return table.to_pylist()
        except Exception as e:
            log.warning("InfluxDB 조회 실패: %s", e)
            return []

    def recent_sensor(self, minutes: int = 10) -> list[dict]:
        cols = ", ".join(("time",) + SENSOR_FIELDS + ("pump_on", "heater_on"))
        sql = (
            f"SELECT {cols} FROM wash_sensor "
            f"WHERE time >= now() - INTERVAL '{int(minutes)} minutes' ORDER BY time"
        )
        rows = self.query(sql)
        for r in rows:
            t = r.pop("time")
            if t.tzinfo is None:  # InfluxDB는 UTC 시간을 시간대 정보 없이 돌려준다
                t = t.replace(tzinfo=timezone.utc)
            r["ts"] = t.isoformat()
        return rows

    def summarize(self, start_iso: str, end_iso: str, interval_s: float) -> dict | None:
        """기간 동안의 센서 평균·최대값과 펌프·히터 가동 시간(측정 개수 × 측정 간격)을 계산"""
        sql = (
            "SELECT COUNT(*) AS samples, AVG(concentration_pct) AS avg_concentration_pct, "
            "AVG(temp_c) AS avg_temp_c, AVG(turbidity_ntu) AS avg_turbidity_ntu, "
            "MAX(turbidity_ntu) AS max_turbidity_ntu, "
            "SUM(CASE WHEN pump_on THEN 1 ELSE 0 END) AS pump_n, "
            "SUM(CASE WHEN heater_on THEN 1 ELSE 0 END) AS heater_n "
            f"FROM wash_sensor WHERE time >= '{start_iso}' AND time <= '{end_iso}'"
        )
        rows = self.query(sql)
        if not rows or not rows[0]["samples"]:
            return None
        r = rows[0]
        return {
            "samples": r["samples"],
            "avg_concentration_pct": round(r["avg_concentration_pct"], 3),
            "avg_temp_c": round(r["avg_temp_c"], 2),
            "avg_turbidity_ntu": round(r["avg_turbidity_ntu"], 2),
            "max_turbidity_ntu": round(r["max_turbidity_ntu"], 2),
            "pump_on_s": r["pump_n"] * interval_s,
            "heater_on_s": r["heater_n"] * interval_s,
        }
