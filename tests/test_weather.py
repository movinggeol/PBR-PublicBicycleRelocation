"""날씨 원천 회귀 테스트 (docs/분석/WEATHER.md).

지키는 것:
  - **빈칸의 뜻이 컬럼마다 다르다** — 강수·적설의 빈칸은 0(안 왔다)이고,
    기온·풍속·습도의 빈칸은 진짜 결측이다. 한 규칙으로 채우면 비 안 온 시간이
    통째로 사라지거나, 장비가 멎은 시각이 한겨울 기온이 된다.
  - **겨울 강수는 3시간 누적** — 11~3월은 03·06·09시에만 값이 있고 그 값은 직전
    3시간 합이다. 펴 주지 않으면 창(_05_10) 밖에서 온 비가 창 안으로 딸려 들어온다.
  - **창 접기** — 강수는 합, 기온·바람은 평균, 적설은 최대. 자정을 넘기는 창은
    시작한 날짜로 묶는다.
  - **자료가 없어도 죽지 않는다** — 날씨는 있으면 좋고 없어도 되는 입력이다.

API는 부르지 않는다(응답 문자열을 직접 넣어 파싱만 본다). 실호출 검증은
docs/구현/TESTING.md 참고.
"""
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import weather


def write_csv(directory: Path, name: str, rows: list, encoding: str = "cp949") -> Path:
    """포털 CSV와 같은 헤더로 파일을 만든다(지점·지점명 컬럼 포함)."""
    header = "지점,지점명,일시,기온(°C),강수량(mm),풍속(m/s),습도(%),적설(cm)"
    path = directory / name
    path.write_text("\n".join([header, *rows]) + "\n", encoding=encoding)
    return path


def hour_rows(day: str, values: dict, hours=range(24)) -> list:
    """하루치 정시 관측. values[시각] = (기온, 강수, 풍속, 습도, 적설), 없으면 빈칸."""
    rows = []
    for hour in hours:
        temp, rain, wind, humid, snow = values.get(hour, (10.0, "", 1.0, 50.0, ""))
        rows.append(f"133,대전,{day} {hour:02d}:00,{temp},{rain},{wind},{humid},{snow}")
    return rows


def test_없는_경로는_빈_표를_돌려준다(tmp_path):
    """날씨가 없다고 파이프라인을 멈추면 안 된다 — 선택적 입력이다."""
    frame = weather.load_hourly(tmp_path / "없는폴더")
    assert frame.empty
    assert list(frame.columns) == list(weather.COLUMNS)


def test_강수_빈칸은_0이고_기온_빈칸은_이어_붙인다(tmp_path):
    rows = hour_rows("2025-06-01", {
        3: (20.0, 2.5, 1.0, 60.0, ""),      # 비가 온 시각
        4: ("", "", 1.0, 60.0, ""),          # 기온만 결측
    }, hours=range(6))
    write_csv(tmp_path, "기상자료.csv", rows)

    frame = weather.load_hourly(tmp_path)
    assert frame["rain"].isna().sum() == 0
    assert frame.loc[frame["time"].dt.hour == 0, "rain"].item() == 0.0   # 빈칸 = 안 왔다
    assert frame.loc[frame["time"].dt.hour == 3, "rain"].item() == 2.5
    # 기온은 0으로 채우지 않는다 — 앞(3시 20.0)과 뒤(5시 10.0)를 이어 15.0이 나온다.
    assert frame.loc[frame["time"].dt.hour == 4, "temp"].item() == pytest.approx(15.0)


def test_겨울_3시간_누적_강수를_세_시간에_나눈다(tmp_path):
    """11~3월은 3의 배수 시각에만 값이 있고 그것이 직전 3시간 합이다."""
    rows = hour_rows("2025-01-10", {6: (0.0, 3.0, 1.0, 60.0, "")}, hours=range(9))
    write_csv(tmp_path, "겨울.csv", rows)

    frame = weather.load_hourly(tmp_path)
    by_hour = frame.set_index(frame["time"].dt.hour)["rain"]
    assert by_hour[4] == pytest.approx(1.0)
    assert by_hour[5] == pytest.approx(1.0)
    assert by_hour[6] == pytest.approx(1.0)
    assert frame["rain"].sum() == pytest.approx(3.0)   # 총량은 그대로다


