#!/usr/bin/env bash
# WSL2 쪽 블루투스 준비 (Windows에서 usbipd attach 한 뒤 실행)
#
# WSL2 커널은 펌웨어를 init 네임스페이스(WSL 시스템 영역)에서 찾기 때문에 Ubuntu
# 배포판의 /lib/firmware에 있는 BT 펌웨어(Intel ibt-* 등)를 읽지 못한다.
# Intel 드라이버는 request_firmware_direct를 써서 sysfs 폴백도 통하지 않는다.
# 그래서 필요한 펌웨어를 배포판 간 공유 tmpfs(/mnt/wsl)에 풀어 두고,
# 커널 펌웨어 검색 경로(firmware_class.path)를 그곳으로 지정한 뒤 드라이버를 다시 올린다.
set -euo pipefail

FW_DIR=/lib/firmware
STAGE=/mnt/wsl/firmware
FW_PATH_PARAM=/sys/module/firmware_class/parameters/path

has_adapter() { ls /sys/class/bluetooth/hci* >/dev/null 2>&1; }
has_controller() { bluetoothctl list 2>/dev/null | grep -q '^Controller'; }

# dmesg에서 로드 실패한 펌웨어를 찾아 STAGE로 복사(압축이면 풀어서). 새로 넣은 게 있으면 0.
stage_firmware() {
  local staged=1
  # Intel(btintel): "Failed to load Intel firmware file intel/ibt-....sfi (-2)"
  # Realtek(btrtl) 등 request_firmware 사용: "Direct firmware load for rtl_bt/rtl8761bu_fw.bin failed with error -2"
  local missing
  missing=$( { sudo dmesg | grep -oE 'firmware file \S+ \(-2\)' | awk '{print $3}'
               sudo dmesg | grep -oE 'Direct firmware load for \S+ failed with error -2' | awk '{print $5}'
             } | sort -u)
  for fw in $missing; do
    local names=("$fw")
    # Intel은 .sfi 다음에 같은 이름의 .ddc도 읽는다
    [[ "$fw" == *.sfi ]] && names+=("${fw%.*}.ddc")
    for name in "${names[@]}"; do
      local dst="$STAGE/$name"
      [[ -s "$dst" ]] && continue
      mkdir -p "$(dirname "$dst")"
      if [[ -f "$FW_DIR/$name" ]]; then
        cp "$FW_DIR/$name" "$dst"
      elif [[ -e "$FW_DIR/$name.zst" ]]; then
        zstd -q -d -c < "$FW_DIR/$name.zst" > "$dst"
      elif [[ -e "$FW_DIR/$name.xz" ]]; then
        xz -q -d -c < "$FW_DIR/$name.xz" > "$dst"
      else
        [[ "$name" == "$fw" ]] && echo "  펌웨어 없음: $name (sudo apt install linux-firmware)"
        continue
      fi
      echo "  펌웨어 준비: $dst"
      staged=0
    done
  done
  return $staged
}

reload_driver() {
  sudo modprobe -r btusb btintel btrtl 2>/dev/null || true
  sleep 1
  sudo modprobe btusb
}

wait_controller() {
  for _ in $(seq 1 "$1"); do has_controller && return 0; sleep 1; done
  return 1
}

echo "[1/4] 어댑터 확인"
sudo modprobe btusb
for _ in $(seq 1 10); do has_adapter && break; sleep 1; done
if ! has_adapter; then
  echo "hci 장치가 없습니다. Windows에서 'usbipd attach --wsl --busid <BUSID>' 를 먼저 실행하세요."
  exit 1
fi
ls /sys/class/bluetooth/

echo "[2/4] bluetooth 서비스 시작"
sudo systemctl restart bluetooth

if wait_controller 3; then
  echo "[3/4] 컨트롤러 정상 (펌웨어 작업 불필요)"
else
  echo "[3/4] 컨트롤러 초기화 실패 → 펌웨어 경로 지정 후 드라이버 재로드"
  echo -n "$STAGE" | sudo tee "$FW_PATH_PARAM" > /dev/null
  ok=1
  for attempt in 1 2 3; do
    stage_firmware || true
    reload_driver
    sudo systemctl restart bluetooth
    if wait_controller 10; then ok=0; break; fi
    echo "  재시도 ($attempt)"
  done
  if (( ok != 0 )); then
    echo "펌웨어를 지정해도 컨트롤러가 뜨지 않습니다."
    echo "로그: sudo dmesg | grep -i bluetooth | tail -20"
    exit 1
  fi
fi

echo "[4/4] 어댑터 전원 켜기 + 깨우기 광고 설정"
# bluetoothd 재시작 직후엔 AutoEnable이 스스로 전원을 켜는 중이라 'power on'이
# org.bluez.Error.Busy로 실패할 수 있다 → 이미 켜졌는지 보고, 아니면 잠시 후 재시도
is_powered() { bluetoothctl show 2>/dev/null | grep -q 'Powered: yes'; }
for attempt in $(seq 1 10); do
  is_powered && break
  bluetoothctl power on >/dev/null 2>&1 || true
  sleep 1
done
if ! is_powered; then
  echo "어댑터 전원을 켜지 못했습니다. 'bluetoothctl power on' 을 직접 실행해 보세요."
  exit 1
fi
"$(dirname "${BASH_SOURCE[0]}")/bt_enable_experimental.sh"
bluetoothctl show | grep -E "Controller|Name|Powered"
echo "완료. 확인: .venv/bin/python -m osmo_ctl doctor"
