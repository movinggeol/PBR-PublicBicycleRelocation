"""TMAP 엔드포인트 선택과 폴백 검증 (docs/구현/steps/step3_visualization.md).

실제 API는 무료지만 **일일 호출 한도**가 있어, 자동 테스트에서는 부르지 않는다
(1.26.210 정정 — '유료 서비스'라 적혀 있었다). 사람이 결과를 눈으로 확인할
때는 불러도 된다 — `tools/redraw_maps.py --with-route`가 그 길이다.
대신 `requests.post`를 가로채 **어느 엔드포인트로 보냈는지**만 본다 —
검증하려는 것이 응답 내용이 아니라 선택·폴백 규칙이기 때문이다.

지키려는 규칙:
  1. 경유지가 30 이하면 routeSequential30을 먼저 쓴다(한도가 따로 잡혀 아낄 수 있다)
  2. 30을 넘으면 처음부터 routeSequential100, 100을 넘으면 routeSequential200 — 쪼개서 여러 번 부르면 쿼터를 더 쓴다
  3. 30이 일일 한도를 소진하면 100으로, 100도 소진하면 200으로 자동 전환하고, 소진된 것은 다시 부르지 않는다
  4. 모두 소진되면 TmapQuotaExceeded (호출한 쪽이 직선 경로로 대체한다)
"""
import importlib.util
import os
from pathlib import Path

import pandas as pd
import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "pipeline" / "step3_map" / "module.py"


