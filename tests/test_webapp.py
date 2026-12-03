"""웹 대시보드 스모크 테스트.

라이브러리 업그레이드로 라우트가 통째로 깨지는 사고를 잡는 것이 목적이다.
(실제로 Starlette 1.x에서 TemplateResponse 시그니처가 바뀌어 전 페이지가
500이 된 적이 있다 — 버전관리 1.2.1)

산출물(data/)이 있든 없든 통과해야 하므로, 데이터에 의존하는 API는
"500이 아닐 것"까지만 검증한다.
"""
import re
import time
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import project_config
from project_config import DURATION_LABELS, DURATIONS, FLEET_SIZE, VEHICLES_PER_ROUND
from webapp import app as app_module
from webapp import jobs
from webapp.app import app


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.mark.parametrize("path", ["/", "/maps", "/data", "/api/docs"])
def test_pages_render(client, path):
    """주요 페이지가 200으로 렌더링된다(템플릿 시그니처 회귀 감지)."""
    res = client.get(path)
    assert res.status_code == 200, f"{path} -> {res.status_code}"


def test_index_has_run_form(client):
    res = client.get("/run")
    assert "계획 실행" in res.text
    assert 'action="/runs"' in res.text


def test_index_has_vehicle_count_fields(client):
    """차량 대수를 웹에서 조정할 수 있어야 한다(기본 21대 / 회차당 21대 — 1.19.1부터 보유 대수와 같다)."""
    res = client.get("/run")
    assert 'name="fleet_size"' in res.text
    assert 'name="vehicles_per_round"' in res.text
    assert f'value="{FLEET_SIZE}"' in res.text
    assert f'value="{VEHICLES_PER_ROUND}"' in res.text


def _capture_start(monkeypatch) -> list:
    """jobs.start_job을 가로채 실제 파이프라인 대신 인자만 받아 둔다."""
    captured = []

    def fake_start(args):
        captured.append(list(args))
        return jobs.Job(id="테스트작업", args=list(args))

    monkeypatch.setattr(jobs, "start_job", fake_start)
    return captured


def test_vehicle_counts_are_passed_to_pipeline(client, monkeypatch):
    """폼의 두 대수가 run_pipeline 인자로 전달된다."""
    captured = _capture_start(monkeypatch)
    res = client.post("/runs",
                      data={"fleet_size": "15", "vehicles_per_round": "6"},
                      follow_redirects=False)

    assert res.status_code == 303
    args = captured[0]
    assert args[args.index("--fleet-size") + 1] == "15"
    assert args[args.index("--vehicles-per-round") + 1] == "6"


def test_웹에서_띄운_실행은_계획으로_못박힌다(client, monkeypatch):
    """실행 화면에서 띄운 것은 **틀림없이 운영 계획**이므로 종류를 선언한다.

    선언하지 않으면 `runs.kind`가 NULL로 남고 화면이 라벨로 짐작하는데, 그
    짐작은 새 이름 규칙이 생길 때마다 틀린다 — `obs-cmp-1520`이 첫 화면
    헤드라인에 '마지막 계획'으로 올라온 것이 그 사고였다(1.26.107).
    파이프라인 자신은 계획인지 실험인지 알 수 없다. **띄우는 쪽만 안다.**
    """
    captured = _capture_start(monkeypatch)
    res = client.post("/runs", data={"now": "2026-09-04 09"}, follow_redirects=False)

    assert res.status_code == 303
    args = captured[0]
    assert args[args.index("--run-kind") + 1] == "plan", \
        "웹 실행이 종류를 선언하지 않으면 화면이 다시 짐작에 기댄다"


def _reject_start(monkeypatch) -> None:
    def fail(args):
        raise AssertionError("잘못된 입력으로 파이프라인이 실행되면 안 된다")

    monkeypatch.setattr(jobs, "start_job", fail)


@pytest.mark.parametrize("field", ["fleet_size", "vehicles_per_round"])
@pytest.mark.parametrize("value", ["0", "100", "열다섯", "3.5"])
def test_invalid_vehicle_count_is_rejected(client, monkeypatch, field, value):
    """범위를 벗어나거나 숫자가 아니면 파이프라인을 띄우지 않는다."""
    _reject_start(monkeypatch)
    res = client.post("/runs", data={field: value}, follow_redirects=False)

    assert res.status_code == 400
    assert "정수여야 합니다" in res.text


def test_per_round_over_fleet_is_rejected(client, monkeypatch):
    """회차당 투입 대수가 보유 대수보다 많으면 조용히 자르지 않고 되돌린다."""
    _reject_start(monkeypatch)
    res = client.post("/runs",
                      data={"fleet_size": "5", "vehicles_per_round": "10"},
                      follow_redirects=False)

    assert res.status_code == 400
    assert "보유 차량 대수" in res.text


@pytest.mark.parametrize("label", [
    "2026-09-21 14:00",     # ':' → NTFS 대체 스트림, 0바이트 파일이 조용히 남는다
    "2026/09/21",           # '/' → 폴더로 읽혀 저장에서 OSError
    "../탈출",              # 경로 위로 나간다
    "이름\t탭",             # 제어 문자
    "가" * 81,              # 너무 길다
])
def test_파일명이_될_수_없는_실행_이름은_폼에서_거른다(client, monkeypatch, label):
    """실행 이름은 모든 단계의 파일명에 박힌다 (1.26.262).

    검사가 없어서 `2026-09-21 14:00`을 적으면 API 수집을 다 마친 뒤
    `후보_05_10 (2026-09-21 14`라는 0바이트 파일이 생기고 다음 단계가
    `.csv`를 못 찾았다 — 로그를 읽어야만 원인을 알 수 있는 실패다.
    """
    _reject_start(monkeypatch)
    res = client.post("/runs", data={"now": label}, follow_redirects=False)

    assert res.status_code == 400
    assert "실행 이름" in res.text


def test_보통의_실행_이름은_통과한다(client, monkeypatch):
    """공백·하이픈·한글·괄호는 실제로 써 온 이름이다 — 막으면 안 된다."""
    captured = _capture_start(monkeypatch)
    for label in ["2026-09-21 14", "260813 휴일", "obs-cmp-1520", "실측(재)"]:
        res = client.post("/runs", data={"now": label}, follow_redirects=False)
        assert res.status_code == 303, f"{label!r}가 거절됐다: {res.text[:200]}"
        args = captured[-1]
        assert args[args.index("--now") + 1] == label


def test_잘못된_쿼리값도_사람에게는_화면으로_답한다(client):
    """`/vehicles?page=abc`가 날 JSON을 띄우고 있었다 (1.26.262).

    1.26.107이 404·400을 화면으로 돌렸는데 형 검증 오류(422)는 빠져 있었다.
    규칙은 같다 — 브라우저 주소창(text/html)은 화면, fetch·API는 JSON.
    """
    page = client.get("/vehicles?page=abc", headers={"accept": "text/html,*/*"})
    assert page.status_code == 422
    assert page.headers["content-type"].startswith("text/html")
    assert "page" in page.text and "읽지 못했습니다" in page.text
    assert '"int_parsing"' not in page.text, "날 JSON이 화면에 그대로 찍힌다"

    api = client.get("/api/weather?refresh=x", headers={"accept": "*/*"})
    assert api.status_code == 422
    assert api.headers["content-type"].startswith("application/json")
    assert api.json()["detail"][0]["loc"] == ["query", "refresh"]


def test_원천_CSV가_없으면_폼에서_거른다(client, monkeypatch):
    """원천 CSV는 그 기간이 DB에 없을 때만 읽히는데, 없으면 step0가 수집을 다
    마친 뒤에야 죽었다 (1.26.264). 실행 이름과 같은 부류다."""
    from webapp import store

    _reject_start(monkeypatch)
    monkeypatch.setattr(store, "periods_with_rentals", lambda: frozenset())
    res = client.post("/runs", data={"now": "2026-09-21 14", "period": "25년 11월",
                                     "raw_file": "data/raw_data/없는파일.csv"},
                      follow_redirects=False)
    assert res.status_code == 400
    assert "원천 대여 이력 CSV가 없습니다" in res.text


def test_기간이_DB에_있으면_원천_CSV를_검사하지_않는다(client, monkeypatch):
    """DB에 있는 기간이면 그 칸은 아예 안 쓰인다(db.read_rental_source) — 없는 파일이어도 막지 않는다."""
    from webapp import store

    captured = _capture_start(monkeypatch)
    monkeypatch.setattr(store, "periods_with_rentals", lambda: frozenset({"25년 11월"}))
    res = client.post("/runs", data={"now": "2026-09-21 14", "period": "25년 11월",
                                     "raw_file": "data/raw_data/없는파일.csv"},
                      follow_redirects=False)
    assert res.status_code == 303, res.text[:200]
    assert captured, "실행이 떠야 한다"


@pytest.mark.parametrize("raw", [
    "//attacker.invalid/share/x.csv",            # 슬래시 UNC
    "\\\\attacker.invalid\\share\\x.csv",        # 역슬래시 UNC
    "C:\\Windows\\win.ini",                      # 드라이브 문자
    "/etc/passwd",                               # 맨 앞 슬래시
    "\\x.csv",                                   # 맨 앞 역슬래시
    "data/../../밖.csv",                         # 위 폴더 성분
    "data\\raw_data\\..\\..\\밖.csv",            # 역슬래시 위 폴더 성분
])
def test_원천_CSV는_파일_시스템에_닿기_전에_절대_경로를_거른다(client, monkeypatch, raw):
    """원천 CSV 칸의 `//호스트/공유/x.csv`는 `PROJECT_ROOT / …`가 UNC 절대 경로가 되고, 윈도우에서 `is_file()`이
    그 원격 경로를 열어 서버 PC가 바깥 SMB 서버에 접속한다(NTLM 해시 유출, 2026-12-02 점검). 이 경로들은
    `is_file()` 앞에서 400이어야 한다 — 위험한 경로로 `Path.is_file`이 **불리지도 않아야** 한다."""
    import pathlib

    from webapp import store

    _reject_start(monkeypatch)
    monkeypatch.setattr(store, "periods_with_rentals", lambda: frozenset())
    touched: list[str] = []
    real_is_file = pathlib.Path.is_file

    def spy(self, *a, **k):
        touched.append(str(self))
        return False                     # 네트워크에 닿지 않는다

    monkeypatch.setattr(pathlib.Path, "is_file", spy)
    res = client.post("/runs", data={"now": "2026-09-21 14", "period": "25년 11월",
                                     "raw_file": raw}, follow_redirects=False)
    monkeypatch.setattr(pathlib.Path, "is_file", real_is_file)
    assert res.status_code == 400, res.text[:200]
    assert "프로젝트 폴더 안의 상대 경로" in res.text
    assert not [p for p in touched if "attacker" in p or p.startswith(("\\\\", "//"))
                or "passwd" in p or "win.ini" in p or ".." in p], touched


