"""작업지시서와 실시간 재고 대조 테스트.

지키는 것은 두 가지다.

1. **지시서와 대조 화면이 같은 수량을 말한다** — 대조가 계획 요구량(`rebal_qty`)이
   아니라 실제 지시량(`vrp_plan.qty`)을 봐야 한다.
2. **집행 가능 판정이 계획과 같은 기준을 쓴다** — 내려놓을 수 있는 상한이
   `parking_lot × TARGET_QTY_UPPER_RATIO`로, 목표 재고를 자를 때와 같은 값이다.
"""
import sys
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tashu
from project_config import TARGET_QTY_UPPER_RATIO
from webapp import orders
from webapp.app import app


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


VRP = pd.DataFrame([
    # seq, cluster, vehicle, from, to, action, qty, 거리·시간
    (0, 0, "V01", "ST0001", "ST0010", "pick", 6, 3.0, 100.0),
    (1, 0, "V01", "ST0010", "ST0020", "drop", 6, 2.0, 300.0),
    (2, 0, "V01", "ST0020", "ST0001", "return", 0, 4.0, 500.0),
    (0, 1, "V02", "ST0001", "ST0030", "pick", 4, 5.0, 200.0),
    (1, 1, "V02", "ST0030", "ST0001", "return", 0, 5.0, 400.0),
], columns=["seq", "cluster", "vehicle_id", "from_id", "to_id", "action", "qty",
            "distance_km", "cum_sec"])

CANDIDATES = pd.DataFrame([
    ("ST0010", "가나 대여소", 10, 20, -6, 0),
    ("ST0020", "다라 대여소", 10, 1, 6, 0),
    ("ST0030", "마바 대여소", 8, 15, -4, 1),
], columns=["station_id", "station_name", "parking_lot", "stock", "rebal_qty", "cluster"])


@pytest.fixture
def planned(monkeypatch):
    """store.load를 가짜 산출물로 바꾼다 — DB·CSV 없이 조립만 검사한다."""
    def fake_load(table, run_label=None, duration=None):
        if table == "vrp_plan":
            return VRP.copy(), "db"
        if table == "pick_drop":
            return CANDIDATES.copy(), "db"
        return pd.DataFrame(), "none"

    monkeypatch.setattr(orders.store, "load", fake_load)


def test_차량_배정이_빈_회차도_군집별로_지시서를_낸다(monkeypatch):
    """`vrp_plan`에는 늘 `vehicle_id` 칸이 있다(SELECT *). 배정이 실패한 회차(`vrp.py`가
    경고만 하고 비운 채 저장)나 배정 전의 옛 실행은 값이 **전부 NULL**인데, 칸이 있다는 것만
    보고 그 칸으로 묶어 groupby가 NaN 묶음을 버렸다 — 지시서 0장에 화면은 "경로가 없습니다"
    (1.26.408). 위 시험들은 값이 다 찬 표만 써서 이 길을 못 봤다."""
    def fake_load(table, run_label=None, duration=None):
        if table == "vrp_plan":
            return VRP.assign(vehicle_id=None), "db"
        if table == "pick_drop":
            return CANDIDATES.copy(), "db"
        return pd.DataFrame(), "none"

    monkeypatch.setattr(orders.store, "load", fake_load)
    sheets = orders.build("R", "_05_10")

    assert [s["cluster"] for s in sheets] == [0, 1], "배정이 비었다고 지시서를 버렸다"
    assert all(s["vehicle_id"] == "" for s in sheets), "없는 차량 번호를 지어내면 안 된다"
    assert sum(len(s["stops"]) for s in sheets) == len(VRP)


def test_order_sheet_follows_the_visit_order(planned):
    """지시서는 방문 순서대로 나오고, 차에 남는 대수를 이어서 센다."""
    sheets = orders.build("R", "_05_10")

    assert [s["vehicle_id"] for s in sheets] == ["V01", "V02"]
    first = sheets[0]
    assert [stop["action_label"] for stop in first["stops"]] == ["수거", "배송", "차고지 복귀"]
    assert [stop["load_after"] for stop in first["stops"]] == [6, 0, 0]
    assert first["stations"] == 2, "차고지 복귀는 들른 곳으로 세지 않는다"
    assert first["bikes"] == 6, "지시량은 한 번만 센다(pick+drop이면 2배가 된다)"
    # V02는 4대를 싣고 내린 곳 없이 돌아온다. 지시서의 `bikes`는 **실을 대수**라 4다 —
    # 집행량(min(실은 것, 내린 것) = 0)은 step2·step4와 현장 앱의 `moved_plan`이 센다.
    assert sheets[1]["bikes"] == 4
    assert first["minutes"] == pytest.approx(500 / 60, abs=0.1), "복귀까지가 소요시간이다"
    assert first["returns"] is True


