# Osmo 녹화 영상 동기화 — `osmo_sync_report` / `align`

여러 대의 Osmo Action 5 Pro로 녹화한 영상을 **프레임 단위로 맞추고**, 세션별로 정리하고, 필요하면 맞춘 영상을 잘라 만드는 방법입니다.
녹화 장비 설치·운영은 [README.md](README.md)와 OS별 문서([Linux](README_LINUX.md) / [WSL](README_WSL.md))를 보세요.

## 1. 원리

- 같은 녹화 시작 명령을 보내도 카메라마다 실제 시작이 최대 ~0.4초 다르고, 매번 다릅니다. 카메라 시계도 서로 수십 초씩 어긋나 있습니다.
- 그래서 녹화 중 osmo-ctl이 **PC 시스템 시각**을 매 정각 초 직후에 모든 카메라로 보내고(GPS 데이터 푸시, 기본 5Hz),
  카메라는 받은 값을 **영상 프레임마다** DJI 메타데이터 트랙(`djmd`)에 저장합니다. RTK 위치가 유효하면 위치도 함께 저장됩니다.
- 저장된 초 값이 바뀌는 프레임 = 알려진 PC 시각이므로, 이 표시로 모든 카메라의 영상을 같은 시간축에 놓을 수 있습니다.
- 정확도: 카메라 간 편차는 보통 1프레임 이내(60fps에서 8~17 ms). 프레임의 절대 PC 시각은 BLE 전달 지연(수십 ms)만큼 늦고,
  PC 시계 정확도를 따릅니다 (CAR-PC는 NTP 동기화 확인).

**전제**: 녹화할 때 osmo-ctl이 켜져 있고 GPS 송신이 켜져 있어야 합니다(`[gps] enabled = true`, 앱 상단 `GPS: … 송신`).
송신이 없던 영상은 시각 표시가 없어 정렬할 수 없습니다. RTK가 없어도 시각은 항상 보내므로 정렬은 됩니다.

## 2. 어떤 도구를 쓰나요

| 도구 | 필요한 것 | 용도 |
|---|---|---|
| `tools/osmo_sync_report.py` (권장) | Python 3.11+ 만 (pip 설치 불필요), `--trim`은 ffmpeg | 녹화 파일만으로 세션 구분, 카메라별 오프셋, 파일 정리, GPS CSV, 맞춘 영상 만들기. **CAR-PC 없이 영상만 있는 PC(Windows 포함)에서 실행 가능** |
| `osmo-ctl align` | osmo-ctl 설치 | SD 카드를 바로 읽어 카메라 간 시작 차이와 잘라야 할 프레임 수를 빠르게 확인 |

일반적인 순서: **SD 카드를 리더로 PC에 연결 → `osmo_sync_report.py --import <저장소>` → (필요하면) `--trim`**
(이미 한 폴더에 복사해 둔 영상은 `--organize --apply`로 정리)

## 3. `osmo_sync_report.py` — 동기화 리포트

### 3-0. SD 카드에서 바로 가져오기 (`--scan`, `--import`)

카드 리더 여러 개로 SD 카드를 PC에 연결한 뒤:

```bat
python tools\osmo_sync_report.py --scan                              :: 연결된 SD 카드 목록
python tools\osmo_sync_report.py --import D:\data\osmo               :: 연결된 카드 전부 가져오기
python tools\osmo_sync_report.py --import D:\data\osmo E:\ F:\       :: 카드 지정
python tools\osmo_sync_report.py --import D:\data\osmo --trim        :: 가져오면서 맞춘 영상까지
```

```
  E:\          SD_Card   256 GB (사용 0.3 GB)  82JXM9P00B7CXJ   MP4 2개  2026-12-16 14:47 ~ 2026-12-16 15:46  새 파일 2개
  F:\          SD_Card   256 GB (사용 0.3 GB)  82JXM9M00B7AAW   MP4 2개  2026-12-16 14:46 ~ 2026-12-16 15:46  새 파일 2개
```

- SD 카드 = `DCIM` 폴더에 MP4가 있는 드라이브. 카드가 없는 리더 슬롯은 건너뜁니다. 카드는 볼륨 이름이 아니라
  영상에 기록된 **카메라 시리얼**로 구분합니다.
