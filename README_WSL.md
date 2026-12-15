# Osmo Action Controller — WSL2 개발/테스트 가이드

Windows 노트북의 WSL2(Ubuntu 24.04)에서 소스 코드로 실행하고 테스트하는 방법입니다.
CAR-PC(Linux)에 설치해서 쓰는 방법은 [README_LINUX.md](README_LINUX.md)를 보세요.

WSL2는 PC의 블루투스를 직접 쓸 수 없어서, **블루투스 USB 장치를 usbipd로 WSL에 넘기는** 준비가 필요합니다.
카메라 없이 화면·API만 확인할 때는 블루투스 준비 없이 [4. 실행](#4-실행)의 `--simulate`로 바로 실행할 수 있습니다.

## 1. 개발 환경 (최초 1회, WSL)

```bash
cd ~/work/webcam_controller
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest          # 테스트 (가상 카메라로 프로토콜/연결/녹화/API 검증)
```

앱 창은 WSLg로 Windows 화면에 뜹니다(Wayland 자동 사용, 별도 설정 불필요).

## 2. 블루투스를 WSL로 넘기기

### 2-1. Windows: usbipd-win 설치 (최초 1회)

```powershell
winget install --exact dorssel.usbipd-win
```

설치 후 **새 터미널**을 열어야 `usbipd` 명령이 인식됩니다.

### 2-2. Windows: 공유 설정 (최초 1회, 관리자 PowerShell)

```powershell
usbipd list
```

`Bluetooth`가 들어간 줄의 **BUSID**(첫 번째 열, 예: `7-10`)를 확인합니다. `8087:0033` 같은 두 번째 열은 VID:PID입니다.

```powershell
usbipd bind --force --busid 7-10
```

- 노트북 **내장 블루투스**는 Windows가 항상 사용 중이라 `--force`가 필요합니다. 적용하려면 재부팅이 필요할 수 있습니다.
- `--force`로 묶은 동안 **Windows에서는 블루투스가 사라집니다** (BT 마우스·헤드셋 끊김, Wi-Fi는 영향 없음).
- 옵션은 하이픈 두 개입니다 (`--busid`). `-busid`는 오류가 납니다.
- BUSID는 재부팅·도킹에 따라 바뀔 수 있습니다. `--hardware-id 8087:0033`처럼 VID:PID로 지정해도 됩니다.

### 2-3. Windows: WSL에 연결 (WSL/PC 재시작마다, 관리자 PowerShell)

```powershell
usbipd attach --wsl --busid 7-10
```

### 2-4. WSL: 블루투스 활성화 (attach 할 때마다)

```bash
./scripts/wsl_bt_setup.sh        # sudo 비밀번호 필요
.venv/bin/python -m osmo_ctl doctor
```

`doctor`가 모두 `[OK]`면 준비 완료입니다.

`wsl_bt_setup.sh`가 하는 일: 블루투스 모듈 로드 → bluetooth 서비스 시작 → (필요 시) 펌웨어 문제 우회 → 어댑터 전원 켜기
→ 깨우기 광고 설정(`scripts/bt_enable_experimental.sh`: `/etc/bluetooth/main.conf`에 `Experimental = true`, 최초 1회 변경).

> **깨우기 광고 설정에 대해**: 슬립 카메라를 깨우는 광고는 DJI 데모처럼 20~40 ms 간격이어야 안정적으로 전달됩니다.
> BlueZ에서 광고 간격 지정은 실험 기능이라 `Experimental = true`가 없으면 Linux 기본 간격(약 1.28초)으로 나가고,
> 카메라가 신호를 놓쳐 깨어나지 않을 수 있습니다(실측: 2대 중 1대만 깨어남).

> **펌웨어 문제 우회에 대해**: WSL2 커널은 Ubuntu의 `/lib/firmware`를 보지 못합니다(커널이 WSL 시스템 영역에서
> 펌웨어를 찾음). 그래서 Intel 내장 블루투스처럼 펌웨어가 필요한 칩은 `Failed to load Intel firmware file ... (-2)`로
> 초기화에 실패합니다. 스크립트는 필요한 펌웨어를 공유 경로 `/mnt/wsl/firmware`에 풀어 두고 커널 펌웨어 검색 경로
> (`firmware_class.path`)를 그곳으로 지정한 뒤 드라이버를 다시 올립니다. 펌웨어 원본은 `linux-firmware` 패키지에서
> 가져오므로 설치되어 있어야 합니다(`sudo apt install linux-firmware`). 일반 Linux(CAR-PC)에서는 필요 없는 과정입니다.

### 테스트 후 Windows 블루투스 되돌리기 (관리자 PowerShell)

```powershell
usbipd detach --busid 7-10
usbipd unbind --busid 7-10       # 재부팅이 필요할 수 있음
```

## 3. 카메라 등록

1. 카메라 전원을 켜고 **설정 → 무선 연결**을 켭니다.
2. 앱이 꺼진 상태에서 검색합니다.
   ```bash
   .venv/bin/python -m osmo_ctl scan
   ```
3. `config.toml`(없으면 `cp config.example.toml config.toml`) 맨 아래에 출력된 `[[camera]]` 블록을 붙여넣습니다.
   `id`는 겹치면 안 되고, 예시 카메라(`AA:BB:CC:...`)는 지웁니다.

## 4. 실행

```bash
.venv/bin/python -m osmo_ctl                   # 앱 (config.toml 자동 검색) + API(:8000)
.venv/bin/python -m osmo_ctl -v                # 상세 로그(TX/RX 프레임) — 문제 분석용
.venv/bin/python -m osmo_ctl app --simulate 4  # 카메라 없이 가상 카메라 4대
.venv/bin/python -m osmo_ctl serve             # 창 없이 서버 + 웹 대시보드 http://localhost:8000/
```

- 처음 연결하는 카메라는 **카메라 화면의 승인 팝업**을 60초 안에 눌러야 합니다(카메라당 1회).
- 명령어로 녹화: `.venv/bin/python -m osmo_ctl start` / `.venv/bin/python -m osmo_ctl stop` / `... status`
- API로 녹화: `curl -X POST localhost:8000/api/record/start` / `curl -X POST localhost:8000/api/record/stop`
  (Windows 브라우저에서도 `http://localhost:8000/docs` 로 접근 가능)
- 녹화 로그: `logs/sessions.jsonl`
- 화면과 API 사용법은 CAR-PC와 같습니다: [README_LINUX.md](README_LINUX.md)의 3~5장.

### 재부팅 후 다시 실행하는 순서

1. Windows 관리자 PowerShell: `usbipd list` → `usbipd attach --wsl --busid <BUSID>`
2. WSL: `./scripts/wsl_bt_setup.sh`
3. WSL: `.venv/bin/python -m osmo_ctl`

## 5. CAR-PC용 실행 파일 빌드

CAR-PC가 같은 Ubuntu 24.04이므로 WSL에서 빌드한 결과를 그대로 씁니다.

```bash
./packaging/build.sh
```

테스트 → PyInstaller 빌드 → 릴리스 폴더 구성 → 실행 확인 순으로 진행되고,
`dist/osmo-ctl-<버전>-linux-x86_64.tar.gz`가 만들어집니다. 이 파일을 CAR-PC로 복사해
[README_LINUX.md](README_LINUX.md)대로 설치합니다. (빌드한 OS보다 오래된 Ubuntu에서는 실행되지 않습니다.)

## 6. 문제 해결 (WSL 전용)

| 증상 | 조치 |
|---|---|
| PowerShell에서 `usbipd` 명령을 못 찾음 | 설치 후 새 터미널을 열기 (PATH 반영) |
| `usbipd bind`가 `Cannot parse argument` | `--busid 7-10` (하이픈 2개, VID:PID 아닌 BUSID) |
| `attach`가 `Device is not shared` | 관리자 PowerShell에서 `bind` 먼저 |
| `attach`가 `Device busy (exported)` | `usbipd bind --force --busid ...` 후 재부팅(또는 장치 관리자에서 BT 장치 사용 안 함→사용) |
| `doctor`에서 adapter 없음 | `usbipd attach` 안 됨 → 2-3 다시 |
| `doctor`에서 `adapter powered` NG, `bluetoothctl`에 `No default controller available` | 펌웨어 로드 실패 → `./scripts/wsl_bt_setup.sh` |
| 스크립트 실행 후에도 컨트롤러 없음 | `sudo dmesg \| grep -i bluetooth \| tail -20` 확인. `firmware ... (-2)`면 `sudo apt install linux-firmware` 후 재실행 |
| 창이 안 뜸 (`xcb` 오류) | WSLg 미동작. `echo $WAYLAND_DISPLAY`가 비어 있으면 `wsl --update` 후 WSL 재시작 |
| `org.bluez.Error.InProgress` | 다른 연결 시도 진행 중. 자동 재시도됨 |
| 슬립 카메라 일부가 안 깨어남 (`camera did not wake up`) | `doctor`의 `BlueZ Experimental` 확인 → NG면 `./scripts/bt_enable_experimental.sh` |
| 카메라 연결 후 `camera did not approve the connection` | 카메라 화면 승인 팝업을 누르지 않음 |
