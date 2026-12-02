"""재고 시계열 수집 회귀 테스트 (docs/구현/COLLECTOR.md).

지키는 것:
  - **창 가드** — 휴일·창 밖에는 API를 부르지 않는다. 스케줄러는 공휴일을 모르므로
    이 가드가 뚫리면 광복절 재고가 평일 데이터에 섞인다.
  - **틱 격자 반올림** — 09:00:03과 09:09:58이 각각 09:00·09:10로 정렬돼야
    날짜가 다른 같은 시각끼리 대조된다.
  - **멱등 저장** — 같은 틱을 다시 저장해도 행이 쌓이지 않는다.
  - **결측 기록** — 실패도 로그에 남아야 '데이터 없음'과 '재고 0'을 구분한다.

API는 부르지 않는다(monkeypatch로 대체). 실호출 검증은 docs/구현/TESTING.md 참고.
"""
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pandas as pd
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import db
import tools.collect_stock as collector

# 2026-08-24 월요일(평일) / 2026-08-22 토요일 / 2026-05-05 화요일이지만 어린이날.
# 마지막 것이 핵심이다 — 스케줄러는 '화요일'이라 깨우고, 거르는 것은 스크립트뿐이다.
WEEKDAY = datetime(2026, 8, 24)
SATURDAY = datetime(2026, 8, 22)
PUBLIC_HOLIDAY = datetime(2026, 5, 5)

WINDOW = (time(9, 0), time(17, 0))
INTERVAL = 10


def sample_frame(stocks=(3, 0, 12)) -> pd.DataFrame:
    """tashu.fetch_stations()가 돌려주는 형태."""
    return pd.DataFrame({
        "station_id": ["ST0001", "ST0002", "ST0003"],
        "station_name": ["타슈 관제센터", "탄방동 한사랑병원", "둔산동 시청"],
        "parking_info": ["10대용*1 / 10", "10대용*1 / 10", "20대용*1 / 20"],
        "lat": [36.3504, 36.3484, 36.3601],
        "lon": [127.3845, 127.3900, 127.3850],
        "stock": list(stocks),
    })


@pytest.fixture
def history_dir(tmp_path, monkeypatch):
    """CSV 백업·로그가 실제 data/ 를 건드리지 않게 임시 경로로 돌린다."""
    path = tmp_path / "재고이력"
    monkeypatch.setattr(collector, "HISTORY_DIR", path)
    return path


@pytest.fixture
def fake_api(monkeypatch):
    """API 호출을 대체하고, 몇 번 불렸는지 기록한다."""
    calls = []

    def fetch():
        calls.append(1)
        return sample_frame()

    monkeypatch.setattr(collector.tashu, "fetch_stations", fetch)
    return calls


# ---- 틱 격자 ----

def test_틱은_가장_가까운_격자로_반올림된다():
    start = WINDOW[0]
    assert collector.tick_of(datetime(2026, 8, 24, 9, 0, 3), start, INTERVAL) \
        == datetime(2026, 8, 24, 9, 0)
    assert collector.tick_of(datetime(2026, 8, 24, 9, 9, 58), start, INTERVAL) \
        == datetime(2026, 8, 24, 9, 10)
    assert collector.tick_of(datetime(2026, 8, 24, 9, 4), start, INTERVAL) \
        == datetime(2026, 8, 24, 9, 0)
    assert collector.tick_of(datetime(2026, 8, 24, 9, 6), start, INTERVAL) \
        == datetime(2026, 8, 24, 9, 10)


def test_하루_기대_틱은_양_끝을_포함한다():
    # 09:00부터 17:00까지 10분 간격이면 49틱(양 끝 포함)이다.
    assert collector.expected_ticks(*WINDOW, INTERVAL) == 49
    assert collector.expected_ticks(time(9, 0), time(17, 0), 30) == 17


def test_수집_창_형식이_잘못되면_알려준다():
    with pytest.raises(SystemExit):
        collector.parse_window("9시부터")
    with pytest.raises(SystemExit):
        collector.parse_window("17:00-09:00")


# ---- 창 가드 ----

def test_평일_창_안이면_수집한다():
    _, allowed, reason = collector.window_state(
        WEEKDAY.replace(hour=10, minute=0), *WINDOW, INTERVAL)
    assert allowed and reason == ""


def test_주말은_거른다():
    _, allowed, reason = collector.window_state(
        SATURDAY.replace(hour=10), *WINDOW, INTERVAL)
    assert not allowed
    assert "휴일" in reason


def test_공휴일은_평일이어도_거른다():
    # 어린이날(화). 스케줄러는 요일만 보고 깨우므로 여기서 막지 못하면 섞인다.
    _, allowed, reason = collector.window_state(
        PUBLIC_HOLIDAY.replace(hour=10), *WINDOW, INTERVAL)
    assert not allowed
    assert "휴일" in reason


@pytest.mark.parametrize("hour,minute", [(8, 50), (17, 20), (23, 0)])
def test_창_밖은_거른다(hour, minute):
    _, allowed, reason = collector.window_state(
        WEEKDAY.replace(hour=hour, minute=minute), *WINDOW, INTERVAL)
    assert not allowed
    assert "창" in reason


def test_휴일에는_API를_부르지_않는다(history_dir, fake_api):
    code = collector.run_tick(PUBLIC_HOLIDAY.replace(hour=10), *WINDOW, INTERVAL)
    assert code == 0            # 건너뛰기는 실패가 아니다
    assert fake_api == []       # 호출 자체가 없어야 한다
    assert not history_dir.exists()


def test_force는_휴일에도_수집한다(history_dir, fake_api):
    code = collector.run_tick(PUBLIC_HOLIDAY.replace(hour=10), *WINDOW, INTERVAL,
                              force=True)
    assert code == 0
    assert len(fake_api) == 1


# ---- 채운 격자 지키기 (놓친 틱 따라잡기, 1.26.269) ----