def test_원천_CSV_검사보다_기간_검증이_먼저다(client, monkeypatch):
    """기간이 틀린 요청은 원천 CSV 경로가 무엇이든 파일을 열기 전에 기간 문제로 돌려보낸다(2026-12-02 점검).
    UNC 경로 + 틀린 기간이어도 `is_file()`은 불리지 않는다."""
    import pathlib

    _reject_start(monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(pathlib.Path, "is_file", lambda self, *a, **k: calls.append(str(self)) or False)
    res = client.post("/runs", data={"now": "2026-09-21 14", "period": "이상한기간",
                                     "raw_file": "//attacker.invalid/share/x.csv"},
                      follow_redirects=False)
    assert res.status_code == 400
    assert "25년 11월" in res.text and "표기" in res.text
    assert not any("attacker" in c for c in calls), calls


def test_원천_CSV는_프로젝트_폴더_안_상대_경로를_그대로_받는다(client, monkeypatch):
    """거름이 정상 경로를 막지 않는다: 폼 기본값(`data/raw_data/…`)과 하위 폴더 상대 경로는 통과한다."""
    from webapp import store

    captured = _capture_start(monkeypatch)
    monkeypatch.setattr(store, "periods_with_rentals", lambda: frozenset({"25년 11월"}))
    for raw in (project_config.DEFAULT_RAW_FILE, "data/raw_data/하위 폴더/a.csv", "data\\raw_data\\b.csv"):
        res = client.post("/runs", data={"now": "2026-09-21 14", "period": "25년 11월", "raw_file": raw},
                          follow_redirects=False)
        assert res.status_code == 303, (raw, res.text[:200])
    assert len(captured) == 3


def test_처리_안_된_예외도_사람에게는_화면으로_답한다(monkeypatch):
    """404·422는 화면이었는데 예상 못 한 예외는 영어 한 줄 'Internal Server Error'였다 (1.26.264)."""
    from fastapi.testclient import TestClient

    from webapp import store
    from webapp.app import app

    def boom(*a, **k):
        raise RuntimeError("일부러 낸 오류")

    monkeypatch.setattr(store, "kpi", boom)
    with TestClient(app, raise_server_exceptions=False) as c:
        page = c.get("/kpi", headers={"accept": "text/html,*/*"})
        assert page.status_code == 500
        assert page.headers["content-type"].startswith("text/html")
        assert "문제가 생겼습니다" in page.text and "RuntimeError" in page.text
        assert "Internal Server Error" not in page.text

        api = c.get("/api/kpi", headers={"accept": "*/*"})
        assert api.status_code == 500
        assert api.json()["detail"].startswith("서버 오류")


def test_화면_HTML은_gzip을_요청하면_압축해서_보낸다(client):
    """화면 HTML이 170~610KB인데 압축이 없었다(2026-12-02 점검, gzip이면 4~7배 줄어든다).
    `Accept-Encoding: gzip`이면 `Content-Encoding: gzip`, 안 요청하면 그대로, 1KB 미만은 압축하지 않는다.
    진행 상황 화면은 폴링(JSON)이라 버퍼링 문제가 없다(스트리밍 응답이 없다)."""
    big = client.get("/guide", headers={"accept": "text/html", "accept-encoding": "gzip"})
    assert big.status_code == 200
    assert big.headers.get("content-encoding") == "gzip"
    assert "Accept-Encoding" in big.headers.get("vary", "")
    assert "사용 안내" in big.text, "압축을 풀면 같은 화면이어야 한다"

    plain = client.get("/guide", headers={"accept": "text/html", "accept-encoding": "identity"})
    assert "content-encoding" not in plain.headers
    assert plain.text == big.text, "압축 여부와 상관없이 본문은 같아야 한다"

    small = client.get("/favicon.ico", headers={"accept-encoding": "gzip"})
    assert "content-encoding" not in small.headers, "1KB 미만은 압축하지 않는다"


def test_열람_전용_500_화면은_예외_이름만_보인다(monkeypatch):
    """500 화면이 예외 문구 300자를 그대로 내서, 인터넷에 열린 열람 서버가 파일 경로·SQL 같은 내부 값을
    방문자에게 보였다(2026-12-02 점검). `PBR_READONLY=1`이면 이름만, 평소(로컬)는 문구까지 그대로다."""
    from fastapi.testclient import TestClient

    from webapp import store
    from webapp.app import app

    def boom(*a, **k):
        raise RuntimeError("C:\\비밀\\폴더\\data.db: no such table: secret_table")

    monkeypatch.setattr(store, "kpi", boom)
    html = {"accept": "text/html,*/*"}
    with TestClient(app, raise_server_exceptions=False) as c:
        monkeypatch.setenv("PBR_READONLY", "1")
        page = c.get("/kpi", headers=html)
        assert page.status_code == 500
        assert "RuntimeError" in page.text, "예외 이름은 보여야 운영자가 서버 로그를 찾는다"
        assert "secret_table" not in page.text and "비밀" not in page.text
        assert "서버 로그에 자세한 내용이 있습니다" in page.text

        monkeypatch.delenv("PBR_READONLY", raising=False)
        local = c.get("/kpi", headers=html)
        assert local.status_code == 500
        assert "RuntimeError: C:" in local.text and "secret_table" in local.text   # 평소는 그대로


def test_순회_도구가_임시_DB에서도_돈다():
    """`tools/crawl_webapp.py`는 실데이터용이지만, 도구 자체가 깨지지 않았는지는 여기서 본다 (1.26.264).

    임시 DB(비어 있음)에서는 문제가 0이어야 한다 — 빈 상태의 화면이 `None`을
    흘리면 여기서 걸린다.
    """
    import importlib

    crawl = importlib.import_module("tools.crawl_webapp")
    assert crawl.main(["--show", "5"]) == 0


@pytest.mark.parametrize("path", ["/data", "/maps", "/kpi", "/vehicles"])
def test_data_tables_are_sortable(client, path):
    """표가 있는 화면은 열 정렬을 켠다.

    정렬은 base.html의 공용 스크립트가 `table[data-sortable]`을 찾아 거는 방식이라,
    템플릿에서 속성이 빠지면 조용히 기능만 사라진다.

    `/`는 뺐다(1.26.408) — 홈 화면(`home.html`)에서 표를 걷은 뒤로 이 시험은 **어디서나
    늘 건너뛰는** 빈 매개변수였다(CI에서도 이 PC에서도).
    """
    html = client.get(path).text
    body = html.split("</style>", 1)[1]      # CSS 안의 선택자는 세지 않는다
    if "<table" not in body:
        # 산출물이 없는 환경(빈 DB·빈 data/)에서는 표 자체가 안 그려진다.
        # ⚠️ `/kpi`는 **자료를 심어** 따로 검사한다 — 아래
        # `test_kpi_table_is_sortable_when_there_are_runs`. 이 건너뛰기에만
        # 기대면 그 화면은 어디서도 검사되지 않는다(실제로 그랬다, 1.26.124).
        pytest.skip(f"{path}에 아직 표가 없다")
    assert "data-sortable" in body, f"{path}의 표에 정렬이 안 걸려 있다"


def test_kpi_table_is_sortable_when_there_are_runs(client, monkeypatch):
    """`/kpi`는 실행이 없으면 표가 없어 위 검사가 **늘 건너뛴다.**

    로컬에서도 CI에서도 건너뛰었으므로, *"속성이 빠지면 조용히 기능만 사라진다"* 는
    그 보호가 이 화면에는 없었다. 자료를 심어 표가 그려지는 상태로 만들어 잰다.
    """
    import pandas as pd

    import db
    from webapp import store

    # 열을 손으로 나열하지 않는다 — 지표가 늘면 그 목록이 낡고, 라우트는
    # `stations` 같은 열이 없으면 KeyError로 죽는다(실제로 겪었다).
    row = {field: 1.0 for field in db.KPI_FIELDS}
    row.update({"run_label": "2026-08-24 17", "duration": "_05_10",
                "computed_at": "2026-08-24 17:12:14"})
    monkeypatch.setattr(store, "kpi", lambda *a, **k: pd.DataFrame([row]))

    body = client.get("/kpi").text.split("</style>", 1)[1]

    assert "<table" in body, "자료를 심었는데도 표가 없다 — 이 검사가 다시 공허해졌다"
    assert 'id="kpi-runs-table"' in body, "실행 목록 표가 그려지지 않았다"
    assert "data-sortable" in body, "/kpi의 표에 정렬이 안 걸려 있다"


def test_grouped_output_table_is_not_sortable(client):
    """분류 이름이 첫 행에만 붙는 표에는 정렬을 걸면 안 된다.

    행을 흩으면 분류 이름 없는 행만 남는다(쪽 넘기기에서 덩어리를 나눈 것과 같은 이유).
    """
    html = client.get("/run").text
    latest = html[html.index("최신 산출물"):html.index("저장된 실행")]

    # ⚠️ 이 검사는 **실제 산출물이 있어야** 성립한다. 산출물이 하나도 없으면
    #    화면이 "아직 산출물이 없습니다"만 그리므로 표 자체가 없다 —
    #    그때 실패로 보고하면 *자료가 없는 것*을 *회귀*로 잘못 읽는다
    #    (1.26.141에서 `PBR_DATA_ROOT` 격리를 켜자 실제로 그랬다).
    if "아직 산출물이 없습니다" in latest:
        pytest.skip("산출물이 없어 최신 산출물 표가 그려지지 않았다")

    assert "data-page-item" in latest, "최신 산출물 표를 못 찾았다 — 테스트가 낡았다"
    assert "data-sortable" not in latest, "분류 묶음 표에 정렬이 걸렸다"


def test_index_offers_only_periods_we_have(client, monkeypatch, tmp_path):
    """순수요 기간은 계산해 둔 달만 고르게 한다 — 없는 달은 step0에서 멈춘다."""
    for label in ("25년 11월", "26년 03월"):
        (tmp_path / f"st_net_daily ({label}).csv").write_text("x", encoding="utf-8")
    monkeypatch.setattr(project_config, "NET_DEMAND_DIR", tmp_path)

    html = client.get("/run").text
    assert 'name="period"' in html and "<select" in html
    assert 'value="26년 03월"' in html, "가진 달이 목록에 없다"
    assert 'value="25년 12월"' not in html, "없는 달이 목록에 있다"


def _freeze_clock(monkeypatch, when):
    from webapp import app as webapp_app

    monkeypatch.setattr(webapp_app, "_clock", lambda: when)


def test_실행_폼은_시간대를_고르게_하지_않는다(client, monkeypatch):
    """2026-10-18 사용자 결정(*"자동으로 하자"*): 재고는 한 장만 받고 고른 회차 전부의 목표를 그 한 장으로
    셌다. 체크박스를 걷고, 재고 시각으로 정한 회차를 글로 보인다."""
    from datetime import datetime

    import project_config

    monkeypatch.setattr(project_config, "DEPART_LEAD_MINUTES", 30)
    _freeze_clock(monkeypatch, datetime(2026, 10, 18, 23, 11))
    html = client.get("/run").text
    assert 'name="duration"' not in html, "시간대를 고르는 칸이 남았다"
    assert "20~24시" in html and "지금(23:11) 받는 재고로 세웁니다" in html


def test_회차는_지금_시각으로_정해_넘긴다(client, monkeypatch):
    """폼이 `duration`을 보내도 받지 않는다. 예전 화면을 띄워 둔 채 누른 요청도 지금 회차로 선다."""
    from datetime import datetime

    import project_config

    monkeypatch.setattr(project_config, "DEPART_LEAD_MINUTES", 30)
    # 1.26.410부터 밤은 `_20_24` · `_00_05` 둘이다(23:31부터는 출발 23:30의 새벽 회차)
    for clock, expected in (((23, 11), "_20_24"), ((23, 31), "_00_05"), ((4, 30), "_05_10"),
                            ((4, 29), "_00_05")):
        _freeze_clock(monkeypatch, datetime(2026, 10, 18, *clock))
        captured = _capture_start(monkeypatch)
        res = client.post("/runs", data={"duration": ["_15_20", "_05_10"]}, follow_redirects=False)
        assert res.status_code == 303
        args = captured[0]
        assert args.count("--duration") == 1
        assert args[args.index("--duration") + 1] == expected, clock


def test_API_수집_생략이면_물려받는_재고의_시각으로_정한다(client, monkeypatch):
    """23시에 눌러도 물려받는 재고가 14:40 것이면 15:10이 드는 15~20시를 세운다. 고르는 규칙은
    `run_pipeline.stock_source`(파이프라인이 실제로 물려받는 것) 한 벌이다."""
    from datetime import datetime

    import project_config
    from webapp import store

    monkeypatch.setattr(project_config, "DEPART_LEAD_MINUTES", 30)
    _freeze_clock(monkeypatch, datetime(2026, 10, 18, 23, 11))
    asked = []

    def inherited(label):
        asked.append(label)
        return {"label": "2026-10-18 14", "at": datetime(2026, 10, 18, 14, 40)}

    monkeypatch.setattr(store, "inherited_stock", inherited)
    captured = _capture_start(monkeypatch)
    res = client.post("/runs", data={"now": "2026-10-18 23", "skip_api": "1"}, follow_redirects=False)
    assert res.status_code == 303
    args = captured[0]
    assert args[args.index("--duration") + 1] == "_15_20"
    assert asked == ["2026-10-18 23"], "실행 이름으로 물려받을 재고를 골라야 한다"
    html = client.get("/run").text
    assert "물려받는 재고(2026-10-18 14, 14:40 수집)로 세웁니다" in html


def test_물려받는_재고가_경계를_넘으면_실행_폼이_지금_재고를_권한다(client, monkeypatch):
    """EXPERIMENTS 65 · 66장(1.26.439 · 442): 경계(1시간 30분)가 지난 재고로 세운 계획은 출발 때 다시 세운 계획보다
    덜 배송했다. 'API 수집 생략'은 그런 재고를 물려받는데, 폼은 수집 시각만 적어 몇 시간 묵었는지는 읽는 사람이 셈해야 했다."""
    from datetime import datetime
    from html import unescape

    from webapp import store

    _freeze_clock(monkeypatch, datetime(2026, 10, 18, 23, 11))
    monkeypatch.setattr(store, "inherited_stock",
                        lambda label: {"label": "2026-10-18 14", "at": datetime(2026, 10, 18, 14, 40)})
    html = unescape(client.get("/run").text)
    assert "8시간 31분 전 받은 재고입니다. 지금 재고로 세우려면 'API 수집 생략'을 끄세요." in html

    monkeypatch.setattr(store, "inherited_stock",
                        lambda label: {"label": "2026-10-18 22", "at": datetime(2026, 10, 18, 22, 0)})
    html = unescape(client.get("/run").text)
    assert "물려받는 재고(2026-10-18 22, 22:00 수집)로 세웁니다" in html
    assert "받은 재고입니다" not in html, "1시간 11분 된(경계 1시간 30분이 안 된) 재고에 다시 받으라고 했다"


def test_물려받을_재고가_없으면_띄우기_전에_말한다(client, monkeypatch):
    from webapp import store

    monkeypatch.setattr(store, "inherited_stock", lambda label: None)
    _reject_start(monkeypatch)
    res = client.post("/runs", data={"skip_api": "1"}, follow_redirects=False)
    assert res.status_code == 400
    assert "물려받을 재고가 없습니다" in res.text


def test_이름을_비우면_파이프라인이_쓸_라벨로_재고를_고르고_넘긴다(client, monkeypatch):
    """1.26.382부터 파이프라인은 `--now`가 없으면 지금 시각을 라벨로 쓰는데, 폼은 그대로
    `DEFAULT_NOW`로 돈다고 보고 물려받을 재고를 **그 라벨**로 골랐다 — 회차는 08-23 재고로,
    계획은 다른 재고로 섰다(1.26.408). 같은 시계로 라벨을 정해 회차 고르기와 파이프라인에 함께 준다."""
    from datetime import datetime

    from webapp import store

    _freeze_clock(monkeypatch, datetime(2026, 11, 5, 14, 7))
    asked = []

    def inherited(label):
        asked.append(label)
        return {"label": "2026-11-05 13", "at": datetime(2026, 11, 5, 13, 50)}

    monkeypatch.setattr(store, "inherited_stock", inherited)
    captured = _capture_start(monkeypatch)
    res = client.post("/runs", data={"skip_api": "1"}, follow_redirects=False)
    assert res.status_code == 303
    args = captured[0]
    assert args[args.index("--now") + 1] == "2026-11-05 14", "파이프라인과 같은 라벨을 넘기지 않는다"
    assert asked == ["2026-11-05 14"], f"파이프라인이 쓰지 않을 라벨로 재고를 골랐다: {asked}"


@pytest.mark.parametrize("headers, blocked", [
    ({"Origin": "http://evil.example"}, True),
    ({"Origin": "null"}, True),                                  # 샌드박스 iframe · data: 주소
    ({"Referer": "http://evil.example/page"}, True),            # Origin이 없으면 Referer
    ({"Origin": "http://testserver"}, False),                   # 이 화면에서 보낸 것
    ({"Referer": "http://testserver/run"}, False),
    ({}, False),                                                # curl · 테스트 — 브라우저가 아니다
])
def test_쓰기_요청은_다른_사이트에서_온_것을_받지_않는다(client, monkeypatch, headers, blocked):
    """운영자가 연 바깥 웹페이지가 폼을 자동 제출하면 최신 계획이 실험으로 바뀌었다(재현: Origin
    `evil.example` → 303). 0.0.0.0 · 무인증은 같은 네트워크 사람을 믿는 것이지 바깥 페이지까지는
    아니다(1.26.409, 사용자 결정 "출처 검사해라")."""
    from webapp import store

    changed = []
    monkeypatch.setattr(store, "set_run_kind", lambda label, kind: changed.append((label, kind)) or True,
                        raising=False)
    res = client.post("/runs/R1/kind", data={"kind": "experiment"}, headers=headers,
                      follow_redirects=False)
    if blocked:
        assert res.status_code == 403, f"{headers}에서 온 쓰기를 받았다"
        assert changed == []
    else:
        assert res.status_code != 403, f"{headers}를 다른 사이트로 잘못 봤다"


def test_읽기_요청은_출처를_보지_않는다(client):
    """링크를 눌러 들어오는 GET은 늘 다른 출처의 Referer를 단다 — 막으면 외부 링크로 못 들어온다."""
    res = client.get("/run", headers={"Origin": "http://evil.example", "Referer": "http://evil.example/"})
    assert res.status_code == 200


def test_실행_이름이_대시로_시작하면_폼에서_거른다(client, monkeypatch):
    """`["--now", "-테스트"]`는 argparse가 옵션으로 읽어 파이프라인이 곧바로 죽고 까닭은
    로그에만 남았다(1.26.408)."""
    _reject_start(monkeypatch)
    res = client.post("/runs", data={"now": "-테스트"}, follow_redirects=False)
    assert res.status_code == 400
    assert "로 시작할 수 없습니다" in res.text


def test_missing_period_is_rejected(client, monkeypatch, tmp_path):
    """계산해 둔 순수요가 없는 달로는 실행하지 않는다."""
    (tmp_path / "st_net_daily (25년 11월).csv").write_text("x", encoding="utf-8")
    monkeypatch.setattr(project_config, "NET_DEMAND_DIR", tmp_path)
    _reject_start(monkeypatch)

    res = client.post("/runs", data={"period": "25년 12월"}, follow_redirects=False)

    assert res.status_code == 400
    assert "순수요가 없습니다" in res.text


def test_index_has_day_type_select(client):
    """평일/휴일을 웹에서 고를 수 있어야 한다(기본은 오늘로 자동 판정)."""
    res = client.get("/run")
    assert 'name="day_type"' in res.text
    assert "평일" in res.text and "휴일" in res.text
    assert 'value="auto"' in res.text


def test_day_type_is_passed_to_pipeline(client, monkeypatch):
    """폼의 요일 구분이 run_pipeline의 --day-type으로 전달된다."""
    captured = _capture_start(monkeypatch)
    res = client.post("/runs", data={"day_type": "holiday"}, follow_redirects=False)

    assert res.status_code == 303
    args = captured[0]
    assert args[args.index("--day-type") + 1] == "holiday"


def test_invalid_day_type_is_rejected(client, monkeypatch):
    """평일/휴일 외의 값은 파이프라인을 띄우기 전에 거른다 ('all'을 포함해서)."""
    _reject_start(monkeypatch)
    res = client.post("/runs", data={"day_type": "all"}, follow_redirects=False)

    assert res.status_code == 400
    assert "요일 구분" in res.text


def test_pipeline_runs_unbuffered_so_progress_is_live(monkeypatch, tmp_path):
    """진행 표시가 실시간이어야 한다.

    출력을 파일로 넘기면 파이썬이 블록 버퍼링을 해서, run_pipeline이 찍는
    '[3/11] 실행:'이 몇 KB씩 몰려 나온다 — 3초마다 새로고침하는 화면이
    늘 실제보다 뒤처져 보인다.
    """
    captured = {}

    class FakeProc:
        def wait(self):
            return 0

    def fake_popen(command, **kwargs):
        captured.update(kwargs)
        return FakeProc()

    monkeypatch.setattr(jobs, "LOG_DIR", tmp_path)
    monkeypatch.setattr(jobs.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(jobs, "_save_registry", lambda: None)
    jobs.start_job([])

    env = captured["env"]
    assert env["PYTHONUNBUFFERED"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8", "로그의 '—' 한 글자에 단계가 죽는다"


def _가짜_로그(단계: dict) -> str:
    """run_pipeline이 찍는 단계별 소요 표를 흉내 낸다."""
    줄 = [f"       {초:.1f}초  pipeline\\{이름}" for 이름, 초 in 단계.items()]
    return ("=== 단계별 소요 시간 ===\n" + "\n".join(줄)
            + "\n         합계     1분 0초  (11단계, 시간대 _05_10)\n")


def test_예상_계수는_성공한_실행의_중앙값이다(monkeypatch, tmp_path):
    """평균이 아닌 이유: 중간에 오래 멈췄던 한 건이 평균을 통째로 끌어올린다.

    실패·중단된 실행과 **단계별 표가 없는 실행**은 표본에서 뺀다.
    """
    def job(job_id, status, 군집초):
        j = jobs.Job(id=job_id, status=status,
                     args=["--duration", "_05_10"],
                     started_at="2026-08-24 10:00:00",
                     finished_at="2026-08-24 10:02:00")
        (tmp_path / f"run_{job_id}.log").write_text(_가짜_로그({
            "step0_collect\\tashu_api.py": 10.0,
            "step0_collect\\raw_to_net.py": 5.0,
            "step1_cluster\\top_st_clustering.py": 군집초,
        }), encoding="utf-8")
        return j

    monkeypatch.setattr(jobs, "LOG_DIR", tmp_path)
    samples = [job("3", "success", 20.0), job("2", "success", 60.0),
               job("1", "success", 40.0), job("0", "failed", 999.0)]
    monkeypatch.setattr(jobs, "list_jobs", lambda: samples)

    model = jobs.estimate_model()
    assert model["시간대당"] == 40.0, "중앙값이 아니다(평균이면 40이 아니라 40… 이어도 실패한다)"
    assert model["수집"] == 10.0 and model["전처리"] == 5.0
    assert model["표본"] == 3, "실패한 실행이 표본에 들었다"

    monkeypatch.setattr(jobs, "list_jobs", lambda: [])
    assert jobs.estimate_model() is None, "기록이 없으면 지어내지 않는다"
    assert jobs.estimate_seconds(None, 2) is None


def test_예상은_고른_시간대_수만큼_늘어난다(monkeypatch, tmp_path):
    """🔴 **이것이 예전 안내가 통째로 빠뜨린 것이다**(1.26.214).

    기록된 실행이 전부 시간대 하나짜리라, 네 개를 고른 사람에게도 하나짜리
    숫자를 보여 주고 있었다. 실측(2026-09-14)으로 확인한 대로 늘어나는 것은
    `duration_list()`를 도는 단계뿐이고 수집·전처리는 한 번만 든다 —
    시간대 둘을 계수로 예측하면 69초였고 실제도 69초였다.
    """
    model = {"수집": 18.0, "전처리": 12.0, "시간대당": 86.0, "표본": 3}

    하나 = jobs.estimate_seconds(model, 1)
    넷 = jobs.estimate_seconds(model, 4)
    assert 하나 == 116.0
    assert 넷 == 116.0 + 86.0 * 3, "시간대를 더 골라도 예상이 그대로다"

    # 'API 수집 생략'을 켜면 수집 몫만 빠진다 — 시간대당 몫은 그대로다.
    assert jobs.estimate_seconds(model, 1, skip_api=True) == 98.0
    assert jobs.estimate_seconds(model, 0) is None, "고른 것이 없으면 셈하지 않는다"


def test_시간대마다_되풀이되는_단계_목록이_코드와_맞는다():
    """🔴 예상은 이 목록이 맞다는 전제 위에 선다 — 틀리면 **조용히** 빗나간다.

    시간대마다 되풀이되는 단계는 `duration_list()`를 부르는 단계다. 단계가
    늘거나 루프가 사라져도 화면은 아무 말 없이 옛 비율로 계산한다. 여기서
    실제 소스와 대조해 그 침묵을 막는다.
    """
    import run_pipeline

    루프도는것 = set()
    for scripts in run_pipeline.STAGES.values():
        for path in scripts:
            full = Path(__file__).resolve().parents[1] / path
            if not full.is_file():
                continue
            key = f"{path.parent.name}/{path.name}"
            if "duration_list" in full.read_text(encoding="utf-8"):
                루프도는것.add(key)

    assert 루프도는것 == set(jobs.DURATION_SCALED), (
        f"예상 계수의 단계 목록이 코드와 다르다: "
        f"코드에만 {루프도는것 - set(jobs.DURATION_SCALED)}, "
        f"목록에만 {set(jobs.DURATION_SCALED) - 루프도는것}")

    # 'API 수집 생략'이 걷어 내는 단계도 실행기와 같아야 한다.
    걷히는것 = {f"{p.parent.name}/{p.name}"
             for key in ("fetch", "api") for p in run_pipeline.STAGES[key]}
    assert 걷히는것 == set(jobs.API_STAGE)

    # 'EDA 생략'이 걷어 내는 단계도 같아야 한다(1.26.294) — 갈리면 EDA 몫이
    # 전처리로 새어 **켠 실행 하나가 전처리를 30배로** 부풀린다.
    eda = {f"{p.parent.name}/{p.name}" for p in run_pipeline.STAGES["eda"]}
    assert eda == set(jobs.EDA_STAGE)
    # 걷어 낸 단계는 실행기에 없어야 한다 — 다시 넣었는데 여기 남아 있으면 그 시간이 말없이 버려진다.
    모든단계 = {f"{p.parent.name}/{p.name}" for 묶음 in run_pipeline.STAGES.values() for p in 묶음}
    assert not (모든단계 & set(jobs.RETIRED_STAGE))


def test_감시_스레드가_사용자의_실행_이력에_쓰지_않는다(monkeypatch):
    """테스트가 사용자 데이터를 건드리면 안 된다 (1.26.149).

    🔴 실제로 샜다. `start_job()`이 띄우는 감시 스레드는 **테스트보다 오래
    산다** — monkeypatch가 `_save_registry`를 원복한 뒤 그 스레드가 깨어나
    *진짜* 함수를 부르고, 사용자의 `data/webapp/runs.json`에 인자도 로그도 없는
    0초짜리 가짜 작업이 박힌다. 실측으로 기록 15건 중 **11건이 가짜**였고,
    그것이 예상 소요를 0으로 만들어 화면 안내까지 망가뜨렸다.

    여기서 지키는 것은 **격리가 실제로 걸려 있는가**다 — `conftest.py`의
    `isolate_job_registry`가 경로를 tmp로 돌려놨는지 본다.
    """
    real = Path(__file__).resolve().parents[1] / "data" / "webapp"
    assert not str(jobs.REGISTRY_FILE).startswith(str(real)), (
        f"실행 이력이 실제 경로를 가리킨다: {jobs.REGISTRY_FILE}")
    assert not str(jobs.LOG_DIR).startswith(str(real)), (
        f"로그가 실제 경로를 가리킨다: {jobs.LOG_DIR}")

    class FakeProc:
        def wait(self):
            return 0

    monkeypatch.setattr(jobs.subprocess, "Popen", lambda command, **kw: FakeProc())
    job = jobs.start_job([])
    for _ in range(50):                      # 감시 스레드가 저장할 때까지
        if not job.is_running:
            break
        time.sleep(0.02)

    assert jobs.REGISTRY_FILE.exists(), "임시 경로에는 써야 한다(격리는 벙어리가 아니다)"
    # 새로 받은 저장소(CI·git worktree)에는 사용자 실행 이력 파일이 없다 — 없으면 샐 곳도 없다.
    # 예전에는 무조건 읽어 **자료가 없는 곳에서만** FileNotFoundError로 깨졌다(2026-09-17, worktree에서 발견).
    user_registry = real / "runs.json"
    if user_registry.exists():
        assert not user_registry.read_text(encoding="utf-8").count(job.id), \
            "사용자의 실행 이력에 테스트 작업이 들어갔다"


def test_예상_소요는_0분이어도_숨지_않는다(client, monkeypatch):
    """0은 거짓이 아니다 — `{% if %}`로 거르면 조용히 하드코딩 문구로 돌아간다.

    🔴 이것이 위 누수의 **두 번째 증상**이었다. 가짜 11건이 전부 0초라
    예상 소요가 0.0이 됐고, 템플릿의 `{% if %}`에서 0이 거짓이라 화면은
    말없이 *"보통 2~4분"* 으로 되돌아갔다 — `home.html`이
    *"예상 소요는 사람이 적지 않는다"* 고 적어 둔 그 장치가 무력해진 것이다.

    이력을 고쳐도 이 자리는 따로 고쳐야 한다. 안 그러면 다음에 0이 나올 때
    같은 방식으로 또 숨는다.
    """
    monkeypatch.setattr(jobs, "estimate_model",
                        lambda limit=jobs.ESTIMATE_WINDOW: {
                            "수집": 0.0, "전처리": 0.0, "시간대당": 0.0, "표본": 1})

    body = client.get("/guide").text
    assert "시간대 1개 0초" in body, "0분이 하드코딩 문구에 가려졌다"   # 예전 글 "0.0분"(1.26.327 — 소수 분을 쓰지 않는다)
    assert "보통 2~4분" not in body, "기록이 있는데 하드코딩 문구가 나온다"


def _현황판_실행중_알림(client, monkeypatch, 작업) -> str:
    """현황판(`/`)의 '계획을 계산하고 있습니다' 알림 글만 공백을 접어 돌려준다."""
    monkeypatch.setattr(jobs, "running_job", lambda: 작업)
    html = client.get("/").text
    m = re.search(r'<div class="alert"><span><b>계획을 계산하고 있습니다</b>(.*?)</span></div>', html, re.S)
    assert m, "실행 중인 작업이 있는데 현황판 알림이 없다"
    return " ".join(m.group(1).split())


def test_현황판_실행중_알림은_굳힌_예상이_없으면_숫자를_적지_않는다(client, monkeypatch):
    """🔴 실행 폼 · 진행 화면은 기록이 없으면 숫자를 내지 않는데, 현황판만 하드코딩
    *"2~4분"* 으로 물러섰다(2026-10-13 문서 최신화가 찾은 후보, 10-14 확인). 사람이 적은
    숫자는 조건이 바뀐 뒤에도 남는다 — 옛 안내의 "보통 5~10분"이 그랬다. 진행 화면과
    같은 규칙(`_running_estimate_minutes`)을 따른다."""
    옛것 = jobs.Job(id="옛작업", args=["--duration", "_05_10"])     # 굳힌 예상 없음
    알림 = _현황판_실행중_알림(client, monkeypatch, 옛것)
    assert "2~4분" not in 알림, f"기록이 없는데 하드코딩 숫자를 낸다: {알림!r}"
    assert "예상" not in 알림, f"굳힌 예상이 없는데 예상을 적는다: {알림!r}"
    assert "옛작업" in 알림


def test_현황판_실행중_알림은_진행_화면과_같은_예상과_말을_쓴다(client, monkeypatch):
    """굳힌 예상이 있으면 진행 화면과 **같은 글**, EDA를 못 넣었으면 같은 말까지 붙인다."""
    약속 = {"수집": 18.4, "전처리": 11.4, "시간대당": 86.5, "EDA": None, "표본": 3,
          "높음": {"수집": 19.0, "전처리": 13.4, "시간대당": 115.9, "EDA": None}}
    생략 = jobs.Job(id="생략작업", args=["--duration", "_05_10,_10_15,_15_20,_20_05", "--skip-eda"])
    생략.estimate = jobs.job_estimate(생략, 약속)
    알림 = _현황판_실행중_알림(client, monkeypatch, 생략)
    assert f"(예상 {app_module._running_estimate_minutes(생략)})" in 알림, 알림
    assert "EDA" not in 알림, "EDA를 생략했는데 EDA 이야기를 한다"

    켬 = jobs.Job(id="EDA작업", args=["--duration", "_05_10"])        # EDA 켬 · EDA 기록 없음
    켬.estimate = jobs.job_estimate(켬, 약속)
    알림 = _현황판_실행중_알림(client, monkeypatch, 켬)
    assert (f"(예상 {app_module._running_estimate_minutes(켬)} · "
            f"{app_module._estimate_note(켬)})") in 알림, 알림


def test_끝난_실행의_사라진_로그를_아직이라고_말하지_않는다(tmp_path):
    """'아직'은 곧 온다는 뜻이다 — 9일 전 끝난 실행에는 거짓말이다 (1.26.149).

    `_prune()`이 오래된 로그를 지우므로 **끝난 실행의 로그는 없을 수 있다.**
    그런데 문구가 하나뿐이라 성공한 실행도 *"로그가 아직 없습니다"* 라고 답했다.
    `interrupted`는 더 나쁘다 — 화면이 *"아래 로그로 판단하세요"* 라고 안내한다.
    """
    돌는중 = jobs.Job(id="달리는중", status="running")
    끝난것 = jobs.Job(id="끝난것", status="success")

    assert "아직" in jobs.read_log_tail(돌는중), "실행 중이면 곧 생기는 게 맞다"
    끝난_문구 = jobs.read_log_tail(끝난것)
    assert "아직" not in 끝난_문구, f"끝난 실행에 '아직'이라고 말한다: {끝난_문구}"
    assert "정리" in 끝난_문구, "왜 없는지 밝혀야 한다"


def test_돌고_있는_작업은_지금까지_걸린_시간을_말한다():
    """예상만 적고 *지금 몇 분째인지*는 없었다 (1.26.262). 둘이 나란히 있어야 예상이 맞는지 보인다."""
    import time as _time

    running = jobs.Job(id="a", status="running", started_at="2026-09-21 10:00:00")
    now = _time.mktime(_time.strptime("2026-09-21 10:02:30", "%Y-%m-%d %H:%M:%S"))
    assert jobs.elapsed_seconds(running, now=now) == 150.0

    # 끝났는데 종료 시각이 없는(추적 끊김) 작업은 모른다 — 지금까지로 지어내지 않는다.
    lost = jobs.Job(id="b", status="interrupted", started_at="2026-09-21 10:00:00")
    assert jobs.elapsed_seconds(lost, now=now) is None
    done = jobs.Job(id="c", status="success", started_at="2026-09-21 10:00:00",
                    finished_at="2026-09-21 10:01:00")
    assert jobs.elapsed_seconds(done, now=now) == 60.0


def test_예상_계수는_이력이_바뀔_때만_다시_센다(tmp_path, monkeypatch):
    """화면 하나가 이 함수를 두세 번 부르고 한 번마다 로그 3개를 읽었다 (1.26.262).

    열쇠는 이력의 (id, 상태) 목록이다 — 작업이 끝나면 상태가 바뀌어 저절로
    다시 센다. 시각으로 만료시키면 끝난 직후 몇 분간 옛 계수를 보여 준다.
    """
    def job(job_id, status, 군집초):
        j = jobs.Job(id=job_id, status=status, args=["--duration", "_05_10"],
                     started_at="2026-08-24 10:00:00", finished_at="2026-08-24 10:02:00")
        (tmp_path / f"run_{job_id}.log").write_text(_가짜_로그({
            "step0_collect\\raw_to_net.py": 5.0,
            "step1_cluster\\top_st_clustering.py": 군집초,
        }), encoding="utf-8")
        return j

    monkeypatch.setattr(jobs, "LOG_DIR", tmp_path)
    jobs.reset_estimate_cache()
    history = [job("1", "success", 40.0)]
    monkeypatch.setattr(jobs, "list_jobs", lambda: history)
    first = jobs.estimate_model()
    assert first["시간대당"] == 40.0
    assert jobs.estimate_model() is first, "같은 이력인데 다시 셌다(같은 객체가 아니다)"

    # 새 작업이 끝나면 열쇠가 어긋나 다시 센다.
    history.insert(0, job("2", "success", 20.0))
    assert jobs.estimate_model()["시간대당"] == 30.0, "이력이 바뀌었는데 옛 계수를 냈다"


def test_작업이_끝나면_화면_캐시를_비운다(tmp_path, monkeypatch):
    """서버를 띄운 채 새 달을 계산해도 /kpi 히트맵이 옛 그림을 냈다 (1.26.262).

    `kpi_view._heatmap_cache`는 서버 재시작을 전제로 영영 살았는데, 웹 실행
    폼으로 돌리면 서버는 그대로다. `jobs`의 완료 훅이 비운다 — app.py가 등록한다.
    """
    import webapp.app  # noqa: F401  — 훅 등록은 여기서 일어난다
    from webapp import kpi_view

    kpi_view._heatmap_cache["25년 11월"] = {"rows": ["월"]}

    class 끝난프로세스:
        @staticmethod
        def wait():
            return 0

    monkeypatch.setattr(jobs, "LOG_DIR", tmp_path)
    monkeypatch.setattr(jobs, "_save_registry", lambda: None)
    job = jobs.Job(id="hook-test", status="running", started_at="2026-09-21 10:00:00")
    with (tmp_path / "x.log").open("w") as log_file:
        jobs._watch(job, 끝난프로세스(), log_file)

    assert job.status == "success"
    assert kpi_view._heatmap_cache == {}, "작업이 끝났는데 히트맵 캐시가 남아 있다"


def test_이력에서_잘린_실행의_로그도_함께_지운다(tmp_path, monkeypatch):
    """레코드만 자르면 로그가 무한히 쌓인다 (1.26.149).

    실측 건당 약 360KB라 100건이면 35MB가 **이력에서 열 수도 없는** 파일로
    남는다. 이력에서 사라진 로그는 지워도 잃을 것이 없다.
    """
    monkeypatch.setattr(jobs, "LOG_DIR", tmp_path)
    monkeypatch.setattr(jobs, "MAX_HISTORY", 3)
    jobs._jobs.clear()

    for i in range(5):
        job = jobs.Job(id=f"2026090{i}-000000-000", status="success")
        jobs._jobs[job.id] = job
        job.log_path.write_text("로그" * 10, encoding="utf-8")

    jobs._prune()

    남은_이력 = set(jobs._jobs)
    남은_로그 = {p.stem.replace("run_", "") for p in tmp_path.glob("*.log")}
    assert len(남은_이력) == 3
    assert 남은_로그 == 남은_이력, (
        f"이력과 로그가 어긋난다 — 이력 {sorted(남은_이력)} / 로그 {sorted(남은_로그)}")


def test_favicon_no_content(client):
    assert client.get("/favicon.ico").status_code == 204


@pytest.mark.parametrize("path", [
    "/files/../../../etc/passwd",
    "/files/../../project_config.py",
    "/preview/../../requirements.txt",
    "/view/../../README.md",
])
def test_path_traversal_blocked(client, path):
    """data/ 밖 파일은 서빙되지 않는다."""
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("relpath", [
    "//203.0.113.5/s/a.csv",          # GET /files///호스트/… 가 라우트에 넘기는 모양
    "\\\\203.0.113.5\\s\\a.html",     # %5C로 보낸 같은 것
    "/etc/x.csv",
    "\\x.csv",
    "C:/Windows/x.csv",
])
def test_safe_resolve는_닻이_붙은_경로를_열기_전에_버린다(monkeypatch, relpath):
    """🔴 위 시험은 `safe_resolve()`에 닿지 않는다 — httpx가 `..` 구간을 먼저 정리해
    `/etc/passwd` 같은 **없는 라우트**로 보내므로 404는 거기서 난다(1.26.408 리뷰).

    지키는 것: `DATA_ROOT / "//호스트/공유/a.csv"`는 UNC 경로가 되고 윈도우의 `resolve()`는
    그것을 **실제로 연다** — data/ 안 검사가 거절하기 전에 서버가 바깥 SMB 서버에 접속해
    계정의 NTLM 해시를 넘긴다. 그래서 `resolve()`가 불리는 것 자체를 실패로 본다.
    """
    from webapp import catalog

    def 열면_안_된다(self, *args, **kwargs):
        raise AssertionError(f"resolve()가 불렸다 — 원격 경로를 열 수 있다: {self}")

    monkeypatch.setattr(catalog.Path, "resolve", 열면_안_된다)
    assert catalog.safe_resolve(relpath) is None


def test_non_allowed_suffix_blocked(client):
    """허용 확장자(.html/.csv) 외에는 서빙되지 않는다."""
    assert client.get("/files/webapp/app.py").status_code == 404


def test_unknown_job_404(client):
    assert client.get("/runs/없는작업").status_code == 404
    assert client.get("/api/runs/없는작업").status_code == 404


def test_cancel_unknown_job_404(client):
    assert client.post("/runs/없는작업/cancel").status_code == 404


@pytest.mark.parametrize("path", [
    "/api/stations", "/api/plans/ilp", "/api/plans/vrp", "/api/metrics",
])
def test_data_apis_do_not_crash(client, path):
    """산출물이 없으면 404, 있으면 200. 500(크래시)이 나서는 안 된다."""
    res = client.get(path)
    assert res.status_code in (200, 404), f"{path} -> {res.status_code}"



# ---------------- 최신 산출물 쪽 넘기기 ----------------

def _fake_groups(count):
    """산출물 카탈로그 흉내 — 분류마다 2건씩. (실데이터 유무와 무관하게 돌려야 한다)"""
    return [{
        "title": f"분류 {i}",
        "entries": [{"name": f"a{i}.csv", "relpath": f"x/a{i}.csv",
                     "mtime": "2026-08-20 10:00", "mtime_raw": 0, "size_kb": 1},
                    {"name": f"b{i}.html", "relpath": f"x/b{i}.html",
                     "mtime": "2026-08-20 10:00", "mtime_raw": 0, "size_kb": 1}],
    } for i in range(count)]


def test_latest_outputs_are_paged_by_category(client, monkeypatch):
    """최신 산출물은 **분류 단위로** 쪽이 나뉘어야 한다.

    분류 이름은 그 분류의 첫 행에만 붙으므로, 한 분류의 행들이 같은
    `data-page-item` 값으로 묶이지 않으면 이름 없는 행으로 시작하는 쪽이 생긴다.
    """
    monkeypatch.setattr(app_module.catalog, "latest_outputs",
                        lambda *a, **k: _fake_groups(7))

    html = client.get("/run").text

    assert 'data-pager="5"' in html, "쪽 넘김 컨테이너가 없다"
    keys = re.findall(r'<tr data-page-item="(\d+)">', html)
    assert keys == [str(i) for i in range(7) for _ in range(2)], \
        "한 분류의 두 행이 같은 값으로 묶이지 않았다"


def test_paging_does_not_drop_rows_server_side(client, monkeypatch):
    """쪽 나눔은 화면에서만 한다 — 서버가 행을 잘라 보내면 안 된다.

    조작부를 만드는 것은 스크립트라, 스크립트가 없는 환경에서는 전부 보이는
    예전 동작 그대로여야 한다.
    """
    monkeypatch.setattr(app_module.catalog, "latest_outputs",
                        lambda *a, **k: _fake_groups(13))

    html = client.get("/run").text

    assert len(re.findall(r'<tr data-page-item="\d+">', html)) == 26
    assert "분류 12" in html, "마지막 쪽에 갈 분류가 응답에서 빠졌다"
    assert 'class="pager"' not in html, \
        "조작부는 스크립트가 만든다 — 서버가 그려 보내면 안 된다"
    assert "hidden" not in re.findall(r'<tr data-page-item="\d+"[^>]*>', html)[-1], \
        "서버가 미리 숨기면 스크립트 없는 환경에서 내용이 사라진다"


@pytest.mark.parametrize("path, scanner", [("/data", "list_csvs"), ("/maps", "list_maps")])
def test_file_lists_are_paged_by_row(client, monkeypatch, path, scanner):
    """`/data`·`/maps`는 **행 단위**로 끊는다.

    여기서는 분류 이름이 표 밖(`<h2>`)에 있어 행으로 잘라도 이름 없는 쪽이 생기지
    않는다. 분류마다 카드가 따로라 페이저도 카드마다 붙는다.
    """
    monkeypatch.setattr(app_module.catalog, scanner, lambda: _fake_groups(3))

    html = client.get(path).text

    assert html.count('data-pager="5"') == 3, "카드마다 페이저 컨테이너가 있어야 한다"
    # 카드 하나가 2행이므로 행마다 다른 키를 받는다(덩어리 = 행).
    assert re.findall(r'<tr data-page-item="(\d+)">', html) == ["0", "1"] * 3


@pytest.mark.parametrize("path", ["/data", "/maps"])
def test_file_lists_send_every_row(client, monkeypatch, path):
    """쪽 나눔은 화면에서만 한다 — 서버가 뒤쪽 파일을 빼고 보내면 안 된다."""
    groups = [{"title": "많은 분류", "entries": [
        {"name": f"f{i}.csv", "relpath": f"x/f{i}.csv", "mtime": "2026-08-20 10:00",
         "mtime_raw": 0, "size_kb": 1} for i in range(15)]}]
    for scanner in ("list_csvs", "list_maps"):
        monkeypatch.setattr(app_module.catalog, scanner, lambda: groups)

    html = client.get(path).text

    assert len(re.findall(r'<tr data-page-item="\d+">', html)) == 15
    assert "f14.csv" in html, "마지막 쪽에 갈 파일이 응답에서 빠졌다"


# ───────────────── 도움말 풍선 고정 (수정안 22번) ─────────────────

def test_pinned_tooltip_has_a_close_button(client):
    """설명을 클릭해 고정하면 x를 눌러야 사라진다 — 그 장치가 실려 있는가."""
    html = client.get("/kpi").text
    assert "tipclose" in html, "닫기 단추가 없으면 고정한 풍선을 못 닫는다"
    assert "data-pinned" in html, "고정 상태 표시가 있어야 한다"
    # 고정 중에는 클릭을 받아야 x를 누를 수 있다(평소에는 pointer-events:none).
    assert "#tipbox[data-pinned] { pointer-events: auto" in html


def test_풍선이_어두운_고정색_대신_화면_테마를_따른다(client):
    """🔴 예전에는 **페이지와 반대로 뒤집힌** 색이었다 — 라이트 모드에서
    검정 상자, 다크 모드에서 흰 상자(둘 다 `--ink`/`--canvas`를 그대로 써서
    서로 뒤집혀 있었다). 다른 카드(`.card`)와 같은 언어로 바꿨다: 라이트=흰
    카드, 다크=어두운 카드(2026-09-12 결정).
    """
    html = client.get("/kpi").text
    i = html.index("#tipbox {")
    rule = html[i:html.index("}", i)]
    assert "background: var(--surface); color: var(--ink);" in rule
    assert "border: 1px solid var(--hairline);" in rule
    # 예전의 뒤집힌 배색이 **이 규칙 안에서** 되살아나지 않았는지 본다.
    # (같은 문자열이 `.skip-link`처럼 의도적으로 반전색을 쓰는 다른 요소에
    # 남아 있는 것은 정상이라 전체 문서에서 찾으면 안 된다.)
    assert "background: var(--ink); color: var(--canvas);" not in rule


def test_고정_시_닫기_단추가_제목_글자와_안_겹친다(client):
    """🔴 `.rich`의 `padding: 10px 12px 11px`가 오른쪽도 12px로 되돌려서,
    닫기 단추 자리로 예약해 둔 `padding-right: 30px`(아이디 하나짜리 선택자)를
    **더 높은 우선순위**(아이디+클래스)로 조용히 무효화하고 있었다.

    실측: 고정하면 제목 글자 오른쪽 끝이 × 단추 위로 13px 올라탔다. 문자열
    검사로는 값이 있다는 것만 알 수 있어 이 겹침 자체는 못 잡는다 — 그래서
    `.rich` 규칙 **안에서** 예약값을 다시 확인한다(specificity로 안 밀리는
    유일한 자리는 같은 선택자 안에서 나중에 적는 것이다).
    """
    html = client.get("/kpi").text
    assert "padding: 10px 12px 11px; padding-right: 30px;" in html, (
        ".rich이 닫기 단추 자리(30px)를 다시 안 지키면 겹침이 재발한다")


def test_헤더_구분선이_보이는_폭을_가진다(client):
    """🔴 `<span>`은 기본이 inline이라, `display: block`이 없으면 `height:1px`
    선이 내용(빈 텍스트) 폭만큼만 잡아 **사실상 안 보인다**(실측: 폭 0).
    """
    html = client.get("/kpi").text
    assert "#tipbox .tip-divider { display: block;" in html


def test_설명_딱지와_그래프_값만_고정된다(client):
    """고정은 `.tip` 딱지와 **그래프 값 마크**(제목이 있는 것)에서만 한다.

    내비 링크와 화면 전환 단추에도 `data-tip`이 붙어 있다. 아무 `data-tip`에서나
    클릭을 가로채면 누르는 순간 고정만 되고 **페이지 이동이 막힌다**(그래서
    `.tip`에서만 하던 것이 예전 규칙이다).

    1.26.177에서 그래프 값(`charts._tip()`이 붙이는 `data-tip-title`)까지
    넓혔다 — 그래프 마크는 눌러서 페이지가 움직이지 않으니 같은 위험이 없다.
    가르는 기준은 **제목의 유무**이지 클래스 이름이 아니다: 내비 링크는
    `data-tip`은 있어도 `data-tip-title`이 없다.
    """
    html = client.get("/run").text
    assert 'el.classList.contains("tip")' in html, (
        "설명 딱지는 여전히 고정 대상이어야 한다")
    assert 'el.hasAttribute("data-tip-title")' in html, (
        "그래프 값에 고정을 넓힌 조건이 없다"
    )
    # 내비 링크가 여전히 data-tip은 달고 **data-tip-title은 없는지** — 이 둘이
    # 갈려 있어야 링크가 고정 대상으로 잘못 걸리지 않는다.
    assert 'href="/kpi"' in html and "data-tip=" in html
    nav = html[html.index('href="/kpi"'):html.index('href="/kpi"') + 300]
    assert "data-tip-title" not in nav, "내비 링크에 제목이 붙으면 고정 대상이 된다"


def test_고정_중_다른_값을_누르면_옮겨간다(client):
    """닫았다 다시 여는 두 번 클릭을 시키지 않는다 (1.26.177).

    지도 마커·달력 팝오버가 흔히 쓰는 방식이다 — 고정된 채로 다른 고정 가능한
    지점을 누르면 그리로 옮겨 가고, **같은** 지점을 다시 누르면 닫힌다.
    """
    html = client.get("/kpi").text
    assert "if (pinned && el === current) { hide();" in html, (
        "같은 점 재클릭이 토글(닫기)로 안 이어진다")
    assert 'if (el !== current) show(el);' in html


# ───────── 부가 창 Esc 규약 (1.26.177) ─────────

def test_부가_창_esc_스택이_있다(client):
    """풍선 고정·표 창처럼 본문 위에 얹히는 부가 창은 **연 순서대로** 닫힌다.

    예전에는 표 창 쪽에 "풍선이 고정 중이면 양보한다"는 하드코딩 규칙이
    있었는데, 표 창 둘이 겹친 경우의 순서는 그 규칙으로 못 정한다. 공유
    스택(`pushEscLayer`/`popEscLayer`)이 실제 연 순서를 그대로 기억한다.
    """
    html = client.get("/kpi").text
    assert "function pushEscLayer(fn)" in html
    assert "function popEscLayer(fn)" in html
    assert "escLayers[escLayers.length - 1]()" in html, (
        "Esc가 스택 맨 위(가장 최근에 연 것) 하나만 닫지 않는다")
    # 하드코딩된 옛 순서 규칙 — "풍선이 고정 중이면 표 창 쪽이 무조건 양보한다"
    # — 이 되살아나면 표 창 둘 이상이 겹쳤을 때는 순서를 정할 길이 없다.
    assert 'tip.hasAttribute("data-pinned")' not in html


def test_열기와_닫기가_스택에_짝으로_등록된다(client):
    """push만 하고 pop을 잊으면 닫힌 창이 스택에 남아 다음 Esc를 엉뚱하게 삼킨다."""
    html = client.get("/kpi").text
    assert "pushEscLayer(close)" in html
    assert "popEscLayer(close)" in html
    assert "pushEscLayer(hide)" in html
    assert "popEscLayer(hide)" in html


# ───────── 수정안 30·31·32 (1.23.9) ─────────

def test_대조_단추가_본문과_겹치지_않는다(client):
    """`.actions`가 hero 밖에서도 flex여야 하고, 뒤따르는 설명글이 위로 겹치면 안 된다.

    1.22.0에서 단추를 hero 밖에 두면서 생긴 문제다 — `.section-lead`의
    `margin-top: -6px`이 글자를 단추 위로 끌어올렸다(수정안 30번).
    """
    html = client.get("/orders").text

    assert ".actions { display: flex" in html, "hero 밖 .actions에 flex가 없다"
    assert ".actions + .section-lead" in html, "단추 뒤 설명글의 여백 규칙이 없다"


def test_표_팝업이_계단처럼_비껴_뜬다(client):
    """여러 개를 열면 완전히 겹쳐 새 창이 떴는지 알 수 없었다 (수정안 31번)."""
    html = client.get("/kpi").text

    assert "function cascade(" in html
    assert "function openCount(" in html
    # 사용자가 끌어 옮긴 창은 그 자리를 지켜야 한다
    assert "if (!moved) cascade(panel, depth)" in html


def test_KPI_타일에_용어_설명이_붙는다():
    """상단 타일에는 설명이 없어 무슨 지표인지 알 수 없었다 (수정안 32번).

    아래 표 머리글과 **같은 문구**를 써야 한다 — 갈리면 같은 지표를 두 가지로
    설명하게 된다. 그래서 **문구를 라우트에서 만든다**는 것을 직접 확인한다
    (KPI 자료가 없는 DB에서는 타일 자체가 그려지지 않으므로 HTML로는 못 잰다).
    """
    import inspect

    from webapp import app as webapp_app

    source = inspect.getsource(webapp_app.kpi_page)
    shared = "목표 재고까지 모자란 양을 몇 % 메웠는지입니다."
    assert shared in source, "타일 설명이 표 머리글과 다른 문구다"
    for label in ("km당 개선", "자체 목표 준수"):
        assert label in source
    # '한 번에 닿는 범위'는 일감의 크기라 타일에서 내렸다(1.26.358) — 표의 참고 열에만 있다.
    assert '("한 번에 닿는 범위"' not in source


def test_KPI_타일_설명이_표_머리글과_같은_문구다():
    """두 곳이 갈리면 같은 지표를 다르게 설명하게 된다.

    타일 쪽 문구는 라우트가, 표 머리글은 템플릿이 갖고 있다. **둘을 맞대어**
    확인한다 — KPI 자료가 없는 DB에서는 화면에 아무것도 안 그려지므로
    HTML만 봐서는 이 규칙을 지킬 수 없다.
    """
    import inspect
    from pathlib import Path

    from webapp import app as webapp_app

    template = (Path(webapp_app.__file__).parent / "templates" / "kpi.html").read_text(encoding="utf-8")
    source = inspect.getsource(webapp_app.kpi_page)
    # 세 타일 모두 — 'km당 개선'(대/km인데 '개선률'이라 적었다) · '시간 예산 준수'(차량 비율인데
    # '회차 비율'이라 적었다)는 두 곳이 **같이 틀려** 있었다(1.26.358). 같은 문구이면서 맞는 문구여야 한다.
    for shared in ("목표 재고까지 모자란 양을 몇 % 메웠는지입니다.",
                   "1km 움직여 줄인 불균형 대수입니다.",
                   "자체 목표 안에 작업을 끝낸 차량의 비율입니다."):
        assert shared in source, shared
        assert shared in template, shared


# ── 메인 화면(현황판) — 수정안 33 ──────────────────────────────────────

def test_home_is_not_the_run_form(client):
    """'/'는 현황판이고 실행 폼은 '/run'이다.

    폼을 '/'에 두면 처음 들어온 사람이 **아무 맥락 없이 입력칸부터** 만난다.
    두 화면이 다시 합쳐지면 이 테스트가 잡는다.
    """
    home = client.get("/").text
    run = client.get("/run").text

    assert 'action="/runs"' not in home, "메인에 실행 폼이 있다 — /run으로 가야 한다"
    assert 'action="/runs"' in run, "/run에 실행 폼이 없다"
    assert "마지막 계획" in home, "메인에 요약이 없다"


def test_home_does_not_light_up_a_flow_step(client):
    """메인은 작업 흐름 밖이다 — '1 실행'을 켜면 실행 화면에 있는 것처럼 보인다."""
    home = client.get("/").text
    run = client.get("/run").text

    assert 'href="/run" aria-current="page"' not in home, \
        "메인에서 '1 실행'이 현재 위치로 켜져 있다"
    assert 'aria-current="page"' in run, "/run에서 '1 실행'이 안 켜진다"


def test_home_marks_experiment_runs(client, monkeypatch):
    """실험용 실행(sweep- 등)이 '마지막 계획'으로 뜨면 **운영 계획으로 오해**한다.

    DB에는 파라미터 스윕 결과가 함께 쌓이므로 가장 최근 것이 실험일 수 있다.
    """
    import pandas as pd
    from webapp import store

    fake = pd.DataFrame([{
        "run_label": "sweep-21", "duration": "_05_10",
        "computed_at": "2026-08-24 17:12:14", "bikes_moved": 100,
        "vehicles_used": 5, "total_distance_km": 200.0,
        "stockout_hours_before": 2.0, "stockout_hours_after": 1.0,
        "max_cluster_minutes": 110.0, "time_budget_minutes": 120.0,
    }])
    monkeypatch.setattr(store, "kpi", lambda *a, **k: fake)

    html = client.get("/").text
    assert "실험용 실행" in html, "실험 라벨인데 표시가 없다"

    # 회차가 여럿인 실행을 **더해서** 보여 주면 안 된다 (1.26.198). 결품 시간은
    # 회차 하나 안의 대여소·일 평균이라 더하면 /kpi 헤드라인의 몇 배가 되고,
    # 차량은 회차마다 다시 나가는 같은 차라 더하면 보유 대수를 넘는다.
    three = pd.DataFrame([
        {"run_label": "세회차", "duration": d, "computed_at": "2026-08-28 10:00:00",
         "bikes_moved": 100, "vehicles_used": v, "total_distance_km": 200.0,
         "stations": 1000, "stockout_hours_before": 2.0, "stockout_hours_after": 1.0,
         "max_cluster_minutes": 110.0, "time_budget_minutes": 120.0}
        for d, v in (("_05_10", 14), ("_10_15", 14), ("_15_20", 16))
    ])
    monkeypatch.setattr(store, "kpi", lambda *a, **k: three)
    from webapp import app as webapp_app

    last = webapp_app._home_context()["last"]
    assert last["stockout_after"] == 1.0, "회차별 결품 시간을 더했다 (/kpi와 어긋난다)"
    assert last["stockout_before"] == 2.0, "회차별 결품 시간을 더했다 (/kpi와 어긋난다)"
    assert last["vehicles"] == 16, "차량을 회차별로 더했다 — 보유 대수를 넘는다"


def test_첫_화면은_NULL_지표에_죽지_않는다(client, monkeypatch):
    """`int(nan)`은 ValueError라 첫 화면이 통째로 500이 됐다 (1.26.262).

    지표는 계산 못 하면 NULL로 남는다(db.KPI_FIELDS). /kpi는 결측을 먼저
    거르는데(`whole` 매크로) 첫 화면의 요약만 `int(_max(...))`로 바로 넣었다.
    `round(nan)`은 죽지는 않지만 "nan분"으로 찍힌다 — 둘 다 "—"여야 한다.
    """
    import pandas as pd
    from webapp import store

    fake = pd.DataFrame([{
        "run_label": "2026-09-21 09", "duration": "_05_10",
        "computed_at": "2026-09-21 09:12:14", "bikes_moved": 100,
        "vehicles_used": None, "total_distance_km": 200.0,
        "stockout_hours_before": 2.0, "stockout_hours_after": 1.0,
        "max_cluster_minutes": None, "time_budget_minutes": None,
    }])
    monkeypatch.setattr(store, "kpi", lambda *a, **k: fake)

    res = client.get("/")
    assert res.status_code == 200
    assert "nan" not in res.text.lower().replace("nan(", ""), "결측이 'nan'으로 찍힌다"
    assert "출동 대수 기록 없음" in res.text


# ── 작업지시서 조치 제안 — 수정안 39 ──────────────────────────────────

def test_blocked_rows_get_an_action():
    """'불가'만 알려 주고 끝내면 현장에서 판단이 사람 몫으로 남는다.

    같은 군집 안에서만 대안을 찾는다 — 차량 1대가 군집 1개를 맡으므로
    군집을 벗어나면 그 회차에 갈 수 없는 곳이다(docs/구현/FLEET.md).

    ⚠️ 행은 `compare_stock()`이 실제로 만드는 모양이어야 한다 (1.26.262).
    예전 이 시험은 `possible: 12, need: 5`를 손으로 적었는데, `possible`은
    `min(need, 지금 재고)`라 **지시량을 넘을 수 없다** — 계산이 만들 수 없는
    상태로 통과시켜, 여유 안내가 한 번도 안 나오는 결함을 못 잡았다.
    """
    from webapp.orders import _suggest_actions

    rows = [
        {"station_name": "가", "cluster": 1, "action": "pick", "parking_lot": 20,
         "need": 10, "live_stock": 0, "possible": 0, "status": "불가"},
        {"station_name": "나", "cluster": 1, "action": "pick", "parking_lot": 20,
         "need": 5, "live_stock": 12, "possible": 5, "status": "가능"},
        {"station_name": "다", "cluster": 2, "action": "drop", "parking_lot": 10,
         "need": 8, "live_stock": 10, "possible": 2, "status": "넘침"},
    ]
    _suggest_actions(rows)

    assert "나" in rows[0]["advice"], "같은 군집의 여유 대여소를 짚어야 한다"
    assert "여유 7대" in rows[0]["advice"], "여유는 지금 재고 − 지시량이다"
    assert rows[1]["advice"] == "", "'가능'한 행에는 조치가 붙지 않는다"
    # 같은 군집에 대안이 없으면 대안 없이 무엇을 할지 알려 준다
    assert rows[2]["advice"], "'넘침'인데 조치가 비어 있다"
    assert "군집" in rows[2]["advice"] or "차고지" in rows[2]["advice"]


def test_advice_does_not_cross_clusters():
    """다른 군집의 대여소를 대안으로 내놓으면 **갈 수 없는 곳**을 시킨다."""
    from webapp.orders import _suggest_actions

    rows = [
        {"station_name": "가", "cluster": 1, "action": "pick", "parking_lot": 20,
         "need": 10, "live_stock": 0, "possible": 0, "status": "불가"},
        {"station_name": "먼곳", "cluster": 9, "action": "pick", "parking_lot": 20,
         "need": 1, "live_stock": 50, "possible": 1, "status": "가능"},
    ]
    _suggest_actions(rows)

    assert "먼곳" not in rows[0]["advice"], "다른 군집을 대안으로 내놨다"


def test_여유_안내는_지시량이_아니라_지금_재고에서_나온다():
    """`possible`로 여유를 재면 안내가 **한 번도 안 나온다** (1.26.262).

    `possible = min(need, 지금)`이라 지시량을 넘을 수 없는데, 예전 코드는
    `possible > need`인 이웃을 찾았다 — 참이 될 수 없는 조건이었다. 이웃에
    12대가 있어도 늘 *"같은 군집에 여유가 없으니"* 로 떨어졌다. 여기서는
    손으로 행을 만들지 않고 **`compare_stock()`을 끝까지 거친다.**
    """
    import pandas as pd
    from project_config import TARGET_QTY_UPPER_RATIO
    from webapp import orders

    ceiling = int(20 * TARGET_QTY_UPPER_RATIO)     # 거치대 20대의 배송 상한
    planned = pd.DataFrame([
        {"station_id": "A", "station_name": "A소", "cluster": 1, "seq": 1,
         "parking_lot": 20, "stock": 5, "need": 5, "action": "pick"},
        {"station_id": "B", "station_name": "B소", "cluster": 1, "seq": 2,
         "parking_lot": 20, "stock": 10, "need": 3, "action": "pick"},
        {"station_id": "C", "station_name": "C소", "cluster": 1, "seq": 3,
         "parking_lot": 20, "stock": 2, "need": 8, "action": "drop"},
        {"station_id": "D", "station_name": "D소", "cluster": 1, "seq": 4,
         "parking_lot": 20, "stock": 0, "need": 3, "action": "drop"},
        {"station_id": "E", "station_name": "E소", "cluster": 1, "seq": 5,
         "parking_lot": 20, "stock": 9, "need": 2, "action": "pick"},
    ])
    live = pd.DataFrame([
        ("A", 2),      # 5대 지시, 2대뿐 → 부족 3대
        ("B", 12),     # 3대 지시, 12대 → 여유 9대
        ("C", ceiling - 2),   # 8대 지시, 자리 2대 → 넘침
        ("D", 0),             # 3대 지시, 자리 ceiling → 여유 ceiling − 3
        # E는 API에 없다 → 확인 불가. 여유를 모르는 곳은 대안이 될 수 없다.
    ], columns=["station_id", "stock"])

    by_id = orders.compare_stock(planned, live).set_index("station_id")
    assert "B소에서 3대 더 실어" in by_id.loc["A", "advice"], \
        "이웃에 여유가 있는데 '여유가 없다'고 한다 — 예전의 그 결함"
    assert "여유 9대" in by_id.loc["A", "advice"]
    assert "D소에 6대 더 내려놓으세요" in by_id.loc["C", "advice"]
    assert f"여유 {ceiling - 3}대" in by_id.loc["C", "advice"]
    assert "E소" not in by_id.loc["A", "advice"], "재고를 못 읽은 곳을 여유라고 짚었다"


# ── 순수요 기간 기본값 — 수정안 34 ────────────────────────────────────

def test_period_default_is_the_latest_month(client):
    """기본값은 **가장 최근 달**이다.

    '직전 달'은 기본값이 될 수 없다 — 12개월 중 3개월에서만 존재한다(실측).
    가장 최근 달은 자료가 어떻든 항상 있다.
    """
    from project_config import available_periods, latest_period

    # ⚠️ `latest_period()`는 자료가 없으면 **대비값**을 돌려준다 — 그 값으로
    #    화면을 검사하면 *자료 부재*를 *회귀*로 잘못 읽는다. 물어야 할 것은
    #    "보유한 기간이 있는가"이므로 `available_periods()`로 가른다
    #    (1.26.141에서 `PBR_DATA_ROOT` 격리를 켜자 실제로 걸렸다).
    if not available_periods():
        pytest.skip("순수요 자료가 없어 기간 선택지가 비어 있다")

    import re

    period = latest_period()
    html = client.get("/run").text
    assert f'<option value="{period}"' in html
    # 기간 select **안에서** 그 달의 option에 selected가 붙었는지 본다. 예전 단정은
    # `or "selected" in html`이 붙어 있어, 같은 화면의 요일 구분 select가 늘 찍는
    # selected 때문에 기본 선택이 통째로 빠져도 통과했다(2026-10-08 점검).
    block = re.search(r'<select id="f-period".*?</select>', html, re.S)
    assert block, "기간 선택 상자가 없다"
    chosen = re.findall(r'<option value="([^"]*)"\s+selected', block.group(0))
    assert chosen == [period], f"기본 선택이 가장 최근 달이 아니다: {chosen}"


def test_year_ago_hint_only_when_it_exists(monkeypatch):
    """1년 전 같은 달은 **있을 때만** 안내한다.

    자료에 구멍이 있어(25년 02·03·12월) 없는 경우가 흔하다. 없는 달을 권하면
    step0가 멈춘다.
    """
    from webapp import app as app_module

    monkeypatch.setattr(app_module, "latest_period", lambda: "26년 03월")
    assert app_module._year_ago_period(["25년 03월", "26년 03월"]) == "25년 03월"
    assert app_module._year_ago_period(["25년 04월", "26년 03월"]) is None, \
        "자료에 없는 달을 권했다"


def test_1열_그리드도_minmax_0으로_접는다():
    """`.data-grid`를 1열로 접을 때 `1fr`만 쓰면 좁은 화면에서 페이지가 밀린다.

    `1fr`은 최소 크기가 auto(=min-content)라, 표의 min-content 폭이 트랙을
    컨테이너 밖으로 밀어낸다. `.table-wrap`의 overflow-x가 있어도 소용없다 —
    자기 폭이 먼저 확정돼야 스크롤하기 때문이다.

    실측: 390px에서 /orders가 553px, /data가 542px로 새 나가 **페이지 전체**가
    가로로 스크롤됐다(2열 규칙에는 `minmax(0, 1fr)`이 이미 들어 있었다).
    """
    import re
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    narrow = re.search(r"@media \(max-width: 900px\) \{ \.data-grid \{([^}]*)\}", css)
    assert narrow, ".data-grid의 1열 규칙을 찾지 못했다"
    assert "minmax(0" in narrow.group(1), (
        f"1열 규칙이 minmax(0, 1fr)이 아니다: {narrow.group(1).strip()}")


# ── 모바일 모드 (TODO 20) ──────────────────────────────────────────────

def test_모바일_토글이_모든_화면에_있다(client):
    """토글은 base.html에 있으므로 어느 화면에서나 같은 자리에 있어야 한다."""
    for path in ("/", "/run", "/kpi", "/vehicles", "/orders", "/maps", "/data", "/guide"):
        html = client.get(path).text
        assert 'id="view-toggle"' in html, f"{path}에 모바일 토글이 없다"
        assert 'aria-pressed' in html, f"{path}의 토글에 눌림 상태가 없다"


def test_모바일_규칙은_한_벌만_유지한다():
    """폭(@media)으로 켜지고 좁은 화면에서 버튼으로 끌 수 있지만 **규칙 본문은 한 벌**이다.

    CSS의 `@media`는 버튼으로 끌 수 없다. 그래서 폭 판정을 스크립트가 하고
    `<html data-narrow>`를 붙였다 뗀다 — CSS는 그 속성 하나만 본다. 규칙을
    두 벌로 적으면 시간이 지나며 한쪽만 고치게 되고, 버튼으로 켠 화면과
    좁은 화면이 서로 달라진다.
    """
    import re
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    # 표를 눕히는 규칙이 [data-narrow]에만 걸려 있는지 — @media 안에 같은
    # 선택자를 또 두면 두 벌이 된다.
    assert "[data-narrow] table.m-cards" in css
    media_blocks = re.findall(r"@media \(max-width: \d+px\) \{(.*?)\n    \}", css, re.S)
    for block in media_blocks:
        assert "m-cards" not in block, (
            "표 카드 규칙이 @media 안에도 있다 — 두 벌이 되면 한쪽만 고치게 된다")


def test_모바일_미리보기는_폭을_흉내_내지_않는다():
    """넓은 창에서 본문만 430px로 묶는 방식(1.26.47~192)은 폰과 다른 화면을 냈다.

    뷰포트는 그대로 1400px이라 폭 기준 `@media`가 하나도 안 켜졌고(표 팝업이
    바닥 판으로 안 눕는다), 그 규칙의 오른쪽 여백이 가중치로 이겨 통계 타일이
    폰(2열)과 달리 1열로 접혔다(실측). 지금은 버튼이 `/device`로 간다 — iframe
    안의 뷰포트가 **진짜로** 430px이다(1.26.193).
    """
    import re
    from pathlib import Path

    from webapp import app as webapp_app

    base = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    # 주석은 옛 방식을 **왜 걷었는지** 인용하므로 글자 자체는 남는다 — 규칙
    # (선택자 뒤의 `{`)과 속성을 붙이는 스크립트만 본다.
    assert not re.search(r'\[data-view="mobile"\][^`\n]*\{', base), (
        "폭을 흉내 내는 CSS 규칙이 되살아났다")
    assert "dataset.view" not in base, "넓은 창에 data-view를 붙이는 스크립트가 되살아났다"
    assert '"/device?path="' in base, "넓은 창의 모바일 버튼이 기기 프레임으로 가지 않는다"
    # 같은 브라우저라 localStorage를 함께 쓴다 — 폰 화면에서 '넓게'를 눌러 둔
    # 값을 프레임 안에서 읽으면 미리보기가 데스크톱 배치로 뜬다.
    assert "if (framed) return null;" in base, "기기 프레임이 저장된 '넓게'를 따른다"


def test_기기_프레임은_폭이_고정된_iframe에_같은_화면을_띄운다(client):
    res = client.get("/device", params={"path": "/orders?vehicle=V01"})
    assert res.status_code == 200
    html = res.text
    assert "data-device-frame" in html, "base.html이 프레임을 알아볼 표지가 없다"
    assert 'src="/orders?vehicle=V01"' in html, "쿼리까지 그대로 띄우지 않는다"
    # 기본 기기는 크롬 개발자 도구의 iPhone 15 Pro Max와 같은 뷰포트다.
    assert 'data-w="430" data-h="932" selected' in html
    assert 'class="global-nav"' not in html, (
        "프레임 바깥에도 내비가 서면 어느 쪽이 미리보기인지 흐려진다")


def test_기기_프레임은_이_사이트_경로만_받는다(client):
    """쿼리 값을 그대로 iframe `src`에 넣으므로 남의 사이트를 띄우는 통로가 되면
    안 된다. 브라우저가 고쳐 읽는 형태(`/\\x` · `/<탭>/x` → `//x`)까지 막는다."""
    for bad in ("//evil.example", "https://evil.example", "javascript:alert(1)",
                "/\\evil.example", "/\t/evil.example", "kpi",
                "/device", "/device/?path=/kpi"):
        html = client.get("/device", params={"path": bad}).text
        assert 'src="/"' in html, f"{bad!r}를 걸러내지 않았다"


def test_좁은_화면의_작업_흐름은_하단_탭_막대가_맡는다(client):
    """폰에서는 3단 내비가 첫 화면 932px 중 96~150px을 먹었고, 작업 흐름이 엄지가
    안 닿는 맨 위에 있었다(1.26.195). 흐름을 하단 탭 막대로 옮기되 **번호로 순서를
    말하는 규칙과 현재 위치 판정은 위 내비와 같아야** 한다 — 따로 판정하면 위아래가
    다른 곳을 가리킨다. 안내는 흐름 밖이라 어느 탭도 켜지지 않는다."""
    import re

    expect = {"/": "/", "/run": "/run", "/kpi": "/kpi", "/orders": "/kpi",
              "/data": "/data", "/guide": None}
    for path, lit in expect.items():
        html = client.get(path).text
        m = re.search(r'<nav class="tabbar"[^>]*>(.*?)</nav>', html, re.S)
        assert m, f"{path}에 하단 탭 막대가 없다"
        tabs = m.group(1)
        current = re.findall(r'<a href="([^"]+)" aria-current="page"', tabs)
        assert current == ([lit] if lit else []), f"{path}: 켜진 탭이 {current}"
        for no, name in (("1", "실행"), ("2", "결과"), ("3", "데이터")):
            assert f'<span class="step-no">{no}</span>{name}' in tabs, (
                f"{path}: 탭 '{name}'에 순서 번호가 없다")


def test_탭_막대는_좁은_화면에서만_서고_문서_끝을_가리지_않는다():
    """넓은 화면에는 위 흐름 내비가 있으므로 막대를 그리지 않는다. 좁은 화면에서
    켜는 규칙은 `[data-narrow]` 한 벌이다 — `@media`에 두 벌 두면 '넓게'로 끈 폰
    화면에 막대가 남는다. 막대가 덮는 만큼 문서 끝을 띄우지 않으면 바닥글과 마지막
    표 행이 막대 뒤에 숨는다."""
    import re
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    assert ".tabbar { display: none; }" in css
    assert "[data-narrow] .tabbar {" in css
    assert "[data-narrow] .flow-nav { display: none; }" in css, (
        "좁은 화면에서 위아래에 흐름 내비가 두 벌 선다")
    # 57px = 탭 56px + 윗선 1px. 56px이면 바닥글 마지막 1px이 윗선 밑에 깔린다.
    assert re.search(r"\[data-narrow\] body \{ padding-bottom: calc\(57px", css), (
        "막대가 문서 끝을 가린다")
    for block in re.findall(r"@media \(max-width: \d+px\) \{(.*?)\n    \}", css, re.S):
        assert "tabbar" not in block, "탭 막대 규칙이 @media 안에도 있다"


def test_좁은_화면_타일_값은_숫자와_단위_사이에서_꺾지_않는다():
    """390px `/vehicles`의 '차량 간 작업량 차이'가 '1시간 41분 42'와 '초'로 갈렸다(2026-12-02 점검).
    주석은 '공백에서 줄을 바꾼다'고 했지만 한글 기본 줄바꿈은 숫자와 단위 사이도 끊는다."""
    import re
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")
    rule = re.search(r"\[data-narrow\] \.tile \.value \{([^}]*)\}", css)
    assert rule and "word-break: keep-all" in rule.group(1), "타일 값이 '42'와 '초'로 갈린다"


def test_표_팝업_바닥_판은_화면_폭을_다_쓴다():
    """좁은 화면의 바닥 판은 `left: 0; right: 0`인데 기본 규칙의 폭 상한
    (`min(560px, 100vw - 2*sp-md)`)을 풀지 않아 430px 화면에서 396px로 섰다 —
    오른쪽 34px 틈으로 뒤 카드가 비치고 오른쪽 둥근 모서리가 화면 가운데 떴다
    (1.26.195, 탭 막대를 확인하다 좌표로 잡았다)."""
    import re
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")
    block = re.search(r"@media \(max-width: 560px\) \{\s*\.table-panel \{(.*?)\}", css, re.S)
    assert block, "좁은 화면의 표 팝업 규칙을 찾지 못했다(선택자가 바뀌었나?)"
    assert "max-width: none" in block.group(1), "바닥 판이 폭 상한에 묶여 화면을 다 못 쓴다"


def test_카드로_눕는_표는_모든_칸에_라벨이_있다():
    """`.m-cards` 표의 `<td>`는 전부 `data-label`을 갖는다.

    카드로 누우면 머리글 줄이 사라지므로, 각 칸이 무슨 값인지는 `data-label`이
    유일한 단서다. 하나라도 빠지면 그 칸만 라벨 없이 값만 떠서 무슨 숫자인지
    알 수 없다. 빈 라벨(`data-label=""`)은 **의도적으로** 값만 넓게 쓰는
    칸이므로 허용한다(순번·대여소처럼 그 자체로 무엇인지 아는 칸).
    """
    import re
    from pathlib import Path

    from webapp import app as webapp_app

    templates = Path(webapp_app.__file__).parent / "templates"
    checked = 0
    for path in templates.glob("*.html"):
        text = path.read_text(encoding="utf-8")
        for table in re.findall(r'<table[^>]*class="[^"]*m-cards[^"]*"[^>]*>(.*?)</table>',
                                text, re.S):
            body = re.search(r"<tbody>(.*?)</tbody>", table, re.S)
            if not body:
                continue
            for cell in re.findall(r"<td\b[^>]*>", body.group(1)):
                assert "data-label" in cell, (
                    f"{path.name}: 라벨 없는 칸이 있다 — {cell.strip()[:70]}")
                checked += 1
    assert checked > 0, "m-cards 표를 하나도 찾지 못했다(선택자가 바뀌었나?)"


def test_모든_표_머리글에_scope가_있다():
    """머리글에 `scope`가 없으면 스크린리더가 셀과 머리글을 못 잇는다.

    93개 전부 빠져 있었다(1.26.94). `<thead>` 안이면 `col`, 본문 행의 첫
    칸이면 `row`다 — 값이 뒤바뀌면 없느니만 못하므로 위치까지 함께 본다.
    """
    import re
    from pathlib import Path

    from webapp import app as webapp_app

    templates = Path(webapp_app.__file__).parent / "templates"
    checked = 0
    for path in sorted(templates.glob("*.html")):
        text = path.read_text(encoding="utf-8")
        if "<th" not in text:
            continue
        # thead 구간을 표시해 두고, 각 <th>가 그 안인지 밖인지로 기대값을 정한다
        in_head = False
        for m in re.finditer(r"</?thead\b|<th\b[^>]*>", text):
            tok = m.group(0)
            if tok.startswith("<thead"):
                in_head = True
            elif tok.startswith("</thead"):
                in_head = False
            else:
                want = 'scope="col"' if in_head else 'scope="row"'
                assert want in tok, (
                    f"{path.name}: {want}가 없다 — {tok[:70]}")
                checked += 1
    assert checked > 90, f"머리글을 {checked}개밖에 못 찾았다(선택자가 바뀌었나?)"


def test_지시서_머리글은_접히고_값은_안_접힌다():
    """지시서 표는 2열 카드 안(514px)이라 긴 머리글 하나가 표 전체의
    최소폭을 밀어 올렸다 — '싣고 남는 수'가 81px을 잡아 7열 합 526px로
    카드보다 12px 넓었다(1.26.94).

    base.html은 `th, td`를 통째로 nowrap으로 두는데, 여기서는 **머리글만**
    풀어 준다. 값(td)까지 풀면 '6.37 km'가 두 줄로 갈라진다.
    """
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "orders.html").read_text(
        encoding="utf-8")

    assert ".sheet thead th { white-space: normal;" in css, (
        "지시서 머리글이 접히지 않는다 — 표가 카드 밖으로 새어 나간다")
    assert ".sheet tbody td { white-space: normal" not in css, (
        "값까지 접으면 숫자가 두 줄로 갈라진다")


def test_실행_폼의_터치_타깃이_44px을_지킨다():
    """44px 규약을 표 안의 링크에만 적용하고 폼은 빠뜨렸었다 — 실측이
    체크박스 22px(라벨 포함)·입력칸 38px·셀렉트 40px이었다(1.26.94).

    `/run`은 모바일 작업 흐름의 1단계다. 체크박스 네모 자체는 16px로 두고
    **감싼 라벨**이 누를 면을 갖는다(표 안 링크에서 쓴 것과 같은 수법).
    """
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    narrow = css[css.index("[data-narrow]"):]
    assert "[data-narrow] .checks label { min-height: 44px;" in narrow, (
        "체크박스를 감싼 라벨이 44px을 채우지 않는다")
    assert "[data-narrow] .field select { padding: 12px 13px; min-height: 44px; }" in narrow, (
        "폼 입력칸이 44px을 채우지 않는다")


def test_인쇄는_모바일_모드를_무시한다():
    """모바일 모드를 켠 채 인쇄해도 종이는 표 그대로여야 한다.

    작업지시서는 차량 한 대가 한 장이다. 카드로 누운 채 인쇄되면 한 대가
    여러 장으로 흩어져 현장에 그대로 못 낸다.
    """
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    print_block = css[css.index("@media print"):]
    assert "table.m-cards td" in print_block
    assert "display: table-cell" in print_block, "인쇄에서 칸이 표로 돌아오지 않는다"
    assert "table-header-group" in print_block, "인쇄에서 머리글이 돌아오지 않는다"

    # 빈 라벨 칸은 화면 규칙의 가중치가 (0,3,3)으로 더 높다. 인쇄에서 함께
    # 되돌리지 않으면 **첫 칸만** block으로 남아 표 밖으로 떨어진다(실측).
    assert 'td[data-label=""]' in print_block, (
        "빈 라벨 칸이 인쇄에서 되돌려지지 않는다 — 순번·대여소가 표 밖으로 떨어진다")

    # 화면 전용 조작부(정렬 줄 등)를 감추는 규칙은 base.html에 있어야 한다.
    # orders.html에만 두면 다른 화면에서는 인쇄에 그대로 나온다(실측).
    assert ".no-print" in print_block, "no-print 규칙이 공용 인쇄 블록에 없다"


def test_정렬은_화살표_단추만_누른다(client):
    """머리글 전체가 아니라 화살표만 정렬을 맡는다 (1.26.180).

    머리글 글자에는 설명 풍선(.tip)이 달려 있다. th 전체가 클릭 대상이면
    풍선을 고정하려는 클릭이 의도치 않게 정렬까지 실행시킨다 — 실제로
    사용자가 겪은 문제다. 화살표를 별도 <button class="th-sort">로 떼어
    그것만 클릭·Enter/Space에 반응하게 한다.
    """
    from pathlib import Path

    from webapp import app as webapp_app

    js = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    start = js.index("표 정렬.")
    block = js[start:js.index("눌러서 복사 (TODO 20).", start)]
    assert 'btn.className = "th-sort"' in block, "화살표 단추를 만들지 않는다"
    assert 'btn.addEventListener("click", sort);' in block, "화살표 단추가 정렬을 맡지 않는다"
    assert 'th.addEventListener("click", sort);' not in block, (
        "머리글 전체(th)가 여전히 정렬 클릭 대상이다 — 풍선 클릭과 충돌한다")

    # 실제 화면에도 단추가 그려지는지 — 스크립트 존재만으로는 "붙는다"만 말한다.
    body = client.get("/kpi").text
    assert 'class="th-sort"' not in body, (
        "th-sort는 서버 HTML이 아니라 JS가 <th>에 붙이는 요소다 — "
        "템플릿에 미리 박혀 있으면 두 벌이 된다")


def test_카드_모드_정렬은_데스크톱과_같은_함수를_쓴다():
    """모바일 정렬 줄은 머리글의 정렬 함수를 그대로 부른다.

    카드로 누우면 머리글이 숨겨져 누를 곳이 없어진다. 정렬 줄을 따로 만들되
    **정렬 규칙까지 따로 만들면** 같은 열을 같은 방향으로 정렬했는데 데스크톱과
    모바일의 결과가 달라진다. `th.__pbrSort`를 노출해 재사용한다.
    """
    from pathlib import Path

    from webapp import app as webapp_app

    js = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    assert "th.__pbrSort = sort;" in js, "정렬 함수가 노출되지 않았다"
    assert "th.__pbrSort()" in js, "정렬 줄이 그 함수를 부르지 않는다"
    # 정렬 줄이 자기만의 비교 로직을 갖고 있으면 두 벌이 된다.
    bar = js[js.index("카드 모드 정렬 줄"):]
    bar = bar[:bar.index("})();")]
    assert "localeCompare" not in bar, "정렬 줄이 자체 비교 로직을 갖고 있다"
    assert "sort(function" not in bar, "정렬 줄이 자체 정렬을 하고 있다"


# ── /kpi 표 열 접기 ─────────────────────────────────────────────────

def test_kpi_표는_핵심_열만_기본이고_단추로_전체_열을_편다():
    """15열 표가 한눈에 안 들어와 실행·회차·개선률·이동거리·최장 작업만 남기고
    나머지는 .col-more로 접었다 — 단추와 대상 표가 실제로 템플릿에 같이 있어야
    접었다 펴는 스크립트가 붙을 자리가 있다.

    /kpi를 직접 호출하지 않는다 — 이 표는 rows가 있을 때만 렌더링되는데,
    이 테스트 모듈은 data/ 유무와 무관하게 통과해야 한다(파일 맨 위 설명).
    """
    from pathlib import Path

    from webapp import app as webapp_app

    kpi_html = (Path(webapp_app.__file__).parent / "templates" / "kpi.html").read_text(
        encoding="utf-8")

    assert "data-col-toggle" in kpi_html, "열 접기 단추가 없다"
    assert 'id="kpi-runs-table"' in kpi_html
    assert "col-more" in kpi_html, "접을 부가 열이 표시돼 있지 않다"
    # 핵심 열(개선률·이동거리·최장 작업)의 <th>에는 col-more가 없어야 한다
    for core in ("개선률", "이동거리", "최장 작업"):
        th = re.search(rf'<th[^>]*>[^<]*<span[^>]*>{core}<', kpi_html)
        assert th, f"{core} 열 머리글을 찾지 못했다"
        assert "col-more" not in th.group(0), f"핵심 열({core})이 접히게 돼 있다"


def test_열_접기_스크립트가_없으면_전부_보인다():
    """쪽 넘기기·정렬과 같은 원칙 — 스크립트가 꺼져 있으면 부가 열도 그대로
    보여야 한다. .col-more를 감추는 CSS 규칙마다 선택자에 .cols-collapsed가
    걸려 있는지 본다 — 없으면 스크립트 없이도(즉 늘) 숨는 규칙이라는 뜻이다."""
    import re
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    rules = re.findall(r"([^\n{]*\.col-more[^\n{]*)\{\s*display:\s*none", css)
    assert rules, ".col-more를 감추는 규칙을 찾지 못했다"
    for selector in rules:
        assert "cols-collapsed" in selector, (
            f".col-more를 늘 숨기는 규칙이 있다(cols-collapsed 밖): {selector.strip()}")


# ── /vehicles 누적 작업 시간 막대그래프 ─────────────────────────────

def test_차량별_누적_막대그래프가_작업량_많은_순으로_정렬된다():
    """표는 이미 있지만 행이 21개라 누가 몰렸는지 한눈에 안 보였다.

    hbar()는 받은 순서 그대로 그린다(정렬은 부르는 쪽 책임, test_charts.py에서
    확인) — 그러니 vehicles_page가 실제로 minutes 내림차순으로 정렬해 넘기는지는
    여기서 소스를 봐야 한다. 이 정렬을 빠뜨리면 vehicle_id 순서(표의 기본
    정렬)로 그려져 '몰린 차량이 위'가 거짓말이 된다.
    """
    import inspect

    from webapp import app as webapp_app

    source = inspect.getsource(webapp_app.vehicles_page)
    assert 'sort_values("minutes", ascending=False)' in source, (
        "차량별 누적을 minutes 내림차순으로 정렬하지 않고 그래프에 넘긴다")


def test_vehicles_화면에_막대그래프_자리가_있다():
    """/vehicles를 직접 호출하지 않는다 — ensure_fleet()이 빈 DB에도 차량
    21대를 채워 두어 workload 자체는 늘 비지 않으므로(회차 0건이면 balance만
    None), 이 테스트 모듈의 '데이터 유무와 무관히 통과' 전제와 맞지 않는다.
    템플릿에 그래프 카드 자리가 실제로 있는지만 정적으로 본다."""
    from pathlib import Path

    from webapp import app as webapp_app

    html = (Path(webapp_app.__file__).parent / "templates" / "vehicles.html").read_text(
        encoding="utf-8")

    assert "workload_svg" in html, "막대그래프를 넣을 자리가 템플릿에 없다"


# ── /vehicles 표 행 접기 ────────────────────────────────────────────

def test_차량별_누적_표는_상위_몇_행만_펴_둔다():
    """막대그래프가 '어디에 몰렸나'를 이미 답하므로 표는 세부 조회용이다.
    21행을 다 펼치면 그 아래 '회차별 배정 이력'까지 스크롤이 멀어진다."""
    from pathlib import Path

    from webapp import app as webapp_app

    html = (Path(webapp_app.__file__).parent / "templates" / "vehicles.html").read_text(
        encoding="utf-8")

    assert "data-row-limit" in html, "행 접기 표시가 없다"
    limit = re.search(r'data-row-limit="(\d+)"', html)
    assert limit and int(limit.group(1)) < 21, (
        "보유 대수(21)보다 크거나 같으면 접히지 않는다")


def test_행_접기_표는_서버가_이미_정렬해_보낸다():
    """DB는 vehicle_id 순으로 준다(db.vehicle_workload의 ORDER BY). 그대로
    접으면 V01~V08이라는 아무 뜻 없는 여덟 대가 펴진다 — 화면의 '상위 8대'가
    거짓말이 되고, 위 막대그래프와 순서도 어긋난다."""
    import inspect

    from webapp import app as webapp_app

    source = inspect.getsource(webapp_app.vehicles_page)
    assert '"workload": store.records(sorted_wl)' in source, (
        "표에 정렬 안 된 workload를 그대로 넘기고 있다")


def test_행_접기_스크립트가_없으면_전부_보인다():
    """열 접기·쪽 넘기기와 같은 원칙이다. 접기는 스크립트가 tr에 [hidden]을
    걸어서 하므로, CSS에 tr을 그냥 숨기는 규칙이 있으면 안 된다 — 카드 모드
    보정 규칙에도 [hidden]이 걸려 있는지 본다."""
    import re as _re
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    rules = _re.findall(r"([^\n{]*m-cards tr[^\n{]*)\{\s*display:\s*none", css)
    assert rules, "카드 모드에서 접힌 행을 숨기는 규칙을 찾지 못했다"
    for selector in rules:
        assert "[hidden]" in selector, (
            f"스크립트 없이도 행이 숨는 규칙이다: {selector.strip()}")


def test_행_접기가_정렬_뒤에도_다시_적용된다():
    """정렬하면 행 순서가 바뀐다. 처음 고른 행을 그대로 두면 정렬해 놓고도
    아까 숨은 행이 계속 숨어, 새 순서의 상위 N행이 안 보인다(쪽 넘기기가
    __pbrPagerRefresh를 다시 부르는 것과 같은 이유)."""
    from pathlib import Path

    from webapp import app as webapp_app

    js = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    assert "__pbrRowsRefresh" in js
    # 정렬이 끝난 자리 = 쪽 넘기기를 다시 부르는 곳(정의부가 아니라 호출부)
    call = js.index("box.__pbrPagerRefresh()")
    assert "__pbrRowsRefresh" in js[call:call + 400], (
        "정렬 뒤에 행 접기를 다시 적용하지 않는다")


# ── 접기 상태 기억 ──────────────────────────────────────────────────

def test_접기_상태를_기억한다():
    """열을 펴 놓고 링크를 눌렀다 돌아오면 다시 접혀 있었다. 테마·모바일 모드와
    같은 pbr-* 열쇠를 쓴다."""
    from pathlib import Path

    from webapp import app as webapp_app

    js = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    assert "pbr-fold-" in js, "접기 상태를 저장하지 않는다"
    assert "pbrRecall" in js and "pbrRemember" in js
    # 열·행 접기가 둘 다 쓰는가
    assert '"col-" +' in js and '"row-" +' in js


def test_저장이_막혀도_접기는_동작한다():
    """프라이빗 모드에서는 localStorage 접근 자체가 예외를 던진다. 테마가
    try/catch로 감싼 것과 같은 이유 — 기억이 안 될 뿐 기능은 돌아야 한다."""
    from pathlib import Path

    from webapp import app as webapp_app

    js = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    for fn in ("pbrRecall", "pbrRemember"):
        body = js[js.index("function " + fn):]
        body = body[:body.index("\n  }") + 4]
        assert "try {" in body and "catch" in body, f"{fn}이 저장 실패를 안 막는다"


def test_정렬은_일부러_기억하지_않는다():
    """남이 보낸 링크를 열었을 때 내가 예전에 걸어 둔 정렬이 얹히면, 보낸 사람이
    말한 순서와 다른 화면을 보게 된다. 접기('얼마나 보여줄까')와 달리 정렬은
    '무엇을 말하느냐'를 바꾸므로 남기지 않는다."""
    from pathlib import Path

    from webapp import app as webapp_app

    js = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    # 1.26.316부터 정렬 초기화는 새 본문에도 다시 걸도록 `root`를 받는다(제자리 바꾸기).
    start = js.index('root.querySelectorAll("table[data-sortable]")')
    sort_block = js[start:js.index("__pbrSortable", start)]
    assert "pbrRemember" not in sort_block and "localStorage" not in sort_block, (
        "정렬이 저장되고 있다")


# ── 명암비 (WCAG 2.1 AA) ────────────────────────────────────────────

def _luminance(hex_color: str) -> float:
    """WCAG 상대 휘도."""
    h = hex_color.lstrip("#")
    parts = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    parts = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in parts]
    return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]