- **카드는 건드리지 않습니다 (복사만).** 카드 정리는 카메라에서 포맷하세요.
- 카드마다 동시에 복사합니다 (리더를 서로 다른 USB 포트에 꽂으면 빠름, UHS-I 리더 기준 카드당 ~90 MB/s).
  복사 후 크기를 확인하고, 이미 가져온 파일(`import_log.jsonl`)은 건너뛰므로 중간에 끊겨도 다시 실행하면 이어서 합니다.
- 저장소 구조 (날짜 = 세션 시작의 PC 날짜):

```
D:\data\osmo\
  20261216\
    S01_20261216-144652\              ← 세션 폴더: 3-1과 같음 (영상, S01_sync.json, S01_gps.csv, synced/)
    S02_...\
    _unsynced\ (lrf\)                 ← 시각 데이터 없는 영상, LRF 미리보기 (공유 불필요)
    sync_report.json                  ← 그날의 종합 리포트
  cameras.json                        ← 지금까지 가져온 카메라 시리얼
  import_log.jsonl                    ← 가져온 카드 파일 기록
```

- **카드를 나눠 가져와도 됩니다** (리더가 카메라 수보다 적을 때, 카드를 나중에 회수했을 때, 카메라가 늘었을 때).
  가져올 때마다 그날 폴더 전체를 다시 분석해서, 나중에 들어온 카메라도 같은 시간의 기존 세션에 합쳐집니다.
  기존 세션 폴더의 이름·번호는 그대로 유지하고 `S01_sync.json`/`S01_gps.csv`만 다시 만듭니다
  (세션 시작이 바뀌어 맞지 않게 된 이전 `--trim` 영상은 지우고 알려줌 → `--trim` 다시 실행).
- 세션마다 **카메라 대수와 시리얼**을 기록합니다 (`camera_count`, `serials`). 처음 보는 시리얼의 카메라가 들어오면
  알려줍니다: `※ 새 카메라 82JXM9M00B7AAW (…): 20261216/S01_20261216-144652 (1→2대, 기존 세션)`.
- **WSL에서는 SD 카드가 보이지 않습니다** (부팅 후 꽂은 이동식 드라이브는 자동 연결 안 됨). Windows용
  Python 3.11+로 실행하세요.

**Linux (CAR-PC, Ubuntu 24.04)** — 같은 스크립트, 시스템 Python 3.12로 실행합니다 (pip 설치 불필요).

```bash
python3 tools/osmo_sync_report.py --scan                       # 카드 목록 (마운트 안 된 카드도 알려줌)
python3 tools/osmo_sync_report.py --import /data/osmo           # 마운트된 카드 전부 가져오기
python3 tools/osmo_sync_report.py --import /data/osmo --mount   # 마운트 안 된 카드를 읽기 전용으로 마운트한 뒤 가져오기
python3 tools/osmo_sync_report.py --import /data/osmo /media/$USER   # 그 폴더 아래 카드 전부
```

- 데스크톱에 로그인해 있으면 카드를 꽂을 때 `/media/<사용자>/SD_Card`, `SD_Card1` …로 자동 마운트됩니다
  (볼륨 이름이 같아서 뒤에 숫자가 붙음). 카드는 `lsblk`로 찾으므로 다른 위치에 마운트해도 됩니다.
- ssh로만 접속하는 등 자동 마운트가 안 되면 `--scan`이 `마운트되지 않은 SD 카드: /dev/sdc1 …`로 알려줍니다.
  `--mount`는 `udisksctl mount -o ro`로 **읽기 전용** 마운트합니다. 권한 오류(`Not authorized`)가 나면
  `sudo mkdir -p /mnt/sd1 && sudo mount -o ro /dev/sdc1 /mnt/sd1` 후 `--import /data/osmo /mnt/sd1`.
- 다 쓴 카드는 `udisksctl unmount -b /dev/sdc1` (또는 파일 관리자의 꺼내기) 후 뺍니다.
- `--trim`을 쓰려면 `sudo apt install ffmpeg`.

```bash
python3 tools/osmo_sync_report.py /data/rec                    # 리포트: /data/rec/sync_report.json
python3 tools/osmo_sync_report.py /data/rec -o report.json     # 리포트 경로 지정
```

