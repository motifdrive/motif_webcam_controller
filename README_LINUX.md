# Osmo Action Controller — Linux(CAR-PC) 사용 가이드

DJI Osmo Action 5 Pro 여러 대(2~6대)를 블루투스로 연결해 **녹화를 동시에 시작/종료**하고
**상태(녹화 여부, 배터리, SD 잔량, 온도)를 확인**하는 프로그램입니다.
다른 SW에서 녹화를 요청할 수 있도록 HTTP API도 함께 실행됩니다.

- 대상: Ubuntu 24.04 (x86_64), 내장 또는 USB 블루투스
- Python 설치 불필요: 실행 파일에 모두 포함되어 있습니다.

## 1. 설치 (최초 1회)

배포 파일 `osmo-ctl-<버전>-linux-x86_64.tar.gz`를 CAR-PC로 복사한 뒤:

```bash
tar -xzf osmo-ctl-*-linux-x86_64.tar.gz -C ~
cd ~/osmo-ctl-*-linux-x86_64
./install.sh                 # 로그인 시 자동 실행까지 원하면: ./install.sh --autostart
```

`install.sh`가 하는 일:

- 터미널 명령 `osmo-ctl` 등록 (`~/.local/bin`, 새 터미널부터 적용)
- 앱 메뉴에 **Osmo Action Controller** 바로가기 등록
- `config.toml`이 없으면 예시로부터 생성
- 슬립 카메라 깨우기용 블루투스 설정(BlueZ `Experimental = true`, sudo 비밀번호 필요, 블루투스 재시작)
- 블루투스 환경 점검(`osmo-ctl doctor`) 결과 출력

점검에서 `[NG]`가 나오면 표시된 조치를 따르세요. 자주 나오는 것:

```bash
sudo systemctl enable --now bluetooth     # bluetooth 서비스 꺼짐
sudo apt install libxcb-cursor0           # X11 세션에서 창이 안 뜰 때
```

### 소스(.venv)로 설치 — motif-athena / motif-ads 가 도는 CAR-PC

실행 파일 대신 소스 폴더에 `.venv`를 만들어 설치할 수도 있습니다. 코드 갱신이 `git pull` + 스크립트 재실행으로 끝납니다.

```bash
git clone <저장소> ~/osmo-ctl && cd ~/osmo-ctl
./scripts/install_venv.sh              # 로그인 시 자동 실행까지: --autostart
```

- conda base가 자동 활성화되어 있어도 시스템 Python(`/usr/bin/python3`)으로 `.venv`를 만들고, 시스템의 PyQt/PySide2와 섞이지 않게 분리합니다.
- `osmo-ctl` 명령은 ROS/conda가 넣은 `PYTHONPATH`·`LD_LIBRARY_PATH`를 비우고 실행되므로, athena 스크립트 안에서 호출해도 안전합니다.
- 설정·로그는 소스 폴더의 `config.toml`, `logs/`를 사용합니다.
- API 기본 포트는 **8100**입니다. 8000은 athena의 driving viewer가 사용합니다.
- 갱신: `git pull && ./scripts/install_venv.sh`. 등록 해제: `./scripts/install_venv.sh --uninstall`

## 2. 카메라 등록 (카메라를 바꿀 때마다)

1. 카메라 전원을 켜고, 화면을 아래로 내려 **설정 → 무선 연결**을 켭니다.
2. 카메라를 찾습니다. (컨트롤러 앱이 켜져 있으면 먼저 끄세요. 연결된 카메라는 검색에 안 보일 수 있습니다.)
   ```bash
   osmo-ctl scan
   ```
3. 출력된 `[[camera]]` 블록을 설치 폴더의 `config.toml` 맨 아래에 붙여넣습니다.
   예시로 들어 있는 카메라(`AA:BB:CC:...`)는 지웁니다.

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

## 3. 실행

