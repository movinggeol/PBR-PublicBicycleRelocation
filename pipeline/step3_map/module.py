"""step3 지도 생성 보조 모듈: 시간 표기, TMAP 다중 경유지 안내 API 호출.

⚠️ 공식 이름은 **다중 경유지 안내**(`routeSequential`)다. 오래 *"경유지 최적화"* 라 불렀는데, 그것은
경유지 순서를 다시 짜 주는 **별개 API**(`routeOptimization`, 별도 계약)다. 이 API는 넘긴 순서대로
경로를 잇는다 — 순서는 VRP가 정한다(2026-09-15 공식 가이드 확인).

**엔드포인트는 `routeSequential30`을 먼저 쓰고, 안 되면 `routeSequential100`,
그다음 `routeSequential200`으로 넘어간다.** 세 엔드포인트는 **일일 한도가 따로 잡히므로**,
작은 쪽을 먼저 쓰면 하루에 쓸 수 있는 호출이 그만큼 늘어난다. 한 엔드포인트가 한도를
소진하면(429 QUOTA_EXCEEDED) 이번 실행에서 접고 다음 것으로 자동 전환한다.
경유지가 30개를 넘는 요청도 처음부터 100으로(100을 넘으면 200으로) 보낸다 — 작은 것으로
쪼개 여러 번 부르는 것보다 큰 것으로 한 번 부르는 편이 쿼터를 덜 쓴다.

**무료 요금제이지만 일일 호출 한도가 있으므로** 이 모듈에 안전장치 넷을 둔다.
(나머지 둘 — 도중 끊김 시 저장 안 함(1.26.232) · 실도로 선 저장(1.26.308) — 은 `main.py`와
`db` 쪽이다. 여섯 전부는 docs/구현/steps/step3_visualization.md 의 안전장치 표.)
(1.26.210 정정 — 여기 '유료 API'라고 적혀 있었으나 요금은 청구되지 않는다.
막으려는 것은 지출이 아니라 **그날 남은 호출을 한 번에 태워 버리는 것**이다.)

  · **엔드포인트 폴백** — 30 소진 시 100, 100 소진 시 200으로. 모두 소진되면 TmapQuotaExceeded.
  · **호출 예산** — 한 프로세스에서 MAX_CALLS(기본 35)회를 넘기지 않는다.
    넘으면 TmapBudgetExceeded를 올리고, 호출한 쪽이 직선 경로로 대체한다.
  · **한도 초과 재시도 안 함** — QUOTA_EXCEEDED는 하루가 지나야 풀리므로
    같은 엔드포인트로 다시 시도하지 않는다(순간적인 429는 재시도한다).
  · **그리기 전 확인** (1.26.222) — 회차의 군집 수가 남은 예산보다 많으면 그 회차
    지도를 아예 그리지 않는다(`route_skip_reason`). 반쯤 그리면 직선이 섞인 지도가
    '최신' 지문을 받는다.

전부 지도 품질만 떨어뜨릴 뿐 파이프라인을 멈추지 않는다.
"""
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from project_config import env_int

# 한 프로세스에서 허용할 TMAP 호출 횟수.
# 35는 **회차당 군집 상한이 10이던 1.12.0 기준**(10 × 3회차 = 30건)이다.
# 1.19.1부터 군집 수를 작업량이 정해 회차당 12~16개라(docs/구현/FLEET.md),
# 한 회차는 넉넉하지만 **세 회차를 한 프로세스로 돌리면 36~48건이라 마지막
# 회차가 직선으로 그려졌다.** 1.26.222부터는 끝까지 못 부를 회차를 **그리지 않고
# 건너뛴다**(`route_skip_reason`). 그리려면 PBR_TMAP_MAX_CALLS를 올리거나 회차를 나눠 돈다.
# (클러스터 하나가 호출 한 번으로 끝난다 — 현실 최대 경유지가 26곳이라 분할이 없다.)
# 그래도 예산이 도중에 끊기면(폴백의 429 한 건 등) 남은 경로는 직선으로 그리고 실행은 계속한다.
# 날것의 `int(os.getenv(...))`는 잘못된 값에서 변수 이름 없는 ValueError로 import 순간에 죽었다(2026-12-02 점검).
MAX_CALLS = env_int("PBR_TMAP_MAX_CALLS", "35")