def test_여름_1시간_강수는_그대로_둔다(tmp_path):
    """4~10월은 시간 단위 기록이다. 나누면 있지도 않은 비가 앞 시각에 생긴다."""
    rows = hour_rows("2025-06-10", {6: (20.0, 3.0, 1.0, 60.0, "")}, hours=range(9))
    write_csv(tmp_path, "여름.csv", rows)

    frame = weather.load_hourly(tmp_path)
    by_hour = frame.set_index(frame["time"].dt.hour)["rain"]
    assert by_hour[6] == pytest.approx(3.0)
    assert by_hour[5] == 0.0


def test_겨울이어도_앞_시각에_값이_있으면_나누지_않는다(tmp_path):
    """11월 초처럼 시간 단위 구간이 섞여 있다 — 달만 보고 나누면 멀쩡한 값을 쪼갠다."""
    rows = hour_rows("2025-11-08", {
        4: (10.0, 0.5, 1.0, 60.0, ""),
        5: (10.0, 0.5, 1.0, 60.0, ""),
        6: (10.0, 3.0, 1.0, 60.0, ""),
    }, hours=range(9))
    write_csv(tmp_path, "십일월.csv", rows)

    frame = weather.load_hourly(tmp_path)
    by_hour = frame.set_index(frame["time"].dt.hour)["rain"]
    assert by_hour[6] == pytest.approx(3.0)
    assert by_hour[5] == pytest.approx(0.5)


def test_여러_파일을_이어_붙이고_중복은_지운다(tmp_path):
    """포털은 해가 바뀌면 파일을 나눠 준다. 겹치는 시각은 한 번만 남아야 한다."""
    write_csv(tmp_path, "2025.csv", hour_rows("2025-12-31", {}, hours=[22, 23]))
    write_csv(tmp_path, "2026.csv",
              hour_rows("2025-12-31", {23: (5.0, "", 1.0, 50.0, "")}, hours=[23])
              + hour_rows("2026-01-01", {}, hours=[0]))

    frame = weather.load_hourly(tmp_path)
    assert len(frame) == 3
    assert frame["time"].is_monotonic_increasing
    assert frame.loc[frame["time"] == pd.Timestamp("2025-12-31 23:00"), "temp"].item() == 5.0


def test_utf8_파일도_읽는다(tmp_path):
    write_csv(tmp_path, "utf8.csv", hour_rows("2025-06-01", {}, hours=[0]),
              encoding="utf-8-sig")
    assert len(weather.load_hourly(tmp_path)) == 1


def test_창을_접을_때_강수는_합_기온은_평균(tmp_path):
    rows = hour_rows("2025-06-02", {
        5: (10.0, 1.0, 1.0, 50.0, ""),
        6: (20.0, 2.0, 3.0, 50.0, ""),
    }, hours=range(5, 10))
    write_csv(tmp_path, "창.csv", rows)

    folded = weather.window_frame(weather.load_hourly(tmp_path), "_05_10")
    row = folded.iloc[0]
    assert row["date"] == "2025-06-02"
    assert row["rain"] == pytest.approx(3.0)          # 5시간 총량
    assert row["temp"] == pytest.approx((10 + 20 + 10 + 10 + 10) / 5)
    assert row["hours"] == 5


def test_자정을_넘긴_창은_시작한_날짜로_묶는다(tmp_path):
    """_20_05의 새벽 4시는 전날 밤과 같은 회차다."""
    rows = (hour_rows("2025-06-02", {20: (10.0, 1.0, 1.0, 50.0, "")}, hours=range(20, 24))
            + hour_rows("2025-06-03", {1: (10.0, 2.0, 1.0, 50.0, "")}, hours=range(0, 5)))
    write_csv(tmp_path, "야간.csv", rows)

    folded = weather.window_frame(weather.load_hourly(tmp_path), "_20_05")
    assert list(folded["date"]) == ["2025-06-02"]
    assert folded["rain"].item() == pytest.approx(3.0)
    assert folded["hours"].item() == 9                # 20~23시 + 0~4시


def test_적설은_더하지_않고_최대를_쓴다(tmp_path):
    """쌓인 높이라 더하면 다섯 배가 된다."""
    rows = hour_rows("2025-01-20", {
        5: (-2.0, "", 1.0, 60.0, 3.0),
        6: (-2.0, "", 1.0, 60.0, 5.0),
    }, hours=range(5, 10))
    write_csv(tmp_path, "눈.csv", rows)

    folded = weather.window_frame(weather.load_hourly(tmp_path), "_05_10")
    assert folded["snow"].item() == pytest.approx(5.0)