def test_order_sheet_marks_plans_without_a_return(planned, monkeypatch):
    """복귀가 없는 구버전 산출물은 그렇다고 알려 준다(1.19.1 이전)."""
    old = VRP[VRP["action"] != "return"]

    def fake_load(table, run_label=None, duration=None):
        if table == "vrp_plan":
            return old.copy(), "db"
        if table == "pick_drop":
            return CANDIDATES.copy(), "db"
        return pd.DataFrame(), "none"

    monkeypatch.setattr(orders.store, "load", fake_load)
    assert all(not sheet["returns"] for sheet in orders.build("R", "_05_10"))


def test_comparison_uses_the_instructed_quantity_not_the_requested_one(planned):
    """대조는 계획 요구량이 아니라 **지시서에 적힌 수량**을 본다.

    ILP가 수급을 맞추느라 요구량보다 적게 배정할 수 있다. 둘이 다르면
    대조 화면과 기사가 든 종이가 어긋난다.
    """
    work = orders.planned_work("R", "_05_10")

    row = work[work["station_id"] == "ST0010"].iloc[0]
    assert row["need"] == 6 and row["action"] == "pick"
    assert row["parking_lot"] == 10, "거치대 수는 후보 목록에서 붙여 온다"
    assert "return" not in set(work["action"]), "복귀는 작업이 아니다"


def _live(**stock):
    return pd.DataFrame({"station_id": list(stock), "stock": list(stock.values())})


def test_pick_is_limited_by_what_is_actually_there(planned):
    """수거는 지금 있는 만큼만 된다. 0대면 불가, 모자라면 부족."""
    work = orders.planned_work("R", "_05_10")

    empty = orders.compare_stock(work, _live(ST0010=0, ST0020=1, ST0030=15))
    row = empty[empty.station_id == "ST0010"].iloc[0]
    assert row["status"] == "불가" and row["possible"] == 0

    short = orders.compare_stock(work, _live(ST0010=2, ST0020=1, ST0030=15))
    row = short[short.station_id == "ST0010"].iloc[0]
    assert row["status"] == "부족" and row["possible"] == 2
    assert row["delta"] == 2 - 20, "계획 때 재고와의 차이를 보여준다"


def test_drop_is_limited_by_the_same_ceiling_the_plan_used(planned):
    """배송 상한은 거치대 × TARGET_QTY_UPPER_RATIO — 목표 재고를 자른 기준과 같다.

    계획과 집행이 다른 기준을 쓰면 현장에서 어긋난다.
    """
    work = orders.planned_work("R", "_05_10")
    ceiling = int(10 * TARGET_QTY_UPPER_RATIO)      # ST0020은 거치대 10대

    over = orders.compare_stock(work, _live(ST0010=20, ST0020=ceiling, ST0030=15))
    row = over[over.station_id == "ST0020"].iloc[0]
    assert row["status"] == "불가", "상한에 닿으면 더 내려놓을 수 없다"

    tight = orders.compare_stock(work, _live(ST0010=20, ST0020=ceiling - 2, ST0030=15))
    row = tight[tight.station_id == "ST0020"].iloc[0]
    assert row["status"] == "넘침" and row["possible"] == 2

    fine = orders.compare_stock(work, _live(ST0010=20, ST0020=1, ST0030=15))
    assert (fine["status"] == "가능").all()


def test_station_missing_from_the_api_is_flagged_not_guessed(planned):
    """API에 없는 대여소는 '확인 불가'다 — 재고를 0으로 넘겨짚지 않는다."""
    work = orders.planned_work("R", "_05_10")
    compared = orders.compare_stock(work, _live(ST0010=20, ST0020=1))

    row = compared[compared.station_id == "ST0030"].iloc[0]
    assert row["status"] == "확인 불가"
    assert pd.isna(row["live_stock"]) and pd.isna(row["possible"])
    assert orders.summarize(compared)["unknown"] == 1


def test_orders_page_renders(client):
    assert client.get("/orders").status_code == 200


def test_목록에_없는_라벨로_열어도_링크에_None이_박히지_않는다(client, monkeypatch):
    """`/orders?run_label=없음`의 '지금 재고와 대조하기'가 `&duration=None`이었다
    (1.26.263, 실데이터 466개 주소 순회에서 발견). 회차가 없으면 인자를 뺀다."""
    from webapp import app as webapp_app

    monkeypatch.setattr(webapp_app.store, "plan_targets", lambda: pd.DataFrame())
    monkeypatch.setattr(orders.store, "load", lambda *a, **k: (pd.DataFrame(), "none"))

    html = client.get("/orders?run_label=%EC%97%86%EC%9D%8C").text
    assert "duration=None" not in html
    assert "/orders/live?run_label=" in html, "대조 링크 자체는 있어야 한다"


