"""다음 회차 예상(`webapp/upcoming_view.py`, 1.26.319) 테스트.

임시 DB(conftest의 `PBR_DB_PATH`)에 재고 한 틱 · 계획 한 개 · 순수요 하루를 넣고, 식이 ML 14번 베이스라인 ③과
같은 답을 내는지, 옛 재고와 없는 계획에서 목록을 내지 않고 물러나는지 본다.
"""
import re
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import db
from webapp import upcoming_view as uv

LAST = "2026-09-29 13:00"          # 화요일(평일) — 1시간 뒤 14:00은 10~15시 회차


def _seed(conn, *, last=LAST, day_type="weekday"):
    conn.execute("INSERT INTO runs (run_label, period, duration, created_at, day_type, kind) "
                 "VALUES ('p1', '26년 03월', '_10_15', '2026-09-29 10:00:00', ?, 'plan')", (day_type,))
    for sid, target in (("A", 10.0), ("B", 2.0), ("C", 5.0)):
        conn.execute("INSERT INTO rebalance_plan (run_label, duration, station_id, target_qty) "
                     "VALUES ('p1', '_10_15', ?, ?)", (sid, target))
    cols = [f"net_{h:02d}" for h in range(24)]
    for sid, net13 in (("A", 3.0), ("B", -1.0), ("C", 0.0)):
        values = [net13 if h == 13 else 0.0 for h in range(24)]
        conn.execute(f"INSERT INTO net_demand (period, date, station_id, {', '.join(cols)}) "
                     f"VALUES ('26년 03월', '2026-03-03', ?, {', '.join('?' * 24)})", (sid, *values))
    for sid, stock in (("A", 3), ("B", 12), ("C", 5)):
        conn.execute("INSERT INTO stock_history (observed_at, station_id, stock) VALUES (?, ?, ?)", (last, sid, stock))
        conn.execute("INSERT INTO stock_station_master (observed_on, station_id, station_name) "
                     "VALUES ('2026-09-29', ?, ?)", (sid, f"대여소{sid}"))
    conn.commit()


@pytest.mark.parametrize("hour, name", [(4, "_00_05"), (5, "_05_10"), (14, "_10_15"), (19, "_15_20"), (23, "_20_24")])
def test_시각을_회차로_가른다(hour, name):
    assert uv.duration_of(hour) == name


def test_평균_흐름을_10분_칸으로_나눠_더한다():
    mu = pd.DataFrame([[0.0] * 13 + [6.0] + [0.0] * 10], index=["A"], columns=range(24))
    # 13:30부터 1시간 = 13시의 남은 세 칸(3) + 14시 세 칸(0)
    assert uv.expected_outflow(mu, pd.Timestamp("2026-09-29 13:30"), 1)["A"] == pytest.approx(3.0)


def test_수거와_배송을_식대로_고른다():
    with db.session() as conn:
        _seed(conn)
    ctx = uv.context(1, now=datetime(2026, 9, 29, 13, 5))
    assert ctx["error"] is None and ctx["stale"] is None
    assert (ctx["duration"], ctx["day_type"], ctx["plan_label"]) == ("_10_15", "평일", "p1")
    # A: 3 − 3 = 0 → 격차 +10 배송 · B: 12 + 1 = 13 → 격차 −11 수거 · C: 격차 0 → 대상 아님
    assert [r["station_id"] for r in ctx["drop"]] == ["A"] and ctx["drop"][0]["gap"] == pytest.approx(10.0)
    assert [r["station_id"] for r in ctx["pick"]] == ["B"] and ctx["pick"][0]["gap"] == pytest.approx(-11.0)
    assert ctx["drop"][0]["name"] == "대여소A"


def test_옛_재고로는_예상하지_않는다():
    with db.session() as conn:
        _seed(conn)
    ctx = uv.context(1, now=datetime(2026, 9, 29, 15, 0))
    assert ctx["stale"] == 120 and ctx["pick"] == [] and ctx["drop"] == []


def test_맞는_계획이_없으면_목록을_내지_않는다():
    with db.session() as conn:
        _seed(conn, day_type="holiday")       # 평일 10~15시 계획이 없다
    ctx = uv.context(1, now=datetime(2026, 9, 29, 13, 5))
    assert "계획이 아직 없어" in ctx["error"] and ctx["drop"] == []
    assert ctx["plan_missing"] is True


