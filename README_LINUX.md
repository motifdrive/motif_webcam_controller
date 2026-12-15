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
- 블루투스 환경 점검(`osmo-ctl doctor`) 결과 출력

점검에서 `[NG]`가 나오면 표시된 조치를 따르세요. 자주 나오는 것:

```bash
sudo systemctl enable --now bluetooth     # bluetooth 서비스 꺼짐
sudo apt install libxcb-cursor0           # X11 세션에서 창이 안 뜰 때
```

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
- 상단 **● 전체 녹화 시작 / ■ 전체 녹화 종료** 로 녹화합니다. 카메라별 녹화·모드 변경·슬립은 각 카드에서.
- 연결이 끊기면 자동으로 다시 연결합니다.
- 창을 닫으면 카메라 연결을 정리하고 종료합니다.

| 화면 표시 | 의미 |
|---|---|
| 점 색: 녹색 / 노랑 / 빨강 / 파랑 / 회색 | 연결됨 / 연결 중·승인 대기 / 오류 / 슬립 / 끊김 |
| 빨간 테두리 + `● REC 00:00:12` | 녹화 중, 녹화 시간 |
| SD 잔량 `SD 카드 없음/가득 참` (빨강) | SD 카드가 없거나 가득 참 → 녹화 시작이 거부됨 |
| 온도 `warning` / `high` | 과열 경고 / 녹화 불가 |

### 명령 옵션

```bash
osmo-ctl                        # 앱 실행 (= osmo-ctl app)
osmo-ctl app --no-api           # API 없이 앱만
osmo-ctl app --api-port 9000    # API 포트 변경 (기본 8000, 사용 중이면 API만 꺼지고 앱은 실행)
osmo-ctl -v app                 # 상세 로그 (블루투스 송수신 프레임 포함) — 문제 분석용
osmo-ctl serve                  # 화면 없이 서버로 실행, 웹 대시보드 http://<PC주소>:8000/
osmo-ctl scan                   # 카메라 찾기
osmo-ctl doctor                 # 블루투스 환경 점검
osmo-ctl app --simulate 4       # 카메라 없이 가상 카메라 4대로 화면/API 확인
```

`config.toml`은 다음 순서로 찾습니다: `-c <파일>` → 환경변수 `OSMO_CTL_CONFIG` → 현재 폴더 →
실행 파일 폴더 → `~/.config/osmo-ctl/config.toml`.

## 4. 다른 SW에서 녹화 제어 (API)

앱이 켜져 있으면 `http://<CAR-PC>:8000` 으로 요청할 수 있습니다. 전체 명세: `http://localhost:8000/docs`

```bash
# 전체 카메라 녹화 시작 (label은 세션 로그에 남는 이름, 생략 가능)
curl -X POST http://localhost:8000/api/record/start -H 'Content-Type: application/json' -d '{"label":"run-01"}'

# 전체 녹화 종료
curl -X POST http://localhost:8000/api/record/stop

# 일부 카메라만
curl -X POST http://localhost:8000/api/record/start -H 'Content-Type: application/json' -d '{"cameras":["front"]}'

# 상태 조회 (연결/녹화 여부/배터리/SD 등)
curl http://localhost:8000/api/cameras
```

| Method | Path | 설명 |
|---|---|---|
| GET  | `/api/cameras` | 전체 카메라 상태 + 요약 |
| POST | `/api/record/start` | 녹화 시작 `{"cameras": [...]?, "label": "..."?}` |
| POST | `/api/record/stop` | 녹화 종료 `{"cameras": [...]?}` |
| GET  | `/api/session` | 현재/마지막 녹화 세션 결과 |
| POST | `/api/connect`, `/api/disconnect` | 연결/해제 `{"cameras": [...]?}` |
| POST | `/api/cameras/{id}/mode` | 모드 변경 `{"mode": "video"}` |
| POST | `/api/cameras/{id}/sleep` | 슬립 |
| WS   | `/api/events` | 실시간 이벤트 (상태, 녹화 시작/종료, 경고) |

응답의 카메라별 `ok`가 `false`면 `error`에 이유가 있습니다
(예: `camera returned code 214 (0xD6): no SD card ...`).

## 5. 녹화 로그

설치 폴더의 `logs/sessions.jsonl`에 녹화 시작/종료마다 한 줄씩 남습니다.

- `start.<카메라>.sent_at` / `latency_ms`: 명령 전송 시각(Unix time) / 카메라 응답까지 걸린 시간
- `send_skew_ms`: 카메라 간 명령 전송 시각 차이
- `stop.camera_record_started_at`: 카메라가 보고한 녹화 시작 시각

카메라는 명령을 받고 0.4~0.7초 뒤 녹화를 시작하며, 이 시간이 카메라마다 다릅니다(실측 약 0.3초 차이).
영상을 프레임 단위로 맞춰야 하면 이 로그나 화면 속 이벤트로 후처리 정렬하세요.

## 6. 문제 해결

| 증상 | 조치 |
|---|---|
| 카드가 계속 노랑(`pairing`) 후 `camera did not approve the connection` | 카메라 화면의 승인 팝업을 누르지 않음. 카드의 **연결** 버튼으로 재시도 |
| `scan`에서 카메라가 안 보임 | 카메라 무선 연결 켜짐 확인, 앱을 끄고 다시 scan. 안 되면 카메라에서 무선 연결 초기화 |
| 녹화 시작 시 `code 214` | SD 카드 없음/가득 참 |
| `doctor`에서 `adapter powered` NG | `bluetoothctl power on` |
| `doctor`에서 adapter 없음 | BIOS에서 블루투스 활성화 확인, `rfkill list`에서 blocked 확인(`sudo rfkill unblock bluetooth`) |
| 창이 안 뜨고 `xcb` 관련 오류 | `sudo apt install libxcb-cursor0` |
| API 포트 충돌 | `osmo-ctl app --api-port 9000` |
| 문제 보고 | `osmo-ctl -v app 2>&1 \| tee debug.log` 로 실행해 재현 후 `debug.log`와 `logs/sessions.jsonl` 전달 |

## 7. 업데이트 / 제거

- 업데이트: 새 버전을 풀고 기존 폴더의 `config.toml`(과 필요하면 `logs/`)을 새 폴더로 복사한 뒤 새 폴더에서 `./install.sh`
- 제거: `./install.sh --uninstall` 후 폴더 삭제