def test_빈_자료로_창을_접어도_죽지_않는다():
    folded = weather.window_frame(pd.DataFrame(columns=list(weather.COLUMNS)), "_05_10")
    assert folded.empty
    assert "rain" in folded.columns


def test_날씨가_덮지_못하는_달은_날씨_실험에서_뺀다():
    """날씨 실험은 날씨 없는 날의 배율을 1.0으로 채운다 — 그런 달이 섞이면 '개선 0'으로
    평균을 희석한다(2026-09-26, 대여이력이 날씨보다 다섯 달 앞서 시작한다)."""
    hours = list(pd.date_range("2025-01-01", "2025-01-31 23:00", freq="h"))
    hours += list(pd.date_range("2025-02-01", "2025-02-10 23:00", freq="h"))   # 2월은 열흘뿐
    hourly = pd.DataFrame({"time": hours, "rain": 0.0})

    kept = weather.covered_periods(["24년 12월", "25년 01월", "25년 02월"], hourly)

    assert kept == ["25년 01월"]
    assert weather.covered_periods(["25년 01월"], hourly.iloc[0:0]) == []


class FakeResponse:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code
        self.encoding = None


API_ROW = ("202511030900 133  36  0.6  -9 -9.0   -9 1022.3 1030.8  2   1.9   5.5"
           "  -2.8  55.0   5.0   -9.0   -9.0   -9.0   -9.0   -9.0   -9.0   -9.0")


def test_API_응답에서_값을_꺼내고_결측은_None(monkeypatch):
    """-9는 값이 아니라 '없음'이다. 0으로 읽으면 비 안 온 날이 폭우가 된다."""
    monkeypatch.setenv(weather.API_KEY_ENV, "테스트키")
    monkeypatch.setattr(weather.requests, "get",
                        lambda *a, **k: FakeResponse("#헤더\n" + API_ROW + "\n"))

    observed = weather.fetch_hour("202511030900")
    assert observed["temp"] == pytest.approx(5.5)
    assert observed["humid"] == pytest.approx(55.0)
    assert observed["wind"] == pytest.approx(0.6)
    # -9는 숫자가 아니라 '없음'이라 None으로 온다. 그것이 무강수인지 자료없음인지는
    # 부르는 쪽이 계절·시각을 보고 판단한다(webapp/weather_view.py).
    assert observed["rain"] is None
    assert observed["time"] == pd.Timestamp("2025-11-03 09:00")


@pytest.mark.parametrize("raw, expected", [("-12.3", -12.3), ("-9.0", -9.0), ("-99.0", None)])
def test_영하_9도_아래_기온은_결측이_아니다(raw, expected):
    """-9 이하를 '없음'으로 읽는 규칙은 음수가 될 수 없는 칸(강수 · 풍속 · 습도 · 적설)의
    것이다. 기온에도 걸려 대전 겨울 아침 -12.3°C가 '없음'으로 보였다(1.26.408)."""
    fields = API_ROW.split()
    fields[weather.API_FIELDS["temp"]] = raw
    got = weather._value(fields, "temp")
    assert got == (pytest.approx(expected) if expected is not None else None)
    assert weather._value(fields, "rain") is None, "강수의 -9는 그대로 '없음'이다"


def test_키가_없으면_사람이_읽을_문구로_알린다(monkeypatch):
    monkeypatch.delenv(weather.API_KEY_ENV, raising=False)
    monkeypatch.setattr(weather, "_api_key",
                        lambda: (_ for _ in ()).throw(
                            weather.WeatherError(f"{weather.API_KEY_ENV}가 .env에 없습니다.")))
    with pytest.raises(weather.WeatherError, match="없습니다"):
        weather.fetch_hour()


def test_활용신청_안내가_오면_자료로_착각하지_않는다(monkeypatch):
    """403이 아니라 200에 JSON 알림으로 오는 경우가 있다."""
    monkeypatch.setenv(weather.API_KEY_ENV, "테스트키")
    body = '{ "result" : { "status" : 403, "message" : "활용신청이 필요한 API 입니다." } }'
    monkeypatch.setattr(weather.requests, "get", lambda *a, **k: FakeResponse(body))
    with pytest.raises(weather.WeatherError, match="알림"):
        weather.fetch_hour()


def test_긴_기간을_시각별_호출로_받지_않는다(monkeypatch):
    """한 시각씩 부르는 API다 — 몇 달치를 이걸로 받으면 호출이 수천 번이 된다."""
    monkeypatch.setenv(weather.API_KEY_ENV, "테스트키")
    with pytest.raises(weather.WeatherError, match="상한"):
        weather.fetch_range("2025-01-01 00:00", "2025-01-31 23:00")