BASE_URL = "https://apis.openapi.sk.com/tmap/routes/"

# ── TMAP 요청 파라미터 (2026-08-28 재검토) ────────────────────────────
#
# ⚠️ **TMAP에는 '평균 속력'을 넣는 파라미터가 없다.** 도로별 제한속도와 그 시각의
# 교통량으로 서버가 계산해 totalTime을 돌려준다. 그래서 실측 배율(**1.32배**,
# docs/분석/EXPERIMENTS.md 5-D장)은 우리 가정(25 km/h)에 오염되지 않은 값이다 —
# 그것이 이 실측의 값어치다. (첫 측정의 1.53배는 startTime을 2017년 저녁으로
# 고정한 채 잰 값이라 인용하지 않는다.)
#
# searchOption: 0 교통최적+추천 / 1 무료우선 / **2 교통최적+최단시간** / 3 초보
#   재배치는 요금이 아니라 **시간**이 목적이므로 2를 쓴다.
# carType: 1 승용차 / 2 중형버스 / 3 대형버스 / 4 대형화물 / 5 특수화물
#   **통행료 계산용**이다. 타슈 재배치 차량은 소형 트럭·밴이므로 1이 실제에
#   가깝다. 실제 화물차 경로 제한(높이·중량)을 받으려면 truckType 계열을
#   따로 보내야 하는데, 그 규모의 차량이 아니다.
#   (1.26.4까지 carType=4였다 — 근거 없이 대형화물차로 잡혀 있었다.)
SEARCH_OPTION = os.getenv("PBR_TMAP_SEARCH_OPTION", "2")
CAR_TYPE = os.getenv("PBR_TMAP_CAR_TYPE", "1")

# startTime은 **그 시각의 교통량**을 정한다(searchOption이 교통최적이므로).
# 1.26.4까지 "201709121938"(2017년 저녁 러시아워)로 **고정**돼 있어서,
# 새벽 회차(_05_10)에도 퇴근길 교통량을 적용하고 있었다.
# 이제 호출부가 회차의 출동 시각을 넘긴다.
FALLBACK_START_TIME = "201709121938"


def start_time_for(duration: str, when=None, day_type: str = "weekday",
                   lead_min: int = 0) -> str:
    """회차의 **출동 시각**을 TMAP 형식(YYYYMMDDHHMM)으로 만든다.

    `_05_10` → 05시, `_10_15` → 10시처럼 창의 **첫 시각**에서 `lead_min`분을 뺀다.
    차량은 그때 차고지를 떠나기 때문이다. 파이프라인(step3)은
    `project_config.DEPART_LEAD_MINUTES`(기본 30 — EXPERIMENTS 51장 · 사용자 결정
    2026-10-14)를 넘겨 `_05_10` → 04:30, `_20_24` → 19:30, `_00_05` → 전날 23:30이 된다. **기본값 0은 그대로
    두었다** — 도로 패널 수집기(`tools/collect_road_time.py`)는 회차 첫 시각을 계속 써야
    쌓아 온 패널 · 게이트 A·B 판정과 같은 시각을 잰다.
    날짜는 당겨도 그대로다 — 날짜를 바꾸면 고른 `day_type`의 날이 아닐 수 있어 시각만 돌려 쓴다.
    1.26.410부터 `_00_05`가 실제로 앞날로 넘어간다: 그날 23:30의 교통량을 받는다(밤 교통이라 하루 차이는 작다).

    날짜는 **다음 `day_type`**을 쓴다 — 과거 날짜를 넣으면 TMAP이 그날의 실제
    이력이 아니라 요일·시간대 패턴으로 답하기 때문에, 평일 계획은 평일 교통량을,
    휴일 계획은 휴일 교통량을 받아야 한다(1.26.158에서 `day_type`을 추가하기
    전까지는 **항상 다음 평일**이었다. 파이프라인 호출부는 2026-10-08까지 기본값을
    써서 휴일 계획도 평일 교통량을 받았다 — 지금은 `config.day_type`을 넘긴다).
    """
    from datetime import datetime, timedelta

    from project_config import is_holiday

    hours = _duration_first_hour(duration)
    if hours is None:
        return FALLBACK_START_TIME
    wants_holiday = day_type == "holiday"
    base = (when or datetime.now()) + timedelta(days=1)
    while is_holiday(base.date()) != wants_holiday:
        base += timedelta(days=1)
    minute_of_day = (hours * 60 - int(lead_min or 0)) % (24 * 60)
    return base.replace(hour=minute_of_day // 60,
                        minute=minute_of_day % 60).strftime("%Y%m%d%H%M")


