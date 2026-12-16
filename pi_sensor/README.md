# PETWASH 라즈베리파이 센서 수집기

## 수조 A 단일 수조 시연

현재 실측 시연은 수조 A 한 개를 사용한다. Pi에서 SEN0189(A0), Grove 초음파(D5), DS18B20(GPIO4)를 읽고, 메인 PC의 MQTT 브로커로 `petwash/sensor/wash`에 발행한다. 노트북에서 FastAPI·InfluxDB·웹 대시보드를 실행한다.

Pi의 수집기 가상환경에 이 폴더의 `requirements.txt`를 설치한 뒤 프로젝트 루트에서 실행한다. `BROKER_IP`는 메인 PC의 LAN 주소로 바꾼다.

```bash
test -c /dev/i2c-1 || sudo dtoverlay i2c1
python -m pi_sensor.tank_a_publish --host BROKER_IP --port 1883 --continuous --empty-cm 12.73 --full-cm 3.75
```

수위 기준인 12.73 cm와 3.75 cm는 시연 장착 상태에서 정한 임시 보정값이다. 탁도는 맑은 물 ADC 2440~2450을 상대 지표 0%로 두고, 2440보다 낮아진 비율을 `turbidity_pct`로 발행한다. FastAPI는 실측 데이터를 InfluxDB의 `wash_tank_sensor`에 저장하고 대시보드에 즉시 표시한다. 아래 A/B 설정은 기존 검증 경로를 재현할 때 사용한다.

라즈베리파이 한 대에서 수조 A/B의 수온, 탁도 ADC 원시값, 수위를 읽는다. 메인 PC의 기존 브로커에 MQTT QoS 1로 수조별 한 건씩 보낸다. 기본 모드는 mock이다.

## Windows에서 확인

저장소 루트의 PowerShell에서 실행한다. 작업 PC에 이미 만든 루트 `.venv`를 사용할 수 있다.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r pi_sensor/requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m pi_sensor.collect --mode mock --stdout --once
```

팀 Mosquitto와 InfluxDB 3 Core를 실행한다. 루트 `.env.example`을 참고해 FastAPI의 MQTT 주소, InfluxDB 주소와 토큰을 설정한다. `pi_sensor/.env`로 복사할 예제는 `pi_sensor/.env.example`이며, 같은 PC에서 실행할 때 수집기 브로커 주소 기본값은 `127.0.0.1:1883`이다. 환경변수가 각 파일의 설정값보다 우선한다.

```powershell
# 터미널 1
.\.venv\Scripts\python.exe -m uvicorn server.main:app --port 8000
# 터미널 2
.\.venv\Scripts\python.exe -m pi_sensor.collect --mode mock
```

`http://127.0.0.1:8000`의 **수조 A/B 센서** 표에서 가상 행을 확인한다. `/api/state`의 `tank_readings`에도 같은 데이터가 들어온다. InfluxDB에서는 아래 SQL로 확인한다.

```sql
SELECT time, tank_id, source, temp_c, turbidity_raw, level_pct
FROM wash_tank_sensor ORDER BY time DESC LIMIT 20;
```

## 메인 PC 연동

팀 `main`의 기준 커밋은 `f354a85`, 비교한 `gss1225-patch-1`은 `de035bb`다. 두 브랜치의 기존 수신 경로는 단일 수조 상태를 갱신하고 농도, NTU, 펌프·히터 값을 요구한다. 이 폴더의 서버는 `petwash/sensor/wash`의 새 계약을 처리하고 기존 시뮬레이터 메시지도 계속 처리한다. 메인 PC에서는 이 로컬 저장소의 서버와 `web`을 함께 사용한다.

```json
{"tank_id":"A","temp_c":22.4,"turbidity_raw":2510,"level_pct":68.5,"ts":"2026-12-04T01:00:00+00:00","source":"mock"}
```