def test_이미_채운_격자는_API를_다시_부르지_않는다(history_dir, fake_api):
    """스케줄러가 놓친 틱을 뒤늦게 따라잡아도 정시 값은 그대로 둔다."""
    stamp = WEEKDAY.replace(hour=10, minute=0, second=3)
    assert collector.run_tick(stamp, *WINDOW, INTERVAL) == 0
    assert len(fake_api) == 1

    late = WEEKDAY.replace(hour=10, minute=4)      # 같은 10:00 슬롯으로 반올림된다
    assert collector.run_tick(late, *WINDOW, INTERVAL) == 0
    assert len(fake_api) == 1                      # 건너뛰기는 실패가 아니다


def test_늦게_든_틱은_정시_값을_갈아_끼우지_않는다(history_dir, monkeypatch):
    """StartWhenAvailable을 켠 뒤로 이 가드가 격자 정렬을 지킨다."""
    stocks = [(3, 0, 12)]
    monkeypatch.setattr(collector.tashu, "fetch_stations",
                        lambda: sample_frame(stocks[0]))

    collector.run_tick(WEEKDAY.replace(hour=10, minute=0, second=3),
                       *WINDOW, INTERVAL)
    stocks[0] = (9, 9, 9)
    collector.run_tick(WEEKDAY.replace(hour=10, minute=4), *WINDOW, INTERVAL)

    with db.session() as conn:
        frame = db.load_stock_history(conn)
    assert int(frame.loc[frame["station_id"] == "ST0001", "stock"].iloc[0]) == 3


def test_force는_채운_격자도_다시_받는다(history_dir, fake_api):
    """손으로 고쳐 받는 길은 남겨 둔다 — 실패한 틱을 메울 때 쓴다."""
    stamp = WEEKDAY.replace(hour=10, minute=0, second=3)
    assert collector.run_tick(stamp, *WINDOW, INTERVAL) == 0
    assert collector.run_tick(stamp, *WINDOW, INTERVAL, force=True) == 0
    assert len(fake_api) == 2


def test_빈_격자는_묻기만_하고_막지_않는다(history_dir, fake_api):
    """가드가 지나치면 첫 틱까지 막힌다 — 비어 있으면 그대로 수집한다."""
    with db.session() as conn:
        assert db.has_stock_tick(conn, "2026-08-24 10:00") is False
    assert collector.run_tick(WEEKDAY.replace(hour=10), *WINDOW, INTERVAL) == 0
    with db.session() as conn:
        assert db.has_stock_tick(conn, "2026-08-24 10:00") is True


# ---- 휴일 수집 (두 번째 PC 구성, docs/구현/COLLECTOR.md 11장) ----

def test_휴일_포함이면_휴일에도_수집한다(history_dir, fake_api):
    for stamp in (SATURDAY.replace(hour=10), PUBLIC_HOLIDAY.replace(hour=10)):
        code = collector.run_tick(stamp, *WINDOW, INTERVAL, include_holidays=True)
        assert code == 0
    assert len(fake_api) == 2


def test_휴일_포함은_창_가드까지_풀지는_않는다(history_dir, fake_api):
    """`--force`와의 차이가 여기다. 둘 다 풀리면 등록한 창이 무의미해져
    아무 시각에나 틱이 들어오고, 격자 대조가 어긋난다."""
    _, allowed, reason = collector.window_state(
        SATURDAY.replace(hour=23), *WINDOW, INTERVAL, include_holidays=True)
    assert not allowed
    assert "창" in reason

    code = collector.run_tick(SATURDAY.replace(hour=23), *WINDOW, INTERVAL,
                              include_holidays=True)
    assert code == 0            # 건너뛰기는 실패가 아니다
    assert fake_api == []       # 창 밖이라 부르지 않는다


def test_기본값은_여전히_휴일을_거른다(history_dir, fake_api):
    """옵션을 안 주면 지금까지와 똑같아야 한다 — A PC 동작이 바뀌면 안 된다."""
    assert collector.run_tick(PUBLIC_HOLIDAY.replace(hour=10),
                              *WINDOW, INTERVAL) == 0
    assert fake_api == []


# ---- 휴일 전용 옵션은 없다 ----

def test_휴일_전용_옵션은_제거됐다():
    """옛 B PC 휴일 전담 분담용 `--holidays-only`는 2026-09-03에 분담을 폐기했고 1.26.431에서
    옵션을 제거했다. 다시 등록하려 하면 조용히 평일까지 모으지 않고 인자 오류로 멈춰야 한다."""
    with pytest.raises(SystemExit):
        collector.build_parser().parse_args(["--holidays-only"])


# ---- 수집 ----

def test_한_틱을_수집하면_DB_CSV_로그에_남는다(history_dir, fake_api):
    code = collector.run_tick(WEEKDAY.replace(hour=10, minute=0, second=3),
                              *WINDOW, INTERVAL)
    assert code == 0

    with db.session() as conn:
        frame = db.load_stock_history(conn)
    assert len(frame) == 3
    assert frame["observed_at"].unique().tolist() == ["2026-08-24 10:00"]
    assert frame["fetched_at"].notna().all()

    backup = history_dir / "stock_2026-08-24.csv"
    assert backup.exists()
    assert len(pd.read_csv(backup)) == 3

    log = pd.read_csv(history_dir / collector.LOG_NAME)
    assert log["status"].iloc[-1] == "성공"
    assert log["stations"].iloc[-1] == 3


def test_API_실패는_로그에_남고_종료코드가_1이다(history_dir, monkeypatch):
    """결측과 '재고 0'을 나중에 구분하려면 실패가 기록으로 남아야 한다."""
    def boom():
        raise collector.tashu.TashuError("타슈 API 호출 실패: 500")

    monkeypatch.setattr(collector.tashu, "fetch_stations", boom)
    code = collector.run_tick(WEEKDAY.replace(hour=10), *WINDOW, INTERVAL)

    assert code == 1
    log = pd.read_csv(history_dir / collector.LOG_NAME)
    assert log["status"].iloc[-1] == "실패"
    assert "500" in log["detail"].iloc[-1]

    with db.session() as conn:
        assert db.load_stock_history(conn).empty


