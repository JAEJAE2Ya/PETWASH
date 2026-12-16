# PETWASH

폐페트병 세척 공정 지능화 관리 시스템.

"지능형공정데이터관리" 팀 프로젝트 프로토타입.
배치별 오염도를 판정하고, 세척수 센서 값과 지난 배치의 검사 결과를 바탕으로 AI(Claude)가 세척 조건(약품 농도·온도·시간)을 제안하면 작업자가 승인해서 장치에 적용하는 웹 관리 시스템이다.
깨끗한 배치는 세척 자원을 덜 쓰고, 더러운 배치는 충분히 씻어서 플레이크 품질 편차를 줄이는 것이 목표다.

```
[장치/시뮬레이터] --MQTT--> [Mosquitto] --MQTT--> [FastAPI 서버] --WebSocket--> [웹 브라우저]
   센서·카메라·상태                                  │  ├─ InfluxDB 3 (센서 값, 카메라 판정)
   ← 목표값(setpoint)                                │  ├─ SQLite (배치, 목표값·결정 이력, 배치 요약, AI 제안, 병 판정, 사진 목록)
                                                     │  ├─ data/images/ (학습용 사진 파일)
                                                     │  └─ Claude API (세척 조건 제안, 인터넷 필요)
[카메라 판정 프로그램] --MQTT 병 판정--> [Mosquitto]   │
   device/camera_client.py --HTTP 학습용 사진-------->┘
```

## 1. 준비물 (Windows 11 기준)

