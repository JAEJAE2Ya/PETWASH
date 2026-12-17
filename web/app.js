// PETWASH - 프론트엔드 (바닐라 JS + Chart.js)

const MAX_POINTS = 300; // 그래프에 남길 점 개수 (2초 간격 → 약 10분)
const $ = (id) => document.getElementById(id);

const app = {
  recipes: null,
  sensor: null,
  tankReadings: {},
  deviceStatus: null,
  deviceOnline: false,
  mqttConnected: true,
  influxError: null,
  wsOpen: false,
};

// ---------------- 탭 전환 ----------------
const tabs = [...document.querySelectorAll(".tab")];
function showTab(btn) {
  tabs.forEach((b) => b.classList.toggle("active", b === btn));
  document.querySelectorAll(".page").forEach((p) =>
    p.classList.toggle("active", p.id === "tab-" + btn.dataset.tab));
}
tabs.forEach((btn) => btn.addEventListener("click", () => showTab(btn)));

// 바이오스처럼 숫자키 1~5로 화면 이동 (입력칸에 글자를 치는 중에는 동작하지 않음)
document.addEventListener("keydown", (e) => {
  const typing = ["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement.tagName)
    && document.activeElement.type !== "range";
  if (typing || e.ctrlKey || e.altKey || e.metaKey) return;
  const n = Number(e.key);
  if (n >= 1 && n <= tabs.length) {
    showTab(tabs[n - 1]);
    window.scrollTo(0, 0);
  }
});

// 제목 줄 시계
function tickClock() {
  const d = new Date();
  const p2 = (n) => String(n).padStart(2, "0");
  $("clock").textContent = `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())} ` +
    `${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`;
}
tickClock();
setInterval(tickClock, 1000);

// ---------------- 그래프 ----------------
// 화면에 맞춘 그래프 기본값: 픽셀 글꼴, 진회색 글자, 흐린 격자
Chart.defaults.font.family = "Malgun Gothic, sans-serif";
Chart.defaults.font.size = 13;
Chart.defaults.color = "#555555";
Chart.defaults.borderColor = "rgba(0, 0, 0, 0.1)";

function makeChart(canvasId, color) {
  return new Chart($(canvasId), {
    type: "line",
    data: {
      labels: [],
      datasets: [
        { label: "측정값", data: [], borderColor: color, backgroundColor: color,
          borderWidth: 2.5, pointRadius: 0, tension: 0 },
        { label: "목표", data: [], borderColor: "#8a8a8a", backgroundColor: "#8a8a8a", borderDash: [4, 4],
          borderWidth: 1, pointRadius: 0, spanGaps: true },
      ],
    },
    options: {
      animation: false,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      scales: { x: { ticks: { maxTicksLimit: 4, autoSkip: true, maxRotation: 0 } } },
      plugins: {
        legend: { position: "bottom", labels: { boxWidth: 12, boxHeight: 2,
          filter: (item, data) => !data.datasets[item.datasetIndex].hidden } }, // 숨긴 목표선은 범례에서도 뺀다
        tooltip: { backgroundColor: "#3c3c3c", titleColor: "#ffffff", bodyColor: "#ffffff",
                   cornerRadius: 0, borderWidth: 0 },
      },
    },
  });
}

const charts = {
  // 정상 데이터는 무채색 (HMI 원칙: 색은 이상 상태에만)
  conc: makeChart("c-conc", "#333333"),
  temp: makeChart("c-temp", "#333333"),
  turb: makeChart("c-turb", "#333333"),
};
const levelChart = makeChart("c-level", "#333333");
let tankDosing = null;

function timeLabel(iso) {
  const d = new Date(iso);
  return [d.getHours(), d.getMinutes(), d.getSeconds()].map((n) => String(n).padStart(2, "0")).join(":");
}

// 현재 목표값: 장치가 적용 중인 setpoint (없으면 null)
function currentTargets() {
  const sp = app.deviceStatus && app.deviceStatus.applied;
  return {
    conc: sp ? sp.target_concentration_pct : null,
    temp: sp ? sp.target_temp_c : null,
    turb: app.recipes ? app.recipes.turbidity_limit_ntu : null, // 탁도는 교체 임계값을 선으로 표시
  };
}

// ---------------- 운전 모드: 시뮬레이션 / 실측 ----------------
// 시뮬레이션: 장치 시뮬레이터의 값 (농도·온도·탁도·펌프·가열장치)
// 실측: 라즈베리파이 수조 A 센서 값 (수온·상대 탁도·초음파 수위, 농도는 약품 투입 기록으로 추정)
let mode = localStorage.getItem("petwash-mode") === "real" ? "real" : "sim";
let lastRealChartTs = null;
const isReal = () => mode === "real";

function clearCharts() {
  for (const c of [...Object.values(charts), levelChart]) {
    c.data.labels = [];
    c.data.datasets.forEach((ds) => (ds.data = []));
    c.update();
  }
}

function applyMode() {
  document.querySelectorAll(".mode").forEach((b) => b.classList.toggle("active", b.dataset.mode === mode));
  const real = isReal();
  $("chart-conc-title").textContent = real ? "추정 약품 농도 (% v/v)" : "약품 농도 (%)";
  $("conc-label").textContent = real ? "추정 약품 농도" : "약품 농도";
  $("level-chart-box").hidden = !real;
  $("tank-dosing-panel").hidden = !real;
  $("card-pump").hidden = real;   // 실측 수조에는 펌프·가열장치가 없다
  $("card-heater").hidden = real;
  $("demo-bar").hidden = real;    // 가속은 시뮬레이터 전용
  // 실측은 농도·온도 목표선이 없다. 탁도는 두 모드 모두 교체 기준선을 그린다
  for (const [key, c] of Object.entries(charts)) c.data.datasets[1].hidden = real && key !== "turb";
  for (const id of ["v-conc", "v-temp", "v-turb", "v-level"]) $(id).textContent = "-";
  $("v-distance").textContent = "";
  clearCharts();
  lastRealChartTs = null;
  if (real) {
    levelChart.resize();
    const r = app.tankReadings["real:A"];
    if (r) addPoint(r);
  } else if (app.wsOpen) {
    loadHistory();
  }
  if (app.recipes) renderAll();
}

document.querySelectorAll(".mode").forEach((b) => (b.onclick = () => {
  if (b.dataset.mode === mode) return;
  mode = b.dataset.mode;
  localStorage.setItem("petwash-mode", mode);
  applyMode();
}));

function addPoint(d, update = true) {
  const real = d.source === "real" && d.tank_id === "A";
  if (real !== isReal()) return; // 지금 모드의 데이터만 그린다
  if (real) {
    if (d.ts === lastRealChartTs) return;
    lastRealChartTs = d.ts;
  }
  const t = real ? { turb: currentTargets().turb } : currentTargets();
  const values = real
    ? { conc: tankDosing?.estimated_pct, temp: d.temp_c, turb: d.turbidity_ntu, level: d.level_pct }
    : { conc: d.concentration_pct, temp: d.temp_c, turb: d.turbidity_ntu };
  for (const [key, c] of Object.entries(real ? { ...charts, level: levelChart } : charts)) {
    c.data.labels.push(timeLabel(d.ts));
    c.data.datasets[0].data.push(values[key]);
    c.data.datasets[1].data.push(t[key]);
    if (c.data.labels.length > MAX_POINTS) {
      c.data.labels.shift();
      c.data.datasets.forEach((ds) => ds.data.shift());
    }
    if (update) c.update();
  }
}

async function loadHistory() {
  try {
    const rows = await (await fetch("/api/sensor/history?minutes=10")).json();
    if (isReal()) return;
    for (const c of Object.values(charts)) {
      c.data.labels = [];
      c.data.datasets.forEach((ds) => (ds.data = []));
    }
    rows.forEach((r) => addPoint(r, false));
    Object.values(charts).forEach((c) => c.update());
  } catch (e) {
    console.warn("이력 불러오기 실패", e);
  }
}

// ---------------- 화면 갱신 ----------------
function onOff(el, on) {
  el.textContent = on ? "켜짐" : "꺼짐";
  el.className = "value " + (on ? "on-text" : "off-text");
}

function renderSensor() {
  if (isReal()) {
    const actual = app.tankReadings["real:A"];
    const current = realTankOnline() ? tankDosing : null;
    $("tank-dosing-info").textContent = tankDosing
      ? `투입 ${tankDosing.dose_count}회 · 누적 ${tankDosing.dosed_ml.toFixed(1)} mL · 추정 총부피 ${current?.volume_ml?.toFixed(1) ?? "—"} mL`
      : "실측한 최대 수위 부피와 약품 1회 투입량을 입력하세요.";
    if (!actual) return;
    $("v-temp").textContent = actual.temp_c?.toFixed(2) ?? "—";
    $("v-turb").textContent = actual.turbidity_ntu?.toFixed(1) ?? "—";
    $("v-level").textContent = actual.level_pct?.toFixed(1) ?? "—";
    $("v-distance").textContent = actual.distance_cm == null ? "" : `수면 거리 ${actual.distance_cm.toFixed(2)} cm`;
    $("v-conc").textContent = current?.estimated_pct?.toFixed(2) ?? "—";
    return;
  }
  const d = app.sensor;
  if (!d) return;
  $("v-conc").textContent = d.concentration_pct.toFixed(2);
  $("v-temp").textContent = d.temp_c.toFixed(1);
  $("v-turb").textContent = d.turbidity_ntu.toFixed(1);
  $("v-level").textContent = d.level_pct.toFixed(0);
  onOff($("v-pump"), d.pump_on);
  onOff($("v-heater"), d.heater_on);
}

function realTankOnline() {
  const reading = app.tankReadings["real:A"];
  return app.wsOpen && app.mqttConnected && reading &&
    Date.now() - Date.parse(reading.ts) < 15000;
}

function renderDevice() {
  const s = app.deviceStatus;
  const t = currentTargets();
  const real = isReal();
  $("t-conc").textContent = real ? "" : t.conc != null ? `목표 ${t.conc}%` : "목표 없음";
  $("t-temp").textContent = real ? "" : t.temp != null ? `목표 ${t.temp}°C` : "목표 없음";
  $("t-turb").textContent = t.turb != null ? `교체 기준 ${t.turb} NTU` : "";

  if (real) {
    const online = realTankOnline();
    $("v-device").textContent = online ? "수조 A 연결됨" : "연결 끊김";
    $("v-device").className = "value " + (online ? "on-text" : "off-text");
    $("v-device-msg").textContent = "";
    return;
  }
  if (!app.deviceOnline) {
    $("v-device").textContent = "연결 끊김";
    $("v-device").className = "value off-text";
  } else if (s) {
    $("v-device").textContent = s.state;
    $("v-device").className = "value on-text";
  }
  let msg = s ? s.message || "" : "";
  if (s && s.remaining_s != null && s.state === "세척 중") {
    const m = Math.floor(s.remaining_s / 60), sec = s.remaining_s % 60;
    msg += ` · 남은 시간 ${m}분 ${sec}초`;
    const scale = s.time_scale || 1;
    if (scale > 1) msg += ` (실제 약 ${fmtDuration(s.remaining_s / scale)})`;
  }
  $("v-device-msg").textContent = msg;
}

function renderAlerts() {
  const list = [];
  if (!app.wsOpen) list.push(["bad", "서버와 연결이 끊겼습니다. 다시 연결하는 중…"]);
  else {
    if (isReal() && !realTankOnline()) {
      list.push(["bad", app.tankReadings["real:A"]
        ? "수조 A 연결 끊김 · 최근 15초 동안 실측 데이터가 들어오지 않았습니다"
        : "수조 A 실측 데이터를 기다리는 중입니다"]);
    } else if (!isReal() && !app.deviceOnline) {
      list.push(["bad", "장치 연결 끊김 · 최근 장치 상태 신호가 없습니다"]);
    }
    if (!app.mqttConnected) list.push(["bad", "서버가 MQTT 브로커에 연결되지 않았습니다"]);
    if (app.influxError) list.push(["warn", "InfluxDB 저장 문제: " + app.influxError]);
    // 추천 중 "주의(alert)" 항목은 대시보드에도 경고로 띄운다 (탁도 초과, 등급 상향 검토 등)
    const r = app.recommendation;
    const tank = app.tankReadings["real:A"];
    if (isReal() && realTankOnline() && app.recipes && tank.turbidity_ntu > app.recipes.turbidity_limit_ntu) {
      list.push(["warn", `탁도 ${tank.turbidity_ntu.toFixed(1)} NTU: 교체 기준(${app.recipes.turbidity_limit_ntu}) 초과`]);
    }
    if (!isReal()) {
      if (r && r.available)
        r.items.filter((i) => i.level === "alert").forEach((i) => list.push(["warn", `${i.action} — ${i.reason}`]));
      else if (app.sensor && app.recipes && app.sensor.turbidity_ntu > app.recipes.turbidity_limit_ntu)
        list.push(["warn", `탁도 ${app.sensor.turbidity_ntu.toFixed(1)} NTU: 교체 기준(${app.recipes.turbidity_limit_ntu}) 초과`]);
    }
  }
  $("alerts").innerHTML = list.map(([cls, text]) => `<div class="alert ${cls}">${text}</div>`).join("");
}

// ---------------- 세척 제어: 수동 조절 ----------------
const sliders = [
  { key: "concentration_pct", el: "s-conc", out: "o-conc", digits: 1 },
  { key: "temp_c", el: "s-temp", out: "o-temp", digits: 0 },
  { key: "wash_time_min", el: "s-time", out: "o-time", digits: 0 },
];
let slidersReady = false;

function setupSliders() {
  if (!app.recipes || slidersReady) return;
  const safety = app.recipes.safety;
  for (const s of sliders) {
    const input = $(s.el);
    [input.min, input.max] = safety[s.key];
    input.oninput = () => ($(s.out).textContent = Number(input.value).toFixed(s.digits));
  }
  // 등급 레시피 버튼
  $("preset-row").innerHTML = Object.entries(app.recipes.grades)
    .map(([g, r]) => `<button data-grade="${g}">등급 ${g} (${r.name})</button>`).join("");
  $("preset-row").querySelectorAll("button").forEach((b) => (b.onclick = () => fillSliders(app.recipes.grades[b.dataset.grade])));
  fillSliders(app.recipes.grades[0]);
  slidersReady = true;
}

function fillSliders(v) {
  const values = { concentration_pct: v.concentration_pct, temp_c: v.temp_c, wash_time_min: v.wash_time_min };
  for (const s of sliders) {
    $(s.el).value = values[s.key];
    $(s.out).textContent = Number(values[s.key]).toFixed(s.digits);
  }
}

async function sendSetpoint(body) {
  $("send-error").textContent = "";
  const res = await fetch("/api/setpoint", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const err = await res.json();
    $("send-error").textContent = "전송 실패: " + [].concat(err.detail).map((d) => d.msg || d).join(", ");
    return null;
  }
  return res.json();
}

$("btn-send").onclick = async () => {
  // "고쳐서 보내기"로 AI 제안 값을 가져온 경우, 그 제안을 고쳐 보낸 것으로 기록되게 제안 번호를 함께 보낸다
  const fromAi = app.ai && app.editingProposalId === app.ai.proposal_id ? app.ai.proposal_id : null;
  const ok = await sendSetpoint({
    target_concentration_pct: Number($("s-conc").value),
    target_temp_c: Number($("s-temp").value),
    wash_time_min: Number($("s-time").value),
    issued_by: "operator",
    ai_proposal_id: fromAi,
  });
  if (ok) app.editingProposalId = null;
};

function fmtTime(iso) {
  return iso ? new Date(iso).toLocaleString("ko-KR", { hour12: false }) : "-";
}

function spRows(sp) {
  return `<tr><th>배치</th><td>${sp.batch_id ?? "-"}</td></tr>
    <tr><th>약품 농도</th><td>${sp.target_concentration_pct} %</td></tr>
    <tr><th>온도</th><td>${sp.target_temp_c} °C</td></tr>
    <tr><th>세척 시간</th><td>${sp.wash_time_min} 분</td></tr>
    <tr><th>보낸 사람</th><td>${sp.issued_by === "auto" ? "자동" : "작업자"}</td></tr>
    <tr><th>보낸 시각</th><td>${fmtTime(sp.issued_at)}</td></tr>`;
}

function renderControl() {
  setupSliders();
  const sp = app.lastSetpoint;
  if (!sp) {
    $("last-sp").innerHTML = `<tr><td>아직 보낸 목표값이 없습니다</td></tr>`;
  } else {
    const cls = { "적용됨": "st-ok", "거부됨": "st-bad", "전송됨": "st-wait" }[sp.result];
    const label = sp.result === "전송됨" ? "전송됨 · 장치 응답 대기 중" : sp.result;
    $("last-sp").innerHTML = spRows(sp) +
      `<tr><th>장치 적용 여부</th><td class="${cls}">${label}</td></tr>` +
      (sp.result_at ? `<tr><th>응답 시각</th><td>${fmtTime(sp.result_at)}</td></tr>` : "") +
      (sp.result_message ? `<tr><th>장치 메시지</th><td>${sp.result_message}</td></tr>` : "");
  }
  const st = app.deviceStatus;
  if (!app.deviceOnline) {
    $("applied-sp").innerHTML = `<tr><td class="st-bad">장치 연결 끊김</td></tr>`;
  } else if (!st || !st.applied) {
    $("applied-sp").innerHTML = `<tr><td>적용 중인 목표값 없음 (${st ? st.state : "-"})</td></tr>`;
  } else {
    $("applied-sp").innerHTML = spRows(st.applied) + `<tr><th>장치 상태</th><td>${st.state}</td></tr>`;
  }
}

// 되돌리기 어려운 버튼: 첫 클릭은 확인 문구로 바뀌고, 4초 안에 한 번 더 눌러야 실행된다.
// (브라우저 confirm() 팝업은 일부 내장 브라우저에서 막혀서 항상 "취소"로 처리되므로 쓰지 않는다)
function confirmButton(btn, confirmText, action) {
  const original = btn.textContent;
  let timer = null;
  btn.onclick = () => {
    if (!timer) {
      btn.textContent = confirmText;
      btn.classList.add("confirming");
      timer = setTimeout(reset, 4000);
      return;
    }
    reset();
    action();
  };
  function reset() {
    clearTimeout(timer);
    timer = null;
    btn.textContent = original;
    btn.classList.remove("confirming");
  }
}

// ---------------- 배치 관리 ----------------
async function api(method, url, body, errEl) {
  if (errEl) $(errEl).textContent = "";
  const res = await fetch(url, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json();
  if (!res.ok) {
    const msg = [].concat(data.detail).map((d) => d.msg || d).join(", ");
    if (errEl) $(errEl).textContent = msg;
    else alert(msg);
    return null;
  }
  return data;
}

async function changeTankDosing(method, url, body) {
  for (const id of ["tank-dosing-save", "tank-dosing-add", "tank-dosing-reset"]) $(id).disabled = true;
  try {
    const result = await api(method, url, body, "tank-dosing-error");
    if (result) {
      tankDosing = result;
      renderSensor();
    }
  } finally {
    for (const id of ["tank-dosing-save", "tank-dosing-add", "tank-dosing-reset"]) $(id).disabled = false;
  }
}

$("tank-dosing-save").onclick = () => changeTankDosing("PUT", "/api/tank-a/dosing", {
  full_volume_ml: Number($("tank-full-ml").value), dose_ml: Number($("tank-dose-ml").value),
});
$("tank-dosing-add").onclick = () => changeTankDosing("POST", "/api/tank-a/dosing/add");
$("tank-dosing-reset").onclick = () => {
  if (confirm("물을 교체한 뒤 약품 투입 기록을 초기화할까요?")) {
    changeTankDosing("POST", "/api/tank-a/dosing/reset");
  }
};

const gradeName = (g) => (g == null ? "-" : `${g} (${app.recipes ? app.recipes.grades[g].name : ""})`);

let renderedBatchId = undefined; // 현재 그려 둔 배치 (바뀔 때만 구조를 새로 그림)

function renderBatch() {
  const b = app.batch;
  const box = $("cur-batch");
  const id = b ? b.batch_id : null;

  // 배치가 바뀌었을 때만 화면 구조를 다시 만든다 (등급 선택 상자가 초기화되지 않도록)
  if (id !== renderedBatchId) {
    renderedBatchId = id;
    if (!b) {
      box.innerHTML = `<p class="hint">진행 중인 배치가 없습니다.</p>`;
    } else {
      const options = [0, 1, 2, 3].map((g) => `<option value="${g}">등급 ${gradeName(g)}</option>`).join("");
      box.innerHTML = `
        <table class="kv">
          <tr><th>배치</th><td><b>${b.batch_id}</b></td></tr>
          <tr><th>메모</th><td>${b.note || "-"}</td></tr>
          <tr><th>시작 시각</th><td>${fmtTime(b.started_at)}</td></tr>
          <tr><th>병 판정</th><td>${b.camera_source === "real" ? "실제 카메라" : "시뮬레이션"}</td></tr>
        </table>
        <div class="counts">
          <div class="count-box"><div class="n" id="b-cont">0</div><div class="l">오염 판정</div></div>
          <div class="count-box"><div class="n" id="b-clean">0</div><div class="l">비오염 판정</div></div>
          <div class="count-box"><div class="n" id="b-total">0</div><div class="l">합계</div></div>
          <div class="count-box"><div class="n" id="b-ratio">-</div><div class="l">오염 비율</div></div>
        </div>
        <div class="ratio-bar"><div id="b-bar" style="width:0%"></div></div>
        <table class="kv">
          <tr><th>시스템 제안 등급</th><td id="b-suggest">-</td></tr>
          <tr><th>제안 근거</th><td id="b-reason">-</td></tr>
          <tr><th>작업자 확정 등급</th><td id="b-final">-</td></tr>
        </table>
        <div class="grade-row">
          <label for="b-grade">최종 등급</label>
          <select id="b-grade">${options}</select>
          <button id="btn-grade" class="primary">등급 확정</button>
        </div>
        <div class="btn-row"><button id="btn-end" class="danger">배치 종료</button></div>`;
      $("b-grade").value = b.final_grade ?? b.suggested_grade ?? 0;
      $("btn-grade").onclick = async () => {
        const ok = await api("POST", `/api/batches/${b.batch_id}/grade`, { grade: Number($("b-grade").value) }, "batch-error");
        if (ok) $("b-grade").dataset.touched = ""; // 확정 후에는 다시 확정 등급을 따라감
      };
      confirmButton($("btn-end"), "한 번 더 누르면 종료 (펌프·가열장치 정지)",
        () => api("POST", `/api/batches/${b.batch_id}/end`, null, "batch-error"));
      $("b-grade").dataset.touched = "";
      $("b-grade").onchange = () => ($("b-grade").dataset.touched = "1");
    }
  }
  if (!b) return;

  // 숫자 갱신
  $("b-cont").textContent = b.contaminated_n;
  $("b-clean").textContent = b.clean_n;
  $("b-total").textContent = b.total_n;
  $("b-ratio").textContent = b.ratio_pct == null ? "-" : b.ratio_pct + "%";
  $("b-bar").style.width = (b.ratio_pct || 0) + "%";
  $("b-suggest").textContent = b.suggested_grade == null ? "판정 결과 대기 중" : `등급 ${gradeName(b.suggested_grade)}`;
  $("b-reason").textContent = b.suggest_reason || "-";
  $("b-final").innerHTML = b.final_grade == null
    ? `<span class="st-wait">미확정</span>`
    : `<span class="st-ok">등급 ${gradeName(b.final_grade)}</span> (${fmtTime(b.graded_at)})`;
  // 작업자가 선택 상자를 건드리지 않았다면 확정 등급(없으면 제안 등급)을 따라가게 한다
  const follow = b.final_grade ?? b.suggested_grade;
  if (!$("b-grade").dataset.touched && follow != null) $("b-grade").value = follow;
}

async function loadBatches() {
  const rows = await (await fetch("/api/batches")).json();
  $("batch-list").innerHTML = rows.length === 0
    ? `<tr><td colspan="9">배치가 없습니다</td></tr>`
    : rows.map((b) => `<tr>
        <td>${b.batch_id}</td>
        <td>${b.status}${b.status === "생성됨" ? ` <button data-start="${b.batch_id}">시작</button>` : ""}</td>
        <td>${b.note || ""}</td>
        <td>${b.contaminated_n} / ${b.clean_n}</td>
        <td>${b.ratio_pct == null ? "-" : b.ratio_pct + "%"}</td>
        <td>${b.suggested_grade ?? "-"}</td>
        <td>${b.final_grade ?? "-"}</td>
        <td>${b.started_at ? fmtTime(b.started_at) : "-"}</td>
        <td>${b.ended_at ? fmtTime(b.ended_at) : "-"}</td>
      </tr>`).join("");
  $("batch-list").querySelectorAll("[data-start]").forEach((btn) =>
    // 지금 고른 탭(시뮬레이션/실측)으로 병 판정 방식을 정해서 시작한다
    (btn.onclick = () => api("POST", `/api/batches/${btn.dataset.start}/start`, { camera: mode }, "batch-error")));
}

// 카메라 판정이 0.3초마다 들어오므로 목록 새로고침은 최대 1.5초에 한 번만
let listTimer = null;
function scheduleLoadBatches() {
  if (listTimer) return;
  listTimer = setTimeout(() => { listTimer = null; loadBatches(); }, 1500);
}

$("btn-new-batch").onclick = async () => {
  const b = await api("POST", "/api/batches", { note: $("new-note").value.trim() }, "batch-error");
  if (b) { $("new-note").value = ""; loadBatches(); }
};

// 등급이 확정되면 세척 제어 슬라이더를 그 등급 레시피로 채워 둔다
let filledGrade = null;
function syncSlidersToGrade() {
  const g = app.batch ? app.batch.final_grade : null;
  if (g != null && g !== filledGrade && app.recipes && slidersReady) {
    fillSliders(app.recipes.grades[g]);
  }
  filledGrade = g;
}

// ---------------- 점검 항목 (규칙 기반) ----------------
function renderRecommendation() {
  const r = app.recommendation;
  if (!r || !r.available) {
    $("rec-head").textContent = r ? r.message : "-";
    $("rec-items").innerHTML = "";
    return;
  }
  const t = r.target;
  $("rec-head").innerHTML = `배치 <b>${r.batch_id}</b> · 등급 ${r.grade} (${r.grade_name}) · ` + (t
    ? `적용 중 목표: 농도 ${t.target_concentration_pct}% · 온도 ${t.target_temp_c}°C · 세척 ${t.wash_time_min}분`
    : "적용 중인 목표값 없음");
  $("rec-items").innerHTML = r.items
    .map((i) => `<li class="${i.level}"><div class="act">${i.action}</div><div class="why">근거: ${i.reason}</div></li>`)
    .join("");
}

// ---------------- AI 세척 조건 제안 ----------------
// AI 글에는 <, & 같은 문자가 들어갈 수 있으므로 화면에 넣기 전에 바꾼다
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

// 장치가 이 값 그대로 제어 중인지 (v: 농도·온도·시간)
function appliedOnDevice(batchId, v) {
  const ap = app.deviceStatus && app.deviceStatus.applied;
  return !!(ap && v && app.deviceOnline && ap.batch_id === batchId
    && Number(ap.target_concentration_pct) === Number(v.target_concentration_pct)
    && Number(ap.target_temp_c) === Number(v.target_temp_c) && Number(ap.wash_time_min) === Number(v.wash_time_min));
}
const aiAppliedOnDevice = (a) => appliedOnDevice(a.batch_id, a.proposal);

// ---------------- 세척 조건 추천 (확정 등급의 레시피) ----------------
function renderRecipe() {
  const b = app.batch;
  const btn = $("btn-recipe-approve");
  btn.disabled = true;
  btn.className = "primary";
  btn.textContent = "적용";
  if (!b || b.final_grade == null || !app.recipes) {
    const r = app.recommendation;
    $("recipe-box").innerHTML = `<p class="hint">${esc((r && r.message) || "진행 중인 배치가 없습니다.")}</p>`;
    return;
  }
  const g = app.recipes.grades[b.final_grade];
  const v = { target_concentration_pct: g.concentration_pct, target_temp_c: g.temp_c, wash_time_min: g.wash_time_min };
  $("recipe-box").innerHTML = `
    <p class="ai-summary">배치 ${esc(b.batch_id)} · 오염 비율 ${b.ratio_pct ?? "-"}% · 등급 ${b.final_grade} (${esc(g.name)})</p>
    <table class="kv">
      <tr><th>약품 농도</th><td><b>${g.concentration_pct} %</b></td></tr>
      <tr><th>온도</th><td><b>${g.temp_c} °C</b></td></tr>
      <tr><th>세척 시간</th><td><b>${g.wash_time_min} 분</b></td></tr>
    </table>`;
  if (appliedOnDevice(b.batch_id, v)) {
    btn.className = "done";
    btn.textContent = "✓ 장치에 적용됨";
    return;
  }
  btn.disabled = !!app.recipeApproving;
  if (app.recipeApproving) btn.textContent = "전송 중…";
}

$("btn-recipe-approve").onclick = async () => {
  app.recipeApproving = true;
  renderRecipe();
  await api("POST", "/api/recipe/approve", null, "recipe-error");
  app.recipeApproving = false;
  renderRecipe();
};

function renderAi() {
  const a = app.ai;
  const box = $("ai-box");
  const approve = $("btn-ai-approve");
  const gradeReady = !!(app.batch && app.batch.final_grade != null);
  $("btn-ai-ask").disabled = !gradeReady || !!(a && a.status === "running");
  $("ai-actions").hidden = true;
  $("btn-ai-edit").disabled = true;
  approve.disabled = true;
  approve.className = "primary";
  approve.textContent = "이 값으로 적용";

  if (!a) {
    box.innerHTML = "";
    return;
  }
  const head = a.request_text ? `<p class="hint">특이사항: ${esc(a.request_text)}</p>` : "";
  if (a.status === "running") {
    box.innerHTML = head + `<p class="st-wait">추천 값을 만드는 중…</p>`;
    return;
  }
  if (a.status === "error") {
    box.innerHTML = head + `<p class="st-bad">${esc(a.error)}</p>`;
    return;
  }
  const p = a.proposal;
  box.innerHTML = head + `
    <p class="ai-summary">${esc(p.summary)}</p>
    <table class="kv">
      <tr><th>약품 농도</th><td><b>${p.target_concentration_pct} %</b></td></tr>
      <tr><th>온도</th><td><b>${p.target_temp_c} °C</b></td></tr>
      <tr><th>세척 시간</th><td><b>${p.wash_time_min} 분</b></td></tr>
    </table>
    ${p.reasons && p.reasons.length ? `<ul class="ai-list">${p.reasons.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : ""}
    ${a.limit_errors.length ? `<p class="st-bad">안전 한계 밖: ${a.limit_errors.map(esc).join(", ")}</p>` : ""}`;
  $("ai-actions").hidden = false;

  if (a.decision) {
    approve.className = "done";
    approve.textContent = aiAppliedOnDevice(a) ? "✓ 장치에 적용됨"
      : a.decision === "승인" ? "✓ 적용함 · 장치 응답 대기" : "✓ 고쳐서 보냄";
    return;
  }
  if (app.aiApproving) {
    approve.textContent = "전송 중…";
    return;
  }
  approve.disabled = a.limit_errors.length > 0;
  $("btn-ai-edit").disabled = false;
}

$("btn-ai-approve").onclick = async () => {
  const a = app.ai;
  if (!a) return;
  app.aiApproving = true;
  renderAi();
  await api("POST", "/api/ai/approve", { proposal_id: a.proposal_id }, "ai-error");
  app.aiApproving = false;
  renderAi();
};

$("btn-ai-edit").onclick = () => {
  const a = app.ai;
  if (!a || !a.proposal) return;
  const p = a.proposal;
  fillSliders({ concentration_pct: p.target_concentration_pct, temp_c: p.target_temp_c, wash_time_min: p.wash_time_min });
  app.editingProposalId = a.proposal_id;
  $("s-conc").focus();
  showToast("수동 조절에 값을 넣었습니다");
};

async function askAi() {
  const text = $("ai-request").value.trim();
  if (!text) return;
  const ok = await api("POST", "/api/ai/propose", { request: text }, "ai-error");
  if (ok) $("ai-request").value = "";
}
$("btn-ai-ask").onclick = askAi;
$("ai-request").addEventListener("keydown", (e) => { if (e.key === "Enter" && !$("btn-ai-ask").disabled) askAi(); });

async function loadDecisions() {
  const rows = await (await fetch("/api/decisions?limit=8")).json();
  const v = (x, unit) => (x == null ? "-" : x + unit);
  $("decision-list").innerHTML = rows.length === 0
    ? `<tr><td colspan="6">아직 결정 이력이 없습니다</td></tr>`
    : rows.map((d) => `<tr>
        <td>${fmtTime(d.ts)}</td><td>${d.batch_id ?? "-"}</td><td>${d.grade ?? "-"}</td>
        <td>${d.recommended ?? "-"}</td><td>${d.decision}</td>
        <td>${d.decision === "세척수 교체 지시" ? "-" :
          `${v(d.applied_concentration_pct, "%")} / ${v(d.applied_temp_c, "°C")} / ${v(d.applied_wash_time_min, "분")}`}</td>
      </tr>`).join("");
}

// 화면 위쪽에 잠깐 나타나는 알림 (브라우저 팝업 대신 사용)
let toastTimer = null;
function showToast(text, kind = "ok") {
  const el = $("toast");
  el.textContent = text;
  el.className = `toast ${kind} show`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 3500);
}
confirmButton($("btn-water"), "한 번 더 누르면 교체 (농도·온도가 내려감)",
  () => api("POST", "/api/device/replace_water", null, "rec-error"));

// ---------------- 이력 ----------------
function fmtDuration(s) {
  if (s == null) return "-";
  const m = Math.floor(s / 60);
  return `${m}분 ${Math.round(s % 60)}초`;
}

async function loadBatchHistory() {
  const rows = await (await fetch("/api/history")).json();
  const n = (x, d, unit = "") => (x == null ? "-" : Number(x).toFixed(d) + unit);
  $("history-list").innerHTML = rows.length === 0
    ? `<tr><td colspan="13">종료된 배치가 없습니다</td></tr>`
    : rows.map((r) => `<tr>
        <td>${r.batch_id}${r.note ? `<div class="hint" style="margin:0">${r.note}</div>` : ""}</td>
        <td>${fmtTime(r.ended_at)}</td>
        <td>${r.ratio_pct == null ? "-" : r.ratio_pct + "%"} <span class="hint">(${r.contaminated_n}/${r.contaminated_n + r.clean_n})</span></td>
        <td>${r.suggested_grade ?? "-"} → <b>${r.final_grade ?? "-"}</b></td>
        <td>${r.applied_concentration_pct == null ? "적용 없음"
          : `${r.applied_concentration_pct}% · ${r.applied_temp_c}°C · ${r.applied_wash_time_min}분`}</td>
        <td>${n(r.avg_concentration_pct, 2, "%")}</td>
        <td>${n(r.avg_temp_c, 1, "°C")}</td>
        <td>${n(r.avg_turbidity_ntu, 1)} / ${n(r.max_turbidity_ntu, 1)}</td>
        <td>${fmtDuration(r.pump_on_s)}</td>
        <td>${fmtDuration(r.heater_on_s)}</td>
        <td>${r.inspected && app.editingInspection !== r.batch_id
          ? `<b>${r.defect_flake_pct}%</b> <button class="link" data-insp-edit="${r.batch_id}">수정</button>`
          : `<span class="insp-input"><input type="number" min="0" max="100" step="0.1" data-insp="${r.batch_id}"
              value="${r.defect_flake_pct ?? ""}" placeholder="불량률"> % <button data-insp-save="${r.batch_id}">저장</button></span>`}</td>
        <td>${r.quality ?? "-"}</td>
        <td>${r.samples == null ? `<button data-sum="${r.batch_id}">요약 계산</button>` : ""}</td>
      </tr>`).join("");
  $("history-list").querySelectorAll("[data-sum]").forEach((b) =>
    (b.onclick = async () => { await api("POST", `/api/batches/${b.dataset.sum}/summary`); loadBatchHistory(); }));
  // 검사 결과(불량 플레이크 비율) 바로 입력
  $("history-list").querySelectorAll("[data-insp-edit]").forEach((b) =>
    (b.onclick = () => { app.editingInspection = b.dataset.inspEdit; loadBatchHistory(); }));
  const saveInspection = async (batchId) => {
    const input = $("history-list").querySelector(`[data-insp="${batchId}"]`);
    if (input.value.trim() === "") return;
    const ok = await api("POST", `/api/batches/${batchId}/inspection`,
      { defect_flake_pct: Number(input.value) }, "inspect-error");
    if (ok) {
      app.editingInspection = null;
      loadBatchHistory();
    }
  };
  $("history-list").querySelectorAll("[data-insp-save]").forEach((b) => (b.onclick = () => saveInspection(b.dataset.inspSave)));
  $("history-list").querySelectorAll("[data-insp]").forEach((i) =>
    i.addEventListener("keydown", (e) => { if (e.key === "Enter") saveInspection(i.dataset.insp); }));
}

// 샘플링 검사 결과: 내보낸 CSV의 '검사 여부'·'불량 플레이크 비율(%)' 열을 채워서 올린다
$("btn-inspect-upload").onclick = () => $("inspect-file").click();
$("inspect-file").onchange = async () => {
  const input = $("inspect-file");
  const errEl = $("inspect-error");
  if (!input.files.length) return;
  errEl.replaceChildren();
  const form = new FormData();
  form.append("file", input.files[0]);
  try {
    const res = await fetch("/api/history/inspections", { method: "POST", body: form });
    const data = await res.json();
    if (!res.ok) {
      // 오류가 여러 줄일 수 있으므로 한 줄씩 표시 (CSV 칸 내용이 들어 있으므로 textContent로)
      errEl.replaceChildren(...[].concat(data.detail).map((d) =>
        Object.assign(document.createElement("div"), { textContent: d.msg || d })));
      return;
    }
    showToast(data.updated ? `검사 결과 ${data.updated}건을 저장했습니다` : "바뀐 검사 결과가 없습니다");
    loadBatchHistory();
  } catch (e) {
    errEl.textContent = "올리지 못했습니다: " + e.message;
  } finally {
    input.value = ""; // 같은 파일을 고쳐서 다시 골라도 올라가도록
  }
};

// ---------------- 설정 ----------------
function fillSettings(r) {
  $("set-grades").innerHTML = Object.entries(r.grades).map(([g, x]) => `<tr data-grade="${g}">
      <td>${g}</td>
      <td><input class="name" data-k="name" value="${x.name}"></td>
      <td><input type="number" step="0.1" data-k="concentration_pct" value="${x.concentration_pct}"></td>
      <td><input type="number" step="1" data-k="temp_c" value="${x.temp_c}"></td>
      <td><input type="number" step="1" data-k="wash_time_min" value="${x.wash_time_min}"></td>
      <td><input type="number" step="0.01" data-k="expected_decay_pct_per_min" value="${x.expected_decay_pct_per_min}"></td>
    </tr>`).join("");
  [$("set-t0").value, $("set-t1").value, $("set-t2").value] = r.grade_thresholds_pct;
  $("set-tol-c").value = r.tolerance.concentration_pct;
  $("set-tol-t").value = r.tolerance.temp_c;
  $("set-turb").value = r.turbidity_limit_ntu;
  $("set-decay").value = r.decay_alert_factor;
  const s = r.safety;
  $("set-safety").textContent = `농도 ${s.concentration_pct[0]}~${s.concentration_pct[1]}% · ` +
    `온도 ${s.temp_c[0]}~${s.temp_c[1]}°C · 세척 시간 ${s.wash_time_min[0]}~${s.wash_time_min[1]}분`;
}

function readSettings() {
  const grades = {};
  document.querySelectorAll("#set-grades tr").forEach((tr) => {
    const g = {};
    tr.querySelectorAll("input").forEach((i) => (g[i.dataset.k] = i.dataset.k === "name" ? i.value.trim() : Number(i.value)));
    grades[tr.dataset.grade] = g;
  });
  return {
    grades,
    grade_thresholds_pct: [Number($("set-t0").value), Number($("set-t1").value), Number($("set-t2").value)],
    tolerance: { concentration_pct: Number($("set-tol-c").value), temp_c: Number($("set-tol-t").value) },
    turbidity_limit_ntu: Number($("set-turb").value),
    decay_alert_factor: Number($("set-decay").value),
  };
}

$("btn-save-settings").onclick = async () => {
  $("settings-msg").textContent = "";
  const r = await api("PUT", "/api/settings", readSettings(), "settings-error");
  if (r) $("settings-msg").textContent = "저장했습니다.";
};
$("btn-reset-settings").onclick = () => {
  $("settings-error").textContent = "";
  $("settings-msg").textContent = "";
  if (app.recipes) fillSettings(app.recipes);
};

// ---------------- (테스트) 시연용 가속 ----------------
// 실제 공정은 세척에 10~20분이 걸리므로, 시연 때는 시뮬레이터 안의 시간을 10배 빠르게 돌린다.
function currentSpeed() {
  return (app.deviceStatus && app.deviceStatus.time_scale) || 1;
}

function renderSpeed() {
  const fast = currentSpeed() > 1;
  $("btn-speed").textContent = fast ? "실제 시간으로 되돌리기" : "(테스트) 10배 가속";
  $("btn-speed").classList.toggle("on", fast);
  $("speed-badge").hidden = !fast || isReal(); // 가속은 시뮬레이터 전용
}

$("btn-speed").onclick = () => api("POST", "/api/device/speed", { speed: currentSpeed() > 1 ? 1 : 10 });

function renderAll() {
  renderSensor();
  renderSpeed();
  renderRecommendation();
  renderRecipe();
  renderAi();
  renderDevice();
  renderAlerts();
  renderControl();
  renderBatch();
  syncSlidersToGrade();
  const b = app.batch;
  $("v-batch").textContent = b ? b.batch_id : "없음";
  $("v-batch-sub").textContent = !b ? "" : b.final_grade != null
    ? `확정 등급 ${gradeName(b.final_grade)}`
    : b.suggested_grade != null ? `제안 등급 ${b.suggested_grade} (미확정)` : "카메라 판정 대기";
}

// ---------------- WebSocket ----------------
function connect() {
  const ws = new WebSocket(`ws://${location.host}/ws`);
  ws.onopen = () => {
    app.wsOpen = true;
    $("conn").textContent = "서버 연결됨";
    $("conn").className = "badge on";
    loadHistory();
  };
  ws.onclose = () => {
    app.wsOpen = false;
    $("conn").textContent = "서버 연결 끊김";
    $("conn").className = "badge off";
    renderAlerts();
    setTimeout(connect, 2000); // 2초 뒤 재연결
  };
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    switch (msg.type) {
      case "snapshot":
        app.recipes = msg.data.recipes;
        app.sensor = msg.data.sensor;
        app.tankReadings = msg.data.tank_readings ?? {};
        tankDosing = msg.data.dosing ?? null;
        if (tankDosing) {
          $("tank-full-ml").value = tankDosing.full_volume_ml;
          $("tank-dose-ml").value = tankDosing.dose_ml;
        }
        if (app.tankReadings["real:A"]) addPoint(app.tankReadings["real:A"]);
        app.deviceStatus = msg.data.device_status;
        app.deviceOnline = msg.data.device_online;
        app.mqttConnected = msg.data.mqtt_connected;
        app.influxError = msg.data.influx_error;
        app.lastSetpoint = msg.data.last_setpoint;
        app.batch = msg.data.batch;
        app.recommendation = msg.data.recommendation;
        app.ai = msg.data.ai;
        loadBatches();
        loadDecisions();
        loadBatchHistory();
        fillSettings(app.recipes);
        break;
      case "history":
        loadBatchHistory();
        break;
      case "recipes":
        app.recipes = msg.data;
        slidersReady = false; // 등급 버튼·슬라이더를 새 레시피로 다시 만든다
        fillSettings(app.recipes);
        break;
      case "recommendation":
        app.recommendation = msg.data;
        break;
      case "ai": {
        const before = app.ai;
        app.ai = msg.data;
        if (msg.data && msg.data.status === "ready" && !(before && before.proposal_id === msg.data.proposal_id && before.status === "ready"))
          showToast("추천 값이 도착했습니다");
        break;
      }
      case "decision":
        loadDecisions();
        break;
      case "batch":
        app.batch = msg.data;
        scheduleLoadBatches();
        break;
      case "setpoint":
        app.lastSetpoint = msg.data;
        // 장치가 응답하면 결과를 알림으로 보여 준다
        if (msg.data.result === "적용됨") {
          showToast(`장치에 적용되었습니다: 농도 ${msg.data.target_concentration_pct}% · ${msg.data.target_temp_c}°C · ${msg.data.wash_time_min}분`);
        } else if (msg.data.result === "거부됨") {
          showToast("장치가 목표값을 거부했습니다: " + msg.data.result_message, "bad");
        }
        break;
      case "sensor":
        app.sensor = msg.data;
        addPoint(msg.data);
        break;
      case "tank_sensor":
        app.tankReadings[msg.data.source + ":" + msg.data.tank_id] = msg.data;
        if (msg.data.source === "real" && msg.data.tank_id === "A") {
          tankDosing = msg.dosing ?? null;
          addPoint(msg.data);
        }
        break;
      case "device_status":
        app.deviceStatus = msg.data;
        break;
      case "device_online":
        app.deviceOnline = msg.online;
        break;
      case "health":
        app.mqttConnected = msg.mqtt_connected;
        app.influxError = msg.influx_error;
        break;
    }
    renderAll();
  };
}

connect();
applyMode();
setInterval(() => {
  if (isReal()) {
    renderDevice();
    renderSensor();
    renderAlerts();
  }
}, 1000);
