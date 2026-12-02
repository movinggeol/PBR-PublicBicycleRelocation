"""타슈 재고 시계열 수집기 — 창·간격은 등록 인자가 정한다 (docs/구현/COLLECTOR.md).

운영 등록은 **매일(휴일 포함) 00:00–23:50·10분**(24시간 — 2026-09-14, 1.26.206)이고,
인자를 주지 않았을 때의 파라미터 기본값은 평일 09~17시다.

**한 번 실행 = 한 틱.** 창 밖이면 아무 것도 하지 않고 끝난다. Windows 작업
스케줄러는 요일만 알고 **공휴일을 모르므로**, 휴일을 거르는 실질적 방어선은
여기 창 가드다.

받아 오는 일 자체는 루트의 tashu.py가 한다 — step0 수집·웹의 실시간 재고 대조와
같은 클라이언트를 써야 컬럼 규약(x_pos가 위도)이 두 곳으로 갈리지 않는다.

    python tools/collect_stock.py            # 한 틱 (스케줄러가 부르는 형태)
    python tools/collect_stock.py --status   # 수집 현황만 (API 호출 안 함)
    python tools/collect_stock.py --loop     # 창이 끝날 때까지 상주

등록·일시정지·중지는 scripts/collector.ps1이 담당한다.
"""
from __future__ import annotations

import argparse
import csv
import ctypes
import sys
import time
from datetime import date, datetime, time as clock, timedelta
from pathlib import Path
from typing import Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

import db
import tashu
from project_config import DATA_ROOT, STOCK_TICK_MINUTES, is_holiday

DEFAULT_WINDOW = "09:00-17:00"
# 틱 간격의 정본은 `project_config.STOCK_TICK_MINUTES`다 — 분석 쪽(실험 · 웹)이 같은 값을 읽는다.
DEFAULT_INTERVAL = STOCK_TICK_MINUTES

# 원천 관측이라 pp_data(산출물)가 아니라 raw_data에 둔다.
# 파이프라인 산출물이 아니므로 ensure_output_dirs()에 얹지 않고 여기서 만든다.
HISTORY_DIR = DATA_ROOT / "raw_data" / "재고이력"
LOG_NAME = "collect_log.csv"
LOG_HEADER = ("logged_at", "observed_at", "status", "stations", "detail")

# SetThreadExecutionState: 시스템 유휴 타이머를 리셋한다.
ES_SYSTEM_REQUIRED = 0x00000001


# ---- 창·격자 ----

TASK_NAME = "PBR재고수집"


def registered_args() -> Optional[dict]:
    """작업 스케줄러에 **실제로 등록된** 창·간격을 되읽는다. 없으면 None.

    이게 없으면 `--status`가 파라미터 **기본값**(09:00-17:00)으로 결측을 세서,
    창을 넓혀 등록해 둔 뒤에도 옛 기준으로 보고한다 — 07~22시로 등록했는데
    "하루 49틱 기대"라고 말하는 식이다. 실제로 그랬다(1.26.55).

    `scripts/collector.ps1`의 `Get-RegisteredArgs`가 하는 일과 **같은 것**이다.
    두 경로가 다른 답을 내면 어느 쪽을 믿어야 할지 알 수 없으므로 여기도 둔다.
    """
    import os
    import re
    import subprocess

    # ⚠️ **이름만으로 부르지 않는다.** `schtasks`는 System32에 있는데 PATH에
    # 그 자리가 없는 환경이 있다(이 저장소에서 실제로 겪었다 — 파일은 있고
    # 전체 경로로는 종료 코드 0인데 이름으로는 FileNotFoundError였다).
    # 그러면 아래 `except OSError`가 삼키고 **낡은 기본값으로 조용히 물러난다** —
    # 이 함수가 막으려던 바로 그 일이 다시 일어난다(1.26.120).
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidates = [os.path.join(system_root, "System32", "schtasks.exe"), "schtasks"]

    done = None
    for exe in candidates:
        try:
            done = subprocess.run(
                [exe, "/query", "/tn", TASK_NAME, "/xml", "ONE"],
                capture_output=True, timeout=10)
            break
        except (OSError, subprocess.SubprocessError):
            continue
    if done is None:
        return None
    if done.returncode != 0:
        return None

    # ⚠️ **"예외가 안 났다"를 "맞게 읽었다"로 쓰지 마라.** `bytes.decode("utf-16")`은
    # 길이가 **짝수이기만 하면** ASCII 바이트에도 예외를 내지 않고 깨진 글자를
    # 돌려준다. 그래서 예전 루프는 utf-16을 먼저 시도해 놓고 그 결과로 `break`했고,
    # 출력 길이에 따라 **되기도 하고 안 되기도 했다**(도로 수집 작업은 홀수라
    # utf-16이 예외를 내 utf-8로 넘어갔고, 재고 작업은 짝수라 깨진 채 통과했다).
    # 읽은 것이 **실제로 그 XML인지** 확인하고 받아들인다(1.26.120).
    text = ""
    for encoding in ("utf-8-sig", "utf-16", "cp949"):
        try:
            candidate = done.stdout.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
        if "<Task" in candidate:      # 스케줄러 XML의 뿌리 요소
            text = candidate
            break
    if "--window" not in text:
        return None

    found = {}
    if (m := re.search(r"--window\s+(\S+)", text)):
        found["window"] = m.group(1)
    if (m := re.search(r"--interval\s+(\d+)", text)):
        found["interval"] = int(m.group(1))
    # 요일 범위도 되읽는다 — `/collect`가 멈춤 판정 기준(매일 2일 · 평일만
    # 4일)을 고르는 데 쓴다(1.26.262).
    found["include_holidays"] = "--include-holidays" in text
    return found or None


