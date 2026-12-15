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
| 모드 전환 (1D04), 슬립 (001A) | 구현 |
| 끊김 시 자동 재연결 | 구현 |
| 데스크톱 앱(Qt) + 내장 API, 헤드리스 서버(`serve`) + 웹 대시보드 | 구현 |
| 녹화 세션 로그 (`logs/sessions.jsonl`) | 구현 |
| 슬립 해제(BLE 광고로 깨우기) | 미구현 (카메라 버튼으로 깨움) |
| GPS 데이터 주입 (0017) | 미구현 |
| 해상도/fps/EIS 직접 설정 | 프로토콜에 없음 → 카메라 Custom Mode에 저장 후 모드 전환으로 대체 |

알아둘 점:

- 카메라 간 실제 녹화 시작은 수백 ms 어긋날 수 있습니다(실측: 명령 전송 편차 0.2 ms, 카메라 응답 0.4~0.7초로 카메라 간 약 0.3초 차이). 프레임 단위 동기가 필요하면 후처리 정렬이 필요합니다.
- 동시 연결 수는 블루투스 칩에 따라 다릅니다. 6대가 불안정하면 어댑터 2개 구성을 검토해야 합니다(현재는 어댑터 1개 기준).

## API 요약

| Method | Path | 설명 |
|---|---|---|
| GET  | `/api/cameras` | 전체 카메라 상태 + 요약 + 최근 세션 |
| POST | `/api/connect` | `{"cameras": [...]?, "force_verify": false}` 연결(생략하면 전체) |
| POST | `/api/disconnect` | `{"cameras": [...]?}` |
| POST | `/api/record/start` | `{"cameras": [...]?, "label": "run-01"?}` 동시 녹화 시작 |
| POST | `/api/record/stop` | `{"cameras": [...]?}` 동시 녹화 종료 |
| GET  | `/api/session` | 현재/마지막 녹화 세션(카메라별 결과, 전송 시각, 편차) |
| POST | `/api/cameras/{id}/mode` | `{"mode": "video"}` (video, slow_motion, timelapse, hyperlapse, photo, super_night …) |
| POST | `/api/cameras/{id}/sleep` | 카메라 슬립 |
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
  manager.py     여러 대 묶음 제어, 동시 녹화, 세션 로그, 이벤트
  gui.py         데스크톱 앱(PySide6 + qasync), API를 같은 프로세스에서 함께 실행
  api.py         FastAPI (REST + WebSocket), web/index.html 대시보드
  __main__.py    CLI (app / serve / scan / doctor), 설정 파일 검색
packaging/       build.sh (PyInstaller 실행 파일), install.sh (CAR-PC 설치), entry.py, 아이콘
scripts/         wsl_bt_setup.sh (WSL 블루투스 준비)
tests/           프로토콜 테스트 벡터(DJI 문서/데모), 가상 카메라 E2E, API
```

## 개발

```bash
.venv/bin/python -m pytest            # 테스트
./packaging/build.sh                  # dist/osmo-ctl-<버전>-linux-x86_64.tar.gz 생성
```