FORECAST_BODY = (
    "#START7777\n"
    "# 헤더 설명\n"
    '11C20401 202608291100 202608291200 A02  0 133 2 xel********* 장민준     SW 1 W   30  70 DB04    1 "흐리고 가끔 비"\n'
    '11C20401 202608291100 202608300000 A02  1 133 2 xel********* 장민준     W  1 NW  23  80 DB04    0 "흐림"\n'
    "#7777END\n"
)


def test_예보문의_따옴표_구는_공백으로_안_깨진다(monkeypatch):
    """WF(예보문)가 `"흐리고 가끔 비"`처럼 따옴표 안에 공백을 품는다.

    2026-08-29에 단기육상예보(`fct_afs_dl.php`)를 활용신청받아 실제로 확인한
    형식이다 — 관측(`kma_sfctm2`)과 별개로 활용신청해야 한다.
    """
    monkeypatch.setenv(weather.API_KEY_ENV, "테스트키")
    monkeypatch.setattr(weather.requests, "get",
                        lambda *a, **k: FakeResponse(FORECAST_BODY))

    forecast = weather.fetch_forecast()
    assert len(forecast) == 2
    assert forecast.iloc[0]["text"] == "흐리고 가끔 비"
    assert forecast.iloc[0]["valid_at"] == pd.Timestamp("2026-08-29 12:00")
    assert forecast.iloc[0]["temp"] == 30
    assert forecast.iloc[0]["rain_prob"] == 70
    assert forecast.iloc[0]["rain_type"] == "1"
    # 강수유무코드 '0'(없음)도 그대로 남는다 — 판정은 부르는 쪽의 몫이다.
    assert forecast.iloc[1]["rain_type"] == "0"


def test_예보도_관측과_같은_방식으로_활용신청_안내를_구분한다(monkeypatch):
    monkeypatch.setenv(weather.API_KEY_ENV, "테스트키")
    body = '{ "result" : { "status" : 403, "message" : "활용신청이 필요한 API 입니다." } }'
    monkeypatch.setattr(weather.requests, "get", lambda *a, **k: FakeResponse(body))
    with pytest.raises(weather.WeatherError, match="알림"):
        weather.fetch_forecast()


def test_예보_자료가_없으면_빈_표를_돌려준다(monkeypatch):
    monkeypatch.setenv(weather.API_KEY_ENV, "테스트키")
    monkeypatch.setattr(weather.requests, "get",
                        lambda *a, **k: FakeResponse("#START7777\n#7777END\n"))
    forecast = weather.fetch_forecast()
    assert forecast.empty
    assert list(forecast.columns) == [
        "issued_at", "valid_at", "temp", "rain_prob", "sky_code", "rain_type", "text"]


def test_격자좌표는_대전_관제센터_실측과_맞는다():
    """LCC 변환식 — 대전 관제센터 좌표로 실제 기온·강수량 격자와 대조해 확인했다
    (2026-08-29, docs/분석/WEATHER.md). 값이 바뀌면 대전이 아닌 다른 칸을 읽는다."""
    assert weather.latlon_to_grid(36.406607, 127.306457) == (66, 102)


def test_격자_결측은_nan으로_바뀐다(monkeypatch):
    monkeypatch.setenv(weather.API_KEY_ENV, "테스트키")
    monkeypatch.setattr(weather, "GRID_NX", 2)
    monkeypatch.setattr(weather, "GRID_NY", 2)
    body = " -99.00,   0.00, \n   1.50,   2.00, \n"
    monkeypatch.setattr(weather.requests, "get", lambda *a, **k: FakeResponse(body))

    grid = weather.fetch_grid("2026082820", "2026082821")
    assert grid.shape == (2, 2)
    assert np.isnan(grid[0, 0])
    assert grid[0, 1] == pytest.approx(0.0)
    assert grid[1, 1] == pytest.approx(2.0)