def test_라벨만_주면_그_실행의_첫_회차로_채운다(monkeypatch):
    """`/orders?run_label=X`에 회차가 없으면 **회차가 섞였다** (1.26.262).

    회차 없이 `vrp_plan`을 읽으면 그 실행의 모든 회차가 한 표로 오고, 차량별로
    묶는 순간 한 장에 두 회차의 정거장이 이어 붙는다 — 차고지 복귀 두 번,
    이동거리 합 두 배(실측 재현). 칩은 늘 둘을 함께 넘기지만 손으로 고친
    주소는 그렇지 않다. 목록에서 그 실행의 첫 회차를 찾아 채운다.
    """
    from webapp import app as webapp_app

    asked = []

    def fake_load(table, run_label=None, duration=None):
        asked.append((table, run_label, duration))
        return pd.DataFrame(), "none"

    targets = pd.DataFrame([
        {"run_label": "X", "duration": "_05_10", "clusters": 2, "created_at": "t", "kind": "plan"},
        {"run_label": "X", "duration": "_10_15", "clusters": 2, "created_at": "t", "kind": "plan"},
        {"run_label": "Y", "duration": "_15_20", "clusters": 2, "created_at": "t", "kind": "plan"},
    ])
    monkeypatch.setattr(orders.store, "load", fake_load)
    monkeypatch.setattr(webapp_app.store, "plan_targets", lambda: targets)

    context = webapp_app._orders_context("X", None)
    assert context["duration"] == "_05_10", "라벨만 왔는데 회차를 비워 뒀다"
    assert all(d == "_05_10" for _t, label, d in asked if label == "X"), \
        f"회차 없이 읽은 호출이 있다: {asked}"

    # 회차를 함께 주면 그대로다 — 기본값이 사람의 선택을 덮으면 안 된다.
    assert webapp_app._orders_context("X", "_10_15")["duration"] == "_10_15"
    # 목록에 없는 라벨은 그대로 넘긴다 — 화면이 '경로가 없다'고 말할 자리다.
    assert webapp_app._orders_context("없음", None)["duration"] is None


def test_live_check_calls_the_api_once_and_only_when_asked(client, monkeypatch):
    """재고 대조는 **누를 때만** 외부 API를 부른다.

    화면을 열 때마다 때리면 정작 출발 직전에 제한에 걸릴 수 있다.
    """
    calls = []

    def fake_fetch(timeout=30):
        calls.append(timeout)
        return _live(ST0010=5)

    monkeypatch.setattr(tashu, "fetch_stations", fake_fetch)

    assert client.get("/orders").status_code == 200
    assert calls == [], "지시서만 볼 때는 API를 부르지 않는다"

    assert client.get("/orders/live").status_code == 200
    assert len(calls) == 1


def test_대조_한_번에_두_표를_한_번씩만_읽는다(client, monkeypatch):
    """`/orders/live`가 `vrp_plan`을 3번, `pick_drop`을 5번 읽고 있었다 (1.26.262).

    지시서(`build`)·대조 지시서(`build_live→build`)·작업량(`planned_work`)·
    이름·좌표가 각자 읽었다. 라우트가 한 번 읽어 넘긴다.
    """
    reads = []

    def fake_load(table, run_label=None, duration=None):
        reads.append(table)
        if table == "vrp_plan":
            return VRP.copy(), "db"
        if table == "pick_drop":
            return CANDIDATES.copy(), "db"
        return pd.DataFrame(), "none"

    monkeypatch.setattr(orders.store, "load", fake_load)
    monkeypatch.setattr(tashu, "fetch_stations", lambda timeout=30: _live(ST0010=5))

    res = client.get("/orders/live?run_label=R&duration=_05_10")
    assert res.status_code == 200
    assert reads.count("vrp_plan") == 1, f"vrp_plan을 {reads.count('vrp_plan')}번 읽었다"
    assert reads.count("pick_drop") == 1, f"pick_drop을 {reads.count('pick_drop')}번 읽었다"
    assert "지금 재고와 대조" in res.text, "대조 결과가 지시서에 얹히지 않았다"


def test_거치대_수를_모르면_배송_상한을_짐작하지_않는다(monkeypatch):
    """거치대 0대 = 상한 0대라 *"이미 N대로 상한(0대 x 1.5 = 0대)을 넘었습니다"*
    가 나왔다 (1.26.262). 모르는 것은 '불가'가 아니라 '확인 불가'다."""
    work = pd.DataFrame([
        {"station_id": "ST0020", "station_name": "다라 대여소", "cluster": 0, "seq": 1,
         "parking_lot": 0, "stock": 1, "need": 6, "action": "drop"},
        {"station_id": "ST0010", "station_name": "가나 대여소", "cluster": 0, "seq": 0,
         "parking_lot": 0, "stock": 20, "need": 6, "action": "pick"},
    ])
    compared = orders.compare_stock(work, _live(ST0010=20, ST0020=1))

    drop = compared[compared.station_id == "ST0020"].iloc[0]
    assert drop["status"] == "확인 불가" and pd.isna(drop["possible"])
    assert "거치대" in drop["note"]
    assert drop["advice"] == "현장에서 직접 확인하세요"
    # 수거는 거치대 수와 무관하다 — 그대로 판정한다.
    pick = compared[compared.station_id == "ST0010"].iloc[0]
    assert pick["status"] == "가능"
    assert orders.summarize(compared)["unknown"] == 1