def _duration_first_hour(duration):
    """`_05_10` → 5. 형식이 다르면 None(호출부가 `FALLBACK_START_TIME`으로 넘어간다).

    시각을 읽는 것은 `project_config.duration_start_hour()`다 — 예전에는 여기서 정규식으로
    문자열을 다시 팠다(2026-10-08). 형식 판정만 남긴다: 지도는 회차 이름이 낯설어도 그려져야 한다.
    """
    import re

    from project_config import duration_start_hour

    if not re.fullmatch(r"_\d{2}_\d{2}", str(duration or "")):
        return None
    return duration_start_hour(duration)



@dataclass(frozen=True)
class TmapEndpoint:
    """TMAP 다중 경유지 안내 엔드포인트. 이름 끝 숫자가 곧 경유지 상한이다."""
    name: str
    url: str
    max_via: int


# **경유지 상한 오름차순으로 둘 것** — 앞에서부터 고르는 로직이 이 순서에 기댄다.
# 일일 한도(무료 요금제): 30 → **100건**, 100 → **50건**, 200 → **20건** (2026-09-15 사용자 확인, 유료 요금제 없음).
# 200은 1.26.226에 더했다 — 30·100이 모두 소진된 뒤의 마지막 여유다.
ENDPOINTS = (
    TmapEndpoint("routeSequential30", BASE_URL + "routeSequential30", 30),
    TmapEndpoint("routeSequential100", BASE_URL + "routeSequential100", 100),
    TmapEndpoint("routeSequential200", BASE_URL + "routeSequential200", 200),
)

# PBR_TMAP_URL을 주면 그 엔드포인트만 쓰고 폴백하지 않는다(수동 검증용 탈출구).
_FIXED_URL = os.getenv("PBR_TMAP_URL")
# 경유지 상한을 강제로 덮어쓸 때만 값이 들어온다. 없으면 엔드포인트별 상한을 쓴다.
# 값이 있으면 import 때 정수로 읽어 잘못된 값은 변수 이름을 밝히고 멈춘다. 빈 문자열은 '안 줌'이다(예전 그대로).
_FORCED_MAX_VIA = env_int("PBR_TMAP_MAX_VIA", 0) if os.getenv("PBR_TMAP_MAX_VIA") else None

# 하위 호환용 — 예전 코드가 참조하던 이름. 실제 상한은 엔드포인트마다 다르다.
MAX_VIA = _FORCED_MAX_VIA if _FORCED_MAX_VIA is not None else ENDPOINTS[-1].max_via

_call_count = 0
_exhausted: set = set()     # 이번 실행에서 일일 한도를 소진한 엔드포인트 이름


class TmapQuotaExceeded(RuntimeError):
    """TMAP 일일 호출 한도를 소진했다 (429 QUOTA_EXCEEDED)."""


class TmapBudgetExceeded(RuntimeError):
    """이 실행에 허용된 호출 예산(MAX_CALLS)을 다 썼다."""


def call_count() -> int:
    """이 프로세스가 지금까지 보낸 TMAP 호출 수."""
    return _call_count


def reset_call_count() -> None:
    """호출 수와 엔드포인트 소진 표시를 함께 초기화한다."""
    globals()["_call_count"] = 0
    _exhausted.clear()


