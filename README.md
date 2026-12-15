# Osmo Action Controller

DJI Osmo Action 5 Pro 여러 대(2~6대)를 BLE로 연결해 **녹화를 동시에 시작/종료**하고
**상태(녹화 여부, 배터리, SD 잔량, 온도 등)를 모니터링**하는 데스크톱 앱입니다.
차량 데모·평가 중 주행 환경 녹화용이며, 다른 SW에서 녹화를 요청할 수 있도록 HTTP/WebSocket API를 함께 제공합니다.

프로토콜은 DJI 공식 데모 [dji-sdk/Osmo-GPS-Controller-Demo](https://github.com/dji-sdk/Osmo-GPS-Controller-Demo)의
DJI R SDK 프로토콜(ESP32용 C 코드)을 Python으로 옮긴 것입니다.

## 어떤 문서를 보면 되나요

| 환경 | 문서 | 내용 |
|---|---|---|
| **CAR-PC (Ubuntu 24.04)** | [README_LINUX.md](README_LINUX.md) | 실행 파일 설치, 카메라 등록, 운영, API, 문제 해결 |
| **Windows 노트북의 WSL2** | [README_WSL.md](README_WSL.md) | 소스 실행, 블루투스 USB 넘기기(usbipd), 테스트, CAR-PC용 빌드 |

요약하면: **WSL에서 개발·테스트 → `./packaging/build.sh`로 실행 파일 빌드 → CAR-PC에 설치해 사용**.

## 빠른 확인 (카메라 없이)

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m osmo_ctl app --simulate 4     # 가상 카메라 4대로 앱 + API(:8000)
```

## 기능

| 기능 | 상태 |
|---|---|
| 여러 대 연결, 동시 녹화 시작/종료 (1D03) | 구현, 실기 2대 확인 |
| 상태 모니터링 (1D02/1D06, 2Hz): 녹화/시간, 배터리, SD 잔량, 온도, 모드·해상도 | 구현 |
| 모드 전환 (1D04) | 구현 |
| 녹화 종료 후 자동 슬립, 녹화 요청 시 자동 깨우기(BLE 광고), 25분 주기 재깨우기 | 구현 (실기 검증 필요) |
| 끊김 시 자동 재연결 | 구현 |
| 데스크톱 앱(Qt) + 내장 API, 헤드리스 서버(`serve`) + 웹 대시보드 | 구현 |
| 녹화 세션 로그 (`logs/sessions.jsonl`) | 구현 |
| 녹화 시각 동기화 (GPS 데이터 푸시 0017): PC 시스템 시각 + RTK 위치(유효할 때만)를 카메라에 5Hz 전송, `align`으로 카메라 간 프레임 정렬 | 구현, 실기 3대 확인 |
| 해상도/fps/EIS 직접 설정 | 프로토콜에 없음 → 카메라 Custom Mode에 저장 후 모드 전환으로 대체 |

알아둘 점:

- 카메라 간 실제 녹화 시작은 수백 ms 어긋날 수 있습니다(실측: 명령 전송 편차 0.2 ms, 카메라 응답 0.4~0.7초로 카메라 간 약 0.3초 차이). 프레임 단위 동기가 필요하면 후처리 정렬이 필요합니다.
- 시각 동기화: 카메라 시계는 GPS 푸시로 바뀌지 않고 카메라끼리 수십 초씩 어긋납니다. 대신 카메라는 받은 시각/위치를 영상 프레임마다
  `djmd` 메타데이터에 저장하므로, 매 정각 초에 PC 시각을 보내면 영상끼리 프레임 단위(편차 ~8ms)로 맞출 수 있습니다.
  같은 시작 명령에도 카메라별 실제 시작은 최대 ~0.4초 다르고 매번 달라서, 녹화마다 `osmo-ctl align`으로 정렬합니다.
  RTK 포트 설정과 확인: README_LINUX.md 5장, `osmo-ctl gps-check`. 시험용 로그 재생: `osmo-ctl app --gps-file rtk_log.txt`.
  인코딩은 DJI 데모와 같음(시+8, 정확도 고정값, 응답 없음). 영상에 저장된 시각 문자열은 보낸 시 값−9로 기록됩니다.
- 동시 연결 수는 블루투스 칩에 따라 다릅니다. 6대가 불안정하면 어댑터 2개 구성을 검토해야 합니다(현재는 어댑터 1개 기준).

## 명령어 / API 요약

실행 중인 앱에 명령어로 요청할 수 있습니다 (자세한 내용은 [README_LINUX.md](README_LINUX.md) 4장).

```bash
osmo-ctl start                  # 전체 카메라 동시 녹화 시작 (슬립 중이면 깨운 뒤 시작)
osmo-ctl start -l run-01        # 세션 로그에 이름(label) 남기기
osmo-ctl start front rear       # 일부 카메라만 (config.toml의 id)
osmo-ctl stop                   # 전체 녹화 종료 (설정에 따라 이후 슬립)
osmo-ctl stop --no-sleep        # 종료 후 슬립하지 않음
osmo-ctl status                 # 연결/녹화/배터리/SD 상태
osmo-ctl sleep | wake [CAM ...] # 슬립 / 깨우기
osmo-ctl mode video cam1 cam2   # 모드 변경
osmo-ctl status --json          # 결과를 JSON으로 (스크립트에서 파싱용)
```

종료 코드: `0` 성공, `1` 일부 카메라 실패, `2` 앱이 실행 중이 아님.

같은 기능의 HTTP API (`127.0.0.1:8000`, 같은 PC 전용):

| Method | Path | 설명 |
|---|---|---|
| GET  | `/api/cameras` | 전체 카메라 상태 + 요약 + 최근 세션 |
| POST | `/api/connect` | `{"cameras": [...]?, "force_verify": false}` 연결(생략하면 전체) |
| POST | `/api/disconnect` | `{"cameras": [...]?}` |
| POST | `/api/record/start` | `{"cameras": [...]?, "label": "run-01"?}` 동시 녹화 시작 |
| POST | `/api/record/stop` | `{"cameras": [...]?, "sleep": true/false?}` 동시 녹화 종료 (`sleep` 생략 시 config의 `sleep_after_record`) |
| GET  | `/api/session` | 현재/마지막 녹화 세션(카메라별 결과, 전송 시각, 편차) |
| POST | `/api/cameras/{id}/mode` | `{"mode": "video"}` (video, slow_motion, timelapse, hyperlapse, photo, super_night …) |
| POST | `/api/cameras/{id}/sleep`, `/api/cameras/{id}/wake` | 카메라 슬립 / 깨우기 |
| POST | `/api/sleep`, `/api/wake` | 여러 대 슬립 / 깨우기 |
| GET  | `/api/scan?timeout=5` | 주변 DJI 카메라 검색 |
| WS   | `/api/events` | 실시간 이벤트(state / status / recording / warning / session) |

전체 명세는 실행 중인 앱의 `http://localhost:8000/docs`.

## 구조

```
osmo_ctl/
  protocol/      프레임(CRC16/32, 인코딩/디코딩, 분할 수신), 명령/상태 메시지, 반환 코드
  transport.py   BLE 전송(bleak/BlueZ), 스캔
  simulator.py   가상 카메라(같은 프로토콜로 응답) — 하드웨어 없이 전체 테스트
  camera.py      카메라 1대: 연결 핸드셰이크, 명령/응답 매칭, 상태, 자동 재연결
  manager.py     여러 대 묶음 제어, 동시 녹화, 슬립/깨우기/주기적 재깨우기, 세션 로그, 이벤트
  wakeup.py      슬립 카메라 깨우기 광고(BlueZ D-Bus LEAdvertisement)
  gui.py         데스크톱 앱(PySide6 + qasync), API를 같은 프로세스에서 함께 실행
  api.py         FastAPI (REST + WebSocket), web/index.html 대시보드
  __main__.py    CLI (app / serve / scan / doctor), 설정 파일 검색
  client.py      제어 명령 (status / start / stop / sleep / wake / mode) → 실행 중인 앱에 전달
packaging/       build.sh (PyInstaller 실행 파일), install.sh (CAR-PC 설치), entry.py, 아이콘
scripts/         wsl_bt_setup.sh (WSL 블루투스 준비)
tests/           프로토콜 테스트 벡터(DJI 문서/데모), 가상 카메라 E2E, API
```

## 개발

```bash
.venv/bin/python -m pytest            # 테스트
./packaging/build.sh                  # dist/osmo-ctl-<버전>-linux-x86_64.tar.gz 생성
```