def test_배송_상한을_반올림해_찍지_않는다():
    """거치대 5개면 상한은 7.5대다. `.0f`가 8로 찍어 *"이미 7대로 상한(5대 x 1.5 = 8대)을
    넘었습니다"* 가 나왔다 (1.26.365 — 논문 그림 4-9에 찍혀 있었다). 7은 8을 넘지 않는다."""
    work = pd.DataFrame([
        {"station_id": "ST0020", "station_name": "다라 대여소", "cluster": 0, "seq": 0,
         "parking_lot": 5, "stock": 1, "need": 5, "action": "drop"},
    ])
    drop = orders.compare_stock(work, _live(ST0020=7)).iloc[0]

    assert drop["status"] == "불가" and drop["possible"] == 0
    assert "7.5대" in drop["note"], drop["note"]
    assert "8대" not in drop["note"] and "넘었습니다" not in drop["note"], drop["note"]


def test_api_failure_shows_a_message_instead_of_a_500(client, monkeypatch):
    """API가 죽어도 화면은 살아 있어야 한다 — 출발 직전에 500을 보면 곤란하다."""
    def boom(timeout=30):
        raise tashu.TashuError("TASHU_API_KEY가 .env에 없습니다.")

    monkeypatch.setattr(tashu, "fetch_stations", boom)

    res = client.get("/orders/live")
    assert res.status_code == 200
    assert "TASHU_API_KEY" in res.text


# ─────────────────────── 군집 > 군집 내 순서 (수정안 21번) ───────────────────────
# 대여소 ID 오름차순과 실제 방문 순서를 **일부러 반대로** 둔다. groupby가 순서를
# 흩뜨리면 ID 순으로 나오므로, 이 배치라야 뒤섞임이 드러난다.
SCRAMBLED_VRP = pd.DataFrame([
    (0, 0, "V01", "ST0001", "ST0090", "pick", 5, 1.0, 100.0),
    (1, 0, "V01", "ST0090", "ST0070", "drop", 5, 1.0, 200.0),
    (2, 0, "V01", "ST0070", "ST0001", "return", 0, 1.0, 300.0),
    (0, 1, "V02", "ST0001", "ST0080", "pick", 3, 1.0, 100.0),
    (1, 1, "V02", "ST0080", "ST0060", "drop", 3, 1.0, 200.0),
    (2, 1, "V02", "ST0060", "ST0001", "return", 0, 1.0, 300.0),
], columns=["seq", "cluster", "vehicle_id", "from_id", "to_id", "action", "qty",
            "distance_km", "cum_sec"])

SCRAMBLED_CANDIDATES = pd.DataFrame([
    ("ST0060", "육십 대여소", 10, 2, 3, 1),
    ("ST0070", "칠십 대여소", 10, 2, 5, 0),
    ("ST0080", "팔십 대여소", 10, 9, -3, 1),
    ("ST0090", "구십 대여소", 10, 9, -5, 0),
], columns=["station_id", "station_name", "parking_lot", "stock", "rebal_qty", "cluster"])


@pytest.fixture
def scrambled(monkeypatch):
    def fake_load(table, run_label=None, duration=None):
        if table == "vrp_plan":
            return SCRAMBLED_VRP.copy(), "db"
        if table == "pick_drop":
            return SCRAMBLED_CANDIDATES.copy(), "db"
        return pd.DataFrame(), "none"

    monkeypatch.setattr(orders.store, "load", fake_load)


def test_planned_work_is_sorted_by_cluster_then_visit_order(scrambled):
    """기사는 군집 한 장을 들고 그 안을 순서대로 돈다.

    groupby가 대여소 ID 순으로 흩뜨리면 군집이 섞여 종이와 화면이 어긋난다.
    """
    work = orders.planned_work("R", "_05_10")

    assert list(work["cluster"]) == [0, 0, 1, 1], "군집이 섞이면 안 된다"
    assert list(work["station_id"]) == ["ST0090", "ST0070", "ST0080", "ST0060"], (
        "군집 안에서는 방문 순서(seq)를 따라야 한다 — ID 순이 아니다")