def _max_via(endpoint: TmapEndpoint) -> int:
    return _FORCED_MAX_VIA if _FORCED_MAX_VIA is not None else endpoint.max_via


def _fixed_endpoint() -> TmapEndpoint:
    """PBR_TMAP_URL로 지정된 엔드포인트."""
    for endpoint in ENDPOINTS:
        if endpoint.url == _FIXED_URL:
            return endpoint
    return TmapEndpoint("사용자 지정", _FIXED_URL, MAX_VIA)


def available_endpoints() -> list:
    """아직 쓸 수 있는 엔드포인트(경유지 상한 오름차순)."""
    if _FIXED_URL:
        endpoint = _fixed_endpoint()
        return [] if endpoint.name in _exhausted else [endpoint]
    return [e for e in ENDPOINTS if e.name not in _exhausted]


def pick_endpoint(via_count: int) -> TmapEndpoint:
    """이 요청을 보낼 엔드포인트를 고른다.

    **한 번에 처리할 수 있는 가장 작은 것**을 쓴다. 일일 한도가 엔드포인트마다
    따로 잡히므로, 30으로 되는 일을 30으로 보내면 100의 한도를 아껴 둘 수 있다.
    어느 것으로도 한 번에 안 되는 크기면 가장 큰 것으로 나눠 부른다.
    """
    usable = available_endpoints()
    if not usable:
        raise TmapQuotaExceeded(
            "쓸 수 있는 TMAP 엔드포인트가 없습니다 (모두 일일 한도 소진).")
    for endpoint in usable:
        if via_count <= _max_via(endpoint):
            return endpoint
    return usable[-1]


def route_skip_reason(need: int) -> str | None:
    """경로 지도 한 장을 **그리기 전에** 끝까지 부를 수 있는지 본다 (1.26.222).

    반환: 못 부르면 그 까닭, 부를 수 있으면 None. `need`는 그 지도가 부를 호출 수다 —
    군집 하나에 하나다(현실 최대 경유지 26곳이라 분할이 없다, 2026-09-14 실측).

    🔴 **반쯤 그리지 않기 위해서다.** 예산이 군집 중간에 끊기면 남은 군집은 직선으로
    그려진 채 저장되고, 파일은 새 지문을 받아 `/maps`에서 *최신*으로 보인다. 안 그린
    지도는 *낡음*으로 남아 다시 그려야 한다는 사실이 보이지만, 반쯤 그린 지도는 그
    사실을 숨긴다. `tools/redraw_maps.py`는 회차마다 프로세스를 띄워 이 확인을 바깥에서
    했는데(1.26.219), 파이프라인은 회차 여럿을 **한 프로세스**로 돌려 기본 예산 35건에서
    마지막 회차가 직선으로 섞였다(위 `MAX_CALLS` 주석).

    ⚠️ `need`는 **하한**이다 — 30이 도중에 소진돼 100으로 넘어가면 429 한 건이 더
    붙는다. 그 한 건 때문에 마지막 군집이 직선이 되는 일은 여기서 못 막는다.
    """
    if need <= 0:
        return None
    if not available_endpoints():
        return "쓸 수 있는 TMAP 엔드포인트가 없습니다 (모두 일일 한도 소진)"
    remaining = MAX_CALLS - _call_count
    if need > remaining:
        return (f"호출이 {need}건 필요한데 남은 예산이 {remaining}건입니다"
                " (PBR_TMAP_MAX_CALLS로 조정)")
    return None


def seconds_to_hms(sec):
    """초 → 'HH:MM:SS'. 값이 없으면 None."""
    try:
        sec = int(sec)
        h = sec // 3600
        m = (sec % 3600) // 60
        s = sec % 60
        return f"{h:02d}:{m:02d}:{s:02d}"
    except (TypeError, ValueError):
        return None


# ---------------------- Tmap ----------------------