def test_API가_아닌_실패도_로그에_남고_종료코드가_1이다(history_dir, fake_api, monkeypatch):
    """DB 잠금(60초 뒤 `OperationalError`)이나 Excel이 연 CSV의 `PermissionError`는
    `TashuError`가 아니라 예전에는 그대로 빠져나가 **줄 없이** 사라졌다(pythonw라 트레이스백도
    없다). 그러면 `--status`가 그 공백을 '수집기가 아예 안 돈 구간'으로 단정했다(1.26.408)."""
    import sqlite3

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(collector.db, "save_stock_snapshot", locked)
    code = collector.run_tick(WEEKDAY.replace(hour=10), *WINDOW, INTERVAL)

    assert code == 1
    log = pd.read_csv(history_dir / collector.LOG_NAME)
    assert log["status"].iloc[-1] == "실패"
    assert "OperationalError" in log["detail"].iloc[-1]
    assert "database is locked" in log["detail"].iloc[-1]


def test_dry_run은_저장하지_않는다(history_dir, fake_api):
    code = collector.run_tick(WEEKDAY.replace(hour=10), *WINDOW, INTERVAL,
                              dry_run=True)
    assert code == 0
    assert len(fake_api) == 1
    with db.session() as conn:
        assert db.load_stock_history(conn).empty
    assert not history_dir.exists()


def test_마스터는_하루_한_번만_남는다(history_dir, fake_api):
    collector.run_tick(WEEKDAY.replace(hour=9), *WINDOW, INTERVAL)
    collector.run_tick(WEEKDAY.replace(hour=9, minute=10), *WINDOW, INTERVAL)

    with db.session() as conn:
        rows = conn.execute("SELECT COUNT(*) FROM stock_station_master").fetchone()[0]
        assert rows == 3                       # 대여소 3곳 × 하루 1회
        assert db.has_stock_master(conn, "2026-08-24")
        assert not db.has_stock_master(conn, "2026-08-25")
        # 시계열 쪽은 틱마다 쌓인다
        assert len(db.load_stock_history(conn)) == 6


def test_수집은_station_stock과_runs를_건드리지_않는다(history_dir, fake_api):
    """파이프라인 실행 이력을 오염시키면 웹의 '최근 실행'이 수집 틱을 가리킨다."""
    collector.run_tick(WEEKDAY.replace(hour=10), *WINDOW, INTERVAL)
    with db.session() as conn:
        assert conn.execute("SELECT COUNT(*) FROM station_stock").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


# ---- 저장소 ----

def test_같은_틱을_다시_저장하면_덮어쓴다():
    with db.session() as conn:
        db.save_stock_snapshot(conn, "2026-08-24 10:00", sample_frame((3, 0, 12)))
        db.save_stock_snapshot(conn, "2026-08-24 10:00", sample_frame((5, 0, 12)))
        frame = db.load_stock_history(conn)

    assert len(frame) == 3          # 중복이 쌓이지 않는다
    assert int(frame.loc[frame["station_id"] == "ST0001", "stock"].iloc[0]) == 5


def test_end에_날짜만_줘도_그날이_통째로_들어온다():
    """문자열 비교라 '2026-08-24'는 '00:00'으로 읽힌다 — 그날 오후가 통째로 빠진다."""
    with db.session() as conn:
        db.save_stock_snapshot(conn, "2026-08-24 09:00", sample_frame())
        db.save_stock_snapshot(conn, "2026-08-24 16:50", sample_frame())
        db.save_stock_snapshot(conn, "2026-08-25 09:00", sample_frame())
        frame = db.load_stock_history(conn, start="2026-08-24", end="2026-08-24")

    assert sorted(frame["observed_at"].unique()) == \
        ["2026-08-24 09:00", "2026-08-24 16:50"]


def test_요일_구분으로_거를_수_있다():
    with db.session() as conn:
        db.save_stock_snapshot(conn, "2026-08-24 10:00", sample_frame())   # 월
        db.save_stock_snapshot(conn, "2026-08-22 10:00", sample_frame())   # 토
        db.save_stock_snapshot(conn, "2026-05-05 10:00", sample_frame())   # 어린이날
        weekday = db.load_stock_history(conn, day_type="weekday")
        holiday = db.load_stock_history(conn, day_type="holiday")

    assert weekday["observed_at"].unique().tolist() == ["2026-08-24 10:00"]
    # 휴일 = 주말 ∪ 공휴일. 어린이날이 빠지면 요일 판정이 갈린 것이다.
    assert sorted(holiday["observed_at"].unique()) == \
        ["2026-05-05 10:00", "2026-08-22 10:00"]


def test_대여소를_지정해_읽을_수_있다():
    with db.session() as conn:
        db.save_stock_snapshot(conn, "2026-08-24 10:00", sample_frame())
        frame = db.load_stock_history(conn, stations=["ST0002"])
    assert frame["station_id"].unique().tolist() == ["ST0002"]


def test_틱별_집계는_결측_판정의_원재료다():
    with db.session() as conn:
        db.save_stock_snapshot(conn, "2026-08-24 09:00", sample_frame())
        db.save_stock_snapshot(conn, "2026-08-24 09:10", sample_frame((1, 2, 3)))
        ticks = db.stock_history_ticks(conn)

    assert ticks["observed_at"].tolist() == ["2026-08-24 09:00", "2026-08-24 09:10"]
    assert ticks["stations"].tolist() == [3, 3]


# ---- 현황 ----

def test_현황은_데이터가_없어도_동작한다(history_dir, capsys):
    assert collector.print_status(*WINDOW, INTERVAL) == 0
    assert "아직 수집한 데이터가 없습니다" in capsys.readouterr().out


def test_현황은_기대_격자와_대조해_결측을_센다(history_dir):
    with db.session() as conn:
        for minute in (0, 10, 20):
            db.save_stock_snapshot(conn, f"2026-08-24 09:{minute:02d}", sample_frame())

    table = collector.coverage(*WINDOW, INTERVAL)
    row = table.iloc[0]
    assert row["날짜"] == "2026-08-24"
    assert row["틱"] == 3
    assert row["기대"] == 49
    assert row["결측"] == 46     # 로그가 아니라 격자와 대조한다(절전은 로그도 안 남긴다)


