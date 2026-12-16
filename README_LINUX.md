# Osmo Action Controller — Linux(CAR-PC) 설치·운영 가이드

CAR-PC(Ubuntu 24.04)에 설치하고 실행하는 방법, Linux 환경에서만 필요한 설정과 문제 해결입니다.

- 카메라 등록, 앱 화면, 명령어·API, RTK 시각 동기화, 공통 문제 해결: [README.md](README.md)
- 녹화 후 영상 정렬·정리: [README_VIDEO_SYNC.md](README_VIDEO_SYNC.md)
- 차량 현장 사용 절차: [docs/USER_MANUAL.md](docs/USER_MANUAL.md)

대상: Ubuntu 24.04 (x86_64), 내장 또는 USB 블루투스. 실행 파일로 설치하면 Python 설치가 필요 없습니다.

## 1. 설치 (최초 1회)

### 1-1. 실행 파일로 설치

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

점검에서 `[NG]`가 나오면 표시된 조치를 따르세요 (5장 참고).

빌드한 OS(Ubuntu 24.04)보다 오래된 Ubuntu에서는 실행 파일이 동작하지 않습니다. 빌드 방법은 [README_WSL.md](README_WSL.md) 5장.

### 1-2. 소스(.venv)로 설치 — motif-athena / motif-ads 가 도는 CAR-PC

실행 파일 대신 소스 폴더에 `.venv`를 만들어 설치할 수도 있습니다. 코드 갱신이 `git pull` + 스크립트 재실행으로 끝납니다.

```bash
git clone <저장소> ~/osmo-ctl && cd ~/osmo-ctl
./scripts/install_venv.sh              # 로그인 시 자동 실행까지: --autostart
```

- conda base가 자동 활성화되어 있어도 시스템 Python(`/usr/bin/python3`)으로 `.venv`를 만들고, 시스템의 PyQt/PySide2와 섞이지 않게 분리합니다.
- `osmo-ctl` 명령은 ROS/conda가 넣은 `PYTHONPATH`·`LD_LIBRARY_PATH`를 비우고 실행되므로, athena 스크립트 안에서 호출해도 안전합니다.
- 설정·로그는 소스 폴더의 `config.toml`, `logs/`를 사용합니다.
- 갱신: `git pull && ./scripts/install_venv.sh`. 등록 해제: `./scripts/install_venv.sh --uninstall`

## 2. CAR-PC 환경에서 주의할 점

| 항목 | 내용 |
|---|---|
| 블루투스 어댑터 | CAR-PC에 내장 블루투스가 없으면 USB 동글이 필요합니다 (검증: TP-Link UB500, RTL8761BU). 꽂은 뒤 `osmo-ctl doctor` |
| API 포트 | 기본 **8100**. 8000은 athena의 driving viewer(MDV)가 사용하므로 바꾸지 마세요 |
| conda / ROS 환경 | `.bashrc`가 conda base를 켜도 `osmo-ctl`은 자체 환경으로 실행됩니다 (1-2) |
| RTK 포트 | GNSS 드라이버가 `/dev/ttyUSB0`를 쓰므로 복제 포트 `/dev/ttyUSB0_mirror`를 지정합니다 ([README.md](README.md) 6장) |
| 시스템 시각 | 영상 동기화의 기준입니다. `timedatectl`에서 `System clock synchronized: yes` 확인 |

## 3. 실행

- 앱 메뉴에서 **Osmo Action Controller** 클릭, 또는 터미널에서 `osmo-ctl`
- 자동 실행(`--autostart`)으로 설치했다면 로그인하면 바로 뜹니다.
- 화면 없이 서버로만 실행: `osmo-ctl serve` (웹 대시보드 `http://localhost:8100/`)
- 화면 설명과 사용법: [README.md](README.md) 2장, 명령 옵션: 3장

다른 SW에서 녹화를 제어하려면 [README.md](README.md) 4장의 `osmo-ctl start` / `stop` 또는 HTTP API를 사용합니다.
athena의 녹화 스크립트(`carpc_record.sh` 등)에서 ros2 bag 녹화와 함께 호출하면 됩니다.

## 4. 블루투스 깨우기 광고 설정 (BlueZ Experimental)

슬립 카메라를 깨우는 광고는 20~40 ms 간격이어야 안정적으로 전달됩니다. BlueZ에서 광고 간격 지정은 실험 기능이라
`Experimental = true`가 없으면 기본 간격(약 1.28초)으로 나가고, 카메라가 신호를 놓쳐 깨어나지 않을 수 있습니다.

`install.sh` / `install_venv.sh`가 자동으로 설정합니다. 수동으로 하려면:

```bash
./bt_enable_experimental.sh        # 소스 폴더에서는 ./scripts/bt_enable_experimental.sh (sudo 필요, 블루투스 재시작)
osmo-ctl doctor                    # BlueZ Experimental [OK] 확인
```

## 5. 문제 해결 (Linux)

공통 문제(승인 팝업, `code 214`, 깨우기 실패, GPS 등)는 [README.md](README.md) 7장을 보세요.

| 증상 | 조치 |
|---|---|
| `doctor`에서 adapter 없음 | USB 동글 연결 확인(`lsusb`), BIOS에서 블루투스 활성화 확인, `rfkill list`에서 blocked 확인(`sudo rfkill unblock bluetooth`) |
| `doctor`에서 `adapter powered` NG | `bluetoothctl power on` |
| bluetooth 서비스 꺼짐 | `sudo systemctl enable --now bluetooth` |
| `doctor`에서 `BlueZ Experimental` NG | 4장 |
| 창이 안 뜨고 `xcb` 관련 오류 (X11 세션) | `sudo apt install libxcb-cursor0` |
| `osmo-ctl` 명령을 못 찾음 | 새 터미널을 열기 (`~/.local/bin` PATH 반영) |
| RTK 포트 권한 오류 | `sudo usermod -aG dialout $USER` 후 다시 로그인 |

## 6. 업데이트 / 제거

- 실행 파일: 새 버전을 풀고 기존 폴더의 `config.toml`(과 필요하면 `logs/`)을 새 폴더로 복사한 뒤 새 폴더에서 `./install.sh`.
  제거는 `./install.sh --uninstall` 후 폴더 삭제
- 소스 설치: `git pull && ./scripts/install_venv.sh`, 제거는 `./scripts/install_venv.sh --uninstall`