- 앱 메뉴에서 **Osmo Action Controller** 클릭, 또는 터미널에서 `osmo-ctl`
- 실행하면 등록된 카메라에 자동으로 연결합니다. 카드의 점이 **녹색**이면 연결 완료.
- **처음 연결하는 카메라는 카메라 화면의 연결 승인 팝업을 눌러야 합니다** (60초 안에, 카메라당 1회).
- 상단 **● 전체 녹화 시작 / ■ 전체 녹화 종료** 로 녹화합니다. 카메라별 녹화·모드 변경·슬립/깨우기는 각 카드에서.
- 연결이 끊기면 자동으로 다시 연결합니다.
- 창을 닫으면 카메라 연결을 정리하고 종료합니다.

| 화면 표시 | 의미 |
|---|---|
| 점 색: 녹색 / 노랑 / 빨강 / 파랑 / 회색 | 연결됨 / 연결 중·승인 대기 / 오류 / 슬립 / 끊김 |
| 빨간 테두리 + `● REC 00:00:12` | 녹화 중, 녹화 시간 |
| 파란 `☾ 슬립 00:12:30` | 슬립 중, 슬립 경과 시간 (녹화 요청 시 자동으로 깨움) |
| SD 잔량 `SD 카드 없음/가득 참` (빨강) | SD 카드가 없거나 가득 참 → 녹화 시작이 거부됨 |
| 온도 `warning` / `high` | 과열 경고 / 녹화 불가 |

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
- 설정 (`config.toml`의 `[controller]`):

```toml
sleep_after_record = true   # 녹화 종료 후 슬립 (false면 슬립하지 않음)
rewake_minutes = 25         # 주기적 재깨우기 간격(분), 0 = 끔
wake_timeout = 30           # 깨우기 최대 대기(초)
```

### 명령 옵션

```bash
osmo-ctl                        # 앱 실행 (= osmo-ctl app)
osmo-ctl app --no-api           # API 없이 앱만
osmo-ctl app --api-port 9000    # API 포트 변경 (기본 8100, 사용 중이면 API만 꺼지고 앱은 실행)
osmo-ctl -v app                 # 상세 로그 (블루투스 송수신 프레임 포함) — 문제 분석용
osmo-ctl serve                  # 화면 없이 서버로 실행, 웹 대시보드 http://localhost:8100/
osmo-ctl scan                   # 카메라 찾기
osmo-ctl doctor                 # 블루투스 환경 점검
osmo-ctl app --simulate 4       # 카메라 없이 가상 카메라 4대로 화면/API 확인
```

`config.toml`은 다음 순서로 찾습니다: `-c <파일>` → 환경변수 `OSMO_CTL_CONFIG` → 현재 폴더 →
실행 파일 폴더 → `~/.config/osmo-ctl/config.toml`.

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
| GET  | `/api/cameras` | 전체 카메라 상태 + 요약 |
| POST | `/api/record/start` | 녹화 시작 `{"cameras": [...]?, "label": "..."?}` |
| POST | `/api/record/stop` | 녹화 종료 `{"cameras": [...]?, "sleep": true/false?}` (`sleep` 생략 시 config 값) |
| GET  | `/api/session` | 현재/마지막 녹화 세션 결과 |
| POST | `/api/connect`, `/api/disconnect` | 연결/해제 `{"cameras": [...]?}` |
| POST | `/api/cameras/{id}/mode` | 모드 변경 `{"mode": "video"}` |
| POST | `/api/cameras/{id}/sleep`, `/api/cameras/{id}/wake` | 슬립 / 깨우기 |
| POST | `/api/sleep`, `/api/wake` | 여러 대 슬립 / 깨우기 `{"cameras": [...]?}` |
| WS   | `/api/events` | 실시간 이벤트 (상태, 녹화 시작/종료, 경고) |

응답의 카메라별 `ok`가 `false`면 `error`에 이유가 있습니다
(예: `camera returned code 214 (0xD6): no SD card ...`).

## 5. RTK(GPS) 수신 포트 설정 — 녹화 시각 동기화

앱은 연결된 모든 카메라에 **PC 시스템 시각**을 매 정각 초에 맞춰(기본 5Hz) 보내고, 카메라는 이 값을
영상 프레임마다 메타데이터로 저장합니다. 나중에 `osmo-ctl align`이 이 값으로 카메라들의 영상을
프레임 단위로 맞춥니다. RTK가 유효한 위치를 주면 위치도 함께 넣고, 위치가 없으면(실내, 위성 수신 전)
위치 칸은 비우고 시각만 보냅니다. 세션 로그·전송 로그의 시각도 모두 PC 시스템 시각입니다.