def _contrast(fg: str, bg: str) -> float:
    a, b = _luminance(fg), _luminance(bg)
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


def _tokens(block: str) -> dict:
    """`--이름: 값;` 을 모아 온다."""
    return dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})\s*;", block))


def _css(name: str = "base.html") -> str:
    """템플릿 원문 — **토큰 조각(`_tokens.html`)은 펼쳐서** 돌려준다 (1.26.307).

    색 토큰은 관제 화면과 현장 앱이 함께 읽도록 조각으로 뗐다. 펼치지 않으면
    아래 명암비 시험들이 `:root` 블록을 못 찾고, 찾더라도 엉뚱한 규칙을 잰다.
    Jinja 주석은 화면에 실리지 않으므로 렌더처럼 걷어 낸다."""
    from pathlib import Path

    from webapp import app as webapp_app

    templates = Path(webapp_app.__file__).parent / "templates"
    text = (templates / name).read_text(encoding="utf-8")
    tokens = re.sub(r"\{#.*?#\}", "", (templates / "_tokens.html").read_text(
        encoding="utf-8"), flags=re.S)
    return text.replace('{% include "_tokens.html" %}', tokens)


def test_흐린_글자색이_라이트_모드에서_읽힌다():
    """--ink-4는 .hint·.sub·.empty·.step-note·눈금처럼 **뜻이 있는 글자**를
    칠한다. 장식이 아니므로 WCAG AA(본문 4.5:1)를 지켜야 한다.

    Apple의 2차 회색 #86868b는 라이트에서 흰 바탕 3.62:1, 오프화이트 3.33:1로
    미달이었다(1.26.102). 두 바탕 모두에서 재는 이유는 오프화이트가 더 빡빡해
    흰 바탕만 보면 통과로 착각하기 때문이다."""
    css = _css()
    light = css[css.index(":root"):css.index("@media (prefers-color-scheme: dark)")]
    tok = _tokens(light)

    ink4 = tok["ink-4"]
    for bg_name in ("canvas", "parchment"):
        ratio = _contrast(ink4, tok[bg_name])
        assert ratio >= 4.5, (
            f"--ink-4({ink4})가 --{bg_name}({tok[bg_name]}) 위에서 {ratio:.2f}:1 — "
            "4.5:1이 필요하다")


def test_파랑_위의_글자가_두_테마_모두에서_읽힌다():
    """--on-blue는 '파랑 위에 놓이는 글자' 토큰이고, --blue를 채움색으로 쓰는
    단추·현재 위치에만 쓰인다.

    다크의 #2997ff는 Apple이 **글자색**으로 정의한 파랑이라 그 위에 흰 글자를
    얹으면 3.02:1이었다(1.26.102). 파랑을 어둡게 해서는 못 푼다 — 흰 글자가
    통과할 만큼 어둡게 하면 이번엔 링크 글자가 어두운 바탕에서 깨진다."""
    css = _css()
    light = css[css.index(":root"):css.index("@media (prefers-color-scheme: dark)")]
    dark = css[css.index('[data-theme="dark"]'):]
    dark = dark[:dark.index("}")]

    for label, block in (("라이트", light), ("다크", dark)):
        tok = _tokens(block)
        ratio = _contrast(tok["on-blue"], tok["blue"])
        assert ratio >= 4.5, (
            f"{label}: --on-blue({tok['on-blue']})가 --blue({tok['blue']}) 위에서 "
            f"{ratio:.2f}:1 — 4.5:1이 필요하다")


def test_예산_초과_행의_글자는_흐리지_않다():
    """붉은 바탕(--critical-soft) 위에서 --ink-3은 4.42:1로 미달이다. 바탕을
    밝혀 맞추면 경고 색이 흐려지므로 반대로 간다 — **읽어야 하는 행**이라
    글자를 진하게 한다."""
    css = _css()
    assert "tr.over-budget .muted" in css, "예산 초과 행의 흐린 글자를 안 살리고 있다"
    rule = css[css.index("tr.over-budget .muted"):]
    rule = rule[:rule.index("}")]
    assert "--ink-2" in rule, "초과 행 글자를 --ink-2로 진하게 하지 않았다"