def test_live_comparison_keeps_the_same_order_as_the_sheet(scrambled):
    """대조표도 지시서와 같은 줄 순서여야 한다 (화면·PDF 모두)."""
    work = orders.planned_work("R", "_05_10")
    live = _live(ST0060=2, ST0070=2, ST0080=9, ST0090=9)

    compared = orders.compare_stock(work, live)

    assert list(compared["cluster"]) == [0, 0, 1, 1]
    assert list(compared["station_id"]) == ["ST0090", "ST0070", "ST0080", "ST0060"]
    assert list(compared["seq"]) == [0, 1, 0, 1], "방문 순서를 화면까지 실어 나른다"


def test_order_survives_plans_without_seq(monkeypatch):
    """구버전 산출물에는 seq가 없다 — 크래시 대신 군집으로라도 묶는다."""
    def fake_load(table, run_label=None, duration=None):
        if table == "vrp_plan":
            return SCRAMBLED_VRP.drop(columns=["seq"]), "db"
        if table == "pick_drop":
            return SCRAMBLED_CANDIDATES.copy(), "db"
        return pd.DataFrame(), "none"

    monkeypatch.setattr(orders.store, "load", fake_load)

    work = orders.planned_work("R", "_05_10")
    assert list(work["cluster"]) == [0, 0, 1, 1], "seq가 없어도 군집은 묶인다"


# ── 좌표 복사 (TODO 20) ────────────────────────────────────────────────

COORD_CANDIDATES = pd.DataFrame([
    ("ST0010", "가나 대여소", 10, 20, -6, 0, 36.350000, 127.380000),
    ("ST0020", "다라 대여소", 10, 1, 6, 0, 36.360000, 127.390000),
    ("ST0030", "마바 대여소", 8, 15, -4, 1, 36.370000, 127.400000),
], columns=["station_id", "station_name", "parking_lot", "stock", "rebal_qty",
            "cluster", "lat", "lon"])


@pytest.fixture
def planned_with_coords(monkeypatch):
    """좌표가 든 후보 목록. 실제 pick_drop에는 lat/lon이 있다."""
    def fake_load(table, run_label=None, duration=None):
        if table == "vrp_plan":
            return VRP.copy(), "db"
        if table == "pick_drop":
            return COORD_CANDIDATES.copy(), "db"
        return pd.DataFrame(), "none"

    monkeypatch.setattr(orders.store, "load", fake_load)


def test_지시서에_대여소_좌표가_실린다(planned_with_coords):
    """기사가 지도 앱에 넣을 좌표다. 이름과 같은 표(pick_drop)에서 가져온다."""
    from project_config import DEPOT_ID, DEPOT_LAT, DEPOT_LON

    sheets = orders.build("R", "_05_10")
    stops = sheets[0]["stops"]

    assert (stops[0]["lat"], stops[0]["lon"]) == (36.35, 127.38)

    # 차고지는 pick_drop에 없다(작업 대상이 아니므로). 이름을 DEPOT_NAME으로
    # 채우는 것과 같은 이유로 좌표도 상수에서 채워야 한다 — 안 그러면 복귀
    # 구간만 좌표가 비어 기사가 차고지로 갈 방법이 없다.
    back = [s for s in stops if s["station_id"] == DEPOT_ID]
    assert back, "복귀 구간이 없다(이 표본이 바뀌었나?)"
    assert (back[0]["lat"], back[0]["lon"]) == (DEPOT_LAT, DEPOT_LON)


def test_좌표가_없으면_None으로_둔다(planned):
    """구버전 산출물에는 lat/lon이 없다. 빈 값을 0으로 채우면 안 된다 —
    화면이 단추를 만들어 기사를 적도 앞바다로 보낸다."""
    from project_config import DEPOT_ID

    sheets = orders.build("R", "_05_10")
    for sheet in sheets:
        for stop in sheet["stops"]:
            if stop["station_id"] == DEPOT_ID:
                continue        # 차고지는 상수에서 오므로 늘 있다
            assert stop["lat"] is None and stop["lon"] is None


def test_실시간_대조에도_좌표가_남는다(planned_with_coords):
    """대조 화면만 열어 둔 기사도 좌표를 복사할 수 있어야 한다."""
    live = pd.DataFrame([
        ("ST0010", "pick", 6, 20), ("ST0020", "drop", 6, 1),
    ], columns=["station_id", "action", "need", "live_stock"])
    sheets = orders.build_live("R", "_05_10", live)

    assert sheets[0]["stops"][0]["lat"] == 36.35


def test_복사_단추가_모든_방문지에_있다(client, planned_with_coords, monkeypatch):
    """좌표·이름 둘 다. 인쇄에는 나오지 않는다(no-print).

    화면이 실제로 단추를 그리는지 본다 — orders.build()가 좌표를 실어도
    템플릿이 안 쓰면 기사에게는 아무것도 안 보인다.
    """
    html = client.get("/orders?run_label=R&duration=_05_10").text

    assert 'class="copy-btn"' in html
    assert "좌표 복사" in html and "이름 복사" in html
    assert 'class="copy-row no-print"' in html, "복사 단추가 종이에 나온다"
    assert "36.350000, 127.380000" in html, "좌표가 복사할 값으로 들어가지 않았다"


