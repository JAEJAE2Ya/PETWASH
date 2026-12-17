# PETWASH

폐페트병 세척 공정 지능화 관리 시스템.

"지능형공정데이터관리" 팀 프로젝트 프로토타입.
분쇄 전 카메라 판정으로 배치(묶음)의 오염 비율과 등급을 정하고, 등급별 세척 조건(약품 농도·온도·시간)을 작업자가 "적용" 버튼 하나로 장치에 보내는 웹 관리 시스템이다.
카메라가 볼 수 없는 원료 특이사항(예: 병 안쪽 잔여물)은 작업자가 적으면 AI(Claude)가 조건 조정을 추천하고, 적용 여부는 작업자가 정한다.
깨끗한 배치는 세척 자원을 덜 쓰고, 더러운 배치는 충분히 씻어서 플레이크 품질 편차를 줄이는 것이 목표다.

화면 맨 위의 **시뮬레이션 / 실측** 탭으로 두 가지 운전을 오간다.
- **시뮬레이션**: 장치 시뮬레이터의 값으로 동작하고, 배치를 시작하면 시뮬레이터가 랜덤 오염 비율로 병 100개를 판정한다.
- **실측**: 라즈베리파이 수조 A 센서(수온·탁도·초음파 수위)와 실제 카메라 판정 프로그램의 판정을 쓴다.