def test_경고문_속_흐린_글자와_링크가_두_테마에서_읽힌다():
    """🔴 axe가 둘을 물었다 — 둘 다 1.26.195 전부터 있었다 (1.26.220).

    ① `/vehicles` 예산 초과 경고(`.alert.bad`) 속 `.muted`가 `--ink-3`이라 붉은 바탕 위
    4.42:1로 미달이었다. 위 `tr.over-budget`과 같은 처방 — 경고문 안에서는 `--ink-2`다.
    세 경고 바탕(주의·위험·완료) × 두 테마에서 4.5:1을 넘는지 토큰 값으로 잰다.

    ② **다크에서만** 경고문·카드 바닥·절 머리말 속 링크가 주변 글자와 2.76:1이었다
    (`link-in-text-block`, 기준 3:1). 밑줄 목록에 세 곳이 빠져 있었고 1.26.126 스캔은
    라이트만 봤다. 단추 모양 링크(`.btn`)는 밑줄에서 빼야 한다.
    """
    css = _css()
    i = css.index(".alert .muted")
    assert "--ink-2" in css[i:css.index("}", i)], "경고문 속 흐린 글자를 진하게 하지 않았다"

    light = css[css.index(":root"):css.index("@media (prefers-color-scheme: dark)")]
    dark = css[css.index('[data-theme="dark"]'):]
    dark = dark[:dark.index("}")]
    for label, block in (("라이트", light), ("다크", dark)):
        tok = _tokens(block)
        for bg in ("warning-soft", "critical-soft", "good-soft"):
            ratio = _contrast(tok["ink-2"], tok[bg])
            assert ratio >= 4.5, (
                f"{label}: --ink-2({tok['ink-2']})가 --{bg}({tok[bg]}) 위에서 "
                f"{ratio:.2f}:1 — 4.5:1이 필요하다")

    i = css.index(".muted a, .hint a, .empty a")
    selectors = css[i:css.index("{", i)]
    for where in (".alert a:not(.btn)", ".card-foot a:not(.btn)", ".section-lead a:not(.btn)"):
        assert where in selectors, f"{where}: 문장 속 링크가 색만으로 말한다"


# ── 인쇄 ────────────────────────────────────────────────────────────

def test_인쇄하면_접어_둔_것이_전부_펴진다():
    """화면의 접기·쪽 넘기기는 좁은 화면을 위한 편의지 내용을 줄이는 것이
    아니다. 그런데 종이에는 스크롤도 단추도 없어서, 접힌 채로 인쇄하면 남은
    것을 볼 방법이 아예 없다.

    실측(1.26.102): /vehicles 21대 중 8대, /kpi 15열 중 5열, /data 156행 중
    50행만 찍히고 있었다. 화면에는 단추가 있으니 아무도 눈치채지 못했다."""
    css = _css()
    printed = css[css.index("@media print"):]

    for needle, what in (
        ("table.rows-collapsed tbody tr[hidden]", "행 접기"),
        ("table.cols-collapsed .col-more", "열 접기"),
        ("[data-page-item][hidden]", "쪽 넘기기"),
    ):
        assert needle in printed, f"인쇄에서 {what}를 펴지 않는다"


def test_인쇄하면_화면_골격이_빠진다():
    """내비 세 줄(44+53+52px)이 첫 장 위를 먹고, 종이에서 누를 수 없는 필터
    칩·쪽 단추가 그대로 찍혔다. `.no-print`를 템플릿마다 붙이게 두면 빠뜨린다 —
    실제로 orders.html에만 9개 있었고 나머지 화면은 0개였다(1.26.102).
    그래서 **선택자로** 건다."""
    css = _css()
    printed = css[css.index("@media print"):]

    for sel in ("header.global-nav", "nav.flow-nav", "nav.group-nav", "nav.tabbar", "footer.site",
                ".filterbar", ".pickbar", ".pager", ".col-toggle-wrap", ".row-more-wrap"):
        assert sel in printed, f"인쇄에서 {sel}를 감추지 않는다"


def test_고르기_상자는_밖을_누르거나_Esc로_닫히고_펴는_링크에는_닫히지_않는다():
    """고르기 상자(1.26.306)의 판은 떠 있어 본문을 밀지 않는 대신 스스로 닫히지 않는다.

    Esc는 **부가 창 규약**(가장 나중에 연 것 하나, 1.26.177)에 올려야 한다 — 따로 keydown을
    달면 표 창과 한 번에 같이 닫힌다. 그리고 '다른 실행 고르기'(`data-open-fold`)는 상자를
    펴러 누르는 링크라, 같은 클릭을 '밖을 눌렀다'로 세면 편 것이 바로 닫힌다.

    고른 항목은 **판 안에서만** 굴린다 — `scrollIntoView`는 페이지까지 굴려, 그 링크의 부드러운
    앵커 이동(`#kpi-runs`)을 도중에 끊고 표 제목을 화면 바닥에 세웠다(브라우저 확인에서 재현)."""
    js = _css()
    block = js[js.index("고르기 상자 닫기"):]
    block = block[:block.index("})();")]

    assert "pushEscLayer(fn)" in block and "popEscLayer(fn)" in block, "Esc를 부가 창 스택에 안 올렸다"
    assert 'closest("a[data-open-fold]")' in block, "펴는 링크를 누르면 같은 클릭에 도로 닫힌다"
    assert "relatedTarget" in block, "초점이 판 밖으로 나가도 닫히지 않는다"
    assert "panel.scrollTop" in block, "고른 항목이 긴 판 아래로 숨는다"
    assert "scrollIntoView(" not in block, "페이지까지 굴리면 앵커 이동이 끊긴다"


# ── 표 팝업이 좁은 화면을 넘지 않는다 ───────────────────────────────

def test_표_팝업은_좁은_화면에서_자리를_고정하지_않는다():
    """좁은 화면의 표 팝업은 아래에서 올라오는 판이라 자리를 CSS가 잡는다
    (left:0; right:0). pin()이 right를 auto로 바꾸면 그 묶음이 풀려 폭이 내용에
    맞춰 늘어난다 — 실측(1.26.102): 390px 화면에서 판이 1072px이 되고 창도 판도
    가로로 밀리지 않아 **25열 중 16열을 볼 방법이 없었다.**

    drag()는 이미 같은 이유로 좁은 화면을 건너뛰었다 — open()만 빠져 있었다."""
    js = _css()

    assert "NARROW_PANEL" in js, "좁은 화면 판정을 공유하지 않는다"
    open_fn = js[js.index("function open() {"):]
    open_fn = open_fn[:open_fn.index("function close()")]
    assert "NARROW_PANEL" in open_fn, (
        "좁은 화면에서도 자리를 고정하고 있다(pin/clamp)")
    assert "clamp(panel)" in open_fn


# ── 잘림 규칙을 문장에 쓰지 않는다 ──────────────────────────────────

def test_설명_문장에는_파일명용_잘림_클래스를_쓰지_않는다():
    """.step-file은 파일명 전용이다 — nowrap + ellipsis라 한 줄을 넘으면 잘린다.
    /runs/{id}의 'pipeline/step1_cluster/top_st_clustering.py'처럼 뒤가 잘려도 알아볼 수
    있는 값에는 맞지만, /guide가 같은 클래스를 **설명 문장**에 써서 여덟 줄이
    말줄임표로 잘려 있었다(1.26.99). 처음 쓰는 사람을 위한 화면인데 정작
    설명이 안 보였다."""
    from pathlib import Path

    from webapp import app as webapp_app

    guide = (Path(webapp_app.__file__).parent / "templates" / "guide.html").read_text(
        encoding="utf-8")

    assert "step-file" not in guide, (
        "설명 문장에 파일명용 잘림 클래스(.step-file)를 쓰고 있다 — .step-note를 써라")
    assert "step-note" in guide, "설명용 클래스가 안 쓰이고 있다"


def test_설명용_클래스는_줄을_접는다():
    """.step-note는 .step-file과 한 글자만 다른 이름이라, 규칙까지 베껴 오면
    고친 의미가 없다. 접히는지(normal)와 한국어 낱말이 안 쪼개지는지를 본다."""
    import re as _re
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    block = _re.search(r"\.step-note\s*\{([^}]*)\}", css)
    assert block, ".step-note 규칙이 없다"
    body = block.group(1)
    assert "white-space: normal" in body, "설명이 한 줄로 눌린다"
    assert "text-overflow" not in body, "설명을 말줄임표로 자르고 있다"
    assert "keep-all" in body, "한국어 낱말이 줄 끝에서 쪼개진다"

    # 파일명 쪽은 그대로여야 한다 — 이쪽까지 풀면 /runs/{id} 배치가 무너진다
    fileblock = _re.search(r"\.step-file\s*\{([^}]*)\}", css)
    assert fileblock and "nowrap" in fileblock.group(1), (
        "파일명 잘림 규칙까지 같이 풀렸다")


# ── 긴 파일 경로의 이름 안내 ────────────────────────────────────────

def test_긴_경로는_파일_이름을_따로_알린다():
    """원천 CSV 경로가 칸보다 88px 길어, 좁은 화면에서는 'data/raw_data/…'만
    보이고 어느 달 자료인지 말해 주는 이름이 밀려 있었다(1.26.99).

    값을 고칠 수 있는 칸이라 서버가 미리 적어 둘 수 없다 — 고치는 순간
    어긋난다. 스크립트가 지금 값에서 뽑고, 넘칠 때만 보여준다."""
    from pathlib import Path

    from webapp import app as webapp_app

    templates = Path(webapp_app.__file__).parent / "templates"
    index = (templates / "index.html").read_text(encoding="utf-8")
    js = (templates / "base.html").read_text(encoding="utf-8")

    assert 'id="f-raw-name"' in index, "파일 이름을 적을 자리가 없다"
    assert "hidden" in index[index.index('id="f-raw-name"'):
                             index.index('id="f-raw-name"') + 40], (
        "처음부터 보이면 안 된다 — 넘칠 때만 뜬다")

    assert 'getElementById("f-raw-name")' in js
    # 넘칠 때만 — 데스크톱에서 같은 말을 두 번 하지 않는다
    assert "scrollWidth > input.clientWidth" in js, (
        "넘침을 재지 않고 늘 보여주고 있다")
    # 값이 바뀌면 따라간다
    assert 'input.addEventListener("input"' in js, "값을 고쳐도 안 따라간다"
    # 윈도우 역슬래시 경로에서도 이름을 뽑는다
    assert r"split(/[\\/]/)" in js, (
        "역슬래시 경로에서 이름을 못 뽑는다 — 윈도우 경로가 통째로 이름이 된다")


# ── 원천 CSV가 DB 기간과 겹치면 안 쓰인다는 것을 밝힌다 (1.26.184) ──────────

def test_db에_있는_기간이면_원천_csv가_흐려진다(client, monkeypatch):
    """`db.read_rental_source()`는 기간이 DB에 있으면 CSV 경로를 아예 안 본다.

    예전에는 '순수요 기간'을 고르고 나서도 '원천 대여 이력 CSV' 칸이 늘 멀쩡해
    보여, 채워 넣은 값이 조용히 무시되는 죽은 입력이었다. 폼이 그 사실을
    스크립트로 반영하는지 본다 — 정적 문자열이 아니라 실제 선택에 반응하는
    부분이라 JS 존재만 확인한다(값이 실제로 disabled 되는지는 브라우저에서
    확인했다).
    """
    import json

    from webapp import store

    monkeypatch.setattr(store, "periods_with_rentals", lambda: frozenset({"26년 03월"}))

    body = client.get("/run").text
    assert 'data-periods-in-db=' in body, "DB 적재 기간 목록을 폼에 안 실었다"
    # tojson은 한글을 \uXXXX로 이스케이프한다(ensure_ascii) — 그 형태로 확인한다.
    assert json.dumps("26년 03월")[1:-1] in body, "폼에 실은 값이 넘긴 기간과 다르다"

    assert 'id="f-raw-note"' in body, "안내 자리가 없다"
    assert "raw.disabled = known" in body, "고른 기간이 DB에 있어도 칸을 안 흐린다"


def test_db_적재_목록_조회는_store_계층을_거친다():
    """`webapp/`에서 `db.py`를 직접 아는 곳은 `store.py` 하나여야 한다(1.26.110).

    이 조회도 예외가 아니다 — `app.py`가 `db.rental_periods()`를 직접 부르면
    계층 규약이 새 기능에서부터 깨진다.
    """
    import inspect

    from webapp import app as app_module

    src = inspect.getsource(app_module)
    assert "db.rental_periods" not in src, "app.py가 db.py를 직접 부른다"
    assert "store.periods_with_rentals()" in src


# ── 빈 상태 규약 ────────────────────────────────────────────────────

def test_빈_상태는_무엇이_없는지와_어떻게_채우는지를_같이_말한다():
    """'아직 실행한 작업이 없습니다'처럼 사실만 적은 안내는 처음 온 사람에게
    다음 걸음을 알려 주지 않는다. .empty 문단마다 링크가 하나는 있어야 한다
    — 대부분 /run이고, 필터 때문에 빈 자리는 필터를 푸는 링크다."""
    from pathlib import Path

    from webapp import app as webapp_app

    templates = Path(webapp_app.__file__).parent / "templates"
    missing = []
    for path in sorted(templates.glob("*.html")):
        html = path.read_text(encoding="utf-8")
        # <p class="empty"> ... </p> 한 덩어리씩
        for block in re.findall(r'<p class="empty">(.*?)</p>', html, re.S):
            if "<a " not in block:
                missing.append(f"{path.name}: {' '.join(block.split())[:50]}")

    assert not missing, "빠져나갈 링크가 없는 빈 상태가 있다:\n" + "\n".join(missing)


def test_그래프가_빌_때도_자리와_이유가_남는다():
    """워크로드 그래프를 통째로 감추면 '왜 안 보이지'를 화면에서 알 수 없다.
    카드는 늘 두고 안쪽만 그래프↔안내로 갈린다."""
    from pathlib import Path

    from webapp import app as webapp_app

    html = (Path(webapp_app.__file__).parent / "templates" / "vehicles.html").read_text(
        encoding="utf-8")

    card = html[html.index("누적 작업 시간"):]
    card = card[:card.index("</div>") + 6]
    assert "{% else %}" in card, "그래프가 없을 때의 안내가 카드 안에 없다"
    # 카드 자체가 if로 감싸여 사라지면 안 된다
    before = html[:html.index('<div class="card viz-card viz-compact">')]
    assert not before.rstrip().endswith("{% if workload_svg %}"), (
        "그래프 카드가 통째로 사라지게 돼 있다")


# ── /view 지도 iframe 실패 안내 ──────────────────────────────────────

def test_지도_iframe이_안_뜨면_안내문으로_바뀐다():
    """folium 지도는 CDN에서 Leaflet을 받는다 — 인터넷이 끊기면 iframe 안이
    빈 채로 남는데, 로컬 HTML 자체는 200으로 열려서 서버는 실패를 모른다.
    그래서 판정은 스크립트가 브라우저에서 한다: base.html에 그 로직이
    실제로 있는지, view.html에 판정 대상(iframe)과 안내문이 짝으로 있는지 본다."""
    from pathlib import Path

    from webapp import app as webapp_app

    templates = Path(webapp_app.__file__).parent / "templates"
    view_html = (templates / "view.html").read_text(encoding="utf-8")
    base_js = (templates / "base.html").read_text(encoding="utf-8")

    assert "data-map-frame" in view_html
    assert "data-map-fallback" in view_html
    assert "hidden" in view_html[view_html.index("data-map-fallback"):
                                  view_html.index("data-map-fallback") + 60], (
        "안내문이 처음부터 보이면 안 된다 — 지도가 뜨는 보통 경우에도 뜬다")

    assert "contentWindow" in base_js and ".L)" in base_js, (
        "Leaflet 전역(window.L) 존재로 성패를 판정하는 로직이 없다")
    assert "frame.hidden = true" in base_js and "fallback.hidden = false" in base_js


def test_지도_안내문을_찾는_길이_감싸는_요소에_기대지_않는다():
    """**자리를 가정하면 마크업이 바뀔 때 조용히 죽는다.**

    예전 스크립트는 `frame.nextElementSibling`이 안내문이라고 가정했다.
    그 뒤 /maps가 iframe을 `<figure>`로 감싸면서 바로 다음 형제가
    `<figcaption>`이 되었고, 검사에서 조용히 빠져나가 **안내가 한 번도
    뜨지 않았다** — 인터넷이 끊기면 흰 상자 세 개만 남았다. 같은 파일을
    /view로 열면 정상이라 더 안 보였다.

    두 화면 모두 iframe과 안내문을 짝으로 갖고 있어야 하고, 스크립트는
    형제 자리가 아니라 **찾아서** 짝을 지어야 한다.
    """
    from pathlib import Path

    from webapp import app as webapp_app

    templates = Path(webapp_app.__file__).parent / "templates"
    base_js = (templates / "base.html").read_text(encoding="utf-8")

    # 두 화면 다 짝이 있어야 한다 — maps.html이 빠져 있어서 놓쳤다.
    for name in ("view.html", "maps.html"):
        html = (templates / name).read_text(encoding="utf-8")
        assert "data-map-frame" in html, f"{name}에 판정 대상 iframe이 없다"
        assert "data-map-fallback" in html, f"{name}에 안내문이 없다"

    # 인접 형제만 보고 포기하면 안 된다.
    assert "querySelector" in base_js, (
        "안내문을 형제 자리로만 찾고 있다 — 감싸는 요소가 바뀌면 죽는다")
    idx = base_js.index("data-map-frame")
    scope = base_js[idx:idx + 900]
    assert "closest(" in scope or "querySelector" in scope, (
        "지도 안내문을 찾는 자리에서 탐색이 아니라 자리 가정을 쓰고 있다")


# ─────────── 400% 확대에서 낱말이 쪼개지지 않는지 (1.26.114) ───────────

def test_내비_단추_라벨이_접히지_않는다():
    """`white-space: nowrap`이 옆의 `.util` 링크에는 있고 단추에는 없었다.

    1280px을 **400% 확대**하면 CSS 폭이 320px이 된다(WCAG 1.4.10이 보는 폭).
    거기서 이 단추만 눌려 라벨 "넓게"가 **한 글자씩 세로로** 섰다 — 폭 13px,
    두 줄. 자리가 모자라서가 아니었다(내비 자식 합 176px / 320px): 글자가
    접히니 상자가 44 → 54px로 커져 내비 한 줄의 높이까지 어긋났다.

    가로 스크롤 검사로는 못 잡는다 — 줄바꿈이 넘침을 흡수해 버리기 때문이다.
    """
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    block = css[css.index(".theme-toggle {"):]
    block = block[:block.index("}")]
    assert "white-space: nowrap" in block, (
        "내비 단추가 접힐 수 있다 — 좁은 폭에서 라벨이 글자 단위로 세로로 선다")
    assert "flex-shrink: 0" in block, (
        "flex가 단추를 글자 폭 아래로 줄일 수 있다")


def test_설명표_코드가_필요할_때만_끊긴다():
    """`word-break: break-all`은 **다음 줄에 통째로 들어갈 토큰도** 갈랐다.

    400% 확대(320px)에서 `_05_10`·`--day-type`이 두 동강 났다(실측).
    `overflow-wrap: anywhere`는 먼저 토큰째 다음 줄로 내리고, 그래도 안
    맞을 때만 쪼갠다 — 넘침은 여전히 막으면서 멀쩡한 토큰은 살린다.
    """
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    i = css.index(".table-prose code {")
    rule = css[i:css.index("}", i)]
    assert "overflow-wrap: anywhere" in rule, "긴 코드가 열을 넘칠 수 있다"
    assert "break-all" not in rule, (
        "break-all은 다음 줄에 들어갈 토큰까지 글자 단위로 가른다")


# ─────────── axe-core 자동 스캔이 잡은 것 (1.26.126) ───────────
#
# 8개 화면·데스크톱/모바일 양쪽을 axe-core(wcag2a/aa·wcag21aa)로 훑어 나온
# 것이다. 이전 접근성 축(넘침·터치 타깃·명암비·400% 확대)은 전부 사람이
# Playwright로 눈으로 본 것이었고, 도구로 자동 스캔한 것은 이번이 처음이다.

def test_풍선이_비어_있을_때는_보조기기에서_숨는다():
    """`#tipbox`는 role="tooltip"인 채 **늘 DOM에 있다**(opacity:0일 뿐

    display:none이 아니다). 뜨기 전에는 이름 없는 빈 툴팁으로 노출됐다
    (axe aria-tooltip-name). show()/hide()가 aria-hidden을 켜고 끈다.
    """
    from pathlib import Path

    from webapp import app as webapp_app

    html = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    i = html.index('<div id="tipbox"')
    tag = html[i:html.index(">", i)]
    assert 'aria-hidden="true"' in tag, "빈 채로 시작할 때도 보조기기에 노출된다"

    assert 'box.removeAttribute("aria-hidden")' in html, "떠 있을 때 다시 보이게 해야 한다"
    assert 'box.setAttribute("aria-hidden", "true")' in html, "닫힐 때 다시 감춰야 한다"