def test_현황은_틱이_하나도_없는_날도_결측_행으로_낸다(history_dir):
    """틱으로 묶기만 하면 PC가 종일 꺼진 날은 표에서 사라졌다. `/collect`가 11-27 · 11-29를 건너뛰고도
    아무 말이 없었다(2026-12-02 웹 점검). 가장 나쁜 날이 가장 안 보이면 안 된다."""
    with db.session() as conn:
        db.save_stock_snapshot(conn, "2026-08-24 09:00", sample_frame())
        db.save_stock_snapshot(conn, "2026-08-26 09:00", sample_frame())

    table = collector.coverage(*WINDOW, INTERVAL).set_index("날짜")
    assert list(table.index) == ["2026-08-24", "2026-08-25", "2026-08-26"], "빈 날이 빠졌다"
    blank = table.loc["2026-08-25"]
    assert blank["틱"] == 0 and blank["결측"] == blank["기대"] == 49
    assert blank["상태"] == "결측" and blank["구간"] == 0 and blank["덮은 시간"] == "-"


def test_현황은_오늘_창이_아니라_그날_창으로_기대를_센다(history_dir):
    """🔴 오늘 창을 모든 날에 적용하면 **옛 날짜가 통째로 결측**이 된다 (2026-09-14 발견).

    09~17시 시절에 49틱을 다 채운 2026-08-25가 07~23시(97틱) 기준으로 *"48 결측"* 이
    됐고, 그래서 `--status`의 **'온전한 날'이 영영 0일**이었다 — 게이트 C가 기다리는
    것이 바로 그 숫자다(docs/기록/수집완료_계획.md 5장). 창은 앞으로도 바뀌므로
    (오늘 24시간으로 넓혔다) 날짜별 판정을 시험이 고정한다.
    """
    with db.session() as conn:
        for hour in range(9, 17):                     # 09:00~16:50
            for minute in range(0, 60, 10):
                db.save_stock_snapshot(
                    conn, f"2026-08-25 {hour:02d}:{minute:02d}", sample_frame())
        db.save_stock_snapshot(conn, "2026-08-25 17:00", sample_frame())   # 49틱째

    # 오늘 창(07~23시 · 97틱)으로 물어도 그날 창(09~17시 · 49틱)으로 판정해야 한다
    row = collector.coverage(time(7, 0), time(23, 0), 10).set_index("날짜").loc["2026-08-25"]
    assert row["틱"] == 49
    assert row["기대"] == 49
    assert row["결측"] == 0
    assert row["상태"] == "온전"


def _window_at_end_of(day: date):
    """그날 **끝에** 등록돼 있던 수집 창(옛 `window_on()`, 1.26.431에서 제거)."""
    return collector.window_at(datetime.combine(day, time.max))


def test_창_이력은_바뀐_날짜부터_적용된다():
    """경계는 **바꾼 날 그날부터**다 — 하루 어긋나면 그날이 통째로 결측이 된다."""
    assert _window_at_end_of(date(2026, 8, 26)) == (time(9, 0), time(17, 0), 10)
    assert _window_at_end_of(date(2026, 8, 27)) == (time(7, 0), time(22, 0), 10)   # 1.25.1
    assert _window_at_end_of(date(2026, 9, 2)) == (time(7, 0), time(22, 0), 10)
    assert _window_at_end_of(date(2026, 9, 3)) == (time(7, 0), time(23, 0), 10)    # 1.26.106
    assert _window_at_end_of(date(2026, 9, 15)) == (time(0, 0), time(23, 50), 10)  # 1.26.206

    assert len(collector.expected_slots_on(date(2026, 8, 26))) == 49
    assert len(collector.expected_slots_on(date(2026, 9, 3))) == 97
    assert len(collector.expected_slots_on(date(2026, 9, 15))) == 144   # 24시간


def test_경계일_기대는_창을_바꾼_시각으로_나눠_센다():
    """🔴 창은 **그날 안에서** 바뀐다(1.26.277). 하루 내내 한쪽 창으로 세면 경계일이 틀린다.

    09-14는 17:27에 24시간이 들었다 — 그 전은 07~23시, 그 뒤는 00:00~23:50이다.
    옛 창과 새 창이 겹치는 시간대는 어느 쪽으로 세도 같으므로 차이는 23:10~23:50
    다섯 틱뿐이다(97 → 102). 08-27은 14:46에 07~22시가 들어 07~09시는 기대하지 않는다.
    """
    assert collector.window_at(datetime(2026, 9, 14, 17, 26)) == (time(7, 0), time(23, 0), 10)
    assert collector.window_at(datetime(2026, 9, 14, 17, 27)) == (time(0, 0), time(23, 50), 10)
    assert _window_at_end_of(date(2026, 9, 14)) == (time(0, 0), time(23, 50), 10)   # 그날 끝의 창

    assert len(collector.expected_slots_on(date(2026, 9, 14))) == 97 + 5
    assert len(collector.expected_slots_on(date(2026, 8, 27))) == 35 + 44     # 09:00~14:40 · 14:50~22:00
    slots = collector.expected_slots_on(date(2026, 9, 14))
    assert slots[0] == datetime(2026, 9, 14, 7, 0) and slots[-1] == datetime(2026, 9, 14, 23, 50)


def _expected_slots_minutewise(day: date, until: datetime = None) -> list:
    """옛 `expected_slots_on` 구현 사본(2026-12-02 전) — 하루 1,440분을 한 분씩 돌며 그 시각의 창을 묻는다.

    새 구현(창이 바뀐 시각으로 하루를 잘라 구간마다 격자를 센다)이 **같은 결과**를 내는지 대조하는
    기준이다. 느린 대신 정의 그대로라 틀릴 곳이 없다. 지우지 마라: 이 사본이 정의다."""
    slots = []
    t = datetime.combine(day, time(0, 0))
    stop = t + timedelta(days=1)
    if until is not None:
        stop = min(stop, until + timedelta(seconds=1))
    while t < stop:
        start, end, interval = collector.window_at(t)
        anchor = datetime.combine(day, start)
        if start <= t.time() <= end and (t - anchor) % timedelta(minutes=interval) == timedelta(0):
            slots.append(t)
        t += timedelta(minutes=1)
    return slots


