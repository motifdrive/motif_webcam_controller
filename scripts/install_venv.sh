#!/usr/bin/env bash
# Osmo Action Controller — 소스(.venv) 설치 스크립트 (CAR-PC, Ubuntu 24.04)
#
#   ./scripts/install_venv.sh              .venv 생성/갱신 + 터미널 명령(osmo-ctl) + 앱 메뉴 + config.toml
#   ./scripts/install_venv.sh --autostart  위 내용 + 로그인 시 자동 실행
#   ./scripts/install_venv.sh --no-sudo    sudo 가 필요한 단계(BlueZ Experimental 설정) 건너뜀
#   ./scripts/install_venv.sh --uninstall  등록 해제 (소스 폴더, .venv, config.toml 은 그대로 둠)
#
# 같은 PC 에서 motif-athena / motif-ads 와 함께 돌기 때문에 환경을 분리한다:
#   - conda base(.bashrc 자동 활성화, Python 3.13) 대신 시스템 Python(/usr/bin/python3)으로 .venv 를 만든다
#   - --system-site-packages 를 쓰지 않는다 (시스템의 PyQt5/PyQt6/PySide2 와 섞이지 않게)
#   - 실행 명령은 ROS/conda 가 넣는 PYTHONPATH, LD_LIBRARY_PATH 등을 비우고 .venv 를 실행한다
#
# 소스를 갱신(git pull)한 뒤에는 이 스크립트를 다시 실행하면 의존성까지 맞춰진다 (여러 번 실행해도 안전).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$ROOT/.venv"
SYS_PY=/usr/bin/python3
BIN_LINK="$HOME/.local/bin/osmo-ctl"
DESKTOP="$HOME/.local/share/applications/osmo-ctl.desktop"
AUTOSTART="$HOME/.config/autostart/osmo-ctl.desktop"
API_PORT=8100   # osmo_ctl/client.py DEFAULT_PORT 와 같게 유지

AUTOSTART_ON=0 NO_SUDO=0
for arg in "$@"; do
  case "$arg" in
    --autostart) AUTOSTART_ON=1 ;;
    --no-sudo) NO_SUDO=1 ;;
    --uninstall)
      rm -f "$BIN_LINK" "$DESKTOP" "$AUTOSTART"
      echo "등록을 해제했습니다. 소스 폴더($ROOT)와 .venv 는 직접 지우면 됩니다."
      exit 0 ;;
    -h|--help) sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "알 수 없는 옵션: $arg (--help 참고)" >&2; exit 2 ;;
  esac
done

# 설치 중 실행하는 python/pip 에도 ROS/conda 환경이 섞이지 않게 한다
clean_env=(env -u PYTHONPATH -u PYTHONHOME -u LD_LIBRARY_PATH -u CONDA_PREFIX -u CONDA_DEFAULT_ENV
           -u VIRTUAL_ENV -u QT_PLUGIN_PATH -u QT_QPA_PLATFORM_PLUGIN_PATH)

echo "소스 위치: $ROOT"

# 1) 시스템 Python 확인
if [[ ! -x "$SYS_PY" ]]; then
  echo "[NG] $SYS_PY 가 없습니다 -> sudo apt install python3" >&2; exit 1
fi
if ! "${clean_env[@]}" "$SYS_PY" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
  echo "[NG] Python 3.10 이상이 필요합니다 ($("$SYS_PY" --version))" >&2; exit 1
fi
if ! "${clean_env[@]}" "$SYS_PY" -c 'import venv, ensurepip' 2>/dev/null; then
  echo "[NG] venv 모듈이 없습니다 -> sudo apt install python3-venv" >&2; exit 1
fi
echo "[OK] 시스템 Python: $("$SYS_PY" --version)"

# 2) .venv — 다른 Python(conda 등)으로 만들어졌거나 깨졌으면 다시 만든다
if [[ -f "$VENV/pyvenv.cfg" ]]; then
  venv_home="$(sed -n 's/^home *= *//p' "$VENV/pyvenv.cfg")"
  site_pkgs="$(sed -n 's/^include-system-site-packages *= *//p' "$VENV/pyvenv.cfg")"
  if [[ "$venv_home" != "/usr/bin" || "$site_pkgs" != "false" ]] || ! "$VENV/bin/python" -c '' 2>/dev/null; then
    echo "[..] 기존 .venv 가 시스템 Python 전용이 아니라서 다시 만듭니다 (home=$venv_home, system-site-packages=$site_pkgs)"
    rm -rf "$VENV"
  fi
fi
if [[ ! -d "$VENV" ]]; then
  "${clean_env[@]}" "$SYS_PY" -m venv "$VENV"
  echo "[OK] .venv 생성: $VENV"
fi

# 3) 패키지 설치 (editable: 소스 폴더를 그대로 실행하므로 git pull 만으로 코드가 반영됨)
echo "[..] 패키지 설치 중 (처음에는 PySide6 내려받기로 몇 분 걸릴 수 있음)"
"${clean_env[@]}" "$VENV/bin/python" -m pip install -q --upgrade pip
PYTHONWARNINGS=ignore "${clean_env[@]}" "$VENV/bin/python" -m pip install -q -e "$ROOT"
echo "[OK] 설치됨: $("$VENV/bin/python" -c 'import importlib.metadata as m; print("osmo-ctl", m.version("osmo-ctl"))')"

