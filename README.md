# Osmo Action Controller

DJI Osmo Action 5 Pro 여러 대(2~6대)를 BLE로 연결해 **녹화를 동시에 시작/종료**하고
**상태(녹화 여부, 배터리, SD 잔량, 온도 등)를 모니터링**하는 데스크톱 앱입니다.
차량 데모·평가 중 주행 환경 녹화용이며, 다른 SW에서 녹화를 요청할 수 있도록 HTTP/WebSocket API를 함께 제공합니다.

프로토콜은 DJI 공식 데모 [dji-sdk/Osmo-GPS-Controller-Demo](https://github.com/dji-sdk/Osmo-GPS-Controller-Demo)의
DJI R SDK 프로토콜(ESP32용 C 코드)을 Python으로 옮긴 것입니다.

## 어떤 문서를 보면 되나요

| 문서 | 대상 | 내용 |
|---|---|---|
| **README.md** (이 문서) | 공통 | 기능, 카메라 등록, 앱 화면, 전원 관리, 명령어·API, RTK 시각 동기화, 로그, 공통 문제 해결 |
| [README_LINUX.md](README_LINUX.md) | CAR-PC (Ubuntu 24.04) | 실행 파일/소스 설치, 실행, CAR-PC 환경 주의점, Linux 문제 해결, 업데이트 |
| [README_WSL.md](README_WSL.md) | Windows 노트북의 WSL2 | 소스 실행, 블루투스 USB 넘기기(usbipd), 테스트, CAR-PC용 빌드, WSL 문제 해결 |
| [README_VIDEO_SYNC.md](README_VIDEO_SYNC.md) | 녹화 후 영상 처리 | 카메라 간 프레임 정렬(`align`), 동기화 리포트·파일 정리·자르기(`tools/osmo_sync_report.py`) |
| [docs/USER_MANUAL.md](docs/USER_MANUAL.md) | 차량 현장 사용 | 실행, 연결 확인, 배터리·SD 교체, 마운트 장착, 녹화, 사용 후 정리 |

요약하면: **WSL에서 개발·테스트 → `./packaging/build.sh`로 실행 파일 빌드 → CAR-PC에 설치해 사용 → 녹화 영상은 `osmo_sync_report.py`로 정렬**.

이 문서의 명령은 설치된 `osmo-ctl` 기준입니다. 소스(WSL)에서는 `osmo-ctl` 대신 `.venv/bin/python -m osmo_ctl`을 쓰면 됩니다.

## 빠른 확인 (카메라 없이)

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m osmo_ctl app --simulate 4     # 가상 카메라 4대로 앱 + API(:8100)
```

## 기능

| 기능 | 상태 |
|---|---|
| 여러 대 연결, 동시 녹화 시작/종료 (1D03) | 구현, 실기 3대 확인 |
| 상태 모니터링 (1D02/1D06, 2Hz): 녹화/시간, 배터리, SD 잔량, 온도, 모드·해상도 | 구현 |
| 모드 전환 (1D04) | 구현 |
| 녹화 종료 후 자동 슬립, 녹화 요청 시 자동 깨우기(BLE 광고), 25분 주기 재깨우기 | 구현 (실기 검증 필요) |
| 끊김 시 자동 재연결 | 구현 |
| 데스크톱 앱(Qt) + 내장 API, 헤드리스 서버(`serve`) + 웹 대시보드 | 구현 |
| 녹화 세션 로그 (`logs/sessions.jsonl`) | 구현 |
| 녹화 시각 동기화 (GPS 데이터 푸시 0017): PC 시스템 시각 + RTK 위치(유효할 때만)를 카메라에 5Hz 전송 | 구현, 실기 3대 확인 |
| 녹화 후 카메라 간 프레임 정렬, 세션 정리, 맞춘 영상 만들기 | 구현 → [README_VIDEO_SYNC.md](README_VIDEO_SYNC.md) |
| 해상도/fps/EIS 직접 설정 | 프로토콜에 없음 → 카메라 Custom Mode에 저장 후 모드 전환으로 대체 |

알아둘 점:

- 카메라 간 실제 녹화 시작은 수백 ms 어긋납니다(실측: 명령 전송 편차 0.2 ms, 카메라 응답 0.4~0.7초로 카메라 간 약 0.3초 차이, 매번 다름).
  프레임 단위로 맞추려면 녹화 중 시각 전송(6장)과 녹화 후 정렬([README_VIDEO_SYNC.md](README_VIDEO_SYNC.md))을 사용합니다.
- 동시 연결 수는 블루투스 칩에 따라 다릅니다. 6대가 불안정하면 어댑터 2개 구성을 검토해야 합니다(현재는 어댑터 1개 기준).

## 1. 카메라 등록 (카메라를 바꿀 때마다)

1. 카메라 전원을 켜고, 화면을 아래로 내려 **설정 → 무선 연결**을 켭니다.
2. 카메라를 찾습니다. (컨트롤러 앱이 켜져 있으면 먼저 끄세요. 연결된 카메라는 검색에 안 보일 수 있습니다.)
   ```bash
   osmo-ctl scan
   ```
3. 출력된 `[[camera]]` 블록을 `config.toml` 맨 아래에 붙여넣습니다
   (`config.toml`이 없으면 `cp config.example.toml config.toml`). 예시로 들어 있는 카메라(`AA:BB:CC:...`)는 지웁니다.

```toml
[[camera]]
id = "front"                  # API에서 쓰는 이름 (front, rear, left 등으로 바꿔도 됨, 중복 불가)
name = "OsmoAction5ProEF7F"   # 화면 표시 이름
address = "58:B8:58:19:EF:80" # scan 결과 그대로

[[camera]]
id = "rear"
name = "OsmoAction5ProC9A6"
address = "58:B8:58:21:C9:A7"
```

`[controller]`의 `device_id`, `mac`은 카메라가 이 컨트롤러를 알아보는 값입니다. 바꾸면 모든 카메라에서
승인 팝업이 다시 뜨므로 그대로 두세요.

`config.toml`은 다음 순서로 찾습니다: `-c <파일>` → 환경변수 `OSMO_CTL_CONFIG` → 현재 폴더 →
실행 파일 폴더 → `~/.config/osmo-ctl/config.toml`.

## 2. 앱 화면과 사용법

실행 방법은 OS별 문서를 보세요 ([Linux](README_LINUX.md#3-실행) / [WSL](README_WSL.md#4-실행)).

- 실행하면 등록된 카메라에 자동으로 연결합니다. **연결 상태**가 녹색 `● connected`면 연결 완료.
- **처음 연결하는 카메라는 카메라 화면의 연결 승인 팝업을 눌러야 합니다** (60초 안에, 카메라당 1회).
- 표 첫 줄 `전체 (N대)`의 **● 전체 시작 / ■ 전체 종료**로 녹화합니다. 카메라별 녹화·모드 변경·슬립/깨우기·연결은 각 카메라 줄에서.
- 연결이 끊기면 자동으로 다시 연결합니다.
- 창을 닫으면 카메라 연결을 정리하고 종료합니다.

| 화면 표시 | 의미 |
|---|---|
| 연결 상태 색: 녹색 / 노랑 / 빨강 / 파랑 / 회색 | 연결됨 / 연결 중·승인 대기 / 오류 / 슬립 / 끊김 |
| 빨간 배경 + `● REC 00:00:12` | 녹화 중, 녹화 시간 |
| 파란 `☾ 슬립 00:12:30` | 슬립 중, 슬립 경과 시간 (녹화 요청 시 자동으로 깨움) |
| 모드·해상도 `카메라별 다름 ⚠` (빨강) | 카메라 설정이 서로 다름 → 모드 변경으로 맞춤 |
| 배터리 빨강 | 15% 이하 |
| SD 잔량 `없음/가득 참` (빨강) | SD 카드가 없거나 가득 참 → 녹화 시작이 거부됨 |
| 온도 노랑 / 빨강 | 과열 경고 / 녹화 불가 |
| 상단 `GPS: …` | 시각·위치 송신 상태 (6장) |

### 전원 관리 (슬립 / 자동 깨우기)

외부에 장착된 카메라는 전원 버튼을 직접 누르기 어렵기 때문에, 블루투스로 슬립과 깨우기를 자동으로 합니다.

| 상황 | 동작 |
|---|---|
| 녹화 종료 | 파일 저장이 끝나면 카메라를 **슬립**으로 전환 (블루투스 연결은 유지) |
| 녹화 요청 (버튼/API) | 슬립 중인 카메라를 **깨우고 → 다시 연결되면 → 모든 카메라를 동시에 녹화 시작**. 깨우는 데 몇 초 더 걸림 |
| 슬립 25분 경과 | 잠깐 깨웠다가 다시 슬립 (아래 제약 때문). 몇 시간 대기해도 녹화 요청에 반응 |

- **카메라 제약**: 슬립 후 30분이 지나면 블루투스로 깨울 수 없습니다. 그래서 25분마다 다시 깨웠다 재웁니다(`rewake_minutes`).
  앱이 꺼져 있던 동안 30분 넘게 슬립한 카메라는 **카메라 버튼을 눌러 깨워야** 합니다.
- 깨우기에 실패하면 로그에 `camera did not wake up ... press the camera button`이 표시되고, 그 카메라만 녹화에서 빠집니다.
- 깨우기 광고가 안정적으로 전달되려면 BlueZ `Experimental = true`가 필요합니다 (`osmo-ctl doctor`로 확인, 설정 방법은 OS별 문서).
- 설정 (`config.toml`의 `[controller]`):

```toml
sleep_after_record = true   # 녹화 종료 후 슬립 (false면 슬립하지 않음)
rewake_minutes = 25         # 주기적 재깨우기 간격(분), 0 = 끔
wake_timeout = 30           # 깨우기 최대 대기(초)
```

## 3. 명령 옵션

```bash
osmo-ctl                        # 앱 실행 (= osmo-ctl app)
osmo-ctl app --no-api           # API 없이 앱만
osmo-ctl app --api-port 9000    # API 포트 변경 (기본 8100, 사용 중이면 API만 꺼지고 앱은 실행)
osmo-ctl -v app                 # 상세 로그 (블루투스 송수신 프레임 포함) — 문제 분석용
osmo-ctl serve                  # 화면 없이 서버로 실행, 웹 대시보드 http://localhost:8100/
osmo-ctl scan                   # 카메라 찾기
osmo-ctl doctor                 # 블루투스 환경 점검
osmo-ctl gps-check <포트>       # RTK NMEA 수신 확인 (6장)
osmo-ctl align <영상 폴더>      # 녹화 후 카메라 간 정렬 (README_VIDEO_SYNC.md)
osmo-ctl app --simulate 4       # 카메라 없이 가상 카메라 4대로 화면/API 확인
```

## 4. 다른 SW·스크립트에서 녹화 제어

### 명령어로 (가장 간단)

앱(`osmo-ctl` 또는 `osmo-ctl serve`)이 켜져 있는 상태에서 같은 PC의 터미널이나 스크립트에서 실행합니다.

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

카메라 블루투스 연결은 실행 중인 앱이 계속 유지합니다. 연결에 수 초가 걸리고 카메라는 컨트롤러 1개와만 연결되기 때문에,
명령어가 직접 카메라에 붙지 않고 실행 중인 앱에 요청을 전달합니다(내부적으로 아래 API 사용). 그래서 명령을 실행해도 녹화가 바로(1초 이내) 시작됩니다.
API 포트를 바꿨다면 `--port 9000` 또는 환경변수 `OSMO_CTL_PORT=9000`을 지정하세요.

### HTTP API로 (프로그램에서 직접 호출)

앱이 켜져 있으면 **같은 PC**에서 `http://localhost:8100` 으로 요청할 수 있습니다. 전체 명세: `http://localhost:8100/docs`

> 보안을 위해 API는 기본적으로 `127.0.0.1`(이 PC 내부)에서만 열립니다. 다른 PC에서 호출해야 하는 경우에만
> `osmo-ctl app --api-host 0.0.0.0` 으로 실행하세요. 인증이 없으므로 같은 네트워크의 누구나 녹화를 제어할 수 있게 됩니다.

```bash
# 전체 카메라 녹화 시작 (label은 세션 로그에 남는 이름, 생략 가능)
curl -X POST http://localhost:8100/api/record/start -H 'Content-Type: application/json' -d '{"label":"run-01"}'

# 전체 녹화 종료
curl -X POST http://localhost:8100/api/record/stop

# 일부 카메라만
curl -X POST http://localhost:8100/api/record/start -H 'Content-Type: application/json' -d '{"cameras":["front"]}'

# 상태 조회 (연결/녹화 여부/배터리/SD 등)
curl http://localhost:8100/api/cameras
```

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
| POST | `/api/sleep`, `/api/wake` | 여러 대 슬립 / 깨우기 `{"cameras": [...]?}` |
| GET  | `/api/scan?timeout=5` | 주변 DJI 카메라 검색 |
| WS   | `/api/events` | 실시간 이벤트(state / status / recording / warning / session) |

응답의 카메라별 `ok`가 `false`면 `error`에 이유가 있습니다
(예: `camera returned code 214 (0xD6): no SD card ...`).

## 5. 녹화 로그

`logs/sessions.jsonl`(설정 `log_dir`)에 녹화 시작/종료마다 한 줄씩 남습니다.

- `start.<카메라>.sent_at` / `latency_ms`: 명령 전송 시각(Unix time) / 카메라 응답까지 걸린 시간
- `send_skew_ms`: 카메라 간 명령 전송 시각 차이
- `stop.camera_record_started_at`: 카메라가 보고한 녹화 시작 시각
- `wake.<카메라>`: 녹화 요청 시 깨우기 결과와 걸린 시간(`latency_ms`), `stop.sleep.<카메라>`: 녹화 후 슬립 결과

`logs/gps_push_*.csv`: 카메라로 보낸 시각/위치 (PC 시각 `pc_time`, 위치 유무 `has_position`, RTK 품질 등).

## 6. RTK(GPS) 수신 — 녹화 시각 동기화

앱은 연결된 모든 카메라에 **PC 시스템 시각**을 매 정각 초에 맞춰(기본 5Hz) 보내고, 카메라는 이 값을
영상 프레임마다 메타데이터(`djmd`)로 저장합니다. 녹화 후 이 값으로 카메라들의 영상을 프레임 단위로 맞춥니다
([README_VIDEO_SYNC.md](README_VIDEO_SYNC.md)). RTK가 유효한 위치를 주면 위치도 함께 넣고, 위치가 없으면(실내, 위성 수신 전)
위치 칸은 비우고 시각만 보냅니다. 세션 로그·전송 로그의 시각도 모두 PC 시스템 시각입니다.

- 카메라 시계는 이 전송으로 바뀌지 않고 카메라끼리 수십 초씩 어긋나 있습니다. 영상에 저장된 송신 시각을 기준으로 맞춥니다.
- 인코딩은 DJI 데모와 같습니다(시+8, 정확도 고정값, 응답 없음). 영상에 저장된 시각 문자열은 보낸 시 값−9로 기록됩니다.
- PC 시각이 기준이므로 `timedatectl`에서 `System clock synchronized: yes`(NTP)인지 확인하세요.

### 6-1. RTK 포트 찾기

```bash
ls -l /dev/serial/by-id/          # USB-시리얼 장치와 실제 포트(ttyUSB0 등)
ls -l /dev/ttyUSB* /dev/ttyACM*
groups                            # dialout 이 있어야 sudo 없이 읽을 수 있음
sudo fuser -v /dev/ttyUSB0        # 이미 이 포트를 쓰는 프로그램이 있는지
stty -F /dev/ttyUSB0 -a | head -1 # 현재 보드레이트 (읽기만 함)
```

- 다른 프로그램(예: ROS2 GNSS 드라이버)이 이미 포트를 쓰고 있으면 **그 포트를 직접 열지 마세요.**
  시리얼 데이터는 먼저 읽은 쪽이 가져가므로 그 프로그램이 데이터를 잃습니다.
  복제 포트가 있으면 그쪽을 씁니다 (CAR-PC1: `ttyusb_mirror.py`가 만든 `/dev/ttyUSB0_mirror`).
- `dialout`이 없으면: `sudo usermod -aG dialout $USER` 후 다시 로그인.
- WSL에서는 RTK USB-시리얼도 블루투스처럼 usbipd로 넘겨야 보입니다 ([README_WSL.md](README_WSL.md) 2장과 같은 방법).

### 6-2. 데이터 확인

```bash
timeout 3 cat /dev/ttyUSB0_mirror | head -20     # NMEA 문장이 보이는지
osmo-ctl gps-check /dev/ttyUSB0_mirror --baud 460800
```

`gps-check`는 3초 동안 읽고 문장 종류별 초당 개수, GGA 품질(4 = RTK Fixed, 5 = RTK Float, 0 = 위치 없음),
위치를 보여줍니다. `NMEA 문장을 받지 못했습니다` / 체크섬 불일치가 많으면 보드레이트나 포트가 틀린 것입니다.
`$GNRMC,…,V,…`, GGA 품질 `0`이면 RTK가 아직 위치를 못 잡은 상태입니다(이때도 시각은 보냅니다).
시리얼 입력에는 pyserial이 필요합니다: `pip install pyserial` (설치 패키지에는 포함).

### 6-3. config.toml에 지정

```toml
[gps]
enabled = true
source = "serial"
port = "/dev/ttyUSB0_mirror"   # 6-1에서 찾은 포트 (by-id 경로도 가능)
baud = 460800                  # 6-1의 stty 결과
rate_hz = 5
fix_timeout = 1.0              # 이보다 오래된 위치는 보내지 않음
```

실행 중 앱 상단에 상태가 나옵니다: `GPS: RTK Fixed · … · 시각+위치 송신 5Hz`(녹색) /
`GPS: 위치 없음 … · 시각만 송신`(노랑) / `GPS: NMEA 수신 없음`(빨강 — 포트·배선 확인).
한 번만 다른 포트로 실행하려면 `osmo-ctl app --gps-serial /dev/ttyUSB1 --gps-baud 115200`,
끄려면 `--no-gps`, 시험용 NMEA 로그 재생은 `osmo-ctl app --gps-file rtk_log.txt`.

## 7. 문제 해결 (공통)

| 증상 | 조치 |
|---|---|
| 연결 상태가 계속 노랑(`pairing`) 후 `camera did not approve the connection` | 카메라 화면의 승인 팝업을 누르지 않음. 해당 줄의 **연결** 버튼으로 재시도 |
| `scan`에서 카메라가 안 보임 | 카메라 무선 연결 켜짐 확인, 앱을 끄고 다시 scan. 안 되면 카메라에서 무선 연결 초기화 |
| `scan` 상단에 "Connected in BlueZ"로 표시됨 | BlueZ가 연결을 잡고 있어 광고를 멈춘 상태(앱을 연결 중 Ctrl+C로 끈 경우 등). `osmo-ctl app`은 연결 시 자동으로 해제함. 수동: `bluetoothctl disconnect <주소>` (앱 실행 중이면 그 앱의 정상 연결이므로 그대로 두기) |
| 녹화 시작 시 `code 214` | SD 카드 없음/가득 참 |
| `camera did not wake up` | ① `osmo-ctl doctor`에서 `BlueZ Experimental` NG면 설정(OS별 문서) ② 슬립 30분 초과(앱이 꺼져 있던 경우 등) ③ 거리 문제. 카메라 버튼으로 깨우면 자동 재연결 |
| 녹화 종료 시 `code 223` | 녹화 시작 직후(1초 이내) 종료 요청을 카메라가 거부. 잠시 후 다시 종료 |
| 녹화 요청 후 시작이 몇 초 늦음 | 슬립 중이던 카메라를 깨우는 시간. 즉시 시작이 필요하면 `sleep_after_record = false` |
| `org.bluez.Error.InProgress` | 다른 연결 시도 진행 중. 자동 재시도됨 |
| API 포트 충돌 | `osmo-ctl app --api-port 9000` |
| 상단에 `GPS: NMEA 수신 없음` | `osmo-ctl gps-check <포트>`로 확인. 포트/보드레이트/권한(dialout) 점검 (6장) |
| 문제 보고 | `osmo-ctl -v app 2>&1 \| tee debug.log` 로 실행해 재현 후 `debug.log`와 `logs/sessions.jsonl` 전달 |

블루투스 어댑터·창 표시 문제는 OS별 문서의 문제 해결을 보세요 ([Linux](README_LINUX.md#5-문제-해결-linux) / [WSL](README_WSL.md#7-문제-해결-wsl-전용)).

## 구조

```
osmo_ctl/
  protocol/      프레임(CRC16/32, 인코딩/디코딩, 분할 수신), 명령/상태 메시지, 반환 코드
  transport.py   BLE 전송(bleak/BlueZ), 스캔
  simulator.py   가상 카메라(같은 프로토콜로 응답) — 하드웨어 없이 전체 테스트
  camera.py      카메라 1대: 연결 핸드셰이크, 명령/응답 매칭, 상태, 자동 재연결
  manager.py     여러 대 묶음 제어, 동시 녹화, 슬립/깨우기/주기적 재깨우기, 세션 로그, 이벤트
  wakeup.py      슬립 카메라 깨우기 광고(BlueZ D-Bus LEAdvertisement)
  gps.py         RTK NMEA 수신, 카메라로 시각/위치 송신(0017)
  djmd.py        영상의 DJI 메타데이터(djmd) 읽기
  align.py       녹화 후 카메라 간 정렬 (osmo-ctl align)
  gui.py         데스크톱 앱(PySide6 + qasync), API를 같은 프로세스에서 함께 실행
  api.py         FastAPI (REST + WebSocket), web/index.html 대시보드
  __main__.py    CLI (app / serve / scan / doctor / gps-check / align), 설정 파일 검색
  client.py      제어 명령 (status / start / stop / sleep / wake / mode) → 실행 중인 앱에 전달
tools/           osmo_sync_report.py (녹화 파일만으로 동기화 리포트·정리·자르기, 표준 라이브러리만 사용)
packaging/       build.sh (PyInstaller 실행 파일), install.sh (CAR-PC 설치), entry.py, 아이콘
scripts/         wsl_bt_setup.sh (WSL 블루투스 준비), bt_enable_experimental.sh, install_venv.sh
tests/           프로토콜 테스트 벡터(DJI 문서/데모), 가상 카메라 E2E, API
docs/            USER_MANUAL.md (차량 현장 사용 매뉴얼), images/
```

## 개발

```bash
.venv/bin/python -m pytest            # 테스트
./packaging/build.sh                  # dist/osmo-ctl-<버전>-linux-x86_64.tar.gz 생성
```
