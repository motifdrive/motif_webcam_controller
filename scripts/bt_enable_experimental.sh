#!/usr/bin/env bash
# BlueZ 실험 기능(Experimental) 켜기 — 슬립 카메라 깨우기 광고를 빠르게 보내기 위해 필요
#
# 깨우기 광고는 DJI 데모처럼 20~40 ms 간격이어야 슬립 중인 카메라가 안정적으로 받습니다.
# 광고 간격 지정(LEAdvertisement1.MinInterval/MaxInterval)은 BlueZ에서 실험 기능이라
# /etc/bluetooth/main.conf 의 [General] Experimental = true 가 필요합니다.
# 꺼져 있으면 Linux 기본 간격(약 1.28초)으로 나가서 카메라가 신호를 놓칠 수 있습니다.
#
# 변경 시 bluetooth 서비스를 재시작하므로 연결된 카메라가 잠시 끊깁니다(앱이 자동 재연결).
set -euo pipefail

CONF=/etc/bluetooth/main.conf

if grep -qE '^\s*Experimental\s*=\s*true' "$CONF"; then
  echo "[OK] BlueZ Experimental 이미 켜짐"
  exit 0
fi

echo "BlueZ Experimental 켜는 중 ($CONF)"
[[ -f "$CONF.osmo-ctl.bak" ]] || sudo cp "$CONF" "$CONF.osmo-ctl.bak"
if grep -qE '^\s*#?\s*Experimental\s*=' "$CONF"; then
  # 첫 번째 (주석 처리된) Experimental 줄을 교체. KernelExperimental 은 건드리지 않음
  sudo sed -i -E '0,/^\s*#?\s*Experimental\s*=.*/s//Experimental = true/' "$CONF"
else
  sudo sed -i '/^\[General\]/a Experimental = true' "$CONF"
fi
grep -nE '^\s*Experimental\s*=' "$CONF"

sudo systemctl restart bluetooth
for _ in $(seq 1 10); do
  bluetoothctl show 2>/dev/null | grep -q "Powered: yes" && break
  bluetoothctl power on >/dev/null 2>&1 || true
  sleep 1
done
echo "[OK] BlueZ Experimental 켜짐, bluetooth 재시작 완료"