def call_tmap_sequential(start, end, via_points, start_time=None, headers=None, url=None,
                         retries=2, timeout=30, search_option=None, car_type=None):
    """TMAP 다중 경유지 안내 API 1회 호출 (엔드포인트 폴백 포함).

    `url`을 주지 않으면 `pick_endpoint()`가 고른다. 고른 엔드포인트가 일일 한도를
    소진하면 그 엔드포인트를 접고 **남은 엔드포인트로 같은 요청을 다시 보낸다**
    (routeSequential30 → routeSequential100 → routeSequential200). `url`을 직접 주면 폴백하지 않는다.
    """
    while True:
        if url is not None:
            return _post_tmap(start, end, via_points, start_time, headers, url,
                              retries, timeout, search_option, car_type)

        endpoint = pick_endpoint(len(via_points))
        try:
            return _post_tmap(start, end, via_points, start_time, headers,
                              endpoint.url, retries, timeout,
                              search_option, car_type)
        except TmapQuotaExceeded as exc:
            _exhausted.add(endpoint.name)
            if not available_endpoints():
                raise
            print(f"[안내] {endpoint.name} 일일 한도 소진 → "
                  f"{pick_endpoint(len(via_points)).name}로 전환합니다. ({exc})")
            # 루프를 돌아 남은 엔드포인트로 재시도한다.


def _post_tmap(start, end, via_points, start_time, headers, url, retries, timeout,
               search_option=None, car_type=None):
    """실제 HTTP 호출. 순간적인 429는 재시도, 4xx는 즉시 실패."""
    payload = {
        "reqCoordType": "WGS84GEO", "resCoordType": "WGS84GEO",
        "startName": start["name"], "startX": str(start["X"]), "startY": str(start["Y"]),
        "startTime": start_time or FALLBACK_START_TIME,
        "endName": end["name"], "endX": str(end["X"]), "endY": str(end["Y"]),
        "searchOption": search_option or SEARCH_OPTION,
        "carType": car_type or CAR_TYPE,
        "viaPoints": via_points,
    }
    global _call_count

    for attempt in range(retries + 1):
        if _call_count >= MAX_CALLS:
            raise TmapBudgetExceeded(
                f"TMAP 호출 예산 {MAX_CALLS}건을 다 썼습니다"
                f" (PBR_TMAP_MAX_CALLS로 조정)")
        try:
            _call_count += 1
            r = requests.post(url, json=payload, headers=headers, timeout=timeout)
            if r.status_code == 429:
                # 일일 한도 초과는 기다려도 풀리지 않는다 — 즉시 포기한다.
                if "QUOTA_EXCEEDED" in r.text:
                    raise TmapQuotaExceeded(
                        f"TMAP 일일 호출 한도 소진 ({_call_count}번째 호출): {r.text[:200]}")
                time.sleep(1.5)     # 순간적인 속도 제한은 재시도할 값어치가 있다
                continue
            r.raise_for_status()
            return r.json()
        except requests.HTTPError:
            print(f"[HTTP {r.status_code}] {r.text[:300]}")
            if 400 <= r.status_code < 500:
                raise
            if attempt < retries:
                time.sleep(1.5)
        except requests.RequestException as e:
            print(f"[REQ] {e}")
            if attempt < retries:
                time.sleep(1.5)
    raise RuntimeError("Tmap API 호출 실패")