```
[장치/시뮬레이터] --MQTT--> [Mosquitto] --MQTT--> [FastAPI 서버] --WebSocket--> [웹 브라우저]
   센서·카메라·상태                                  │  ├─ InfluxDB 3 (센서 값, 카메라 판정)
   ← 목표값(setpoint)                                │  ├─ SQLite (배치, 목표값·결정 이력, 배치 요약, AI 제안, 병 판정, 사진 목록)
                                                     │  ├─ data/images/ (학습용 사진 파일)
                                                     │  └─ Claude API (세척 조건 제안, 인터넷 필요)
[카메라 판정 프로그램] --MQTT 병 판정--> [Mosquitto]   │
   device/camera_client.py --HTTP 학습용 사진-------->┘
[라즈베리파이 수조 센서] --MQTT 수온·탁도·수위--> [Mosquitto]
   pi_sensor/tank_a_publish.py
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

### 서버 PC (터미널 3개, 각각 PET 폴더에서)

**터미널 1: InfluxDB** (설치 폴더와 데이터 폴더는 각자 환경에 맞게)

```powershell
.\influxdb3.exe serve --node-id node01 --object-store file --data-dir C:\tools\influxdb3\data --http-bind 127.0.0.1:8181
```

**터미널 2: 서버** (다른 기기가 접속하지 않고 이 PC에서만 볼 때는 `--host 0.0.0.0`을 빼도 된다)

```powershell
.\.venv\Scripts\python.exe -m uvicorn server.main:app --host 0.0.0.0 --port 8000
```

**터미널 3: 장치 시뮬레이터** (배치 시작·종료와 세척 제어를 맡는다. 실측 시연 때도 켜 둔다)

```powershell
.\.venv\Scripts\python.exe -m device.simulator
```

브라우저에서 http://localhost:8000 을 연다. 종료는 각 터미널에서 Ctrl+C.

배치의 병 판정 방식은 **배치를 시작할 때 고른 탭**으로 정해진다. 시뮬레이션 탭에서 시작하면 시뮬레이터의 랜덤 판정을, 실측 탭에서 시작하면 실제 카메라 판정만 센다 (서로 섞이지 않는다).
진행 중인 배치는 한 번에 하나다. 시작한 뒤 탭을 바꿔도 그 배치의 판정 방식은 그대로다.

### 다른 기기(카메라 노트북, 라즈베리파이)와 연결할 때

모든 기기가 같은 Wi-Fi(또는 핫스팟)에 있어야 한다. 학교 Wi-Fi처럼 기기끼리 통신을 막는 네트워크에서는 휴대폰 핫스팟을 쓴다.

1. 서버 PC의 IP를 확인한다 (`ipconfig`의 Wi-Fi IPv4 주소). 아래 `서버IP` 자리에 쓴다.
2. Mosquitto가 네트워크에서 접속을 받도록, Mosquitto 설치 폴더의 `mosquitto.conf` 맨 아래에 두 줄을 넣고 **관리자 PowerShell**에서 `Restart-Service mosquitto`를 실행한다.
   ```
   listener 1883 0.0.0.0
   allow_anonymous true
   ```
3. **관리자 PowerShell**에서 방화벽을 연다.
   ```powershell
   New-NetFirewallRule -DisplayName "PETWASH MQTT" -Direction Inbound -Protocol TCP -LocalPort 1883 -Action Allow
   New-NetFirewallRule -DisplayName "PETWASH Server" -Direction Inbound -Protocol TCP -LocalPort 8000 -Action Allow
   ```
4. 확인: `Get-NetTCPConnection -LocalPort 1883 -State Listen`의 LocalAddress가 `0.0.0.0`이면 된다.

비밀번호 없이 여는 설정이므로 시연이 끝나면 `mosquitto.conf`에 넣은 두 줄과 방화벽 규칙을 지운다.

### 카메라 노트북: 카메라 판정 프로그램

`.env`에 서버 주소와 모델 경로를 넣는다 (`\`는 `/`로).

```
MQTT_HOST=서버IP
SERVER_URL=http://서버IP:8000
CAMERA_MODEL=C:/.../yolov7_tiny_pet.xml
```

`--source 0`은 첫 번째 카메라, `realsense`는 Intel RealSense.

```powershell
.\.venv\Scripts\python.exe -m device.camera_client --source realsense
```

판정 화면 왼쪽 위에 `MQTT OK`가 뜨면 연결된 것이다. 판정 프로그램은 서버에서 진행 중인 배치를 받아 오고, 이후 배치 시작·종료 명령을 따라간다. 판정 화면에서 q 또는 Esc로 끝낸다.
서버나 시뮬레이터를 다시 켜도 카메라 프로그램은 다시 켤 필요가 없다 (MQTT 브로커에 연결되어 있으므로).

### 라즈베리파이: 수조 A 센서

자세한 설치는 [Pi 센서 실행 안내](pi_sensor/README.md)를 따른다. 프로젝트 루트에서 실행한다. 수위 보정값(12.73, 3.75)은 시연 장착 상태에서 잰 값이다.

```bash
test -c /dev/i2c-1 || sudo dtoverlay i2c1
python -m pi_sensor.tank_a_publish --host 서버IP --port 1883 --continuous --empty-cm 12.73 --full-cm 3.75
```

웹 화면의 **실측** 탭에서 "수조 A 실측 데이터를 기다리는 중" 경고가 사라지고 수온·탁도·수위가 바뀌면 연결된 것이다.

### 카메라 판정 프로그램 옵션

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

화면은 High Performance HMI 원칙을 따른다. 바탕과 정상 상태는 회색조로 두고, 색은 주의(주황)와 이상(빨강)에만 쓴다. 입체 효과·그림자·장식은 쓰지 않는다.
숫자키 1~5로 화면을 이동할 수 있다. 글꼴은 윈도우 기본 글꼴(맑은 고딕)이라 인터넷 없이도 같은 모양으로 보인다.

0. **테스트용 가속** (시뮬레이션 탭): 실제 공정은 세척에 10~20분이 걸리므로, 발표·테스트 때는 대시보드 위쪽의 "(테스트) 10배 가속"을 누른다.
   시뮬레이터 안의 시간(가열, 약품 소모, 탁도, 세척 타이머, 카메라 판정)이 10배 빠르게 흘러 세척 12분이 약 72초에 끝난다.
   시뮬레이터를 다시 켜면 항상 실제 시간(1배)으로 시작한다.
1. **탭 고르기**: 맨 위에서 **시뮬레이션** 또는 **실측**을 고른다. 대시보드는 고른 모드의 데이터만 보여 준다 (브라우저가 기억한다).
   - 시뮬레이션: 약품 농도, 온도, 탁도(NTU), 수위, 펌프, 가열장치
   - 실측: 추정 약품 농도, 수온, 탁도(NTU, 상대 탁도 환산), 수위와 수면 거리, 초음파 수위 그래프, **수조 A 약품 투입 기록**
2. **배치 관리**: 메모를 입력하고 "새 배치 만들기" → 목록에서 "시작". 진행 중 배치 정보에 "병 판정: 시뮬레이션 / 실제 카메라"가 표시된다.
   시뮬레이션 배치는 시뮬레이터가 약 30초 동안 병 100개 판정을 보낸다. 실측 배치는 카메라 앞을 지나가는 병이 판정선을 넘을 때마다 센다.
   오염 비율과 제안 등급(근거 포함)이 실시간으로 바뀐다. 최종 등급을 고르고 "등급 확정".
3. **세척 제어 → 세척 조건 적용**: 확정 등급의 레시피(농도·온도·시간)가 나온다. **"적용"**을 누르면 장치로 가고, 적용되면 "✓ 장치에 적용됨"으로 바뀐다. 대시보드 그래프에 목표 점선이 생긴다.
4. **세척 제어 → 특이사항** (필요할 때만): 카메라가 못 보는 원료 정보를 적고 "추천 받기"를 누른다. 예: "우유·커피 음료 병이 많아 안쪽에 잔여물이 남아 있음".
   AI가 레시피를 기준으로 조정한 값과 근거 1~2줄을 보여 준다. "이 값으로 적용" 또는 "고쳐서 보내기"(수동 조절 슬라이더로) 중에 고른다.
5. **점검 항목**은 장치에 적용한 목표값과 센서 값을 비교한다 (정상은 회색, 주의는 주황, 이상은 빨강).
   등급을 실제보다 낮게 확정하면 2~3분 뒤 "예상보다 오염이 심함, 세척 조건 상향 검토"가 뜬다 (약품이 기대보다 빨리 소모되기 때문).
   탁도가 기준을 넘으면 "세척수 교체 권장"이 뜨고, "세척수 교체 지시"로 새 물로 바꿀 수 있다.
6. 설정한 세척 시간이 끝나면 **배치가 자동으로 종료**되고 요약(평균 농도·온도, 탁도, 약품 투입·가열장치 가동 시간)이 **이력**에 올라간다. 세척 전에 끝낼 때는 배치 관리의 "배치 종료"를 쓴다.
7. **이력**: 각 배치의 "불량 플레이크" 칸에 불량률(%)을 입력하고 저장하면 **품질**(1% 이하 아주 좋음, 2% 이하 좋음, 4% 이하 보통, 7% 이하 나쁨, 그 이상 아주 나쁨)이 표시된다. 입력한 값은 "수정"으로 고칠 수 있다.
   여러 배치를 한꺼번에 넣을 때는 "CSV 내보내기" → 엑셀에서 채움 → "검사 결과 CSV 올리기"를 쓴다 (7장 참고).
8. **설정**에서 레시피와 임계값을 바꾸고 저장하면 등급 제안, 세척 조건 적용, 점검 항목에 바로 반영된다.

**실측 탭의 수조 A 약품 투입 기록**: 최대 수위 부피(mL)와 1회 투입량(mL)을 넣고 "보정값 저장" → 약품을 실제로 넣을 때마다 "약품 1회 투입 기록" → 물을 갈면 "물 교체 후 기록 초기화" (8장 참고).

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
  simulator.py    가짜 장치 (MQTT 통신 + 메인 루프). 배치마다 서버가 알려 준 방식(시뮬레이션 랜덤 판정 / 실제 카메라 판정)을 따른다
  sensors.py      SensorReader / Actuators / CameraReader 인터페이스와 시뮬레이션 구현
  controller.py   로컬 제어 (히스테리시스 on/off + 안전 한계)
  camera_client.py  카메라 판정 프로그램 (YOLOv7 OpenVINO 모델, 추적·판정선, MQTT 전송, 학습용 사진 업로드)
pi_sensor/        라즈베리파이 수조 센서 발행기 (tank_a_publish.py: 수온·상대 탁도·초음파 수위)
web/              index.html, app.js, style.css (빌드 도구 없음, Chart.js CDN)
config/recipes.yaml  등급별 레시피, 임계값, 안전 한계
requirements-camera.txt  카메라 판정 프로그램용 패키지
data/             SQLite 파일, 학습용 사진(images/), 업로드 대기 사진(camera_spool/) (git 제외)
```