# 4) 터미널 명령 — 환경을 비우고 .venv 의 osmo-ctl 을 실행하는 작은 실행 파일
mkdir -p "$(dirname "$BIN_LINK")"
rm -f "$BIN_LINK"   # 실행 파일 배포판(install.sh)이 만든 심볼릭 링크가 있으면 교체
cat > "$BIN_LINK" <<EOF
#!/bin/sh
# install_venv.sh 가 생성 ($ROOT)
# ROS / conda 가 넣은 경로가 .venv 의 패키지(PySide6 등)를 가리지 않게 비운다.
unset PYTHONPATH PYTHONHOME LD_LIBRARY_PATH QT_PLUGIN_PATH QT_QPA_PLATFORM_PLUGIN_PATH VIRTUAL_ENV
exec "$VENV/bin/osmo-ctl" "\$@"
EOF
chmod +x "$BIN_LINK"
echo "[OK] 명령 등록: $BIN_LINK"
case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *) echo "     ~/.local/bin 이 PATH 에 없습니다. 새 터미널을 열거나 $BIN_LINK 로 직접 실행하세요" ;;
esac

# 5) 설정 파일 (소스 폴더의 config.toml 을 자동으로 찾는다)
if [[ ! -f "$ROOT/config.toml" ]]; then
  cp "$ROOT/config.example.toml" "$ROOT/config.toml"
  echo "[OK] config.toml 생성 (카메라 주소를 채워야 합니다: osmo-ctl scan)"
else
  echo "[OK] 기존 config.toml 유지"
fi

# 6) 앱 메뉴 바로가기 / 자동 실행
mkdir -p "$(dirname "$DESKTOP")"
cat > "$DESKTOP" <<EOF
[Desktop Entry]
Type=Application
Name=Osmo Action Controller
Comment=DJI Osmo Action multi-camera recording controller
Exec="$BIN_LINK" app -c "$ROOT/config.toml"
Path=$ROOT
Icon=$ROOT/packaging/osmo-ctl.svg
Terminal=false
Categories=AudioVideo;Video;Utility;
EOF
chmod +x "$DESKTOP"
echo "[OK] 앱 메뉴 바로가기: $DESKTOP"
if (( AUTOSTART_ON )); then
  mkdir -p "$(dirname "$AUTOSTART")"
  cp "$DESKTOP" "$AUTOSTART"
  echo "[OK] 로그인 시 자동 실행 등록: $AUTOSTART"
fi

# 7) 블루투스 — 어댑터가 있어야 BlueZ 설정/점검이 의미가 있다
echo
echo "== 실행 환경 점검 =="
has_adapter=0
if compgen -G "/sys/class/bluetooth/hci*" >/dev/null; then
  has_adapter=1
  echo "[OK] 블루투스 어댑터: $(cd /sys/class/bluetooth && echo hci*)"
else
  echo "[NG] 블루투스 어댑터가 없습니다 (/sys/class/bluetooth 없음)"
  echo "     USB 블루투스 동글(BT 5.x, Linux 지원 칩셋)을 꽂은 뒤 이 스크립트를 다시 실행하세요"
fi
if (( has_adapter )); then
  if (( NO_SUDO )); then
    echo "[--] BlueZ Experimental 설정 건너뜀 (--no-sudo) -> 나중에 $ROOT/scripts/bt_enable_experimental.sh"
  else
    "$ROOT/scripts/bt_enable_experimental.sh" \
      || echo "[NG] BlueZ Experimental 설정 실패 -> $ROOT/scripts/bt_enable_experimental.sh 를 다시 실행"
  fi
  if systemctl is-active --quiet bluetooth; then
    echo "[OK] bluetooth 서비스 실행 중"
  else
    echo "[NG] bluetooth 서비스가 꺼져 있습니다 -> sudo systemctl enable --now bluetooth"
  fi
fi

# 8) 그 밖의 점검
if command -v ss >/dev/null && ss -ltnH "sport = :$API_PORT" | grep -q .; then
  echo "[NG] API 포트 $API_PORT 를 다른 프로그램이 사용 중입니다 -> osmo-ctl app --api-port <다른 포트>"
  ss -ltnpH "sport = :$API_PORT" 2>/dev/null | sed 's/^/     /'
else
  echo "[OK] API 포트 $API_PORT 사용 가능"
fi
if [[ -z "${WAYLAND_DISPLAY:-}" ]] && ! ldconfig -p 2>/dev/null | grep -q libxcb-cursor.so.0; then
  echo "[NG] X11 세션에 libxcb-cursor0 가 없습니다 -> sudo apt install libxcb-cursor0"
fi
if ! id -nG | tr ' ' '\n' | grep -qx dialout; then
  echo "[NG] dialout 그룹이 아닙니다 (RTK 시리얼 직접 읽기 불가) -> sudo usermod -aG dialout $USER 후 재로그인"
fi
echo
"$BIN_LINK" doctor || true