def test_기대_슬롯은_옛_분_단위_구현과_130일_내내_같다():
    """`/collect`가 3.2초였다: 날짜마다 1,440분을 한 분씩 돌아 90일이면 12만 9,600번 창을 물었다(2026-12-02 점검).
    새 구현은 창이 바뀐 시각으로 하루를 잘라 구간마다 격자를 센다(956ms → 54ms). **결과는 같아야 한다.**
    창이 바뀐 날(08-27 · 09-03 · 09-14)을 포함한 130일을, `until`을 여러 값으로 바꿔 대조한다."""
    first = date(2026, 8, 20)
    days = [first + timedelta(days=i) for i in range(130)]
    boundary = {date(2026, 8, 27), date(2026, 9, 3), date(2026, 9, 14)}
    assert boundary <= set(days), "경계일이 대조에서 빠졌다"

    for day in days:
        assert collector.expected_slots_on(day) == _expected_slots_minutewise(day), day
    # `until`: 진행 중인 오늘을 세는 경로. 하루의 처음·창 경계 앞뒤·초와 마이크로초가 붙은 값·하루 밖까지.
    for day in sorted(boundary) + [date(2026, 8, 26), date(2026, 9, 15), date(2026, 12, 2)]:
        midnight = datetime.combine(day, time(0, 0))
        untils = [
            midnight - timedelta(days=1), midnight - timedelta(seconds=1), midnight,
            midnight + timedelta(seconds=30), midnight + timedelta(minutes=1),
            datetime.combine(day, time(6, 59, 59)), datetime.combine(day, time(7, 0)),
            datetime.combine(day, time(9, 0)),
            datetime.combine(day, time(14, 45, 59)), datetime.combine(day, time(14, 46)),
            datetime.combine(day, time(14, 46, 0, 500000)), datetime.combine(day, time(14, 47)),
            datetime.combine(day, time(17, 26, 59, 999999)), datetime.combine(day, time(17, 27)),
            datetime.combine(day, time(17, 28)), datetime.combine(day, time(23, 9, 59)),
            datetime.combine(day, time(23, 10)), datetime.combine(day, time(23, 50)),
            datetime.combine(day, time(23, 59, 59, 999999)), midnight + timedelta(days=1),
            midnight + timedelta(days=3),
        ]
        for until in untils:
            assert collector.expected_slots_on(day, until=until) == _expected_slots_minutewise(day, until),                 (day, until)


def test_기대_슬롯은_창_이력이_바뀌어도_옛_구현과_같다(monkeypatch):
    """위 대조는 지금 이력(세 번 바뀜)만 본다. 이력에 새 줄이 붙거나 바뀐 시각에 초가 있어도, 같은 분에 둘이
    겹쳐도, 간격이 10분이 아니어도 같은 결과여야 한다 — 창을 바꿀 때마다 이 함수를 다시 믿을 수 있어야 한다."""
    import random

    rng = random.Random(20261202)
    day = date(2026, 12, 2)
    for _ in range(60):
        marks = sorted({datetime.combine(day, time(rng.randrange(0, 24), rng.randrange(0, 60),
                                                    rng.choice((0, 0, 30)), rng.choice((0, 0, 1))))
                        for _ in range(rng.randrange(0, 5))})
        marks += [datetime.combine(day - timedelta(days=2), time(12, 0))]      # 하루 앞선 변경
        history = tuple(
            (since, time(h := rng.randrange(0, 12), rng.choice((0, 0, 15))),
             time(rng.randrange(max(h, 12), 24), rng.choice((0, 50))), rng.choice((5, 10, 10, 15, 60)))
            for since in sorted(marks))
        monkeypatch.setattr(collector, "WINDOW_HISTORY", history)
        for until in (None, datetime.combine(day, time(rng.randrange(0, 24), rng.randrange(0, 60), 30))):
            assert collector.expected_slots_on(day, until=until) == _expected_slots_minutewise(day, until),                 (history, until)
    # 시작이 분 사이에 있으면(초가 붙은 창) 옛 구현은 슬롯이 하나도 안 잡힌다 — 그대로여야 한다.
    monkeypatch.setattr(collector, "WINDOW_HISTORY",
                        ((datetime(2026, 12, 1, 0, 0), time(7, 0, 30), time(22, 0), 10),))
    assert collector.expected_slots_on(day) == _expected_slots_minutewise(day) == []


def test_경계일에_창_밖_틱이_빈자리를_메우지_않는다(history_dir):
    """🔴 실제로 났다 — 09-14가 100틱 · 기대 97로 `온전`이라 표시됐다(2026-09-22 확인).

    `max(기대 − 실제, 0)`은 23:10~23:50에 받은 틱이 창 안의 빈자리를 덮었다.
    슬롯으로 세면 07:00과 빈 한 칸이 그대로 결측이다.
    """
    with db.session() as conn:
        t = datetime(2026, 9, 14, 7, 10)
        while t <= datetime(2026, 9, 14, 23, 50):
            if t != datetime(2026, 9, 14, 12, 0):                       # 창 안의 빈 한 칸
                db.save_stock_snapshot(conn, f"{t:%Y-%m-%d %H:%M}", sample_frame())
            t += timedelta(minutes=10)

    row = collector.coverage(time(0, 0), time(23, 50), 10).set_index("날짜").loc["2026-09-14"]
    assert row["틱"] == 100
    assert row["기대"] == 102
    assert row["결측"] == 2           # 07:00 · 12:00
    assert row["상태"] == "결측"