def test_격자_크기가_예상과_다르면_알린다(monkeypatch):
    """줄바꿈 폭(20칸)이 격자 폭(149칸)을 나누어떨어뜨리지 않아 값 하나가
    여러 줄에 걸쳐 온다 — 총 개수로만 모양을 확인할 수 있다."""
    monkeypatch.setenv(weather.API_KEY_ENV, "테스트키")
    monkeypatch.setattr(weather, "GRID_NX", 2)
    monkeypatch.setattr(weather, "GRID_NY", 2)
    monkeypatch.setattr(weather.requests, "get", lambda *a, **k: FakeResponse("1.0, 2.0,\n"))
    with pytest.raises(weather.WeatherError, match="격자 크기"):
        weather.fetch_grid("2026082820", "2026082821")


def test_격자도_관측과_같은_방식으로_활용신청_안내를_구분한다(monkeypatch):
    monkeypatch.setenv(weather.API_KEY_ENV, "테스트키")
    body = '{ "result" : { "status" : 403, "message" : "활용신청이 필요한 API 입니다." } }'
    monkeypatch.setattr(weather.requests, "get", lambda *a, **k: FakeResponse(body))
    with pytest.raises(weather.WeatherError, match="알림"):
        weather.fetch_grid("2026082820", "2026082821")


def test_격자에서_점_값을_꺼낸다(monkeypatch):
    monkeypatch.setattr(weather, "latlon_to_grid", lambda lat, lon: (2, 1))
    grid = np.array([[10.0, 20.0], [30.0, np.nan]])
    assert weather.grid_value(grid, 0, 0) == pytest.approx(20.0)


def test_격자_밖_점은_None(monkeypatch):
    monkeypatch.setattr(weather, "latlon_to_grid", lambda lat, lon: (2, 2))
    grid = np.array([[10.0, 20.0], [30.0, np.nan]])
    assert weather.grid_value(grid, 0, 0) is None


# ---------------- 계획 화면의 '지금 날씨' (webapp/weather_view.py) ----------------
#
# 지키는 것:
#   - **화면을 그리는 요청에서 외부 API를 부르지 않는다** — 폼이 늦게 뜨면 안 된다.
#   - **API가 죽어도 화면은 산다** — 날씨는 있으면 좋고 없어도 되는 정보다.
#   - **-9를 '모름'으로 읽지 않는다** — 여름 내내 '모름'만 뜨게 된다.

from webapp import weather_view


def observation(**over) -> dict:
    base = {"time": pd.Timestamp("2026-07-05 05:00"), "stn": 133, "temp": 23.1,
            "wind": 0.0, "humid": 97.0, "rain": None, "rain_day": None, "snow": None}
    base.update(over)
    return base


def test_비가_오면_눈에_띄게_알리고_필요량을_말해_준다():
    described = weather_view.describe(observation(rain=9.4, rain_day=9.7))

    assert described["raining"] is True
    assert described["state"] == "raining"
    assert weather_view.RAINY_NEED_SHARE in described["note"]


def test_약한_비는_비_온_날로_치지_않는다():
    """문턱은 weather.RAIN_MM 하나다 — 학습·측정·화면이 같은 '비'를 가리켜야 한다."""
    described = weather_view.describe(observation(rain=0.2))
    assert described["raining"] is False


def test_여름의_결측은_무강수로_읽는다():
    """API는 비가 안 오면 -9를 준다(실측). 이걸 '모름'으로 읽으면 늘 모름만 뜬다."""
    described = weather_view.describe(observation())
    assert described["state"] == "dry"


def test_겨울의_3시간_사이_시각만_모른다고_말한다():
    """11~3월은 3시간마다만 강수가 온다 — 그 사이 시각의 -9는 진짜 모름이다."""
    between = weather_view.describe(observation(time=pd.Timestamp("2026-01-10 07:00")))
    on_mark = weather_view.describe(observation(time=pd.Timestamp("2026-01-10 06:00")))

    assert between["state"] == "unknown"
    assert on_mark["state"] == "dry"


def test_지금은_그쳤어도_오늘_비가_왔으면_알린다():
    described = weather_view.describe(observation(rain=None, rain_day=12.0))
    assert described["state"] == "rained_today" and described["raining"] is True


def test_API가_죽어도_화면은_산다(monkeypatch):
    weather_view.reset_cache()
    monkeypatch.setattr(weather_view.weather, "fetch_hour",
                        lambda *a, **k: (_ for _ in ()).throw(
                            weather.WeatherError("키가 없습니다")))

    described = weather_view.current()
    assert described["available"] is False and described["raining"] is False
    assert "키가 없습니다" in described["error"]