- `source`는 `mock` 또는 `real`이며 InfluxDB `wash_tank_sensor`에서 `tank_id`와 함께 태그로 저장한다. `turbidity_raw`는 0–4095 ADC 카운트다. `level_pct`는 보정한 높이 비율이다.
- 최신 수조 표는 측정 시각을 기준으로 갱신한다. 늦게 도착한 유효 데이터는 InfluxDB 이력에 저장한다.
- 실패한 필드는 JSON `null`로 표시하고 InfluxDB 기록 시 해당 필드를 생략한다. 전부 실패하면 대시보드에는 결측이 표시되고 InfluxDB 행은 생성되지 않는다. 계속 실행 중 브로커가 끊기면 Paho가 자동 재접속한다. 오프라인 동안 새로 측정한 값은 건너뛴다.
- 기존 `wash_sensor`에는 시뮬레이터의 농도·NTU가 저장된다. 배치·설정·승인 이력과 하트비트는 기존 경로를 사용한다. 새 수조 데이터는 수조 표와 InfluxDB에서 확인하며, 기존 농도 기반 추천에 넣지 않는다.
- Pi 접속 전에 팀 Mosquitto가 메인 PC의 사설 LAN 인터페이스에서 접근 가능한지 확인한다. Pi의 `MQTT_HOST`에는 메인 PC의 LAN IP를 넣고, 인증을 쓰는 브로커면 수집기 설정에 해당 계정을 지정한다. 이 수집기는 센서 토픽 발행만 수행한다.

## SSH/SCP 배포

현재 작업 PC의 `.venv/petwash-pi.tar.gz`에는 수집기 배포 파일이 들어 있다. 코드를 바꿨거나 패키지가 없으면 아래처럼 다시 만든다. 이미 만든 파일을 쓸 때는 `scp .venv/petwash-pi.tar.gz pi@PI_HOST:~/`를 실행한다. `pi@PI_HOST`는 실제 SSH 계정 및 주소로 바꾼다.

```powershell
tar.exe -czf petwash-pi.tar.gz pi_sensor/__init__.py pi_sensor/collect.py pi_sensor/collector.py pi_sensor/publisher.py pi_sensor/sensors.py pi_sensor/bench.py pi_sensor/requirements.txt pi_sensor/.env.example pi_sensor/install.sh pi_sensor/run.sh
scp petwash-pi.tar.gz pi@PI_HOST:~/
ssh pi@PI_HOST
```

Pi에서 실행한다. 먼저 `python3 --version`으로 기존 런타임을 확인한다.

```bash
mkdir -p ~/petwash-pi
tar -xzf ~/petwash-pi.tar.gz -C ~/petwash-pi
cd ~/petwash-pi
python3 --version
bash pi_sensor/install.sh
bash pi_sensor/run.sh --mode mock --stdout --once
nano pi_sensor/.env
```

`install.sh`는 현재 Python으로 Pi 안에 새 가상환경을 만들고 고정 의존성을 설치한다. Python 3.7에서는 Paho가 쓰는 `typing-extensions`도 3.7 호환 버전으로 고정한다. `venv`가 없으면 기존 Buster에 맞는 `python3-venv`가 필요하다. RPi.GPIO 휠을 받지 못하면 `python3-dev`와 `build-essential`이 설치되어 있는지 확인한다. Buster 저장소나 PyPI 접속이 실패하면 먼저 현장의 저장소·인증서 상태를 확인한다. 스크립트는 APT 변경, Python 버전 변경, 자동 재부팅을 수행하지 않는다.

## 배선표와 현장 확인

아래는 **제안 배선**이다. 전원을 끈 뒤 센서와 HAT 리비전 및 실크를 대조한다. Grove Base Hat for Raspberry Pi의 입력 전압 상한은 3.3 V이며, 모든 센서 GND를 공통으로 연결한다.

| 수조     | 센서         | 제안 신호                            | 전원 및 연결                                                                            |
| -------- | ------------ | ------------------------------------ | --------------------------------------------------------------------------------------- |
| A/B 공통 | DS18B20 2개  | DAT 두 개를 BCM4 (물리 7번)에 병렬   | VCC 3.3 V(물리 1번 또는 17번), 공통 GND. DAT–3.3 V 사이에 버스 전체 기준 약 4.7 kΩ 풀업 |
| A        | SEN0189      | AO → 분압 → Grove A0의 첫 신호(ADC0) | 어댑터는 Pi 5 V(물리 2번 또는 4번)와 GND. A 모드 사용                                   |
| B        | SEN0189      | AO → 분압 → Grove A2의 첫 신호(ADC2) | A와 동일한 별도 분압 회로 사용                                                          |
| A        | Grove 초음파 | D5의 SIG, BCM5(물리 29번)            | 3.3 V 동작을 확인한 Grove 단일 SIG 모델                                                 |
| B        | Grove 초음파 | D16의 SIG, BCM16(물리 36번)          | A와 동일                                                                                |