def test_계획의_결측_수량과_거리에도_지시서가_산다():
    """`int(row.get("qty", 0) or 0)`은 NaN을 참으로 보고 `int(nan)`으로 죽는다 (1.26.271).

    거리는 화면에 `nan`이 찍혔다. 실데이터 `vrp_plan`에 NULL은 없지만, 이 함수는
    옛 산출물과 손으로 고친 표도 받는다.
    """
    plan = pd.DataFrame([
        {"cluster": 0, "seq": 0, "action": "pick", "to_id": "ST0010", "qty": float("nan"),
         "distance_km": float("nan"), "cum_sec": 300},
        {"cluster": 0, "seq": 1, "action": "drop", "to_id": "ST0020", "qty": 4,
         "distance_km": 1.5, "cum_sec": float("nan")},
        {"cluster": 0, "seq": 2, "action": "return", "to_id": "ST0001", "qty": 0,
         "distance_km": 2.0, "cum_sec": 900},
    ])
    candidates = pd.DataFrame([
        {"station_id": "ST0010", "station_name": "가나", "lat": 36.3, "lon": 127.3},
        {"station_id": "ST0020", "station_name": "다라", "lat": 36.4, "lon": 127.4},
    ])
    sheets = orders.build(frames={"plan": plan, "candidates": candidates})
    assert len(sheets) == 1
    stops = sheets[0]["stops"]
    assert stops[0]["qty"] == 0 and stops[0]["distance_km"] == 0.0
    assert stops[1]["minutes"] == 0.0
    assert all(not (isinstance(v, float) and pd.isna(v)) for stop in stops for v in stop.values())


# ─────────────── 작업 중 재판정 — 현장 앱 `/m/live` (1.26.333) ───────────────

def _stops(*rows):
    """`orders.build()`의 stops 모양 — (번호, 대여소, 동작, 수량)."""
    return [{"no": no, "station_id": sid, "action": action, "qty": qty}
            for no, sid, action, qty in rows]


ROUTE = _stops((1, "A", "pick", 5), (2, "B", "drop", 3), (3, "C", "drop", 2), (4, "D", "return", 0))


def _work(stops, lot=10):
    return pd.DataFrame([{"station_id": s["station_id"], "station_name": s["station_id"],
                          "cluster": 0, "seq": s["no"], "parking_lot": lot, "stock": 5,
                          "need": s["qty"], "action": s["action"]}
                         for s in stops if s["action"] != "return"])


def test_앞에서_덜_실으면_뒤_배송이_그만큼_줄어든다():
    """대여소를 하나씩 보는 `compare_stock()`은 B · C를 둘 다 '가능'이라 한다 — 자리는 있으니까.
    그런데 A에 2대뿐이면 실어 갈 자전거가 2대라 B에 2대, C에 0대밖에 못 내린다."""
    compared = orders.compare_stock(_work(ROUTE), _live(A=2, B=1, C=3))
    assert set(compared["status"]) == {"부족", "가능"}, "대여소 단위 판정은 B · C를 가능으로 본다"

    judged = {r["no"]: r for r in orders.rejudge_route(ROUTE, compared)}
    assert judged[1]["status"] == "부족" and judged[1]["load"] == 2
    assert judged[2]["status"] == "부족" and judged[2]["possible"] == 2
    assert "2대뿐" in judged[2]["note"]
    assert judged[3]["status"] == "불가" and judged[3]["possible"] == 0
    assert 4 not in judged, "차고지 복귀는 판정 대상이 아니다"
    assert orders.summarize_route(list(judged.values())) == {
        "total": 3, "ok": 0, "warn": 2, "blocked": 1, "unknown": 0, "done": 0}


def test_끝낸_방문지는_다시_재지_않고_계획_수량을_실었다고_본다():
    """A를 끝냈으면 A의 지금 재고는 작업 **뒤** 값이다 — 다시 재면 '부족'으로 뜬다.
    빼고 판정하고, 적재는 A의 계획 수량 5대에서 시작한다."""
    planned = orders.without_done(_work(ROUTE), ROUTE, {1})
    assert list(planned["station_id"]) == ["B", "C"]

    judged = {r["no"]: r for r in orders.rejudge_route(
        ROUTE, orders.compare_stock(planned, _live(A=0, B=1, C=3)), {1})}
    assert judged[1] == {"no": 1, "status": "완료"}
    assert judged[2]["status"] == "가능" and judged[2]["load"] == 2
    assert judged[3]["status"] == "가능" and judged[3]["load"] == 0
    assert orders.summarize_route(list(judged.values()))["done"] == 1