- `/data/rec`: MP4가 한 폴더에 모두 있어도 되고, 카메라별 하위 폴더(이름·깊이 무관)여도 됩니다. LRF 미리보기 파일은 무시합니다.
- 카메라는 폴더 이름이나 장착 위치가 아니라 **영상에 기록된 시리얼**로 구분합니다 (배터리·SD 카드 교체 때
  카메라 위치가 바뀌어도 시리얼은 그대로이므로). 리포트의 `serials`에 발견된 카메라 시리얼 목록이 나옵니다.
- 시간이 겹치는 파일끼리 세션으로 묶고, 세션마다 카메라별 `offset_ms`, `trim_start_frames`(앞에서 자를
  프레임), 첫 프레임의 PC 시각을 기록합니다.
- 긴 녹화는 카메라가 약 16 GiB(4K60에서 ~34분)마다 파일을 나눕니다. 나뉜 파일도 각 파일의 시각 표시로 자리를 잡으므로
  같은 세션에 올바르게 이어집니다 (파일 경계에서 프레임이 빠지는 카메라가 있어도 맞음).

| 옵션 | 설명 |
|---|---|
| `-o PATH` | JSON 리포트 경로 (기본 `SOURCE/sync_report.json`) |
| `--organize` | 세션 폴더로 정리할 계획만 출력 (옮기지 않음) |
| `--apply` | `--organize` 계획대로 실제로 옮김 |
| `--undo` | 리포트에 기록된 정리를 되돌림 |
| `--timecode` | 영상의 타임코드·생성 시각을 첫 프레임의 PC 시각으로 바꿈 (파일 직접 수정, 3-4). `--import`는 항상 적용 |
| `--trim` | 세션마다 카메라별로 맞춘 영상을 만듦 (ffmpeg 필요) |
| `--ffmpeg PATH` | ffmpeg 실행 파일 (기본: PATH에서 찾음) |
| `--scan` | 연결된 SD 카드 목록 |
| `--import TARGET` | SD 카드의 영상을 `TARGET/<날짜>/` 로 복사·정리 (카드 경로를 주지 않으면 연결된 카드 전부) |
| `-q` | 요약 출력 생략 |
| `--stored-utc-offset HOURS` | 카메라에 저장된 시각 − UTC (기본 −1, osmo-ctl 송신 규칙). 보통 바꿀 일 없음 |

### 3-1. 파일 정리 (세션 폴더로 이동)

```bash
python3 tools/osmo_sync_report.py /data/rec --organize          # 계획만 출력
python3 tools/osmo_sync_report.py /data/rec --organize --apply  # 실제 이동
python3 tools/osmo_sync_report.py /data/rec --undo              # 원래 위치로 되돌림
```

```
/data/rec/
  S01_20261215-154805/
    S01_82JXM9K00B734T_20261215-154805.MP4   ← S<nn>_<시리얼>_<첫 프레임 PC 시각>
    S01_82JXM9P00B7CXJ_...
    S01_sync.json, S01_gps.csv    ← 공유할 때는 세션 폴더만 전달하면 됨
  _unsynced/lrf/S01_82JXM9K00B734T_20261215-154805.LRF  ← 저해상도 미리보기(공유 불필요)
  _unsynced/82JXM9K00B734T_DJI_...MP4      ← 시각 데이터가 없어 동기화할 수 없는 파일
  sync_report.json                ← file = 새 경로, original_file = 원래 경로, organize.moves = 이동 기록
```

- 세션 폴더 이름은 세션의 공통 시작 시각(PC 로컬 시간)이고, 파일 이름에는 카메라 시리얼과 **그 파일 첫 프레임의
  PC 시각**이 들어갑니다 (순차로 시작했거나 나뉜 파일의 두 번째 조각이면 세션 시작과 다름). 카메라가 붙인 원래 이름(`DJI_<카메라 시계>_<번호>_D.MP4`, 카메라 시계는 PC와 수십 초까지
  어긋남)은 `S01_sync.json`의 `camera_file`에 남습니다.
- 옮길 자리에 같은 이름의 파일이 하나라도 있으면 아무것도 옮기지 않습니다. 같은 드라이브 안에서 이름만
  바꾸므로 복사 공간이 들지 않습니다.