def test_화면을_여러_번_열어도_API는_한_번만_부른다(monkeypatch):
    """정시마다 갱신되는 값이라 10분 캐시로 충분하다."""
    weather_view.reset_cache()
    calls = []
    monkeypatch.setattr(weather_view.weather, "fetch_hour",
                        lambda *a, **k: calls.append(1) or observation(rain=5.0))

    weather_view.current()
    weather_view.current()
    assert len(calls) == 1

    weather_view.current(force=True)          # 새로고침은 다시 부른다
    assert len(calls) == 2
    weather_view.reset_cache()


def test_실행_화면은_외부_API를_부르지_않고_뜬다(monkeypatch):
    """폼을 그리는 요청 안에서 날씨를 부르면, API가 느릴 때 폼 자체가 늦게 뜬다."""
    from fastapi.testclient import TestClient

    from webapp.app import app

    called = []
    monkeypatch.setattr(weather_view.weather, "fetch_hour",
                        lambda *a, **k: called.append(1) or observation())

    page = TestClient(app).get("/run")
    assert page.status_code == 200
    assert 'id="weather"' in page.text        # 자리는 있고
    assert not called                          # 부르지는 않았다


def test_날씨_API는_실패해도_200으로_답한다(monkeypatch):
    """화면이 이걸로 죽으면 안 된다 — 실패도 available=false로 알린다."""
    from fastapi.testclient import TestClient

    from webapp.app import app

    weather_view.reset_cache()
    monkeypatch.setattr(weather_view.weather, "fetch_hour",
                        lambda *a, **k: (_ for _ in ()).throw(
                            weather.WeatherError("기상청 API 호출 실패: 500")))

    response = TestClient(app).get("/api/weather")
    assert response.status_code == 200
    assert response.json()["available"] is False
    weather_view.reset_cache()


# ------------- 계획 대상일 예보 (webapp/weather_view.py, 1.26.25) -------------
#
# 지키는 것:
#   - **계획은 하루 앞서 세운다** — 기본 대상일은 오늘이 아니라 내일이다.
#   - **맑은 날에는 격자를 부르지 않는다** — 시각마다 한 번씩 부르는 API다.
#   - **mm이 있으면 mm이 이긴다** — 확률은 '얼마나 올지'를 말하지 않는다(1.26.17).
#   - 관측과 마찬가지로 **죽지 않는다**.

def forecast_blocks(rain_prob=70, rain_type="1", temp=28.0) -> pd.DataFrame:
    """대상일(내일) 하루를 덮는 12시간 구간 둘."""
    target = pd.Timestamp(date.today() + timedelta(days=1))
    return pd.DataFrame({
        "issued_at": [pd.Timestamp(date.today()) + pd.Timedelta(hours=23)] * 2,
        "valid_at": [target + pd.Timedelta(hours=12), target + pd.Timedelta(days=1)],
        "temp": [temp, temp - 3], "rain_prob": [rain_prob, rain_prob - 10],
        "sky_code": ["DB04", "DB04"], "rain_type": [rain_type, "0"],
        "text": ["흐리고 가끔 비", "흐림"],
    })


def test_예보의_기본_대상일은_오늘이_아니라_내일이다(monkeypatch):
    """계획을 하루 앞서 세우므로, 정작 맞아야 하는 것은 '지금'이 아니라 그날이다."""
    weather_view.reset_cache()
    monkeypatch.setattr(weather_view.weather, "fetch_forecast",
                        lambda *a, **k: forecast_blocks(rain_prob=0, rain_type="0"))

    described = weather_view.forecast()
    assert described["target_date"] == (date.today() + timedelta(days=1)).strftime("%Y-%m-%d")
    assert described["when"] == "내일"
    weather_view.reset_cache()


def test_맑은_날에는_격자를_부르지_않는다(monkeypatch):
    """격자는 **시각마다 한 번씩** 부르는 API다. 전부 0인 값을 열 번 넘게 받을 이유가 없다."""
    weather_view.reset_cache()
    grid_calls = []
    monkeypatch.setattr(weather_view.weather, "fetch_forecast",
                        lambda *a, **k: forecast_blocks(rain_prob=10, rain_type="0"))
    monkeypatch.setattr(weather_view.weather, "fetch_grid",
                        lambda *a, **k: grid_calls.append(1) or np.zeros((2, 2)))

    described = weather_view.forecast()
    assert not grid_calls
    assert described["state"] == "dry_expected"
    assert described["raining"] is False
    weather_view.reset_cache()