def test_창_밖에서_받은_틱은_결측을_갚지_않는다(history_dir):
    """경계일이 아니어도 같다 — 손으로 창 밖에서 돌린 틱이 창 안 빈자리를 가리면 안 된다."""
    with db.session() as conn:
        for hour in range(9, 17):                                       # 09:00~16:50, 17:00이 빠짐
            for minute in range(0, 60, 10):
                db.save_stock_snapshot(conn, f"2026-08-24 {hour:02d}:{minute:02d}", sample_frame())
        for extra in ("17:10", "17:20"):                                # 창 밖 두 틱
            db.save_stock_snapshot(conn, f"2026-08-24 {extra}", sample_frame())

    row = collector.coverage(*WINDOW, INTERVAL).set_index("날짜").loc["2026-08-24"]
    assert row["틱"] == 50            # 기대 49보다 많지만
    assert row["결측"] == 1           # 17:00은 여전히 비었다
    assert row["상태"] == "결측"


def test_진행_중인_오늘은_지금까지의_슬롯만_기대한다(history_dir, monkeypatch):
    """하루치(144)를 기대로 두면 아직 안 온 틱이 결측이 되어 합계가 시각마다 흐른다.

    2026-09-22에 *"결손 639틱 가운데 47틱이 진행 중인 오늘분"* 이라 인용마다 기준
    시각을 달아야 했다. 지금까지의 슬롯만 세면 오늘의 결측은 **이미 놓친 것**뿐이다.
    """
    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 9, 22, 12, 5)

    monkeypatch.setattr(collector, "datetime", _Now)
    with db.session() as conn:
        t = datetime(2026, 9, 22, 0, 0)
        while t <= datetime(2026, 9, 22, 12, 0):
            db.save_stock_snapshot(conn, f"{t:%Y-%m-%d %H:%M}", sample_frame())
            t += timedelta(minutes=10)

    row = collector.coverage(time(0, 0), time(23, 50), 10).set_index("날짜").loc["2026-09-22"]
    assert row["기대"] == 73          # 00:00~12:00
    assert row["결측"] == 0
    assert row["상태"] == "수집 중"


# ---------------------------------------------------------------- 창 기준 해석

def test_status_uses_the_registered_window_not_the_default(monkeypatch):
    """등록된 창이 07~22시인데 기본값(09~17시)으로 결측을 세면 **표가 통째로 틀린다.**

    실제로 그랬다 — 창을 넓혀 등록해 둔 뒤에도 `--status`가 "하루 49틱 기대"라고
    보고했다(1.26.55). `scripts/collector.ps1`은 등록된 인자를 되읽어 옳게
    보고하는데 파이썬 경로에만 그 보정이 없었다. **두 경로가 다른 답을 내면
    어느 쪽을 믿어야 할지 알 수 없다.**
    """
    monkeypatch.setattr(collector, "registered_args",
                        lambda: {"window": "07:00-22:00", "interval": 10})
    args = collector.build_parser().parse_args(["--status"])
    window, interval, source = collector.resolve_window(args, ["--status"])
    assert window == "07:00-22:00"
    assert interval == 10
    assert "등록된 작업" in source

    start, end = collector.parse_window(window)
    assert collector.expected_ticks(start, end, interval) == 91


def test_explicit_arguments_beat_the_registered_task(monkeypatch):
    """손으로 준 값이 이겨야 한다 — 옛 창으로 대조해 보는 용도가 있다."""
    monkeypatch.setattr(collector, "registered_args",
                        lambda: {"window": "07:00-22:00", "interval": 10})
    argv = ["--status", "--window", "09:00-17:00", "--interval", "10"]
    args = collector.build_parser().parse_args(argv)
    window, interval, source = collector.resolve_window(args, argv)
    assert window == "09:00-17:00"
    assert source == "직접 지정"


def test_등호로_준_값도_직접_지정으로_친다(monkeypatch):
    """`--window=09:00-17:00`은 `--window 09:00-17:00`과 **같은 뜻**이다.

    🔴 1.26.143까지 `resolve_window()`가 `set(argv)`에 `"--window"`가 있는지만
    봤다. 등호 형은 한 토큰(`--window=09:00-17:00`)이라 감지되지 않았고,
    **등록된 작업의 창이 사용자가 준 값을 덮었다** — 09~17시로 세 달라고 했는데
    07~22시 기준의 표가 나왔다. argparse는 두 형식을 똑같이 받으므로 사람은
    무엇이 틀렸는지 알 방법이 없다.

    짝인 `scripts/collector.ps1`의 `Get-RegisteredArgs`는
    `$PSBoundParameters.ContainsKey('Window')`를 써서 형식과 무관하게 맞는다.
    바로 위 시험의 docstring이 *"두 경로가 다른 답을 내면 어느 쪽을 믿어야 할지
    알 수 없다"* 고 적어 뒀는데, 여기서 실제로 갈리고 있었다.
    """
    monkeypatch.setattr(collector, "registered_args",
                        lambda: {"window": "07:00-22:00", "interval": 10})

    for argv in (["--status", "--window=09:00-17:00", "--interval=10"],
                 ["--status", "--window", "09:00-17:00", "--interval=10"],
                 ["--status", "--window=09:00-17:00", "--interval", "10"]):
        args = collector.build_parser().parse_args(argv)
        window, interval, source = collector.resolve_window(args, argv)
        assert window == "09:00-17:00", f"{argv} 에서 사용자 값이 무시됐다"
        assert interval == 10
        assert source == "직접 지정", f"{argv} 에서 등록된 작업이 사용자 값을 덮었다"


def test_한쪽만_주면_나머지는_등록된_값을_쓴다(monkeypatch):
    """창만 주고 간격을 안 줬으면 간격은 등록된 것을 쓴다 — 등호 형도 같다."""
    monkeypatch.setattr(collector, "registered_args",
                        lambda: {"window": "07:00-22:00", "interval": 30})
    argv = ["--status", "--window=09:00-17:00"]
    args = collector.build_parser().parse_args(argv)
    window, interval, source = collector.resolve_window(args, argv)
    assert window == "09:00-17:00"     # 사용자가 준 것
    assert interval == 30              # 등록된 것
    assert "등록된 작업" in source