### 5-1. RTK 포트 찾기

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

### 5-2. 데이터 확인

```bash
timeout 3 cat /dev/ttyUSB0_mirror | head -20     # NMEA 문장이 보이는지
osmo-ctl gps-check /dev/ttyUSB0_mirror --baud 460800
```

`gps-check`는 3초 동안 읽고 문장 종류별 초당 개수, GGA 품질(4 = RTK Fixed, 5 = RTK Float, 0 = 위치 없음),
위치를 보여줍니다. `NMEA 문장을 받지 못했습니다` / 체크섬 불일치가 많으면 보드레이트나 포트가 틀린 것입니다.
`$GNRMC,…,V,…`, GGA 품질 `0`이면 RTK가 아직 위치를 못 잡은 상태입니다(이때도 시각은 보냅니다).
시리얼 입력에는 pyserial이 필요합니다: `pip install pyserial` (설치 패키지에는 포함).

### 5-3. config.toml에 지정

```toml
[gps]
enabled = true
source = "serial"
port = "/dev/ttyUSB0_mirror"   # 5-1에서 찾은 포트 (by-id 경로도 가능)
baud = 460800                  # 5-1의 stty 결과
rate_hz = 5
fix_timeout = 1.0              # 이보다 오래된 위치는 보내지 않음
```

실행 중 앱 상단에 상태가 나옵니다: `GPS: RTK Fixed · … · 시각+위치 송신 5Hz`(녹색) /
`GPS: 위치 없음 … · 시각만 송신`(노랑) / `GPS: NMEA 수신 없음`(빨강 — 포트·배선 확인).
한 번만 다른 포트로 실행하려면 `osmo-ctl app --gps-serial /dev/ttyUSB1 --gps-baud 115200`,
끄려면 `--no-gps`.

PC 시각이 기준이므로 `timedatectl`에서 `System clock synchronized: yes`(NTP)인지 확인하세요.

### 5-4. 녹화 후 정렬

각 카메라 SD 카드의 영상을 읽어 카메라 간 시작 차이와 맞추려면 잘라야 할 프레임 수를 보여줍니다.

```bash
osmo-ctl align /media/$USER/SD/DCIM/DJI_001     # SD 카드를 바꿔 가며 실행하면 결과가 누적돼 비교됨
```

`logs/gps_push_*.csv`(전송 로그)가 있으면 영상 첫 프레임의 PC 시각도 계산합니다.

### 5-5. 앱 로그 없이 동기화 리포트 만들기 — `tools/osmo_sync_report.py`

녹화 파일만 있으면 됩니다 (Python 3.11+, 표준 라이브러리만 사용, pip 설치 불필요).
카메라는 폴더 이름이나 장착 위치가 아니라 영상에 기록된 시리얼로 구분합니다 (배터리·SD 카드 교체 때
카메라 위치가 바뀌어도 시리얼은 그대로이므로). CAR-PC 없이 영상만 있는 PC에서도 실행됩니다.

```bash
python3 tools/osmo_sync_report.py /data/rec -o report.json
```

- `/data/rec`: MP4가 한 폴더에 모두 있어도 되고, 카메라별 하위 폴더(이름 무관)여도 됩니다.
- 리포트의 `serials`에 발견된 카메라 시리얼 목록이 나옵니다.
- 시간이 겹치는 파일끼리 세션으로 묶고, 세션마다 카메라별 `offset_ms`, `trim_start_frames`(앞에서 자를
  프레임), 첫 프레임의 PC 시각을 기록합니다.

파일 정리 (세션 폴더로 이동, 시리얼은 파일 이름에, LRF 미리보기는 `_unsynced/lrf/`로):

```bash
python3 tools/osmo_sync_report.py /data/rec --organize          # 계획만 출력
python3 tools/osmo_sync_report.py /data/rec --organize --apply  # 실제 이동
python3 tools/osmo_sync_report.py /data/rec --undo              # 원래 위치로 되돌림
```