## 6. MQTT 토픽 (JSON, 시간은 ISO8601)

| 토픽 | 방향 | 내용 |
|---|---|---|
| `petwash/sensor/wash` | 장치→서버, 2초 | 시뮬레이터: concentration_pct, temp_c, turbidity_ntu, level_pct, pump_on, heater_on / 라즈베리파이: tank_id, source, temp_c, turbidity_pct, level_pct, distance_cm |
| `petwash/camera/result` | 장치→서버, 병마다 | batch_id, label(contaminated/clean), confidence. 카메라 판정 프로그램은 bottle_id, clean_score, contaminated_score, frames(찍힌 프레임 수), flips(판정이 바뀐 횟수), minority_pct, confused(헷갈림 이유), model 도 보낸다 |
| `petwash/control/setpoint` | 서버→장치 | batch_id, target_concentration_pct, target_temp_c, wash_time_min, issued_by, issued_at |
| `petwash/device/status` | 장치→서버, 5초 (하트비트) | state, message, applied(적용 중 목표값), last_command(마지막 명령 적용/거부), remaining_s |
| `petwash/control/batch` | 서버→장치 (**추가**) | batch_id, action: start / stop / replace_water, camera: sim / real (start일 때 병 판정 방식) |
| `petwash/control/sim` | 서버→시뮬레이터 (**추가, 시연용**) | speed: 1 또는 10 |