def parse_window(text: str) -> Tuple[clock, clock]:
    """'09:00-17:00' → (09:00, 17:00)."""
    try:
        start_text, end_text = text.split("-")
        start = datetime.strptime(start_text.strip(), "%H:%M").time()
        end = datetime.strptime(end_text.strip(), "%H:%M").time()
    except ValueError:
        raise SystemExit(f"수집 창을 읽을 수 없습니다: {text!r} (예: 09:00-17:00)")
    if start >= end:
        raise SystemExit(f"수집 창의 끝이 시작보다 늦어야 합니다: {text!r}")
    return start, end


def tick_of(stamp: datetime, start: clock, interval: int) -> datetime:
    """가장 가까운 틱 격자로 반올림한다.

    스케줄러는 09:00:03처럼 몇 초 늦게 깨우고, 부하가 걸리면 09:09:58에 깨우기도
    한다. 격자에 맞춰 두지 않으면 **날짜가 다른 같은 시각끼리 대조가 어긋난다** —
    시간대별 프로파일을 내는 것이 목적이므로 이 정렬이 데이터의 값어치를 정한다.
    """
    anchor = datetime.combine(stamp.date(), start)
    step = timedelta(minutes=interval)
    return anchor + round((stamp - anchor) / step) * step


def window_state(stamp: datetime, start: clock, end: clock, interval: int,
                 *, include_holidays: bool = False
                 ) -> Tuple[Optional[datetime], bool, str]:
    """(틱, 수집해도 되는가, 건너뛰는 이유).

    요일 가드는 **어느 날에 받아올지**만 정한다. 둘 다 창 가드는 그대로 지킨다.
    `--force`처럼 둘 다 풀어 버리면 등록한 창이 무의미해져 아무 시각에나 틱이
    들어오고 격자 대조가 깨진다.

    | 옵션 | 평일 | 휴일 | 쓰는 곳 |
    | --- | --- | --- | --- |
    | (없음) | ✅ | ❌ | 파라미터 기본값 — 지금 운영에서는 쓰지 않는다 |
    | `include_holidays` | ✅ | ✅ | **두 PC 모두 이것이다**(2026-09-03부터, 두_PC_작업.md 0장) |

    옛 B PC 휴일 전담 분담용이던 휴일 전용(`--holidays-only`)은 2026-09-03에 분담을 폐기했고
    1.26.431에서 옵션을 제거했다.

    ⚠️ 이것은 **관측을 남기는 범위**지 분석의 `--day-type`이 아니다. 평일과 휴일을
    섞어 통계를 내지 말라는 규약은 그대로다 — 거를 때는
    `db.load_stock_history(day_type=...)`을 쓴다(3장).
    """
    if is_holiday(stamp.date()) and not include_holidays:
        return None, False, "휴일(주말·공휴일)"
    tick = tick_of(stamp, start, interval)
    lower = datetime.combine(tick.date(), start)
    upper = datetime.combine(tick.date(), end)
    if not lower <= tick <= upper:
        return tick, False, f"수집 창({start:%H:%M}~{end:%H:%M}) 밖"
    return tick, True, ""