```
/data/rec/
  S01_20261215-154805/
    S01_82JXM9K00B734T_20261215154738_0001.MP4
    S01_82JXM9P00B7CXJ_...
    S01_sync.json, S01_gps.csv    ← 공유할 때는 세션 폴더만 전달하면 됨
  _unsynced/lrf/S01_82JXM9K00B734T_20261215154738_0001.LRF  ← 저해상도 미리보기(공유 불필요)
  _unsynced/82JXM9K00B734T_DJI_...MP4      ← 시각 데이터가 없어 동기화할 수 없는 파일
  sync_report.json                ← file = 새 경로, original_file = 원래 경로, organize.moves = 이동 기록
```

- 세션 폴더 이름은 세션의 공통 시작 시각(PC 로컬 시간)입니다.
- 옮길 자리에 같은 이름의 파일이 하나라도 있으면 아무것도 옮기지 않습니다. 같은 드라이브 안에서 이름만
  바꾸므로 복사 공간이 들지 않습니다.
- 정리된 폴더에 다시 실행해도 됩니다 (이미 제자리면 옮기지 않음). `--undo`는 여러 번 정리한 것도 한 번에 처음
  위치로 되돌립니다. (`--trim`으로 만든 영상은 되돌리기 대상이 아닙니다.)

세션 파일 (매번 생성, 세션 폴더 `S01_<시작시각>/` 안):

- `S01_sync.json`: 세션의 카메라별 영상 파일과 **세션 프레임** 대응. 세션 프레임 0 = 모든 카메라의 같은 순간
  (마지막으로 녹화를 시작한 카메라의 첫 프레임). **파일 프레임 = 세션 프레임 − `first_session_frame`**
  (음수 = 그 카메라가 그만큼 먼저 시작함). 카메라별 첫 파일의 `skip_frames`만큼 앞을 건너뛰면 모든 카메라가 맞음.
  필드 설명은 JSON 안의 `file_fields`/`gps_columns`에 있음. 경로는 JSON 파일 기준 상대 경로.
- `S01_gps.csv`: 세션 프레임 0부터 **1초에 한 줄**의 GPS (`session_frame, t_s, pc_time_utc, lat, lon, alt_m,
  age_s`). 녹화 중 osmo-ctl이 카메라로 보낸 GPS/RTK 값이 영상의 메타데이터 트랙에 프레임마다 저장되어 있고,
  이 파일이 그 값을 꺼낸 것입니다 (모든 카메라에 같은 값). `lat/lon` 빈칸 = 위치 없음(RTK Fix 아님),
  `age_s` > 2 = 송신이 끊김 (위치가 같거나 RTK Fix가 없어도 시각이 1초마다 바뀌므로 보통 0~1초, WSL2에서는
  ~1.1초까지). 첫 줄의 `age_s`가 빈칸이면 세션 시작 직후라 아직 판단할 수 없는 것.

맞춘 영상 만들기 (선택, ffmpeg 필요):

```bash
python3 tools/osmo_sync_report.py /data/rec --trim                       # ffmpeg가 PATH에 있을 때
python3 tools/osmo_sync_report.py /data/rec --trim --ffmpeg /path/ffmpeg
```

- 세션마다 카메라별로 `S01_<시작시각>/synced/S01_<시리얼>.MP4` 하나: 세션 프레임 0부터 공통 끝까지, 모든 카메라가
  같은 프레임 수. 분할된 영상은 이어 붙입니다.
- 재인코딩 없이 복사만 하므로 빠르고 화질 손실이 없습니다. 자르는 위치가 키프레임(1초 간격) 사이라 MP4 edit
  list로 정확한 프레임부터 재생되게 합니다 (ffmpeg/OpenCV/VLC 등은 지원, edit list를 무시하는 도구는 최대 1초
  앞부분이 더 보임).
- `S01_sync.json`이 잘린 영상을 가리키도록 갱신됩니다 (`trimmed: true`, 원본은 `original_files`).
- 잘린 영상에는 DJI 메타데이터(GPS)가 없습니다. GPS는 `S01_gps.csv`를 사용하세요.