def test_비가_예보되면_격자로_강수량까지_확인한다(monkeypatch):
    """확률만으로는 수요를 못 맞힌다(1.26.17). 격자 mm이 있어야 한다(1.26.18)."""
    weather_view.reset_cache()
    monkeypatch.setattr(weather_view.weather, "fetch_forecast",
                        lambda *a, **k: forecast_blocks(rain_prob=70, rain_type="1"))
    monkeypatch.setattr(weather_view.weather, "fetch_grid",
                        lambda *a, **k: np.full((2, 2), 2.0))
    monkeypatch.setattr(weather_view.weather, "grid_value", lambda *a, **k: 2.0)

    described = weather_view.forecast()
    assert described["state"] == "rain_expected"
    assert described["rain_mm"] == pytest.approx(2.0 * len(weather_view.FORECAST_HOURS))
    assert described["rain_mm_peak"] == pytest.approx(2.0)
    assert weather_view.RAINY_NEED_SHARE in described["note"]
    weather_view.reset_cache()


def test_예보된_양이_적으면_비_온_날로_치지_않는다(monkeypatch):
    """`RAIN_MM` 문턱은 관측과 같은 것을 쓴다 — 약한 비는 이용에 거의 영향이 없다."""
    weather_view.reset_cache()
    monkeypatch.setattr(weather_view.weather, "fetch_forecast",
                        lambda *a, **k: forecast_blocks(rain_prob=40, rain_type="1"))
    monkeypatch.setattr(weather_view.weather, "fetch_grid",
                        lambda *a, **k: np.zeros((2, 2)))
    monkeypatch.setattr(weather_view.weather, "grid_value", lambda *a, **k: 0.0)

    described = weather_view.forecast()
    assert described["state"] == "drizzle_expected"
    assert described["raining"] is False
    weather_view.reset_cache()


def test_격자가_죽어도_확률로_말은_한다(monkeypatch):
    """한 원천이 죽었다고 화면이 아무 말도 못 하면 안 된다."""
    weather_view.reset_cache()
    monkeypatch.setattr(weather_view.weather, "fetch_forecast",
                        lambda *a, **k: forecast_blocks(rain_prob=70, rain_type="1"))
    monkeypatch.setattr(weather_view.weather, "fetch_grid",
                        lambda *a, **k: (_ for _ in ()).throw(
                            weather.WeatherError("격자 실패")))

    described = weather_view.forecast()
    assert described["available"] is True
    assert described["rain_mm"] is None
    # mm을 모르면 강수형태로 판단한다 — 확률만 있을 때보다 강하게 말한다.
    assert described["state"] == "rain_expected"
    weather_view.reset_cache()


def test_예보_API가_죽어도_화면은_산다(monkeypatch):
    weather_view.reset_cache()
    monkeypatch.setattr(weather_view.weather, "fetch_forecast",
                        lambda *a, **k: (_ for _ in ()).throw(
                            weather.WeatherError("활용신청이 필요한 API")))

    described = weather_view.forecast()
    assert described["available"] is False
    assert described["raining"] is False
    weather_view.reset_cache()


def test_예보도_같은_날짜면_API를_다시_부르지_않는다(monkeypatch):
    weather_view.reset_cache()
    calls = []
    monkeypatch.setattr(weather_view.weather, "fetch_forecast",
                        lambda *a, **k: calls.append(1) or forecast_blocks(
                            rain_prob=0, rain_type="0"))

    weather_view.forecast()
    weather_view.forecast()
    assert len(calls) == 1

    weather_view.forecast(target=date.today() + timedelta(days=2))   # 날짜가 다르면 다시
    assert len(calls) == 2
    weather_view.reset_cache()


def test_실행_화면은_예보도_부르지_않고_뜬다(monkeypatch):
    from fastapi.testclient import TestClient

    from webapp.app import app

    called = []
    monkeypatch.setattr(weather_view.weather, "fetch_forecast",
                        lambda *a, **k: called.append(1) or forecast_blocks())

    page = TestClient(app).get("/run")
    assert page.status_code == 200
    assert 'id="forecast"' in page.text        # 자리는 있고
    assert not called                           # 부르지는 않았다


def test_예보_API는_실패해도_200으로_답한다(monkeypatch):
    from fastapi.testclient import TestClient

    from webapp.app import app

    weather_view.reset_cache()
    monkeypatch.setattr(weather_view.weather, "fetch_forecast",
                        lambda *a, **k: (_ for _ in ()).throw(
                            weather.WeatherError("기상청 API 호출 실패: 500")))

    response = TestClient(app).get("/api/forecast")
    assert response.status_code == 200
    assert response.json()["available"] is False
    weather_view.reset_cache()