- 정리된 폴더에 다시 실행해도 됩니다 (이미 제자리면 옮기지 않음). `--undo`는 여러 번 정리한 것도 한 번에 처음
  위치로 되돌립니다. (`--trim`으로 만든 영상은 되돌리기 대상이 아닙니다.)

### 3-2. 세션 파일 (매번 생성, 세션 폴더 `S01_<시작시각>/` 안)

- `S01_sync.json`: 세션의 카메라별 영상 파일과 **세션 프레임** 대응. 세션 프레임 0 = 모든 카메라의 같은 순간
  (마지막으로 녹화를 시작한 카메라의 첫 프레임). **파일 프레임 = 세션 프레임 − `first_session_frame`**
  (음수 = 그 카메라가 그만큼 먼저 시작함). 카메라별 첫 파일의 `skip_frames`만큼 앞을 건너뛰면 모든 카메라가 맞음.
  필드 설명은 JSON 안의 `file_fields`/`gps_columns`에 있음. 경로는 JSON 파일 기준 상대 경로.
- `S01_gps.csv`: 세션 프레임 0부터 **1초에 한 줄**의 GPS (`session_frame, t_s, pc_time_utc, lat, lon, alt_m,
  age_s`). 녹화 중 osmo-ctl이 카메라로 보낸 GPS/RTK 값이 영상의 메타데이터 트랙에 프레임마다 저장되어 있고,
  이 파일이 그 값을 꺼낸 것입니다 (모든 카메라에 같은 값). `lat/lon` 빈칸 = 위치 없음(RTK Fix 아님),
  `age_s` > 2 = 송신이 끊김 (위치가 같거나 RTK Fix가 없어도 시각이 1초마다 바뀌므로 보통 0~1초, WSL2에서는
  ~1.1초까지). 첫 줄의 `age_s`가 빈칸이면 세션 시작 직후라 아직 판단할 수 없는 것.

### 3-3. 맞춘 영상 만들기 (선택, ffmpeg 필요)

```bash
python3 tools/osmo_sync_report.py /data/rec --trim                       # ffmpeg가 PATH에 있을 때
python3 tools/osmo_sync_report.py /data/rec --trim --ffmpeg /path/ffmpeg
```

- 세션마다 카메라별로 `S01_<시작시각>/synced/S01_<시리얼>.MP4`: 세션 프레임 0부터 공통 끝까지.
- 카메라가 나눈 긴 녹화(16 GiB)는 **조각별로** 자릅니다 (`S01_<시리얼>_p1.MP4`, `_p2.MP4` …, JSON에 조각마다
  `first_session_frame`). 이어 붙이면 파일 경계에서 프레임이 빠진 카메라(실측 3프레임)는 프레임을 세는 도구에서
  그만큼 어긋나기 때문입니다.
- 재인코딩 없이 복사만 하므로 빠르고 화질 손실이 없습니다. 자르는 위치가 키프레임(1초 간격) 사이라 MP4 edit
  list로 정확한 프레임부터 재생되게 합니다 (ffmpeg/OpenCV/VLC 등은 지원, edit list를 무시하는 도구는 최대 1초
  앞부분이 더 보임).
- `S01_sync.json`이 잘린 영상을 가리키도록 갱신됩니다 (`trimmed: true`, 원본은 `original_files`).
- 잘린 영상에는 DJI 메타데이터(GPS)가 없습니다. GPS는 `S01_gps.csv`를 사용하세요.
- 원본은 그대로 남으므로, 원본 크기만큼의 디스크 공간이 더 필요합니다.
- 잘린 영상의 타임코드는 세션 시작의 PC 시각입니다 (모든 카메라 같은 값).

### 3-4. 타임코드 (PC 시각, `--import`는 자동)

```bash
python3 tools/osmo_sync_report.py /data/rec --organize --apply --timecode
```

- 카메라가 쓰는 타임코드는 카메라마다 제각각인 값이고, 생성 시각·파일 이름의 시각은 카메라 시계라 PC와
  수십 초까지 어긋납니다. `--timecode`는 영상마다 **타임코드 = 첫 프레임의 PC 로컬 시각**(`hh:mm:ss;ff`,
  59.94 drop-frame), MP4 생성 시각 = 같은 시각(초 단위), 파일 수정 시각 = 녹화 끝 시각으로 바꿉니다.