`petwash/control/batch`는 원래 명세에 없던 토픽이다. 장치가 배치 시작(카메라 판정 시작), 종료(펌프·가열장치 정지), 세척수 교체를 알 수 있도록 추가했다.

`petwash/control/sim`은 시연용 가속 전용이다. 시뮬레이터만 구독하고 실제 장치는 무시한다.
시뮬레이터는 센서 값과 상태에 `time_scale`(배속)을 함께 보낸다. 서버는 이 값으로 농도 감소 속도를 "장치 시간 기준 %p/분"으로 환산하므로, 배속과 상관없이 같은 추천이 나온다.
가속 중에도 제어는 장치 시간 2초 간격으로 한 단계씩 진행되므로 온도·농도 제어 결과는 실제 시간일 때와 같다.

## 7. 데이터 저장

- **InfluxDB (`petwash`)**: `wash_sensor`(시뮬레이터 센서 값), `wash_tank_sensor`(라즈베리파이 수조 센서 값, tank_id·source 태그, 상대 탁도와 환산 NTU 포함), `camera_result`(병 판정, batch_id 태그, 카메라 판정 프로그램이면 bottle_id 필드)
- **SQLite (`data/petwash.db`)**
  - `batches`: 배치, 판정 집계, 제안·확정 등급, 병 판정 방식(`camera_source`: sim / real), 샘플링 검사 결과(검사 여부, 불량 플레이크 비율, 입력 시각)
  - `setpoints`: 보낸 목표값과 장치 적용/거부 결과
  - `decisions`: 작업자 결정(등급 조건 적용 / AI 추천 적용 / AI 추천 수정 후 전송 / 수동 수정 / 세척수 교체 지시)과 그때의 추천 값
  - `tank_a_dosing`: 실측 수조 A의 최대 수위 부피, 1회 투입량, 누적 투입 기록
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

### 세척 조건 적용과 특이사항 AI 추천

기본 흐름은 **확정 등급의 레시피를 작업자가 "적용"으로 보내는 것**이다. AI는 작업자가 특이사항을 적었을 때만 부른다.