def expected_ticks(start: clock, end: clock, interval: int) -> int:
    """하루에 기대되는 틱 수(양 끝 포함)."""
    span = datetime.combine(date.min, end) - datetime.combine(date.min, start)
    return int(span.total_seconds() // 60 // interval) + 1


# 창을 넓힌 **시각**들. 🔴 **오늘 창을 모든 날에 적용하면 옛 날짜가 통째로 결측이
# 된다** — 09~17시에 49틱을 다 채운 2026-08-25가 97틱 기준으로 '48 결측'이 되고,
# 그래서 '온전한 날'이 영영 0일이었다(2026-09-14 발견). 그때 등록돼 있던 창으로 판정한다.
#
# 🔴 **날짜가 아니라 시각이다** (1.26.277). 창은 낮에 `install`을 다시 돌려 **그날 안에서**
# 바뀌는데, 예전에는 날짜로 적어 경계일을 하루 내내 한쪽 창으로 셌다. 2026-09-14는
# 저녁에 24시간이 들었는데 이력표가 09-15로 적고 있어 07~23시(97틱) 기준으로 100틱을
# 세고 `온전`이라 했다(23:10~23:50 틱이 창 안의 빈자리를 메웠다). 시각은 창을 바꾼
# 커밋이고, 그날 옛 창 밖에서 처음 찍힌 틱(08-27 17:10 · 09-14 23:10)이 그 뒤임을
# 뒷받침한다. 옛 창과 새 창이 겹치는 시간대는 어느 쪽으로 세도 같으므로 경계일의
# 결과는 이 시각이 몇 시간 어긋나도 거의 움직이지 않는다.
# ⚠️ **창을 바꾸면 여기 한 줄 추가한다** — 근거는 docs/기록/버전관리.md의 해당 판.
WINDOW_HISTORY: Tuple[Tuple[datetime, clock, clock, int], ...] = (
    (datetime(2026, 8, 27, 14, 46), clock(7, 0), clock(22, 0), 10),    # 1.25.1 · 199ca27
    (datetime(2026, 9, 3, 11, 23), clock(7, 0), clock(23, 0), 10),     # 1.26.106 · 96aa3cf
    (datetime(2026, 9, 14, 17, 27), clock(0, 0), clock(23, 50), 10),  # 1.26.206 · 1394072 — 24시간
)
FIRST_WINDOW = (clock(9, 0), clock(17, 0), 10)


def window_at(moment: datetime) -> Tuple[clock, clock, int]:
    """그 **시각**에 등록돼 있던 수집 창 — 이력보다 앞이면 최초 창(09~17시)."""
    chosen = FIRST_WINDOW
    for since, start, end, interval in WINDOW_HISTORY:
        if moment >= since:
            chosen = (start, end, interval)
    return chosen


def expected_slots_on(day: date, until: Optional[datetime] = None) -> list:
    """그날 기대되는 격자 슬롯(시각 목록). **슬롯마다 그 시각의 창**으로 가린다.

    창이 그날 안에서 바뀌었으면 바뀌기 전은 옛 창, 뒤는 새 창으로 센다. `until`을
    주면 그 시각까지만 — 진행 중인 오늘을 하루치 기대로 세면 아직 오지 않은 틱이
    결측으로 잡혀 결손 합계가 시각마다 흐른다(2026-09-22 확인).

    **하루를 창이 바뀐 시각(`WINDOW_HISTORY`)으로 잘라 구간마다 격자를 바로 센다**(2026-12-02 점검).
    예전에는 하루 1,440분을 한 분씩 돌며 창을 물었다 — `/collect`가 90일치를 셀 때 12만 9,600번이라
    점검에서 956ms, 다시 잰 값 754ms였고, 구간으로 세면 54ms · 10ms다. 결과는 같다: `window_at(t)`는 `WINDOW_HISTORY`의 시각에서만
    바뀌므로 한 구간 안에서는 창이 일정하고, 그 안의 슬롯은 `시작 + 간격의 배수`이면서 `시작 이상
    끝 이하`인 분이다(`tests/test_stock_history.py`가 옛 구현 사본과 대조한다).
    """
    one_minute = timedelta(minutes=1)
    day_start = datetime.combine(day, clock(0, 0))
    stop = day_start + timedelta(days=1)
    if until is not None:
        stop = min(stop, until + timedelta(seconds=1))
    if stop <= day_start:
        return []

    # 창이 바뀌는 분. 옛 구현이 보는 시각은 **분 격자**뿐이므로, 바뀐 시각이 분 사이에 있으면 다음 분부터 새 창이다.
    cuts = {day_start}
    for since, *_ in WINDOW_HISTORY:
        if day_start < since < stop:
            cut = day_start - ((day_start - since) // one_minute) * one_minute      # 분 단위 올림
            if cut < stop:
                cuts.add(cut)
    bounds = sorted(cuts) + [stop]

    slots = []
    for seg_lo, seg_hi in zip(bounds, bounds[1:]):
        start, end, interval = window_at(seg_lo)
        anchor = datetime.combine(day, start)
        if (anchor - day_start) % one_minute:       # 시작이 분 격자 위에 없으면 슬롯이 하나도 안 잡힌다
            continue
        step = timedelta(minutes=interval)
        last = datetime.combine(day, end)
        # 구간 시작 이상인 첫 격자 칸(anchor + 간격의 배수)
        t = anchor + -((anchor - max(seg_lo, anchor)) // step) * step
        while t <= last and t < seg_hi:
            slots.append(t)
            t += step
    return slots


# ---- 절전 ----

def keep_awake() -> None:
    """시스템 유휴 타이머를 리셋하려고 부른다 — **모던 대기 PC에서는 절전을 못 막는다.**

    처음에는 *"10분마다 도는 틱이 절전 임계값을 계속 밀어낸다"* 고 믿고 넣었다.
    집환경(모던 대기) 실측은 반대였다(2026-09-22, 1.26.276). 09-14에 전원을 꽂은 채
    틱 30개가 모두 이것을 불렀는데도 화면이 꺼지고 정확히 296분(설정 5시간) 뒤 절전
    단계에 들었고, 그 뒤로 틱이 끊겼다. 배터리에서도 같다(09-22, 설정 4시간). 수집을
    지키는 것은 이 호출이 아니라 **전원 설정**이다 — 전원 연결 시 절전 '안 함'
    (docs/구현/COLLECTOR.md 7장).

    다른 기기에서는 도울 수 있고 해가 없어 남겨 둔다. 실패해도 수집은 그대로 진행한다.
    """
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(ES_SYSTEM_REQUIRED)
    except (AttributeError, OSError):
        pass


# ---- 기록 ----

def write_log(observed_at: str, status: str, stations: int, detail: str = "") -> None:
    """수집 로그 한 줄. **결측을 구분하기 위해 실패도 반드시 남긴다.**

    이게 없으면 나중에 '이 시각은 API가 죽어서 없다'와 '재고가 정말 0이었다'를
    구분할 수 없다.
    """
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    path = HISTORY_DIR / LOG_NAME
    is_new = not path.exists()
    with path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        if is_new:
            writer.writerow(LOG_HEADER)
        writer.writerow([datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                         observed_at, status, stations, detail])


def append_csv_backup(tick: datetime, frame: pd.DataFrame) -> Path:
    """일별 CSV 백업(정본은 DB). 파일 하나가 하루치다."""
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    path = HISTORY_DIR / f"stock_{tick:%Y-%m-%d}.csv"
    rows = frame[["station_id", "stock"]].copy()
    rows.insert(0, "observed_at", tick.strftime("%Y-%m-%d %H:%M"))
    rows.to_csv(path, mode="a", header=not path.exists(),
                index=False, encoding="utf-8")
    return path


# ---- 수집 ----

def collect_once(tick: datetime, *, dry_run: bool = False) -> int:
    """한 틱을 받아 저장하고 저장한 행 수를 돌려준다. 실패는 TashuError로 올라간다."""
    frame = tashu.fetch_stations()
    fetched_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    observed_at = tick.strftime("%Y-%m-%d %H:%M")

    if dry_run:
        print(f"[모의] {observed_at} · {len(frame)}곳 — 저장하지 않았습니다.")
        return len(frame)

    with db.session() as conn:
        rows = db.save_stock_snapshot(conn, observed_at, frame, fetched_at)
        # 이름·좌표는 하루 한 번만. 그날 첫 틱이 실패했으면 다음 틱이 대신 남긴다.
        observed_on = tick.strftime("%Y-%m-%d")
        if not db.has_stock_master(conn, observed_on):
            db.save_stock_master(conn, observed_on, frame)

    append_csv_backup(tick, frame)
    return rows


def tick_already_collected(observed_at: str) -> bool:
    """그 슬롯이 이미 찼는가. 늦게 도는 틱이 정시 값을 덮어쓰는 것을 막는 데 쓴다."""
    with db.session() as conn:
        return db.has_stock_tick(conn, observed_at)


def run_tick(stamp: datetime, start: clock, end: clock, interval: int,
             *, force: bool = False, dry_run: bool = False,
             include_holidays: bool = False) -> int:
    """창 가드 → 수집 → 로그. 종료 코드를 돌려준다(0 성공·건너뜀, 1 실패)."""
    tick, allowed, reason = window_state(stamp, start, end, interval,
                                         include_holidays=include_holidays)
    if not allowed and not force:
        print(f"[건너뜀] {reason} — {stamp:%Y-%m-%d %H:%M}")
        return 0
    if tick is None:                      # --force로 휴일에 수집하는 경우
        tick = tick_of(stamp, start, interval)

    observed_at = tick.strftime("%Y-%m-%d %H:%M")
    # 이미 채운 격자 슬롯은 건드리지 않는다. 스케줄러가 놓친 틱을 뒤늦게 따라잡도록
    # 열어 둔 이상(StartWhenAvailable, 1.26.269) 정시에 받은 값이 몇 분 밀린 값으로
    # 갈아 끼워질 수 있어서다 — 격자 정렬이 이 데이터의 값어치이므로 먼저 지킨다.
    # 저장이 아니라 **API 호출 전에** 막는다. 헛되이 부를 이유가 없다.
    if not force and not dry_run and tick_already_collected(observed_at):
        print(f"[건너뜀] 이미 채운 격자 — {observed_at}")
        return 0

    keep_awake()
    try:
        rows = collect_once(tick, dry_run=dry_run)
    except tashu.TashuError as err:
        write_log(observed_at, "실패", 0, str(err))
        print(f"[실패] {observed_at} — {err}")
        return 1
    except Exception as err:              # noqa: BLE001 — 어떤 실패든 로그 한 줄은 남긴다
        # 🔴 **API 말고 이쪽 실패도 줄을 남긴다** (1.26.408). DB 잠금(60초 뒤
        # `OperationalError`)이나 Excel이 연 CSV의 `PermissionError`는 예전에 그대로 빠져나가
        # 줄 없이 사라졌다(pythonw라 트레이스백도 없다). 그러면 `--status`가 그 공백을
        # "수집기가 아예 실행되지 않은 구간"으로 단정했다 — 틀린 안심이다.
        detail = f"{type(err).__name__}: {err}"
        try:
            write_log(observed_at, "실패", 0, detail)
        except OSError as log_err:        # 로그 파일까지 잠겼으면 화면에라도 남긴다
            print(f"[경고] 수집 로그를 쓰지 못했습니다: {type(log_err).__name__}: {log_err}")
        print(f"[실패] {observed_at} — {detail}")
        return 1

    if dry_run:
        return 0                          # 안내는 collect_once가 이미 했다
    write_log(observed_at, "성공", rows)
    print(f"[수집] {observed_at} · {rows}곳")
    return 0


def run_loop(start: clock, end: clock, interval: int, *, dry_run: bool = False,
             include_holidays: bool = False) -> int:
    """창이 끝날 때까지 상주하며 틱마다 수집한다."""
    now = datetime.now()
    opening = datetime.combine(now.date(), start)
    # 오늘 수집할 날이 아니면 기다릴 이유가 없다.
    collects_today = include_holidays or not is_holiday(now.date())
    if collects_today and now < opening:
        wait = (opening - now).total_seconds()
        if wait > 3600:
            print(f"[대기 안 함] 수집 창 시작까지 {wait / 3600:.1f}시간 남았습니다.")
            return 0
        print(f"[대기] {start:%H:%M} 시작까지 {wait / 60:.0f}분")
        time.sleep(wait)

    while True:
        stamp = datetime.now()
        tick, allowed, reason = window_state(stamp, start, end, interval,
                                             include_holidays=include_holidays)
        if not allowed:
            print(f"[종료] {reason} — {stamp:%Y-%m-%d %H:%M}")
            return 0
        run_tick(stamp, start, end, interval, dry_run=dry_run,
                 include_holidays=include_holidays)
        remaining = (tick + timedelta(minutes=interval) - datetime.now()).total_seconds()
        if remaining > 0:
            time.sleep(remaining)


# ---- 현황 ----

def uptime_blocks(stamps: Sequence[datetime], interval: int) -> list:
    """연속된 틱을 하나의 **가동 구간**으로 묶는다. [(첫틱, 끝틱), ...]

    간격보다 넓게 벌어진 곳은 **틱이 DB에 안 들어온 구간**이다. 원인은 둘인데
    이 함수만으로는 가릴 수 없다 — 스크립트가 아예 실행되지 않았거나(전원·절전·
    로그오프·스케줄러 거부), 돌았는데 연결이 안 됐거나다.

    🔴 **예전에는 전자라고 단정했다**("그 사이 PC가 꺼져 있었다는 뜻이다").
    2026-09-12에 반증됐다 — PC는 켜져 있었고 수집기도 10분마다 돌았는데 타슈
    API가 여섯 시간 죽어 19틱이 비었다. 가르는 것은 `failure_ticks()`다.
    """
    blocks = []
    start = prev = None
    for stamp in sorted(stamps):
        if prev is None:
            start = stamp
        elif stamp - prev > timedelta(minutes=interval):
            blocks.append((start, prev))
            start = stamp
        prev = stamp
    if prev is not None:
        blocks.append((start, prev))
    return blocks


def failure_ticks(log_path: Optional[Path] = None) -> dict:
    """날짜별 **수집 실패 틱 수**를 로그에서 읽는다. 로그가 없으면 빈 dict.

    `coverage()`는 DB의 기대 격자로 결측을 세지만 **왜** 비었는지는 모른다.
    로그는 정확히 반대다 — 절전으로 스크립트가 아예 안 돌면 아무것도 안
    남기지만(그래서 격자가 필요하다), **돌았는데 연결이 안 된 것은 남긴다.**
    둘을 겹쳐야 결측의 원인이 갈린다.

    ⚠️ **여기서 갈리는 것은 "스크립트가 돌았나"까지다.** 연결이 왜 안 됐는지
    (원격 장애냐 이쪽 망이냐)는 `ConnectionError` 하나로는 알 수 없다 —
    2026-09-12의 20틱은 **와이파이 끊김**이었다(사용자 확인, 1.26.183).

    🔴 **이 대조는 원래 사람이 한 번 손으로 했다**(1.26.121 판 기록의 09-04
    분석: *"결측 61틱 중 60틱은 실패가 아니라 아예 호출되지 않았다"*). 그런데
    화면에는 그 **결론만** 고정 문구로 박혔고, 2026-09-12에 거짓말이 됐다.
    한 번 맞았던 답을 상수로 박으면 다음번에 틀린 안심을 준다 — 그래서 대조를
    **매번 도구가 하게** 옮겼다.
    """
    path = log_path or (HISTORY_DIR / LOG_NAME)
    if not path.exists():
        return {}
    try:
        log = pd.read_csv(path, encoding="utf-8-sig")
    except (pd.errors.EmptyDataError, OSError):
        return {}
    if "status" not in log.columns or "observed_at" not in log.columns:
        return {}
    failed = log.loc[log["status"] != "성공", "observed_at"].dropna().astype(str)
    return {day: int(n) for day, n in failed.str.slice(0, 10).value_counts().items()}


def coverage(start: clock, end: clock, interval: int) -> pd.DataFrame:
    """날짜별 수집 현황.

    컬럼: 날짜, 요일, 틱, 기대, 결측, 실패, 구간, 덮은 시간, 상태.

    **결측은 로그가 아니라 DB의 기대 격자와 대조한다** — 절전으로 놓친 틱은
    스크립트 자체가 안 돌아 로그에도 안 남기 때문이다. `실패`가 그 반대쪽을
    메운다(`failure_ticks()`).

    `구간`·`덮은 시간`을 함께 내는 이유는 **결측의 원인을 표 안에서 읽히게**
    하기 위해서다. 하루가 세 구간으로 쪼개진 것은 PC를 세 번 켰다는 뜻일 수도
    있고 **연결이 끊겨 있었다는 뜻일 수도 있다** — `실패`가 그 둘을 가른다.
    대응이 정반대다: 앞은 PC를 켜면 되고, 뒤는 켜 봐야 그 틱이 오지 않는다.

    `요일`을 내는 이유는 **논문이 모든 단계에서 평일과 휴일을 나누기** 때문이다.
    휴일 관측은 주말에만 오므로 하루를 잃으면 회복에 일주일이 걸리는데, 예전
    화면은 둘을 섞어 "누적 16일"이라고만 말해 **휴일이 몇 날인지 이 표로는 셀
    수 없었다**(실제로 임시 SQL을 짜야 알았다).
    """
    # 틱의 **시각만** 읽는다 — 이 표는 틱마다 몇 곳이 들어왔는지를 쓰지 않는다. 예전에는
    # `stock_history_ticks()`로 틱별 행 수까지 세느라 606만 행을 훑었다(웹 `/collect`가
    # 그 일로 7초, 2026-10-08 실측).
    with db.session() as conn:
        ticks = db.stock_history_tick_times(conn)
    failures = failure_ticks()
    columns = ["날짜", "요일", "틱", "기대", "결측", "실패",
               "구간", "덮은 시간", "상태"]
    if not ticks:
        return pd.DataFrame(columns=columns)

    stamps = pd.to_datetime(pd.Series(ticks))
    moment = datetime.now()
    today = moment.date()
    now = moment.time()

    rows = []
    by_day = dict(tuple(stamps.groupby(stamps.dt.strftime("%Y-%m-%d"))))
    # 🔴 **틱이 하나도 없는 날도 행으로 낸다**(2026-12-02 웹 점검). 틱으로 묶기만 하면 PC가 종일
    # 꺼져 있던 날은 표에서 사라져, `/collect`가 11-27 · 11-29를 건너뛰고도 아무 말이 없었다.
    # 가장 나쁜 날이 가장 안 보였다. 첫 날부터 마지막 날까지 하루씩 걷고, 그날 기대 슬롯이 없으면
    # (수집하지 않는 날) 그대로 건너뛴다.
    first, last = min(by_day), max(by_day)
    for day in pd.date_range(first, last, freq="D").strftime("%Y-%m-%d"):
        stamp = datetime.strptime(day, "%Y-%m-%d").date()
        if day not in by_day:
            expected = expected_slots_on(stamp, until=moment if stamp == today else None)
            if expected:
                kind = "휴일" if is_holiday(stamp) else "평일"
                rows.append(dict(zip(columns, [day, kind, 0, len(expected), len(expected),
                                               failures.get(day, 0), 0, "-", "결측"])))
            continue
        group = by_day[day]
        count = int(len(group))
        # 오늘 창이 아니라 **그 시각의** 창으로, 개수가 아니라 **슬롯**으로 센다(1.26.277).
        # 예전 `max(기대 − 실제, 0)`은 창 밖에서 받은 틱이 창 안의 빈자리를 메웠다 —
        # 경계일 09-14가 100틱 · 기대 97로 `온전`이 됐다. 진행 중인 오늘은 지금까지의
        # 슬롯만 기대한다(아직 안 온 틱을 결측으로 세면 합계가 시각마다 흐른다).
        expected = expected_slots_on(stamp, until=moment if stamp == today else None)
        seen = {ts.to_pydatetime() for ts in group}
        target = len(expected)
        missing = sum(1 for slot in expected if slot not in seen)
        if stamp == today and now < end:
            status = "수집 중"
        elif missing == 0:
            status = "온전"
        else:
            status = "결측"
        blocks = uptime_blocks(group.tolist(), interval)
        span = f"{blocks[0][0]:%H:%M}~{blocks[-1][1]:%H:%M}"
        kind = "휴일" if is_holiday(stamp) else "평일"
        rows.append(dict(zip(columns, [day, kind, count, target, missing,
                                       failures.get(day, 0),
                                       len(blocks), span, status])))
    return pd.DataFrame(rows)


def print_status(start: clock, end: clock, interval: int,
                 source: str = "") -> int:
    """사람이 읽는 수집 현황. API를 부르지 않는다."""
    target = expected_ticks(start, end, interval)
    print(f"PBR 재고 수집 현황 (창 {start:%H:%M}~{end:%H:%M} · 간격 {interval}분"
          f" · 하루 {target}틱)")
    if source:
        # 어느 기준으로 결측을 셌는지 밝힌다. 창이 틀리면 아래 표가 통째로 틀린다.
        print(f"  기준     : {source}")

    table = coverage(start, end, interval)
    log_path = HISTORY_DIR / LOG_NAME
    if table.empty:
        print("  누적     : 아직 수집한 데이터가 없습니다.")
        print(f"  로그     : {log_path}")
        return 0

    total_ticks = int(table["틱"].sum())

    def by_kind(frame) -> str:
        """평일·휴일을 갈라 적는다. 게이트 C가 세는 것은 **휴일 일수**다."""
        return (f"평일 {int((frame['요일'] == '평일').sum())}"
                f" · 휴일 {int((frame['요일'] == '휴일').sum())}")

    # 틱이 0인 날(종일 꺼져 있던 날)도 표에 행으로 있다 — 누적 일수는 받은 날만 센다.
    seen = table.loc[table["틱"] > 0]
    blank = len(table) - len(seen)
    print(f"  누적     : {len(seen)}일 · {total_ticks}틱  ({by_kind(seen)})"
          + (f" · 하루 종일 빈 날 {blank}일" if blank else ""))
    print(f"  기간     : {table['날짜'].iloc[0]} ~ {table['날짜'].iloc[-1]}")

    intact = table.loc[table["상태"] == "온전"]
    days = intact["날짜"].tolist()
    tail = f" (최근 {', '.join(days[-5:])})" if days else ""
    print(f"  온전한 날: {len(days)}일 ({by_kind(intact)}){tail}")
    # 이 환경 DB만 세는 값이다. 병합은 틱을 **더하기만** 하므로 '온전'은 합치기
    # 전에도 참이지만 '결측'은 아직 판정이 아니다 — 다른 환경이 그 틱을 가지고
    # 있을 수 있다. 이 구분을 문서에만 적어 두면 (실제로 그랬듯) 한쪽 숫자만
    # 보고 "수집이 고장났다"고 읽는다.
    print("             ↳ 이 환경 DB만 센 값입니다. '온전'은 합쳐도 그대로지만,")
    print("               '결측'은 다른 환경분을 tools/merge_stock.py로 합치기")
    print("               전까지 판정이 아닙니다 (docs/구현/두_PC_작업.md 0장).")

    # 🔴 구간이 갈라진 것을 PC 전원 탓으로 **단정하지 않는다.** 2026-09-12에
    #    반증됐다 — 예전 문구는 그날도 "PC가 꺼져 있었다는 뜻입니다"라고
    #    틀린 안심을 줬을 것이다. 로그에 실패가 있으면 그렇게 말하지 않는다.
    #    ⚠️ 그렇다고 **상대 탓으로 갈아타지도 않는다** — 그날 원인은 타슈가
    #    아니라 이쪽 와이파이였다(1.26.183).
    split = table.loc[table["구간"] > 1]
    if not split.empty:
        blamed = int((split["실패"] > 0).sum())
        print(f"  가동 구간: {len(split)}일이 여러 구간으로 나뉩니다.")
        if blamed:
            print(f"             그중 {blamed}일은 수집 실패가 함께 있습니다 —")
            print("             PC가 아니라 연결이 끊긴 구간이 섞여 있습니다.")
        if len(split) - blamed:
            print(f"             나머지 {len(split) - blamed}일은 수집기가 아예 실행되지")
            print("             않은 구간입니다 — PC 꺼짐·절전(모던 대기)·로그오프·")
            print("             스케줄러 거부, 또는 떴다가 5분 제한에 강제 종료된 것")
            print("             (메모리 부족 — 2026-11-05 조사)입니다. 연결 실패는 아닙니다.")

    failed = table.loc[table["실패"] > 0]
    if not failed.empty:
        worst = failed.sort_values("실패").iloc[-1]
        print(f"  수집 실패: {len(failed)}일 · {int(table['실패'].sum())}틱"
              f" (최다 {worst['날짜']} {int(worst['실패'])}틱)")
        print("             스크립트는 돌았는데 받거나 저장하지 못했습니다 — 대개")
        print("             연결이고(원격 장애일 수도, 이쪽 와이파이일 수도), 로그의")
        print("             detail이 OperationalError·PermissionError면 이 PC 안의")
        print("             잠금입니다(1.26.408부터 남는다). 켜 두는 것만으로는")
        print("             부족하고 망이 붙어 있어야 합니다. 휴일이면 회복에 일주일이 걸립니다.")
    print()
    print(table.to_string(index=False))

    if log_path.exists():
        last = pd.read_csv(log_path).tail(1)
        if not last.empty:
            row = last.iloc[0]
            detail = row["detail"] if pd.notna(row["detail"]) else ""
            print(f"\n  최근 로그: {row['observed_at']} · {row['status']}"
                  f" · {row['stations']}곳 {detail}")
    return 0


# ---- 진입점 ----

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="타슈 대여소 재고를 시계열로 수집한다 (docs/구현/COLLECTOR.md).")
    parser.add_argument("--window", default=DEFAULT_WINDOW,
                        help=f"수집 창. 기본 {DEFAULT_WINDOW}")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL,
                        help=f"틱 간격(분). 기본 {DEFAULT_INTERVAL}")
    parser.add_argument("--once", action="store_true",
                        help="한 틱만 수집하고 종료(기본 동작). 스케줄러가 쓰는 형태")
    parser.add_argument("--loop", action="store_true",
                        help="창이 끝날 때까지 상주하며 반복")
    parser.add_argument("--force", action="store_true",
                        help="창 밖·휴일에도 수집한다")
    parser.add_argument("--include-holidays", action="store_true",
                        help="평일에 더해 휴일에도 수집한다(창은 그대로 지킨다). "
                             "지금은 두 PC 모두 이것으로 돈다(두_PC_작업.md 0장)")
    parser.add_argument("--dry-run", action="store_true",
                        help="호출만 하고 저장하지 않는다")
    parser.add_argument("--status", action="store_true",
                        help="수집 현황만 출력한다(API를 부르지 않는다)")
    return parser


def _given_options(argv: Optional[Sequence[str]]) -> set:
    """사용자가 **실제로 준** 옵션 이름. `--window 09:00` 과 `--window=09:00` 둘 다.

    ⚠️ 예전에는 `set(argv)`에 `"--window"`가 있는지만 봤다. 그래서 등호 형
    (`--window=12:00-13:00`)은 통째로 감지되지 않았고, 아래에서 **등록된 작업의
    창이 사용자의 값을 덮었다** — 12:00~13:00으로 세 달라고 했는데 07:00~22:00
    기준의 표가 나왔다(실측 1.26.143).

    짝인 `scripts/collector.ps1`의 `Get-RegisteredArgs`는
    `$PSBoundParameters.ContainsKey('Window')`를 쓰므로 표기 형식과 무관하게
    맞는다. `registered_args()` 주석이 *"두 경로가 다른 답을 내면 어느 쪽을
    믿어야 할지 알 수 없다"* 고 적어 뒀는데, 바로 여기서 갈리고 있었다.
    """
    names = set()
    for token in (argv if argv is not None else sys.argv[1:]):
        if token.startswith("--"):
            names.add(token.split("=", 1)[0])
    return names


def resolve_window(args, argv: Optional[Sequence[str]]) -> Tuple[str, int, str]:
    """`--status`가 쓸 창·간격을 정한다. (창, 간격, 출처) 를 돌려준다.

    우선순위는 **사용자가 직접 준 값 → 등록된 작업 → 기본값**이다. 기본값으로
    떨어졌으면 그 사실을 말해야 한다 — 틀린 기준으로 센 결측을 맞는 것처럼
    보여 주는 것이 가장 나쁘다.
    """
    given = _given_options(argv)
    gave_window = "--window" in given
    gave_interval = "--interval" in given
    if gave_window and gave_interval:
        return args.window, args.interval, "직접 지정"

    if (found := registered_args()):
        window = args.window if gave_window else found.get("window", args.window)
        interval = args.interval if gave_interval else found.get("interval", args.interval)
        return window, interval, f"등록된 작업 '{TASK_NAME}'"

    return args.window, args.interval, "기본값(등록된 작업을 찾지 못했습니다)"


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    if args.status:
        # 수집 창은 등록할 때 정해진다. 기본값으로 세면 결측이 통째로 어긋난다.
        window, interval, source = resolve_window(args, argv)
        if interval <= 0:
            raise SystemExit(f"틱 간격은 1분 이상이어야 합니다: {interval}")
        start, end = parse_window(window)
        return print_status(start, end, interval, source)

    start, end = parse_window(args.window)
    if args.interval <= 0:
        raise SystemExit(f"틱 간격은 1분 이상이어야 합니다: {args.interval}")

    if args.loop:
        return run_loop(start, end, args.interval, dry_run=args.dry_run,
                        include_holidays=args.include_holidays)
    return run_tick(datetime.now(), start, end, args.interval,
                    force=args.force, dry_run=args.dry_run,
                    include_holidays=args.include_holidays)


if __name__ == '__main__':
    # 종료 코드를 그대로 넘긴다 — 작업 스케줄러의 '마지막 실행 결과'가 이 값이다.
    raise SystemExit(main())