- 효과: DaVinci Resolve·Premiere 등에서 **타임코드로 멀티캠 동기화**하면 자르지 않은 영상 그대로 카메라가
  맞습니다. 타임코드 차이 = `skip_frames` (S03 실측: 610·532프레임 일치). 화면에 글자가 찍히는 것은 아니고,
  탐색기·일반 재생기에서는 보이지 않습니다. ffprobe/MediaInfo에서는 `timecode`로 보입니다.
- 파일 안의 고정 크기 값만 덮어씁니다 (재인코딩 없음, 크기 그대로, 16 GB 파일도 즉시). (파일 이름의 시각은 정리할 때 이미 PC 시각)
- 카메라의 원래 값은 `S01_sync.json`의 `camera_timecode`, `camera_created_utc`에 남습니다 (`timecode_set: true`).
  한 번 적용한 폴더는 이후 실행에서도 타임코드를 계속 맞춥니다 (카메라가 나중에 추가되어 기준이 바뀌어도).
- `--import`는 SD 카드가 아닌 **복사본**에 항상 적용합니다. 이미 복사해 둔 폴더에는 위처럼 `--timecode`를 줍니다
  (그 폴더가 유일한 원본이면 주의: 타임코드·시각 값만 바뀌고 영상·GPS 데이터는 그대로입니다).

## 4. `osmo-ctl align` — SD 카드에서 바로 확인

각 카메라 SD 카드의 영상을 읽어 카메라 간 시작 차이와 맞추려면 잘라야 할 프레임 수를 보여줍니다.

```bash
osmo-ctl align /media/$USER/SD/DCIM/DJI_001     # Linux: SD 카드 마운트 경로
osmo-ctl align /mnt/e/DCIM/DJI_001              # WSL: Windows E: 드라이브
```

- SD 카드를 바꿔 가며 실행하면 결과가 누적돼 비교됩니다.
- `logs/gps_push_*.csv`(앱의 전송 로그)가 있으면 영상 첫 프레임의 PC 시각도 계산합니다 (`--logs <폴더>`로 지정, 결과는 그 폴더의 `align.jsonl`).
- 세션 정리·GPS CSV·자르기가 필요하면 3장의 `osmo_sync_report.py`를 쓰세요.

## 5. 문제 해결

| 증상 | 원인 / 조치 |
|---|---|
| 파일이 `_unsynced/`로 감 | 녹화 중 시각 송신이 없었음 (앱 꺼짐, `[gps] enabled = false`, 연결 끊김). 그 파일은 정렬 불가 |
| 같은 녹화인데 세션이 둘로 나뉨 | 어떤 카메라의 파일이 다른 카메라들과 녹화 시간이 겹치지 않음 (예: 그 카메라만 따로 녹화). 리포트의 세션별 파일 목록 확인 |
| `S01_gps.csv`의 `lat/lon`이 비어 있음 | 녹화 중 RTK Fix가 없었음 (시각 정렬에는 영향 없음) |
| `age_s`가 2초를 넘는 구간 | 그 구간에 송신이 끊김 (BLE 연결 끊김 등). 앞뒤 시각 표시로 정렬은 유지됨 |
| `--trim`이 ffmpeg를 못 찾음 | ffmpeg 설치(`sudo apt install ffmpeg`) 또는 `--ffmpeg <경로>` |
| 잘린 영상 앞부분이 최대 1초 더 보임 | 재생 도구가 MP4 edit list를 무시함. ffmpeg/VLC/OpenCV로 확인 |
| 정리를 잘못함 | `--undo`로 처음 위치로 되돌림 (`--import`는 카드 원본이 그대로 있으므로 저장소 폴더를 지우고 다시 가져오면 됨) |
| `--scan`에 카드가 안 나옴 | WSL에서 실행함 → Windows용 Python으로 실행. 또는 카드에 `DCIM` 폴더/MP4가 없음 |
| 가져온 파일을 다시 가져오고 싶음 | 저장소의 `import_log.jsonl`에서 그 줄을 지우고 다시 `--import` |
