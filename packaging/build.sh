#!/usr/bin/env bash
# Linux(x86_64) 실행 파일 빌드: dist/osmo-ctl-<버전>-linux-x86_64.tar.gz
#
# 빌드한 OS보다 오래된 glibc의 Linux에서는 실행되지 않습니다.
# (Ubuntu 24.04에서 빌드 → Ubuntu 24.04 이상에서 실행)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PY="$ROOT/.venv/bin/python"

if [[ ! -x "$PY" ]]; then
  echo "가상환경 생성: .venv"
  python3 -m venv .venv
fi
"$PY" -m pip install -q -e ".[dev]" pyinstaller

VERSION="$("$PY" -c 'import osmo_ctl; print(osmo_ctl.__version__)')"
NAME="osmo-ctl-${VERSION}-linux-$(uname -m)"
OUT="$ROOT/dist/$NAME"

echo "== 테스트 =="
"$PY" -m pytest -q

echo "== PyInstaller 빌드 =="
"$PY" -m PyInstaller --noconfirm --clean --log-level WARN \
  --name osmo-ctl --onedir \
  --distpath "$ROOT/build/dist" --workpath "$ROOT/build/work" --specpath "$ROOT/build" \
  --add-data "$ROOT/osmo_ctl/web:osmo_ctl/web" \
  --collect-submodules bleak \
  --collect-submodules dbus_fast \
  --collect-submodules uvicorn \
  --exclude-module tkinter \
  --exclude-module PySide6.QtWebEngineCore --exclude-module PySide6.QtWebEngineWidgets \
  --exclude-module PySide6.QtQml --exclude-module PySide6.QtQuick --exclude-module PySide6.QtPdf \
  --exclude-module pytest --exclude-module httpx \
  "$ROOT/packaging/entry.py"

echo "== 릴리스 폴더 구성 =="
mkdir -p "$ROOT/dist"
rm -rf "$OUT"
cp -a "$ROOT/build/dist/osmo-ctl" "$OUT"
cp "$ROOT/config.example.toml" "$ROOT/README.md" "$ROOT/README_LINUX.md" "$ROOT/README_VIDEO_SYNC.md" \
   "$ROOT/packaging/osmo-ctl.svg" "$OUT/"
mkdir -p "$OUT/tools" && cp "$ROOT/tools/osmo_sync_report.py" "$OUT/tools/"
cp -r "$ROOT/docs" "$OUT/docs"
cp "$ROOT/packaging/install.sh" "$OUT/install.sh"
cp "$ROOT/scripts/bt_enable_experimental.sh" "$OUT/bt_enable_experimental.sh"
chmod +x "$OUT/install.sh" "$OUT/bt_enable_experimental.sh" "$OUT/osmo-ctl"

echo "== 실행 확인 =="
"$OUT/osmo-ctl" --help > /dev/null
QT_QPA_PLATFORM=offscreen timeout 20 "$OUT/osmo-ctl" doctor > /dev/null || true

tar -C "$ROOT/dist" -czf "$ROOT/dist/$NAME.tar.gz" "$NAME"
echo
echo "완료:"
echo "  폴더: $OUT"
echo "  배포: $ROOT/dist/$NAME.tar.gz ($(du -h "$ROOT/dist/$NAME.tar.gz" | cut -f1))"