1. **DS18B20** — SEN050007 판매 자료에 DAT/VCC/GND가 표기되어 있다. 보드 커넥터 순서와 색상, 내장 풀업 여부는 실물을 확인한다. 터미널 보드 두 개에 풀업이 있으면 병렬 합성되므로 중복 연결 전에 확인한다. 외부 전원 3.3 V 방식으로 연결한다.
2. **SEN0189** — 제조사 AO 명시 범위는 최대 4.5 V다. 전원을 제외한 센서 신호에 10 kΩ 직렬, HAT 입력점에서 GND로 15 kΩ 저항을 넣는다. 이때 AO 4.5 V는 약 2.70 V, AO 5 V는 약 3.00 V다. HAT에 꽂기 전 멀티미터로 분압점이 3.3 V 이하인지 확인한다. 센서 5 V를 Grove VCC나 입력에 연결하지 않는다. A0/A2 소켓의 첫 번째 ADC 신호 및 HAT I²C 주소 `0x04` 또는 `0x08`은 실물을 확인한다. 제어 PCB와 커넥터는 물 밖에 둔다.
3. **초음파** — 단일 SIG 단자를 사용하는 Seeed Grove Ultrasonic Ranger V2 계열(3.3 V 호환)을 가정했다. 모델과 전압이 다르면 먼저 확인한다. 명시 범위는 2–350 cm이며 제조사는 매끈한 넓은 표적을 요구한다. 컵은 표적 면적 조건을 벗어나므로 물 표면 반사, 벽 반사, 센서 사각거리, Linux GPIO 타이밍을 실측으로 확인한다. 센서를 물 표면에 수직으로 고정하고 두 수조를 순차 측정한다. 값이 출렁이거나 타임아웃되면 설치 높이와 표적 조건을 먼저 확인한다.

Pi에서 `sudo raspi-config`의 Interface Options에서 I2C와 1-Wire를 활성화한다. Buster 기본 BCM4 설정 또는 기존 `/boot/config.txt`의 `dtoverlay=w1-gpio` 핀을 확인하고 재부팅한다. 일반 사용자에서 `/dev/i2c-1`과 GPIO 사용 권한을 확인한다.

```bash
ls /sys/bus/w1/devices/28-*
ls -l /dev/i2c-1 /dev/gpiomem
i2cdetect -y 1                  # i2c-tools가 설치되어 있을 때
```

한 프로브를 따뜻하게 해 A/B ROM ID를 식별하고 `.env`의 `A_W1_ID`, `B_W1_ID`에 기록한다. HAT 주소를 `ADC_ADDRESS`에 기록한다. 다음 점검은 센서 하나만 읽으며 MQTT 연결 없이 실행된다.

```bash
for tank in A B; do
  bash pi_sensor/run.sh --probe temperature --tank "$tank" --samples 3
  bash pi_sensor/run.sh --probe turbidity   --tank "$tank" --samples 3
  bash pi_sensor/run.sh --probe distance    --tank "$tank" --samples 5
done
```

온도는 기준 온도계로, 탁도는 맑은 물과 상대적으로 탁한 물로, 초음파는 자로 잰 거리와 비교한다. 각 컵에서 수위 0% 기준까지의 거리와 100% 기준까지의 거리(cm)를 재어 `A/B_EMPTY_CM`, `A/B_FULL_CM`에 입력한다. `2 ≤ FULL_CM < EMPTY_CM ≤ 350`이어야 한다. 수위는 `(EMPTY_CM - 현재 거리) / (EMPTY_CM - FULL_CM) × 100`을 0–100%로 제한한 값이다. 거리 반복 측정이 불안정하면 실측 수위를 사용하기 전에 장착과 대상 조건을 다시 확인한다.