def test_밤_회차_계획이_없으면_옛_20_05시_계획의_목표로_물러서고_그렇다고_밝힌다(monkeypatch):
    """2026-12-03 점검: 평일 20~24시 · 00~05시 계획이 없어 밤 내내 이 화면이 비었다. 같은 밤을 덮는 옛
    20~05시 계획(1.26.410 전)은 있었다. 새벽(00~05시)의 옛 회차는 **전날**의 요일 구분으로 세웠다."""
    from fastapi.testclient import TestClient
    from project_config import DURATION_LABELS
    from webapp import app as app_module

    last = "2026-09-29 22:30"                     # 화요일 · 1시간 뒤 23:30은 평일 20~24시
    with db.session() as conn:
        _seed(conn, last=last)                    # 평일 10~15시 계획만 있다
        conn.execute("INSERT INTO runs (run_label, period, duration, created_at, day_type, kind) "
                     "VALUES ('night', '26년 03월', '_20_05', '2026-09-28 20:00:00', 'weekday', 'plan')")
        for sid, target in (("A", 10.0), ("B", 2.0), ("C", 5.0)):
            conn.execute("INSERT INTO rebalance_plan (run_label, duration, station_id, target_qty) "
                         "VALUES ('night', '_20_05', ?, ?)", (sid, target))
        conn.commit()
    now = datetime(2026, 9, 29, 22, 35)
    ctx = uv.context(1, now=now)
    assert ctx["duration"] == "_20_24" and ctx["error"] is None, ctx["error"]
    assert ctx["fallback"] == DURATION_LABELS["_20_05"] and ctx["plan_label"] == "night"
    assert [r["station_id"] for r in ctx["drop"]] == ["A"]

    original = uv.context
    monkeypatch.setattr(app_module.upcoming_view, "context", lambda h: original(h, now=now))
    html = TestClient(app_module.app).get("/upcoming?hours=1").text
    assert f"{DURATION_LABELS['_20_05']} 회차 계획의 목표 재고로 봤습니다" in html, "물러선 사실을 화면이 말하지 않는다"

    # 낮 회차는 물러서지 않는다(옛 회차가 덮지 않는 시간이다).
    assert uv.NIGHT_FALLBACK.get("_10_15") is None


def test_빈_DB와_엉뚱한_지평에서도_화면이_뜬다():
    from fastapi.testclient import TestClient
    from webapp.app import app

    response = TestClient(app).get("/upcoming?hours=7")
    assert response.status_code == 200
    assert "수집한 재고가 없습니다" in response.text
    assert re.search(r'<a href="/upcoming\?hours=1" aria-current="true">1시간 뒤</a>', response.text), (
        "열지 않은 지평은 1시간으로 물러난다")


def _화면(monkeypatch, hours: int = 1) -> str:
    """고정한 시각(13:05)의 `/upcoming` 화면, 서버 시계에 기대지 않는다."""
    from fastapi.testclient import TestClient
    from webapp import app as app_module

    original = uv.context
    monkeypatch.setattr(app_module.upcoming_view, "context",
                        lambda h: original(h, now=datetime(2026, 9, 29, 13, 5)))
    return TestClient(app_module.app).get(f"/upcoming?hours={hours}").text


def test_계획이_없다는_안내는_회차_이름으로_말하고_계획_실행으로_보낸다(monkeypatch):
    """'평일 _00_05 회차의 계획이 아직 없어…'처럼 회차 **코드**가 비치고 다음에 할 일이 없었다."""
    from project_config import DURATION_LABELS

    with db.session() as conn:
        _seed(conn, day_type="holiday")       # 평일 10~15시 계획이 없다
    ctx = uv.context(1, now=datetime(2026, 9, 29, 13, 5))
    name = DURATION_LABELS["_10_15"]
    assert ctx["error"] == f"평일 {name} 회차의 계획이 아직 없어 목표 재고를 모릅니다.", ctx["error"]
    assert "_10_15" not in ctx["error"], "회차 코드가 문구에 비친다"

    html = _화면(monkeypatch)
    alert = re.search(r'<div class="alert"><span>(.*?)</span></div>', html, re.S).group(1)
    assert name in alert and "_10_15" not in alert
    assert '<a href="/run">계획 실행</a>' in alert, "다음 행동(계획 실행)으로 가는 길이 없다"


def test_계획이_있으면_안내_링크는_붙지_않고_타일도_회차_이름이다(monkeypatch):
    from project_config import DURATION_LABELS

    with db.session() as conn:
        _seed(conn)
    html = _화면(monkeypatch)
    assert "계획이 아직 없어" not in html and "먼저 계획을 세우세요" not in html
    tile = re.search(r"평일 (.*?) 회차 · 재고", html).group(1)
    assert tile == DURATION_LABELS["_10_15"], f"타일 덧말에 회차 코드가 비친다: {tile}"


def test_시점_고르기는_붙은_단추다(monkeypatch):
    """글자 링크 둘이 `/orders`·`/maps`의 회차 고르기(`.seg`)와 다른 규격이었다."""
    html = _화면(monkeypatch, hours=3)
    group = re.search(r'<div class="seg" role="group" aria-labelledby="upcoming-hours-name">(.*?)</div>', html, re.S)
    assert group, "붙은 단추(.seg)가 없다"
    links = re.findall(r'<a href="(/upcoming\?hours=\d)"( aria-current="true")?>(\d)시간 뒤</a>', group.group(1))
    assert [(h, bool(cur)) for h, cur, _ in links] == [("/upcoming?hours=1", False), ("/upcoming?hours=3", True)]
    assert 'id="upcoming-hours-name">시점</span>' in html