def test_missing_task_says_it_fell_back_to_defaults(monkeypatch):
    """기본값으로 떨어졌으면 **그 사실을 말해야 한다** — 조용히 틀린 기준으로 세면 안 된다."""
    monkeypatch.setattr(collector, "registered_args", lambda: None)
    args = collector.build_parser().parse_args(["--status"])
    window, interval, source = collector.resolve_window(args, ["--status"])
    assert window == collector.DEFAULT_WINDOW
    assert "기본값" in source


def test_registered_args_survives_a_missing_scheduler(monkeypatch):
    """스케줄러가 없는 환경(다른 OS·CI)에서 죽으면 --status 자체가 막힌다."""
    def boom(*a, **k):
        raise OSError("schtasks 없음")

    monkeypatch.setattr("subprocess.run", boom)
    assert collector.registered_args() is None


def _task_xml(window="07:00-22:00", interval=10) -> str:
    """작업 스케줄러가 `/xml ONE`으로 뱉는 것과 같은 꼴."""
    return (
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        "<Actions><Exec><Command>python.exe</Command><Arguments>"
        f'"tools/collect_stock.py" --window {window} --interval {interval}'
        "</Arguments></Exec></Actions></Task>")


class _Done:
    def __init__(self, stdout, returncode=0):
        self.stdout, self.returncode = stdout, returncode


def test_등록된_창을_읽을_때_utf16으로_잘못_디코드하지_않는다(monkeypatch):
    """🔴 **"예외가 안 났다"는 "맞게 읽었다"가 아니다.**

    `bytes.decode("utf-16")`은 길이가 **짝수이기만 하면** ASCII 바이트에도 예외를
    내지 않고 깨진 글자를 돌려준다. 예전 루프는 utf-16을 먼저 시도해 놓고 그
    결과로 `break`했기 때문에, **출력 길이의 홀짝에 따라 되기도 하고 안 되기도
    했다** — 도로 수집 작업은 홀수라 utf-8로 넘어가 읽혔고, 재고 작업은 짝수라
    깨진 채 통과해 `None`이 됐다(1.26.120).

    그러면 `--status`가 낡은 기본값(09~17시·49틱)으로 결측을 세고, 실측에서
    **"온전한 날 5일"이 실제로는 0일**이었다. 그 숫자를 `z`·`γ` 재조정이 기다린다.
    """
    payload = _task_xml().encode("utf-8")
    if len(payload) % 2:                      # 짝수로 맞춰 utf-16이 통과하게 만든다
        payload += b" "
    assert len(payload) % 2 == 0
    # 전제 확인 — 이 바이트는 utf-16으로도 '예외 없이' 읽힌다.
    payload.decode("utf-16")

    monkeypatch.setattr("subprocess.run", lambda *a, **k: _Done(payload))
    assert collector.registered_args() == {"window": "07:00-22:00", "interval": 10,
                                          "include_holidays": False}


def test_schtasks가_PATH에_없어도_등록된_창을_읽는다(monkeypatch):
    """`schtasks`는 System32에 있는데 **PATH에 그 자리가 없는 환경**이 있다.

    이름만으로 부르면 `FileNotFoundError`가 나고, 그것을 삼키면 낡은 기본값으로
    조용히 물러난다 — 이 함수가 막으려던 바로 그 일이다. 전체 경로를 먼저 쓴다.
    """
    payload = _task_xml().encode("utf-8")
    tried = []

    def fake_run(cmd, *a, **k):
        tried.append(cmd[0])
        if cmd[0] == "schtasks":              # PATH에 없는 환경을 흉내낸다
            raise FileNotFoundError("schtasks")
        return _Done(payload)

    monkeypatch.setattr("subprocess.run", fake_run)
    assert collector.registered_args() == {"window": "07:00-22:00", "interval": 10,
                                          "include_holidays": False}
    assert tried and tried[0].endswith("schtasks.exe"), "전체 경로를 먼저 시도해야 한다"


def test_XML이_아닌_응답은_받아들이지_않는다(monkeypatch):
    """깨진 글자를 그럴듯하게 읽어 놓고 창을 못 찾으면 **조용히 기본값**이 된다.
    읽은 것이 실제로 그 XML인지 확인하고 받아들인다."""
    monkeypatch.setattr("subprocess.run",
                        lambda *a, **k: _Done("오류: 작업이 없습니다".encode("cp949")))
    assert collector.registered_args() is None


# ------------------------------------------------- 결측을 무엇으로 읽게 하는가

def test_가동_구간은_간격보다_벌어진_곳에서_끊긴다():
    """연속 틱은 한 구간, 벌어지면 다른 구간 — 그 사이가 PC가 꺼져 있던 때다."""
    stamps = [datetime(2026, 9, 4, 7, m) for m in (10, 20, 30)]
    stamps += [datetime(2026, 9, 4, 13, m) for m in (10, 20)]

    blocks = collector.uptime_blocks(stamps, INTERVAL)

    assert len(blocks) == 2
    assert blocks[0] == (datetime(2026, 9, 4, 7, 10), datetime(2026, 9, 4, 7, 30))
    assert blocks[1] == (datetime(2026, 9, 4, 13, 10), datetime(2026, 9, 4, 13, 20))


def test_현황표는_결측을_가동_구간과_함께_보여_준다(history_dir):
    """**결측 61틱**만으로는 수집기가 고장난 것인지 PC가 꺼져 있던 것인지
    구분할 수 없다. 실제로 그렇게 잘못 읽었다 — 하루가 세 구간으로 쪼개진
    것을 보고서야 그것이 가동 시간의 그림자임을 알 수 있다.
    """
    with db.session() as conn:
        for hour, minutes in ((9, (0, 10, 20)), (14, (0, 10))):
            for minute in minutes:
                db.save_stock_snapshot(conn, f"2026-08-24 {hour:02d}:{minute:02d}",
                                       sample_frame())

    row = collector.coverage(*WINDOW, INTERVAL).iloc[0]

    assert row["틱"] == 5
    assert row["구간"] == 2                    # 09시대와 14시대 사이가 비었다
    assert row["덮은 시간"] == "09:00~14:10"