def test_문장_속_링크는_색만으로_말하지_않는다():
    """`.muted`·`.hint`·`.empty`는 설명문 한가운데 링크가 섞여 있다.

    기본 `a`는 :hover에서만 밑줄이 붙는데(옆의 평범한 글과 색만 다르다), 이
    세 곳은 문장 속 인라인 링크라 hover 전에는 색맹이면 못 알아본다
    (axe link-in-text-block). /run·/kpi·/guide·/api·/maps(figcaption)에
    실제로 이런 링크가 있다.
    """
    from pathlib import Path

    from webapp import app as webapp_app

    css = (Path(webapp_app.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8")

    i = css.index(".muted a, .hint a, .empty a")
    rule = css[i:css.index("}", i)]
    assert "text-decoration: underline" in rule


# ───────────────────── 수거·배송 색 (1.26.107) ─────────────────────

def test_수거_배송_색이_두_테마_모두에서_읽힌다():
    """수거·배송은 **범주색**이고, 표의 글자를 칠하므로 본문 4.5:1이 필요하다.

    두 바탕을 다 재는 이유는 대조 표가 판정에 따라 행 배경을 바꾸기 때문이다
    (`tr.bad`=--critical-soft, `tr.warn`=--warning-soft). 흰 바탕만 보면
    통과로 착각한다 — 실제로 가장 빡빡한 것은 붉은 바탕이다."""
    css = _css()
    light = css[css.index(":root"):css.index("@media (prefers-color-scheme: dark)")]
    dark = css[css.index('[data-theme="dark"]'):]
    dark = dark[:dark.index("}")]

    for label, block in (("라이트", light), ("다크", dark)):
        tok = _tokens(block)
        for ink in ("pick-ink", "drop-ink"):
            assert ink in tok, f"{label} 블록에 --{ink}가 없다"
            for bg in ("canvas", "parchment", "warning-soft", "critical-soft"):
                ratio = _contrast(tok[ink], tok[bg])
                assert ratio >= 4.5, (
                    f"{label}: --{ink}({tok[ink]})가 --{bg}({tok[bg]}) 위에서 "
                    f"{ratio:.2f}:1 — 4.5:1이 필요하다")


def test_수거_배송에_예약된_색을_빌려_쓰지_않는다():
    """`--good-ink`는 상태 전용이고 `--blue`는 상호작용 전용이다
    (docs/구현/DESIGN.md). 범주를 그 색으로 칠하면 두 가지가 어긋난다 —
    규약이 깨지고, 무엇보다 **지도는 파랑이 수거**라 같은 파랑이 두 화면에서
    반대 작업을 뜻하게 된다(1.26.107에서 실제로 그랬다)."""
    css = _css("orders.html")
    assert "td.pick { color: var(--pick-ink)" in css, "수거가 범주색을 안 쓴다"
    assert "td.drop { color: var(--drop-ink)" in css, "배송이 범주색을 안 쓴다"
    assert "td.drop { color: var(--blue)" not in css, "배송이 상호작용색을 빌려 쓴다"
    assert "td.pick { color: var(--good-ink)" not in css, "수거가 상태색을 빌려 쓴다"


def test_지도와_웹이_수거_배송을_같은_색상으로_칠한다():
    """색 값 자체는 다르다 — 지도는 **채운 원**이라 순색을 쓰고 웹은 **글자**라
    명암비를 맞춘 값을 쓴다. 같아야 하는 것은 **어느 쪽이 따뜻한 색인가**다.
    지도에서 수거가 파랑인데 웹에서 배송이 파랑이면 기사가 반대로 간다."""
    import mapviz

    css = _css()
    light = _tokens(css[css.index(":root"):css.index("@media (prefers-color-scheme: dark)")])

    def _hue_is_warm(hex_color: str) -> bool:
        h = hex_color.lstrip("#")
        r, _, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
        return r > b

    assert _hue_is_warm(mapviz.DROP_COLOR), "지도의 배송이 따뜻한 색이 아니다"
    assert not _hue_is_warm(mapviz.PICK_COLOR), "지도의 수거가 차가운 색이 아니다"
    assert _hue_is_warm(light["drop-ink"]), "웹의 배송이 지도와 반대 계열이다"
    assert not _hue_is_warm(light["pick-ink"]), "웹의 수거가 지도와 반대 계열이다"


def test_불균형_지도가_색을_직접_박지_않는다():
    """세 지도와 웹이 한 벌을 쓰게 하는 것이 mapviz.py의 존재 이유다.
    `'red'`/`'blue'`를 파일에 박으면 한쪽만 고쳐지고 다시 갈라진다."""
    from pathlib import Path

    import mapviz

    src = (Path(mapviz.__file__).parent / "pipeline" / "step4_metrics" / "imbalance.py").read_text(
        encoding="utf-8")
    # ⚠️ 함수 이름을 틀리게 적으면 **조용히 파일 전체를 훑는다.** 예전에는
    # 없는 이름(`make_imbalance_map`)을 찾고 있어서 `if ... else 0` 때문에
    # 범위 좁히기가 한 번도 동작하지 않았다 — 통과는 했지만 우연이었다.
    marker = "def demand_satisfaction_map"
    assert marker in src, f"{marker}를 찾지 못했다 — 함수 이름이 바뀌었나?"
    body = src[src.index(marker):]
    assert "color = 'red'" not in body and 'color = "red"' not in body, \
        "불균형 지도가 색을 직접 박고 있다"
    assert "DROP_COLOR" in body and "PICK_COLOR" in body, \
        "불균형 지도가 mapviz의 색을 안 쓴다"
    assert "Drop —" not in body and "Pick —" not in body, \
        "범례가 아직 영어 용어를 쓴다"


# ───────────────── 조용히 거짓말하지 않는다 (1.26.107) ─────────────────

def test_문턱을_넘은_타일_값에_색_규칙이_있다():
    """home.html은 예산을 넘으면 `class="value bad"`를 붙인다. 그런데 CSS에는
    `.delta.bad`만 있고 `.value.bad`가 **없었다** — 122.8분(예산 120분)이
    평범한 검은 글씨로 떴다(1.26.107). 클래스를 붙이는 쪽과 칠하는 쪽이
    갈리면 화면은 경고했다고 믿으면서 아무것도 안 한다."""
    home = _css("home.html")
    # 결측이면 비교하지 않는다(1.26.262) — 판정은 `over`에 모아 두고 그것을 붙인다.
    assert "last.max_minutes is not none and last.max_minutes > last.budget" in home
    assert 'class="value {% if over %}bad{% endif %}"' in home, "홈이 초과 표시를 안 붙인다"
    assert ".tile .value.bad" in _css(), "초과 타일 값을 칠하는 규칙이 없다"


def test_배정_이력을_말없이_자르지_않는다():
    """상한을 두는 것은 맞다(실행마다 쌓인다). 자른 것을 **안 말하는 것**이
    틀렸다 — 86건 중 60건만 보여 주고 표가 그냥 끝났다(1.26.107).

    ⚠️ **말하는 것만으로는 모자랐다**(1.26.116). 200건에서 자르고 "N건 더
    있습니다"라고만 적으니, 실행이 12건만 쌓여도 그 안내가 늘 참이 되고
    나머지에는 닿을 길이 없었다. 지금 지키는 것은 *"잘렸다고 말하는가"* 가
    아니라 **"나머지로 가는 길이 있는가"** 다.
    """
    from pathlib import Path

    from webapp import app as webapp_app

    src = Path(webapp_app.__file__).read_text(encoding="utf-8")
    assert ".head(60)" not in src and ".head(ASSIGNMENT_LIMIT)" not in src, \
        "옛 상한이 남아 있다"
    assert "ASSIGNMENTS_PER_PAGE" in src, "라우트가 쪽 크기를 안 정한다"

    html = _css("vehicles.html")
    assert "전체 {{ assignments_total | num }}건" in html, "전체가 몇 건인지 안 말한다"
    assert "page={{ page + 1 }}" in html and "page={{ page - 1 }}" in html, \
        "나머지로 가는 길(쪽 넘기기)이 없다"


def test_실행_종류를_라벨_하드코딩으로_짐작하지_않는다():
    """예전에는 웹 라우트 안의 목록으로 실험 여부를 짐작했고, 목록에 없던
    `obs-cmp-1520`이 경고 없이 첫 화면 헤드라인에 올라왔다(1.26.107)."""
    from pathlib import Path

    from webapp import app as webapp_app

    src = Path(webapp_app.__file__).read_text(encoding="utf-8")
    assert '"g3000"' not in src and '"z199"' not in src, \
        "라우트에 라벨 하드코딩 목록이 남아 있다"
    assert "store.run_kind(" in src, "실행 종류를 저장소 계층에서 안 읽는다"


def test_웹이_db를_직접_열지_않는다():
    """`webapp/`에서 `db.py`를 아는 곳은 `store.py` 하나여야 한다 —
    "새 데이터 API는 store.load()를 써라"(pbr-pipeline 규약). 라우트가
    직접 `db.session()`을 열면 그 계층이 있는 이유가 없어진다(1.26.110)."""
    from pathlib import Path

    from webapp import app as webapp_app

    # `kpi_view.py`는 1.19.3부터 1.26.272까지 **알려진 예외**였다(`db.load_backtest`·
    # `db.load_frame` 직접 호출, TODO P3). 1.26.273에서 `store.backtest()`·
    # `store.net_demand()`로 옮겨 예외가 store.py 하나로 줄었다.
    KNOWN = {"store.py"}

    webapp_dir = Path(webapp_app.__file__).parent
    offenders = []
    for path in sorted(webapp_dir.glob("*.py")):
        if path.name in KNOWN:
            continue
        for num, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]     # 주석 속 `db.py` 언급은 봐준다
            if re.search(r"(^|\s)import db(\s|$)", code) or "db.session(" in code:
                offenders.append(f"{path.name}:{num}: {line.strip()}")

    assert not offenders, "store.py 말고도 db를 직접 쓰는 곳이 있다:\n" + "\n".join(offenders)


def test_계획이_아닌_실행은_계획_필터에_안_뜬다():
    """도로 시간 수집기도 `runs`에 행을 남긴다. 필터 칩으로 내면 계획인 척
    섞여 있다가 눌러 보면 지표도 배정도 없는 빈 표만 나온다(1.26.107)."""
    import db

    assert db.classify_run_label("roadprobe-2026-09-03") == "probe"
    assert db.classify_run_label("obs-cmp-1520") == "experiment"
    assert db.classify_run_label("2026-08-27 23") == "plan"

    from pathlib import Path

    from webapp import app as webapp_app

    src = Path(webapp_app.__file__).read_text(encoding="utf-8")
    assert src.count("store.plan_runs()") == 2, \
        "/kpi·/vehicles의 필터가 계획만 고르지 않는다"


def test_실행_종류는_못박으면_짐작을_이긴다():
    """짐작은 컬럼이 생기기 전 행을 위한 폴백일 뿐이다. 라벨 규칙이 안 통하는
    이름을 쓰더라도 `kind`를 적어 두면 그것이 정답이어야 한다."""
    import db

    with db.session() as conn:
        db.ensure_run(conn, "아무이름-없는규칙", kind="probe")
        rows = db.list_runs(conn)
        got = rows.loc[rows["run_label"] == "아무이름-없는규칙", "kind"].iloc[0]
        assert got == "probe", f"못박은 종류를 안 쓴다: {got}"

        # 짐작이라면 'plan'이 나왔을 이름이다 — 폴백이 이기면 안 된다.
        assert db.classify_run_label("아무이름-없는규칙") == "plan"


# ───────────── 작업지시서 차량 필터 — 잘못된 값의 안내 (2026-09-04) ─────────────

def _fake_sheets():
    return [
        {"vehicle_id": "V01", "cluster": 1, "stops": []},
        {"vehicle_id": "V02", "cluster": 2, "stops": []},
    ]


def test_없는_차량으로_고르면_그_이름으로_빈_상태를_말한다(monkeypatch):
    """`vehicle=`이 그 실행에 없는 이름(오타·재배정·옛 QR코드)이면 sheets는
    비지만, 그렇다고 '계획이 아예 없다'고 말하면 안 된다 — 실제로는 다른
    차량 지시서가 있다. `selected_vehicle`을 무효화하지 않고 그대로 넘겨야
    orders.html이 '\"{vehicle}\"의 지시서가 없습니다 · 전체 보기'를 고를 수
    있다. 예전에는 `vehicle in names`로 걸러 None으로 떨어뜨렸다가, 화면이
    '경로가 없습니다 — 계획을 끝까지 실행하세요'라는 틀린 안내를 냈다."""
    from webapp import app as app_module, orders, store

    monkeypatch.setattr(store, "plan_targets", lambda: __import__("pandas").DataFrame())
    monkeypatch.setattr(orders, "build", lambda *a, **k: _fake_sheets())

    ctx = app_module._orders_context("obs-cmp-1520", "_15_20", "V99없는차량")
    assert ctx["selected_vehicle"] == "V99없는차량", (
        "유효하지 않다고 selected_vehicle을 지우면 안 된다 — 화면이 판단한다")
    assert ctx["sheets"] == [], "없는 차량인데 다른 차량 지시서가 섞여 나온다"
    assert ctx["sheet_names"] == ["V01", "V02"], "차량 목록 자체는 그대로 있어야 한다"


def test_없는_차량_안내_문구가_화면에_실제로_뜬다(monkeypatch):
    """위 컨텍스트가 실제로 orders.html에서 어떤 문장으로 렌더링되는지까지 본다."""
    from webapp import app as app_module, orders, store
    from webapp.app import templates

    monkeypatch.setattr(store, "plan_targets", lambda: __import__("pandas").DataFrame())
    monkeypatch.setattr(orders, "build", lambda *a, **k: _fake_sheets())

    ctx = app_module._orders_context("obs-cmp-1520", "_15_20", "V99없는차량")
    html = templates.get_template("orders.html").render(
        request=_FakeRequest(), job_labels={}, **ctx)

    assert "V99없는차량”의 지시서가 없습니다" in html or \
        "“V99없는차량”의 지시서가 없습니다" in html, \
        "없는 차량 이름으로 된 안내가 화면에 없다"
    assert "경로가 없습니다" not in html, (
        "여전히 '계획이 아예 없다'는 틀린 안내가 뜬다")


def test_있는_차량으로_고르면_그_한_장만_남는다(monkeypatch):
    """정상 경로도 같이 지킨다 — 있는 차량이면 그 한 장만 남고 이름이 그대로다."""
    from webapp import app as app_module, orders, store

    monkeypatch.setattr(store, "plan_targets", lambda: __import__("pandas").DataFrame())
    monkeypatch.setattr(orders, "build", lambda *a, **k: _fake_sheets())

    ctx = app_module._orders_context("obs-cmp-1520", "_15_20", "V01")
    assert ctx["selected_vehicle"] == "V01"
    assert [s["vehicle_id"] for s in ctx["sheets"]] == ["V01"]


class _FakeRequest:
    """템플릿의 `request.url.path`와 `request.query_params`만 읽는 최소 스텁.

    1.26.284부터 base.html의 결과 묶음 내비가 `query_params`의 `run_label`을 싣고 다닌다 —
    쿼리가 없는 요청과 같게 빈 사전을 둔다."""
    class _URL:
        path = "/orders"
    url = _URL()
    headers = {}
    query_params = {}


def test_배정_이력_쪽_넘기기가_전부에_닿는다(client, monkeypatch):
    """자르고 "N건 더 있습니다"라고만 적으면 나머지에 닿을 길이 없다.

    실행이 12건만 쌓여도 그 안내가 **늘 참**이 되던 자리다(1.26.116).
    상한을 올리는 것은 미루기이므로 쪽으로 끊어 전부에 닿게 했다.
    """
    import pandas as pd

    from webapp import app as app_module
    from webapp import store

    rows = [{"run_label": f"2026-09-{r + 1:02d} 09", "duration": "_05_10",
             "vehicle_id": f"V{i:02d}", "cluster": i, "stations": 5, "bikes": 30,
             "distance_km": 12.0, "minutes": 90.0}
            for r in range(4) for i in range(20)]

    def fake_count(vehicle_id=None, run_label=None):
        return len(rows)

    def fake_history(vehicle_id=None, run_label=None, limit=None, offset=0):
        chunk = rows[offset:offset + limit] if limit else rows
        return pd.DataFrame(chunk)

    monkeypatch.setattr(store, "vehicle_assignment_count", fake_count)
    monkeypatch.setattr(store, "vehicle_assignments", fake_history)

    per_page = app_module.ASSIGNMENTS_PER_PAGE
    pages = -(-len(rows) // per_page)
    assert pages > 1, "쪽이 하나뿐이면 이 시험이 아무것도 안 지킨다"

    seen = 0
    for page in range(1, pages + 1):
        res = client.get(f"/vehicles?page={page}")
        assert res.status_code == 200
        seen += res.text.count('data-label="회차"')
        if page < pages:
            assert f"page={page + 1}" in res.text, "다음 쪽으로 가는 길이 없다"
    assert seen == len(rows), "쪽을 다 넘겼는데 못 본 행이 있다"


def test_범위를_벗어난_쪽은_오류_대신_접힌다(client, monkeypatch):
    """주소창의 숫자를 손으로 고치는 사람이 있다. 500을 주지 않는다."""
    for page in ("0", "-3", "9999"):
        res = client.get(f"/vehicles?page={page}")
        assert res.status_code == 200


# ───────── 구역 C 검토 (1.26.146) — 화면이 말하는 범위와 실제 범위 ─────────

def test_대조_화면도_보던_차량_한_대를_그대로_본다(monkeypatch):
    """한 대만 보다가 '지금 재고와 대조하기'를 누르면 그 한 대여야 한다.

    🔴 `/orders`는 `vehicle=`을 받는데 `/orders/live`는 **안 받았다.** 그래서
    V01 한 장을 보던 기사가 대조를 누르면 14장이 통째로 돌아왔다 — 1.26.107이
    *"한 회차 17대면 세로 39,000px·휴대폰 47화면"* 이라며 서버 필터를 넣은
    바로 그 자리인데, 뒤에 붙은 `/orders/live`만 따라가지 않았다.

    덤으로 외부 API도 필요한 만큼만 부른다: 실측(2026-08-27 23 계획)에서
    V01에 필요한 대여소는 7곳인데 82곳을 조회하고 있었다(12배). 이 화면의
    주석이 *"출발 직전에 정작 필요할 때 제한에 걸릴 수 있다"* 고 경계하는
    바로 그 호출이다.
    """
    from webapp import app as app_module, orders, store
    import pandas as pd

    monkeypatch.setattr(store, "plan_targets", lambda: pd.DataFrame())
    monkeypatch.setattr(orders, "build", lambda *a, **k: _fake_sheets())

    ctx = app_module._orders_context("실행1", "_05_10", "V01")
    assert len(ctx["sheets"]) == 1, "필터가 걸린 상태를 먼저 확인한다"

    # 라우트가 vehicle을 받아 넘기는가 — 함수 시그니처로 못박는다.
    import inspect
    params = inspect.signature(app_module.orders_live).parameters
    assert "vehicle" in params, (
        "/orders/live가 vehicle을 안 받는다 — 한 대만 보다 대조를 누르면 "
        "전체로 되돌아간다")


def test_대조_링크가_보던_차량을_달고_간다():
    """컨텍스트만 맞아도 소용없다 — **화면의 링크**가 차량을 달고 가야 한다.

    사람이 누르는 것은 링크지 함수가 아니다. 필터를 켠 채 렌더링해서
    `/orders/live` 링크에 `vehicle=`이 실제로 붙는지 본다.
    """
    from webapp.app import templates

    ctx = {
        "targets": [], "run_label": "실행1", "duration": "_05_10",
        "sheets": _fake_sheets()[:1], "sheet_names": ["V01", "V02"],
        "selected_vehicle": "V01", "capacity": 10, "depot_name": "차고지",
        "upper_ratio": 0.9, "min_qty": 3,
    }
    html = templates.get_template("orders.html").render(
        request=_FakeRequest(), job_labels={}, **ctx)

    live_links = [line for line in html.splitlines() if "/orders/live" in line]
    assert live_links, "대조 링크 자체가 없다"
    assert all("vehicle=" in l for l in live_links), (
        "대조 링크가 vehicle을 안 달고 간다 — 누르면 전체 14장으로 되돌아간다:\n"
        + "\n".join(l.strip()[:100] for l in live_links if "vehicle=" not in l))


def test_예산_타일은_전체_실행을_센다(monkeypatch):
    """*"전체 실행"* 이라 적었으면 전체를 세야 한다 (1.26.146).

    🔴 `budget`을 **한 쪽**(50건)으로 계산해 놓고 화면은 "전체 실행"이라
    밝히고 있었다. 실측: 전체 86회차 중 9건 초과인데, 1쪽은 *"50회차 중
    45회차가 완료 · 5건 초과"*, 2쪽은 *"36회차 중 32회차 · 4건 초과"* 라
    답했다. 준수율도 쪽을 넘기면 90% → 89%로 바뀐다.

    바로 옆 두 타일(출동한 차량·작업량 차이)은 전체를 쓴다 — 한 줄에 선
    타일 셋의 기준이 서로 달랐다. 1.26.116이 이 표에 쪽 나눔을 넣을 때
    요약 타일을 함께 옮기지 않은 자리다.

    여기서 지키는 것은 **쪽을 넘겨도 타일이 안 흔들리는가**다.
    """
    import pandas as pd
    from webapp import store

    # 86건 중 9건 초과 — 실제 자료와 같은 모양으로 만든다.
    총 = 86
    초과 = 9
    분 = [130.0] * 초과 + [90.0] * (총 - 초과)
    전체 = pd.DataFrame({
        "run_label": ["실행1"] * 총,
        "vehicle_id": [f"V{i%14:02d}" for i in range(총)],
        "minutes": 분,
    })

    def fake_assignments(run_label=None, limit=None, offset=0, **kw):
        part = 전체 if limit is None else 전체.iloc[offset:offset + limit]
        return part.reset_index(drop=True)

    monkeypatch.setattr(store, "vehicle_assignments", fake_assignments)
    monkeypatch.setattr(store, "vehicle_assignment_count", lambda **kw: 총)
    monkeypatch.setattr(store, "vehicle_workload", lambda: pd.DataFrame())
    monkeypatch.setattr(store, "plan_runs", lambda: pd.DataFrame())
    monkeypatch.setattr(store, "records", lambda f: [])

    from fastapi.testclient import TestClient
    from webapp.app import app as fastapi_app

    with TestClient(fastapi_app) as c:
        본 = []
        for page in (1, 2):
            res = c.get(f"/vehicles?page={page}")
            assert res.status_code == 200
            m = re.search(r"(\d+)회차 중 (\d+)회차가", res.text)
            assert m, f"{page}쪽에서 예산 문구를 못 찾았다"
            본.append((int(m.group(1)), int(m.group(2))))

    assert 본[0] == 본[1], (
        f"쪽을 넘기니 예산 타일이 바뀐다: 1쪽 {본[0]}, 2쪽 {본[1]} — "
        "화면은 '전체 실행'이라고 적어 두었다")
    assert 본[0][0] == 총, (
        f"'전체 실행'이라 적고 {본[0][0]}회차만 세고 있다 (전체는 {총}회차)")


def test_kpi의_최신은_라벨이_아니라_시각으로_고른다():
    """`run_label`은 사람이 적는 이름이라 정렬 기준이 못 된다 (1.26.146).

    `db.load_kpi`가 `ORDER BY run_label DESC`라, 화면의 '최신'이 사전순
    맨 위였다. 같은 함정을 `_runs_newest_first()`는 이미 알고 `computed_at`을
    쓰는데 `/kpi`만 안 쓰고 있었다.

    ⚠️ 1.26.146에는 *"지금 자료에서는 두 순서가 우연히 같다"* 고 적었다. 2026-09-23
    자료에서는 **갈린다** — 사전순 1행은 `sweep-21`(08-24)이고 가장 최근 실행은
    `2026-09-22 휴일 전회차`다. 라벨이 `sweep-`으로 시작하면 숫자 라벨보다 위로
    가서 옛 실험이 헤드라인에 오른다. 표의 행 순서도 같은 규칙(`store.kpi_run_order`)을
    쓴다(1.26.283, `test_webapp_db.py`의 지표 표 시험).
    """
    import pandas as pd
    from webapp import app as app_module

    rows = pd.DataFrame({
        "run_label": ["2026-08-27 23", "sweep-z-01"],
        "duration": ["_05_10", "_05_10"],
        # 계획이 실험보다 엿새 뒤에 돌았다
        "computed_at": ["2026-09-07 10:00:00", "2026-09-01 09:00:00"],
    })

    최신 = app_module._kpi_labels_newest_first(rows)
    assert 최신[0] == "2026-08-27 23", (
        f"'{최신[0]}'을 최신이라 골랐다 — 라벨 사전순으로는 sweep-가 위지만 "
        "실제로 나중에 돌린 것은 2026-08-27 23이다")


# ── 계획이 얼마나 오래됐는지 (1.26.156) ────────────────────────────────
# 홈이 **12일 된 계획**을 아무 말 없이 '마지막 계획'으로 띄우고 있었다
# (2026-09-08 실측: `obs-cmp-1520`, 절대 시각만 적혀 있었다). 지도는 이미
# 낡음을 말하는데(1.26.122) 계획에는 그 장치가 없었다.

def test_계획의_나이를_사람_말로_적는다():
    """절대 시각만 적으면 읽는 사람이 오늘 날짜와 빼기를 해야 한다."""
    from webapp import store

    assert store.age_note("2026-09-08 09:30", now="2026-09-08 10:00")["text"] == "방금"
    assert store.age_note("2026-09-08 04:00", now="2026-09-08 10:00")["text"] == "6시간 전"
    assert store.age_note("2026-09-01 10:00", now="2026-09-08 10:00")["text"] == "7일 전"


def test_하루가_지나면_낡았다고_판정한다():
    """경계는 실측에서 골랐다 — 하루 지나면 대여소 54~64%의 재고가 달라진다."""
    from webapp import store

    fresh = store.age_note("2026-09-08 00:00", now="2026-09-08 10:00")
    stale = store.age_note("2026-09-06 10:00", now="2026-09-08 10:00")
    assert fresh["stale"] is False
    assert stale["stale"] is True


def test_재고가_1시간_30분을_넘으면_다시_세울_때라고_판정한다():
    """EXPERIMENTS 65 · 66장(1.26.439 · 442): 출발 때 다시 세운 계획 대 미리 세운 계획의 유효 배송이 60분 1.03배 ·
    90분 1.09배라, 기준(1.05배)을 처음 넘은 90분이 경계다. 낡음(24시간)과 따로 판정한다."""
    from webapp import store

    assert store.PLAN_REPLAN_HOURS == 1.5
    before = store.age_note("2026-09-08 08:31", now="2026-09-08 10:00")
    at = store.age_note("2026-09-08 08:30", now="2026-09-08 10:00")
    assert before["replan"] is False and at["replan"] is True
    assert at["stale"] is False, "1시간 30분은 다시 세울 때일 뿐 낡음(하루)이 아니다"


def test_하루_안의_나이는_분까지_적는다():
    """시간으로 내리면 경계(1시간 30분)를 넘은 재고가 *"1시간 전"* 으로 찍혀 경고와 말이 어긋났다(1.26.442).
    분은 내린다 — 경계 1분 앞이 '1시간 30분'으로 찍히면 안 된다. 0인 칸은 쓰지 않는다(`format_seconds`)."""
    from webapp import store

    assert store.age_note("2026-09-08 08:30", now="2026-09-08 10:00")["text"] == "1시간 30분 전"
    assert store.age_note("2026-09-08 08:30:40", now="2026-09-08 10:00")["text"] == "1시간 29분 전"
    assert store.age_note("2026-09-08 04:00", now="2026-09-08 10:00")["text"] == "6시간 전"


def test_판정할_수_없으면_모른다고_한다():
    """🔴 **짐작해서 말하지 않는다.**

    시각을 못 읽었는데 '방금'이라 답하면 낡은 계획을 최신이라 말하게 된다 —
    낡음을 알리려고 만든 장치가 거짓말을 하는 셈이다. 지도 쪽과 같은 규약으로
    `None`(모름)을 내고, 화면은 아무 말도 안 한다.
    """
    from webapp import store

    assert store.age_note(None) is None
    assert store.age_note("시각 아님") is None
    # 시계가 어긋나 미래로 찍힌 경우도 짐작하지 않는다.
    assert store.age_note("2026-09-09 10:00", now="2026-09-08 10:00") is None


def _plan_kpi(computed_at: str):
    """홈이 카드를 그릴 만큼의 최소 KPI 한 줄.

    ⚠️ 실제 DB에 기대면 안 된다 — `conftest.isolate_db`가 모든 테스트를
    **빈 임시 DB**로 돌려서 카드 자체가 안 나온다(처음에 그렇게 썼다가
    "2시간 전이 없다"는 엉뚱한 실패를 봤다).
    """
    import pandas as pd
    return pd.DataFrame([{
        "run_label": "계획-A", "duration": "_10_15",
        "computed_at": computed_at,
        "bikes_moved": 100, "vehicles_used": 3,
        "total_distance_km": 12.0,
        "stockout_hours_before": 2.0, "stockout_hours_after": 1.0,
        "max_cluster_minutes": 90.0, "time_budget_minutes": 120.0,
    }])


def test_낡은_계획이면_화면이_경고하고_확인할_길을_준다(client, monkeypatch):
    """**경고만 하고 길을 안 주면 읽는 사람이 할 수 있는 게 없다.**"""
    from webapp import store

    monkeypatch.setattr(store, "kpi", lambda *a, **k: _plan_kpi("2026-08-27 23:16"))
    monkeypatch.setattr(store, "age_note",
                        lambda when, **kw: {"hours": 288.0, "text": "12일 전",
                                            "stale": True})

    body = client.get("/").text
    assert "12일 전" in body
    assert "세운 계획입니다" in body, "낡았는데 경고가 없다"
    assert "지금 재고와 대조" in body, "확인할 길을 안 알려 준다"


def test_갓_세운_계획에는_경고를_붙이지_않는다(client, monkeypatch):
    """늘 빨간 경고는 사람이 무시하기 시작한다."""
    from webapp import store

    monkeypatch.setattr(store, "kpi", lambda *a, **k: _plan_kpi("2026-09-08 08:00"))
    monkeypatch.setattr(store, "age_note",
                        lambda when, **kw: {"hours": 2.0, "text": "2시간 전",
                                            "stale": False})

    body = client.get("/").text
    assert "2시간 전" in body
    assert "세운 것입니다" not in body, "갓 세운 계획에 낡음 경고가 붙었다"


# ── 재고 수집 현황 화면 (1.26.158) ────────────────────────────────────
# `stock_history`(62.7만 행)는 이 프로젝트의 **유일한 실측**인데 웹에 화면이
# 하나도 없었다. 그 사이 수집이 두 번 조용히 멈췄고(1.26.103·1.26.140) 둘 다
# 사람이 터미널을 열어야만 알 수 있었다.

def _collect_ctx(**over):
    """수집 화면이 쓸 값 한 벌.

    ⚠️ 실제 DB에 기대면 안 된다 — `conftest.isolate_db`가 모든 테스트를
    **빈 임시 DB**로 돌려서 화면이 빈 상태로 떨어진다(1.26.156에서 같은
    함정에 두 번째로 걸렸다).
    """
    base = {
        "window": "07:00-22:00", "interval": 10,
        "source": "등록된 작업 'PBR재고수집'",
        "rows": [{"날짜": "2026-08-31", "틱": 77, "기대": 91, "결측": 14,
                  "구간": 4, "덮은 시간": "07:00~22:00", "상태": "결측"},
                 {"날짜": "2026-09-08", "틱": 91, "기대": 91, "결측": 0,
                  "구간": 1, "덮은 시간": "07:00~22:00", "상태": "온전"}],
        "total_ticks": 168, "expected": 91, "days": 2, "stations": 1376,
        "span": "2026-08-31 ~ 2026-09-08", "last_seen": "2026-09-08",
        "intact": ["2026-09-08"], "split_days": 1,
        "stalled": {"days": 0, "stalled": False}, "error": None,
    }
    base.update(over)
    return base


def test_수집_화면이_어느_기준으로_셌는지_밝힌다(client, monkeypatch):
    """🔴 **판정을 화면에서 다시 하지 않는다.**

    같은 규칙을 두 곳에 적으면 화면과 터미널이 다른 답을 한다 — 이 저장소는
    그 사고를 이미 겪었다(1.26.55 창 · 1.26.121 "온전한 날"). 숫자는 전부
    `tools/collect_stock.py`가 내고, 화면은 **그 기준을 밝히기만** 한다.
    """
    from webapp import collect_view

    monkeypatch.setattr(collect_view, "context", lambda **_: _collect_ctx())
    body = client.get("/collect").text
    assert "07:00-22:00" in body
    assert "PBR재고수집" in body, "어느 기준으로 셌는지 화면이 안 밝힌다"


def test_기본값으로_떨어지면_표가_어긋날_수_있다고_말한다(client, monkeypatch):
    """창을 못 읽고 기본값으로 세면 **결측이 통째로 틀린다**(1.26.55)."""
    from webapp import collect_view

    monkeypatch.setattr(
        collect_view, "context",
        lambda **_: _collect_ctx(window="09:00-17:00",
                             source="기본값 — 등록된 작업을 찾지 못했습니다"))
    body = client.get("/collect").text
    assert "등록된 수집 작업을 찾지 못했습니다" in body
    assert "실제와 다를 수 있습니다" in body, "기본값인데 표를 믿어도 되는 것처럼 보인다"


def test_오래_멈췄으면_화면이_먼저_말한다(client, monkeypatch):
    """수집이 두 번 멈췄고 둘 다 며칠 뒤에야 알았다(1.26.103·1.26.140)."""
    from webapp import collect_view

    monkeypatch.setattr(
        collect_view, "context",
        lambda **_: _collect_ctx(last_seen="2026-09-01",
                             stalled={"days": 7, "stalled": True}))
    body = client.get("/collect").text
    assert "7일째 새 관측이 없습니다" in body
    assert "resume" in body, "다시 켜는 방법을 안 알려 준다"


def test_멈춤_판정_기준은_등록된_요일_범위를_따른다():
    """매일 도는 수집은 어제가 비면 멈춘 것이고, 평일만 도는 수집은 주말을 넘겨야 한다 (1.26.262).

    예전에는 3일 하나였고 "평일만 돈다"가 전제였다 — 2026-09-03부터 두 PC
    모두 매일 도는데, 그 기준이면 금요일 밤에 멈춰도 월요일까지 아무 말이
    없다. 거꾸로 평일만 돌 때 3일은 금→월이라 **월요일 아침마다** 거짓 경보였다.
    """
    from webapp import collect_view

    note = collect_view._stalled_note      # (마지막 관측일, today=, daily=)
    # 매일 — 어제(9/6 토)가 통째로 비면 멈춘 것이다.
    assert note("2026-09-06", today="2026-09-07", daily=True)["stalled"] is False
    assert note("2026-09-05", today="2026-09-07", daily=True)["stalled"] is True
    # 평일만 — 금(9/4)→월(9/7)은 정상, 화(9/8)까지 비면 멈춘 것이다.
    assert note("2026-09-04", today="2026-09-07", daily=False)["days"] == 3
    assert note("2026-09-04", today="2026-09-07", daily=False)["stalled"] is False
    assert note("2026-09-04", today="2026-09-08", daily=False)["stalled"] is True
    # 화면이 기준을 밝힐 수 있게 함께 돌려준다.
    assert note("2026-09-06", today="2026-09-07", daily=True)["limit"] == 2


def test_등록을_못_읽으면_매일로_본다(monkeypatch):
    """기본 등록 명령이 `-IncludeHolidays`다. 틀려도 경보가 하루 이를 뿐 놓치지는 않는다."""
    from webapp import collect_view

    class 도구:
        DEFAULT_WINDOW = "09:00-17:00"; DEFAULT_INTERVAL = 10; TASK_NAME = "PBR재고수집"
        @staticmethod
        def registered_args():
            return None

    monkeypatch.setattr(collect_view, "_tool", lambda: 도구)
    assert collect_view._window()[3] is True

    도구.registered_args = staticmethod(
        lambda: {"window": "07:00-23:00", "interval": 10, "include_holidays": False})
    assert collect_view._window()[3] is False


def test_등록된_작업_되읽기는_짧게_기억한다(monkeypatch):
    """`registered_args()`는 `schtasks`를 하위 프로세스로 띄워 요청마다 약 83ms였다(2026-12-02 점검).
    `/collect`를 여는 동안 60초 안의 되읽기는 한 번만 부르고, 시간이 지나거나 대역이 바뀌면 다시 읽는다.
    실패(예외)는 기억하지 않는다."""
    from webapp import collect_view

    calls = []

    class 도구:
        DEFAULT_WINDOW = "09:00-17:00"; DEFAULT_INTERVAL = 10; TASK_NAME = "PBR재고수집"
        @staticmethod
        def registered_args():
            calls.append(1)
            return {"window": "07:00-23:00", "interval": 10, "include_holidays": False}

    clock = [1000.0]
    monkeypatch.setattr(collect_view, "_tool", lambda: 도구)
    monkeypatch.setattr(collect_view.time, "monotonic", lambda: clock[0])
    collect_view.reset_cache()

    first = collect_view._window()
    assert collect_view._window() == first and collect_view._window() == first
    assert len(calls) == 1, "60초 안의 되읽기가 매번 schtasks를 불렀다"
    assert first[0] == "07:00-23:00" and first[3] is False

    clock[0] += collect_view.REGISTERED_ARGS_TTL + 1
    collect_view._window()
    assert len(calls) == 2, "기억이 지났는데 다시 읽지 않았다"

    # 대역을 바꿔 끼우면(다른 함수) 옛 답을 돌려주지 않는다.
    도구.registered_args = staticmethod(lambda: None)
    assert collect_view._window()[2].startswith("기본값")

    # 예외는 기억하지 않는다 — 다음 요청이 다시 시도한다.
    def boom():
        calls.append("boom")
        raise OSError("schtasks 없음")

    도구.registered_args = staticmethod(boom)
    collect_view.reset_cache()
    assert collect_view._window()[2].startswith("기본값")
    assert collect_view._window()[2].startswith("기본값")
    assert calls.count("boom") == 2
    collect_view.reset_cache()


def test_멈췄는지_판정할_수_없으면_모른다고_한다():
    """짐작해서 '정상'이라 답하면 멈춤을 알리려던 장치가 거짓말을 한다."""
    from webapp import collect_view

    assert collect_view._stalled_note("날짜 아님") is None
    assert collect_view._stalled_note("2026-09-09", today="2026-09-08") is None


def test_온전한_날은_이_화면의_기준만_말한다(client, monkeypatch):
    """🔴 같은 이름이 셋을 뜻한다(1.26.153) — 밝히지 않으면 **0일**을 보고 *"쓸 자료가 없다"* 고
    읽는다(1.26.120). 1.26.153은 세 뜻을 표로 늘어놓았지만 함수 이름까지 적힌 표는 운영자에게
    필요 없어 1.26.308에 뺐다. 화면은 **이 화면의 기준**(등록 시간을 빠짐없이)만 말한다.
    """
    from webapp import collect_view

    monkeypatch.setattr(collect_view, "context", lambda **_: _collect_ctx())
    body = client.get("/collect").text
    assert "등록된 수집 시간을 빠짐없이 채운 날" in body
    assert "dense_days()" not in body, "내부 함수 이름이 화면에 나왔다"


def test_결측은_아직_판정이_아니라고_말한다(client, monkeypatch):
    """수집기가 두 환경에서 돌고 이 표는 이쪽 DB만 센다(1.26.120에 오독했다)."""
    from webapp import collect_view

    monkeypatch.setattr(collect_view, "context", lambda **_: _collect_ctx())
    body = client.get("/collect").text
    assert "이 PC가 받은 것만 셉니다" in body
    assert "merge_stock.py" in body


def test_구간이_여러_개면_수집_실패가_아니라_PC_꺼짐이라_말한다(client, monkeypatch):
    """둘은 대응이 완전히 다르다.

    ⚠️ `td`에 `.bad`를 붙여도 색이 안 바뀐다(규칙이 `.tile .value.bad` 등뿐).
    **글자로 말해야** 전달된다 — 1.26.107이 겪은 그 함정이다.
    """
    from webapp import collect_view

    monkeypatch.setattr(collect_view, "context", lambda **_: _collect_ctx())
    body = client.get("/collect").text
    assert "PC 꺼짐" in body
    assert "PC가 꺼져 있었던 것입니다" in body


def test_수집이_없어도_화면이_죽지_않고_길을_준다(client):
    """빈 상태에 **나갈 길**을 둔다(이 저장소의 빈 상태 규약).

    `conftest.isolate_db`가 빈 DB를 주므로 이것이 곧 실제 빈 상태다.
    """
    res = client.get("/collect")
    assert res.status_code == 200
    assert "collector.ps1 install" in res.text


def test_수집기를_못_읽어도_대시보드가_500이_되지_않는다(client, monkeypatch):
    """도구가 없다고 화면 전체가 죽으면 안 된다."""
    from webapp import collect_view

    monkeypatch.setattr(collect_view, "_tool", lambda: None)
    res = client.get("/collect")
    assert res.status_code == 200
    assert "읽지 못했습니다" in res.text


# ─────────── 소리로 듣는 화면 (2026-09-10) ───────────
#
# axe-core는 **속성이 있는가**를 본다. 여기서 지키는 것은 그다음 축이다 —
# 실제로 읽히는 순서와, 바뀐 것을 알려 주는가. 사람이 NVDA로 확인할 대본은
# docs/구현/스크린리더_점검.md 에 있고, 이 테스트는 그중 **기계로 지킬 수
# 있는 것**만 못박는다.

@pytest.mark.parametrize("path", [
    "/", "/run", "/guide", "/kpi", "/vehicles", "/maps", "/data",
    "/collect", "/orders",
])
def test_제목_레벨을_건너뛰지_않는다(client, path):
    """제목으로 훑는 사람에게 레벨 건너뜀은 **빈 계단**이다.

    h1 다음에 h3이 오면 "중간에 뭔가 있는데 못 들었나" 싶어진다. 눈으로
    보면 글자 크기로 위계가 보이지만, 소리에는 레벨 숫자밖에 없다.
    """
    html = client.get(path).text
    levels = [int(m) for m in re.findall(r"<h([1-6])[ >]", html)]
    assert levels.count(1) == 1, f"{path}: h1이 {levels.count(1)}개다 (정확히 하나여야 한다)"
    건너뜀 = [(a, b) for a, b in zip(levels, levels[1:]) if b > a + 1]
    assert not 건너뜀, f"{path}: 레벨을 건너뛴다 {건너뜀} — 전체 위계 {levels}"


def test_오류_화면도_제목_위계를_지킨다(client):
    """오류 화면은 평소 안 보이므로 위계가 틀어져도 눈에 안 띈다."""
    res = client.get("/view/없는파일.html", headers={"Accept": "text/html"})
    levels = [int(m) for m in re.findall(r"<h([1-6])[ >]", res.text)]
    건너뜀 = [(a, b) for a, b in zip(levels, levels[1:]) if b > a + 1]
    assert not 건너뜀, f"오류 화면이 레벨을 건너뛴다 {건너뜀} — {levels}"


def test_체크박스_묶음에_이름이_붙어_있다(client):
    """입력이 여럿인 묶음은 `for`로 이을 상대가 없다.

    role=group + 이름이 없으면 "_05_10 확인란"만 읽히고 **무엇을 고르는
    중인지**가 안 들린다. 눈으로는 위에 적힌 "시간대"가 보이지만 소리에는
    그 연결이 없다.
    """
    html = client.get("/run").text
    assert 'role="group" aria-label="건너뛸 단계"' in html, \
        "생략 옵션 묶음에 그룹 이름이 없다"
    # 시간대 체크박스 묶음은 2026-10-18에 걷었다(재고 시각으로 정한다). 정한 회차를 알리는 칸도
    # 이름이 있어야 하고, '생략'을 켜고 끄면 바뀌므로 바뀐 것이 소리로 전해져야 한다.
    assert '<label for="f-auto-round">시간대</label>' in html, "정한 회차 칸에 이름이 없다"
    assert '<output id="f-auto-round" class="auto-round" aria-live="polite">' in html


def test_나중에_채워지는_상자는_알려진다(client):
    """날씨·예보는 페이지가 그려진 뒤 스크립트가 채운다.

    화면을 보는 사람에겐 상자가 나타나는 것이 곧 신호지만, 소리로 듣는
    사람에겐 라이브 리전이 없으면 **비 예보가 통째로 전달되지 않는다.**
    """
    html = client.get("/run").text
    for box in ("forecast", "weather"):
        assert re.search(rf'<div id="{box}"[^>]*role="status"', html), \
            f"#{box}가 채워져도 보조기기에 알려지지 않는다"


def test_진행_화면이_지금_어느_단계인지_말한다(client, monkeypatch):
    """3초마다 통째로 새로고침되는 화면이다.

    눈으로 보면 어디가 바뀌었는지 한눈에 알지만, 소리로 들으면 새로고침은
    **문서를 처음부터 다시 읽는 일**이다. 지금 어느 단계인지 한 줄로 짚어
    주지 않으면 진행 여부를 알 길이 없다.
    """
    class 진행중:
        id = "테스트실행"; status = "running"; is_running = True
        started_at = "2026-09-10 21:00"; finished_at = None; elapsed = 42.0
        args: list[str] = []; kind = "plan"; run_label = "테스트실행"
        returncode = None; error = None

    로그 = ("[1/3] pipeline/step0_collect/tashu_api.py\n"
           "[2/3] pipeline/step1_cluster/top_st_clustering.py\n"
           "[3/3] pipeline/step2_optimize/ilp.py\n"
           "[1/3] 실행: pipeline/step0_collect/tashu_api.py\n"
           "완료: pipeline/step0_collect/tashu_api.py\n"
           "[2/3] 실행: pipeline/step1_cluster/top_st_clustering.py\n")

    monkeypatch.setattr(jobs, "get_job", lambda jid: 진행중())
    monkeypatch.setattr(jobs, "read_log", lambda job: 로그)
    monkeypatch.setattr(jobs, "read_log_tail", lambda job, *a, **k: 로그)

    html = client.get("/runs/테스트실행").text
    m = re.search(r'<p role="status"[^>]*>(.*?)</p>', html, re.S)
    assert m, "진행 상황을 알리는 라이브 리전이 없다"
    말 = " ".join(m.group(1).split())
    assert "3단계 중 1단계 완료" in 말, f"완료 개수를 안 말한다: {말!r}"
    assert "지금은" in 말, f"현재 단계를 안 말한다: {말!r}"


def _진행중_작업(monkeypatch, status="running"):
    """진행 화면·상태 API 시험용 가짜 작업 하나와 단계 셋짜리 로그."""
    class 작업:
        id = "테스트실행"; is_running = status == "running"
        started_at = "2026-09-10 21:00:00"; finished_at = None if status == "running" else "2026-09-10 21:05:00"
        args: list[str] = []; kind = "plan"; run_label = "테스트실행"
        returncode = None if status == "running" else 0; error = None
    작업.status = status

    로그 = ("[1/3] pipeline/step0_collect/tashu_api.py\n"
           "[2/3] pipeline/step1_cluster/top_st_clustering.py\n"
           "[3/3] pipeline/step2_optimize/ilp.py\n"
           "[1/3] 실행: pipeline/step0_collect/tashu_api.py\n"
           "완료: pipeline/step0_collect/tashu_api.py\n"
           "[2/3] 실행: pipeline/step1_cluster/top_st_clustering.py\n")
    monkeypatch.setattr(jobs, "get_job", lambda jid: 작업())
    monkeypatch.setattr(jobs, "read_log", lambda job: 로그)
    monkeypatch.setattr(jobs, "read_log_tail", lambda job, *a, **k: 로그)
    return 로그


def test_상태_API가_단계와_로그까지_준다(client, monkeypatch):
    """진행 화면이 3초마다 받아 **바뀐 칸만** 고치려면 상태 다섯 칸으로는 모자란다 (1.26.265).

    단계·현재 단계·로그 꼬리·걸린 시간이 화면과 같은 계산(`_run_view`)에서
    나와야 첫 화면과 갱신된 화면이 어긋나지 않는다.
    """
    로그 = _진행중_작업(monkeypatch)
    d = client.get("/api/runs/테스트실행").json()

    assert d["is_running"] is True and d["status_label"] == "실행 중"
    assert [s["status"] for s in d["progress"]] == ["done", "running", "pending"]
    assert d["progress"][1]["label"], "단계에 한국어 이름이 없다"
    assert d["log"] == 로그
    assert d["elapsed_minutes"] is not None, "돌고 있는 작업의 경과 시간이 없다"
    assert "estimate_minutes" in d


def test_진행_화면은_통째로_새로고침하지_않는다(client, monkeypatch):
    """`<meta refresh>`는 로그를 읽던 자리를 3초마다 위로 튕기고, 보조기기는 문서를
    처음부터 다시 읽었다 (1.26.265). 스크립트가 API를 받아 칸만 고치고, 스크립트가
    못 도는 환경에만 옛 방식을 남긴다.
    """
    _진행중_작업(monkeypatch)
    html = client.get("/runs/테스트실행").text

    assert re.search(r'<noscript>\s*<meta http-equiv="refresh"', html), "스크립트 없는 환경의 대비책이 없다"
    assert not re.search(r'(?<!<noscript>)<meta http-equiv="refresh"', html.replace("\n", "")),         "여전히 통째로 새로고침한다"
    assert 'data-run-live="/api/runs/테스트실행"' in html
    for i in range(3):
        assert f'data-step="{i}"' in html, f"{i}번째 단계에 고칠 자리가 없다"
    for hook in ("data-run-status", "data-run-log", "data-run-elapsed", "data-run-badge"):
        assert hook in html, f"{hook} 자리가 없다"

    # 끝난 작업은 더 물을 것이 없다 — 폴링 스크립트도 대비책도 붙지 않는다
    _진행중_작업(monkeypatch, status="success")
    html = client.get("/runs/테스트실행").text
    assert "data-run-live" not in html and "http-equiv" not in html
    assert "계획이 완성되었습니다" in html


def test_끝난_작업에_진행_중인_단계는_없다(client, monkeypatch):
    """웹으로 실제 계획을 중단해 보고 알았다 (1.26.266).

    로그에는 '실행:' 뒤에 '완료:'가 없어 단계가 running으로 남고, 화면은
    **중단됨 배지 아래에서 한 단계가 계속 깜박였다.** 끝난 작업이면 그 단계는
    '여기서 멈춤'이다 — 중단·실패·추적 끊김 모두 같다.
    """
    for status in ("cancelled", "failed", "interrupted"):
        _진행중_작업(monkeypatch, status=status)
        d = client.get("/api/runs/테스트실행").json()
        assert [s["status"] for s in d["progress"]] == ["done", "stopped", "pending"], status
        html = client.get("/runs/테스트실행").text
        assert "여기서 멈춤" in html and "진행 중</span>" not in html, status

    # 돌고 있는 동안은 그대로 진행 중이다
    _진행중_작업(monkeypatch)
    assert client.get("/api/runs/테스트실행").json()["progress"][1]["status"] == "running"


# ── 성과 지표 화면의 배치 (1.26.175) ─────────────────────────────────

def _kpi_rows():
    """성과 지표 표가 그려질 만큼의 KPI 두 줄.

    ⚠️ 실제 DB에 기대면 안 된다 — `conftest.isolate_db`가 모든 테스트를 **빈
    임시 DB**로 돌려서 `{% if rows %}`가 표를 통째로 지운다. 1.26.156·158에
    이어 **세 번째**로 같은 함정에 걸렸다.
    """
    import pandas as pd
    return pd.DataFrame([
        {"run_label": "2026-08-27 23", "duration": "_10_15",
         "computed_at": "2026-08-27 23:16", "stations": 245, "clusters": 16,
         "vehicles_used": 14, "bikes_moved": 257, "avg_improvement_rate": 0.70,
         "target_met_ratio": 0.42, "reachable_ratio": 0.58, "gap_median": 6,
         "gap_max": 55, "total_distance_km": 451.0, "max_cluster_minutes": 136.0,
         "time_budget_minutes": 120.0, "time_budget_met": 0.9,
         "improvement_per_km": 1.35, "stockout_hours_before": 1.77,
         "stockout_hours_after": 0.53},
        {"run_label": "2026-08-26 23", "duration": "_05_10",
         "computed_at": "2026-08-26 23:23", "stations": 249, "clusters": 15,
         "vehicles_used": 15, "bikes_moved": 249, "avg_improvement_rate": 0.71,
         "target_met_ratio": 0.44, "reachable_ratio": 0.60, "gap_median": 5,
         "gap_max": 48, "total_distance_km": 468.0, "max_cluster_minutes": 110.0,
         "time_budget_minutes": 120.0, "time_budget_met": 1.0,
         "improvement_per_km": 1.21, "stockout_hours_before": 1.70,
         "stockout_hours_after": 0.60},
    ])


def test_글자_열이_남는_폭을_통째로_삼키지_않는다(client, monkeypatch):
    """🔴 실측에서 `실행` 600px · `회차` 318px인데 정작 읽어야 할 개선률은
    70px이었다(1400px 화면).

    숫자 열에는 `width: 1%`가 있어 제 내용만큼만 차지하는데 글자 열에는 그런
    장치가 없어, 남는 폭 900px을 둘이 나눠 가졌다. 열 이름과 값 사이가 휑하게
    벌어져 눈으로 이어지지 않는다(DESIGN.md '표'가 `width: 1%`를 둔 이유가
    바로 이것이다).
    """
    from webapp import store
    monkeypatch.setattr(store, "kpi", lambda *a, **k: _kpi_rows())

    body = client.get("/kpi").text
    assert '<th scope="col" class="tight">실행</th>' in body
    assert 'class="tight"><span class="tip" data-tip="계획한 시간대입니다' in body


def test_기본_화면에_투입과_산출이_함께_보인다(client, monkeypatch):
    """개선률만 보이면 *"얼마를 들여 얻은 값인가"* 를 알 수 없다.

    `차량`(투입)과 `옮긴 대수`(산출)는 접힌 열에 있어 **모든 열 보기**를 눌러야
    나왔다. 남는 폭을 나눠 가질 열이 필요하기도 했다 — 둘을 올려 기본 화면이
    일곱 열로 고르게 찬다.
    """
    from webapp import store
    monkeypatch.setattr(store, "kpi", lambda *a, **k: _kpi_rows())

    body = client.get("/kpi").text
    assert '<th scope="col" class="num"><span class="tip" data-tip="실제로 출동한 차량 수입니다.">차량</span></th>' in body
    assert '<th scope="col" class="num"><span class="tip" data-tip="옮긴 자전거 총 대수입니다.">옮긴 대수</span></th>' in body


def test_절이_다섯인_화면에_차례가_붙는다(client):
    """끝까지 내려가면 앞에 무엇이 있었는지 기억나지 않는다.

    ⚠️ **항목을 손으로 적지 않는다** — 스크립트가 본문 `h2`에서 읽는다.
    차례를 템플릿에 적어 두면 절을 고칠 때 반드시 한쪽이 낡는다.
    """
    body = client.get("/kpi").text
    assert "data-toc=" in body, "차례를 붙일 자리가 없다"
    # 절 이름이 템플릿에 박혀 있으면 안 된다(h2에서 읽어야 한다).
    marker = body[body.index("data-toc="):body.index("data-toc=") + 200]
    assert "추세" not in marker and "효과와 비용" not in marker


def test_차례가_본문_안쪽_끝에만_머물지_않는다(client, monkeypatch):
    """🔴 처음 놓았을 때는 본문(1200px) 상자 **안쪽**에 갇혀 있었다(1.26.175) — 그
    바깥의 진짜 빈 공간(뷰포트 오른쪽 끝까지)은 그대로 버려두고 있었다
    (실측 1500px 화면: 차례 오른쪽 끝~뷰포트 끝이 174px 비어 있었다).

    그 여백의 절반만큼만 밀어 본 판(1.26.177)도 있었지만, 화면이 넓을수록
    본문도 차례도 못 쓰는 빈 띠가 둘 사이에 남아 **본문 글줄이 왼쪽으로
    쏠려 보인다**는 지적을 받았다(1.26.187, 사용자 확인). 지금은 차례를
    뷰포트 오른쪽 가장자리에 작은 틈(`--sp-lg`)만 두고 바짝 붙이고,
    본문의 예약 폭은 그만큼 **넓은 화면에서 0까지 줄어야 한다** —
    고정 px로 늘 같은 폭을 비워 두면 넓은 화면에서 그 폭이 통째로 낭비된다.
    """
    body = client.get("/kpi").text
    start = body.index(":root[data-has-toc] .toc {")
    assert "right: var(--sp-lg);" in body[start:start + 300], (
        "차례가 뷰포트 오른쪽 가장자리에 고정 틈으로 붙지 않는다")
    # 50vw는 화면 배율(85%, 2026-11-07)로 나눈다. 안 나누면 배율이 켜진 창에서 vw가 한 번 더
    # 줄어 본문이 크롬 85% 확대보다 좁아지고 추세 그래프가 4열에서 3열로 떨어졌다(실측).
    assert ("max(0px, calc(600px + var(--sp-lg) + var(--toc-w) - 50vw / var(--page-zoom)))"
            in body), (
        "본문의 예약 폭이 넓은 화면에서 0으로 줄지 않거나, 차례의 오른쪽 틈(sp-lg)을 "
        "안 셈해 본문 글자와 차례가 겹친다(또는 vw를 화면 배율로 나누지 않았다)")


def test_실행_차량운용_화면에도_차례가_붙는다(client):
    """차례는 /kpi 전용이 아니다 — 절이 여럿인 다른 화면에도 도입한다.

    붙이는 쪽이 할 일은 `<div data-toc>` 한 줄뿐이고(1.26.175 설계), 항목은
    본문 h2에서 스크립트가 읽으므로 이 화면들에는 그 한 줄만 있으면 된다.
    /run·/vehicles는 h2가 자료 유무와 무관하게 항상 그려져 실제 자료 없이도
    검사할 수 있다.
    """
    for path in ("/run", "/vehicles"):
        body = client.get(path).text
        assert "data-toc=" in body, f"{path}에 차례를 붙일 자리가 없다"


def test_지도_화면에도_차례가_붙는다(client, monkeypatch):
    """/maps는 분류(h2)가 자료에서 나오므로 자료를 심어야 h2가 둘 이상 된다."""
    monkeypatch.setattr(app_module.catalog, "list_maps", lambda: _fake_groups(2))
    body = client.get("/maps").text
    assert "data-toc=" in body, "/maps에 차례를 붙일 자리가 없다"


def test_재고_수집_화면에도_차례가_붙는다(client, monkeypatch):
    """/collect의 h2(날짜별 수집 현황)는 `rows`가 있을 때만 그려지므로 자료를 심어야 한다."""
    from webapp import collect_view

    monkeypatch.setattr(collect_view, "context", lambda **_: _collect_ctx())
    body = client.get("/collect").text
    assert "data-toc=" in body, "/collect에 차례를 붙일 자리가 없다"


def test_사용_안내의_바로가기_줄이_차례로_바뀌었다(client):
    """예전에는 손으로 적은 '바로가기' 칩 줄이 있었다 — 절을 고치면 이 줄만
    낡는다(다른 화면의 차례를 다 자동화해 놓고 여기만 손으로 적어 둘 이유가
    없다). 차례로 바꾸고 그 줄은 없앤다.
    """
    body = client.get("/guide").text
    assert "data-toc=" in body, "/guide에 차례를 붙일 자리가 없다"
    assert "바로가기" not in body, "손으로 적은 바로가기 줄이 아직 남아 있다"


def test_빈_CSV_미리보기가_500으로_죽지_않는다(client, tmp_path, monkeypatch):
    """🔴 **빈 산출물은 정상이다** — 한쪽 후보만 있는 시간대에서 나온다.

    그런데 `/preview`가 헤더조차 없는 CSV에서 `EmptyDataError`로 터져
    **화면 전체가 500**이 됐다(1.26.188). 파이프라인 안쪽(ilp·vrp·step4)은
    같은 부류를 함께 쓸었지만, 이쪽은 **사용자에게 보이는 화면**이라
    증상이 가장 나쁘다.
    """
    from webapp import catalog

    빈파일 = tmp_path / "빈산출물.csv"
    빈파일.write_bytes(b"")
    monkeypatch.setattr(catalog, "DATA_ROOT", tmp_path)

    응답 = client.get("/preview/빈산출물.csv")

    assert 응답.status_code == 200, "빈 CSV는 404도 500도 아니다 — 빈 표다"
    assert "내용이 없는 파일입니다" in 응답.text


def test_cp949_CSV_미리보기가_500으로_죽지_않는다(client, tmp_path, monkeypatch):
    """`data/` 아래에는 산출물(UTF-8)만 있는 것이 아니다 (1.26.263).

    원천 대여이력·기상자료는 cp949이고 `/preview`는 `data/` 아래 `.csv`면
    무엇이든 받는다 — 실측: `raw_data/날씨/기상자료 (2025년).csv`가 500이었다.
    """
    from webapp import catalog

    (tmp_path / "원천.csv").write_bytes("대여소,수량\n한글,1\n".encode("cp949"))
    (tmp_path / "빈칸.csv").write_text("a,b\n1,\n", encoding="utf-8")
    (tmp_path / "깨짐.csv").write_bytes(b'a,b\n1,2\n"unclosed\n' * 3 + b'\xff\xfe\x00')
    monkeypatch.setattr(catalog, "DATA_ROOT", tmp_path)

    응답 = client.get("/preview/원천.csv")
    assert 응답.status_code == 200
    assert "한글" in 응답.text and "cp949" in 응답.text, "인코딩을 밝혀야 한다"

    # 빈 칸은 빈 칸이다 — pandas 기본 `NaN` 글자가 화면에 찍히면 안 된다.
    assert "NaN" not in client.get("/preview/빈칸.csv").text

    # 어느 인코딩으로도 표가 안 되면 500이 아니라 '표로 읽을 수 없다'는 400이다.
    응답 = client.get("/preview/깨짐.csv", headers={"accept": "text/html"})
    assert 응답.status_code in (200, 400), f"미리보기가 {응답.status_code}로 죽었다"
    if 응답.status_code == 400:
        assert "표로 읽을 수 없는" in 응답.text


def test_목록을_만드는_사이_파일이_지워져도_화면은_뜬다(tmp_path, monkeypatch):
    """`forget_run.py`·지도 다시 그리기가 파일을 지우는 순간 `/data`·`/run`이
    `FileNotFoundError`로 통째로 500이 될 수 있었다 (1.26.263). 그 파일만 뺀다."""
    import os
    from webapp import catalog

    folder = tmp_path / "pp_data" / "순수요"
    folder.mkdir(parents=True)
    (folder / "a.csv").write_text("x\n", encoding="utf-8")
    (folder / "b.csv").write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(catalog, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(catalog, "PP_ROOT", tmp_path / "pp_data")

    # 목록은 `os.scandir`의 `DirEntry`로 읽는다(2026-12-02 — 예전에는 `Path.stat`을 따로 불렀다). 읽는 사이
    # 지워진 파일은 `stat()`이 `FileNotFoundError`를 낸다: 그 항목의 `stat()`만 실패하게 감싼다.
    real_scandir = os.scandir

    class _Gone:
        def __init__(self, entry):
            self._entry = entry
            self.name = entry.name

        def is_file(self):
            return self._entry.is_file()

        def stat(self):
            if self.name == "b.csv":
                raise FileNotFoundError(self.name)
            return self._entry.stat()

    class _Listing:
        def __init__(self, path):
            self._real = real_scandir(path)

        def __enter__(self):
            return (_Gone(e) for e in self._real.__enter__())

        def __exit__(self, *exc):
            return self._real.__exit__(*exc)

    monkeypatch.setattr(catalog.os, "scandir", lambda path: _Listing(path))
    groups = {g["title"]: g["entries"] for g in catalog.list_csvs()}
    names = [e["name"] for e in groups["순수요"]]
    assert names == ["a.csv"], f"지워진 파일 때문에 목록이 깨졌다: {names}"


def test_날씨_실패는_짧게만_기억한다(monkeypatch):
    """실패 응답도 성공과 같은 시간(관측 10분·예보 30분) 동안 캐시했다 (1.26.263).

    기상청 API가 한 번 헛기침하면 그 뒤 30분 동안 모두가 "읽지 못했습니다"를
    봤다. 실패는 1분만 붙들어 둔다 — 연타는 막되 다음 사람은 다시 시도한다.
    """
    import weather
    from webapp import weather_view

    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise weather.WeatherError("점검 중")

    monkeypatch.setattr(weather, "fetch_hour", boom)
    monkeypatch.setattr(weather, "fetch_forecast", boom)
    weather_view.reset_cache()

    assert weather_view.current()["available"] is False
    weather_view.current()
    assert len(calls) == 1, "1분 안의 연타는 캐시로 막아야 한다"

    # 실패 뒤 1분이 지났다 — 성공 캐시(10분)보다 훨씬 이르지만 다시 묻는다.
    weather_view._CACHE["at"] -= weather_view.FAILURE_CACHE_SECONDS + 1
    weather_view.current()
    assert len(calls) == 2, "실패를 성공과 같은 시간 동안 기억하고 있다"

    calls.clear()
    assert weather_view.forecast()["available"] is False
    weather_view._FORECAST_CACHE["at"] -= weather_view.FAILURE_CACHE_SECONDS + 1
    weather_view.forecast()
    assert len(calls) == 2, "예보 실패도 짧게만 기억해야 한다"
    weather_view.reset_cache()


def test_지도_미리보기는_납작하지도_화면을_다_먹지도_않는다(client):
    """🔴 46vh는 *"너무 짧다"* 는 지적을 받았다(1.26.209, 사용자 확인) — 대전
    전역이 들어가야 하는 지도라 세로가 짧으면 시가지가 위아래로 잘린다.

    그렇다고 마음껏 키울 수도 없다. `/maps`에는 분류마다 한 장씩 **여러 장이
    세로로 선다** — 각각이 화면을 다 먹으면 아래 목록(파일 표)에 스크롤이
    닿지 않는다. 전용 화면(view.html, 76vh)보다는 낮게 둔다.
    """
    body = client.get("/maps").text
    미리보기 = re.search(r"\.map-preview \.map-frame \{ height: (\d+)vh", body)
    # 지도 틀은 화면 배율을 되돌려(실효 배율 1) vh를 그대로 쓴다(2026-11-07, 아래 배율 시험).
    전용 = re.search(r"iframe\.map-frame \{\s*zoom: calc\(1 / var\(--page-zoom\)\);"
                    r"\s*width: 100%; height: (\d+)vh", body)
    assert 미리보기 and 전용, "지도 높이 규칙을 찾지 못했다"
    assert 60 <= int(미리보기.group(1)) < int(전용.group(1)), (
        f"미리보기 {미리보기.group(1)}vh · 전용 {전용.group(1)}vh — "
        "납작하거나, 전용 화면만큼 커져 목록에 닿지 못한다")


def test_관제_화면은_85퍼센트_배율이고_좌표와_지도가_어긋나지_않는다(client):
    """사용자 요청(2026-11-07): *"크롬 줌 85% 정도 수준이 기본(100%)으로 보이게"* (1.26.420).

    `base.html` 뿌리에 `zoom: .85`를 건다. 크롬 85% 확대와 같게 보이려면 세 가지가 함께 가야 한다
    (크롬 151 실측). 하나라도 빠지면 화면은 뜨지만 어긋난다. 문자열 검사로 지킨다.
    - vw · vh에는 배율이 한 번 더 곱해진다 → `/ var(--page-zoom)`로 나눈다(지도 틀만 예외).
    - 지도 iframe은 배율을 되돌린다. 배율이 걸린 부모 안에서 Leaflet이 마우스 자리를 잘못 읽어
      마커 툴팁이 30곳 중 1곳만 떴다(되돌리면 37곳 중 36곳).
    - 스크립트가 style.left/top에 넣는 값은 배율로 나눈다(읽는 좌표는 보이는 px라 그대로).
    좁은 창(1020px 미만) · 모바일 배치 · 기기 프레임은 100% 그대로이고, 현장 앱은 base.html을 안 쓴다.
    """
    body = client.get("/kpi").text
    assert "html:not([data-narrow]):not([data-device]) { zoom: .85; --page-zoom: .85; }" in body
    assert re.search(r"@media \(min-width: 1020px\) \{\s*html:not\(\[data-narrow\]\)", body), (
        "배율은 1020px(= 차례가 켜지는 1200px × 85%) 이상에서만 켠다")
    assert not re.search(r"(?<![-\w])zoom\s*:", client.get("/m").text), (
        "현장 앱에 배율이 새어 들었다")

    styles = "".join(re.findall(r"<style>(.*?)</style>", body, flags=re.S))
    css = re.sub(r"/\*.*?\*/", "", styles, flags=re.S)
    for m in re.finditer(r"\d+(vw|vh)\b", css):
        rule = css[css.rfind("}", 0, m.start()) + 1:m.start()]
        if "map-frame" in rule:
            continue                          # 지도 틀은 실효 배율이 1이다
        assert css[m.end():m.end() + 20].startswith(" / var(--page-zoom)"), (
            f"{css[m.start() - 40:m.end() + 20]!r}: vw · vh를 화면 배율로 나누지 않았다")
    assert re.search(r"iframe\.map-frame \{\s*zoom: calc\(1 / var\(--page-zoom\)\);", css), (
        "지도 틀이 배율을 되돌리지 않는다. Leaflet 마커 툴팁 · 팝업이 안 뜬다")

    script = "".join(re.findall(r"<script>(.*?)</script>", body, flags=re.S))
    sets = re.findall(r"\.style\.(?:left|top) = ([^;]+);", script)
    assert sets, "좌표를 넣는 자리를 찾지 못했다"
    for expr in sets:
        assert "/ z" in expr, f"style.left/top = {expr}: 보이는 px를 배율로 나누지 않았다"


# ── 웹 대시보드 6차 점검 — 계산 결함 묶음 (1.26.271) ─────────────────────

def test_가중평균은_NULL_회차의_가중치를_분모에_넣지_않는다():
    """값 [1.0, NaN]·가중치 [10, 10]에서 0.5가 나왔다 (1.26.271).

    분자는 NaN 행을 건너뛰는데 분모는 그 행의 가중치를 더했다. `db.KPI_FIELDS`는
    계산 못 한 지표를 NULL로 두므로 회차 하나가 비는 날 헤드라인이 반값이 된다.
    첫 화면(`headline`)과 `/kpi`(`_weighted`)는 같은 함수를 써야 한다.
    """
    from webapp import kpi_view
    import numpy as np
    frame = pd.DataFrame({"v": [1.0, np.nan, 3.0], "w": [10, 10, 30]})
    assert kpi_view._weighted(frame, "v", "w") == pytest.approx(2.5)        # (10·1 + 30·3) / 40
    assert kpi_view.weighted_mean is kpi_view._weighted
    # 가중치가 전부 0이면 남은 값의 단순평균 — None이 아니다(첫 화면과 /kpi가 갈리던 자리)
    zero = pd.DataFrame({"v": [1.0, np.nan, 3.0], "w": [0, 0, 0]})
    assert kpi_view._weighted(zero, "v", "w") == pytest.approx(2.0)
    assert kpi_view._weighted(pd.DataFrame({"v": [np.nan], "w": [1]}), "v", "w") is None


def test_실행_종류_변경은_있는_실행만_받는다(client, monkeypatch):
    """`POST /runs/<아무 라벨>/kind`가 `runs`에 행을 만들었다 (1.26.271).

    `store.set_run_kind`는 행이 없으면 만들어 두므로 오타 난 즐겨찾기나 curl
    한 줄이 빈 라벨을 심고, 그 라벨이 저장된 실행 표와 필터 칩에 지표 없는
    칩으로 떴다 — 1.26.107이 없앤 바로 그 증상이다.
    """
    from webapp import store
    written = []
    monkeypatch.setattr(store, "run_labels",
                        lambda: pd.DataFrame({"run_label": ["있는실행"], "kind": ["plan"]}))
    monkeypatch.setattr(store, "set_run_kind", lambda label, kind: written.append((label, kind)))

    assert client.post("/runs/없는실행/kind", data={"kind": "experiment"},
                       follow_redirects=False).status_code == 404
    assert client.post("/runs/%3A%3Abad%3F/kind", data={"kind": "experiment"},
                       follow_redirects=False).status_code == 400
    assert written == [], "거절했는데 store를 불렀다"
    assert client.post("/runs/있는실행/kind", data={"kind": "experiment"},
                       follow_redirects=False).status_code == 303
    assert written == [("있는실행", "experiment")]


def test_405도_한국어_화면이다(client):
    """POST 전용 주소를 GET하면 영어 'Method Not Allowed'였다 (1.26.271)."""
    res = client.get("/runs/abc/kind", headers={"Accept": "text/html"})
    assert res.status_code == 405
    assert "그 방법으로는 열 수 없는 주소입니다" in res.text
    assert "Method Not Allowed" not in res.text


def test_끝_개행이_없는_CSV도_행_수를_맞게_센다(tmp_path):
    """`"a,b\n1,2\n3,4"`를 1행으로 셌다 (1.26.271). /preview는 원천 CSV도 받는다."""
    from webapp.app import _count_csv_rows
    no_newline = tmp_path / "a.csv"; no_newline.write_bytes(b"a,b\n1,2\n3,4")
    with_newline = tmp_path / "b.csv"; with_newline.write_bytes(b"a,b\n1,2\n3,4\n")
    header_only = tmp_path / "c.csv"; header_only.write_bytes(b"a,b")
    empty = tmp_path / "d.csv"; empty.write_bytes(b"")
    assert _count_csv_rows(no_newline) == 2
    assert _count_csv_rows(with_newline) == 2
    assert _count_csv_rows(header_only) == 0
    assert _count_csv_rows(empty) == 0


def test_수집_화면의_기대_틱은_지금_창_기준이다(monkeypatch):
    """타일이 '하루 49틱 기대'인데 머리말은 '00:00-23:50 · 10분'(144틱)이었다 (1.26.271).

    표의 첫 행(가장 오래된 날, 09~17시 시절)의 기대치를 집었다. 표의 '기대' 열은
    그날 창이 맞고, 타일은 오늘 창이 맞다.
    """
    from webapp import collect_view
    from datetime import time as clock

    class 도구:
        DEFAULT_WINDOW = "00:00-23:50"; DEFAULT_INTERVAL = 10; TASK_NAME = "PBR재고수집"
        @staticmethod
        def registered_args():
            return {"window": "00:00-23:50", "interval": 10, "include_holidays": True}
        @staticmethod
        def parse_window(window):
            return clock(0, 0), clock(23, 50)
        @staticmethod
        def expected_ticks(start, end, interval):
            return 144
        @staticmethod
        def coverage(start, end, interval):
            return pd.DataFrame([
                {"날짜": "2026-08-25", "요일": "화", "틱": 49, "기대": 49, "결측": 0, "실패": 0,
                 "구간": 1, "덮은 시간": "09:00~17:00", "상태": "온전"},
                {"날짜": "2026-09-21", "요일": "월", "틱": 140, "기대": 144, "결측": 4, "실패": 0,
                 "구간": 1, "덮은 시간": "00:00~23:50", "상태": "결측"},
            ])

    monkeypatch.setattr(collect_view, "_tool", lambda: 도구)
    monkeypatch.setattr(collect_view.store, "stock_station_count", lambda: 1361)
    ctx = collect_view.context()
    assert ctx["expected"] == 144, f"첫 행의 기대치를 집었다: {ctx['expected']}"
    first_day = next(r for r in ctx["rows"] if r["날짜"] == "2026-08-25")   # 표는 최신 날짜가 앞이라 날짜로 찾는다
    assert first_day["기대"] == 49, "표의 그날 기대치는 그대로여야 한다"


# ── 웹 대시보드 6차 점검 — 낡은 안내·조작 흐름 접근성 묶음 (1.26.272) ──────────

def test_문서형_화면이_코드를_따라왔다(client):
    """안내와 첫 화면은 코드보다 늦게 낡는다 (1.26.272).

    첫 화면은 5개월·n=15 검정을, 안내는 "3초마다 새로고침"과 "보통 2~4분"을
    말하고 있었다 — 각각 README(12개월·n=36), 1.26.265(부분 갱신), 1.26.214(예상은
    기록에서)가 바꾼 것들이다.
    """
    # 첫 화면의 검정 문장과 '검증된 효과' 표는 1.26.308에 뺐다 — 운영자에게 필요한 정보가 아니고,
    # 한 화면에 들어와야 한다. 낡은 수치가 다시 붙지 않는지만 본다.
    home = client.get("/").text
    assert "n = 15" not in home and "검증된 효과" not in home
    guide = client.get("/guide").text
    assert "저절로 새로고침" not in guide and "3초마다 진행 상황을 받아" in guide
    assert "보통 2~4분" not in guide
    assert "2분 남짓" not in client.get("/run").text


def test_조작_흐름의_접근성_고침이_템플릿에_있다(client):
    """axe가 속성 유무를 봤다면 여기는 조작 흐름이다 (1.26.272).

    스크롤되는 로그가 초점을 못 받으면 키보드로 못 내리고, 정렬 단추 30개가 같은
    이름이면 어느 열인지 모르고, 앵커로 들어온 행이 고정 내비 뒤에 숨는다.
    """
    run = client.get("/run").text          # base.html의 스크립트가 실린다
    assert 'tabindex="0" aria-label="실행 로그"' in \
        Path("webapp/templates/run_detail.html").read_text(encoding="utf-8")
    assert "var colName" in run and '"정렬 전환")' in run, "정렬 단추 이름에 열 이름이 없다"
    assert 'document.querySelectorAll("[id]").forEach(function (h) { h.style.scrollMarginTop' in run
    assert 'copy.querySelectorAll(".hint")' in run, "차례가 부제까지 복사한다"
    assert run.count("--on-critical:") == 3, "위험 채움 위 글자 토큰이 라이트·다크 두 블록에 없다"
    assert "color: #fff; }" not in run.split(".btn.danger")[1][:200]
    assert ".table-open, .table-panel { display: none !important; }" in run
    assert 'data-estimate-text role="status"' in run


def test_kpi_표는_짝_없는_NULL도_그린다(client, monkeypatch):
    """`gap_max`·`stockout_hours_after`가 짝(`gap_median`·`_before`)만 검사받고
    `round`에 들어갔다 (1.26.272). 둘이 따로 NULL이면 화면 전체가 500이다."""
    from webapp import store
    rows = _kpi_rows()
    for col in ("gap_max", "stockout_hours_after"):
        if col in rows:
            rows[col] = None
    monkeypatch.setattr(store, "kpi", lambda *a, **k: rows)
    res = client.get("/kpi")
    assert res.status_code == 200, res.text[:300]


def test_기사와_사용자에게_버전_번호와_날_JSON을_들이대지_않는다(client):
    """지시서에 '(1.19.1 이전 산출물)', 차량 표의 이력 링크가 날 JSON '보기'였다 (1.26.272)."""
    orders_tpl = Path("webapp/templates/orders.html").read_text(encoding="utf-8")
    assert "1.19.1" not in orders_tpl
    vehicles_tpl = Path("webapp/templates/vehicles.html").read_text(encoding="utf-8")
    assert '>보기</a>' not in vehicles_tpl and 'title="이 차량의 배정 이력 원자료(JSON)">JSON</a>' in vehicles_tpl
    # 결측 가드는 그대로다 — 비교 대상만 행별 예산으로 바뀌었다(1.26.284 검토)
    assert "a.minutes is not none and a.minutes > (a.budget_minutes or time_budget)" in vehicles_tpl


# ── 웹 대시보드 6차 점검 — 내구성 묶음 (1.26.273) ───────────────────────────

def test_작업_이력은_원자적으로_저장되고_깨진_파일은_경고한다(capsys):
    """`write_text`로 바로 덮어쓰면 쓰는 도중 죽은 `runs.json`이 반쪽만 남고,
    `_load_registry`는 그것을 **조용히** 빈 이력으로 읽었다 (1.26.273)."""
    import json
    jobs._jobs.clear()
    jobs._jobs["x"] = jobs.Job(id="x", status="success", started_at="2026-09-22 10:00:00",
                               finished_at="2026-09-22 10:01:00")
    jobs._save_registry()
    assert json.loads(jobs.REGISTRY_FILE.read_text(encoding="utf-8"))[0]["id"] == "x"
    assert not list(jobs.REGISTRY_FILE.parent.glob("*.tmp")), "임시 파일이 남았다"

    jobs.REGISTRY_FILE.write_text('[{"id": "x", "status": ', encoding="utf-8")   # 반쪽
    jobs._jobs.clear()
    jobs._load_registry()
    assert jobs._jobs == {}
    assert "[경고]" in capsys.readouterr().out, "깨진 이력을 조용히 버렸다"


def test_막_끝난_작업은_중단할_수_없다(monkeypatch):
    """프로세스가 끝난 뒤 `_watch`가 락을 잡기 전에 들어온 중단이 성공한 실행을
    `cancelled`로 기록했다 (1.26.273). 창은 수 ms지만 기록은 영구다."""
    class 끝난프로세스:
        def poll(self):
            return 0
    job = jobs.Job(id="끝남", status="running", started_at="2026-09-22 10:00:00")
    jobs._jobs.clear(); jobs._jobs[job.id] = job
    monkeypatch.setattr(jobs, "_running_proc", 끝난프로세스())
    assert jobs.cancel_job("끝남") is False
    assert job.cancelled is False


def test_이력_저장이_실패해도_완료_훅은_돈다(monkeypatch, capsys):
    """동기화 클라이언트·백신이 `runs.json`을 잠그면 `_watch` 스레드가 죽어
    캐시 비우기 훅이 안 불렸다 (1.26.273). 메모리 상태는 맞으니 화면은 살지만
    히트맵이 낡는다."""
    import io
    class 프로세스:
        def wait(self):
            return 0
    called = []
    job = jobs.Job(id="훅", status="running", started_at="2026-09-22 10:00:00")
    jobs._jobs.clear(); jobs._jobs[job.id] = job
    monkeypatch.setattr(jobs, "_save_registry", lambda: (_ for _ in ()).throw(OSError("locked")))
    monkeypatch.setattr(jobs, "_finished_hooks", [lambda j: called.append(j.id)])
    jobs._watch(job, 프로세스(), io.StringIO())
    assert job.status == "success" and called == ["훅"]
    assert "저장하지 못했습니다" in capsys.readouterr().out


def test_시작할_때_이력_저장이_실패해도_감시_스레드는_뜬다(monkeypatch, capsys):
    """위 시험의 반대쪽 — `start_job()`의 첫 저장이 OSError를 내면 감시 스레드를 띄우는
    줄에 닿지 못했다(1.26.408). 프로세스는 이미 돌고 `_running_proc`에 등록돼 있어 작업이
    '실행 중'에 굳고, 그 뒤 모든 실행이 409였다(서버를 재시작해야 풀렸다)."""
    class 프로세스:
        def wait(self):
            return 0

    monkeypatch.setattr(jobs.subprocess, "Popen", lambda command, **kw: 프로세스())
    monkeypatch.setattr(jobs, "_save_registry", lambda: (_ for _ in ()).throw(OSError("locked")))
    job = jobs.start_job([])
    for _ in range(100):                     # 감시 스레드가 끝낼 때까지
        if not job.is_running:
            break
        time.sleep(0.02)

    assert job.status == "success", "감시 스레드가 뜨지 않아 '실행 중'에 굳었다"
    assert jobs.running_job() is None, "다음 실행이 막힌다"
    assert "저장하지 못했습니다" in capsys.readouterr().out


def test_store는_DB가_죽어도_화면을_살린다(monkeypatch, capsys):
    """세 함수만 예외를 안 삼켰다 — `stockout_calibration`은 `db.session()`이 try 밖,
    `stock_station_count`·`periods_with_rentals`는 try가 없어 /kpi·/run이 500이었다
    (1.26.273). 새로 낸 `backtest`·`net_demand`도 같은 규약이다."""
    from webapp import store
    class 죽은세션:
        def __enter__(self):
            raise RuntimeError("database is locked")
        def __exit__(self, *a):
            return False
    monkeypatch.setattr(store.db, "session", lambda *a, **k: 죽은세션())
    assert store.stockout_calibration() == []
    assert store.stock_station_count() == 0
    assert store.periods_with_rentals() == frozenset()
    assert store.backtest().empty and store.net_demand("25년 11월").empty
    assert capsys.readouterr().out.count("[경고]") == 5


def test_결품_보정_배율이_빈_행은_화면에_넘기지_않는다(monkeypatch):
    """측정 쪽은 복원 결품이 0이면 배율을 NULL로 저장한다. 그 행이 `/kpi`의
    `min`/`format`에 들어가면 None은 TypeError로 화면 전체가 500, NaN은 "nan배"였다(1.26.408)."""
    from webapp import store

    frame = pd.DataFrame({"duration": ["_05_10", "_10_15", "_15_20"],
                          "ratio": [None, 1.4, float("nan")]})
    monkeypatch.setattr(store.db, "latest_stockout_calibration", lambda conn: frame)
    assert [row["ratio"] for row in store.stockout_calibration()] == [1.4]

    monkeypatch.setattr(store.db, "latest_stockout_calibration", lambda conn: frame.iloc[[0]])
    assert store.stockout_calibration() == [], "다 비었으면 '실제 결품은 이보다 큽니다' 쪽으로 가야 한다"


def test_kpi_view는_db를_직접_부르지_않고_캐시는_순수요_지문을_따른다(monkeypatch):
    """1.19.3부터 알려진 예외였던 직접 import를 store로 옮겼고(1.26.273), 히트맵
    캐시 열쇠에 **그 기간 순수요의 지문**을 넣어 CLI 실행 뒤에도 옛 그림이 남지 않게 했다.
    (1.26.273은 DB 파일의 수정 시각을 열쇠로 썼는데 수집기가 10분마다 깨뜨려서 지문으로 바꿨다, 2026-12-02.)"""
    from webapp import kpi_view, store
    src = Path(kpi_view.__file__).read_text(encoding="utf-8")
    assert "import db" not in src.replace("from webapp import store", "")

    sentinel = {"rows": ["보초"], "cols": [], "matrix": [], "scale": 0.0, "period": "25년 11월"}
    kpi_view._heatmap_cache.clear()
    kpi_view._heatmap_cache[("25년 11월", (1,))] = sentinel
    monkeypatch.setattr(store, "net_demand_stamp", lambda period: (1,))
    assert kpi_view.demand_heatmap("25년 11월") is sentinel
    monkeypatch.setattr(store, "net_demand_stamp", lambda period: (2,))    # CLI가 순수요를 다시 썼다
    monkeypatch.setattr(store, "net_demand", lambda period: pd.DataFrame())
    fresh = kpi_view.demand_heatmap("25년 11월")
    assert fresh is not sentinel and fresh["rows"] == []
    kpi_view._heatmap_cache.clear()


def _net_frame(scale: int = 1, days: int = 14) -> pd.DataFrame:
    """순수요 표 하나(2026-03 앞 `days`일, 대여소 3곳). 값은 `scale`에 비례한다."""
    from db import NET_COLUMNS

    rows = []
    for day in range(days):
        for st in range(3):
            row = {"날짜": f"2026-03-{day + 1:02d}", "station_id": f"ST{st:04d}"}
            row.update({col: scale * ((day + st + i) % 7 - 3) for i, col in enumerate(NET_COLUMNS)})
            rows.append(row)
    return pd.DataFrame(rows)


def test_히트맵_캐시는_수집기가_DB를_써도_깨지지_않고_순수요가_바뀌면_깨진다(tmp_path, monkeypatch):
    """열쇠가 DB 파일의 수정 시각이라 재고 수집기가 쓸 때마다(10분) 깨져, 순수요가 그대로여도 히트맵(약 780ms)을
    다시 만들었다(2026-12-02 점검). 열쇠를 **그 기간 순수요의 지문**으로 바꿨다.

    - DB 파일이 다시 쓰였어도(수집기) 순수요가 같으면 **다시 만들지 않는다**.
    - 순수요를 같은 모양(행 수·rowid)으로 값만 바꿔 다시 쓰면(`rebuild_net_demand.py`) **다시 만든다**.
      행 수·MAX(rowid)만 지문으로 삼으면 이 경우를 놓친다: `save_frame`은 기간의 행을 지우고 다시 넣는데 그 기간이 표의
      맨 끝이면 같은 rowid로 돌아온다.
    - 결과는 지문 열쇠를 쓰기 전과 같다(캐시를 비우고 새로 만든 것과 같다)."""
    import os

    import db
    from webapp import kpi_view, store

    monkeypatch.setenv("PBR_DB_PATH", str(tmp_path / "heat.db"))
    period = "26년 03월"
    with db.session() as conn:
        db.save_frame(conn, "net_demand", _net_frame(1), period=period)

    builds = []
    real_net_demand = store.net_demand
    monkeypatch.setattr(store, "net_demand", lambda p: builds.append(p) or real_net_demand(p))
    kpi_view.reset_cache()

    first = kpi_view.demand_heatmap(period)
    assert first["rows"] and builds == [period]
    assert kpi_view.demand_heatmap(period) is first and builds == [period]

    # 수집기가 같은 DB 파일에 썼다 — 다른 표만 바뀌었고 파일 수정 시각은 달라졌다.
    with db.session() as conn:
        conn.execute("INSERT INTO stock_history (observed_at, station_id, stock) VALUES ('2026-12-02 07:00', 'ST0001', 3)")
        conn.commit()
    path = db.active_db_path()
    later = path.stat().st_mtime + 600
    os.utime(path, (later, later))
    assert kpi_view.demand_heatmap(period) is first, "순수요가 그대로인데 히트맵을 다시 만들었다"
    assert builds == [period]

    # 같은 모양으로 값만 바꿔 다시 쓴다(행 수·rowid 범위가 같다).
    with db.session() as conn:
        before = conn.execute("SELECT COUNT(*), MAX(rowid) FROM net_demand WHERE period=?", (period,)).fetchone()
        db.save_frame(conn, "net_demand", _net_frame(2), period=period)
        after = conn.execute("SELECT COUNT(*), MAX(rowid) FROM net_demand WHERE period=?", (period,)).fetchone()
    assert before == after, "이 시험은 같은 모양 재작성을 가정한다(행 수·rowid가 같아야 한다)"
    later += 600
    os.utime(path, (later, later))
    rebuilt = kpi_view.demand_heatmap(period)
    assert rebuilt is not first and len(builds) == 2, "순수요가 바뀌었는데 옛 그림이 남았다"
    assert rebuilt["scale"] == pytest.approx(first["scale"] * 2)

    # 결과 동일: 캐시를 모두 비우고 새로 만든 것과 같다.
    kpi_view.reset_cache()
    assert kpi_view.demand_heatmap(period) == rebuilt
    # 기간이 없으면 빈 그림이고 예외가 없다.
    assert kpi_view.demand_heatmap("99년 01월")["rows"] == []
    kpi_view.reset_cache()


def _scan_glob_original(categories) -> list:
    """옛 `catalog._scan` 사본(2026-12-02 전) — `Path.glob` + 파일마다 `is_file()`·`stat()`. 새 구현의 기준이다."""
    import time as _time

    from webapp import catalog

    result = []
    for title, subdir, pattern in categories:
        folder = catalog.PP_ROOT / subdir
        entries = []
        if folder.exists():
            for path in folder.glob(pattern):
                try:
                    if path.is_file():
                        stat = path.stat()
                        entries.append({
                            "name": path.name,
                            "relpath": path.relative_to(catalog.DATA_ROOT).as_posix(),
                            "mtime": _time.strftime("%Y-%m-%d %H:%M", _time.localtime(stat.st_mtime)),
                            "mtime_raw": stat.st_mtime,
                            "size_kb": max(1, stat.st_size // 1024),
                        })
                except OSError:
                    continue
            entries.sort(key=lambda e: e["mtime_raw"], reverse=True)
        result.append({"title": title, "entries": entries})
    return result


def test_산출물_스캔은_옛_glob_구현과_같은_목록을_낸다(tmp_path, monkeypatch):
    """`_scan`이 `Path.glob`로 이름을 얻고 파일마다 `is_file()`·`stat()`을 따로 불러 산출물 400여 개에서 234ms였다.
    `os.scandir` 한 번으로 바꿨다(83ms, 2026-12-02 점검). **같은 목록·같은 순서**여야 한다: 대소문자 다른 확장자,
    패턴에 안 맞는 이름, 폴더인 `*.csv`, 점으로 시작하는 파일, 수정 시각이 같은 파일(안정 정렬), 없는 폴더."""
    import os

    from webapp import catalog

    data = tmp_path / "data"
    pp = data / "pp_data"
    monkeypatch.setattr(catalog, "DATA_ROOT", data)
    monkeypatch.setattr(catalog, "PP_ROOT", pp)

    for _title, subdir, _pattern in catalog.MAP_CATEGORIES[:2] + catalog.CSV_CATEGORIES[:4]:
        folder = pp / subdir
        folder.mkdir(parents=True, exist_ok=True)
        for i, name in enumerate(["a (1).html", "b (2).html", "c.HTML", "d (3).csv", "E (4).CSV", ".숨김.csv",
                                  "ILP_plan_05_10 (x).csv", "VRP_plan_05_10 (x).csv", "verification_05_10 (x).csv",
                                  "route_summary_05_10 (x).csv", "메모.txt", "ILP_plan.json"]):
            f = folder / name
            f.write_text("x" * (i * 700), encoding="utf-8")
            stamp = 1_700_000_000 + (i // 3) * 3600                 # 셋씩 같은 수정 시각 → 안정 정렬 확인
            os.utime(f, (stamp, stamp))
        (folder / "폴더.csv").mkdir(exist_ok=True)                  # 이름은 맞지만 파일이 아니다
    # 나머지 분류의 폴더는 일부러 만들지 않는다 — 없는 폴더는 빈 목록이다.

    categories = catalog.MAP_CATEGORIES + catalog.CSV_CATEGORIES
    got, want = catalog._scan(categories), _scan_glob_original(categories)
    assert got == want
    assert sum(len(g["entries"]) for g in got) > 10, "비교할 파일이 너무 적다 — 시험이 공허하다"
    assert any(not g["entries"] for g in got), "없는 폴더 분류가 빠졌다"
    assert catalog.list_csvs() == _scan_glob_original(catalog.CSV_CATEGORIES)


def test_오래된_지도의_지문은_다시_읽지_않고_갓_쓴_파일은_늘_읽는다(tmp_path, monkeypatch):
    """`_stamp_of_file`이 열 때마다 지도 머리 64KB를 읽어 해시했다(401장 0.23초). 수정된 지 2초 넘은 파일은
    `(경로, mtime_ns, 크기)`로 기억한다(2026-12-02 점검). 갓 쓴 파일은 1.26.128의 mtime 눈금 틈(연속 쓰기가
    크기·mtime_ns까지 같은 80%) 때문에 지금처럼 머리를 읽어 가른다. 결과는 늘 같다."""
    import os
    import time

    from webapp import catalog

    opened = []
    real_open = Path.open

    def counting_open(self, mode="r", *a, **k):
        if self.suffix == ".html" and mode == "rb":      # `_stamp_of_file`이 머리를 읽는 열기(쓰기 열기는 세지 않는다)
            opened.append(self.name)
        return real_open(self, mode, *a, **k)

    monkeypatch.setattr(Path, "open", counting_open)
    catalog._SETTLED_STAMPS.clear()
    catalog._FILE_STAMPS.clear()

    old, fresh = tmp_path / "old.html", tmp_path / "fresh.html"
    for f, stamp in ((old, "aaaaaaaaaaaa"), (fresh, "bbbbbbbbbbbb")):
        f.write_text(f'<div data-mapviz="{stamp}"></div>', encoding="utf-8")
    past = time.time() - 3600
    os.utime(old, (past, past))                           # 한 시간 전에 쓴 파일

    # 값은 둘 다 맞고, 오래된 쪽은 한 번만 읽는다.
    for _ in range(3):
        assert catalog._stamp_of_file(old) == "aaaaaaaaaaaa"
    assert opened.count("old.html") == 1, f"오래된 파일의 머리를 {opened.count('old.html')}번 읽었다"
    for _ in range(3):
        assert catalog._stamp_of_file(fresh) == "bbbbbbbbbbbb"
    assert opened.count("fresh.html") == 3, "갓 쓴 파일은 늘 머리를 읽어 해시로 가려야 한다(1.26.128)"

    # 나중에 다시 쓰면(수정 시각이 달라진다) 옛 지문을 내지 않는다 — 크기가 같아도.
    old.write_text('<div data-mapviz="cccccccccccc"></div>', encoding="utf-8")
    past2 = time.time() - 1800
    os.utime(old, (past2, past2))
    assert catalog._stamp_of_file(old) == "cccccccccccc", "다시 쓴 오래된 파일이 옛 지문을 냈다"
    # 파일이 사라지면 None (예외 없이)
    old.unlink()
    assert catalog._stamp_of_file(old) is None
    catalog._SETTLED_STAMPS.clear()


def test_지도_지문은_오래된_파일_기억을_꺼도_같다(tmp_path, monkeypatch):
    """오래된 파일 기억이 결과를 바꾸지 않는다: 기억을 끈 것(문턱을 무한대로)과 켠 것의 지문이 같다."""
    import os
    import time

    from webapp import catalog

    files = []
    for i in range(6):
        f = tmp_path / f"m{i}.html"
        f.write_text(f'<div data-mapviz="{i:012d}"></div>' if i % 2 else "<div>도장 없음</div>", encoding="utf-8")
        past = time.time() - (10 + i * 100)
        os.utime(f, (past, past))
        files.append(f)
    catalog._SETTLED_STAMPS.clear()
    catalog._FILE_STAMPS.clear()
    cached = [catalog._stamp_of_file(f) for f in files]
    assert [catalog._stamp_of_file(f) for f in files] == cached
    monkeypatch.setattr(catalog, "SETTLED_SECONDS", 1e12)         # 기억을 끈다
    catalog._SETTLED_STAMPS.clear()
    catalog._FILE_STAMPS.clear()
    assert [catalog._stamp_of_file(f) for f in files] == cached
    assert cached == [None, "000000000001", None, "000000000003", None, "000000000005"]


def test_예산_준수는_그_회차가_계획될_때의_예산으로_센다(client, monkeypatch):
    """`/vehicles` 타일이 상수 `TIME_BUDGET_MINUTES` 하나로 과거 회차 전부를 재고
    있었다 (1.26.273). 예산은 실행마다 바뀌고 `kpi_summary.time_budget_minutes`에
    함께 적힌다 — 첫 화면은 이미 그 열을 쓰고 있었다."""
    from webapp import store
    # 예산 표는 kpi_summary에서 나온다 — NULL인 회차는 빠진다(그 회차는 지금 상수로 본다)
    kpi = pd.DataFrame({"run_label": ["A", "B"], "duration": ["_05_10", "_05_10"],
                        "time_budget_minutes": [90.0, None]})
    monkeypatch.setattr(store, "kpi", lambda *a, **k: kpi)
    assert store.time_budgets() == {("A", "_05_10"): 90.0}

    rows = pd.DataFrame([
        {"run_label": "A", "duration": "_05_10", "minutes": 100.0, "vehicle_id": "V01"},
        {"run_label": "B", "duration": "_05_10", "minutes": 100.0, "vehicle_id": "V02"},
    ])
    monkeypatch.setattr(store, "vehicle_assignments", lambda *a, **k: rows)
    monkeypatch.setattr(store, "vehicle_assignment_count", lambda *a, **k: 2)
    monkeypatch.setattr(store, "time_budgets", lambda: {("A", "_05_10"): 90.0, ("B", "_05_10"): 120.0})
    html = client.get("/vehicles").text
    assert "2회차 중 1회차가" in " ".join(html.split()), "A는 90분 예산을 넘었는데 상수 120분으로 통과시켰다"
    assert "각 실행의 자체 목표 안에" in html


# ── 실행을 따라가는 길 — /maps·/data를 실행으로 좁히기 (1.26.284) ─────────────────

def _file_groups(names_by_title: dict) -> list:
    """`catalog.list_*()`와 같은 모양의 분류 목록 — 파일 이름만 다르다."""
    return [{"title": title, "entries": [
        {"name": n, "relpath": f"x/{n}", "mtime": "2026-09-22 15:07", "mtime_raw": i,
         "size_kb": 1, "stale": False} for i, n in enumerate(names)]}
        for title, names in names_by_title.items()]


def test_파일_이름의_실행은_가장_긴_라벨로_가른다():
    """파일 이름 규약은 `<접두>{duration} ({now}).ext`다 — 꼬리만으로 실행을 가를 수 있다 (1.26.284).

    ⚠️ 라벨에 괄호·공백이 든다(`check_run_label`은 `\\/:*?"<>|`만 막는다). 정규식으로 마지막
    괄호를 떼면 `A (B)`가 `B)`로 읽힌다. 알려진 라벨 가운데 ` (라벨).ext`로 끝나는 **가장 긴**
    것에 배정하고, 여는 괄호까지 붙여 맞추므로 `16 웹점검`이 `2026-09-21 16 웹점검`에 걸리지 않는다.
    """
    from webapp import catalog

    # 짧은 라벨을 **앞에** 둔다 — 처음 맞는 것을 고르면 `A (B)`의 파일이 `B)`로 간다
    labels = ["B)", "16 웹점검", "2026-09-21 16 웹점검", "2026-09-21 16 웹점검 휴일", "A (B)"]
    assert catalog.run_of("vrp_map_10_15 (2026-09-21 16 웹점검).html", labels) == "2026-09-21 16 웹점검"
    assert catalog.run_of("vrp_map_15_20 (2026-09-21 16 웹점검 휴일).html", labels) \
        == "2026-09-21 16 웹점검 휴일"
    assert catalog.run_of("top_05_10 (A (B)).csv", labels) == "A (B)", "괄호가 든 라벨을 잘랐다"
    assert catalog.run_of("top_05_10 (B)).csv", labels) == "B)"
    assert catalog.run_of("st_net_daily (26년 03월).csv", labels) is None
    assert catalog.run_of("vrp_map_10_15 (16 웹점검).csv", labels) == "16 웹점검"


def test_실행으로_좁힌_목록은_다른_실행으로_물러서지_않는다():
    """`/maps`는 분류마다 파일 수정 시각이 가장 늦은 한 장을 '가장 최근'으로 띄웠다 — 최신 계획에
    경로 지도가 0장이면 하루 전 **다른 계획**의 경로가 떴다(1.26.284 실측). 좁히면 그 실행의
    파일만 남고, 없으면 빈 분류다. 회차로 좁혀도 회차가 없는 파일(스냅샷)은 남고, 순수요는
    실행이 아니라 그 실행의 **기간**으로 붙는다."""
    from webapp import catalog

    run, other = "2026-09-22 휴일 전회차", "2026-09-21 16 웹점검 전회차"
    groups = _file_groups({
        "경로": [f"vrp_map_10_15 ({other}).html"],
        "재고": [f"대여소별_자전거대수 ({run}).csv", f"대여소별_자전거대수 ({other}).csv"],
        "순수요": ["st_net_daily (26년 03월).csv", "st_net_daily (25년 11월).csv"],
        "계획": [f"VRP_plan{d} ({run}).csv" for d in DURATIONS] + [f"VRP_plan_05_10 ({other}).csv"],
    })
    narrowed = {g["title"]: [e["name"] for e in g["entries"]]
                for g in catalog.for_run(groups, run, [run, other],
                                         duration=DURATIONS[0], period="26년 03월")}
    assert narrowed["경로"] == [], "그 실행에 없는 분류를 다른 실행으로 채웠다"
    assert narrowed["재고"] == [f"대여소별_자전거대수 ({run}).csv"], "회차 없는 스냅샷은 남아야 한다"
    assert narrowed["순수요"] == ["st_net_daily (26년 03월).csv"]
    assert narrowed["계획"] == [f"VRP_plan{DURATIONS[0]} ({run}).csv"]
    # 낡음 수는 좁힌 항목으로 다시 센다
    stale = [{"title": "지도", "stale_count": 2, "unknown_count": 0, "entries": [
        {"name": f"a_05_10 ({run}).html", "stale": True},
        {"name": f"a_05_10 ({other}).html", "stale": True}]}]
    assert catalog.for_run(stale, run, [run, other])[0]["stale_count"] == 1


@pytest.mark.parametrize("path, scanner", [("/maps", "list_maps"), ("/data", "list_csvs")])
def test_지도와_데이터는_실행으로_좁히고_푸는_길을_준다(client, monkeypatch, path, scanner):
    """`/maps`·`/data`가 인자를 받지 않았다 (1.26.284). 좁힌 상태를 먼저 말하고, 빈 분류는 필터를
    푸는 링크다(DESIGN.md '빈 상태' — `/run`이 아니다). 목록 스캔은 그대로 `catalog.list_*()`이고
    파일은 여전히 `safe_resolve()`를 거친 `/files`·`/view`·`/preview`로만 연다."""
    run, other = "2026-09-22 휴일 전회차", "2026-09-21 16 웹점검 전회차"
    ext = ".html" if path == "/maps" else ".csv"
    groups = _file_groups({"하나": [f"a_05_10 ({run}){ext}", f"a_05_10 ({other}){ext}"],
                           "둘": [f"b_05_10 ({other}){ext}"]})
    monkeypatch.setattr(app_module.catalog, scanner, lambda: groups)
    monkeypatch.setattr(app_module.store, "run_labels",
                        lambda: pd.DataFrame({"run_label": [run, other], "period": ["26년 03월"] * 2}))

    html = client.get(path, params={"run_label": run}).text
    assert f"a_05_10 ({run}){ext}" in html and other not in html.split("</section>", 1)[1], \
        "다른 실행의 파일이 섞였다"
    scope = html[html.index("data-file-scope"):]
    assert f'href="{path}"' in scope[:scope.index("</p>")], "좁힌 상태를 푸는 길이 없다"
    empty = html[html.index('<p class="empty">이 실행'):]
    assert f'href="{path}"' in empty[:empty.index("</p>")] and "/run#run" not in empty[:empty.index("</p>")]
    # 인자가 없으면 예전과 같은 목록이다
    assert len(re.findall(r'<tr data-page-item="\d+">', client.get(path).text)) == 3


def test_지도_미리보기는_어느_실행의_것인지_밝힌다(client, monkeypatch):
    """인자 없는 `/maps`의 미리보기 캡션이 '가장 최근'뿐이라, 최신 계획의 경로 지도가 없을 때 다른
    계획의 경로가 그 이름으로 떴다(1.26.284 실측). '가장 최근에 **그린**' 것임과 그 실행을 밝힌다."""
    run = "2026-09-21 16 웹점검 전회차"
    monkeypatch.setattr(app_module.catalog, "list_maps",
                        lambda: _file_groups({"경로": [f"vrp_map_10_15 ({run}).html"]}))
    monkeypatch.setattr(app_module.store, "run_labels",
                        lambda: pd.DataFrame({"run_label": [run], "period": ["26년 03월"]}))
    caption = client.get("/maps").text.split("<figcaption", 1)[1].split("</figcaption>", 1)[0]
    assert "가장 최근에 그린" in caption and f">{run}</a>" in caption, caption


def test_다시_그린_지도는_그_시각을_함께_보인다(client, monkeypatch, tmp_path):
    """`redraw_maps.py`는 수정 시각을 원래 실행 시각으로 되돌려(1.26.107) 화면만 봐서는 오늘 다시
    그렸는지 알 수 없었다(2026-12-03 점검, TMAP 158건으로 다시 그린 뒤에도 '11-10 00:08'). 그 폴더의
    기록(`.redrawn.json`)을 읽어 목록과 캡션에 '다시 그림'을 붙인다. 기록이 없으면 붙이지 않는다."""
    from webapp import catalog

    drawn = tmp_path / "vrp_map_05_10 (r).html"
    drawn.write_text("x", encoding="utf-8")
    catalog.record_redrawn(drawn, "2026-12-03 22:40")
    catalog.record_redrawn(tmp_path / "다른.html", "2026-12-03 22:41")
    assert catalog.redrawn_times(tmp_path) == {drawn.name: "2026-12-03 22:40", "다른.html": "2026-12-03 22:41"}
    (tmp_path / "깨짐").mkdir()
    (tmp_path / "깨짐" / catalog.REDRAWN_LOG).write_text("{깨진", encoding="utf-8")
    assert catalog.redrawn_times(tmp_path / "깨짐") == {}, "기록이 깨지면 화면이 죽지 말고 비워야 한다"

    run = "2026-11-10 12"
    groups = _file_groups({"경로": [f"vrp_map_05_10 ({run}).html", f"vrp_map_10_15 ({run}).html"]})
    groups[0]["entries"][0]["redrawn"] = "2026-12-03 22:40"
    monkeypatch.setattr(app_module.catalog, "list_maps", lambda: groups)
    monkeypatch.setattr(app_module.store, "run_labels",
                        lambda: pd.DataFrame({"run_label": [run], "period": ["26년 03월"]}))
    html = client.get("/maps").text
    assert html.count("다시 그림 2026-12-03 22:40") == 2, "목록과 캡션 둘 다에 있어야 한다"
    assert html.count("다시 그림") == 2, "기록이 없는 지도에도 붙었다"


def test_실행을_고른_지도_미리보기는_구별_표와_같은_회차다(client, monkeypatch):
    """실행을 고르고 회차를 안 고르면 구별 표는 첫 회차인데, 미리보기 지도는 분류마다 가장 늦게 그린
    것이라 한 화면에 회차 셋(출근 표 · 옛 야간 군집 · 낮 경로)이 섞였다(2026-12-02 브라우저 점검).
    미리보기는 구별 표의 회차를 따르고, 캡션과 목록에 파일 이름 대신 읽히는 회차 이름을 붙인다."""
    run = "2026-11-10 12"
    first, last = DURATIONS[0], DURATIONS[-1]
    # 마지막 회차를 **나중에** 그렸다. 수정 시각만 보면 그쪽이 미리보기로 뜬다.
    monkeypatch.setattr(app_module.catalog, "list_maps", lambda: _file_groups(
        {"군집": [f"clusterd_map{last} ({run}).html", f"clusterd_map{first} ({run}).html"],
         "경로": [f"vrp_map{last} ({run}).html"]}))
    monkeypatch.setattr(app_module.store, "run_labels",
                        lambda: pd.DataFrame({"run_label": [run], "period": ["26년 03월"]}))
    total = {"worked": 1, "stations": 2, "pick": 1, "drop": 1, "before": 2376.0, "after": 1840.0,
             "cut_pct": 22.6}
    monkeypatch.setattr(app_module.district_view, "run_durations", lambda label: [first, last])
    monkeypatch.setattr(app_module.district_view, "summary",
                        lambda label, d: {"rows": [dict(total, name="서구", worked_pct=78.4)],
                                          "total": total})
    monkeypatch.setattr(app_module.district_view, "map_svg", lambda rows: "<svg></svg>")

    html = client.get("/maps", params={"run_label": run}).text
    captions = re.findall(r"<figcaption[^>]*>(.*?)</figcaption>", html, re.S)
    assert f"clusterd_map{first} ({run}).html" in captions[0], "구별 표와 다른 회차의 군집 지도가 떴다"
    assert DURATION_LABELS[first] in captions[0]
    # 그 회차 지도가 없는 분류는 가장 최근 것으로 물러서되, 어느 회차인지 밝힌다.
    assert f"vrp_map{last} ({run}).html" in captions[1] and DURATION_LABELS[last] in captions[1]
    assert f"<b>{DURATION_LABELS[last]}</b> · clusterd_map{last}" in html, "목록에 회차 이름이 없다"
    # 큰 수는 다른 화면과 같이 천 단위로 끊는다.
    assert "2,376 → 1,840" in html


def test_데이터_목록도_파일_이름_앞에_회차_이름을_단다(client, monkeypatch):
    """`route_summary_20_05 (…).csv`만으로는 다른 화면의 '20~05시 (옛 야간)'과 맞대기 어렵다(2026-12-02 점검).
    회차가 없는 스냅샷에는 붙이지 않고, 큰 크기는 천 단위로 끊는다."""
    run = "2026-11-10 12"
    groups = _file_groups({"요약": [f"route_summary{DURATIONS[0]} ({run}).csv"],
                           "재고": [f"대여소별_자전거대수 ({run}).csv"]})
    groups[1]["entries"][0]["size_kb"] = 2959
    monkeypatch.setattr(app_module.catalog, "list_csvs", lambda: groups)
    monkeypatch.setattr(app_module.store, "run_labels",
                        lambda: pd.DataFrame({"run_label": [run], "period": ["26년 03월"]}))
    for params in ({}, {"run_label": run}):
        html = client.get("/data", params=params).text
        assert f"<b>{DURATION_LABELS[DURATIONS[0]]}</b> · route_summary{DURATIONS[0]}" in html
        assert f'data-label=""><b>' not in html.split(f"대여소별_자전거대수 ({run}).csv")[0][-40:]
        assert "2,959 KB" in html


def test_실행_화면_최신_산출물도_회차_이름을_달고_카드마다_분류를_보인다(client, monkeypatch):
    """`/run`의 최신 산출물은 `/maps` · `/data`와 달리 파일 이름만 보였고, 390px에서 카드로 눕히면
    둘째 카드부터 '분류' 옆이 비었다(2026-12-02 점검). 둘째 행의 분류 이름은 카드에서만 보이게 감싼다."""
    run = "2026-11-10 12"
    groups = _file_groups({"군집 지도": [f"clusterd_map{DURATIONS[0]} ({run}).html",
                                       f"clusterd_map{DURATIONS[1]} ({run}).html"]})
    monkeypatch.setattr(app_module.catalog, "latest_outputs", lambda: groups)
    monkeypatch.setattr(app_module, "_saved_runs", lambda: [{"run_label": run, "kind": "plan"}])
    html = client.get("/run").text
    assert f"<b>{DURATION_LABELS[DURATIONS[0]]}</b> · " in html, "최신 산출물에 회차 이름이 없다"
    assert f"<b>{DURATION_LABELS[DURATIONS[1]]}</b> · " in html
    assert '<span class="group-cont">군집 지도</span>' in html, "둘째 카드의 분류가 비었다"


def test_지도_파일은_좁은_틀용_범례_스타일을_끼워_보낸다(client, monkeypatch, tmp_path):
    """폰 폭 지도에서 범례가 지도의 1/3을 덮었다(사용자, 1.26.406). 그린 파일을 고치면 지문이 바뀌어 모든 지도가
    '낡음'이 되므로 `/files`가 내보낼 때 끼운다. 디스크의 파일은 그대로이고, CSV는 손대지 않는다."""
    original = ('<html><head><meta charset="utf-8"></head><body>'
                '<div data-mapviz="abc" style="position: fixed; bottom: 24px; left: 24px;">범례</div></body></html>')
    page = tmp_path / "m.html"
    page.write_text(original, encoding="utf-8")
    sheet = tmp_path / "t.csv"
    sheet.write_bytes(b"a,b\n1,2\n")
    monkeypatch.setattr(app_module.catalog, "safe_resolve",
                        lambda rel: {"m.html": page, "t.csv": sheet}.get(rel))

    body = client.get("/files/m.html").text
    head = body.split("</head>", 1)[0]
    assert app_module.NARROW_LEGEND_STYLE in head, "범례 스타일이 <head> 안에 없다"
    assert "@media (max-width: 560px)" in head and "[data-mapviz]" in head, "좁은 틀에서 범례를 겨누지 않는다"
    assert body.count("data-pbr-narrow-legend") == 1
    assert page.read_text(encoding="utf-8") == original, "디스크의 지도 파일이 바뀌었다"
    assert client.get("/files/t.csv").content == b"a,b\n1,2\n", "CSV까지 손댔다"


def test_지도_목록은_좁은_화면에서_접어_둔다(client, monkeypatch):
    """폰에서 분류마다 파일 카드 다섯 장이 이어져 다음 지도까지 화면 몇 번을 넘겨야 했다(사용자, 1.26.406).
    목록을 `.m-fold`로 감싼다(넓은 화면은 base.html 스크립트가 늘 편다). 파일이 없는 분류는 접지 않는다
    (안내 한 줄을 접으면 펼쳐야 빈 것을 안다). 미리보기 지도는 접힌 목록 밖에 있어야 한다."""
    monkeypatch.setattr(app_module.catalog, "list_maps",
                        lambda: _file_groups({"경로": ["a_05_10 (r).html", "b_05_10 (r).html"], "빈 분류": []}))
    html = client.get("/maps").text
    folds = re.findall(r'<details class="m-fold"><summary>(.*?)</summary>(.*?)</details>', html, re.S)
    assert len(folds) == 1, f"파일이 있는 분류 하나만 접혀야 한다: {len(folds)}"
    summary, inside = folds[0]
    assert summary == "경로 파일 2개 보기", summary
    assert "<table" in inside and "map-preview" not in inside, "목록만 접고 미리보기 지도는 밖에 둔다"
    css = client.get("/maps").text
    assert re.search(r"\[data-narrow\] \.map-preview \.map-frame \{[^}]*width: 90%", css), "모바일 지도 폭 90% 규칙이 없다"


def test_결과_묶음_내비가_고른_실행을_싣고_다닌다(client):
    """`/kpi?run_label=X`에서 '지도'·'작업지시서'를 누르면 필터가 풀렸다 — href가 고정이었다
    (1.26.284). 결과 묶음 안에서만 싣고(전역 내비·하단 탭은 맨 주소), 회차는 받는 화면
    (`/maps`·`/orders`)에만 싣는다."""
    from html import unescape
    from urllib.parse import quote

    run = "A (B) 전회차"
    html = unescape(client.get("/orders", params={"run_label": run, "duration": DURATIONS[1]}).text)
    nav = html.split('<nav class="group-nav"', 1)[1].split("</nav>", 1)[0]
    q = quote(run)
    assert f'href="/kpi?run_label={q}"' in nav and f'href="/vehicles?run_label={q}"' in nav
    assert f'href="/maps?run_label={q}&duration={DURATIONS[1]}"' in nav
    assert f'href="/orders?run_label={q}&duration={DURATIONS[1]}"' in nav
    tabbar = html.split('<nav class="tabbar"', 1)[1].split("</nav>", 1)[0]
    assert "run_label" not in tabbar, "결과 묶음 밖으로 나가는 길에 실행을 실었다"
    # 고르지 않았으면 맨 주소 그대로
    nav = client.get("/kpi").text.split('<nav class="group-nav"', 1)[1].split("</nav>", 1)[0]
    assert "run_label" not in nav


def test_지표_표의_회차는_이름이고_누르면_지시서다(client, monkeypatch):
    """`/kpi` 표의 회차가 `_05_10` 코드인 채 글자뿐이었다 (1.26.284 — 1.26.283이 칩·지시서를 이름으로
    바꾸고 이 표만 남겼다). 이름으로 적고 그 회차 지시서로 잇되, 정렬은 코드로 한다(`data-sort`).
    회차가 비면 링크를 만들지 않는다(1.26.263이 고친 부류). 예산을 넘긴 ⚠ 칸은 어느 차량이 넘었는지
    (차량 운용 배정 이력)로 가고, 링크여도 경고 색을 지킨다."""
    from webapp import store

    rows = _kpi_rows()
    rows.loc[1, "duration"] = None
    monkeypatch.setattr(store, "kpi", lambda *a, **k: rows)
    html = client.get("/kpi").text
    table = html[html.index('id="kpi-runs-table"'):html.index("</table>", html.index('id="kpi-runs-table"'))]
    name = project_config.DURATION_LABELS["_10_15"]
    assert ('data-label="회차" data-sort="_10_15"><a href="/orders?run_label=2026-08-27%2023'
            '&duration=_10_15" title="이 회차의 작업지시서">' + name + "</a>") in table
    assert 'data-label="회차" data-sort="">-</td>' in table, "회차가 비었는데 링크를 만들었다"
    assert ">_10_15<" not in table, "표에 회차 코드가 남았다"
    # 136분 > 예산 120분 — ⚠ 칸만 링크다
    assert 'href="/vehicles?run_label=2026-08-27%2023#assignments"' in table
    assert table.count("#assignments") == 1
    assert "td.over-budget a, .over a { color: inherit; text-decoration: underline; }" in html


def test_없는_실행을_고르면_필터를_푸는_길을_준다(client, monkeypatch):
    """지표가 없는 라벨을 고르면 히어로는 아무 말이 없고, 표의 빈 상태는 '계획을 끝까지 실행하면
    쌓입니다'(`/run`)였다 (1.26.284). 필터 때문에 빈 자리는 필터를 푸는 링크다(DESIGN.md)."""
    html = client.get("/kpi", params={"run_label": "없는 실행"}).text
    hero = html.split('<section class="hero">', 1)[1].split("</section>", 1)[0]
    # DB에 없는 라벨(오타)이면 까닭을 짐작하지 않고 그런 실행이 없다고 말한다 — `/maps`·`/data`와
    # 같은 판정이다(1.26.284 검토: 처음에는 '계획이 아닌 실행이거나 끝까지 가지 않은 실행'이라 했다)
    assert "기록된 실행이 아닙니다" in hero and 'href="/kpi"' in hero
    table_empty = html.split('<div class="card flush">', 1)[1].split("</div>", 1)[0]
    assert 'href="/kpi"' in table_empty and "/run#run" not in table_empty
    assert "기록된 실행이 아닙니다" in table_empty and "계획이 아닌 실행이거나" not in table_empty

    # 기록은 있는데 지표가 없는 실행이면 그때만 까닭(계획이 아니거나 끝까지 가지 않음)을 적는다
    monkeypatch.setattr(app_module.store, "run_labels", lambda: pd.DataFrame(
        {"run_label": ["지표 없는 수집"], "kind": ["probe"], "created_at": ["2026-09-02 08:00:00"]}))
    html = client.get("/kpi", params={"run_label": "지표 없는 수집"}).text
    hero = html.split('<section class="hero">', 1)[1].split("</section>", 1)[0]
    assert "지표 기록이 없습니다" in hero and "기록된 실행이 아닙니다" not in hero
    table_empty = html.split('<div class="card flush">', 1)[1].split("</div>", 1)[0]
    assert "지표 기록이 없습니다" in table_empty
    # 히어로 문장 속 푸는 링크는 색만으로 가르지 않는다 — axe link-in-text-block이 /kpi·/maps·/data
    # 네 화면 × 라이트·다크 × 1400·375에서 20건을 냈다(1.26.284 브라우저 확인)
    rule = html[html.index(".muted a, .hint a, .empty a"):]
    assert ".hero .lead a:not(.btn)" in rule[:rule.index("{")], "히어로 문장 속 링크에 밑줄이 없다"

# ── 1.26.284 검토에서 고친 것 — /kpi 회차 이름 · /data 기간 파일 ─────────────────


def test_지표_화면의_수요_예측과_보정_문장도_회차_이름이다(client, monkeypatch):
    """`/kpi`의 회차 이름을 한 벌로 맞추면서(1.26.284) 수요 예측 표·그래프 제목·결품 보정 문장을 막는
    시험이 없었다 — 검토가 두 자리를 코드로 되돌려도 340개가 전부 통과했다. 되돌리면 한 화면에서
    `_05_10`과 '05~10시 (출근)'이 다시 섞인다. 값은 `store.backtest`·`stockout_calibration`만 바꿔
    `kpi_view.forecast_accuracy`는 실제로 돈다(계산이 낼 수 있는 값 — 오차 < 기준선, 비율 0~1)."""
    from webapp import store

    names = project_config.DURATION_LABELS
    backtest = pd.DataFrame([
        {"duration": d, "test_period": period, "mae": 3.1 + i, "mae_zero": 4.0 + i,
         "mae_global": 3.8 + i, "coverage": 0.93, "bias": 0.2, "z_for_95": 2.1}
        for i, d in enumerate(DURATIONS[:2]) for period in ("26년 02월", "26년 03월")])
    monkeypatch.setattr(store, "backtest", lambda *a, **k: backtest)
    monkeypatch.setattr(store, "stockout_calibration", lambda *a, **k: [
        {"duration": DURATIONS[0], "ratio": 1.31, "days": 7, "measured_at": "2026-09-20",
         "note": "관측 재고"}])
    monkeypatch.setattr(store, "kpi", lambda *a, **k: _kpi_rows())
    html = client.get("/kpi").text

    forecast = html[html.index("<h2>수요 예측은 얼마나 맞나</h2>"):]
    for d in DURATIONS[:2]:
        assert f'data-sort="{d}"><b>{names[d]}</b></td>' in forecast, f"수요 예측 표의 {d}가 이름이 아니다"
        assert f"<h3>{names[d]} 예측 오차</h3>" in forecast, f"수요 예측 그래프 제목의 {d}가 이름이 아니다"
        assert f"<b>{d}</b>" not in forecast and f"{d} 예측 오차" not in forecast
    # 결품 보정은 1.26.308부터 회차별 배율을 늘어놓지 않고 범위 한 줄이다 — 코드가 새지 않는지만 본다
    sentence = html[html.index("<b>결품 시간</b>은 시뮬레이션 값입니다."):]
    sentence = " ".join(sentence[:sentence.index("</div>")].split())
    assert "실제 관측은 이 값의 1.3배였습니다." in sentence, sentence
    assert DURATIONS[0] not in sentence


def test_실행으로_좁힌_데이터는_나중에_다시_쓰인_기간_파일을_밝힌다(client, monkeypatch):
    """순수요는 실행이 아니라 **기간**의 이름이라 같은 달로 나중에 돈 실행이 덮어쓴다 (1.26.284 검토 —
    실측: 09-21 16:25 실행의 순수요로 09-23 11:00에 다시 쓰인 파일이 아무 표시 없이 붙었다). 그 실행
    **자기 파일 가운데 가장 늦은 것**보다 늦으면 밝히고, 견줄 자기 파일이 없으면 모른다(`None`)."""
    from webapp import catalog

    run, other = "2026-09-21 16 웹점검 전회차", "2026-09-22 휴일 전회차"
    groups = [
        {"title": "계획", "entries": [
            {"name": f"VRP_plan{DURATIONS[0]} ({run}).csv", "mtime_raw": 100.0},
            {"name": f"VRP_plan{DURATIONS[1]} ({run}).csv", "mtime_raw": 130.0}]},
        {"title": "순수요", "entries": [
            {"name": "st_net_daily (26년 03월).csv", "mtime_raw": 200.0},
            {"name": "st_net_daily (25년 11월).csv", "mtime_raw": 50.0}]},
    ]
    narrowed = catalog.for_run(groups, run, [run, other], duration=DURATIONS[0], period="26년 03월")
    net = narrowed[1]["entries"]
    assert [e["name"] for e in net] == ["st_net_daily (26년 03월).csv"]
    assert net[0]["rewritten_after_run"] is True, "그 실행의 마지막 파일(130)보다 늦게(200) 쓰였다"
    # 회차로 좁혀도 '자기 파일 가운데 가장 늦은 것'은 그 실행 전체에서 센다(130, 100이 아니다)
    groups[1]["entries"][0]["mtime_raw"] = 120.0
    assert catalog.for_run(groups, run, [run], duration=DURATIONS[0],
                           period="26년 03월")[1]["entries"][0]["rewritten_after_run"] is False
    # 자기 파일이 하나도 없으면 견줄 것이 없다 — 모른다
    assert catalog.for_run(groups, other, [run, other], period="26년 03월")[1]["entries"][0][
        "rewritten_after_run"] is None
    assert "rewritten_after_run" not in groups[1]["entries"][0], "스캔 결과를 제자리에서 고쳤다"

    # 화면: 늦게 쓰인 기간 파일에만 표시가 붙는다
    shown = _file_groups({"계획": [f"VRP_plan{DURATIONS[0]} ({run}).csv"],
                          "순수요": ["st_net_daily (26년 03월).csv"]})
    shown[0]["entries"][0]["mtime_raw"] = 10.0
    shown[1]["entries"][0]["mtime_raw"] = 20.0
    monkeypatch.setattr(app_module.catalog, "list_csvs", lambda: shown)
    monkeypatch.setattr(app_module.store, "run_labels",
                        lambda: pd.DataFrame({"run_label": [run], "period": ["26년 03월"]}))
    html = client.get("/data", params={"run_label": run}).text
    assert html.count("data-rewritten") == 1 and "이 실행 뒤에 다시 쓰임" in html
    shown[1]["entries"][0]["mtime_raw"] = 5.0
    assert "data-rewritten" not in client.get("/data", params={"run_label": run}).text



# ───────── 예상 소요: EDA · 보수적인 끝 · 시작할 때 굳히기 (1.26.294) ─────────

def _작업(tmp_path, job_id, 단계, *, 시간대=("_05_10",), eda=False, status="success"):
    """단계별 소요 표가 붙은 가짜 작업. EDA를 안 켜면 `--skip-eda`를 붙인다(폼 기본값)."""
    args = ["--duration", ",".join(시간대)] + ([] if eda else ["--skip-eda"])
    (tmp_path / f"run_{job_id}.log").write_text(_가짜_로그(단계), encoding="utf-8")
    return jobs.Job(id=job_id, status=status, args=args,
                    started_at="2026-09-26 11:24:32", finished_at="2026-09-26 11:33:14")


def test_EDA는_전처리에_섞이지_않고_따로_센다(monkeypatch, tmp_path):
    """🔴 09-26 실행은 EDA를 켠 채 시간대 넷을 돌았고 **8.7분**이 걸렸다. 진행 화면은
    "(예상 6.3분)"이었다 — 1.26.214까지 EDA를 켠 기록이 없어 그 몫이 계수에 없었고,
    그 사정은 **폼에만** 적혀 있었다. EDA 두 단계가 5분 28초(전체의 64%)였다.

    그 실행이 기록에 들어오자 이번에는 반대로 **전처리가 10초 → 339초**로 부풀었다
    (EDA가 '나머지 고정 부분'으로 새었다). 따로 떼어 따로 세야 둘 다 맞는다.
    """
    monkeypatch.setattr(jobs, "LOG_DIR", tmp_path)
    jobs.reset_estimate_cache()
    기본 = {"step0_collect/tashu_api.py": 19.0, "step0_collect/raw_to_net.py": 10.6,
          "step1_cluster/top_st_clustering.py": 80.0}
    켠것 = dict(기본, **{"step0_eda/concat_1year_file.py": 174.0,
                        "step0_eda/EDA.py": 154.0})
    이력 = [_작업(tmp_path, "3", 켠것, eda=True),
          _작업(tmp_path, "2", 기본), _작업(tmp_path, "1", 기본)]
    monkeypatch.setattr(jobs, "list_jobs", lambda: 이력)

    model = jobs.estimate_model()
    assert model["수집"] == 19.0, "수집 단계를 못 읽었다(경로 표기)"
    assert model["전처리"] == 10.6, "EDA나 걷어 낸 단계가 전처리로 새었다"
    # 병합 · 이상치 제거 단계(174초)는 2026-10-08에 EDA 경로에서 뺐다 — 옛 로그에 남은 그 시간은
    # EDA 예상에도 전처리에도 들어가지 않는다. 이제 돌지 않는 단계다.
    assert model["EDA"] == 154.0, "켠 실행이 있는데 EDA 계수가 없거나, 걷어 낸 단계를 셌다"

    생략 = jobs.estimate_seconds(model, 4)                      # 폼 기본값: EDA 생략
    켬 = jobs.estimate_seconds(model, 4, skip_eda=False)
    assert 켬 - 생략 == 154.0, "EDA를 켜도 예상이 그대로다"
    assert not jobs.eda_unknown(model, skip_eda=False)


def test_EDA_기록이_없으면_지어내지_않고_빠졌다고_말한다(monkeypatch, tmp_path):
    """EDA를 켠 실행이 하나도 없으면 그 몫을 **숫자로 지어내지 않는다.** 대신 진행
    화면까지 그렇다고 말해야 한다 — 폼에만 적고 진행 화면은 숫자만 보여 주던 것이
    09-26의 "예상 6.3분인데 8.7분"이었다."""
    monkeypatch.setattr(jobs, "LOG_DIR", tmp_path)
    jobs.reset_estimate_cache()
    기본 = {"step0_collect/raw_to_net.py": 10.0, "step1_cluster/top_st_clustering.py": 80.0}
    monkeypatch.setattr(jobs, "list_jobs", lambda: [_작업(tmp_path, "1", 기본)])

    model = jobs.estimate_model()
    assert model["EDA"] is None
    assert jobs.eda_unknown(model, skip_eda=False)
    assert jobs.estimate_seconds(model, 1, skip_eda=False) == 90.0, "모르는 몫을 지어냈다"

    새작업 = jobs.Job(id="9", args=["--duration", "_05_10"])         # EDA 켬
    새작업.estimate = jobs.job_estimate(새작업, model)
    assert app_module._estimate_note(새작업), "진행 화면이 EDA가 빠졌다고 말하지 않는다"

    생략작업 = jobs.Job(id="8", args=["--duration", "_05_10", "--skip-eda"])
    생략작업.estimate = jobs.job_estimate(생략작업, model)
    assert app_module._estimate_note(생략작업) is None, "생략했는데 EDA 이야기를 한다"


def test_보수적인_끝은_창_안의_최댓값이다(monkeypatch, tmp_path):
    """🔴 같은 설정도 42초~119초로 흔들린다 — 중앙값 하나만 적으면 **절반은 넘긴다**
    (사용자 요청 "보수적으로", 1.26.294). 부풀림 배수를 사람이 고르지 않는다 —
    배수는 코드가 빨라져도 그대로 남지만, 최댓값은 기록과 함께 바뀐다."""
    monkeypatch.setattr(jobs, "LOG_DIR", tmp_path)
    jobs.reset_estimate_cache()
    이력 = [_작업(tmp_path, str(i), {"step0_collect/raw_to_net.py": 10.0,
                                   "step1_cluster/top_st_clustering.py": 초})
          for i, 초 in enumerate((20.0, 60.0, 40.0))]
    monkeypatch.setattr(jobs, "list_jobs", lambda: 이력)

    model = jobs.estimate_model()
    assert model["시간대당"] == 40.0 and model["높음"]["시간대당"] == 60.0
    assert jobs.estimate_seconds(model, 2, high=True) == 10.0 + 60.0 * 2
    assert jobs.estimate_seconds(model, 2, high=True) >= jobs.estimate_seconds(model, 2)

    # 화면 글은 "보통~길면" 범위다. 같으면 하나만. 단위까지 글에 든다 — 소수 분을 쓰지 않는다(2026-10-06).
    assert app_module._span_text(120.0, 180.0) == "2분~3분"
    assert app_module._span_text(120.0, 121.0) == "2분"
    assert app_module._span_text(336.0, 380.0) == "5분 40초~6분 20초"
    assert app_module._span_text(None, 180.0) is None

    # 옛 꼴의 계수('높음' 없음)도 받는다 — 보통 값으로 물러선다.
    옛것 = {"수집": 0.0, "전처리": 10.0, "시간대당": 40.0, "표본": 3}
    assert jobs.estimate_seconds(옛것, 1, high=True) == 50.0


def test_끝난_작업의_예상은_시작할_때_굳힌_값이다(monkeypatch, tmp_path):
    """🔴 09-26 실행은 도는 동안 "(예상 6.3분)"이었다가 **끝나자 "(예상 5.5분)"**이
    됐다. 화면이 그때그때 지금 계수로 다시 셈했는데, 끝난 그 작업이 계수의 표본에
    들어가 계수를 끌어내렸다. 예상은 시작할 때 한 약속이라 나중에 바뀌면 맞았는지
    볼 수 없다."""
    약속 = {"수집": 18.4, "전처리": 11.4, "시간대당": 86.5, "EDA": None, "표본": 3,
          "높음": {"수집": 19.0, "전처리": 13.4, "시간대당": 115.9, "EDA": None}}
    작업 = jobs.Job(id="20260926-112432-604",
                  args=["--duration", "_05_10,_10_15,_15_20,_20_05", "--skip-eda"])
    작업.estimate = jobs.job_estimate(작업, 약속)
    처음 = app_module._running_estimate_minutes(작업)
    assert 처음 == "6분 20초~8분 20초"   # 375.8초 ~ 496.0초 — 예전 글은 "6.3~8.3"(분)

    # 작업이 끝나 계수가 바뀌어도 그 작업의 예상은 그대로다.
    monkeypatch.setattr(jobs, "estimate_model", lambda limit=3: {
        "수집": 19.0, "전처리": 10.6, "시간대당": 39.3, "EDA": None, "표본": 3})
    assert app_module._running_estimate_minutes(작업) == 처음, "끝난 작업의 예상이 바뀌었다"

    # 굳힌 값이 없는 옛 기록은 **지금 계수로 다시 셈하지 않는다** — 같은 거짓말이 된다.
    assert app_module._running_estimate_minutes(jobs.Job(id="옛것", args=[])) is None


def test_진행_화면은_범위_예상을_숫자로_바꾸지_않는다(client):
    """예상이 "5.5~6.3" 같은 글이 되면서, 3초마다 고쳐 그리는 스크립트가 `Number()`로
    바꾸면 **NaN**을 찍는다. 서버가 다듬은 글을 그대로 써야 한다."""
    body = (Path(__file__).resolve().parents[1] / "webapp" / "templates"
            / "run_detail.html").read_text(encoding="utf-8")
    assert "m(d.estimate_minutes)" not in body, "범위 예상을 숫자로 바꾼다 — NaN이 된다"
    assert "d.estimate_note" in body, "갱신된 화면이 EDA가 빠졌다는 말을 잃는다"


# ---------------- 열람 전용 (PBR_READONLY, 클라우드 데모) ----------------

def test_열람_전용이면_쓰기와_타슈_호출이_막힌다(client, monkeypatch):
    monkeypatch.setenv("PBR_READONLY", "1")
    _reject_start(monkeypatch)                                  # 실행이 새어 나가면 여기서 실패한다
    assert client.post("/runs", data={}).status_code == 403
    assert client.post("/runs/x/cancel").status_code == 403
    assert client.post("/runs/x/kind", data={"kind": "plan"}).status_code == 403
    assert client.get("/orders/live").status_code == 403
    assert client.get("/m/live").status_code == 403
    # 사람이 보는 화면은 JSON이 아니라 안내 화면이다
    res = client.post("/runs", data={}, headers={"accept": "text/html"})
    assert res.status_code == 403 and "열람 전용" in res.text


def test_열람_전용이어도_PBR_LIVE면_실시간_대조가_열리고_타슈는_캐시로_부른다(client, monkeypatch):
    """심사위원이 계획과 지금 재고를 대조해 본다. 열어도 쓰기는 막혀 있고, 방문자 수와 상관없이
    타슈 호출은 60초에 한 번이다(`/orders/live`도 열람 전용에서는 `/m/live`와 같은 캐시를 쓴다)."""
    calls = []
    live = pd.DataFrame({"station_id": ["x"], "station_name": ["가"], "parking_info": [10],
                         "lat": [36.3], "lon": [127.4], "stock": [3]})
    monkeypatch.setattr(app_module.tashu, "fetch_stations",
                        lambda timeout=30: calls.append(timeout) or live)
    monkeypatch.setitem(app_module._field_live, "frame", None)
    monkeypatch.setenv("PBR_READONLY", "1")
    monkeypatch.setenv("PBR_LIVE", "1")
    _reject_start(monkeypatch)
    assert client.post("/runs", data={}).status_code == 403          # 쓰기는 그대로 막힌다
    for _ in range(3):
        assert client.get("/orders/live").status_code != 403
    assert len(calls) == 1                                           # 세 번 눌러도 타슈는 한 번

    monkeypatch.delenv("PBR_LIVE")
    assert client.get("/orders/live").status_code == 403             # 옵션이 없으면 예전대로


def test_열람_전용이어도_읽기와_기기_쿠키는_된다(client, monkeypatch):
    monkeypatch.setenv("PBR_READONLY", "1")
    assert client.get("/").status_code == 200
    res = client.post("/m/vehicle", data={"vehicle": "V07"}, follow_redirects=False)
    assert res.status_code == 303


def test_열람_전용이_아니면_막지_않는다(client, monkeypatch):
    monkeypatch.delenv("PBR_READONLY", raising=False)
    res = client.post("/runs/x/kind", data={"kind": "plan"})
    assert res.status_code != 403 or "열람 전용" not in res.text


def test_열람_전용이면_수집_현황이_사본이라_밝힌다(client, monkeypatch):
    """클라우드에는 작업 스케줄러가 없어 창이 기본값(09~17시 · 49틱)으로 떨어졌고, 사본이 멈춰 있어
    멈춤 경보가 떴다 — 데모를 보는 사람에게 *"수집이 멈췄다"* 로 읽힌다(CLOUD_DEPLOY.md 점검 ②).
    열람 전용이면 수집 PC에 등록된 창으로 세고, 경보 대신 사본 시각을 밝힌다."""
    from datetime import datetime, time as clock
    from webapp import collect_view

    class 도구:
        DEFAULT_WINDOW = "09:00-17:00"; DEFAULT_INTERVAL = 10; TASK_NAME = "PBR재고수집"
        WINDOW_HISTORY = ((datetime(2026, 9, 14, 17, 27), clock(0, 0), clock(23, 50), 10),)
        @staticmethod
        def registered_args():
            raise RuntimeError("작업 스케줄러가 없다")          # 리눅스 서버처럼
        @staticmethod
        def parse_window(window):
            start, end = window.split("-")
            return (clock(*map(int, start.split(":"))), clock(*map(int, end.split(":"))))
        @staticmethod
        def expected_ticks(start, end, interval):
            return 144 if start == clock(0, 0) else 49
        @staticmethod
        def coverage(start, end, interval):
            return pd.DataFrame([
                {"날짜": "2026-11-01", "요일": "휴일", "틱": 144, "기대": 144, "결측": 0, "실패": 0,
                 "구간": 1, "덮은 시간": "00:00~23:50", "상태": "온전"},
                {"날짜": "2026-11-02", "요일": "평일", "틱": 137, "기대": 144, "결측": 7, "실패": 0,
                 "구간": 1, "덮은 시간": "00:00~22:40", "상태": "결측"},
            ])

    monkeypatch.setattr(collect_view, "_tool", lambda: 도구)
    monkeypatch.setattr(collect_view.store, "stock_station_count", lambda: 1379)

    monkeypatch.setenv("PBR_READONLY", "1")
    body = client.get("/collect").text
    assert "열람 전용 사본입니다(2026-11-02 22:40 기준)" in body
    assert "00:00-23:50" in body, "수집 PC의 창이 아니라 기본값으로 셌다"
    assert "새 관측이 없습니다" not in body, "사본인데 멈춤 경보를 띄운다"
    assert "등록된 수집 작업을 찾지 못했습니다" not in body
    assert "사본 끝" in body, "사본을 뜬 시각 뒤의 빈 슬롯이 결측으로 읽힌다"

    monkeypatch.delenv("PBR_READONLY", raising=False)        # 로컬은 예전 그대로
    body = client.get("/collect").text
    assert "열람 전용 사본" not in body
    assert "등록된 수집 작업을 찾지 못했습니다" in body


def test_열람_전용이면_날씨_캐시를_건너뛰지_못한다(client, monkeypatch):
    """`refresh=1`이나 날짜를 번갈아 주면 캐시를 건너뛰어 기상청을 부른다 — 열람 전용 서버에서는
    방문자가 키의 한도를 쓰게 된다(CLOUD_DEPLOY.md 점검 ⑤). 열람 전용이면 둘 다 무시한다."""
    from datetime import date
    from webapp import weather_view

    calls = []
    empty = {"available": False, "raining": False}
    monkeypatch.setattr(weather_view, "current",
                        lambda force=False: calls.append(("지금", force)) or empty)
    monkeypatch.setattr(weather_view, "forecast",
                        lambda target=None, force=False: calls.append(("예보", target, force)) or empty)

    monkeypatch.setenv("PBR_READONLY", "1")
    client.get("/api/weather?refresh=1")
    client.get("/api/forecast?refresh=1&target_date=2026-12-25")
    assert calls == [("지금", False), ("예보", None, False)]

    calls.clear()
    monkeypatch.delenv("PBR_READONLY", raising=False)        # 로컬은 예전 그대로
    client.get("/api/weather?refresh=1")
    client.get("/api/forecast?refresh=1&target_date=2026-12-25")
    assert calls == [("지금", True), ("예보", date(2026, 12, 25), True)]


def test_타슈를_부르는_GET은_모두_열람_전용에서_막힌다():
    """막는 목록(`READONLY_BLOCKED_GETS`)은 손으로 적는다. 타슈를 부르는 GET 주소가 새로 생기면
    빠뜨리기 쉽고, 빠뜨리면 **조용히 열린다**(CLOUD_DEPLOY.md 점검 ⑤). 구문 트리에서 `tashu.`를 —
    `/m/live`처럼 도우미 함수를 거쳐서라도 — 부르는 라우트를 찾아 목록에 있는지 본다."""
    import ast

    src = (Path(__file__).resolve().parents[1] / "webapp" / "app.py").read_text(encoding="utf-8")
    funcs = {n.name: n for n in ast.parse(src).body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def calls_of(fn):
        tashu, callees = False, set()
        for node in ast.walk(fn):
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "tashu":
                    tashu = True
                elif isinstance(f, ast.Name) and f.id in funcs:
                    callees.add(f.id)
        return tashu, callees

    info = {name: calls_of(fn) for name, fn in funcs.items()}
    reach = {name for name, (tashu, _) in info.items() if tashu}
    grew = True
    while grew:                                               # 도우미를 거친 호출까지 따라간다
        grew = False
        for name, (_, callees) in info.items():
            if name not in reach and callees & reach:
                reach.add(name)
                grew = True

    routes = {}
    for name, fn in funcs.items():
        for dec in fn.decorator_list:
            if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                    and isinstance(dec.func.value, ast.Name) and dec.func.value.id == "app"
                    and dec.func.attr == "get" and dec.args and isinstance(dec.args[0], ast.Constant)):
                routes[dec.args[0].value] = name
    calling = {path for path, name in routes.items() if name in reach}
    assert {"/orders/live", "/m/live"} <= calling, f"검사가 낡았다 — 아는 두 곳도 못 찾는다: {calling}"
    missing = calling - app_module.READONLY_BLOCKED_GETS
    assert not missing, f"열람 전용에서 열려 있는 타슈 호출 주소: {sorted(missing)}"


def test_클라우드_이미지는_한국_시각이고_로그가_끝없이_쌓이지_않는다():
    """이미지 기본 시각이 UTC라 /run의 지금 회차 · /upcoming의 재고 경과 시간 · 예보의 '내일'이
    9시간 어긋났다(CLOUD_DEPLOY.md 점검 ①). `TZ`만 두면 시간대 자료가 없을 때 소리 없이 UTC로 남는다.
    docker 로그는 기본이 무제한이라 오래 켜 두면 봇 요청 로그가 디스크를 채운다(점검 ⑤)."""
    root = Path(__file__).resolve().parents[1]
    docker = (root / "Dockerfile").read_text(encoding="utf-8")
    assert "TZ=Asia/Seoul" in docker
    assert "tzdata" in docker, "시간대 자료가 없으면 TZ가 듣지 않는다"
    setup = (root / "deploy" / "vm_setup.sh").read_text(encoding="utf-8")
    assert "max-size=" in setup and "max-file=" in setup
    runs = [line for line in setup.splitlines()
            if "docker run" in line and not line.lstrip().startswith("#")]
    assert runs, "vm_setup.sh에서 docker run을 못 찾았다 — 검사가 낡았다"
    assert all("LOG_OPTS" in line for line in runs), f"로그 제한이 빠진 컨테이너: {runs}"


# ── 실행 상세(실패): 원인 줄을 경고 안에 보인다 ─────────────────────────

_LOG_접속_실패 = (
    "[1/3] pipeline/step0_collect/tashu_api.py\n"
    "[2/3] pipeline/step1_cluster/top_st_clustering.py\n"
    "[3/3] pipeline/step2_optimize/ilp.py\n"
    "\n[1/3] 실행: python pipeline/step0_collect/tashu_api.py --now X\n"
    "타슈 API에 연결하지 못했습니다(이쪽 망일 수도 있습니다): ConnectTimeout\n"
    "실패: pipeline/step0_collect/tashu_api.py (exit code=1)\n"
    "파이프라인을 중단합니다.\n")


def test_실패_원인_줄은_마지막_실행과_실패_표식_사이다():
    """원인(`ConnectTimeout`)은 로그 맨 아래에 묻혀 있고 상단 경고는 '로그 마지막 부분에서
    확인하세요'라고만 했다. 마지막 `실행:` 줄과 `실패:` 줄 사이가 그 단계의 출력이다."""
    assert app_module.failure_cause_lines(_LOG_접속_실패) == [
        "타슈 API에 연결하지 못했습니다(이쪽 망일 수도 있습니다): ConnectTimeout"]


def test_실패_원인_줄은_역추적의_예외_줄만_남기고_최대_세_줄이다():
    log = ("[1/1] 실행: python step.py\n"
           "Traceback (most recent call last):\n"
           '  File "step.py", line 3, in <module>\n'
           "    main()\n"
           "KeyError: 'stock'\n"
           "\n"
           "During handling of the above exception, another exception occurred:\n"
           "\n"
           "Traceback (most recent call last):\n"
           '  File "step.py", line 9, in <module>\n'
           "ValueError: 열 이름이 없습니다\n"
           "실패: step.py (exit code=1)\n")
    assert app_module.failure_cause_lines(log) == ["KeyError: 'stock'", "ValueError: 열 이름이 없습니다"]

    many = "[1/1] 실행: x\n" + "".join(f"오류 {i}\n" for i in range(8)) + "실패: x (exit code=1)\n"
    assert app_module.failure_cause_lines(many) == ["오류 5", "오류 6", "오류 7"]
    assert app_module.failure_cause_lines(many, limit=1) == ["오류 7"]


def test_실패_원인_줄은_표식이_없으면_로그_끝을_쓰고_빈_로그는_비운다():
    assert app_module.failure_cause_lines("") == []
    assert app_module.failure_cause_lines("실행 인자가 잘못되었습니다\n") == ["실행 인자가 잘못되었습니다"]
    long_line = "가" * 500
    cut = app_module.failure_cause_lines(f"[1/1] 실행: x\n{long_line}\n실패: x (exit code=1)\n")
    assert len(cut) == 1 and len(cut[0]) == app_module.FAILURE_LINE_CHARS and cut[0].endswith("…")


def _끝난_작업(monkeypatch, status, log):
    class 작업:
        id = "테스트실행"; is_running = False
        started_at = "2026-09-10 21:00:00"; finished_at = "2026-09-10 21:05:00"
        args: list[str] = []; kind = "plan"; run_label = "테스트실행"
        returncode = 1 if status == "failed" else 0; error = None
    작업.status = status
    monkeypatch.setattr(jobs, "get_job", lambda jid: 작업())
    monkeypatch.setattr(jobs, "read_log", lambda job: log)
    monkeypatch.setattr(jobs, "read_log_tail", lambda job, *a, **k: log)


def test_실패한_실행_상세는_경고_안에_원인_줄을_보인다(client, monkeypatch):
    """원인이 로그 맨 아래에 묻혀 있었다. 경고 상자에 그 줄을 직접 넣는다."""
    _끝난_작업(monkeypatch, "failed", _LOG_접속_실패)
    html = client.get("/runs/테스트실행").text
    alert = re.search(r'<div class="alert bad">(.*?)</div>', html, re.S).group(1)
    assert "ConnectTimeout" in alert, "원인 줄이 경고 안에 없다"
    assert 'class="cause-lines"' in alert and "로그 마지막의 오류 줄입니다" in alert
    assert "<code>타슈 API에 연결하지 못했습니다" in alert

    # 뽑을 줄이 없으면 예전 안내 그대로
    _끝난_작업(monkeypatch, "failed", "")
    alert = re.search(r'<div class="alert bad">(.*?)</div>', client.get("/runs/테스트실행").text, re.S).group(1)
    assert "cause-lines" not in alert and "로그의 마지막 부분에서 원인을 확인하세요" in alert

    # 실패가 아닌 작업에는 원인 줄 상자가 없다
    _끝난_작업(monkeypatch, "success", _LOG_접속_실패)
    assert 'class="cause-lines"' not in client.get("/runs/테스트실행").text


# ── 재고 수집 화면: 날짜별 표는 최신 날짜부터 ───────────────────────────

def test_수집_화면의_날짜별_표는_최신_날짜가_앞이다(monkeypatch):
    """수집기 표는 오래된 날부터라 오늘이 10행 쪽의 **마지막 쪽**에 있었다.

    표의 순서만 뒤집는다. 기간(`span`)·마지막 관측일(`last_seen`)은 수집기 순서로 셌고 그대로여야 한다.
    """
    from datetime import time as clock
    from webapp import collect_view

    class 도구:
        DEFAULT_WINDOW = "00:00-23:50"; DEFAULT_INTERVAL = 10; TASK_NAME = "PBR재고수집"
        @staticmethod
        def registered_args():
            return {"window": "00:00-23:50", "interval": 10, "include_holidays": True}
        @staticmethod
        def parse_window(window):
            return clock(0, 0), clock(23, 50)
        @staticmethod
        def expected_ticks(start, end, interval):
            return 144
        @staticmethod
        def coverage(start, end, interval):
            days = ["2026-11-01", "2026-11-02", "2026-11-03"]
            return pd.DataFrame([
                {"날짜": d, "요일": "평일", "틱": 144, "기대": 144, "결측": 0, "실패": 0,
                 "구간": 1, "덮은 시간": "00:00~23:50", "상태": "온전"} for d in days])

    monkeypatch.setattr(collect_view, "_tool", lambda: 도구)
    monkeypatch.setattr(collect_view.store, "stock_station_count", lambda: 1361)
    ctx = collect_view.context()
    assert [r["날짜"] for r in ctx["rows"]] == ["2026-11-03", "2026-11-02", "2026-11-01"], \
        "최신 날짜가 앞이 아니다"
    assert ctx["span"] == "2026-11-01 ~ 2026-11-03" and ctx["last_seen"] == "2026-11-03"
    assert ctx["intact"] == ["2026-11-01", "2026-11-02", "2026-11-03"], "온전한 날 목록은 수집기 순서 그대로다"


# ── /run 실행 이력: '인자' 칸은 요약, 명령줄 원문은 접는다 ─────────────────

_ARGS_전체 = ["--run-kind", "plan", "--now", "2026-11-10 13", "--period", "26년 03월",
            "--duration", "_10_15", "--day-type", "weekday", "--fleet-size", "21",
            "--vehicles-per-round", "21", "--skip-eda"]


def test_인자_요약은_회차_요일_대수_기간_순이고_이름은_설정에서_읽는다():
    """'--run-kind plan --now … --skip-eda' 원문을 해독하지 않고 어떤 조건인지 읽게 한다.

    회차 이름은 `DURATION_LABELS`, 요일은 `DAY_TYPE_LABELS` 한 벌이다(화면에 박지 않는다).
    """
    summary = app_module.job_args_summary(jobs.Job(id="x", args=list(_ARGS_전체)))
    assert summary == f"{project_config.DURATION_LABELS['_10_15']} · 평일 · 21대 · 26년 03월", summary


def test_인자_요약은_인자에_있는_값만_쓴다():
    make = lambda *args: jobs.Job(id="x", args=list(args))      # noqa: E731
    assert app_module.job_args_summary(make()) == "", "인자가 없으면 짐작해 채우지 않는다"
    assert app_module.job_args_summary(make("--skip-api", "--run-kind", "plan")) == ""
    # 보유 대수와 회차당 대수가 다르거나 하나뿐이면 이름을 붙인다
    assert app_module.job_args_summary(make("--fleet-size", "21", "--vehicles-per-round", "15")) \
        == "보유 21대 · 회차당 15대"
    assert app_module.job_args_summary(make("--vehicles-per-round", "15")) == "회차당 15대"
    # 시간대가 여럿이면 첫 회차 + 나머지 수(저장된 실행 표와 같다), 요일 자동·모르는 코드
    multi = app_module.job_args_summary(make("--duration", "_05_10,_10_15", "--day-type", "auto"))
    assert multi == f"{project_config.DURATION_LABELS['_05_10']} 외 1 · 요일 자동"
    assert app_module.job_args_summary(make("--duration", "_99_99")) == "_99_99", "모르는 코드는 그대로"
    # 값이 빠진 끝 플래그에서 죽지 않는다
    assert app_module.job_args_summary(make("--now", "x", "--duration")) == ""


def test_실행_이력의_인자_칸은_요약을_보이고_원문은_접는다(client, monkeypatch):
    done = jobs.Job(id="20261110-134309-166", status="failed", args=list(_ARGS_전체),
                    started_at="2026-11-10 13:43:09", finished_at="2026-11-10 13:43:38")
    old = jobs.Job(id="20260901-000000-000", status="success", args=[],
                   started_at="2026-09-01 00:00:00", finished_at="2026-09-01 00:01:00")
    monkeypatch.setattr(jobs, "list_jobs", lambda: [done, old])

    html = client.get("/run").text
    cell = re.search(r'<td class="wrap muted" data-label="인자">(.*?)</td>', html, re.S).group(1)
    assert '<details class="args-raw">' in cell
    summary = re.search(r"<summary>(.*?)</summary>", cell, re.S).group(1)
    assert summary == f"{project_config.DURATION_LABELS['_10_15']} · 평일 · 21대 · 26년 03월"
    assert "--run-kind plan --now 2026-11-10 13" in re.search(r"<code>(.*?)</code>", cell, re.S).group(1), \
        "명령줄 원문이 펼침 안에 없다"
    assert "--run-kind" not in summary, "요약에 플래그 원문이 섞였다"

    # 읽을 인자가 없는 옛 작업은 예전처럼 '(기본값)'
    cells = re.findall(r'<td class="wrap muted" data-label="인자">(.*?)</td>', html, re.S)
    assert len(cells) == 2 and cells[1].strip() == "(기본값)" and "details" not in cells[1]


# ── 단위 · 수 표기 통일: 결품 시간은 '시간', 큰 수는 천 단위 구분 ────────────

def test_num_필터는_천_단위로_끊고_결측은_줄표다():
    """`/collect`에만 `8,115`가 있고 홈 `1811.7 km` · `/vehicles` `3475.29 km` · `1906`에는 없었다.
    `dur` · `secs`와 같은 자리(Jinja 필터)에서 한 벌로 낸다."""
    import numpy as np

    fmt = app_module.format_number
    assert fmt(1906) == "1,906" and fmt(985) == "985" and fmt(0) == "0"
    assert fmt(3475.29) == "3,475.29" and fmt(1811.7) == "1,811.7"
    assert fmt(-12345.5) == "-12,345.5"
    assert fmt(np.int64(1906)) == "1,906", "numpy 정수에 소수점이 붙으면 안 된다"
    assert fmt(np.float64(3475.29)) == "3,475.29"
    assert fmt("1234567") == "1,234,567" and fmt("1,234.5") == "1,234.5"
    assert fmt(3475.2, digits=2) == "3,475.20" and fmt(1906, digits=0) == "1,906"
    # DB에는 NULL로 남는 지표가 있다. 화면 전체가 500이 되지 않고 '-'다(`dur`와 같다)
    for missing in (None, "", "abc", float("nan"), float("inf"), True):
        assert fmt(missing) == "-", missing
    assert app_module.templates.env.filters["num"] is fmt
    assert app_module.templates.env.from_string("{{ s.x | num }}").render(s={}) == "-", \
        "템플릿의 정의 안 된 값에서 죽는다"


def test_큰_수는_천_단위_구분으로_나온다(client, monkeypatch):
    """홈의 이동거리 · 옮긴 대수, `/vehicles`의 누적 표 · 배정 이력 표 · 건수에 쉼표가 붙는다."""
    import pandas as pd

    from webapp import store

    monkeypatch.setattr(store, "vehicle_workload", lambda: pd.DataFrame([
        {"vehicle_id": "V01", "active": 1, "rounds": 45, "bikes": 1906, "distance_km": 3475.29,
         "minutes": 5400.0, "last_run": None, "last_duration": None, "last_kind": None}]))
    rows = pd.DataFrame([{"run_label": "A", "duration": "_05_10", "vehicle_id": "V01", "cluster": 0,
                          "stations": 1361, "bikes": 1234, "distance_km": 1811.7, "minutes": 100.0}])
    monkeypatch.setattr(store, "vehicle_assignments", lambda *a, **k: rows)
    monkeypatch.setattr(store, "vehicle_assignment_count", lambda *a, **k: 2416)
    html = client.get("/vehicles").text
    assert 'data-label="옮긴 대수">1,906</td>' in html, "누적 표의 옮긴 대수"
    assert "3,475.29 km" in html, "누적 표의 누적 거리"
    assert 'data-label="대여소">1,361</td>' in html and 'data-label="옮긴 대수">1,234</td>' in html
    assert "1,811.7 km" in html, "배정 이력의 거리"
    assert "2,416건" in html, "배정 이력 머리의 건수"
    assert "3475.29" not in html and ">1906<" not in html, "쉼표 없는 옛 꼴이 남았다"


def test_결품_시간의_단위는_어느_화면에서나_시간이다():
    """홈 `0.6h` · `1.81h`, `/m/progress` `0.74h`, `/kpi` 추세 끝값 `0.60h`인데 `/kpi` 타일만 `0.6시간`이었다.
    사람이 읽는 글의 단위는 '시간'이다(값 풍선 · 표 · 타일 모두)."""
    from webapp import kpi_view

    units = {title: unit for _, title, unit, *_ in kpi_view.TRENDS}
    assert units["결품 시간"] == "시간" and units["포화 시간"] == "시간", units
    found = []
    pattern = re.compile(r'}}\s*h\b|unit">h<|<small>h</small>|\{y:\.2f\}h\b')
    root = Path(__file__).resolve().parents[1] / "webapp"
    for path in sorted(list((root / "templates").glob("*.html")) + list(root.glob("*.py"))):
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                found.append(f"{path.name}:{no}: {line.strip()[:100]}")
    assert not found, "결품 시간에 영문 h 단위가 남았다:\n" + "\n".join(found)


# ── 풍선(툴팁)이 지금 표시와 맞는다: 예산 초과는 붉게가 아니라 차분한 색 + ⚠ ────

def test_풍선이_예산_초과를_붉게_표시한다고_말하지_않는다():
    """2026-11-07부터 시간 예산 초과는 붉은 경고가 아니라 차분한 색 + `⚠`다(참고 기준이라 넘어도 오류가 아님).
    '최장 작업'(`/kpi`) · '작업 시간'(`/vehicles`) · '기준선 대비'(`/kpi`) 풍선은 그 뒤에도 *"붉게 표시됩니다"*
    라고 말하고 있었다. 풍선은 30자(공백 포함) 이내로 쓴다."""
    root = Path(__file__).resolve().parents[1] / "webapp" / "templates"
    css = _css("base.html")
    row = re.search(r"tr\.over-budget td \{([^}]*)\}", css).group(1)
    assert "--critical" not in row and "--surface-2" in row, "초과 행 바탕이 바뀌었다면 이 시험과 풍선 문구를 함께 본다"

    for name, needle in (("kpi.html", "최장 작업"), ("vehicles.html", "작업 시간"), ("kpi.html", "기준선 대비")):
        text = (root / name).read_text(encoding="utf-8")
        tip = re.search(r'data-tip="([^"]*)">' + needle + "</span>", text).group(1)
        assert "붉" not in tip and "⚠" in tip, f"{name} '{needle}' 풍선이 지금 표시와 다르다: {tip}"
        assert len(tip) <= 30, f"{name} '{needle}' 풍선이 30자를 넘는다({len(tip)}자): {tip}"

    # 어느 풍선도 '붉게'라 하지 않는다. 붉게 칠하는 것은 실패한 진행 단계의 표시뿐이다
    found = []
    for path in sorted(root.glob("*.html")):
        text = re.sub(r"\{#.*?#\}", "", path.read_text(encoding="utf-8"), flags=re.S)
        found += [f"{path.name}: {m.group(1)[:50]}" for m in re.finditer(r'data-tip="([^"]*붉[^"]*)"', text)]
    assert not found, "붉게 표시된다고 말하는 풍선이 남았다:\n" + "\n".join(found)


# ── 산출물 분류의 표시 이름: 개발 용어가 아니라 화면 용어 ───────────────────

def test_산출물_분류_이름에_개발_용어가_비치지_않는다():
    """`/maps` · `/data` · `/run`이 '클러스터 지도 (step1)' · 'VRP 경로 지도 (step3)' · 'Pick/Drop 후보' ·
    '성능 지표 (step4)'로 보였다. 같은 개념을 범례 · 지시서는 '군집', 내비는 '성과 지표', 작업은 '수거 · 배송'으로
    부른다(`docs/GLOSSARY.md`). 바뀌는 것은 **표시 이름뿐**이다. 폴더 열쇠는 `MAP_DRAWERS` · 산출물 위치와 묶여 있다."""
    from webapp import catalog

    titles = [t for t, _, _ in catalog.MAP_CATEGORIES + catalog.CSV_CATEGORIES]
    for title in titles:
        assert not re.search(r"step\d|Pick|Drop|클러스터", title), f"개발 용어가 화면에 비친다: {title}"
    assert [t for t, _, _ in catalog.MAP_CATEGORIES] == ["군집 지도", "경로 지도", "불균형 개선 지도"]
    csv = dict((subdir + "/" + pattern, title) for title, subdir, pattern in catalog.CSV_CATEGORIES)
    assert csv["ILP/후보/*.csv"] == "수거·배송 후보"
    assert csv["성능 지표/verification*.csv"] == "성과 지표"
    for part in ("이동 계획", "방문 계획"):
        assert any(t.startswith(part) for t in titles), f"{part}이 없다"
    assert len(set(titles)) == len(titles), "분류 이름이 겹친다"

    # 폴더 열쇠(둘째 칸)는 그대로다
    assert [s for _, s, _ in catalog.MAP_CATEGORIES] == [
        "ILP/visualization", "VRP/visualization", "성능 지표/visualization"]
    assert [s for _, s, _ in catalog.CSV_CATEGORIES] == [
        "대여소별 재고", "대여소별 주차대수", "대여소 정보", "순수요", "재배치 정보",
        "ILP/후보", "ILP", "VRP", "성능 지표", "성능 지표"]