def test_잘못된_대상일은_400이_아니라_안내로_답한다(monkeypatch):
    """화면이 이걸로 죽으면 안 된다 — 형식 오류도 200에 available=false로 알린다."""
    from fastapi.testclient import TestClient

    from webapp.app import app

    response = TestClient(app).get("/api/forecast?target_date=2026-13-45")
    assert response.status_code == 200
    assert response.json()["available"] is False
    assert "YYYY-MM-DD" in response.json()["error"]


# ------------- 예보 결측 표지(-99)와 기온 라벨 (2026-12-02) -------------

def test_예보의_결측_표지는_결측으로_읽는다():
    """기상청 예보는 값이 없는 칸에 -99를 채운다. 두 12시간 구간이 모두 -99면 화면에 *"-99℃"* ·
    *"강수확률 -99%"* 가 찍혔다. 기온(`temp`)과 강수확률(`rain_prob`) 둘 다 결측(None)으로 읽는다."""
    blocks = forecast_blocks(rain_prob=70, rain_type="0")
    blocks["temp"] = [-99.0, -99.0]
    blocks["rain_prob"] = [-99.0, -99.0]
    described = weather_view.describe_forecast(blocks, date.today() + timedelta(days=1), None)
    assert described["temp"] is None, "-99가 기온으로 남았다"
    assert described["rain_prob"] is None, "-99가 강수확률로 남았다"
    assert described["state"] == "unknown", "확률을 모르는데 '맑음 예상'이라 말한다"
    assert described["available"] is True


def test_한_구간만_결측이면_남은_구간의_값을_쓴다():
    blocks = forecast_blocks(rain_prob=70, rain_type="0")
    blocks["temp"] = [-99.0, 21.0]
    blocks["rain_prob"] = [-99.0, 40.0]
    described = weather_view.describe_forecast(blocks, date.today() + timedelta(days=1), None)
    assert described["temp"] == 21.0 and described["rain_prob"] == 40.0
    # 진짜 영하는 결측이 아니다. 기온은 -50 아래만 표지로 본다
    blocks["temp"] = [-12.3, -15.0]
    cold = weather_view.describe_forecast(blocks, date.today() + timedelta(days=1), None)
    assert cold["temp"] == -12.3, "영하 기온이 결측으로 지워졌다(최고는 두 구간 중 높은 쪽)"
    # 원본 표는 건드리지 않는다
    assert blocks["temp"].tolist() == [-12.3, -15.0]


def test_예보_API가_결측만_주어도_화면은_그_칸을_비운다(monkeypatch):
    from fastapi.testclient import TestClient

    from webapp.app import app

    weather_view.reset_cache()
    blocks = forecast_blocks(rain_prob=0, rain_type="0")
    blocks["temp"] = [-99.0, -99.0]
    blocks["rain_prob"] = [-99.0, -99.0]
    monkeypatch.setattr(weather_view.weather, "fetch_forecast", lambda *a, **k: blocks)
    body = TestClient(app).get("/api/forecast").json()
    assert body["temp"] is None and body["rain_prob"] is None
    assert "-99" not in str(body), body
    weather_view.reset_cache()


def test_예보_기온은_최고라고_적는다():
    """두 12시간 구간 중 높은 쪽을 쓰는데 '24℃'만 적어 지금 기온으로 읽혔다. '최고'를 붙인다."""
    html = (Path(__file__).resolve().parents[1] / "webapp" / "templates" / "index.html").read_text(encoding="utf-8")
    assert 'out.push("최고\\u00a0" + f.temp.toFixed(0) + "℃")' in html, "라벨과 값 사이는 줄바꿈 없는 공백이다"
    assert 'out.push(f.temp.toFixed(0) + "℃")' not in html, "라벨 없는 예보 기온이 남았다"
    assert "#forecast { word-break: keep-all; }" in html, "예보 줄이 낱말 가운데서 꺾인다('최/고')"
    # 지금 날씨(관측)는 그 시각 기온이라 라벨이 필요 없다
    assert 'out.push(w.temp.toFixed(1) + "℃")' in html
    blocks = forecast_blocks(temp=24.0)
    assert weather_view.describe_forecast(blocks, date.today() + timedelta(days=1), None)["temp"] == 24.0, \
        "화면 라벨이 말하는 '최고'(두 구간 중 높은 쪽)와 값이 다르다"