def test_순서를_건너뛴_체크로_적재가_음수가_되지_않는다():
    """배송만 끝냈다고 체크하면 적재가 −3이 된다 — 빈 차(0)로 보고 센다."""
    judged = {r["no"]: r for r in orders.rejudge_route(
        ROUTE, orders.compare_stock(orders.without_done(_work(ROUTE), ROUTE, {2}), _live(A=5, C=3)), {2})}
    assert judged[1]["load"] == 5
    assert judged[3]["status"] == "가능" and judged[3]["load"] == 3


def test_같은_대여소를_두_번_수거하면_지금_재고를_나눠_센다():
    """`planned_work`는 (대여소, 동작)으로 묶어 A의 3대 · 4대를 7대 한 줄로 대조한다. 그 '5대 가능'을
    방문마다 그대로 쓰면 재고 5대인 A에서 10대를 싣고 B에 7대를 다 내린다고 셌다(2026-12-03 점검)."""
    route = _stops((1, "A", "pick", 3), (2, "A", "pick", 4), (3, "B", "drop", 7), (4, "D", "return", 0))
    planned = pd.DataFrame([
        {"station_id": "A", "station_name": "A", "cluster": 0, "seq": 1, "parking_lot": 10, "stock": 7,
         "need": 7, "action": "pick"},
        {"station_id": "B", "station_name": "B", "cluster": 0, "seq": 3, "parking_lot": 20, "stock": 0,
         "need": 7, "action": "drop"}])
    judged = {r["no"]: r for r in orders.rejudge_route(route, orders.compare_stock(planned, _live(A=5, B=0)))}
    assert judged[1]["status"] == "가능" and judged[1]["possible"] == 3
    assert judged[2]["status"] == "부족" and judged[2]["possible"] == 2, judged[2]
    assert "다른 방문" in judged[2]["note"]
    assert judged[2]["load"] == 5, "재고 5대인 곳에서 5대보다 많이 실었다고 센다"
    assert judged[3]["status"] == "부족" and judged[3]["possible"] == 5

    # 한 번만 들르는 곳은 예전과 같다(대여소 단위 판정을 그대로 쓴다).
    single = {r["no"]: r for r in orders.rejudge_route(ROUTE, orders.compare_stock(_work(ROUTE), _live(A=2, B=1, C=3)))}
    assert single[1]["status"] == "부족" and "5대 중 2대" in single[1]["note"]


# ─────────────── 계획 밖의 가까운 대여소 (1.26.444) ───────────────
# 사용자 결정(2026-11-18) *'더 가벼운 대안으로 간다'*: 작업 중 대조에서 같은 군집에 여유가 없으면 계획을 다시 풀지
# 않고 **계획 밖의 가까운 대여소 한 곳**을 권한다(회차 중간 재계획은 작업 직전 계획에서 이득이 없었다, 65장 D안).
# 여유는 계획과 같은 자(목표 재고)로 재고, 판정(status · possible)은 바꾸지 않는다.

BASE_LAT, BASE_LON = 36.35, 127.38


def _near_live(**stations):
    """station_id=(위도 차, 경도 차, 지금 재고). 위도 0.0009도가 약 100m다."""
    return pd.DataFrame([{"station_id": sid, "station_name": f"{sid} 대여소", "lat": BASE_LAT + dlat,
                          "lon": BASE_LON + dlon, "stock": stock} for sid, (dlat, dlon, stock) in stations.items()])


def _reference(**stations):
    """station_id=(목표 재고, 거치대) — 그 회차 `rebalance_plan`의 두 칸."""
    return pd.DataFrame([{"station_id": sid, "target_qty": t, "parking_lot": p} for sid, (t, p) in stations.items()])


def _pick(sid, cluster, need, lot=10):
    return {"station_id": sid, "station_name": f"{sid} 대여소", "cluster": cluster, "seq": 1,
            "parking_lot": lot, "stock": need + 2, "need": need, "action": "pick"}


def test_군집에_여유가_없으면_계획_밖의_가까운_대여소에서_메우라고_한다():
    work = pd.DataFrame([_pick("P", 0, 6), _pick("Q", 1, 2)])          # Q는 다른 차(군집 1)의 계획
    live = _near_live(P=(0, 0, 2),             # 6대 중 2대 → 4대 부족
                      Q=(0.0009, 0, 30),       # 100m · 여유가 많지만 다른 차의 계획
                      N=(0.0027, 0, 9),        # 300m · 계획 밖 · 목표 5 → 4대 여유
                      F=(0.018, 0, 30))        # 2km · 반경 밖
    ref = _reference(P=(4.0, 10), Q=(3.0, 20), N=(5.0, 10), F=(5.0, 40))
    row = orders.compare_stock(work, live, reference=ref).set_index("station_id").loc["P"]
    assert row["status"] == "부족" and row["possible"] == 2, "계획 밖 안내가 판정을 바꿨다"
    assert "계획 밖인 가까운 N 대여소(300m)에서 4대 더 실어 메우세요" in row["advice"]
    assert "Q 대여소" not in row["advice"], "다른 차의 계획 대여소를 권했다"
    assert "F 대여소" not in row["advice"], f"반경({orders.NEARBY_RADIUS_KM}km) 밖을 권했다"