| 항목 | 확인 방법 |
|---|---|
| Python 3.10 이상 | `python --version` |
| Mosquitto (localhost:1883, 익명 접속) | `Get-Service mosquitto` → Running |
| InfluxDB 3 Core (http://localhost:8181) | 실행 중이어야 하고 관리자 토큰이 필요 |
| Anthropic API 키 (AI 세척 조건 제안용) | Claude Console(console.anthropic.com)에서 발급. 사용한 만큼 요금이 나간다 (7장 참고) |

InfluxDB 토큰이 없으면 InfluxDB 폴더에서 한 번만 만든다. 출력된 토큰은 다시 볼 수 없으니 바로 `.env`에 저장한다.

```powershell
.\influxdb3.exe create token --admin
```

`petwash` 데이터베이스는 첫 데이터가 들어올 때 자동으로 만들어진다.

## 2. 설치 (처음 한 번)

PET 폴더에서 실행한다.

```powershell
python -m venv .venv
```

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

```powershell
Copy-Item .env.example .env
```

`.env`를 열어 `INFLUX_TOKEN=` 뒤에 토큰을, `ANTHROPIC_API_KEY=` 뒤에 API 키를 넣는다. `.env`는 git에 올라가지 않는다.
키를 넣지 않아도 나머지 기능은 그대로 쓸 수 있고, AI 제안 칸에만 오류가 표시된다 (슬라이더로 직접 보내면 된다).

```powershell
notepad .env
```

실제 카메라 판정 프로그램도 쓸 때는 아래도 설치하고, `.env`의 `CAMERA_MODEL=` 뒤에 모델 파일(.xml) 경로를 넣는다.
경로의 `\`는 `/`로 쓴다 (InfluxDB를 이 폴더에서 실행하면 InfluxDB도 이 `.env`를 읽는데, `\`가 있으면 시작하지 못한다).
Intel RealSense 카메라를 쓰면 `pyrealsense2`도 설치한다.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-camera.txt
```

## 3. 실행

터미널 두 개를 열고 각각 PET 폴더에서 실행한다.

**터미널 1: 서버**

```powershell
.\.venv\Scripts\python.exe -m uvicorn server.main:app --port 8000
```

**터미널 2: 장치 시뮬레이터**

```powershell
.\.venv\Scripts\python.exe -m device.simulator
```

브라우저에서 http://localhost:8000 을 연다. 종료는 각 터미널에서 Ctrl+C.

### 실제 카메라로 판정할 때

시뮬레이터를 "실제 카메라 모드"로 켜면 가짜 병 판정을 보내지 않는다. 세척조·제어 시뮬레이션은 그대로 돌고, 세척조의 오염 비율은 실제 카메라 판정으로 정해진다.

**터미널 2: 장치 시뮬레이터 (실제 카메라 모드)**

```powershell
.\.venv\Scripts\python.exe -m device.simulator --real-camera
```

**터미널 3: 카메라 판정 프로그램** (`--source 0`은 첫 번째 카메라, `realsense`는 Intel RealSense)

```powershell
.\.venv\Scripts\python.exe -m device.camera_client --source 0
```

판정 프로그램은 서버에서 진행 중인 배치를 받아 오고, 이후 배치 시작·종료 명령을 따라간다. 판정 화면에서 q 또는 Esc로 끝낸다.

- **병 판정**: 병이 화면의 판정선(노란 선, 기본값 `--line y:0.5` = 높이 50% 가로선)을 지날 때 한 번 판정해서 MQTT `petwash/camera/result`로 보낸다.
  그 병이 찍힌 프레임들의 점수를 평균 내서 정한다. 병끼리 겹치지 않는다는 전제(컨베이어 진동으로 분리)의 단순 추적이다.
  병이 좌우로 지나가면 `--line x:0.5`처럼 세로선을 쓴다.
- **즉시 제어에 쓸 때**: 제어 장치(PLC, 라즈베리파이 등)가 MQTT `petwash/camera/result`를 구독하면 된다. 병마다 `bottle_id`가 있으므로 같은 메시지가 두 번 와도 걸러낼 수 있다.
- **학습용 사진**: 5초마다 1장(`--save-interval`) + 헷갈린 병의 사진을 서버로 보낸다.
  헷갈린 병은 평균 점수가 0.6 미만(`--low-conf`, "신뢰도 낮음")이거나, 프레임마다 판정이 바뀌어 적은 쪽이 30% 이상(`--flip-ratio`, "판정 바뀜")인 병이다. 그 병이 가장 애매하게 찍힌 프레임을 보낸다.
  사진은 먼저 `data\camera_spool\`에 저장한 뒤 서버로 올리고 지운다. 서버가 꺼져 있으면 쌓아 두었다가 다시 보낸다.

시험용으로 사진 폴더나 `*.jpg` 패턴도 영상처럼 넣을 수 있다 (파일 이름 끝 숫자 순서로 읽음, `--fps`로 1초에 몇 장으로 칠지 정함). 화면 없이 돌리려면 `--no-show`.

```powershell
.\.venv\Scripts\python.exe -m device.camera_client --source "D:\data\frames\*.jpg" --fps 10 --no-show
```

나머지 옵션은 `--help`로 볼 수 있다.

## 4. 시연 순서

화면은 옛날 PC 바이오스 설정 화면 느낌(파란 제목 줄, 회색 메뉴, 이중선 상자)을 흰 바탕에 살렸다. 바이오스처럼 숫자키 1~5로 화면을 이동할 수 있다.
글꼴은 jsDelivr에서 받는 한글 픽셀 글꼴 Galmuri(SIL OFL)이고, 인터넷이 없으면 윈도우 기본 돋움체로 대신 표시된다.

0. **시연용 가속**: 실제 공정은 세척에 10~20분이 걸리므로, 발표·테스트 때는 대시보드 위쪽의 "(테스트) 10배 가속"을 누른다.
   시뮬레이터 안의 시간(가열, 약품 소모, 탁도, 세척 타이머, 카메라 판정)이 10배 빠르게 흘러 세척 12분이 약 72초에 끝난다.
   가속 중에는 메뉴 줄에 "x10 가속 중 (테스트)"가 표시되고, 남은 시간 옆에 실제로 걸리는 시간이 함께 나온다.
   시뮬레이터를 다시 켜면 항상 실제 시간(1배)으로 시작한다.
1. **대시보드**: 그래프가 실시간으로 갱신되는지 본다 (실제 시간 2초마다, 10배 가속 중에는 0.2초마다). 시뮬레이터를 끄면 15초 뒤 "장치 연결 끊김" 경고가 뜬다.
2. **배치 관리**: 메모를 입력하고 "새 배치 만들기" → 목록에서 "시작".
   시뮬레이터가 약 30초 동안 병 100개 판정을 보내고, 오염 비율과 제안 등급(근거 포함)이 실시간으로 바뀐다.
   최종 등급을 고르고 "등급 확정".
3. **세척 제어**: 등급을 확정하면 AI가 세척 조건을 만들기 시작한다 (10~30초). "AI 세척 조건 제안"에 값, 근거, 참고한 지난 배치, 예상, 주의점이 나온다.
   "승인하여 적용"을 누르면 그 값이 장치로 간다. "장치 적용 여부"가 "적용됨"으로 바뀌고, 대시보드 그래프에 목표 점선이 생긴다.
   값을 고치고 싶으면 "고쳐서 보내기"(제안 값이 슬라이더에 들어감) → 조절 → "이 값으로 전송 (수동)".
   요청 칸에 "기름 묻은 병이 많음"처럼 적고 "다시 제안 받기"를 누르면 그 내용을 반영해 다시 제안한다.
4. "점검 항목"은 장치에 적용한 목표값과 센서 값을 비교한다. 등급을 실제보다 낮게 확정하면, 2~3분 뒤 "예상보다 오염이 심함, 세척 조건 상향 검토"가 뜬다.
   약품이 기대보다 빨리 소모되기 때문이다. 이 경고가 뜨면 AI가 자동으로 다시 제안한다.
5. 탁도가 기준을 넘으면 "세척수 교체 권장"이 뜨고 AI가 다시 제안한다. "세척수 교체 지시"로 새 물로 바꿀 수 있다.
6. **배치 관리**에서 "배치 종료" → **이력**에서 평균 농도·온도, 약품 투입 시간 등 요약 확인 → "CSV 내보내기"(엑셀에서 바로 열림).
7. 샘플링 검사를 한 배치는 내보낸 CSV의 "검사 여부"에 `예`, "불량 플레이크 비율(%)"에 숫자를 적어 저장한 뒤, **이력**에서 "검사 결과 CSV 올리기"로 올린다 (7장 참고).
8. **설정**에서 레시피와 임계값을 바꾸고 저장하면 등급 제안과 점검 항목에 바로 반영된다. 레시피는 AI가 참고하는 기준값과 수동 조절의 등급 버튼 값으로 쓰인다.

## 5. 폴더 구조

```
server/
  main.py         FastAPI 앱: API, WebSocket, MQTT 수신 처리, 배치·이력(검사 결과 CSV)·설정
  mqtt_bridge.py  MQTT 구독·발행 (paho-mqtt 2.x, CallbackAPIVersion.VERSION2)
  influx.py       InfluxDB 3 저장·SQL 조회, 배치 요약 계산
  db.py           SQLite (data/petwash.db)
  ai.py           AI 세척 조건 제안 (Claude API 호출, 응답 형식, 지시문)
  recommend.py    규칙 기반 점검 항목 (적용 중 목표값 대비 농도·온도, 탁도, 약품 감소 속도)
  config.py       .env·recipes.yaml 읽기/쓰기, 안전 한계 검사, 등급 제안
device/
  simulator.py    가짜 장치 (MQTT 통신 + 메인 루프), --real-camera 로 실제 카메라 판정 사용
  sensors.py      SensorReader / Actuators / CameraReader 인터페이스와 시뮬레이션 구현
  controller.py   로컬 제어 (히스테리시스 on/off + 안전 한계)
  camera_client.py  카메라 판정 프로그램 (YOLOv7 OpenVINO 모델, 추적·판정선, MQTT 전송, 학습용 사진 업로드)
web/              index.html, app.js, style.css (빌드 도구 없음, Chart.js CDN)
config/recipes.yaml  등급별 레시피, 임계값, 안전 한계
requirements-camera.txt  카메라 판정 프로그램용 패키지
data/             SQLite 파일, 학습용 사진(images/), 업로드 대기 사진(camera_spool/) (git 제외)
```

## 6. MQTT 토픽 (JSON, 시간은 ISO8601)

| 토픽 | 방향 | 내용 |
|---|---|---|
| `petwash/sensor/wash` | 장치→서버, 2초 | concentration_pct, temp_c, turbidity_ntu, level_pct, pump_on, heater_on |
| `petwash/camera/result` | 장치→서버, 병마다 | batch_id, label(contaminated/clean), confidence. 카메라 판정 프로그램은 bottle_id, clean_score, contaminated_score, frames(찍힌 프레임 수), flips(판정이 바뀐 횟수), minority_pct, confused(헷갈림 이유), model 도 보낸다 |
| `petwash/control/setpoint` | 서버→장치 | batch_id, target_concentration_pct, target_temp_c, wash_time_min, issued_by, issued_at |
| `petwash/device/status` | 장치→서버, 5초 (하트비트) | state, message, applied(적용 중 목표값), last_command(마지막 명령 적용/거부), remaining_s |
| `petwash/control/batch` | 서버→장치 (**추가**) | batch_id, action: start / stop / replace_water |
| `petwash/control/sim` | 서버→시뮬레이터 (**추가, 시연용**) | speed: 1 또는 10 |

`petwash/control/batch`는 원래 명세에 없던 토픽이다. 장치가 배치 시작(카메라 판정 시작), 종료(펌프·히터 정지), 세척수 교체를 알 수 있도록 추가했다.

`petwash/control/sim`은 시연용 가속 전용이다. 시뮬레이터만 구독하고 실제 장치는 무시한다.
시뮬레이터는 센서 값과 상태에 `time_scale`(배속)을 함께 보낸다. 서버는 이 값으로 농도 감소 속도를 "장치 시간 기준 %p/분"으로 환산하므로, 배속과 상관없이 같은 추천이 나온다.
가속 중에도 제어는 장치 시간 2초 간격으로 한 단계씩 진행되므로 온도·농도 제어 결과는 실제 시간일 때와 같다.

## 7. 데이터 저장

- **InfluxDB (`petwash`)**: `wash_sensor`(센서 값), `camera_result`(병 판정, batch_id 태그, 카메라 판정 프로그램이면 bottle_id 필드)
- **SQLite (`data/petwash.db`)**
  - `batches`: 배치, 판정 집계, 제안·확정 등급, 샘플링 검사 결과(검사 여부, 불량 플레이크 비율, 입력 시각)
  - `setpoints`: 보낸 목표값과 장치 적용/거부 결과
  - `decisions`: 작업자 결정(AI 제안 승인 / AI 제안 수정 후 전송 / 수동 수정 / 세척수 교체 지시)과 그때의 AI 제안. 예전 기록에는 "추천 승인"도 있다.
  - `ai_proposals`: AI 제안 기록 (아래 참고)
  - `batch_summaries`: 배치 종료 시 요약. InfluxDB 3 Core는 긴 기간 조회에 제약이 있어서 따로 저장한다.
  - `bottles`: 카메라 판정 프로그램의 병별 판정 (점수, 프레임 수, 판정 바뀜, 헷갈림 이유). 같은 `bottle_id`가 두 번 오면 한 번만 집계한다.
  - `images`: 학습용 사진 목록 (찍은 시각, 배치, 저장 이유, 병 번호, 파일 경로, 모델, 사진 속 검출 결과)
- **사진 파일 (`data/images/날짜/`)**: 사진은 DB에 넣지 않고 파일로 저장하며, `images` 표에 경로를 적는다.

학습용 사진은 아래 API로 꺼낼 수 있다. 재학습할 때 `reason`(주기 / 신뢰도 낮음 / 판정 바뀜 / 신뢰도 낮음+판정 바뀜)으로 골라 쓰면 된다.

| API | 내용 |
|---|---|
| `GET /api/images?batch_id=&reason=&limit=` | 사진 목록 (최근 것부터, `detections`에 사진 속 병 박스·점수) |
| `GET /api/images/{image_id}/file` | 사진 파일 (JPEG) |
| `GET /api/bottles?batch_id=&limit=` | 병별 판정 |
| `POST /api/images` | 사진 올리기 (카메라 판정 프로그램이 사용, 같은 `image_id`는 한 번만 저장) |

### 샘플링 검사 결과 (불량 플레이크 비율)

세척 결과는 배치가 끝난 뒤 일부 배치만 샘플링 검사해서 알 수 있다. 그래서 배치마다 세척 조건(이력 CSV의 적용 조건·평균값)과 함께 검사 결과를 나중에 채워 넣는다.

- 이력 CSV 맨 끝 두 열이 "검사 여부"(`예` / `아니오`)와 "불량 플레이크 비율(%)"(0~100)이다.
- 엑셀에서 고친 뒤 "CSV UTF-8"이나 "CSV"로 저장해서 올린다 (.xlsx는 받지 않음). 엑셀 백분율 서식(`3.50%`)도 읽는다.
- 올리면 "배치" 열로 행을 찾아 **이 두 열만** DB에 반영한다. 다른 열은 고쳐도 반영되지 않는다.
- 한 줄이라도 잘못되면(없는 배치, 종료 전 배치, 범위 밖 값, 같은 배치 두 번 등) 아무것도 반영하지 않고 잘못된 줄을 보여 준다.
- 결과가 이미 있는 배치가 CSV에 `아니오`로 되어 있으면 오류로 막는다. 결과를 넣기 전에 내보낸 CSV를 다시 올려서 결과가 지워지는 일을 막기 위해서다. 결과를 지우려면 "검사 여부"에 `삭제`를 적는다.
- 값이 그대로인 배치는 입력 시각(`inspected_at`)을 바꾸지 않는다.

| API | 내용 |
|---|---|
| `GET /api/history.csv` | 이력 CSV 내보내기 (UTF-8 BOM, 엑셀에서 바로 열림) |
| `POST /api/history/inspections` | 검사 결과 CSV 올리기 (form 필드 `file`) |

### AI 세척 조건 제안

`server/ai.py`가 Claude API(모델 `claude-opus-5-5`)에 지금 배치 정보를 보내고, 정해진 형식(농도, 온도, 시간, 요약, 근거, 참고 배치, 예상, 주의점, 세척수 교체 권장)으로 답을 받는다.

- **부르는 때**: 등급 확정 / 세척 중 새 경고(탁도 초과, 약품 소모 과다, 배치당 종류별 한 번) / 작업자가 "다시 제안 받기"를 누를 때.
- **보내는 자료**: 지금 배치(카메라 판정 수, 오염 비율, 등급, 메모), 세척수 센서 값, 세척 진행 상태(적용 중 목표값, 지난 시간, 남은 시간, 약품 감소 속도), 현재 경고, 레시피, 안전 한계, 그리고 **검사 결과가 있는 지난 배치 최대 100개**(적용 조건, 평균값, 불량 플레이크 비율). 검사 결과가 적을수록 레시피에 가깝게 제안하도록 지시해 두었다.
- **안전**: 제안 값은 화면 단위(농도 0.1%, 온도·시간 1)로 반올림한 뒤 안전 한계를 검사한다. 한계 밖이면 승인 버튼이 잠긴다. 승인할 때 한 번 더 검사하고, 장치도 따로 검사한다.
- **자동 적용 없음**: AI 제안은 작업자가 승인해야만 장치로 간다.
- **기록**: 모든 제안이 `ai_proposals`에 남는다 (보낸 자료 전체, 응답 전체, 모델, 걸린 시간, 토큰 수, 상태). 나중에 검사 결과와 비교해 AI 제안이 맞았는지 볼 수 있다.
  상태는 요청 중 / 제안됨 / 한계 밖 / 오류 / 승인 / 수정 후 전송 / 대체됨(새 제안이 옴) / 미사용(결정 없이 배치 종료)이다.
- **요금**: 호출할 때마다 토큰 수만큼 요금이 나간다 (Claude Opus 5.5 기준 입력 100만 토큰당 4달러, 출력 100만 토큰당 20달러).
  2026-12-16 시험에서는 한 번에 입력 약 3,200~3,600, 출력 약 1,000~1,100 토큰으로 **1회 약 0.03~0.04달러**, 응답은 11~12초였다. 검사 결과가 있는 지난 배치가 쌓일수록 입력이 늘어난다.
  실제 사용량은 `ai_proposals`의 `input_tokens`, `output_tokens`로 확인한다.

| API | 내용 |
|---|---|
| `POST /api/ai/propose` | AI 제안 다시 받기 (`{"request": "요청 문장"}`, 없어도 됨). 결과는 WebSocket `ai` 메시지로 온다 |
| `POST /api/ai/approve` | 제안 승인 → 장치로 전송 (`{"proposal_id": 번호}`) |
| `GET /api/ai/proposals?batch_id=&limit=&include_context=` | 제안 기록 (최근 순, `include_context=true`면 보낸 자료 포함) |

예전 버전에서 만든 `data\petwash.db`도 그대로 쓸 수 있다. 서버가 시작할 때 없는 칸(검사 결과 칸)과 표(`ai_proposals`)를 추가한다.

처음부터 다시 시작하려면 서버를 끄고 `data\petwash.db`와 `data\images\`를 지운다.

## 8. 라즈베리파이로 옮길 때

**현재 수조 A 실측 시연**은 [Pi 센서 실행 안내](pi_sensor/README.md)를 따른다. SEN0189(A0), Grove 초음파(D5), DS18B20(GPIO4)의 실측값을 `petwash/sensor/wash`로 발행한다. 서버에서 InfluxDB에 저장하고 대시보드에서 상대 탁도·초음파 거리·수위·수온을 표시한다.

대시보드의 **수조 A 약품 투입 기록**에서 최대 수위에 해당하는 실측 부피(mL)와 약품 1회분(mL)을 저장한다. 작업자가 실제로 약품을 넣을 때마다 1회씩 기록한다. **추정 약품 농도(% v/v) = 누적 투입 부피 ÷ 현재 용액 부피 × 100**이다. 현재 용액 부피는 최대 수위 부피와 수위 비율을 선형으로 곱해 추정한다. 컵 단면적이 높이에 따라 달라지면 근사 오차가 생긴다. 균일하게 섞였고 약품이 소비되거나 빠져나가지 않았다고 가정하며, 물을 교체한 뒤에는 투입 기록을 초기화한다.

### 전체 제어 장치로 확장할 때

`device/sensors.py`의 인터페이스를 실제 하드웨어 클래스로 구현하고, `simulator.py`에서 `SimulatedWashTank`·`SimulatedCamera` 대신 그 클래스를 쓰면 된다. 통신과 로컬 제어 코드는 그대로 쓸 수 있다.

- `SensorReader.read()`: 전도도 센서 + ADS1115(농도), DS18B20(온도), HX711 로드셀(수위), 탁도 센서
- `Actuators.set_pump()` / `set_heater()`: GPIO 릴레이
- `CameraReader.classify()`: Intel RealSense + 분류 모델. 실제 카메라 판정은 별도 프로그램 `device/camera_client.py`가 맡고, 시뮬레이터는 `--real-camera`로 그 판정을 받아 쓴다.

서버나 네트워크가 끊겨도 장치는 마지막 목표값과 안전 한계 안에서 계속 제어한다. 다만 지금은 목표값을 메모리에만 들고 있어서, 장치가 재부팅되면 목표값이 사라진다.

## 9. 알려진 한계

- **안전 한계 이중 관리**: `config/recipes.yaml`과 `device/controller.py` 두 곳에 같은 값이 있다. 웹 설정 화면에서는 바꿀 수 없고, 바꿀 때는 두 곳을 함께 수정해야 한다.
- **농도 감소 속도**: 서버 메모리에서 최근 10분 데이터로 계산하므로, 서버를 재시작하면 2분 정도 "판단 보류"가 된다.
- **가동 시간 근사**: 약품 투입·히터 가동 시간은 "켜져 있던 측정 수 × 2초"로 계산한 근사값이다.
- **시뮬레이터 재시작**: 시뮬레이터를 다시 켜면 진행 중이던 세척 상태가 사라진다. 서버의 배치는 그대로 남으므로 수동 조절로 목표값을 다시 보내면 이어서 세척한다 (이미 승인한 AI 제안은 다시 승인할 수 없다). 숨겨진 오염도도 사라져서 탁도가 오르지 않는다.
- **10배 가속 중 데이터 양**: 센서 값이 초당 5건씩 쌓인다. 10분 가속하면 InfluxDB에 약 3,000건이 쌓이는데, 시연 용도로는 문제없는 양이다.
- **보안**: 로그인·권한 기능이 없다. 수업용 로컬 프로토타입 전제다.
- **AI 제안**: 인터넷이 필요하고 한 번에 10~30초 걸린다. 검사 결과가 쌓이기 전에는 근거가 레시피뿐이라 제안의 의미가 크지 않다.
  AI 응답을 기다리는 중에 서버를 끄면 그 요청은 "오류"로 남는다. 지난 배치 자료가 100개를 넘으면 최근 100개만 보낸다.
- **카메라 추적 전제**: 병끼리 겹치지 않고 연속 영상(초당 10장 이상)일 때를 전제로 한 단순 추적이다.
  AI Hub 사진처럼 병이 쌓여 있거나 프레임이 띄엄띄엄이면 다른 병이 같은 병으로 이어져 "판정 바뀜"이 많이 나온다.
- **브로커가 끊겼을 때의 판정**: MQTT 브로커에 연결되지 않은 동안의 병 판정은 보내지 않고 버린다 (지난 판정은 즉시 제어에 쓸모가 없음). 종료할 때 버린 개수를 로그에 남긴다.
- **사진 용량**: 학습용 사진은 지우지 않고 계속 쌓인다 (1장 약 0.3~0.7MB). 오래 돌리면 `data\images\`를 따로 옮기거나 정리해야 한다.