- **부르는 때**: 작업자가 특이사항을 적고 "추천 받기"를 누를 때만. 등급 확정이나 경고 때 자동으로 부르지 않는다.
- **추정 방법**: `server/ai.py`가 Claude API(모델 `claude-opus-5-5`)에 지금 배치(오염 비율, 확정 등급, 메모), 세척 중이면 적용 중인 값, 레시피, 안전 한계, **검사 결과가 있는 지난 배치 최대 100개**(적용 조건, 평균값, 불량 플레이크 비율, 품질)를 보낸다. 지시문에는 오염 종류별 세척 원리(접착제는 온도, 기름은 농도와 온도, 흙은 시간 등)를 넣어, 레시피를 기준으로 특이사항에 맞게 조정하게 했다.
- **답 형식**: 농도, 온도, 시간, 요약 1~2문장, 근거 최대 2줄. 센서 상태 보고나 일반적인 주의는 쓰지 않는다 (점검 항목이 따로 보여 준다).
- **안전**: 추천 값은 화면 단위(농도 0.1%, 온도·시간 1)로 반올림한 뒤 안전 한계를 검사한다. 한계 밖이면 적용 버튼이 잠긴다. 적용할 때 한 번 더 검사하고, 장치도 따로 검사한다.
- **자동 적용 없음**: AI 추천은 작업자가 "이 값으로 적용"을 눌러야만 장치로 간다.
- **기록**: 모든 추천이 `ai_proposals`에 남는다 (보낸 자료 전체, 응답 전체, 모델, 걸린 시간, 토큰 수, 상태).
- **요금**: 호출할 때마다 토큰 수만큼 요금이 나간다. 실제 사용량은 `ai_proposals`의 `input_tokens`, `output_tokens`로 확인한다. 2026-12-17 시험에서 응답은 약 4초였다.

| API | 내용 |
|---|---|
| `POST /api/recipe/approve` | 확정 등급의 레시피를 장치로 전송 (세척 조건 적용) |
| `POST /api/ai/propose` | 특이사항으로 AI 추천 받기 (`{"request": "특이사항"}`, 비어 있으면 거절). 결과는 WebSocket `ai` 메시지로 온다 |
| `POST /api/ai/approve` | AI 추천 적용 → 장치로 전송 (`{"proposal_id": 번호}`) |
| `GET /api/ai/proposals?batch_id=&limit=&include_context=` | 추천 기록 (최근 순, `include_context=true`면 보낸 자료 포함) |
| `POST /api/batches/{batch_id}/inspection` | 이력 화면에서 배치 하나의 불량 플레이크 비율 입력 (`{"defect_flake_pct": 숫자}`) |

예전 버전에서 만든 `data\petwash.db`도 그대로 쓸 수 있다. 서버가 시작할 때 없는 칸(검사 결과 칸)과 표(`ai_proposals`)를 추가한다.