```bash
bash pi_sensor/run.sh --mode real --stdout --once
bash pi_sensor/run.sh --mode real --once
bash pi_sensor/run.sh --mode real
```

첫 명령으로 결측·A/B 매핑을 확인한다. 두 번째 명령으로 두 MQTT 발행의 브로커 응답을 확인하고 메인 PC에서 실측 A/B 행과 InfluxDB 저장을 확인한다. 센서 결측이 있는 `--once` 실행은 두 수조의 데이터를 각각 출력 또는 발행한 뒤 종료 코드 1을 반환한다. 세 번째 명령은 연속 수집이다.

## 로컬 검증 결과

- 단위 테스트 7건에서 A/B JSON 계약, 결측 처리, 데이터 검증, 온도·수위 계산, ADC 레지스터와 범위, 늦은 샘플 처리, 실측 1회 실행의 종료 코드를 확인했다.
- Windows의 Python 3.7.3 수집기에서 MQTT로 A/B를 발행했다. 로컬 MQTT 브로커와 팀 FastAPI 앱을 거쳐 WebSocket으로 들어온 두 수조를 확인했고, InfluxDB 3 Core에서 SQL로 두 수조의 가상 기록을 조회했다.
- 로컬 브로커 재시작 후 수집기와 서버가 재접속해 A/B 수신을 재개했다. 기존 시뮬레이터의 센서 이력 API와 SQLite 초기화도 확인했다.
- 별도 프로필의 헤드리스 Chrome에서 실측 A/B의 수신 대기 행과 가상 A/B의 ADC 원시값 표시를 확인했다.
- Pi에서의 설치, 실물 GPIO, 프로브와 HAT 핀 확인, 컵 수위 교정, 현장 LAN 연결은 SSH 접속 후 확인한다.

## 실습실 D5·A0 단독 테스트

실습실 Pi의 `~/petwash-bench`에는 MQTT 없이 D5 거리와 A0 원시값을 출력하는 코드가 있다. 시스템에 이미 설치된 `RPi.GPIO`와 `smbus`로 동작한다. I²C는 현재 부팅 세션에만 열었으므로 재부팅하면 `/dev/i2c-1` 확인이 필요하다.

```bash
cd ~/petwash-bench
python3 -m pi_sensor.bench --samples 8 --interval 0.5
# A0/GND 전압 실측 후 두 센서 연속 출력
python3 -m pi_sensor.bench --adc-address 0x04
```

12월 4일에 D5 거리 8회(45.86–46.30 cm)와 HAT I²C `0x04` 응답을 확인했다. 거리는 기준 자와 비교하기 전의 센서 표시값이다. 실습실의 10 kΩ 두 개를 직렬 분압에 쓰면 중간점은 AO의 절반이다. A0 연결과 읽기 전에는 실제 분압점 전압을 확인한다.

## 근거

- 팀 토픽과 하드웨어 구성. [PETWASH GitHub](https://github.com/JAEJAE2Ya/PETWASH) · [FigJam V4](https://www.figma.com/board/wZ7ASDXXwyHRDPSxY8mjEC?node-id=25-486)
- 1-Wire 배선과 인터페이스. [Analog Devices DS18B20](https://www.analog.com/en/products/ds18b20.html) · [Raspberry Pi 인터페이스 설정](https://www.raspberrypi.com/documentation/computers/configuration.html) · [SEN050007 판매 자료](https://www.devicemart.co.kr/goods/view?no=1287129)
- I²C 주소, 디지털 포트, ADC와 센서 전압. [Seeed Grove Base Hat](https://wiki.seeedstudio.com/Grove_Base_Hat_for_Raspberry_Pi/) · [Seeed ADC 레지스터](https://seeed-studio.github.io/grove.py/_modules/grove/adc.html) · [DFRobot SEN0189](https://wiki.dfrobot.com/sen0189) · [Seeed Ultrasonic Ranger](https://wiki.seeedstudio.com/Grove-Ultrasonic_Ranger/)
- MQTT 라이브러리의 Python 지원. [Paho MQTT 2.1.0](https://pypi.org/project/paho-mqtt/2.1.0/)