def test_현황은_한_환경만_보고_온전함을_단언하지_않는다(history_dir, capsys):
    """수집기는 **두 환경**에서 돈다(두_PC_작업.md 0장). 한쪽 DB의 '결측'은
    다른 환경이 그 틱을 가지고 있을 수 있어 **아직 판정이 아니다.**

    이 구분이 문서에만 있었고 도구는 "실험에 쓸 수 있는 날입니다"라고 단언해서,
    한쪽 숫자만 보고 "수집이 고장났다"고 읽었다(1.26.120에서 실제로 그랬다).
    """
    with db.session() as conn:
        db.save_stock_snapshot(conn, "2026-08-24 09:00", sample_frame())

    collector.print_status(*WINDOW, INTERVAL)
    out = capsys.readouterr().out

    assert "실험에 쓸 수 있는 날입니다" not in out
    assert "merge_stock.py" in out              # 무엇을 해야 판정되는지 말한다
    assert "두_PC_작업.md" in out


# ------------------------------------------------- 결측의 원인 · 평일과 휴일

def test_실패_로그는_날짜별로_세고_성공은_안_센다(history_dir):
    """`coverage()`는 **왜** 비었는지 모른다 — 로그가 그 반대쪽을 메운다."""
    collector.write_log("2026-08-24 09:00", "성공", 1374)
    collector.write_log("2026-08-24 09:10", "실패", 0, "ConnectionError")
    collector.write_log("2026-08-24 09:20", "실패", 0, "ConnectionError")
    collector.write_log("2026-08-25 09:00", "실패", 0, "ConnectionError")

    assert collector.failure_ticks() == {"2026-08-24": 2, "2026-08-25": 1}


def test_로그가_없으면_실패_집계는_비어_있다(history_dir):
    """로그가 없다고 크래시하면 현황 전체를 못 본다 — 새 환경의 첫 실행이다."""
    assert collector.failure_ticks() == {}


def test_현황표는_평일과_휴일을_갈라_센다(history_dir):
    """논문은 모든 단계에서 평일·휴일을 나눈다. 예전 표는 섞어 놓아
    **휴일이 몇 날 모였는지 이 표로는 셀 수 없었다.**

    어린이날(화요일)이 핵심이다 — 요일로 가르면 '평일'이 된다.
    """
    with db.session() as conn:
        for stamp in (WEEKDAY, SATURDAY, PUBLIC_HOLIDAY):
            db.save_stock_snapshot(conn, f"{stamp:%Y-%m-%d} 09:00", sample_frame())

    table = collector.coverage(*WINDOW, INTERVAL).set_index("날짜")

    assert table.loc["2026-05-05", "요일"] == "휴일"   # 화요일이지만 어린이날
    assert table.loc["2026-08-22", "요일"] == "휴일"   # 토요일
    assert table.loc["2026-08-24", "요일"] == "평일"


def test_현황은_휴일_일수를_따로_말한다(history_dir, capsys):
    """게이트 C가 세는 것은 **휴일 일수**인데 화면은 '누적 N일'만 말했다.
    실제로 휴일이 몇 날인지 알려고 임시 SQL을 짜야 했다(2026-09-13).
    """
    with db.session() as conn:
        for stamp in (WEEKDAY, SATURDAY):
            db.save_stock_snapshot(conn, f"{stamp:%Y-%m-%d} 09:00", sample_frame())

    collector.print_status(*WINDOW, INTERVAL)

    assert "평일 1 · 휴일 1" in capsys.readouterr().out


def _split_day(day: str) -> None:
    """하루를 두 가동 구간으로 갈라 저장한다(09시대 · 14시대)."""
    with db.session() as conn:
        for hour, minute in ((9, 0), (9, 10), (14, 0), (14, 10)):
            db.save_stock_snapshot(conn, f"{day} {hour:02d}:{minute:02d}",
                                   sample_frame())


def test_구간이_갈라져도_실패가_있으면_PC_탓으로_단정하지_않는다(history_dir, capsys):
    """🔴 2026-09-12 회귀. 그날 PC는 켜져 있었고 수집기도 10분마다 돌았는데
    망이 여섯 시간 끊겨 20틱이 비었다(원인은 와이파이였다 — 1.26.183에서
    사용자가 확인해 줬다). 그런데 화면은 *"그 사이 PC가
    꺼져 있었다는 뜻입니다. 수집기 고장이 아닙니다"* 라고 **틀린 안심**을 줬다.

    원인은 1.26.121이 사람이 한 번 손으로 한 대조(09-04의 '결측 61틱 중
    60틱은 호출조차 안 됐다')의 **결론만** 고정 문구로 박은 것이다.
    한 번 맞았던 답을 상수로 박으면 다음번에 거짓말이 된다.
    """
    _split_day("2026-08-24")
    for minute in (20, 30, 40):
        collector.write_log(f"2026-08-24 09:{minute}", "실패", 0, "ConnectionError")

    collector.print_status(*WINDOW, INTERVAL)
    out = capsys.readouterr().out

    assert "PC가 꺼져" not in out
    assert "연결이 끊긴 구간이 섞여" in out
    assert "수집 실패: 1일 · 3틱" in out


def test_실패가_없는_날의_공백은_스크립트가_안_돈_것이다(history_dir, capsys):
    """위 테스트가 공허해지지 않게 반대쪽을 함께 고정한다 — 로그에 실패가
    없으면 스크립트가 아예 실행되지 않은 것이다(전원·절전·로그오프·스케줄러
    거부). 어느 쪽인지는 이 출력만으로 가릴 수 없다.
    """
    _split_day("2026-08-24")

    collector.print_status(*WINDOW, INTERVAL)
    out = capsys.readouterr().out

    assert "아예 실행되지" in out
    assert "수집 실패:" not in out
