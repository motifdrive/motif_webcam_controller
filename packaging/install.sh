#!/usr/bin/env bash
# Osmo Action Controller 설치 스크립트 (릴리스 폴더 안에서 실행)
#   ./install.sh              바로가기(앱 메뉴) + 터미널 명령(osmo-ctl) 등록, config.toml 준비
#   ./install.sh --autostart  위 내용 + 로그인 시 자동 실행
#   ./install.sh --uninstall  등록 해제 (폴더와 config.toml은 그대로 둠)
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_LINK="$HOME/.local/bin/osmo-ctl"
DESKTOP="$HOME/.local/share/applications/osmo-ctl.desktop"
AUTOSTART="$HOME/.config/autostart/osmo-ctl.desktop"

if [[ "${1:-}" == "--uninstall" ]]; then
  rm -f "$BIN_LINK" "$DESKTOP" "$AUTOSTART"
  echo "등록을 해제했습니다. 프로그램 폴더($DIR)는 직접 지우면 됩니다."
  exit 0
fi

echo "설치 위치: $DIR"

# 1) 터미널 명령
mkdir -p "$(dirname "$BIN_LINK")"
ln -sf "$DIR/osmo-ctl" "$BIN_LINK"
echo "[OK] 명령 등록: $BIN_LINK  (새 터미널에서 'osmo-ctl' 로 실행)"

# 2) 설정 파일
if [[ ! -f "$DIR/config.toml" ]]; then
  cp "$DIR/config.example.toml" "$DIR/config.toml"
  echo "[OK] config.toml 생성 (카메라 주소를 채워야 합니다: osmo-ctl scan)"
else
  echo "[OK] 기존 config.toml 유지"
fi

# 3) 앱 메뉴 바로가기
mkdir -p "$(dirname "$DESKTOP")"
cat > "$DESKTOP" <<EOF
[Desktop Entry]
Type=Application
Name=Osmo Action Controller
Comment=DJI Osmo Action multi-camera recording controller
Exec="$DIR/osmo-ctl" app -c "$DIR/config.toml"
Path=$DIR
Icon=$DIR/osmo-ctl.svg
Terminal=false
Categories=AudioVideo;Video;Utility;
EOF
chmod +x "$DESKTOP"
echo "[OK] 앱 메뉴 바로가기: $DESKTOP"

# 4) 자동 실행 (선택)
if [[ "${1:-}" == "--autostart" ]]; then
  mkdir -p "$(dirname "$AUTOSTART")"
  cp "$DESKTOP" "$AUTOSTART"
  echo "[OK] 로그인 시 자동 실행 등록: $AUTOSTART"
fi

# 5) 슬립 카메라 깨우기 광고 설정 (BlueZ Experimental, sudo 필요)
echo
"$DIR/bt_enable_experimental.sh" || echo "[NG] BlueZ Experimental 설정 실패 -> $DIR/bt_enable_experimental.sh 를 다시 실행"

# 6) 실행 환경 점검
echo
echo "== 실행 환경 점검 =="
if systemctl is-active --quiet bluetooth; then
  echo "[OK] bluetooth 서비스 실행 중"
else
  echo "[NG] bluetooth 서비스가 꺼져 있습니다 -> sudo systemctl enable --now bluetooth"
fi
if [[ -z "${WAYLAND_DISPLAY:-}" ]] && ! ldconfig -p 2>/dev/null | grep -q libxcb-cursor.so.0; then
  echo "[NG] X11 세션에 libxcb-cursor0 가 없습니다 -> sudo apt install libxcb-cursor0"
fi
"$DIR/osmo-ctl" doctor || true