처음부터 다시 시작하려면 서버를 끄고 `data\petwash.db`와 `data\images\`를 지운다.

## 8. 라즈베리파이로 옮길 때

**현재 수조 A 실측 시연**은 [Pi 센서 실행 안내](pi_sensor/README.md)를 따른다. SEN0189(A0), Grove 초음파(D5), DS18B20(GPIO4)의 실측값을 `petwash/sensor/wash`로 발행한다. 서버에서 InfluxDB에 저장하고 대시보드 실측 탭에서 탁도·초음파 거리·수위·수온을 표시한다.

**탁도 환산**: 라즈베리파이는 맑은 물을 0%로 둔 상대 탁도(%)를 보낸다. 시뮬레이션과 같은 단위로 보이도록 서버가 **NTU = 상대 탁도(%) × 0.625**로 바꾼다 (상대 탁도 80% = 교체 기준 50 NTU). 표준 탁도액으로 보정한 값이 아닌 근사값이다. 계수는 `.env`의 `TURBIDITY_NTU_PER_PCT`로 바꿀 수 있다.

대시보드의 **수조 A 약품 투입 기록**에서 최대 수위에 해당하는 실측 부피(mL)와 약품 1회분(mL)을 저장한다. 작업자가 실제로 약품을 넣을 때마다 1회씩 기록한다. **추정 약품 농도(% v/v) = 누적 투입 부피 ÷ 현재 용액 부피 × 100**이다. 현재 용액 부피는 최대 수위 부피와 수위 비율을 선형으로 곱해 추정한다. 컵 단면적이 높이에 따라 달라지면 근사 오차가 생긴다. 균일하게 섞였고 약품이 소비되거나 빠져나가지 않았다고 가정하며, 물을 교체한 뒤에는 투입 기록을 초기화한다.

Pi에서는 `pi_sensor.tank_a_publish`를 실행한다. 메인 PC 한 대에서 MQTT 브로커, FastAPI, InfluxDB를 시작하고 Pi 발행기의 MQTT 주소를 메인 PC의 LAN 주소로 지정한다. 발표 화면은 메인 PC에서 열 수 있다. 팀원 PC에서도 볼 때는 FastAPI의 LAN 리스너와 방화벽을 설정한 뒤 같은 네트워크에서 메인 PC 주소로 접속한다.

## 9. 알려진 한계

- **안전 한계 이중 관리**: `config/recipes.yaml`과 `device/controller.py` 두 곳에 같은 값이 있다. 웹 설정 화면에서는 바꿀 수 없고, 바꿀 때는 두 곳을 함께 수정해야 한다.
- **농도 감소 속도**: 서버 메모리에서 최근 10분 데이터로 계산하므로, 서버를 재시작하면 2분 정도 "판단 보류"가 된다.
- **가동 시간 근사**: 약품 투입·가열장치 가동 시간은 "켜져 있던 측정 수 × 2초"로 계산한 근사값이다.
- **시뮬레이터 재시작**: 시뮬레이터를 다시 켜면 진행 중이던 세척 상태가 사라진다. 서버의 배치는 그대로 남으므로 수동 조절로 목표값을 다시 보내면 이어서 세척한다 (이미 승인한 AI 제안은 다시 승인할 수 없다). 숨겨진 오염도도 사라져서 탁도가 오르지 않는다.
- **10배 가속 중 데이터 양**: 센서 값이 초당 5건씩 쌓인다. 10분 가속하면 InfluxDB에 약 3,000건이 쌓이는데, 시연 용도로는 문제없는 양이다.
- **보안**: 로그인·권한 기능이 없다. 수업용 로컬 프로토타입 전제다.
- **AI 추천**: 인터넷이 필요하다. 끊기면 특이사항 추천만 쓸 수 없고 등급 조건 적용은 그대로 된다.
  AI 응답을 기다리는 중에 서버를 끄면 그 요청은 "오류"로 남는다. 지난 배치 자료가 100개를 넘으면 최근 100개만 보낸다.
- **실측 농도·탁도**: 실측 탭의 농도는 약품 투입 기록과 수위로 계산한 추정값이고, 탁도 NTU는 상대 탁도를 비례 환산한 근사값이다.
- **배치는 한 번에 하나**: 시뮬레이션 배치와 실측 배치를 동시에 진행할 수 없다.
- **세척 완료 시 자동 종료**: 장치가 "세척 완료"를 알리면 서버가 배치를 바로 종료한다.
- **카메라 추적 전제**: 병끼리 겹치지 않고 연속 영상(초당 10장 이상)일 때를 전제로 한 단순 추적이다.
  AI Hub 사진처럼 병이 쌓여 있거나 프레임이 띄엄띄엄이면 다른 병이 같은 병으로 이어져 "판정 바뀜"이 많이 나온다.
- **브로커가 끊겼을 때의 판정**: MQTT 브로커에 연결되지 않은 동안의 병 판정은 보내지 않고 버린다 (지난 판정은 즉시 제어에 쓸모가 없음). 종료할 때 버린 개수를 로그에 남긴다.
- **사진 용량**: 학습용 사진은 지우지 않고 계속 쌓인다 (1장 약 0.3~0.7MB). 오래 돌리면 `data\images\`를 따로 옮기거나 정리해야 한다.