def load_module():
    """step3 모듈을 경로로 직접 읽는다.

    환경변수를 import 시점에 읽으므로 테스트마다 새로 로드해야 한다.
    """
    spec = importlib.util.spec_from_file_location("step3_module", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeResponse:
    def __init__(self, status_code, text="", payload=None):
        self.status_code = status_code
        self.text = text
        self._payload = payload or {"features": []}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


QUOTA_BODY = '{"error":{"code":"QUOTA_EXCEEDED","message":"Limit Exceeded"}}'


def fake_post(sent, quota_exceeded=()):
    """호출된 URL을 sent에 기록한다. quota_exceeded에 든 이름은 429로 응답."""
    def _post(url, **kwargs):
        sent.append(url)
        if any(name in url for name in quota_exceeded):
            return FakeResponse(429, QUOTA_BODY)
        return FakeResponse(200, payload={"features": [{"ok": url}]})
    return _post


def _args(via_count):
    point = {"name": "s", "X": 127.3, "Y": 36.3}
    via = [{"viaPointId": str(i), "viaPointName": str(i), "viaX": 127.3, "viaY": 36.3}
           for i in range(via_count)]
    return point, point, via


@pytest.mark.parametrize("via_count, expected", [
    (0, "routeSequential30"),
    (30, "routeSequential30"),
    (31, "routeSequential100"),
    (100, "routeSequential100"),
    (101, "routeSequential200"),
    (200, "routeSequential200"),
])
def test_smallest_endpoint_that_fits_is_chosen(via_count, expected):
    """한 번에 담기는 가장 작은 엔드포인트를 고른다."""
    module = load_module()
    assert module.pick_endpoint(via_count).name == expected


def test_falls_back_to_100_when_30_is_exhausted():
    """30이 일일 한도를 소진하면 같은 요청을 100으로 다시 보낸다."""
    module = load_module()
    sent = []
    module.requests.post = fake_post(sent, quota_exceeded=("routeSequential30",))

    result = module.call_tmap_sequential(*_args(5), headers={})

    assert len(sent) == 2, "30으로 한 번, 100으로 한 번이어야 한다"
    assert sent[0].endswith("routeSequential30")
    assert sent[1].endswith("routeSequential100")
    assert result["features"][0]["ok"].endswith("routeSequential100")


def test_falls_back_to_200_when_30_and_100_are_exhausted():
    """30·100이 모두 한도를 소진하면 200이 마지막 여유로 받는다 (1.26.226)."""
    module = load_module()
    sent = []
    module.requests.post = fake_post(
        sent, quota_exceeded=("routeSequential30", "routeSequential100"))

    result = module.call_tmap_sequential(*_args(5), headers={})

    assert [url.rsplit("/", 1)[1] for url in sent] == [
        "routeSequential30", "routeSequential100", "routeSequential200"]
    assert result["features"][0]["ok"].endswith("routeSequential200")
    assert module.pick_endpoint(5).name == "routeSequential200"


def test_exhausted_endpoint_is_not_retried():
    """한 번 소진된 엔드포인트는 다음 요청에서 건너뛴다 (하루가 지나야 풀린다)."""
    module = load_module()
    sent = []
    module.requests.post = fake_post(sent, quota_exceeded=("routeSequential30",))

    module.call_tmap_sequential(*_args(5), headers={})   # 여기서 30이 소진된다
    sent.clear()
    module.call_tmap_sequential(*_args(5), headers={})

    assert sent == [module.ENDPOINTS[1].url], "두 번째 요청은 100으로만 가야 한다"
    assert module.pick_endpoint(5).name == "routeSequential100"


def test_all_endpoints_exhausted_raises():
    """둘 다 소진되면 예외 — 호출한 쪽이 직선 경로로 대체한다."""
    module = load_module()
    sent = []
    module.requests.post = fake_post(sent, quota_exceeded=("routeSequential",))

    with pytest.raises(module.TmapQuotaExceeded):
        module.call_tmap_sequential(*_args(5), headers={})

    assert module.available_endpoints() == []


def test_fixed_url_does_not_fall_back(monkeypatch):
    """PBR_TMAP_URL로 엔드포인트를 지정하면 폴백하지 않는다(수동 검증용 탈출구)."""
    monkeypatch.setenv("PBR_TMAP_URL",
                       "https://apis.openapi.sk.com/tmap/routes/routeSequential30")
    module = load_module()
    sent = []
    module.requests.post = fake_post(sent, quota_exceeded=("routeSequential30",))

    with pytest.raises(module.TmapQuotaExceeded):
        module.call_tmap_sequential(*_args(5), headers={})

    assert len(sent) == 1, "지정한 엔드포인트로 한 번만 시도해야 한다"


def test_chunking_uses_the_chosen_endpoint_limit():
    """경유지 40개는 100으로 한 번에 간다 — 30으로 쪼개면 쿼터를 두 번 쓴다."""
    module = load_module()
    sent = []
    module.requests.post = fake_post(sent)

    module.call_tmap_chunked(*_args(40), headers={})

    assert len(sent) == 1
    assert sent[0].endswith("routeSequential100")


def test_고정한_엔드포인트의_상한으로_나눈다():
    """`url`로 엔드포인트를 고정하면 **그 엔드포인트의** 상한으로 나눈다 (2026-10-08 점검).

    예전에는 고정하면 가장 큰 상한(200)을 써서 routeSequential30에 경유지 40곳을
    한 번에 보냈다. 지금 군집은 최대 26곳이라 걸리지 않았을 뿐이다.
    """
    module = load_module()
    sent = []
    module.requests.post = fake_post(sent)
    thirty = next(e for e in module.ENDPOINTS if e.max_via == 30)

    module.call_tmap_chunked(*_args(40), headers={}, url=thirty.url)

    assert len(sent) == 2, "30곳 상한인 엔드포인트에 40곳을 한 번에 보냈다"
    assert all(u == thirty.url for u in sent)


def test_파이프라인은_요일_구분을_넘겨_출동_날짜를_고른다():
    """step3가 `start_time_for()`에 `day_type`을 넘긴다 (2026-10-08 점검).

    안 넘기면 휴일 계획의 경로도 '다음 평일' 교통량으로 계산된다 — 실행은 휴일인데
    `road_leg`의 start_time은 평일이라 평일·휴일이 섞였다.
    """
    import ast

    tree = ast.parse((MODULE_PATH.parent / "main.py").read_text(encoding="utf-8"))
    calls = [node for node in ast.walk(tree)
             if isinstance(node, ast.Call)
             and getattr(node.func, "id", "") == "start_time_for"]
    assert calls, "step3가 start_time_for()를 부르지 않는다"
    for call in calls:
        assert "day_type" in {kw.arg for kw in call.keywords},             "day_type 없이 부르면 휴일 계획이 평일 교통량을 받는다"


def test_파이프라인은_출발_리드를_넘겨_당긴_시각의_교통량을_받는다():
    """step3가 `start_time_for()`에 `lead_min=DEPART_LEAD_MINUTES`를 넘긴다 (2026-10-14).

    차는 회차 시작보다 30분 먼저 떠난다(EXPERIMENTS 51장 · 사용자 결정 "30분 당겨라").
    안 넘기면 지도의 경로 시간이 차가 실제로 달리지 않는 시각의 교통량으로 계산된다.
    도로 패널 수집기는 반대로 넘기지 않는다 — `tests/test_road_time.py`가 본다.
    """
    import ast

    tree = ast.parse((MODULE_PATH.parent / "main.py").read_text(encoding="utf-8"))
    calls = [node for node in ast.walk(tree)
             if isinstance(node, ast.Call)
             and getattr(node.func, "id", "") == "start_time_for"]
    assert calls, "step3가 start_time_for()를 부르지 않는다"
    for call in calls:
        lead = [kw for kw in call.keywords if kw.arg == "lead_min"]
        assert lead, "lead_min 없이 부르면 출발 리드가 지도에 안 듣는다"
        assert isinstance(lead[0].value, ast.Name) and lead[0].value.id == "DEPART_LEAD_MINUTES",             "리드는 project_config.DEPART_LEAD_MINUTES 한 곳에서 읽는다 — 숫자를 다시 적지 마라"


def test_출발_리드는_시각만_당기고_날짜는_그대로다():
    """`_05_10` · 리드 30 → 04:30, `_20_05` → 19:30. 날짜는 리드가 없을 때와 같다 —
    날짜를 바꾸면 고른 `day_type`의 날이 아닐 수 있다."""
    from datetime import datetime

    module = load_module()
    when = datetime(2026, 9, 3, 9, 0)         # 목요일
    for duration, hhmm in (("_05_10", "0430"), ("_10_15", "0930"), ("_20_05", "1930")):
        plain = module.start_time_for(duration, when)
        early = module.start_time_for(duration, when, lead_min=30)
        assert early[8:] == hhmm, (duration, early)
        assert early[:8] == plain[:8], f"{duration}: 리드가 날짜를 바꿨다 ({plain} → {early})"
    # 기본값 0은 회차 첫 시각 그대로다 — 도로 패널 수집기가 이 길을 쓴다.
    assert module.start_time_for("_05_10", when)[8:] == "0500"


def test_reset_clears_exhausted_endpoints():
    """호출 수 초기화는 소진 표시도 함께 지운다(다음 실행을 오염시키지 않도록)."""
    module = load_module()
    sent = []
    module.requests.post = fake_post(sent, quota_exceeded=("routeSequential30",))
    module.call_tmap_sequential(*_args(5), headers={})

    module.reset_call_count()

    assert module.call_count() == 0
    assert module.pick_endpoint(5).name == "routeSequential30"


def test_budget_stops_calls_before_quota_is_spent(monkeypatch):
    """호출 예산을 다 쓰면 HTTP 요청 전에 멈춘다 (쿼터 소모 0)."""
    monkeypatch.setenv("PBR_TMAP_MAX_CALLS", "0")
    module = load_module()
    sent = []
    module.requests.post = fake_post(sent)

    with pytest.raises(module.TmapBudgetExceeded):
        module.call_tmap_sequential(*_args(5), headers={})

    assert sent == [], "예산 초과 시 요청을 보내면 안 된다"


def test_끝까지_못_부를_경로_지도는_그리기_전에_건너뛴다(monkeypatch):
    """🔴 반쯤 그리지 않는다 (1.26.222).

    예산이 군집 중간에 끊기면 남은 군집이 직선으로 그려진 채 저장되고, 새 지문을 받아
    `/maps`에서 *최신*으로 보인다. 파이프라인은 회차 여럿을 한 프로세스로 돌려 기본 35건에서
    마지막 회차가 그렇게 섞였다. 딱 맞으면 그리고, 한 건이라도 모자라거나 두 엔드포인트가
    모두 소진이면 **부르기 전에** 까닭을 돌려준다."""
    monkeypatch.setenv("PBR_TMAP_MAX_CALLS", "30")
    monkeypatch.delenv("PBR_TMAP_URL", raising=False)
    module = load_module()
    module._call_count = 20

    assert module.route_skip_reason(10) is None, "딱 맞는데 안 그린다"
    까닭 = module.route_skip_reason(11)
    assert 까닭 and "11건" in 까닭 and "10건" in 까닭, 까닭
    assert module.route_skip_reason(0) is None, "부를 것이 없는데 막는다"

    module._exhausted.update(e.name for e in module.ENDPOINTS)
    assert "한도 소진" in module.route_skip_reason(1)


def test_step3는_회차마다_그리기_전에_끝까지_부를_수_있는지_본다():
    """판정 함수만 시험하면 **배선이 끊겨도 통과한다.** step3 회차 루프에서
    `route_skip_reason`이 `make_vrp_map`보다 먼저 불리고, 그 사이에 `continue`가 있어야
    실제로 안 그린다."""
    import ast

    tree = ast.parse((MODULE_PATH.parent / "main.py").read_text(encoding="utf-8"))
    loop = next(n for n in ast.walk(tree)
                if isinstance(n, ast.For) and "duration_list" in ast.unparse(n.iter)
                and "make_vrp_map" in ast.unparse(n))
    calls = {ast.unparse(n.func): n.lineno for n in ast.walk(loop) if isinstance(n, ast.Call)}
    assert "module.route_skip_reason" in calls, "회차 루프가 그리기 전 확인을 안 부른다"
    확인, 그리기 = calls["module.route_skip_reason"], calls["make_vrp_map"]
    assert 확인 < 그리기, "그린 뒤에 확인한다"
    assert any(isinstance(n, ast.Continue) and 확인 < n.lineno < 그리기
               for n in ast.walk(loop)), "확인만 하고 건너뛰지 않는다"


# ---------------- 경로 지도의 팝업 (수정안 15) ----------------
#
# 지도에서 지점을 누르면 뜨는 창이다. 사람이 현장에서 읽는 글이므로 파이썬 자료구조가
# 그대로 새어 나오면 안 된다.

MAIN_PATH = Path(__file__).resolve().parents[1] / "pipeline" / "step3_map" / "main.py"


def load_main():
    """main.py를 경로로 읽는다.

    스크립트로 돌 때는 제 폴더가 sys.path에 들어가 `import module`이 되지만,
    테스트에서 경로로 읽을 때는 우리가 넣어 줘야 한다.
    """
    import sys

    folder = str(MAIN_PATH.parent)
    if folder not in sys.path:
        sys.path.insert(0, folder)
    spec = importlib.util.spec_from_file_location("step3_main", MAIN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def record(order=1, round_=1, cluster=3, action="Drop", qty=5, load=2):
    return {"cluster": cluster, "order": order, "round": round_,
            "action": action, "qty": qty, "load": load}


def test_팝업에_대괄호가_새어_나오지_않는다():
    """한 번만 들른 대여소에서 리스트가 그대로 찍혔다 — 방문 대부분이 이 경우다."""
    html = load_main().visit_popup([record()], "ST0123", 10, lambda o: "00:12:30")

    assert "[" not in html and "]" not in html
    assert "'" not in html                      # 리스트를 찍으면 따옴표도 함께 나온다
    assert "ST0123" in html and "00:12:30" in html


def test_한_번만_들른_대여소에는_방문_회차를_적지_않는다():
    """'1번째 방문'은 뜻이 없는 줄이다 — 여러 번 들를 때만 필요하다."""
    once = load_main().visit_popup([record()], "ST0123", 10, lambda o: "-")
    assert "방문 회차" not in once


def test_여러_번_들르면_회차를_구분해_이어_붙인다():
    main = load_main()
    html = main.visit_popup([record(order=2, round_=1), record(order=7, round_=2)],
                            "ST0123", 10, lambda o: f"{o}분")

    assert main.VISIT_SEPARATOR in html
    assert "1번째 방문" in html and "2번째 방문" in html
    assert "[" not in html


# ─────────────── 커서 요약 (수정안 25번) ───────────────

def test_커서_요약은_ID가_아니라_이름을_보여준다():
    """예전 요약은 `클러스터 3 · ST0123 · 방문 5`였다 — 기사가 아는 것은 이름이다."""
    tip = load_main().visit_tooltip([record(order=5, action="Pick", qty=6)], "한밭수목원")

    assert "한밭수목원" in tip
    assert "ST0123" not in tip, "ID를 앞세우면 커서를 대도 어디인지 알 수 없다"


def test_커서_요약에_무엇을_몇_대_할지가_들어간다():
    """누르기 전에 알고 싶은 것은 '무엇을 몇 대'다."""
    tip = load_main().visit_tooltip([record(order=5, action="Pick", qty=6)], "한밭수목원")

    assert "5번째" in tip and "Pick" in tip and "6대" in tip


def test_두_번_들르면_요약도_두_줄이_된다():
    tip = load_main().visit_tooltip(
        [record(order=3, action="Drop", qty=4), record(order=9, action="Pick", qty=2)],
        "시청역")

    assert "3번째" in tip and "9번째" in tip
    assert tip.count("<br>") >= 2


def test_커서_요약은_팝업보다_짧다():
    """요약과 자세한 내용이 같으면 둘로 나눈 뜻이 없다.

    좌표·적재량·누적 시간처럼 따져 볼 것은 팝업에만 둔다.
    """
    main = load_main()
    recs = [record(order=5, action="Pick", qty=6)]
    tip = main.visit_tooltip(recs, "한밭수목원")
    popup = main.visit_popup(recs, "ST0123", 10, lambda o: "00:12:30")

    assert len(tip) < len(popup)
    assert "현재 적재량" not in tip and "누적 도착시간" not in tip


# ─────────── TMAP 실측 저장 (1.23.2) ───────────
# 이것이 없으면 VEHICLE_SPEED_KMPH가 맞는지 검증할 방법이 없다.
# 1.23.1에서 vrp_plan.cum_sec을 실측으로 착각해 틀린 결론을 냈다.

def _pts():
    """첫 점은 **차고지 출발**이다 — `_road_legs`가 버리는 자리(leg 0)."""
    return [{"id": "ST0001", "lat": 36.35, "lon": 127.30},
            {"id": "ST0010", "lat": 36.36, "lon": 127.35},
            {"id": "ST0020", "lat": 36.37, "lon": 127.40},
            {"id": "ST0030", "lat": 36.38, "lon": 127.45}]


def test_누적_소요를_구간별로_풀어_낸다():
    """TMAP은 누적 초를 준다. 앞 값과 빼야 그 구간의 실측이 된다."""
    rows = load_main()._road_legs(3, _pts(), [0, 120, 420, 1020])

    assert [r["road_sec"] for r in rows] == [300.0, 600.0]
    assert [r["leg"] for r in rows] == [1, 2]
    assert rows[0]["from_id"] == "ST0010" and rows[0]["to_id"] == "ST0020"


def test_첫_구간은_버린다_출발점이_차고지가_아니기_때문이다():
    """TMAP 요청의 출발점은 차고지에서 남쪽으로 약 555m 민 자리다 —
    출발지와 도착지가 같으면 다중 경유지 안내가 성립하지 않아 벌려 둔 것이다.

    그래서 첫 구간의 직선거리도 도로 소요도 **있지도 않은 지점**을 기준으로
    잰 값이다. 이 표는 이동시간 모형을 적합하는 정답표이므로 섞이면 안 된다
    (실측: 1,705구간 중 29건이 그랬다 — 1.26.129).
    """
    rows = load_main()._road_legs(3, _pts(), [0, 120, 420, 1020])

    assert 0 not in [r["leg"] for r in rows], "가짜 출발점 구간이 정답표에 들어갔다"
    assert all(r["from_id"] != "ST0001" for r in rows), \
        "차고지에서 출발한 구간이 남아 있다"
    # 점이 둘뿐이면 쓸 수 있는 구간이 leg 0 하나이므로 아무것도 안 남는다.
    두_점 = _pts()[:2]
    assert load_main()._road_legs(3, 두_점, [0, 300]) == []


def test_직선거리를_함께_남긴다():
    """ILP는 계획 시점에 도로거리를 모르고 직선거리만 안다.

    배워야 할 것은 **직선거리 → 실제 도로 소요**의 관계이므로 둘이 같은 행에
    있어야 한다. 직선거리가 없으면 정답표로 쓸 수 없다.
    """
    rows = load_main()._road_legs(3, _pts(), [0, 120, 420, 1020])

    assert rows, "남길 구간이 없으면 검사할 것이 없다"
    assert all(r["straight_km"] > 0 for r in rows)
    assert all(r["road_sec"] > 0 for r in rows)


def test_실측이_없으면_아무것도_남기지_않는다():
    """TMAP 한도에 걸리면 직선으로 낮춰 그린다 — 그때는 실측이 없다.

    추정치를 실측인 척 남기면 정답표가 오염된다. 그것이 1.23.1의 실패였다.
    """
    main = load_main()
    assert main._road_legs(3, _pts(), []) == []
    assert main._road_legs(3, _pts(), [None, None, None]) == []
    assert main._road_legs(3, _pts(), [0]) == []


def test_같은_자리를_두_번_들러도_0초_구간은_버린다():
    """누적이 그대로면 이동이 없었던 것이다 — 0km/h 표본이 되면 안 된다."""
    rows = load_main()._road_legs(3, _pts(), [0, 120, 420, 420])
    assert [r["road_sec"] for r in rows] == [300.0]


def test_road_leg가_DB_스키마에_있다():
    """저장할 곳이 없으면 save_output이 조용히 경고만 남기고 넘어간다."""
    import db

    assert "road_leg" in db.TABLES
    assert "road_leg" in db.SCHEMA
    for column in ("straight_km", "road_sec", "from_id", "to_id"):
        assert column in db.SCHEMA


# ── 요청 파라미터 (1.26.5) ────────────────────────────────────────────
#
# 1.26.4까지 startTime이 "201709121938"(2017년 저녁)로 **고정**돼 있어서
# 새벽 회차에도 퇴근 러시아워 교통량이 적용됐다. 배율이 1.53배로 과대추정됐고,
# 고친 뒤 1.32배가 됐다. 같은 일이 다시 생기면 안 된다.

def _capture_payload(module, monkeypatch):
    """실제로 보낸 payload를 잡아 둔다."""
    box = {}

    def _post(url, json=None, **kwargs):
        box["url"] = url
        box["payload"] = json
        return FakeResponse(200)

    monkeypatch.setattr(module.requests, "post", _post)
    return box


def test_출동_시각이_회차마다_다르다(monkeypatch):
    """`startTime`은 **그 시각의 교통량**을 정한다 — 회차마다 달라야 한다.

    searchOption이 교통최적이므로 고정값을 쓰면 모든 회차가 같은 교통 상황으로
    계산된다. 실측에서 새벽 회차가 20.5% 과대추정되고 있었다.
    """
    module = load_module()
    box = _capture_payload(module, monkeypatch)
    start, end, via = _args(3)

    seen = {}
    for duration in ("_05_10", "_10_15", "_15_20"):
        module.call_tmap_sequential(start, end, via,
                                    start_time=module.start_time_for(duration))
        seen[duration] = box["payload"]["startTime"]

    assert len(set(seen.values())) == 3, f"회차가 같은 시각을 쓴다: {seen}"
    assert seen["_05_10"][8:10] == "05", "출동 시각이 창의 첫 시각이 아니다"
    assert seen["_10_15"][8:10] == "10"
    assert seen["_15_20"][8:10] == "15"


def test_출동_날짜는_평일이다():
    """주말은 교통량이 다르다 — day_type을 안 주면(기본 weekday) 토·일이 나오면
    안 된다."""
    from datetime import datetime

    module = load_module()
    for day in range(1, 29):            # 2월 한 달을 훑는다
        stamp = module.start_time_for("_10_15", datetime(2026, 2, day, 9, 0))
        when = datetime.strptime(stamp, "%Y%m%d%H%M")
        assert when.weekday() < 5, f"{stamp}는 주말이다"


def test_휴일_지정하면_평일이_안_나온다():
    """`day_type='holiday'`면 토·일·공휴일만 나와야 한다 (1.26.158).

    휴일 도로 이동시간을 재려면 평일과 다른 교통량을 받아야 하는데, TMAP은
    미래 시각을 넣으면 그 요일·시간대의 전형적 패턴으로 답한다 — 그래서
    '다음 휴일'을 정확히 짚어야 한다.
    """
    from datetime import datetime

    from project_config import is_holiday

    module = load_module()
    for day in range(1, 29):
        stamp = module.start_time_for("_10_15", datetime(2026, 2, day, 9, 0),
                                      day_type="holiday")
        when = datetime.strptime(stamp, "%Y%m%d%H%M")
        assert is_holiday(when.date()), f"{stamp}는 휴일이 아니다"


def test_평일과_휴일은_같은_날을_안_가리킨다():
    """같은 기준일에서 평일 요청과 휴일 요청은 서로 다른 날짜를 만들어야 한다
    — 같은 날을 가리키면 두 day_type이 같은 값을 두 번 세는 셈이 된다."""
    from datetime import datetime

    module = load_module()
    when = datetime(2026, 9, 3, 9, 0)         # 목요일
    weekday_stamp = module.start_time_for("_10_15", when, day_type="weekday")
    holiday_stamp = module.start_time_for("_10_15", when, day_type="holiday")
    assert weekday_stamp[:8] != holiday_stamp[:8]


def test_모르는_회차는_예전_기본값으로_물러선다():
    """형식이 다른 값이 와도 죽지 않는다 — 지도는 그려져야 한다."""
    module = load_module()
    assert module.start_time_for("이상한값") == module.FALLBACK_START_TIME
    assert module.start_time_for(None) == module.FALLBACK_START_TIME


def test_차종과_경로_옵션이_설정을_따른다(monkeypatch):
    """`carType=4`(대형화물차)는 근거 없는 값이었다.

    타슈 재배치 차량은 소형 트럭·밴이고, 재배치는 요금이 아니라 **시간**이
    목적이므로 searchOption은 최단시간(2)이다.
    """
    module = load_module()
    box = _capture_payload(module, monkeypatch)
    start, end, via = _args(3)

    module.call_tmap_sequential(start, end, via)

    assert box["payload"]["carType"] == "1", "승용차가 아니다"
    assert box["payload"]["searchOption"] == "2", "최단시간이 아니다"


def test_속도는_보내지_않는다(monkeypatch):
    """**TMAP에는 평균 속력 파라미터가 없다.**

    실측 배율이 우리 가정(25 km/h)에 오염되지 않았다는 것이 이 측정의 값어치다.
    누군가 속도를 넣으려 하면 그 성질이 깨지므로 여기서 막는다.
    """
    module = load_module()
    box = _capture_payload(module, monkeypatch)
    start, end, via = _args(3)

    module.call_tmap_sequential(start, end, via)

    keys = {k.lower() for k in box["payload"]}
    assert not any("speed" in k for k in keys), \
        f"속도를 보내고 있다: {box['payload'].keys()}"


# ── 출발·도착 핀의 이름 없는 마커 (axe aria-command-name, 1.26.126) ──────
#
# Leaflet은 마커에 키보드 접근성으로 role="button"을 자동으로 붙이는데,
# folium.Icon(출발·도착 핀)의 아이콘은 AwesomeMarkers가 <div>로 그려서
# Leaflet의 alt 옵션이 못 붙는다(<img>에서만 먹는다 — 실측, Marker(alt=...)를
# 줘도 DOM에 안 나타났다). 방문 순서 원(DivIcon)은 안에 숫자가 그대로 보여
# 이름이 있으므로 겪지 않는다. 이미 붙여 둔 tooltip 글을 aria-label로 옮기는
# 스크립트를 make_vrp_map()이 심어 두는지 여기서 본다 — 실제로 브라우저에서
# 읽히는지는 axe-core로 따로 확인했다(문서 참고).

def test_출발_도착_핀에_이름을_붙이는_스크립트가_심긴다(tmp_path):
    """awesome-marker 핀은 글자 없는 아이콘뿐이라 이름이 비어 있었다.

    tooltip 글을 그대로 aria-label로 옮기면 화면에 보이는 것과 다른 말을
    지어내지 않으면서 이름이 생긴다.
    """
    main = load_main()
    # 도로 경로를 받은 척한다 — 직선이 섞이면 지도를 저장하지 않으므로(1.26.232)
    # 예전처럼 호출을 실패시키면 읽을 파일이 없다.
    main.call_tmap_chunked = lambda *a, **k: []
    main.merge_tmap_results = lambda geo: {"features": [], "elapsed_sec": [0, 60, 120]}
    main.now = "pytest-map-test"
    main.result_path = str(tmp_path / "map{duration} ({now}).html")

    pick_drop = pd.DataFrame([
        {"station_id": "ST0001", "lat": 36.36, "lon": 127.35, "station_name": "테스트대여소"},
    ])
    vrp_plan = pd.DataFrame([
        {"cluster": 1, "from_id": "DEPOT", "from_lat": 36.35, "from_lon": 127.30,
         "to_id": "ST0001", "to_lat": 36.36, "to_lon": 127.35, "action": "pick", "qty": 3},
        {"cluster": 1, "from_id": "ST0001", "from_lat": 36.36, "from_lon": 127.35,
         "to_id": "DEPOT", "to_lat": 36.35, "to_lon": 127.30, "action": "return", "qty": 0},
    ])
    depot = {"id": "DEPOT", "name": "테스트 차고지", "lat": 36.35, "lon": 127.30}

    main.make_vrp_map(depot, pick_drop, vrp_plan, "_test",
                      {"appKey": "fake"}, "http://fake")

    saved = Path(main.result_path.format(duration="_test", now=main.now))
    html = saved.read_text(encoding="utf-8")

    assert "window.addEventListener('load'" in html, \
        "마커보다 앞서 실행되면 eachLayer가 undefined를 읽는다(실측) — load를 기다려야 한다"
    assert "role') !== 'button'" in html
    assert "getTooltip" in html, "화면에 없는 말을 짓지 않고 이미 붙은 풍선 글을 그대로 쓴다"
    assert "el.textContent.trim()" in html, \
        "방문 순서 원(DivIcon)은 이미 숫자가 보여 이름이 있다 — 덮어쓰면 안 된다"


# ── 호출 도중 한도가 끊긴 회차 (1.26.232) ────────────────────────────────
#
# 1.26.222는 그리기 **전에** 예산·한도를 본다. 그런데 호출 도중 실제 429로 끊기면
# 남은 군집이 직선으로 그려진 채 새 지문을 받아 저장됐고, road_leg는 받은 군집만으로
# 범위째 갈아끼워졌다 — 2026-09-16 경로 지도를 되살리다 한 회차가 80행에서 41행으로
# 줄었다(백업으로 되돌림).

def _두_군집_계획():
    pick_drop = pd.DataFrame([
        {"station_id": f"ST000{i}", "lat": 36.30 + i / 100, "lon": 127.30 + i / 100,
         "station_name": f"대여소{i}"} for i in range(1, 5)])
    rows = []
    for cluster, ids in ((1, (1, 2)), (2, (3, 4))):
        for i, action in zip(ids, ("pick", "drop")):
            rows.append({"cluster": cluster, "to_id": f"ST000{i}",
                         "to_lat": 36.30 + i / 100, "to_lon": 127.30 + i / 100,
                         "action": action, "qty": 3})
    depot = {"id": "DEPOT", "name": "테스트 차고지", "lat": 36.30, "lon": 127.30}
    return depot, pick_drop, pd.DataFrame(rows)


def _군집2에서_한도가_끊긴다(main):
    def _chunked(start, end, via, **kwargs):
        if any(v["viaPointId"] == "ST0003" for v in via):
            raise main.TmapQuotaExceeded("쓸 수 있는 TMAP 엔드포인트가 없습니다")
        return []
    main.call_tmap_chunked = _chunked
    main.merge_tmap_results = lambda geo: {"features": [], "elapsed_sec": [0, 100, 250, 400]}


def _road_leg(label, duration):
    import db
    with db.session() as conn:
        return pd.read_sql(
            "SELECT cluster, leg, road_sec FROM road_leg WHERE run_label=? AND duration=?"
            " ORDER BY cluster, leg", conn, params=[label, duration])


def test_도중에_한도가_끊기면_지도를_저장하지_않고_옛_파일을_둔다(tmp_path):
    """직선이 섞인 지도가 새 지문을 받으면 `/maps`가 *최신*이라고 거짓말한다."""
    main = load_main()
    _군집2에서_한도가_끊긴다(main)
    main.now = f"pytest-partial-{os.getpid()}"
    main.result_path = str(tmp_path / "map{duration} ({now}).html")
    saved = Path(main.result_path.format(duration="_test", now=main.now))
    saved.write_text("옛 지도", encoding="utf-8")

    depot, pick_drop, vrp_plan = _두_군집_계획()
    straight = main.make_vrp_map(depot, pick_drop, vrp_plan, "_test", {}, None)

    assert straight == [2], "직선으로 낮춘 군집을 알리지 않는다"
    assert saved.read_text(encoding="utf-8") == "옛 지도", "직선이 섞인 지도로 덮어썼다"


def test_도중에_한도가_끊기면_받은_군집의_실측만_갈아끼운다(tmp_path):
    """🔴 못 받은 군집의 옛 실측이 사라지면 안 된다 — 같은 교통량으로 다시 잴 수 없다."""
    import db

    main = load_main()
    _군집2에서_한도가_끊긴다(main)
    main.now = f"pytest-partial-legs-{os.getpid()}"
    main.result_path = str(tmp_path / "map{duration} ({now}).html")
    old = pd.DataFrame([
        {"cluster": 1, "leg": 1, "road_sec": 999.0},
        {"cluster": 1, "leg": 5, "road_sec": 999.0},     # 이번에 없는 leg — 지워져야 한다
        {"cluster": 2, "leg": 1, "road_sec": 777.0},
        {"cluster": 2, "leg": 2, "road_sec": 777.0},
    ])
    db.save_output("road_leg", old, run_label=main.now, duration="_test")

    depot, pick_drop, vrp_plan = _두_군집_계획()
    main.make_vrp_map(depot, pick_drop, vrp_plan, "_test", {}, None)

    got = _road_leg(main.now, "_test")
    군집1 = got[got["cluster"] == 1]
    군집2 = got[got["cluster"] == 2]
    assert list(군집1["leg"]) == [1, 2] and set(군집1["road_sec"]) == {150.0}, \
        f"받은 군집을 새 실측으로 갈지 않았다:\n{군집1}"
    assert list(군집2["road_sec"]) == [777.0, 777.0], \
        f"못 받은 군집의 옛 실측을 지웠다:\n{군집2}"


def test_모든_군집을_받으면_지도를_저장하고_범위째_갈아끼운다(tmp_path):
    """반대쪽 — 다 받았으면 예전처럼 저장하고, 계획에서 빠진 군집의 옛 행도 치운다."""
    import db

    main = load_main()
    main.call_tmap_chunked = lambda *a, **k: []
    main.merge_tmap_results = lambda geo: {"features": [], "elapsed_sec": [0, 100, 250, 400]}
    main.now = f"pytest-full-legs-{os.getpid()}"
    main.result_path = str(tmp_path / "map{duration} ({now}).html")
    db.save_output("road_leg", pd.DataFrame([{"cluster": 9, "leg": 1, "road_sec": 1.0}]),
                   run_label=main.now, duration="_test")

    depot, pick_drop, vrp_plan = _두_군집_계획()
    assert main.make_vrp_map(depot, pick_drop, vrp_plan, "_test", {}, None) == []

    assert Path(main.result_path.format(duration="_test", now=main.now)).is_file()
    assert sorted(set(_road_leg(main.now, "_test")["cluster"])) == [1, 2]


def test_다시그리기는_step3가_저장하지_않았으면_옛_파일이_있어도_실패로_센다(monkeypatch, tmp_path):
    """예전에는 파일 존재만 봐서 옛 낡은 지도를 ✓로 세고 mtime까지 맞춰 줬다."""
    import subprocess
    import tools.redraw_maps as redraw_maps

    old = tmp_path / "vrp_map_test (라벨).html"
    old.write_text("옛 지도", encoding="utf-8")
    monkeypatch.setattr(redraw_maps, "ROUTE_MAP", str(tmp_path / "vrp_map{duration} ({now}).html"))
    out = ("[저장 안 함] _test: 군집 2개 중 1개(2)를 도로 경로로 받지 못해 ...\n"
           "TMAP 호출 3건 (예산 35건)\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 0, stdout=out, stderr=""))

    with pytest.raises(redraw_maps.RouteRedrawError) as err:
        redraw_maps.redraw_route("라벨", "_test", tmp_path / "없는후보.csv")
    assert err.value.calls == 3, "쓴 호출 수를 잃으면 예산 계산이 틀린다"


def test_전부_다시그리기는_운영_계획을_먼저_그리고_계획만도_고를_수_있다(monkeypatch, tmp_path, capsys):
    """2026-12-03: `--all --with-route`가 약 2,519건을 요구해, 파일 시각 순서대로면 하루 한도를 실험
    sweep 지도에 먼저 썼다. 계획을 앞에 두고(종류 안에서는 최신순 유지), `--plans-only`로 계획만 고른다."""
    import sys
    import tools.redraw_maps as redraw_maps

    found = [("sweep-12", "_05_10", tmp_path / "a.csv"), ("2026-11-10 12", "_05_10", tmp_path / "b.csv"),
             ("obs-1", "_10_15", tmp_path / "c.csv"), ("2026-11-09 23", "_05_10", tmp_path / "d.csv")]
    kinds = {"sweep-12": "experiment", "2026-11-10 12": "plan", "obs-1": "collect", "2026-11-09 23": "plan"}
    order = [row[0] for row in redraw_maps.plans_first(found, kinds)]
    assert order == ["2026-11-10 12", "2026-11-09 23", "sweep-12", "obs-1"], order
    assert [row[0] for row in redraw_maps.plans_first(found, {})] == [row[0] for row in found],         "종류를 모르면 예전 순서를 지켜야 한다"

    monkeypatch.setattr(redraw_maps, "available", lambda: found)
    monkeypatch.setattr(redraw_maps, "run_kinds", lambda: kinds)
    monkeypatch.setattr(sys, "argv", ["redraw_maps.py", "--all", "--plans-only", "--dry-run"])
    assert redraw_maps.main() == 0
    out = capsys.readouterr().out
    assert "2026-11-10 12 _05_10" in out and "sweep-12" not in out and "obs-1" not in out


# ---- 숫자 환경변수는 잘못된 값에서 변수 이름을 밝히고 멈춘다 (2026-12-02 점검) ----

@pytest.mark.parametrize("name, bad", [
    ("PBR_TMAP_MAX_CALLS", "abc"),
    ("PBR_TMAP_MAX_CALLS", "3.5"),
    ("PBR_TMAP_MAX_CALLS", ""),          # 비운 것과 안 준 것을 가른다(project_config._env_number 규약)
    ("PBR_TMAP_MAX_VIA", "많이"),
    ("PBR_TMAP_MAX_VIA", "12.5"),
])
def test_잘못된_숫자_환경변수는_변수_이름을_밝히고_멈춘다(monkeypatch, name, bad):
    """예전에는 `int(os.getenv(...))`라 `invalid literal for int() ...`만 나와 어느 변수가 잘못됐는지 알 수 없었다.
    `project_config.env_int()`가 이미 이 문구를 만든다. 둘 다 모듈을 불러오는 순간 읽으므로 import에서 멈춘다."""
    monkeypatch.setenv(name, bad)
    with pytest.raises(ValueError) as raised:
        load_module()
    assert name in str(raised.value), str(raised.value)
    assert "정수" in str(raised.value)


def test_올바른_숫자_환경변수는_그대로_읽는다(monkeypatch):
    monkeypatch.setenv("PBR_TMAP_MAX_CALLS", " 12 ")
    monkeypatch.setenv("PBR_TMAP_MAX_VIA", "7")
    module = load_module()
    assert module.MAX_CALLS == 12
    assert module.MAX_VIA == 7
    assert all(module._max_via(endpoint) == 7 for endpoint in module.ENDPOINTS)


def test_경유지_상한을_안_주거나_비우면_엔드포인트별_상한이다(monkeypatch):
    monkeypatch.delenv("PBR_TMAP_MAX_CALLS", raising=False)
    for value in (None, ""):
        if value is None:
            monkeypatch.delenv("PBR_TMAP_MAX_VIA", raising=False)
        else:
            monkeypatch.setenv("PBR_TMAP_MAX_VIA", value)
        module = load_module()
        assert module.MAX_CALLS == 35
        assert [module._max_via(e) for e in module.ENDPOINTS] == [30, 100, 200]
        assert module.MAX_VIA == 200