## 6. 녹화 로그

설치 폴더의 `logs/sessions.jsonl`에 녹화 시작/종료마다 한 줄씩 남습니다.

- `start.<카메라>.sent_at` / `latency_ms`: 명령 전송 시각(Unix time) / 카메라 응답까지 걸린 시간
- `send_skew_ms`: 카메라 간 명령 전송 시각 차이
- `stop.camera_record_started_at`: 카메라가 보고한 녹화 시작 시각
- `wake.<카메라>`: 녹화 요청 시 깨우기 결과와 걸린 시간(`latency_ms`), `stop.sleep.<카메라>`: 녹화 후 슬립 결과

카메라는 명령을 받고 0.4~0.7초 뒤 녹화를 시작하며, 이 시간이 카메라마다 다릅니다(실측 약 0.3초 차이).
영상을 프레임 단위로 맞추려면 5장의 시각 전송 + `osmo-ctl align`을 사용하세요.
`logs/gps_push_*.csv`: 카메라로 보낸 시각/위치 (PC 시각 `pc_time`, 위치 유무 `has_position`, RTK 품질 등).

## 7. 문제 해결

| 증상 | 조치 |
|---|---|
| 카드가 계속 노랑(`pairing`) 후 `camera did not approve the connection` | 카메라 화면의 승인 팝업을 누르지 않음. 카드의 **연결** 버튼으로 재시도 |
| `scan`에서 카메라가 안 보임 | 카메라 무선 연결 켜짐 확인, 앱을 끄고 다시 scan. 안 되면 카메라에서 무선 연결 초기화 |
| `scan` 상단에 "Connected in BlueZ"로 표시됨 | BlueZ가 연결을 잡고 있어 광고를 멈춘 상태(앱을 연결 중 Ctrl+C로 끈 경우 등). `osmo-ctl app`은 연결 시 자동으로 해제함. 수동: `bluetoothctl disconnect <주소>` (앱 실행 중이면 그 앱의 정상 연결이므로 그대로 두기) |
| 녹화 시작 시 `code 214` | SD 카드 없음/가득 참 |
| `camera did not wake up` | ① `osmo-ctl doctor`에서 `BlueZ Experimental` NG면 `./bt_enable_experimental.sh` 실행 (꺼져 있으면 깨우기 신호가 너무 드물게 나가 카메라가 놓침) ② 슬립 30분 초과(앱이 꺼져 있던 경우 등) ③ 거리 문제. 카메라 버튼으로 깨우면 자동 재연결 |
| 녹화 종료 시 `code 223` | 녹화 시작 직후(1초 이내) 종료 요청을 카메라가 거부. 잠시 후 다시 종료 |
| 녹화 요청 후 시작이 몇 초 늦음 | 슬립 중이던 카메라를 깨우는 시간. 즉시 시작이 필요하면 `sleep_after_record = false` |
| `doctor`에서 `adapter powered` NG | `bluetoothctl power on` |
| `doctor`에서 adapter 없음 | BIOS에서 블루투스 활성화 확인, `rfkill list`에서 blocked 확인(`sudo rfkill unblock bluetooth`) |
| 창이 안 뜨고 `xcb` 관련 오류 | `sudo apt install libxcb-cursor0` |
| API 포트 충돌 | `osmo-ctl app --api-port 9000` |
| 상단에 `GPS: NMEA 수신 없음` | `osmo-ctl gps-check <포트>`로 확인. 포트/보드레이트/권한(dialout) 점검 (5장) |
| 문제 보고 | `osmo-ctl -v app 2>&1 \| tee debug.log` 로 실행해 재현 후 `debug.log`와 `logs/sessions.jsonl` 전달 |

## 8. 업데이트 / 제거

- 업데이트: 새 버전을 풀고 기존 폴더의 `config.toml`(과 필요하면 `logs/`)을 새 폴더로 복사한 뒤 새 폴더에서 `./install.sh`
- 제거: `./install.sh --uninstall` 후 폴더 삭제