def call_tmap_chunked(start, end, via_points, headers=None, url=None, max_via=None,
                      start_time=None):
    """경유지가 max_via를 넘으면 구간을 나눠 여러 번 호출한다.

    각 구간의 마지막 경유지를 그 구간의 도착지로 삼고,
    다음 구간의 출발지로 이어 붙인다. 반환: GeoJSON 응답 리스트(순서대로).

    max_via를 주지 않으면 **이 요청에 쓸 엔드포인트의 상한**을 따른다.
    경유지가 30을 넘으면 routeSequential100(상한 100), 100을 넘으면 routeSequential200(상한 200)이 선택되므로, 현실적인
    클러스터 크기(최대 26곳)에서는 분할이 일어나지 않는다.
    """
    if max_via is None:
        # 엔드포인트를 고정했으면 **그 엔드포인트의** 상한을 따른다. 예전에는 가장
        # 큰 상한(200)을 써서 routeSequential30에 31곳 넘게 한 번에 보낼 수 있었다.
        # 표에 없는 주소(사용자 지정)만 예전처럼 가장 큰 상한으로 본다.
        if url is None:
            max_via = _max_via(pick_endpoint(len(via_points)))
        else:
            known = [e for e in ENDPOINTS if e.url == url]
            max_via = _max_via(known[0]) if known else MAX_VIA

    if len(via_points) <= max_via:
        return [call_tmap_sequential(start, end, via_points, headers=headers, url=url,
                                     start_time=start_time)]

    geo_list = []
    current_start = start
    remaining = list(via_points)

    while remaining:
        chunk = remaining[:max_via]
        remaining = remaining[max_via:]

        if remaining:
            # 구간 도착지 = 이번 청크의 마지막 경유지
            last = chunk[-1]
            leg_end = {"name": last["viaPointName"], "X": last["viaX"], "Y": last["viaY"]}
            leg_vias = chunk[:-1]
        else:
            leg_end = end
            leg_vias = chunk

        geo_list.append(
            call_tmap_sequential(current_start, leg_end, leg_vias, headers=headers,
                                 url=url, start_time=start_time)
        )
        current_start = leg_end

    return geo_list


def extract_cumulative_times(geojson):
    """TMAP GeoJSON에서 선분(properties.time: 초)을 누적해
    각 포인트(S, V..., E) 도달 누적 시간을 계산한다.

    반환: {'point_coords': [(lat, lon, ptype, props), ...], 'elapsed_sec': [누적초 or None, ...]}
    일부 응답에 선분 time이 없으면 elapsed_sec는 None 리스트.
    """
    features = geojson.get("features", [])

    segment_times = []
    for f in features:
        if f.get("geometry", {}).get("type") == "LineString":
            t = f.get("properties", {}).get("time")
            segment_times.append(int(t) if t is not None else None)

    point_coords = []
    for f in features:
        if f.get("geometry", {}).get("type") == "Point":
            lon, lat = f["geometry"].get("coordinates", [None, None])
            ptype = f.get("properties", {}).get("pointType")
            point_coords.append((lat, lon, ptype, f.get("properties", {})))

    if not segment_times or any(t is None for t in segment_times):
        return {"point_coords": point_coords, "elapsed_sec": [None] * len(point_coords)}

    elapsed = [0]
    acc = 0
    for t in segment_times:
        acc += int(t)
        elapsed.append(acc)

    # 길이가 어긋나면 패딩/자르기
    if len(elapsed) < len(point_coords):
        elapsed += [elapsed[-1]] * (len(point_coords) - len(elapsed))
    elif len(elapsed) > len(point_coords):
        elapsed = elapsed[:len(point_coords)]
    return {"point_coords": point_coords, "elapsed_sec": elapsed}


def merge_tmap_results(geo_list):
    """분할 호출된 GeoJSON 결과들을 하나의 경로로 이어 붙인다.

    - features: 모든 응답의 feature를 순서대로 합침 (지도에 그대로 그림)
    - point_coords / elapsed_sec: 구간 경계의 중복 포인트를 제거하고
      누적 시간에 이전 구간의 총 시간을 더함.
      한 구간이라도 시간 정보가 없으면 전체 elapsed_sec는 None 리스트.
    """
    features = []
    point_coords = []
    elapsed_sec = []
    offset = 0
    timing_ok = True

    for i, geo in enumerate(geo_list):
        features.extend(geo.get("features", []))

        timing = extract_cumulative_times(geo)
        pts = timing["point_coords"]
        els = timing["elapsed_sec"]

        if i > 0:
            # 이전 구간의 도착점 == 이번 구간의 출발점 → 중복 제거
            pts = pts[1:]
            els = els[1:]

        if any(e is None for e in els):
            timing_ok = False

        point_coords.extend(pts)
        if timing_ok:
            shifted = [e + offset for e in els]
            elapsed_sec.extend(shifted)
            if shifted:
                offset = shifted[-1]

    if not timing_ok:
        elapsed_sec = [None] * len(point_coords)

    return {"features": features, "point_coords": point_coords, "elapsed_sec": elapsed_sec}