def test_내릴_자리가_넘치면_계획_밖의_모자란_대여소에_내리라고_한다():
    work = pd.DataFrame([{"station_id": "D", "station_name": "D 대여소", "cluster": 0, "seq": 2,
                          "parking_lot": 10, "stock": 3, "need": 6, "action": "drop"}])
    ceiling = int(10 * TARGET_QTY_UPPER_RATIO)
    live = _near_live(D=(0, 0, ceiling - 2),    # 자리 2대 → 4대 넘침
                      E=(0.0018, 0, 1),         # 200m · 목표 6 → 5대 모자람
                      G=(0.0009, 0, 9))         # 100m · 목표 5보다 많다 → 내릴 곳이 아니다
    ref = _reference(D=(8.0, 10), E=(6.0, 10), G=(5.0, 10))
    row = orders.compare_stock(work, live, reference=ref).set_index("station_id").loc["D"]
    assert row["status"] == "넘침" and row["possible"] == 2
    assert "계획 밖인 가까운 E 대여소(200m)에 4대 내려놓으세요" in row["advice"], row["advice"]


def test_같은_군집에_여유가_있으면_계획_밖보다_먼저_권한다():
    """군집 안의 다른 계획 대여소는 이미 들를 곳이라 덜 돌아간다(수정안 39의 순서 그대로)."""
    work = pd.DataFrame([_pick("P", 0, 6), _pick("R", 0, 2)])
    live = _near_live(P=(0, 0, 2), R=(0.0045, 0, 9), N=(0.0009, 0, 9))
    ref = _reference(P=(4.0, 10), R=(3.0, 10), N=(5.0, 10))
    advice = orders.compare_stock(work, live, reference=ref).set_index("station_id").loc["P", "advice"]
    assert advice.startswith("R 대여소에서 4대 더 실어 메우세요"), advice
    assert "계획 밖" not in advice


def test_기준_표를_주지_않으면_예전_안내_그대로다():
    """실험 하네스(63 · 65장)는 `reference` 없이 부른다 — 판정도 안내도 1.26.443까지와 같아야 한다."""
    work = pd.DataFrame([_pick("P", 0, 6)])
    live = _near_live(P=(0, 0, 2), N=(0.0027, 0, 9))
    row = orders.compare_stock(work, live).set_index("station_id").loc["P"]
    assert row["advice"] == "4대가 빕니다. 같은 군집에 여유가 없으니 내려놓을 곳에서 그만큼 덜 내리세요"
    with_ref = orders.compare_stock(work, live, reference=_reference(N=(5.0, 10)))
    assert with_ref[["status", "possible"]].equals(orders.compare_stock(work, live)[["status", "possible"]])


def test_관제_대조_지시서도_비고_칸에_할_일_안내를_보인다(client, monkeypatch):
    """1.26.444까지 관제의 대조 표는 비고 칸에 판정 이유(`note`)만 그려, 같은 군집 · 계획 밖 안내가 현장 앱에만
    보였다(사용자 결정 2026-11-21 *'넣어라'*). 가나 대여소(ST0010)에 2대뿐이라 4대가 비고, 같은 군집에 다른 수거지가 없다."""
    from html import unescape

    def fake_load(table, run_label=None, duration=None):
        if table == "vrp_plan":
            return VRP.copy(), "db"
        if table == "pick_drop":
            return CANDIDATES.copy(), "db"
        if table == "rebalance_plan":
            return _reference(ST0010=(14.0, 10), ST0020=(7.0, 10), ST0030=(11.0, 8), ST0099=(5.0, 10)), "db"
        return pd.DataFrame(), "none"

    monkeypatch.setattr(orders.store, "load", fake_load)
    monkeypatch.setattr(tashu, "fetch_stations", lambda timeout=30: _near_live(
        ST0010=(0, 0, 2), ST0020=(0.02, 0, 1), ST0030=(0.04, 0, 15), ST0099=(0.0027, 0, 9)))

    html = unescape(client.get("/orders/live?run_label=R&duration=_05_10").text)
    assert '<span class="advice">4대가 빕니다. 같은 군집에 여유가 없으니 계획 밖인 가까운 ST0099 대여소(300m)에서 ' \
           '4대 더 실어 메우세요</span>' in html, "관제 대조 표에 할 일 안내가 없다"
    assert "6대 중 2대만 실을 수 있습니다" in html, "판정 이유(note)는 그대로 남아야 한다"
