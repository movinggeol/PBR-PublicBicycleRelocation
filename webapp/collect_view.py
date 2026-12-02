"""재고 수집 현황 화면의 데이터 조립 (1.26.158).

`stock_history`는 **이 프로젝트의 유일한 실측**이다(1,376곳 × 12일 = 62.7만 행).
논문의 결품 지표가 여기서 나오는데, 확인하는 길이 터미널
(`tools/collect_stock.py --status`)뿐이라 웹에는 화면이 하나도 없었다.
`/data`는 파이프라인 **산출물**만 보여 준다.

그 사이에 **수집이 두 번 조용히 멈췄다** — 등록이 안 돼 있던 것(1.26.103),
등록한 그날 비활성화된 채 닷새 방치된 것(1.26.140). 둘 다 사람이 터미널을
열어 봐야만 알 수 있었다.

## 판정을 여기서 다시 하지 않는다

숫자는 전부 `tools/collect_stock.py`가 낸다(`coverage()`·`resolve_window()`).
같은 규칙을 여기 다시 적으면 **화면과 터미널이 다른 답을 하게 된다** — 이
저장소는 그 사고를 이미 겪었다(1.26.55에서 창을, 1.26.121에서 "온전한 날"을).

⚠️ **"온전한 날"은 여기서 쓰는 뜻이 하나뿐이 아니다.** 이 화면이 말하는 `온전`은
*등록된 창을 100% 채웠나*이고, 실험 쪽(`dense_days()`)은 *그날 실제로 돈 창을
80% 채웠나*를, 회차 판정(`duration_complete_days()`)은 *그 회차 시간대가
덮였나*를 묻는다(1.26.153). 셋은 같은 날에 다르게 답한다 — 그래서 화면이
**무엇을 묻고 있는지 밝힌다.**
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

from webapp import store

# 며칠 이상 새 관측이 없으면 "멈춘 것 같다"고 말할지. **등록된 요일 범위에
# 따라 다르다** (1.26.262).
#
#   · 매일(`--include-holidays`) — 어제가 통째로 비면 멈춘 것이다: 2일.
#   · 평일만 — 금요일 다음 관측은 월요일이라 주말을 넘겨야 한다: 4일
#     (금→화). 예전 값 3은 금→월이 3일이라 **월요일 아침마다** 첫 틱 전까지
#     거짓 경보가 떴다.
#
# 예전에는 3 하나였고 "수집은 평일만 돈다"가 전제였는데, 2026-09-03부터 두 PC
# 모두 매일 돈다 — 그 기준이면 금요일 밤에 멈춰도 월요일까지 아무 말이 없다.
STALLED_DAYS_DAILY = 2
STALLED_DAYS_WEEKDAYS = 4

# 등록된 작업을 되읽는 `registered_args()`는 `schtasks`를 하위 프로세스로 띄워(요청마다 약 83ms) 화면을 열 때마다 불렀다.
# 등록은 사람이 `collector.ps1 install`을 돌릴 때만 바뀌므로 짧게 기억한다(2026-12-02 점검). 다시 등록한 뒤 최대
# 이 초만큼 옛 창이 보인다. 열쇠는 **함수 객체**다: 시험이 수집기 대역을 바꿔 끼워도 옛 답을 돌려주지 않는다.
REGISTERED_ARGS_TTL = 60.0
_registered_cache: dict = {"fn": None, "at": 0.0, "value": None}


def reset_cache() -> None:
    """등록 되읽기 기억을 비운다(시험이 쓴다)."""
    _registered_cache.update(fn=None, at=0.0, value=None)


def _registered_args(tool) -> Optional[dict]:
    """`tool.registered_args()`를 `REGISTERED_ARGS_TTL`초 동안 기억한다. 예외는 기억하지 않고 그대로 올린다."""
    fn = tool.registered_args
    now = time.monotonic()
    if _registered_cache["fn"] is fn and now - _registered_cache["at"] < REGISTERED_ARGS_TTL:
        return _registered_cache["value"]
    value = fn()
    _registered_cache.update(fn=fn, at=now, value=value)
    return value


def _tool():
    """수집기 모듈. 없거나 깨졌으면 `None` — 화면은 그 사실을 말한다.

    ⚠️ 임포트 자체는 API를 부르지 않는다(`--status`도 안 부른다). 그래도
    감싸 두는 이유는 이것이 **도구**라서다 — 도구가 없다고 대시보드 전체가
    500이 되면 안 된다.
    """
    try:
        from tools import collect_stock
        return collect_stock
    except Exception:      # 임포트 실패는 화면을 죽일 이유가 못 된다
        return None


def _window(readonly: bool = False) -> tuple:
    """(창, 간격, 출처, 매일 도는가). 등록된 작업을 먼저 읽고 없으면 기본값으로 물러선다.

    열람 전용(클라우드 데모)이면 작업 스케줄러를 찾지 않는다 — 그 서버(리눅스)에는 없어서
    기본값 09:00-17:00 · 하루 49틱으로 떨어졌다(CLOUD_DEPLOY.md 점검 ②). 대신 수집 PC에 마지막으로
    등록한 창(`WINDOW_HISTORY`의 끝)을 쓴다. 날짜별 표가 이미 그 이력으로 세므로 머리말과 표가 맞는다.

    ⚠️ **출처를 함께 돌려주는 것이 핵심이다.** 기본값으로 떨어진 채 결측을
    세면 창이 다른 만큼 표가 통째로 틀리는데, 화면은 그것을 알 수 없다
    (1.26.55에 실제로 그랬다 — 07~22시로 등록해 두고 "하루 49틱 기대"라고
    답했다).

    '매일 도는가'는 멈춤 판정의 기준을 고르는 데 쓴다 — 등록을 못 읽었으면
    **매일**로 본다. 기본 등록 명령이 `-IncludeHolidays`이고, 틀려도 경보가
    하루 이르게 뜰 뿐이지 멈춘 것을 놓치지는 않는다.
    """
    tool = _tool()
    if tool is None:
        return None, None, "수집기 모듈을 읽지 못했습니다", True
    if readonly:
        _since, start, end, interval = tool.WINDOW_HISTORY[-1]
        return (f"{start:%H:%M}-{end:%H:%M}", interval,
                "열람 전용 사본: 수집 PC에 등록된 창", True)
    found = None
    try:
        found = _registered_args(tool)
    except Exception:
        found = None
    if found:
        return (found.get("window", tool.DEFAULT_WINDOW),
                found.get("interval", tool.DEFAULT_INTERVAL),
                f"등록된 작업 '{tool.TASK_NAME}'",
                bool(found.get("include_holidays", True)))
    return (tool.DEFAULT_WINDOW, tool.DEFAULT_INTERVAL,
            "기본값(등록된 작업을 찾지 못했습니다)", True)


def context(readonly: bool = False) -> dict:
    """수집 현황 화면이 쓸 값. **읽기만 한다** — 타슈 API를 부르지 않는다.

    `readonly`(열람 전용 데모)면 DB가 **올린 시점의 사본**이다. 멈춤 경보 대신 사본의 마지막 틱을
    `snapshot`으로 밝히고, 사본이 끊긴 마지막 날은 `결측`이 아니라 `사본 끝`이라 적는다 — 그날 뒤쪽이
    빈 것은 수집이 아니라 사본을 뜬 시각 때문이다.
    """
    tool = _tool()
    window, interval, source, daily = _window(readonly)
    empty = {
        "window": window, "interval": interval, "source": source,
        "rows": [], "total_ticks": 0, "days": 0, "stations": 0,
        "span": None, "last_seen": None, "intact": [], "split_days": 0,
        "expected": None, "stalled": None, "snapshot": None, "error": None,
    }
    if tool is None:
        empty["error"] = "수집기 모듈(tools/collect_stock.py)을 읽지 못했습니다."
        return empty

    try:
        start, end = tool.parse_window(window)
        table = tool.coverage(start, end, interval)
    except Exception as exc:      # 창 표기가 깨졌거나 DB를 못 읽었다
        empty["error"] = f"수집 현황을 읽지 못했습니다: {exc}"
        return empty

    if table.empty:
        return empty

    rows = table.to_dict(orient="records")
    intact = [r["날짜"] for r in rows if r["상태"] == "온전"]
    last_seen = rows[-1]["날짜"]
    snapshot = None
    if readonly:
        snapshot = f"{last_seen} {str(rows[-1]['덮은 시간']).split('~')[-1]}"
        if rows[-1]["상태"] == "결측":
            rows[-1]["상태"] = "사본 끝"

    return {
        "window": window, "interval": interval, "source": source,
        # **최신 날짜가 앞이다.** 수집기 표는 오래된 날부터라 오늘이 마지막 쪽(10행씩)에 있었다.
        # 위의 `span`(처음 ~ 마지막)·`last_seen`·`snapshot`은 수집기 순서로 이미 셌다.
        "rows": rows[::-1],
        "total_ticks": int(table["틱"].sum()),
        # 🔴 **지금 창**의 기대 틱이다 (1.26.271). 예전에는 표의 첫 행(가장 오래된
        # 날)을 집어, 머리말은 "00:00-23:50 · 10분"(144틱)이라 말하면서 타일은
        # 09~17시 시절의 "하루 49틱 기대"를 보여 줬다. 표의 '기대' 열은 그날
        # 창(`expected_slots_on`)이 맞고, 타일은 오늘 기준이 맞다.
        "expected": int(tool.expected_ticks(start, end, interval)),
        # 받은 날만 센다. 표에는 틱이 0인 날(종일 꺼진 날)도 결측 행으로 있다(2026-12-02).
        "days": sum(1 for r in rows if r["틱"] > 0),
        "stations": store.stock_station_count(),
        "span": f"{rows[0]['날짜']} ~ {last_seen}",
        "last_seen": last_seen,
        "intact": intact,
        # 하루가 여러 구간이면 수집 실패가 아니라 **PC가 꺼져 있던 것**이다.
        # 둘은 대응이 완전히 다르므로 세어서 화면이 갈라 말하게 한다.
        "split_days": sum(1 for r in rows if r["구간"] > 1),
        "stalled": None if readonly else _stalled_note(last_seen, daily=daily),
        "snapshot": snapshot,
        "error": None,
    }


def _stalled_note(last_day: str, *, today=None, daily: bool = True) -> Optional[dict]:
    """마지막 관측이 오래됐으면 **멈춘 것 같다**고 말한다.

    수집이 두 번 조용히 멈췄고 둘 다 사람이 터미널을 열어야만 알 수 있었다.
    화면이 먼저 말하면 그 며칠이 사라지지 않는다.

    `daily`는 등록된 작업이 매일 도는지다 — 기준일 수가 달라진다(위 상수).

    ⚠️ **판정할 수 없으면 `None`** 이다(날짜를 못 읽었거나 미래로 찍혔다).
    짐작해서 "정상"이라 답하면 멈춘 것을 알리려던 장치가 거짓말을 한다 —
    `store.age_note()`·지도 지문과 같은 규약이다.
    """
    stamp = pd.to_datetime(last_day, errors="coerce")
    if pd.isna(stamp):
        return None
    now = pd.Timestamp.today().normalize() if today is None \
        else pd.to_datetime(today).normalize()
    days = (now - stamp.normalize()).days
    if days < 0:
        return None
    limit = STALLED_DAYS_DAILY if daily else STALLED_DAYS_WEEKDAYS
    return {"days": days, "stalled": days >= limit, "limit": limit}
