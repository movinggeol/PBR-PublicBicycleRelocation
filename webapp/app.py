"""PBR 파이프라인 웹 대시보드.

실행:
    uvicorn webapp.app:app --reload
    # 또는
    python -m webapp

기능:
- 웹 폼으로 파이프라인 실행(run_pipeline.py 백그라운드 호출) + 실시간 로그
- 산출물 지도(HTML)를 브라우저에서 바로 열람
- CSV 산출물 미리보기·다운로드, GeoJSON API

로컬 운영 도구이므로 인증이 없다. 외부 네트워크에 노출하지 말 것.
"""
from __future__ import annotations

import numbers
import os
import re
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware

from project_config import (ROAD_FIXED_SEC_WEEKDAY, ROAD_SPEED_KMPH_WEEKDAY, USE_ROAD_MODEL,
    DAY_TYPE_AUTO, DAY_TYPE_LABELS, DAY_TYPES, DEFAULT_DAY_TYPE,
    DEFAULT_RAW_FILE, DEFAULT_WARMUP_DAYS, DEPOT_NAME, DURATION_LABELS, DURATIONS,
    FLEET_SIZE, MAX_FLEET_SIZE, PROJECT_ROOT, REBAL_MIN_QTY, TARGET_QTY_UPPER_RATIO, TARGET_Z,
    TIME_BUDGET_MINUTES, TOP_STATION_LIMIT, VEHICLE_CAPACITY, VEHICLE_SPEED_KMPH,
    VEHICLES_PER_ROUND,
    available_periods, format_estimate, format_minutes, format_seconds, latest_period,
    normalize_day_type, normalize_fleet_size, normalize_per_round,
    normalize_period, resolve_day_type,
    DEFAULT_NOW, DEPART_LEAD_MINUTES, STOCK_TICK_MINUTES, auto_duration,
)
import mapviz
import tashu
from webapp import (catalog, charts, collect_view, district_view, jobs, kpi_view, mobile_view,
                    orders, store, upcoming_view, weather_view)

app = FastAPI(title="PBR 파이프라인 대시보드", docs_url="/api/docs")

# 파이프라인이 끝나면 순수요 히트맵 캐시를 비운다 — 서버를 띄운 채 새 달을
# 계산해도 /kpi가 옛 그림을 내지 않게(1.26.262). 등록은 여기서 한다: jobs가
# 화면 모듈을 알면 층이 거꾸로 된다.
jobs.add_finished_hook(lambda job: kpi_view.reset_cache())


def _push_plan_after_run(job) -> None:
    """`PBR_PUSH_AFTER_RUN=1`이면 계획이 성공으로 끝난 뒤 그 회차를 클라우드 서버로 보낸다.

    로컬이 계획을 세우고 서버는 보여 주기만 하는 구성이다(`tools/push_plan.py`). **꺼져 있는 것이 기본**이고
    열람 전용 서버에서는 하지 않는다. VM이 꺼져 있거나 보내기가 실패해도 계획은 이미 로컬에 있으므로
    경고만 남기고 넘어간다 — 완료 훅이 던지면 안 된다. 보내는 데 수십 초가 걸려 스레드로 돌린다."""
    if not _env_on("PBR_PUSH_AFTER_RUN") or readonly_enabled() or job.status != "success":
        return
    label = jobs.job_label(job)
    if not label:
        return

    def work():
        try:
            from tools import push_plan
            code = push_plan.push(label)
            print(f"[알림] 서버로 보내기 {'끝' if code == 0 else '실패'}: {label}")
        except BaseException as err:                       # noqa: BLE001 — SystemExit 포함
            print(f"[경고] 서버로 보내기 실패: {type(err).__name__}: {err}")

    threading.Thread(target=work, name="push-plan", daemon=True).start()


jobs.add_finished_hook(_push_plan_after_run)

_HERE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(_HERE / "templates"))
# 글꼴을 같이 담아 서빙한다 — 인터넷이 끊겨도 화면이 같아야 한다.
app.mount("/static", StaticFiles(directory=str(_HERE / "static")), name="static")


# ---------------- 열람 전용 (클라우드 데모) ----------------

# PBR_READONLY=1이면 이 서버는 보여 주기만 한다 (docs/구현/CLOUD_DEPLOY.md).
# 인터넷에 열린 서버가 누구에게나 파이프라인(수 분짜리 subprocess)을 돌려 주거나 실행 종류를
# 바꾸게 하면 안 되고, 타슈 API 키로 부르는 실시간 재고 대조도 방문자 수만큼 한도를 먹는다.
# 막는 것은 쓰기 메서드 전부와 타슈 호출 두 곳이다. 예외 하나: `/m/vehicle`은 이 기기 쿠키에만
# 쓴다(DB·서버 상태를 안 건드린다).
READONLY_ALLOWED_POSTS = {"/m/vehicle"}
READONLY_BLOCKED_GETS = {"/orders/live", "/m/live"}


def _env_on(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def readonly_enabled() -> bool:
    return _env_on("PBR_READONLY")


def live_enabled() -> bool:
    """`PBR_LIVE=1`이면 열람 전용에서도 실시간 재고 대조(타슈 호출 두 곳)를 연다.

    저장하는 것이 없는 읽기이고, 열람 전용에서는 두 주소 모두 `_field_live_stations()`의 60초 공유
    캐시를 거쳐 방문자가 몇이든 타슈 호출은 분당 1회가 상한이다."""
    return _env_on("PBR_LIVE")


@app.middleware("http")
async def readonly_guard(request: Request, call_next):
    if readonly_enabled():
        path = request.url.path
        blocked = ((request.method not in ("GET", "HEAD", "OPTIONS")
                    and path not in READONLY_ALLOWED_POSTS)
                   or (path in READONLY_BLOCKED_GETS and not live_enabled()))
        if blocked:
            detail = "열람 전용 데모라 실행·수정과 실시간 재고 조회는 막혀 있습니다."
            if not _wants_html(request):
                return JSONResponse({"detail": detail}, status_code=403)
            return templates.TemplateResponse(
                request, "error.html",
                {"code": 403, "title": "열람 전용입니다", "detail": detail}, status_code=403)
    return await call_next(request)


# ---------------- 출처 검사 (1.26.409) ----------------

# 🔴 **쓰기 요청은 이 화면에서 온 것만 받는다** (사용자 결정 2026-11-05 "출처 검사해라"). 0.0.0.0 · 무인증
# (2026-10-21 결정)은 같은 네트워크의 사람을 믿는 것이지, 운영자 브라우저가 연 **바깥 웹페이지**까지 믿는
# 것은 아니다. 그 페이지가 `POST /runs/{계획}/kind`를 자동 제출하면 최신 계획이 실험으로 바뀌어 `/orders`의
# 기본이 다른 계획이 되고, `POST /runs now=<기존 계획>`이면 기사가 든 종이와 화면이 어긋난다(재현: Origin
# `evil.example` → 303). 폼 POST는 교차 사이트 제한이 없어 쿠키가 없어도 된다.
#
# 브라우저는 POST에 `Origin`을 붙인다 — 있으면 그 호스트가 `Host`와 같아야 하고, 없으면 `Referer`를 본다.
# 둘 다 없으면 브라우저가 아닌 호출(curl · 테스트)이라 통과시킨다. `Origin: null`(샌드박스 iframe ·
# data: 주소)은 막는다 — 위조 요청이 흔히 쓰는 길이다. 열람 서버는 Caddy가 `Host`를 그대로 넘긴다.
_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def cross_origin(request: Request) -> Optional[str]:
    """쓰기 요청이 다른 출처에서 왔으면 그 출처를, 아니면 None."""
    if request.method in _SAFE_METHODS:
        return None
    source = request.headers.get("origin") or request.headers.get("referer")
    if source is None:
        return None
    hosts = {request.headers.get("host", ""), request.headers.get("x-forwarded-host", "")} - {""}
    netloc = urlsplit(source).netloc if source != "null" else ""
    return None if netloc and netloc in hosts else source


@app.middleware("http")
async def same_origin_guard(request: Request, call_next):
    if (source := cross_origin(request)) is not None:
        detail = f"다른 사이트({source})에서 보낸 요청이라 받지 않았습니다. 이 화면에서 다시 하십시오."
        if not _wants_html(request):
            return JSONResponse({"detail": detail}, status_code=403)
        return templates.TemplateResponse(
            request, "error.html",
            {"code": 403, "title": "다른 사이트에서 온 요청입니다", "detail": detail}, status_code=403)
    return await call_next(request)


# ---------------- 응답 압축 (2026-12-02 점검) ----------------

# 화면 HTML이 170~610KB라(인라인 SVG·표) 압축하면 4~7배 줄어든다. 폰으로 현장 앱을 여는 와이파이와 인터넷에 열린
# 열람 서버(Caddy가 앞단에서도 `encode`하지만 사설망의 `python -m webapp`에는 앞단이 없다)에서 체감이 크다.
# 1KB 미만(리다이렉트·짧은 JSON)은 압축하지 않는다. 이 앱에는 흘려보내는 응답(SSE·스트리밍)이 없다: 실행 로그는
# 3초마다 `/api/runs/{id}`를 받는 폴링이고, Starlette는 `text/event-stream`과 206 부분 응답을 압축에서 뺀다.
# 마지막에 더해 **가장 바깥**에 둔다(열람 전용·출처 검사의 오류 화면도 압축된다).
# 압축 단계는 6이다(Starlette 기본 9는 같은 쪽을 2배 오래 압축하고 크기는 2%만 더 줄인다: 지표 화면 608KB가
# 단계 6에서 83KB·12.5ms, 단계 9에서 81KB·21ms, 2026-12-02 실측).
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)


# ---------------- 오류 화면 ----------------

# 사람이 보는 화면에 날 JSON을 띄우지 않는다. 예전에는 산출물이 정리된 뒤 옛
# 링크를 누르면 `{"detail":"파일을 찾을 수 없습니다."}` 가 떴다(1.26.107) —
# 내비도 돌아갈 링크도 없었고, `/없는페이지`는 영어로 "Not Found"였다.
#
# ⚠️ **API는 그대로 JSON이다.** 기계가 읽는 자리라 화면을 돌려주면 오히려
#    깨진다. 가르는 기준은 경로(`/api/…`)와 `Accept` 헤더 둘 다 본다 —
#    경로만 보면 `fetch('/files/…')` 같은 호출이 HTML을 받는다.
ERROR_TITLES = {
    404: "찾는 것이 없습니다",
    400: "요청을 이해하지 못했습니다",
    403: "열 수 없는 파일입니다",
    405: "그 방법으로는 열 수 없는 주소입니다",
    422: "주소의 값을 읽지 못했습니다",
    500: "문제가 생겼습니다",
}


def _wants_html(request: Request) -> bool:
    if request.url.path.startswith("/api/"):
        return False
    accept = request.headers.get("accept", "")
    # 브라우저 주소창은 text/html을 먼저 요구한다. fetch·curl은 그렇지 않다.
    return "text/html" in accept


@app.exception_handler(StarletteHTTPException)
def http_error(request: Request, exc: StarletteHTTPException):
    code = exc.status_code
    if not _wants_html(request):
        return JSONResponse({"detail": exc.detail}, status_code=code,
                            headers=getattr(exc, "headers", None))
    detail = exc.detail
    if not isinstance(detail, str) or detail == "Not Found":
        detail = "주소가 바뀌었거나, 그 사이에 산출물이 정리되었을 수 있습니다."
    elif detail == "Method Not Allowed":                  # POST 전용 주소를 GET (1.26.271)
        detail = "이 주소는 화면의 단추가 폼으로 보내는 곳입니다. 주소창에 직접 쳐서는 열리지 않습니다."
    return templates.TemplateResponse(
        request, "error.html",
        {"code": code, "title": ERROR_TITLES.get(code, f"오류 {code}"),
         "detail": detail},
        status_code=code)


@app.exception_handler(RequestValidationError)
def validation_error(request: Request, exc: RequestValidationError):
    """쿼리·경로 값이 형에 안 맞을 때 (1.26.262).

    1.26.107이 `HTTPException`만 화면으로 돌렸고 이쪽은 빠져 있었다 —
    `/vehicles?page=abc`를 치면 브라우저에 `{"detail":[{"type":"int_parsing",…`
    가 날것으로 떴다. 404와 같은 규칙이다: API와 `fetch`는 JSON, 사람은 화면.
    """
    errors = jsonable_encoder(exc.errors())
    if not _wants_html(request):
        return JSONResponse({"detail": errors}, status_code=422)
    where = ", ".join(
        "`" + ".".join(str(p) for p in err.get("loc", ()) if p not in ("query", "path")) + "`"
        for err in errors) or "값"
    return templates.TemplateResponse(
        request, "error.html",
        {"code": 422, "title": ERROR_TITLES[422],
         "detail": f"{where} 값이 이 화면이 받는 모양이 아닙니다. "
                   "주소를 고쳐 적었다면 원래 값으로 되돌려 보세요."},
        status_code=422)


@app.exception_handler(Exception)
def server_error(request: Request, exc: Exception):
    """처리 안 된 예외 (1.26.264).

    404·422는 화면으로 돌렸는데 **예상 못 한 예외**는 Starlette 기본값인 영어
    한 줄 *"Internal Server Error"* 였다 — 내비도 돌아갈 링크도 없고, 무엇이
    잘못됐는지 로그를 열어야만 알 수 있었다. 규칙은 같다: 사람에게는 화면,
    API·fetch에는 JSON. 원인은 서버 로그에 그대로 남긴다.

    열람 전용(`PBR_READONLY=1`, 인터넷에 열린 서버)에서는 **예외 이름만** 보인다 (2026-12-02 점검).
    예외 문구에는 파일 경로·SQL·내부 값이 들어 있을 수 있어 방문자에게 그대로 내면 서버 구조가 샌다.
    API 쪽 JSON은 예전부터 이름만 냈다. 평소(로컬 운영)는 운영자가 원인을 바로 읽도록 문구를 그대로 둔다.
    """
    traceback.print_exception(exc)
    if not _wants_html(request):
        return JSONResponse(
            {"detail": f"서버 오류: {type(exc).__name__}"}, status_code=500)
    shown = type(exc).__name__ if readonly_enabled() else f"{type(exc).__name__}: {exc}"[:300]
    return templates.TemplateResponse(
        request, "error.html",
        {"code": 500, "title": ERROR_TITLES[500],
         "detail": shown + " (서버 로그에 자세한 내용이 있습니다)"},
        status_code=500)


# 작업 상태를 사람이 읽는 말로 — 템플릿 전역이라 어느 화면에서나 같은 낱말을 쓴다.
JOB_STATUS_LABELS = {
    "running": "실행 중",
    "success": "완료",
    "failed": "실패",
    "cancelled": "중단됨",
    "interrupted": "추적 끊김",
}
templates.env.globals["job_labels"] = JOB_STATUS_LABELS
# 작업이 만든 실행 이름(`--now`) — `/run` 작업 이력이 작업 ID 아래에 적는다(1.26.284).
# 파싱은 `jobs.job_durations`와 한 벌(`jobs._arg_value`)이다.
templates.env.globals["job_run_label"] = jobs.job_label

# 실행 종류도 같은 방식으로 둔다. 예전에는 이 세 낱말을 index.html 안에
# **두 번**(고르는 목록과 설명 풍선) 적어 뒀는데, `db.RUN_KINDS`와 갈리면
# 화면과 저장값이 어긋난다(1.26.110). 순서가 곧 목록의 순서다.
RUN_KIND_LABELS = {
    "plan": "운영 계획",
    "experiment": "실험",
    "probe": "수집",
}
templates.env.globals["kind_labels"] = RUN_KIND_LABELS

# 회차(시간대)의 사람 이름도 같은 방식이다 — `project_config.DURATION_LABELS` 한 벌.
# 칩·지시서 머리가 `_05_10` 같은 코드를 그대로 찍고 있었다(1.26.283). 템플릿은
# `duration_labels.get(d, d)`로 쓴다 — 모르는 코드는 짐작하지 않고 그대로 둔다.
templates.env.globals["duration_labels"] = DURATION_LABELS
# 요일 구분의 사람 이름도 한 벌 — `/kpi` 히어로가 비교 조건('휴일 · 운영 계획')을 적는다(1.26.284).
templates.env.globals["day_type_labels"] = DAY_TYPE_LABELS
# 시간 길이는 "5분 36초"로 쓴다 — "5.6분" 같은 소수 분을 화면에 내지 않는다(2026-10-06 사용자 지시,
# project_config '시간 길이 표기'). 값은 숫자 그대로 넘기고(예산과 견주는 비교가 있다) 글만 필터로 바꾼다.
# `dur` = 분 · `secs` = 초 · `est` = 예상 소요(초, 10초 단위로 반올림 — 실행 폼 스크립트와 같은 규칙)
templates.env.filters["dur"] = format_minutes
templates.env.filters["secs"] = format_seconds
templates.env.filters["est"] = format_estimate


def format_number(value, digits: Optional[int] = None) -> str:
    """수 → 천 단위 구분 글: `1906` → '1,906', `3475.29` → '3,475.29'. 값이 없거나 수가 아니면 '-'.

    `/collect`(`8,115틱`)에만 천 단위 구분이 있고 홈 `1811.7 km` · `/vehicles` `3475.29 km` · `1906`에는
    없어 같은 앱 안에서 큰 수의 모양이 갈렸다. 읽을 때 쓰는 글만 바꾼다. 값(비교 · 정렬 · CSV · DB)은
    그대로이고, 정렬 스크립트는 쉼표를 걷고 읽는다(`asNumber`).

    `digits`를 주면 그 자리까지 고정한다(`3475.2` → digits=2 → '3,475.20'). 안 주면 값이 가진 자리 그대로다.
    이미 반올림해 넘긴 값(`distance_km`)의 소수 자리를 이 필터가 바꾸지 않는다.
    DB에는 NULL로 남는 지표가 있으니 `round` · `int`에 넣기 전에 이 필터를 먼저 쓸 수 있게 `-`로 돌려준다
    (`dur`와 같은 규약, 템플릿의 정의 안 된 값도 `-`).
    """
    if isinstance(value, bool):
        return "-"
    try:
        if isinstance(value, numbers.Integral):        # numpy 정수도 든다. 소수점이 붙지 않게 정수로 둔다
            number = int(value)
        elif isinstance(value, numbers.Real):
            number = float(value)
        else:
            text = str(value).strip().replace(",", "")
            number = int(text) if re.fullmatch(r"[+-]?\d+", text) else float(text)
    except Exception:                      # None · 빈 글 · 글자 · jinja2의 정의 안 된 값
        return "-"
    if isinstance(number, float) and (number != number or number in (float("inf"), float("-inf"))):
        return "-"                         # NaN · 무한
    if digits is not None:
        return format(float(number), f",.{int(digits)}f")
    return format(number, ",")


templates.env.filters["num"] = format_number

# 배정 이력 한 쪽에 실을 건수. 실행 1건이 평균 17.2행이므로(실측, 1.26.116)
# 50이면 대략 3회 실행분이 한 쪽에 들어온다.
#
# ⚠️ **상한을 올리는 것으로는 풀리지 않는다.** 예전에는 200행에서 잘라 내고
# "N건이 더 있습니다"라고만 적었는데, 실행이 12건만 쌓여도 그 안내가 **늘 참**이
# 되고 나머지에는 닿을 길이 없었다. 자른다면 나머지로 가는 길이 함께 있어야 한다.
ASSIGNMENTS_PER_PAGE = 50

# ---------------- 진행 단계 ----------------

# 단계 파일 이름을 사람이 읽는 말로. run_pipeline.STAGES와 짝을 이룬다.
STAGE_LABELS = {
    "tashu_api.py": "실시간 재고 수집",
    "extract_parking_lot.py": "대여소 거치대 수 추출",
    "api_to_info.py": "대여소 정보 정리",
    # 2026-10-08에 EDA 묶음에서 빠졌다(run_pipeline.STAGES). 지우지 않는다 — 그 전 실행의
    # 로그를 다시 열 때 이 단계 이름이 나온다(webapp/jobs.py의 `RETIRED_STAGE`가 남은 것도 그 옛 로그 때문).
    "concat_1year_file.py": "1년치 이력 합치기",
    "EDA.py": "탐색적 분석",
    "raw_to_net.py": "순수요 계산",
    "calculate_target_qty.py": "목표 재고 산정",
    "top_st_clustering.py": "작업 대상 선정·군집화",
    "st_visualization.py": "대여소 지도 생성",
    "ilp.py": "이동량 최적화 (ILP)",
    "vrp.py": "차량 경로 최적화 (VRP)",
    "main.py": "결과 지도 생성",
    "imbalance.py": "성과 지표 계산",
}

_PLAN_RE = re.compile(r"^\[(\d+)/(\d+)\] (?!실행: )(.+)$")
_START_RE = re.compile(r"^\[(\d+)/(\d+)\] 실행: ")
# 완료 줄에는 소요 시간이 붙는다("완료: pipeline/step1_cluster/top_st_clustering.py (42.1초)").
# 괄호 부분을 떼고 파일명만 집는다 — 안 그러면 단계 표시가 통째로 안 켜진다.
_DONE_RE = re.compile(r"^완료: (.+?)(?: \([^()]*\))?$")
_FAIL_RE = re.compile(r"^실패: (.+?) \(exit code=")
_MISSING_RE = re.compile(r"^파일이 없습니다: (.+)$")


def pipeline_progress(text: str) -> list[dict]:
    """로그에서 단계별 진행 상태를 뽑는다.

    run_pipeline이 맨 앞에 전체 단계 목록을 찍고, 각 단계마다
    '실행:' → '완료:'/'실패:'를 찍는다는 점을 이용한다. 로그 형식이
    바뀌면 목록이 비고, 화면은 진행 표시 없이 로그만 보여준다.
    """
    plan: list[dict] = []
    seen: set[str] = set()
    for line in text.splitlines():
        m = _PLAN_RE.match(line)
        if not m:
            continue
        script = m.group(3).strip()
        if script in seen:            # 계획 블록은 한 번만 읽는다
            continue
        seen.add(script)
        name = script.replace("\\", "/").rsplit("/", 1)[-1]
        plan.append({"script": script, "name": name,
                     "label": STAGE_LABELS.get(name, name), "status": "pending"})
    if not plan:
        return []

    by_script = {s["script"]: s for s in plan}
    for line in text.splitlines():
        if (m := _START_RE.match(line)):
            idx = int(m.group(1)) - 1
            if 0 <= idx < len(plan) and plan[idx]["status"] == "pending":
                plan[idx]["status"] = "running"
        elif (m := _DONE_RE.match(line)):
            if (s := by_script.get(m.group(1).strip())):
                s["status"] = "done"
        elif (m := _FAIL_RE.match(line)):
            if (s := by_script.get(m.group(1).strip())):
                s["status"] = "failed"
        elif (m := _MISSING_RE.match(line)):
            if (s := by_script.get(m.group(1).strip())):
                s["status"] = "missing"
    return plan


# 오류가 아닌 줄, 파이썬 역추적의 머리말과 예외 사슬 안내는 원인이 아니다.
_TRACE_NOISE_RE = re.compile(
    r"^(Traceback \(most recent call last\):"
    r"|During handling of the above exception"
    r"|The above exception was the direct cause)")
FAILURE_LINES_MAX = 3
FAILURE_LINE_CHARS = 200


def failure_cause_lines(text: str, limit: int = FAILURE_LINES_MAX) -> list[str]:
    """실패한 실행의 로그 끝에서 **원인으로 보이는 줄**을 최대 `limit`줄 뽑는다.

    원인은 로그 맨 아래에 묻혀 있고 상단 경고는 '로그 마지막 부분에서 확인하세요'라고만 했다
    (실측: 타슈 API 연결 실패의 `ConnectTimeout`). run_pipeline은 단계가 실패하면 그 단계의
    출력 바로 뒤에 `실패: <스크립트> (exit code=N)`을 찍으므로, 원인은 **마지막 `[n/N] 실행:`
    줄과 그 `실패:` 줄 사이**의 출력이다. 표식이 없으면(실패 줄 없이 끊긴 로그) 로그 끝을 쓴다.

    파이썬 역추적이 들어 있으면 머리말과 소스 줄(들여쓴 줄)을 걷고 예외 줄만 남긴다.
    줄이 길면 잘라 낸다. 경고 상자가 로그 덤프가 되지 않게.
    """
    lines = text.splitlines()
    end = next((i for i in range(len(lines) - 1, -1, -1)
                if _FAIL_RE.match(lines[i]) or _MISSING_RE.match(lines[i])), len(lines))
    start = next((i + 1 for i in range(end - 1, -1, -1) if _START_RE.match(lines[i])), 0)
    segment = lines[start:end]
    if any(line.startswith("Traceback (most recent call last)") for line in segment):
        segment = [line for line in segment if not line[:1].isspace()]
    picked = [line.strip() for line in segment
              if line.strip() and not _TRACE_NOISE_RE.match(line.strip())]
    return [line if len(line) <= FAILURE_LINE_CHARS else line[:FAILURE_LINE_CHARS - 1] + "…"
            for line in picked[-limit:]]



# ---------------- 페이지 ----------------

def _minutes(seconds: Optional[float]) -> Optional[float]:
    """초 → 분(소수 한 자리). 값이 없으면 그대로 None을 돌려준다."""
    return None if seconds is None else round(seconds / 60, 1)


def _run_estimate() -> Optional[dict]:
    """실행 폼이 쓸 예상 소요 계수. 기록이 없으면 None.

    🔴 **점 하나가 아니라 계수 셋을 넘긴다.** 예전에는 지난 실행의 중앙값 하나
    (`typical_minutes`)만 넘겼는데, 기록된 실행이 전부 시간대 **하나**짜리라
    네 개를 고른 사람에게도 같은 숫자를 보여 주고 있었다 — 실제로는 그만큼
    늘어난다(2026-09-14 실측: 하나 40초 → 둘 71초). 계수를 넘기면 화면이
    체크박스를 누를 때마다 다시 셈할 수 있다.

    초 단위 그대로 넘긴다 — 분으로 미리 반올림하면 화면에서 곱할 때 오차가
    커진다(0.1분 = 6초).
    """
    model = jobs.estimate_model()
    if not model:
        return None
    높음 = model.get("높음") or model

    def 초(v):
        return None if v is None else round(v, 1)

    # 중앙값(보통)과 최댓값(길면) 두 벌을 넘긴다 — 폼이 둘 다 셈해 범위로 적는다.
    return {
        "collect": 초(model["수집"]),
        "preprocess": 초(model["전처리"]),
        "per_duration": 초(model["시간대당"]),
        "eda": 초(model.get("EDA")),
        "collect_hi": 초(높음["수집"]),
        "preprocess_hi": 초(높음["전처리"]),
        "per_duration_hi": 초(높음["시간대당"]),
        "eda_hi": 초(높음.get("EDA")),
        "samples": int(model["표본"]),
    }


def _span_text(low: Optional[float], high: Optional[float]) -> Optional[str]:
    """초 두 개 → "5분 30초~6분 20초" 같은 글. 반올림해 같으면 하나만 적는다.

    🔴 **범위로 적는 이유**(1.26.294, 사용자 요청 "보수적으로"). 같은 설정도
    42초~119초로 흔들린다 — 중앙값 하나만 적으면 절반은 넘긴다. 앞은 창 안의
    중앙값(보통), 뒤는 최댓값(길면)이다.

    글에 **단위까지 들어 있다**(2026-10-06 — "5.6분"을 "5분 36초"로). 예전에는 "5.5~6.3"에
    화면이 "분"을 붙였다. 반올림은 `format_estimate()`(1분 미만 5초 · 그 위 10초 단위)다.
    """
    if low is None:
        return None
    lo = format_estimate(low)
    hi = format_estimate(max(high if high is not None else low, low))
    return lo if lo == hi else f"{lo}~{hi}"


def _estimate_minutes(durations: int = 1, skip_api: bool = False) -> Optional[str]:
    """시간대 `durations`개(EDA 생략)를 골랐을 때의 예상 분 글. 기록이 없으면 None."""
    model = jobs.estimate_model()
    return _span_text(
        jobs.estimate_seconds(model, durations, skip_api=skip_api),
        jobs.estimate_seconds(model, durations, skip_api=skip_api, high=True))


def _running_estimate_minutes(job) -> Optional[str]:
    """**그 작업**의 예상 분 글 — 시작할 때 굳힌 값이다 (1.26.294).

    예전에는 화면을 그릴 때마다 지금 계수로 다시 셈했다. 그러면 작업이 끝나
    계수의 표본에 들어간 순간 그 작업의 예상이 바뀐다 — 09-26 실행이 도는 동안
    "(예상 6.3분)"이었다가 끝나자 "(예상 5.5분)"이 됐다. 굳힌 값이 없는 옛
    기록은 예상을 적지 않는다(지금 계수로 다시 셈하면 같은 거짓말이 된다).

    EDA를 켰는데 EDA 기록이 없어 못 넣은 사정은 `_estimate_note()`가 따로 말한다.
    """
    if job is None or not getattr(job, "estimate", None):
        return None
    return _span_text(job.estimate.get("low"), job.estimate.get("high"))


def _estimate_note(job) -> Optional[str]:
    """예상에 **못 넣은 몫**이 있으면 그 말. 없으면 None.

    폼만 "+ EDA(기록 없음)"이라 하고 진행 화면은 숫자만 보여 주던 것이, 09-26에
    "(예상 6.3분)인데 8.7분"을 낳았다 — EDA 두 단계가 5분 28초였다.
    """
    if job is None or not getattr(job, "estimate", None):
        return None
    return "EDA는 기록이 없어 빠졌습니다" if job.estimate.get("eda_unknown") else None


def _typical_vehicles(rows=None) -> Optional[int]:
    """회차당 실제로 나간 차량 수의 중앙값. 기록이 없으면 None.

    1.19.1부터 대수는 회차의 작업량이 정하므로 **고정값을 안내에 적을 수 없다.**
    "보통 몇 대가 나가나"는 지난 실행에서 뽑아 보여준다.

    `rows`(`store.kpi()`의 표)를 주면 다시 읽지 않는다 — 현황판(`/`)이 같은 표를 이미 읽었다
    (한 요청에서 두 번 읽던 것을 한 번으로, 2026-12-02 점검).
    """
    if rows is None:
        rows = store.kpi()
    if rows.empty or "vehicles_used" not in rows:
        return None
    # 최근 것부터 20건만 본다. run_label은 사람이 붙이는 이름이라 정렬 기준이 못 되고,
    # 기록 시각(computed_at)이 있어야 "최근"이 성립한다.
    if "computed_at" in rows:
        rows = rows.sort_values("computed_at", ascending=False)
    used = rows["vehicles_used"].dropna().head(20)
    return int(round(float(used.median()))) if len(used) else None


# 실행 이름에 못 쓰는 글자. 윈도우 파일 이름 규칙이다 — 라벨이 그대로
# `…{duration} ({now}).csv` 파일명에 들어간다.
_LABEL_FORBIDDEN = set('\\/:*?"<>|')
RUN_LABEL_MAX_LEN = 80


def check_run_label(value: str) -> Optional[str]:
    """실행 이름이 파일명으로 성립하는지. 문제가 있으면 **까닭 문장**, 없으면 None.

    🔴 **폼에서 걸러야 한다** (1.26.262). 이름은 `data/pp_data/…/후보_05_10
    (이름).csv`처럼 **모든 단계의 파일명**에 그대로 박히는데, 검사가 아무 데도
    없었다. 기본값이 `2026-09-21 14`라 `:00`을 덧붙이기 쉬운데, 윈도우에서 `:`는
    NTFS 대체 스트림이 되어 `후보_05_10 (2026-09-21 14`라는 **0바이트 파일**이
    조용히 생기고(내용은 `00).csv` 스트림으로 들어간다) 다음 단계가 `.csv`를
    못 찾는다. `/`·`..`는 API 수집을 다 마친 뒤 저장에서 OSError로 죽는다 —
    둘 다 사람이 로그를 읽어야만 원인을 알 수 있는 실패다.
    """
    bad = sorted(ch for ch in set(value) if ch in _LABEL_FORBIDDEN)
    if bad:
        return ("실행 이름에 파일 이름으로 쓸 수 없는 글자가 있습니다: "
                + " ".join(bad) + " (예: 2026-09-21 14)")
    if any(ord(ch) < 32 for ch in value):
        return "실행 이름에 제어 문자가 있습니다."
    if ".." in value:
        return "실행 이름에 '..'을 쓸 수 없습니다. 파일 경로로 읽힙니다."
    if value.startswith("-"):
        # `["--now", "-테스트"]`로 넘어가 argparse가 값이 아니라 옵션으로 읽는다 — 파이프라인이
        # 곧바로 "expected one argument"로 죽고 까닭은 로그에만 남았다(1.26.408).
        return "실행 이름은 '-'로 시작할 수 없습니다. 명령 옵션으로 읽힙니다."
    if len(value) > RUN_LABEL_MAX_LEN:
        return f"실행 이름이 너무 깁니다({len(value)}자, 최대 {RUN_LABEL_MAX_LEN}자)."
    return None


def _suggested_now() -> str:
    """실행 폼에 채워 넣을 **이름 제안**. 오늘 날짜 + 지금 시각대다.

    `project_config.DEFAULT_NOW`는 건드리지 않는다 — `now`는 실행 시각이 아니라
    단계 간 파일명을 묶는 **라벨**이라, 코드 기본값이 시각에 따라 흔들리면
    step0가 쓴 파일을 step4가 못 찾는다. 여기서 만드는 것은 사람이 지우고
    고쳐 쓸 수 있는 폼의 초기값일 뿐이다.
    """
    return datetime.now().strftime("%Y-%m-%d %H")


def _clock() -> datetime:
    """지금 시각. 회차 자동 결정이 읽는다(시험이 이 하나만 바꿔 끼운다)."""
    return datetime.now()


def _clock_text(at: datetime, now: datetime) -> str:
    """'23:11', 날짜가 다르면 '10월 17일 14:02'."""
    return at.strftime("%H:%M") if at.date() == now.date() else f"{at.month}월 {at.day}일 {at:%H:%M}"


def _auto_round(label: str, skip_api: bool) -> dict:
    """웹 실행 폼의 회차: **재고 시각으로 정한다** (2026-10-18 사용자 결정 "자동으로 하자").

    예전에는 시간대를 체크박스로 고르고, 하나도 안 고르면 시각과 상관없이 `_05_10`이었다. 그런데 재고는
    실행할 때 한 장만 받고 고른 회차 전부의 목표를 그 한 장으로 센다. 23시에 넷을 고르면 내일 15~20시도
    23시 재고로 세웠다. 맞는 회차는 그 재고로 곧 출발하는 하나다(`project_config.auto_duration`).

    - API 수집을 하면 재고는 지금 받는다: 지금 시각으로 정한다.
    - 'API 수집 생략'이면 물려받는 재고의 시각으로 정한다(`store.inherited_stock`, 파이프라인과 같은 고르기).
      물려받을 재고가 없으면 `problem`에 까닭을 담는다(파이프라인도 거기서 멈춘다).

    다른 회차를 일부러 세우는 일(실험 · 재현)은 명령줄 `run_pipeline.py --duration`으로 한다.
    """
    now = _clock()
    result = {"duration": None, "name": None, "at": None, "at_text": None,
              "source": None, "problem": None, "note": None}
    at = now
    if skip_api:
        found = store.inherited_stock(label)
        if found is None:
            result["problem"] = ("물려받을 재고가 없습니다. 'API 수집 생략'을 끄면 지금 재고를 받아 "
                                 "지금 회차를 세웁니다.")
            return result
        result["source"] = found["label"]
        if found["at"] is None:
            result["note"] = "물려받는 재고를 언제 받았는지 몰라 지금 시각으로 정했습니다."
        else:
            at = found["at"]
            # 경계(`store.PLAN_REPLAN_HOURS`)가 지난 재고로 세운 계획은 출발 때 다시 세운 계획보다 덜 배송했다
            # (EXPERIMENTS 65 · 66장, 1.26.439 · 442).
            age = store.age_note(at, now=now)
            if age and age["replan"]:
                result["note"] = f"{age['text']} 받은 재고입니다. 지금 재고로 세우려면 'API 수집 생략'을 끄세요."
    duration = auto_duration(at)
    result.update(duration=duration, name=DURATION_LABELS[duration], at=at,
                  at_text=_clock_text(at, now))
    return result


def _year_ago_period(periods) -> Optional[str]:
    """가장 최근 달의 **1년 전 같은 달**이 자료에 있으면 그 라벨 (수정안 34).

    ⚠️ **기본값으로 삼지 않는다.** 측정에서 현행(가장 최근 달)을 넘지 못했다 —
    12개월 자료에 구멍이 있어 '1년 전 같은 달'이 실제로는 한 달 어긋난 달이
    되는 경우가 3개 중 2개였다(docs/분석/DEMAND_DISTRIBUTION.md 6-C장).

    그래도 **있으면 알려는 준다.** 계절을 맞추고 싶은 사람이 고를 수 있어야 한다.
    """
    latest = latest_period()
    match = re.match(r"(\d+)년 (\d+)월", str(latest))
    if not match:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    want = f"{year - 1:02d}년 {month:02d}월"
    return want if want in set(periods) else None


def _index_context(error: Optional[str] = None,
                   kind_changed: Optional[str] = None,
                   kind: Optional[str] = None) -> dict:
    # `kind_changed`: 방금 종류를 바꾼 실행 — '저장된 실행' 표가 그 행이 든 쪽을 연다.
    # `kind`: '저장된 실행'을 이 종류로 거른다(칩, `saved_run_kinds`). 없거나 모르는 값이면 전체.
    # 기간·시간대는 **요청마다 다시 읽는다.** 서버를 띄워 둔 채 새 달치 순수요를
    # 계산해도 곧바로 선택지에 나와야 하기 때문이다(project_config의 상수는
    # import 시점에 굳는다).
    periods = available_periods()
    all_runs = _saved_runs()
    saved_kinds, saved_runs = saved_run_kinds(all_runs, kind)
    return {
        "defaults": {
            "now": _suggested_now(),
            "period": latest_period(),
            "raw_file": DEFAULT_RAW_FILE,
            # 환경변수(PBR_FLEET_SIZE 등)를 걸어 뒀으면 그 값이, 아니면 기본값이 뜬다.
            "fleet_size": FLEET_SIZE,
            "vehicles_per_round": VEHICLES_PER_ROUND,
            "day_type": DEFAULT_DAY_TYPE,
        },
        "max_fleet_size": MAX_FLEET_SIZE,
        # 계절 보정 창은 설정값이다 — 폼 안내에 숫자를 박으면 바뀐 뒤 거짓말이 된다.
        "warmup_days": DEFAULT_WARMUP_DAYS,
        # 순수요를 계산해 둔 달만 고르게 한다 — 없는 달을 넣으면 step0가 멈춘다.
        # 최근 달이 위로 오게 뒤집는다(대개 가장 최근 달로 계획한다).
        "periods": list(reversed(periods)),
        "year_ago_period": _year_ago_period(periods),
        # 이 기간이면 원천 CSV 칸은 안 쓴다 — db.read_rental_source()가 DB에
        # 있는 기간은 CSV를 아예 안 보기 때문이다. 폼이 그 사실을 알려야
        # "적어 넣은 CSV가 조용히 무시된다"는 혼란이 없다.
        "periods_in_db": sorted(store.periods_with_rentals()),
        # 시간대는 고르지 않는다(2026-10-18). 재고 시각으로 정한 회차를 두 경우 모두 미리 셈해 넘기고,
        # 'API 수집 생략'을 켜고 끌 때 화면의 스크립트가 둘 중 하나를 보여 준다.
        "auto_round": {"fresh": _auto_round(DEFAULT_NOW, False),
                       "inherited": _auto_round(_suggested_now(), True)},
        "depart_lead": DEPART_LEAD_MINUTES,
        # 평일과 휴일은 수요 구조가 달라 한 실행에 섞지 않는다 (docs/구현/steps/step0_raw.md).
        # auto는 계획 대상일(기본 오늘)을 달력으로 판정한다 — 운영 기본값.
        "day_types": (
            [{"value": DAY_TYPE_AUTO,
              "label": f"자동 (오늘 = {DAY_TYPE_LABELS[resolve_day_type()]})"}]
            + [{"value": v, "label": DAY_TYPE_LABELS[v]} for v in DAY_TYPES]
        ),
        "run_estimate": _run_estimate(),
        "estimate_one": _estimate_minutes(1),
        "typical_vehicles": _typical_vehicles(),
        "running": jobs.running_job(),
        "jobs": jobs.list_jobs()[:15],
        # 회차 이름은 `/maps` · `/data`와 같은 한 벌(`_tag_rounds`)로 단다. 파일 이름만 보여
        # 'imbalance_map_20_05'가 어느 회차인지 코드를 바꿔 읽어야 했다(2026-12-02 점검).
        "latest": _tag_rounds(catalog.tag_runs(
            catalog.latest_outputs(), [r["run_label"] for r in all_runs]), None),
        "pipeline_runs": saved_runs,
        "saved_kinds": saved_kinds,
        # 종류를 바꾸고 돌아오면 쪽 넘기기가 1쪽에서 시작해 방금 고친 행이 숨었다
        # (1.26.283 검토 — 표를 10행씩 끊으면서 생겼다). 그 행에 표식을 달면
        # base.html의 쪽 넘기기가 그 행이 든 쪽을 연다.
        "kind_changed": kind_changed,
        "error": error,
    }


def _run_groups(targets: list) -> list:
    """(실행, 회차) 목록을 **실행 단위로** 묶는다 (1.26.283).

    반환: `[{run_label, kind, created_at, durations: [{value, label}]}]`. 실행의 순서는
    `targets`에 처음 나온 순서(= `store.plan_targets()`의 계획 먼저·최신순)이고,
    회차는 `project_config.DURATIONS`의 하루 순서, 이름은 `DURATION_LABELS`다.
    `targets`는 `store.records(store.plan_targets())` 모양의 dict 목록이다.
    """
    groups: dict = {}
    for target in targets:
        label = target["run_label"]
        group = groups.setdefault(label, {
            "run_label": label,
            "kind": target.get("kind"),
            "created_at": target.get("created_at"),
            "durations": [],
        })
        if target.get("duration") and target["duration"] not in group["durations"]:
            group["durations"].append(target["duration"])
    for group in groups.values():
        group["durations"] = [
            {"value": d, "label": DURATION_LABELS.get(d, d)}
            for d in sorted(group["durations"], key=store.duration_rank)]
    return list(groups.values())


def job_args_summary(job) -> str:
    """작업 인자(명령줄 원문)의 사람이 읽는 요약: `10~15시 (낮) · 평일 · 21대 · 26년 03월`.

    `/run` 실행 이력의 '인자' 칸이 `--run-kind plan --now … --skip-eda` 원문이라 어떤 조건으로 돌렸는지
    읽으려면 플래그를 해독해야 했다. 회차 이름은 `DURATION_LABELS`, 요일 구분은 `DAY_TYPE_LABELS` 한 벌이다.
    **인자에 있는 값만** 쓴다. 없는 플래그를 기본값으로 짐작해 채우지 않는다(`jobs.job_label`과 같은 규약).
    읽을 것이 하나도 없으면 빈 문자열이고, 화면은 원문(또는 '(기본값)')을 그대로 보인다.

    차량은 보유 대수와 회차당 투입 대수가 같으면 `21대` 하나로, 다르거나 하나만 있으면 이름을 붙인다.
    """
    pieces = []
    durations = jobs.job_durations(job)
    if durations:
        pieces.append(DURATION_LABELS.get(durations[0], durations[0])
                      + (f" 외 {len(durations) - 1}" if len(durations) > 1 else ""))
    day_type = jobs._arg_value(job, "--day-type").strip()
    if day_type:
        pieces.append("요일 자동" if day_type == DAY_TYPE_AUTO else DAY_TYPE_LABELS.get(day_type, day_type))
    fleet = jobs._arg_value(job, "--fleet-size").strip()
    per_round = jobs._arg_value(job, "--vehicles-per-round").strip()
    if fleet and per_round and fleet == per_round:
        pieces.append(f"{fleet}대")
    elif fleet or per_round:
        pieces.append(" · ".join(part for part in (f"보유 {fleet}대" if fleet else "",
                                                   f"회차당 {per_round}대" if per_round else "") if part))
    period = jobs._arg_value(job, "--period").strip()
    if period:
        pieces.append(period)
    return " · ".join(pieces)


templates.env.globals["job_args_summary"] = job_args_summary


def _saved_runs() -> list:
    """`/run` '저장된 실행' 표의 행 — **최신순 전부**와 실행별 회차 목록 (1.26.283).

    예전에는 `run_labels().head(10)`이라 29개 중 19개에 닿을 길이 없었고(계획 8건이
    모두 거기 들었다), 앞 10행은 사전 역순이라 전부 실험·수집이었다. 이 표는 종류를
    **여기서 고치라고** 둔 표다(설명문) — 전부 내려보내고 화면이 쪽으로 끊는다.

    '시간대' 칸은 `runs.duration`(첫 회차 하나)만 보여 네 회차 실행을 `_05_10`으로
    적었다. 경로가 있는 회차(`vrp_plan`)를 모아 적고, 없으면 `runs.duration`, 그것도
    없으면 빈 목록(화면은 '—')이다 — 기록에서 읽은 값만 쓴다.

    목록 계산은 `store.saved_runs()` 한 벌이고 `/api/pipeline-runs`도 그것을 준다
    (화면과 API는 같은 계산). 여기서는 코드에 사람 이름만 붙인다.
    """
    runs = store.records(store.saved_runs())
    for run in runs:
        run["durations"] = [{"value": d, "label": DURATION_LABELS.get(d, d)}
                            for d in (run.get("durations") or [])]
    return runs


UNKNOWN_KIND = "unknown"


def saved_run_kinds(runs: list, selected: Optional[str] = None) -> tuple:
    """'저장된 실행'의 종류 칩과, 고른 종류로 거른 행.

    반환: `([{value, label, count, current}], 거른 행)`. 칩은 전체 · 운영 계획 · 실험 · 수집이고
    (이름은 `kind_labels` 한 벌이라 행 안의 종류 상자와 같다), 어느 종류도 아닌 행(`미정`)은
    **있을 때만** 칩을 낸다. 거르는 값 `value`는 전체가 빈 문자열이고 나머지는 종류 이름이다.

    예전에는 종류 구분 없이 최신순 한 줄이라, 도로 수집기(`roadprobe-*`, 수집)가 하루에도 몇 건씩
    쌓여 1쪽이 전부 수집이었다(191건 중 74건). 모르는 `selected`는 전체로 본다. 틀린 주소가
    빈 표를 내지 않게.
    """
    def kind_of(run: dict) -> str:
        return run.get("kind") if run.get("kind") in RUN_KIND_LABELS else UNKNOWN_KIND

    counts: dict = {}
    for run in runs:
        counts[kind_of(run)] = counts.get(kind_of(run), 0) + 1
    chips = [{"value": "", "label": "전체", "count": len(runs)}]
    chips += [{"value": kind, "label": label, "count": counts.get(kind, 0)}
              for kind, label in RUN_KIND_LABELS.items()]
    if counts.get(UNKNOWN_KIND):
        chips.append({"value": UNKNOWN_KIND, "label": "미정", "count": counts[UNKNOWN_KIND]})
    current = selected if selected in {c["value"] for c in chips} else ""
    for chip in chips:
        chip["current"] = chip["value"] == current
    return chips, [r for r in runs if not current or kind_of(r) == current]


def _run_kind(run_label: str) -> str:
    """실행 종류(`plan`·`experiment`·`probe`).

    판정은 `store.run_kind()`가 한다 — `webapp/`에서 `db.py`를 직접 아는 곳은
    `store.py` 하나여야 한다(1.26.110). 여기 남겨 둔 것은 화면이 부르는
    이름을 바꾸지 않기 위한 얇은 껍데기다.

    `runs`에 행이 없어도 **모른다고 넘기지 않는다.** 지표만 남고 실행 행이
    없는 경우가 있는데(옛 자료·부분 기록), 그때 '모름'을 운영 계획으로 취급
    하면 화면이 조용히 거짓말한다 — 그것이 1.26.107에서 고친 바로 그 결함이다.
    """
    return store.run_kind(run_label)


def _home_context() -> dict:
    """메인 화면(현황판)이 쓸 값. **읽기만 한다** — 외부 API를 부르지 않는다.

    처음 들어온 사람이 '지금 무슨 상태인가'를 먼저 보게 하려고 만들었다
    (수정안 33). 실행 폼은 /run으로 옮겼다.
    """
    rows = store.kpi()
    last = None
    if not rows.empty:
        # 가장 최근 실행 하나를 회차 합계로 접는다. 회차마다 한 줄씩 쌓이므로
        # 마지막 run_label의 행을 모두 모아야 '그 실행'이 된다.
        # `store.kpi()`가 이미 최신순으로 세워 준 표라 라벨의 첫 등장 순서가 곧 최신순이다(다시 세지 않는다).
        order = store.kpi_run_labels(rows)
        if order:
            part = rows[rows["run_label"] == order[0]]
            # 결품 시간은 **회차 하나 안의 대여소·일 평균**이라 회차끼리 더하면
            # 안 된다 — 더하면 /kpi 헤드라인의 약 3배가 찍힌다(1.26.198에서
            # 발견). /kpi와 같은 규칙(대여소 수 가중평균)을 쓴다.
            stockout_before = kpi_view._weighted(part, "stockout_hours_before", "stations")
            stockout_after = kpi_view._weighted(part, "stockout_hours_after", "stations")
            # ⚠️ 지표는 NULL일 수 있다(db.KPI_FIELDS — 계산 못 하면 빠진다).
            #    `int(nan)`은 ValueError라 첫 화면이 통째로 500이 되고,
            #    `round(nan)`은 "nan분"으로 찍힌다. 최대·합계는 `_max`·`_sum`이
            #    결측을 건너뛰지만 **전부 결측이면** NaN을 돌려주므로 여기서
            #    None으로 바꿔 화면이 "—"를 찍게 한다(1.26.262).
            vehicles = _num(_max(part, "vehicles_used"))
            max_minutes = _num(_max(part, "max_cluster_minutes"))
            budget = _num(_max(part, "time_budget_minutes"))
            last = {
                "run_label": order[0],
                "computed_at": str(part["computed_at"].max()) if "computed_at" in part else "",
                "durations": int(part["duration"].nunique()) if "duration" in part else 0,
                "bikes": int(_sum(part, "bikes_moved")),
                # 차량은 회차마다 **다시 나가는 같은 차**라 더하면 보유 대수를
                # 넘는다(14+14+16 = 44대 > 보유 21대). 회차 최대를 보여 준다.
                "vehicles": int(vehicles) if vehicles is not None else None,
                "distance_km": round(float(_sum(part, "total_distance_km")), 1),
                "stockout_before": round(float(stockout_before), 2) if stockout_before is not None else None,
                "stockout_after": round(float(stockout_after), 2) if stockout_after is not None else None,
                "max_minutes": round(max_minutes, 1) if max_minutes is not None else None,
                "budget": budget if budget is not None else float(TIME_BUDGET_MINUTES),
            }
            # 실험용 실행(파라미터 스윕·대조군)은 운영 계획이 아니다. DB에
            # 함께 쌓이므로 가장 최근 것이 실험일 수 있다.
            #
            # ⚠️ 예전에는 여기서 **라벨 하드코딩 목록**으로 짐작했다. 목록에
            #    없던 `obs-cmp-1520`이 경고 없이 첫 화면 헤드라인에 올라왔다
            #    (1.26.107). 판정은 db.list_runs()가 한 벌로 하고 화면은 읽기만
            #    한다 — 화면마다 짐작하면 화면마다 다른 답이 나온다.
            last["is_experiment"] = _run_kind(order[0]) == "experiment"
            # **얼마나 오래됐는지**를 함께 준다. 절대 시각만 적으면 읽는 사람이
            # 오늘 날짜와 빼기를 해야 하고, 실제로 12일 된 계획이 아무 말 없이
            # 헤드라인에 올라와 있었다(2026-09-08 실측).
            last["age"] = store.age_note(last["computed_at"])
            # `/kpi` 결품 타일과 **같은 함수**다(1.26.284) — 따로 세면 반올림 순서로 두 화면의
            # 숫자가 갈린다. 음수(결품이 늘었다)면 화면이 '증가'라고 말한다.
            last["cut_pct"] = kpi_view.stockout_cut_pct(stockout_before, stockout_after)

    running = jobs.running_job()
    return {
        "last": last,
        "period": latest_period(),
        "runs_total": int(rows["run_label"].nunique()) if not rows.empty else 0,
        "running": running,
        "run_estimate": _run_estimate(),
        "estimate_one": _estimate_minutes(1),
        "running_minutes": _running_estimate_minutes(running),
        "running_note": _estimate_note(running),   # 진행 화면과 같은 말 — EDA를 예상에 못 넣었을 때
        "typical_vehicles": _typical_vehicles(rows),
    }


def _runs_newest_first(rows) -> list:
    """실행 라벨을 최신순으로 — `runs.created_at`, 옛 라벨은 `computed_at`, 그다음 라벨순.

    규칙은 `store.kpi_run_order()` 한 벌이다 — `/kpi` 표·`/api/kpi`의 행 순서도
    같은 함수로 세우므로, 헤드라인의 '최신'과 표의 첫 행이 갈리지 않는다(1.26.283).
    기준이 `runs.created_at`인 것은 실행 칩·지시서 기본값과 같은 '최신'을 쓰기
    위해서다 — 같은 라벨을 다시 돌렸을 때 `computed_at`만 새로워진다.
    """
    return store.kpi_run_order(rows)


def _kpi_labels_newest_first(rows) -> list:
    """지표 표의 실행 라벨을 **최신순**으로 (1.26.146).

    `db.load_kpi()`는 `ORDER BY run_label DESC`로 준다. 그런데 `run_label`은
    사람이 `--now`에 적는 이름이라 **정렬 기준이 못 된다** — 사전순으로는
    `sweep-z-01`이 `2026-08-27 23`보다 위라, 오늘 돌린 계획이 있는데도 옛
    실험이 '최신'으로 헤드라인에 오른다.

    같은 함정을 `_runs_newest_first()`는 이미 알고 `computed_at`을 쓴다.
    /kpi만 안 쓰고 있었다 — 화면마다 다른 기준으로 '최신'을 고르면 화면마다
    다른 답이 나온다.

    📌 1.26.146에는 이 주석이 *"지금 자료에서는 두 순서가 우연히 같다"* 고 적었다.
    2026-09-23 자료에서는 **갈린다** — 사전순 1행은 `sweep-21`(08-24)이고 가장 최근
    실행은 `2026-09-22 휴일 전회차`다. 그런데 표(`db.load_kpi`)는 사전순 그대로라
    히어로와 표 첫 행이 서로 다른 '최신'을 말했다. 1.26.283부터 `store.kpi()`가 같은
    규칙(`store.kpi_run_order`)으로 행을 세우고, 그 기준은 실행 칩과 같은
    `runs.created_at`이다(`runs`에 없는 옛 라벨만 `computed_at`).

    임의의 표를 세우는 정의다(시험이 대조한다). `/kpi` 화면은 `store.kpi()`가 이미 세운 표에서
    `store.kpi_run_labels()`로 순서를 꺼내 쓴다 — 한 요청에서 다시 세지 않으려는 것이다(2026-12-02 점검).
    """
    return _runs_newest_first(rows)


def _sum(frame, column: str) -> float:
    return float(pd.to_numeric(frame[column], errors="coerce").sum()) if column in frame else 0.0


def _max(frame, column: str) -> float:
    return float(pd.to_numeric(frame[column], errors="coerce").max()) if column in frame else 0.0


def _num(value) -> Optional[float]:
    """NaN을 None으로. 화면이 `is not none`으로 가를 수 있게 한다."""
    return None if value is None or pd.isna(value) else float(value)


@app.get("/")
def home(request: Request):
    """현황판. '재배치 계획'을 눌러도 여기로 온다 (수정안 33)."""
    return templates.TemplateResponse(request, "home.html", _home_context())


@app.get("/run")
def index(request: Request, kind_changed: Optional[str] = None, kind: Optional[str] = None):
    # `kind_changed`는 표식을 달 행을 고르는 데만 쓴다 — 없는 라벨이면 아무 행에도
    # 안 붙어 1쪽이 뜬다(예전 동작). 템플릿이 이스케이프하므로 그대로 넘긴다.
    # `kind`는 '저장된 실행'의 종류 칩이다(`saved_run_kinds`). 모르는 값은 전체.
    return templates.TemplateResponse(request, "index.html",
                                      _index_context(kind_changed=kind_changed, kind=kind))


def _device_frame_path(path: str) -> str:
    """기기 프레임에 띄울 경로. **이 사이트 안의 경로만** 받는다.

    쿼리로 받은 값을 그대로 iframe `src`에 넣으므로, 막지 않으면 남의 사이트를
    이 화면 이름으로 띄우는 통로가 된다. 브라우저가 URL을 고쳐 읽는 방식까지
    막는다 — `/\\evil`과 `/<탭>/evil`은 둘 다 `//evil`(다른 사이트)로 읽힌다.
    `/device` 자신을 넣으면 프레임 안에 프레임이 끝없이 들어가므로 뺀다.
    """
    if (not path.startswith("/") or path.startswith("//") or "\\" in path
            or any(ord(ch) < 32 for ch in path)):
        return "/"
    if re.split(r"[?#]", path, maxsplit=1)[0].rstrip("/") == "/device":
        return "/"
    return path


@app.get("/device")
def device_preview(request: Request, path: str = "/"):
    """모바일 미리보기 — 크롬 개발자 도구의 기기 모드처럼 폰 크기 iframe에 띄운다 (1.26.193).

    넓은 창에서 CSS로 본문만 좁히면 뷰포트는 여전히 넓어서 폭 기준 `@media`가
    하나도 안 켜진다. iframe은 **뷰포트 자체가** 430px이라 폰과 같은 화면이 나온다.
    """
    return templates.TemplateResponse(
        request, "device.html", {"path": _device_frame_path(path)})


@app.get("/api/weather")
def weather_now(refresh: int = 0):
    """지금 날씨. 계획 화면이 비 여부를 띄우는 데 쓴다 (docs/분석/WEATHER.md).

    **화면을 그리는 요청 안에서 부르지 않는다** — 외부 API가 느리면 실행 폼 자체가
    늦게 뜬다. 브라우저가 화면을 띄운 뒤 따로 물어보고, 응답은 10분 캐시한다.
    실패해도 200에 available=false로 답한다(화면이 죽으면 안 된다).

    열람 전용이면 `refresh`를 무시한다 — 방문자가 캐시를 건너뛰어 기상청 키의 한도를 쓰게 두지
    않는다(CLOUD_DEPLOY.md 점검 ⑤). 지금 VM에는 키가 없지만, 넣는 날 조용히 열리지 않게 미리 막는다.
    """
    return JSONResponse(weather_view.current(force=bool(refresh) and not readonly_enabled()))


@app.get("/api/forecast")
def weather_forecast(target_date: str = "", refresh: int = 0):
    """계획 대상일 예보. **계획은 하루 앞서 세우므로 정작 맞아야 하는 것은 그날이다.**

    `target_date`(YYYY-MM-DD)를 생략하면 내일이다 — 실행 폼에는 대상일 입력이
    없으므로(요일은 `day_type`이 정한다) 화면은 늘 내일을 묻는다. 다른 날이
    필요하면 이 인자로 직접 부른다.

    `/api/weather`와 같은 성향이다 — 화면을 그리는 요청 안에서 부르지 않고,
    실패해도 200에 available=false로 답한다.

    열람 전용이면 `refresh`와 `target_date`를 무시하고 늘 내일을 답한다. 캐시는 날짜 하나만
    들고 있어서, 날짜를 번갈아 주기만 해도 매번 기상청을 부른다(화면은 어차피 내일만 묻는다).
    """
    if readonly_enabled():
        return JSONResponse(weather_view.forecast(target=None, force=False))
    target = None
    if target_date:
        try:
            target = datetime.strptime(target_date, "%Y-%m-%d").date()
        except ValueError:
            return JSONResponse(
                {"available": False, "raining": False,
                 "error": "target_date는 YYYY-MM-DD 형식이어야 합니다."})
    return JSONResponse(weather_view.forecast(target=target, force=bool(refresh)))


@app.post("/runs")
def create_run(
    request: Request,
    now: str = Form(""),
    period: str = Form(""),
    raw_file: str = Form(""),
    day_type: str = Form(""),
    fleet_size: str = Form(""),
    vehicles_per_round: str = Form(""),
    skip_api: Optional[str] = Form(None),
    skip_eda: Optional[str] = Form(None),
):
    # 🔴 **이 화면에서 띄운 실행은 운영 계획이다.** 종류를 여기서 못박아야
    # `runs.kind`가 채워지고, 화면이 라벨 짐작(`classify_run_label`)에 기대지
    # 않게 된다 — 짐작은 새 이름 규칙이 생길 때마다 틀리고, 틀리면 실험이
    # 첫 화면 헤드라인에 '마지막 계획'으로 올라온다(1.26.107이 그 사고였다).
    # 실험 격자는 CLI에서 `--run-kind experiment`로 띄운다.
    args = ["--run-kind", "plan"]

    # 잘못된 입력은 파이프라인을 띄우기 전에 폼 단계에서 거른다.
    def invalid(message: str):
        return templates.TemplateResponse(
            request, "index.html", _index_context(error=message), status_code=400)

    # 이름은 모든 단계의 파일명에 들어간다 — 파일명으로 성립하지 않으면
    # 수집을 다 마친 뒤에야 죽거나, 더 나쁘게는 잘못된 파일이 조용히 남는다.
    if (problem := check_run_label(now.strip())):
        return invalid(problem)

    # 🔴 **이름 칸을 비우면 라벨을 여기서 정해 넘긴다** (1.26.408). 1.26.382부터 파이프라인은
    # `--run-kind plan`에 `--now`가 없으면 지금 시각(`plan_label_now`)을 쓰는데, 이 폼은 그대로
    # `DEFAULT_NOW`로 돈다고 가정해 'API 수집 생략'의 회차를 **그 라벨의 재고 시각**으로 골랐다.
    # 그러면 회차는 한 재고로, 계획은 다른 재고로 섰다. 같은 함수 · 같은 시계로 정해 둘을 묶는다.
    if not now.strip():
        import run_pipeline
        now = run_pipeline.plan_label_now(_clock())

    for flag, value in (("--now", now), ("--raw-file", raw_file)):
        value = value.strip()
        if value:
            args.extend([flag, value])

    # 기간·시간대는 값이 조금만 어긋나도 한참 뒤 단계에서 파일을 못 찾고 멈춘다.
    # 여기서 거르면 사용자가 무엇을 고르면 되는지 그 자리에서 알 수 있다.
    # 원천 CSV 검사보다 **앞**이다 — 이 검사는 파일 시스템에 닿지 않는다(2026-12-02 점검).
    try:
        if (checked := normalize_period(period)):
            args.extend(["--period", checked])
    except ValueError as err:
        return invalid(str(err))

    # 🔴 원천 CSV 경로는 **파일 시스템에 닿기 전에** 거른다 (2026-12-02 점검). `PROJECT_ROOT / "//호스트/공유/x.csv"`는
    # pathlib이 UNC 절대 경로로 바꾸고, 윈도우에서 `is_file()`이 그 원격 경로를 열 때 서버 PC가 바깥 SMB 서버에
    # 접속해 계정의 NTLM 해시를 넘긴다(`/files`의 1.26.408과 같은 길). 이 칸은 프로젝트 폴더 안의 상대 경로만 받는다.
    # 서버 설정의 기본값(`PBR_RAW_FILE`)은 사용자 입력이 아니므로 그대로 둔다. 기간이 DB에 있어 안 쓰일 때도
    # 값은 `--raw-file`로 내려가므로 이 거름은 늘 한다.
    raw_path = raw_file.strip()
    raw_target = None
    if raw_path:
        raw_target = (PROJECT_ROOT / raw_path if raw_path == DEFAULT_RAW_FILE
                      else catalog.safe_project_path(raw_path))
        if raw_target is None:
            return invalid(f"원천 대여 이력 CSV는 프로젝트 폴더 안의 상대 경로로 적습니다: {raw_path} "
                           "(예: data/raw_data/….csv, 절대 경로·네트워크 경로·'..'는 받지 않습니다)")

    # 원천 CSV는 **그 기간이 DB에 없을 때만** 읽힌다(db.read_rental_source).
    # 그때 파일이 없으면 step0가 수집을 다 마친 뒤에야 죽는다 — 실행 이름과
    # 같은 부류라 폼에서 거른다(1.26.264). 기간이 DB에 있으면 이 칸은 안 쓰이므로
    # 검사하지 않는다(폼이 그 칸을 비활성화하고 값도 안 보낸다).
    if raw_target is not None and (wanted := (checked or latest_period())) \
            and wanted not in store.periods_with_rentals() \
            and not raw_target.is_file():
        return invalid(f"원천 대여 이력 CSV가 없습니다: {raw_path}. "
                       f"'{wanted}'은 DB에 없어 이 파일이 꼭 필요합니다.")

    # 회차는 고르지 않는다: 재고 시각으로 정한다(`_auto_round`, 2026-10-18). 폼이 `duration`을 보내도
    # 받지 않는다. 물려받을 재고는 파이프라인이 실제로 쓸 라벨로 고른다(이름이 비면 위에서 정했다).
    chosen_round = _auto_round(now.strip(), bool(skip_api))
    if chosen_round["problem"]:
        return invalid(chosen_round["problem"])
    args.extend(["--duration", chosen_round["duration"]])

    if day_type.strip():
        try:
            args.extend(["--day-type", normalize_day_type(day_type)])
        except ValueError as err:
            return invalid(str(err))

    fleet, per_round = FLEET_SIZE, VEHICLES_PER_ROUND
    try:
        if fleet_size.strip():
            fleet = normalize_fleet_size(fleet_size)
            args.extend(["--fleet-size", str(fleet)])
        if vehicles_per_round.strip():
            per_round = normalize_per_round(vehicles_per_round)
            args.extend(["--vehicles-per-round", str(per_round)])
    except ValueError as err:
        return invalid(str(err))

    # 보유 대수보다 많이 투입할 수는 없다. 상수 경로는 조용히 잘리지만, 사용자가
    # 두 값을 직접 적은 경우에는 잘라 버리는 대신 되돌려서 알려 준다.
    if per_round > fleet:
        return invalid(f"회차당 투입 대수({per_round}대)가 보유 차량 대수({fleet}대)보다 많습니다.")

    if skip_api:
        args.append("--skip-api")
    if skip_eda:
        args.append("--skip-eda")

    try:
        job = jobs.start_job(args)
    except RuntimeError as err:
        # 폼에서 온 요청이므로 JSON 오류 대신 안내 문구를 담아 실행 화면을 다시 보여준다.
        return templates.TemplateResponse(
            request, "index.html", _index_context(error=str(err)), status_code=409
        )

    return RedirectResponse(url=f"/runs/{job.id}", status_code=303)


@app.post("/runs/{job_id}/cancel")
def cancel_run(job_id: str):
    """실행 중인 파이프라인을 중단한다(하위 단계 프로세스까지 함께 종료)."""
    if jobs.get_job(job_id) is None:
        raise HTTPException(status_code=404, detail="해당 실행 이력이 없습니다.")
    jobs.cancel_job(job_id)   # 이미 끝난 작업이면 아무 일도 하지 않는다
    return RedirectResponse(url=f"/runs/{job_id}", status_code=303)


@app.post("/runs/{run_label:path}/kind")
def set_run_kind(run_label: str, kind: str = Form(...)):
    """실행의 종류(운영 계획·실험·수집)를 못박는다.

    라벨 규칙으로 짐작한 값은 틀릴 수 있다 — 그리고 틀린 채로 두면 실험이
    첫 화면에 운영 계획으로 올라간다(1.26.107). 사람이 고칠 수 있어야
    짐작에 기대지 않게 된다.

    ⚠️ **지우지는 않는다.** 실행 하나를 지우려면 20개 가까운 테이블에서
    행을 걷어내야 하고, 되돌릴 수 없다. 그 일은 `tools/forget_run.py`가
    `--dry-run`과 함께 맡는다 — 웹 화면에서 한 번의 클릭으로 할 일이 아니다.
    """
    if kind not in store.RUN_KINDS:
        raise HTTPException(status_code=400, detail="모르는 실행 종류입니다.")
    # 🔴 있는 실행만 받는다 (1.26.271). `store.set_run_kind`는 행이 없으면 만들어
    # 두므로, 오타 난 즐겨찾기나 curl 한 줄이 `runs`에 빈 라벨을 심고 그 라벨이
    # 저장된 실행 표와 필터 칩에 지표 없는 칩으로 떴다 — 1.26.107이 없앤 바로 그
    # 증상이다. 라벨 규칙(1.26.262)도 같은 자리에서 거른다.
    if (problem := check_run_label(run_label)):
        raise HTTPException(status_code=400, detail=problem)
    known = store.run_labels()
    if known.empty or run_label not in set(known["run_label"].astype(str)):
        raise HTTPException(status_code=404, detail=f"그런 실행이 없습니다: {run_label}")
    try:
        # 실행 행이 없으면 만들어 두고 못박는 것까지 store가 맡는다 — 라우트가
        # DB 연결을 직접 여는 자리가 아니다(1.26.110).
        store.set_run_kind(run_label, kind)
    except Exception as err:                          # noqa: BLE001
        raise HTTPException(status_code=500,
                            detail=f"실행 종류를 바꾸지 못했습니다: {err}") from err
    # 고친 실행을 주소에 싣는다 — '저장된 실행'이 10행씩 쪽으로 끊겨(1.26.283) 2쪽
    # 이후 행을 고치면 1쪽으로 돌아와 방금 고친 행이 숨었다. `/run`이 그 행이 든
    # 쪽을 연다. `quote(safe="")`로 공백·`#`·`&`가 든 라벨도 한 값으로 간다.
    return RedirectResponse(
        url=f"/run?kind_changed={quote(run_label, safe='')}#saved-runs", status_code=303)


@app.get("/runs/{job_id}")
def run_detail(request: Request, job_id: str):
    job = jobs.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="해당 실행 이력이 없습니다.")
    view = _run_view(job)
    return templates.TemplateResponse(request, "run_detail.html", {
        "job": job, **view,
        "result_links": _run_result_links(job, view["run_label"]),
        # 실패한 작업만: 로그 끝의 원인 줄을 상단 경고 안에 보인다(스크롤해서 찾게 하지 않는다).
        "failure_lines": failure_cause_lines(view["log"]) if job.status == "failed" else []})


def _run_result_links(job, run_label: Optional[str]) -> Optional[dict]:
    """끝난 작업에서 **그 실행의** 결과로 곧장 가는 길 — 성공이고 이름을 알 때만 (1.26.284).

    완료 안내가 `/kpi`·`/maps`·`/data` 맨 주소뿐이고 지시서 링크가 없었다 — 방금 돌린 계획의
    `_15_20` 지시서까지 '결과' → '작업지시서' → 칩 72개 중 29번째로 세 번 눌러야 했다(실측).
    회차별 지시서 링크는 **경로가 있는 회차만** 낸다 — `/orders` 칩·기본값과 같은 묶음
    (`_run_groups`, 하루 순서)에서 이 실행을 찾는다. DB를 읽으므로 3초 폴링(`_run_view`)이
    아니라 화면을 그릴 때 한 번만 부른다. 이름을 모르는 옛 작업은 `None` — 짐작하지 않는다.
    """
    if job.status != "success" or not run_label:
        return None
    group = next((g for g in _run_groups(store.records(store.plan_targets()))
                  if g["run_label"] == run_label), None)
    found = group["durations"] if group else []
    # 요청했는데 경로 기록이 없는 회차는 **글로** 적는다(C01 반박자 조정안, 1.26.284 검토) —
    # 처음에는 경로가 있는 회차만 돌려줘 빠진 회차가 말없이 사라졌다. 요청 회차는 작업 인자
    # (`jobs.job_durations`, `job_label`과 같은 파싱)다. 인자에 없으면 견주지 않는다(짐작하지 않는다).
    have = {d["value"] for d in found}
    missing = [{"value": d, "label": DURATION_LABELS.get(d, d)}
               for d in jobs.job_durations(job) if d not in have]
    return {"durations": found, "missing": missing}


def _run_view(job) -> dict:
    """진행 화면과 상태 API가 **같은 것**을 본다 (1.26.265).

    화면이 처음 그리는 것과 3초마다 받아 오는 것이 다른 계산이면, 새로고침
    없이 갱신되는 부분만 슬며시 어긋난다. 로그는 한 번만 읽는다 — 단계
    표시(전체)와 꼬리(300줄)가 같은 파일이다.
    """
    text = jobs.read_log(job)
    progress = pipeline_progress(text)
    if not job.is_running:
        # 끝난 작업에 '진행 중'인 단계는 없다 — 중단·실패·추적 끊김이 **그 단계에서**
        # 멈춘 것이다. 로그만 보면 '실행:' 뒤에 '완료:'가 없어 running으로 남고,
        # 화면은 중단됨 배지 아래에서 한 단계가 계속 깜박였다(1.26.266, 웹으로
        # 실제 계획을 중단해 보고 알았다).
        for step in progress:
            if step["status"] == "running":
                step["status"] = "stopped"
    return {
        "log": jobs.read_log_tail(job, text=text),
        "progress": progress,
        # 예상과 **실제**를 나란히 둔다. 예상만 보여 주면 그것이 맞았는지
        # 아무도 모르고, 틀린 채로 남는다 — 다음 예상이 여기서 나오므로
        # 어긋남이 보여야 고칠 생각도 든다(1.26.214).
        "estimate_minutes": _running_estimate_minutes(job),
        "estimate_note": _estimate_note(job),
        "elapsed_minutes": _minutes(jobs.elapsed_seconds(job)),
        # 화면이 쓰는 글 — "3분 12초"(2026-10-06). 숫자(`elapsed_minutes`)는 상태 API의 값으로 남긴다.
        "elapsed_text": (None if jobs.elapsed_seconds(job) is None
                         else format_seconds(jobs.elapsed_seconds(job))),
        # 이 작업이 만든 실행 이름(`--now`). 화면 제목과 완료 안내의 링크가 쓰고, 상태 API도
        # 같은 값을 준다(1.26.284). `--now` 없이 띄운 옛 작업은 None — 짐작하지 않는다.
        "run_label": jobs.job_label(job),
    }


@app.get("/guide")
def guide_page(request: Request):
    """사용 안내.

    설정값을 하드코딩하지 않고 넘긴다 — 차량 대수나 시간 예산을 바꿨을 때
    안내 문서만 옛날 숫자로 남는 일을 막는다.
    """
    return templates.TemplateResponse(request, "guide.html", {
        "fleet_size": FLEET_SIZE,
        "per_round": VEHICLES_PER_ROUND,
        "capacity": VEHICLE_CAPACITY,
        "speed": VEHICLE_SPEED_KMPH,
        # 실도로 모형이 기본값이 된 뒤(1.26.268)에도 안내는 "25 km/h 직선거리"를
        # 말하고 있었다(1.26.272). 켜짐 여부와 계수를 넘겨 문장이 스위치를 따른다.
        "road_model": USE_ROAD_MODEL,
        # 구간마다 붙는 고정비 — 320.4초를 "5.3분"이 아니라 "5분 20초"로 쓴다(2026-10-06).
        "road_fixed": format_seconds(ROAD_FIXED_SEC_WEEKDAY),
        "road_speed": ROAD_SPEED_KMPH_WEEKDAY,
        "time_budget": TIME_BUDGET_MINUTES,
        "target_z": TARGET_Z,
        "today_day_type": DAY_TYPE_LABELS[resolve_day_type()],
        # 시간대 선택지도 코드에서 읽어 넘긴다 — 안내에 창을 박아 두면
        # 폼과 어긋나는 순간 그대로 거짓말이 된다(tests/test_guide.py).
        "durations": [{"value": d, "label": DURATION_LABELS[d]} for d in DURATIONS],
        "depart_lead": DEPART_LEAD_MINUTES,      # 시간대 자동 결정의 앞당김(2026-10-18)
        # 예상 소요는 **이 서버의 지난 실행에서 뽑는다.** 사람이 적어 두면
        # 조건이 바뀐 뒤에도 남아 거짓말이 된다(옛 안내의 '보통 5~10분'이 그랬다).
        "run_estimate": _run_estimate(),
        "estimate_one": _estimate_minutes(1),
        # 회차당 대수는 작업량이 정한다 — 안내에는 지난 실행의 중앙값을 보여준다.
        "typical_vehicles": _typical_vehicles(),
        # 계획이 쓰는 기준을 안내에 밝힌다 — 코드에만 있으면 현장에서 물어볼 곳이 없다.
        "min_qty": REBAL_MIN_QTY,
        # 실제로 대상을 자르는 것은 문턱이 아니라 이 순위 제한이다(project_config 주석).
        "top_limit": TOP_STATION_LIMIT,
        # 계절 보정 창은 설정값이라 안내에 숫자를 박지 않는다.
        "warmup_days": DEFAULT_WARMUP_DAYS,
        "upper_ratio": TARGET_QTY_UPPER_RATIO,
        # 재고 수집 간격도 설정값이다(`collect_stock`이 같은 값으로 틱을 센다) — 안내에 10을 박지 않는다(2026-12-02 점검).
        "stock_tick_minutes": STOCK_TICK_MINUTES,
    })


def _sheet_name(sheet: dict) -> str:
    """지시서 한 장을 가리키는 이름. 차량이 없는 옛 산출물은 군집 번호로."""
    return str(sheet.get("vehicle_id") or f"군집 {sheet.get('cluster')}")


def _orders_context(run_label: Optional[str], duration: Optional[str],
                    vehicle: Optional[str] = None) -> dict:
    """작업지시서 화면의 공통 재료. 고르지 않으면 가장 최근 경로를 쓴다."""
    targets = store.records(store.plan_targets())
    groups = _run_groups(targets)
    if groups and not run_label:
        # 기본값도 **묶음에서** 고른다 — 실행은 계획 먼저·최신순(1.26.125), 회차는
        # 그 실행의 첫 회차(하루 순서). 예전에는 `targets[0]["duration"]`, 곧 SQL의
        # 문자열 순서라 아래 폴백·실행 칩과 '첫 회차'의 정의가 둘이었다(1.26.283 검토).
        run_label = groups[0]["run_label"]
        if not duration and groups[0]["durations"]:
            duration = groups[0]["durations"][0]["value"]
    elif run_label and not duration:
        # 🔴 **라벨만 받고 회차를 비워 두면 안 된다** (1.26.262). 회차 없이
        #    `vrp_plan`을 읽으면 그 실행의 **모든 회차**가 한 표로 오고,
        #    차량별로 묶는 순간 한 장에 두 회차의 정거장이 이어 붙는다 — 차고지
        #    복귀가 두 번, 이동거리 합은 두 배였다(실측 재현). 칩은 늘 둘을
        #    함께 넘기지만 손으로 고친 주소·옛 즐겨찾기는 그렇지 않다.
        #    그 실행의 첫 회차(하루 순서 — `_run_groups`가 `DURATIONS`로 세운다)로
        #    채운다. 예전에는 '목록에서 처음 나온 것'이었는데, `plan_targets`의 조인
        #    결함으로 목록이 회차순이 아니어서 `brokenmix4-2603`에 `_10_15`가
        #    골라졌다(1.26.283).
        match = next((g for g in groups if g["run_label"] == run_label), None)
        if match and match["durations"]:
            duration = match["durations"][0]["value"]

    # 실행 → 회차 두 단으로 고른다 (1.26.283). 칩이 (실행, 회차)마다 하나라 72개였고
    # (1400px에서 488px — 첫 지시서가 y=1011로 첫 화면 밖), 같은 계획의 회차가
    # 흩어져 있었다. 실험은 **지우지 않고**(1.26.125) 화면이 접어 둔다.
    current_group = next((g for g in groups if g["run_label"] == run_label), None)
    # 접어 둘 묶음은 **종류별로** 나눈다 — 수집(`probe`)에 경로가 있으면 '실험' 줄에
    # 서서 실험이라 불렸다(1.26.283 검토, 점검 기록 4장 "판정할 수 없으면 모른다고
    # 한다"). 이름은 `kind_labels` 한 벌, 순서는 그 사전의 순서다.
    folded = []
    for kind in [k for k in RUN_KIND_LABELS if k != "plan"] + sorted(
            {g["kind"] for g in groups} - set(RUN_KIND_LABELS), key=str):
        members = [g for g in groups if g["kind"] == kind]
        if members:
            folded.append({"kind": kind, "label": RUN_KIND_LABELS.get(kind, str(kind)),
                           "groups": members})

    # 두 표를 여기서 한 번 읽어 지시서·대조가 같이 쓴다(1.26.262).
    frames = orders.load_frames(run_label, duration) if run_label else None
    all_sheets = orders.build(run_label, duration, frames=frames) if run_label else []
    sheets = all_sheets

    # 차량 하나만 보기. 한 회차에 17대가 나가면 지시서가 세로로 39,000px,
    # 휴대폰에서 **47화면**이었다(실측 1.26.107). 기사는 자기 차 한 장만
    # 필요한데 앞의 열여섯 장을 넘겨야 했고, 인쇄도 17장이 통으로 나왔다.
    # 서버에서 거른다 — 스크립트가 없어도 되고, 인쇄가 저절로 한 장이 된다.
    names = [_sheet_name(s) for s in sheets]
    if vehicle:
        sheets = [s for s in sheets if _sheet_name(s) == vehicle]

    # 재고 나이(1.26.439 · 442, EXPERIMENTS 65 · 66장). 출발 직전에 이 종이를 보는 사람에게 *"1시간 30분이
    # 지났으면 다시 세우라"* 고, 이미 출발했으면 다시 세우지 말고 대조만 하라고 알린다. 실행 시각이 아니라 그
    # 계획이 쓴 재고를 받은 시각으로 잰다(`store.stock_age`). 계획이 아닌 실행(실험 · 수집)은 옛 자료를 일부러
    # 다시 돌린 것이라 재지 않는다.
    stock_age = None
    if sheets and current_group and current_group.get("kind") == "plan":
        stock_age = store.stock_age(run_label, now=_clock())

    return {
        # 기본값(`targets[0]`)·시험이 쓰는 평평한 목록 — 칩은 아래 묶음으로 그린다.
        "targets": targets,
        "plan_groups": [g for g in groups if g["kind"] == "plan"],
        # 계획이 아닌 실행 — 종류마다 `{kind, label, groups}` 한 줄. 화면은 접어 둔다.
        "folded_kinds": folded,
        "current_group": current_group,
        "run_label": run_label,
        "duration": duration,
        # 지시서 머리·요약에 찍는 회차 이름. 종이에 `_05_10`이 아니라
        # '05~10시 (출근)'으로 남는다. 모르는 코드는 그대로 둔다.
        "duration_label": DURATION_LABELS.get(duration, duration) if duration else "",
        "sheets": sheets,
        "sheet_names": names,
        # ⚠️ **유효한 값일 때만 넘기면 안 된다.** `vehicle in names`가 아닐
        # 때(오타·재배정으로 번호가 바뀜·옛 QR코드) None으로 떨어뜨리면
        # sheets는 이미 위에서 걸러져 비어 있는데 selected_vehicle만 없어져,
        # 빈 상태가 "'{{ vehicle }}'의 지시서가 없습니다"가 아니라 "경로가
        # 없습니다 — 계획을 끝까지 실행하세요"로 뜬다. 실제로는 그 회차에
        # 지시서가 17장 있는데 계획이 아예 없다고 말하는 것이다(실측 확인).
        # 유효성 검사가 아니라 **그대로 전달**이 맞다 — 화면이 판단한다.
        "selected_vehicle": vehicle,
        "stock_age": stock_age,
        "replan_hours": store.PLAN_REPLAN_HOURS,
        "capacity": VEHICLE_CAPACITY,
        "depot_name": DEPOT_NAME,
        "upper_ratio": TARGET_QTY_UPPER_RATIO,
        "min_qty": REBAL_MIN_QTY,
        # 대조 라우트가 다시 읽지 않게 넘긴다 — 템플릿은 쓰지 않는다.
        "_frames": frames,
        "_all_sheets": all_sheets,
    }


@app.get("/orders")
def orders_page(request: Request, run_label: Optional[str] = None,
                duration: Optional[str] = None, vehicle: Optional[str] = None):
    """차량별 작업지시서 — 현장에 그대로 내보내는 종이."""
    return templates.TemplateResponse(
        request, "orders.html", _orders_context(run_label, duration, vehicle))


@app.get("/orders/live")
def orders_live(request: Request, run_label: Optional[str] = None,
                duration: Optional[str] = None, vehicle: Optional[str] = None):
    """계획 대상 대여소만 타슈 API로 다시 조회해 집행 가능한지 대조한다.

    **사용자가 눌렀을 때만 부른다.** 화면을 열 때마다 외부 API를 때리면
    출발 직전에 정작 필요할 때 제한에 걸릴 수 있다.

    ⚠️ **보던 차량을 그대로 들고 온다**(1.26.146). 예전에는 `vehicle`을 아예
    받지 않아, 한 대만 보던 기사가 '지금 재고와 대조하기'를 누르면 지시서가
    14장으로 되돌아갔다 — 1.26.107이 *"한 회차 17대면 세로 39,000px,
    휴대폰에서 47화면"* 이라며 서버 필터를 넣은 바로 그 자리인데, 뒤에 붙은
    이 화면만 따라가지 않았다.
    """
    context = _orders_context(run_label, duration, vehicle)
    planned = orders.planned_work(context["run_label"], context["duration"],
                                  frames=context["_frames"])

    try:
        if readonly_enabled():
            # 인터넷에 열린 서버: 누를 때마다 부르면 방문자가 타슈 호출 한도를 쓴다 → 60초 공유 캐시
            live, fetched_at = _field_live_stations()
        else:
            live, fetched_at = tashu.fetch_stations(), time.time()
    except tashu.TashuError as err:
        context["live_error"] = str(err)
        return templates.TemplateResponse(request, "orders.html", context)

    # 군집 안에 여유가 없으면 계획 밖의 가까운 대여소를 안내에 더한다(1.26.444). 판정은 그대로다.
    compared = orders.compare_stock(planned, live,
                                    reference=orders.plan_reference(context["run_label"], context["duration"]),
                                    exclude=set(planned["station_id"]) if not planned.empty else set())
    # 현장 앱이 이어 받을 수 있게 받은 재고 표를 남긴다(1.26.421). 지문은 차량으로 좁히기 **전**
    # 전체 계획의 것이어야 현장 앱(`_field_context`)이 낸 지문과 맞는다.
    full = context if not vehicle else _orders_context(context["run_label"], context["duration"])
    _remember_control_check(context["run_label"], context["duration"],
                            mobile_view.plan_fingerprint(full["sheets"], full["sheet_names"]),
                            live, fetched_at)
    live_sheets = orders.build_live(
        context["run_label"], context["duration"], compared,
        sheets=context["_all_sheets"])
    # ⚠️ **대조 지시서에도 같은 필터를 건다.** `build_live()`는 `build()`를
    #    스스로 불러 전 차량을 만들므로, 라우트가 `vehicle`을 받는 것만으로는
    #    화면이 안 좁혀진다 — 실제로 그리는 것은 `sheets`가 아니라 이쪽이다.
    #    거르는 규칙은 `_orders_context()`와 **같은 `_sheet_name()`** 이어야
    #    두 목록이 어긋나지 않는다.
    if vehicle:
        live_sheets = [s for s in live_sheets if _sheet_name(s) == vehicle]
    context["compared_sheets"] = live_sheets
    # 요약도 보고 있는 차량으로 좁힌다(2026-12-02 점검). V08 한 장을 보는데 위 띠가 '대상 87곳 · 집행 불가 7'
    # 이라 그 일곱이 이 차량 것으로 읽혔다(실제는 0곳). 군집으로 가른다. 대조 표의 행이 군집을 갖고 있다.
    if vehicle and not compared.empty and "cluster" in compared:
        compared = compared[compared["cluster"].isin({s["cluster"] for s in live_sheets})]
    context["live_summary"] = orders.summarize(compared)
    context["checked_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(fetched_at))
    return templates.TemplateResponse(request, "orders.html", context)


# ════════ 현장 앱 (/m) — 기사가 폰으로 드는 화면 (1.26.307) ════════
# 관제 화면과 **독립된** 화면 묶음이다 — `base.html`을 상속하지 않고(`m_base.html`),
# 관제 화면의 라우트·템플릿을 건드리지 않는다. 계획은 `/orders`와 같은
# `_orders_context()`로 고른다(기본 실행·회차 규칙이 한 벌). 체크 기록은 이 기기의
# localStorage에만 남고 서버는 모른다(`mobile_view` 머리말). 서버가 기억하는 것은
# '내 차량' 쿠키 하나다 — 그래야 첫 화면의 타일과 경로 안내를 서버가 그 차량으로 그린다.
FIELD_VEHICLE_COOKIE = "pbr_field_vehicle"
# 차량 이름은 `V07` 모양이다. 쿠키에 한글을 넣으면 브라우저마다 다르게 깨지므로 ASCII만
# 받는다 — 차량이 없던 옛 산출물의 '군집 N'은 내 차량으로 고를 수 없고 `?vehicle=`로만 본다.
_FIELD_VEHICLE_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
# 저장 뒤 돌아갈 곳은 현장 앱 안으로만 — 폼 값을 그대로 넘기면 바깥 주소로 튄다.
_FIELD_NEXT_RE = re.compile(r"^/m(?:/[a-z]+)?(?:\?[^#\s]*)?$")
FIELD_TABS = (("today", "/m"), ("route", "/m/route"), ("progress", "/m/progress"), ("me", "/m/me"))


def _field_href(path: str, **params) -> str:
    kept = {k: v for k, v in params.items() if v}
    return path + ("?" + urlencode(kept) if kept else "")


def _field_context(request: Request, run_label: Optional[str], duration: Optional[str],
                   tab: str) -> dict:
    """현장 앱 네 화면의 공통 재료."""
    context = _orders_context(run_label, duration)
    frames = context.pop("_frames")
    context.pop("_all_sheets")
    run_label, duration = context["run_label"], context["duration"]
    plan = mobile_view.build_plan(
        context["sheets"], context["sheet_names"],
        frames["candidates"] if frames else None,
        mobile_view.route_minutes(run_label, duration), duration,
        mobile_view.road_paths(run_label, duration))

    mine = request.cookies.get(FIELD_VEHICLE_COOKIE) or ""
    if not _FIELD_VEHICLE_RE.match(mine):
        mine = ""
    # 스크립트가 읽는 한 벌(`<script type="application/json">`). 체크 기록의 열쇠가
    # (실행, 회차)라 둘을 싣고, 지도 바탕도 여기서 넘긴다(템플릿에 주소를 박지 않는다).
    plan.update({"run_label": run_label, "duration": duration, "mine": mine,
                 "tiles": mobile_view.tile_source()})
    # 관제가 이 계획을 지금 재고와 대조했으면 그 시각을 싣는다(1.26.421). 경로 안내는 열릴 때 그 기록으로
    # 판정을 받아 그리고(`/m/live?source=control`), 오늘 작업은 한 줄로 알린다.
    check = _control_check(run_label, duration, plan.get("fp", ""))
    plan["control_check"] = None if check is None else {
        "checked_at": time.strftime("%H:%M", time.localtime(check["at"])),
        "age_min": int((time.time() - check["at"]) // 60)}
    # 탭은 **주소에 있던** 실행·회차만 싣고 다닌다 — base.html 3단 내비와 같은 방식이다.
    # 고른 값을 늘 박아 두면, 새 계획이 나온 뒤에도 탭을 오가는 동안 옛 계획에 묶인다.
    carried = {k: request.query_params.get(k) for k in ("run_label", "duration")}
    here = request.url.path
    group = context["current_group"]
    context.update({
        "plan": plan,
        "mine": mine,
        "mine_route": next((v for v in plan["vehicles"] if v["id"] == mine), None),
        "tab": tab,
        "tabs": {name: _field_href(path, **carried) for name, path in FIELD_TABS},
        "carried": {k: v for k, v in carried.items() if v},
        "field_durations": [
            {**d, "short": mobile_view.short_name(d["value"]),
             "href": _field_href(here, run_label=run_label, duration=d["value"],
                                 vehicle=request.query_params.get("vehicle"))}
            for d in (group["durations"] if group else [])],
        # 관제 화면으로 가는 길 — 이 계획·회차를 싣는다. 템플릿에서 조립하면 빈 값이
        # 'None'으로 주소에 샌다.
        "links": {
            "orders": _field_href("/orders", run_label=run_label, duration=duration),
            "maps": _field_href("/maps", run_label=run_label, duration=duration),
            "kpi": _field_href("/kpi", run_label=run_label),
            "live": _field_href("/orders/live", run_label=run_label, duration=duration),
        },
        # 차량별 경로 안내. 내 차량은 `?vehicle=` 없이(경로 탭과 같은 주소) 간다.
        "route_links": {
            v["id"]: _field_href("/m/route", **carried,
                                 vehicle=None if v["id"] == mine else v["id"])
            for v in plan["vehicles"]},
        "hm": mobile_view.hours_minutes,
        "hm_parts": mobile_view.hours_minutes_parts,
        "short": mobile_view.short_name,
        "leaflet_js": mobile_view.LEAFLET_JS,
        "leaflet_css": mobile_view.LEAFLET_CSS,
    })
    return context


@app.get("/m")
def field_today(request: Request, run_label: Optional[str] = None,
                duration: Optional[str] = None):
    """현장 앱 — 오늘 작업: 내 차량 요약, 경로 지도, 차량별 경로 목록."""
    return templates.TemplateResponse(
        request, "m_today.html", _field_context(request, run_label, duration, "today"))


@app.get("/m/route")
def field_route(request: Request, run_label: Optional[str] = None,
                duration: Optional[str] = None, vehicle: Optional[str] = None):
    """현장 앱 — 경로 안내: 한 차량의 방문 순서와 도착 체크.

    `?vehicle=`가 있으면 그 차량(남의 경로를 보되 내 차량은 바꾸지 않는다), 없으면 내 차량.
    그 차량이 이 회차에 없으면 비우지 않고 **배정된 차량을 늘어놓는다** — `/orders`의
    `selected_vehicle`과 같은 이유로, 없는 이름을 조용히 버리면 '계획이 없다'로 읽힌다.
    """
    context = _field_context(request, run_label, duration, "route")
    target = vehicle or context["mine"]
    route = next((v for v in context["plan"]["vehicles"] if v["id"] == target), None)
    context["target"] = target
    context["route"] = route
    if route:
        run, dur = context["run_label"], context["duration"]
        context["links"]["orders_vehicle"] = _field_href(
            "/orders", run_label=run, duration=dur, vehicle=route["id"])
        # '지금 재고로 재판정'의 스크립트 없는 길 — 관제 화면의 대조(이 차량만).
        context["links"]["live_vehicle"] = _field_href(
            "/orders/live", run_label=run, duration=dur, vehicle=route["id"])
        first = route["stops"][0] if route["stops"] else None
        # 스크립트가 없어도 첫 대여소로는 안내가 된다(있으면 스크립트가 체크를 따라 고친다).
        context["first_nav"] = mobile_view.nav_url(first) if first else None
    return templates.TemplateResponse(request, "m_route.html", context)


# ── 작업 중 재판정 (현장 앱) ──
# 타슈 API는 한 번에 대여소 전부를 준다. 기사 열댓 명이 비슷한 때 누르면 같은 표를 열댓 번
# 받게 되므로 **60초 동안은 받은 표를 나눠 쓴다**(받은 시각을 화면에 적는다). 관제 화면
# `/orders/live`는 사람이 '다시 조회'를 누른 뜻대로 늘 새로 받는다 — 이 캐시를 쓰지 않는다.
FIELD_LIVE_TTL = 60
_field_live = {"at": 0.0, "frame": None}
_field_live_lock = threading.Lock()


def _field_live_stations():
    """(지금 재고 표, 받은 시각 time.time()). 실패하면 `tashu.TashuError`."""
    with _field_live_lock:
        now = time.time()
        if _field_live["frame"] is not None and now - _field_live["at"] < FIELD_LIVE_TTL:
            return _field_live["frame"], _field_live["at"]
        frame = tashu.fetch_stations(timeout=15)
        _field_live.update(at=now, frame=frame)
        return frame, now


# ── 관제 대조를 현장 앱이 이어 받는다 (1.26.421) ──
# 사용자 요청(2026-11-07): "'지금 재고와 대조하기'를 했으면 현장앱 화면에서도 그게 반영되도록 하자".
# 관제가 `/orders/live`로 대조할 때 받은 재고 표를 (실행, 회차)마다 하나 기억해 두고, 현장 앱 경로 안내가
# 열릴 때 그 표로 판정해 보여 준다(`/m/live?source=control`). 타슈 API를 다시 부르지 않는다. 판정 규칙은
# 기사가 누르는 재판정과 같고, 이 기기의 완료 체크도 그대로 반영한다(남은 곳만 판정 · 적재를 이어 셈).
# - 계획 지문이 다르면(같은 라벨로 다시 돌린 계획) 쓰지 않는다: 방문 번호가 바뀌어 판정이 엉뚱한 곳에 붙는다.
# - 서버 메모리에만 둔다. 재고는 몇 시간이면 낡는 값이라 디스크에 남길 만하지 않고, 서버를 다시 띄우면
#   사라진다. CONTROL_CHECK_TTL이 지나면 보이지 않는다(한 회차는 길어야 5시간이다).
CONTROL_CHECK_TTL = 6 * 3600
_control_checks: dict = {}
_control_lock = threading.Lock()


def _remember_control_check(run_label: str, duration: str, fp: str, frame, fetched_at: float) -> None:
    """대조 때 받은 재고 표를 (실행, 회차)마다 하나 기억한다. **넣을 때 TTL이 지난 항목을 지운다.**

    예전에는 쌓기만 했다(2026-12-02 점검). 읽을 때(`_control_check`)만 TTL을 보고 지우지는 않아서,
    서버를 오래 띄워 두면 (실행, 회차)마다 타슈 전체 표(대여소 수백 행의 DataFrame)가 메모리에 남았다."""
    if not run_label or not duration:
        return
    with _control_lock:
        now = time.time()
        for key in [k for k, v in _control_checks.items() if now - v["at"] > CONTROL_CHECK_TTL]:
            del _control_checks[key]
        _control_checks[(run_label, duration)] = {"frame": frame, "at": fetched_at, "fp": fp}


def _control_check(run_label: Optional[str], duration: Optional[str], fp: str) -> Optional[dict]:
    """그 계획(지문까지 같은)을 관제가 대조한 기록. 없거나 낡았으면 None."""
    with _control_lock:
        check = _control_checks.get((run_label, duration))
    if not check or check["fp"] != fp or time.time() - check["at"] > CONTROL_CHECK_TTL:
        return None
    return check


@app.get("/m/live")
def field_live(request: Request, run_label: Optional[str] = None,
               duration: Optional[str] = None, vehicle: Optional[str] = None,
               done: str = "", fp: str = "", source: str = ""):
    """현장 앱 — **작업 중에** 남은 방문지를 지금 재고로 다시 판정한다(JSON).

    `source=control`이면 타슈 API를 부르지 않고 관제가 `/orders/live`로 대조할 때 받은 재고 표로
    판정한다(1.26.421, 경로 안내가 열릴 때 스크립트가 부른다). 그 기록이 없으면 404 `{"none": true}`.

    `/orders/live`(관제 화면, 출발 전 대조)와 같은 판정 규칙(`orders.compare_stock`)을 쓰되 둘을
    더한다 — 끝낸 방문지(`done=1,2,5`, 이 기기의 체크)는 빼고, 남은 방문지를 순서대로 걸으며
    적재를 이어 센다(`orders.rejudge_route`). **기사가 눌렀을 때만 부른다** — 화면을 열 때
    부르지 않는다(`/orders/live`와 같은 이유).

    `fp`(화면이 든 계획 지문)가 지금 계획과 다르면 판정하지 않는다 — 같은 라벨로 다시 돌린
    계획은 방문 번호가 바뀌어, 옛 화면의 3번에 새 계획 3번의 판정이 붙는다.
    """
    context = _orders_context(run_label, duration)
    sheets, names = context["sheets"], context["sheet_names"]
    target = vehicle or request.cookies.get(FIELD_VEHICLE_COOKIE) or ""
    sheet = next((s for s, n in zip(sheets, names) if n == target), None)
    if sheet is None:
        return JSONResponse({"ok": False, "error": "이 회차에 이 차량의 경로가 없습니다."},
                            status_code=404)
    current_fp = mobile_view.plan_fingerprint(sheets, names)
    if fp and fp != current_fp:
        return JSONResponse({"ok": False, "error": "계획이 바뀌었습니다. 화면을 새로 고친 뒤 다시 판정하세요."},
                            status_code=409)
    # isdecimal이다 — isdigit은 위첨자 '²'도 참으로 보는데 int('²')는 ValueError라 500이 났다.
    finished = {int(x) for x in done.split(",") if x.strip().isdecimal()}

    if source == "control":
        check = _control_check(context["run_label"], context["duration"], current_fp)
        if check is None:
            return JSONResponse({"ok": False, "none": True,
                                 "error": "이 계획을 관제에서 대조한 기록이 없습니다."}, status_code=404)
        live, fetched_at = check["frame"], check["at"]
    else:
        try:
            live, fetched_at = _field_live_stations()
        except tashu.TashuError as err:
            return JSONResponse({"ok": False, "error": str(err)}, status_code=502)

    planned = orders.planned_work(context["run_label"], context["duration"],
                                  frames=context["_frames"])
    # 계획 밖 안내(1.26.444)는 끝낸 곳까지 포함한 **회차 계획 전체**를 빼고 찾는다 — 끝낸 수거지를 '계획 밖'이라 하지 않게.
    in_plan = set(planned["station_id"]) if not planned.empty else set()
    planned = orders.without_done(planned, sheet["stops"], finished)
    judged = orders.rejudge_route(sheet["stops"], orders.compare_stock(
        planned, live, reference=orders.plan_reference(context["run_label"], context["duration"]),
        exclude=in_plan), finished)
    return JSONResponse({
        "ok": True,
        "source": "control" if source == "control" else "field",
        "vehicle": target,
        "checked_at": time.strftime("%H:%M:%S", time.localtime(fetched_at)),
        "age_sec": int(time.time() - fetched_at),
        "done": sorted(finished),
        "stops": judged,
        "summary": orders.summarize_route(judged),
    })


@app.get("/m/progress")
def field_progress(request: Request, run_label: Optional[str] = None,
                   duration: Optional[str] = None):
    """현장 앱 — 진행 현황: 이 기기의 체크로 센 진행률과 그 회차의 계획 지표."""
    context = _field_context(request, run_label, duration, "progress")
    context["kpi"] = mobile_view.plan_kpi(context["run_label"], context["duration"])
    return templates.TemplateResponse(request, "m_progress.html", context)


@app.get("/m/me")
def field_me(request: Request, run_label: Optional[str] = None,
             duration: Optional[str] = None, saved: Optional[str] = None):
    """현장 앱 — 내 정보: 내 차량 고르기, 적재 현황, 메모, 계획 고르기, 관제 화면으로."""
    context = _field_context(request, run_label, duration, "me")
    # 고를 수 있는 차량 = 차량 마스터(조회 경로라 `ensure_fleet` — pbr-pipeline 함정 6)
    # ∪ 이 회차에 나간 차량. 이 회차에 안 나간 차도 내 차로 고를 수 있어야 한다 —
    # 로테이션으로 쉬는 회차가 있다.
    workload = store.vehicle_workload()
    fleet = set(workload["vehicle_id"].astype(str)) if not workload.empty else set()
    fleet |= {v["id"] for v in context["plan"]["vehicles"]}
    context["fleet"] = sorted(v for v in fleet if _FIELD_VEHICLE_RE.match(v))
    context["capacity"] = VEHICLE_CAPACITY
    context["saved"] = saved == "1"
    context["next_url"] = _field_href("/m/me", **context["carried"])
    return templates.TemplateResponse(request, "m_me.html", context)


@app.post("/m/vehicle")
def field_set_vehicle(vehicle: str = Form(""), next_url: str = Form("/m/me", alias="next")):
    """내 차량을 이 기기에 저장한다(쿠키). 빈 값이면 지운다."""
    vehicle = vehicle.strip()
    if vehicle and not _FIELD_VEHICLE_RE.match(vehicle):
        raise HTTPException(status_code=400,
                            detail="차량 이름은 영문·숫자·밑줄·붙임표 24자까지입니다(예: V07).")
    target = next_url if _FIELD_NEXT_RE.match(next_url or "") else "/m/me"
    if target.startswith("/m/me"):
        target += ("&" if "?" in target else "?") + "saved=1"
    response = RedirectResponse(target, status_code=303)
    if vehicle:
        response.set_cookie(FIELD_VEHICLE_COOKIE, vehicle, max_age=400 * 24 * 3600,
                            path="/m", samesite="lax")
    else:
        response.delete_cookie(FIELD_VEHICLE_COOKIE, path="/m")
    return response


def _file_scope(groups: list, run_label: Optional[str],
                duration: Optional[str]) -> dict:
    """`/maps`·`/data`를 한 실행(과 회차)으로 좁힌다 — 파일 이름의 `({now})` 꼬리로 (1.26.284).

    예전에는 둘 다 인자를 받지 않았다. `/maps`는 분류마다 파일 수정 시각이 가장 늦은 한 장을
    '가장 최근'으로 띄워, 최신 계획(경로 지도 0장)을 보던 사람에게 하루 전 **다른 계획**의
    경로를 보여 줬다(실측). `/data`는 CSV 536개를 분류당 5건씩 쪽으로 나눠 한 실행의 회차별
    파일이 흩어져 있었다. 목록 스캔은 그대로(`catalog.list_*()` — 파일 서빙은 여전히
    `safe_resolve()`만 거친다) 두고 그 결과를 거른다. 순수요는 실행이 아니라 기간으로
    붙으므로 그 실행의 `runs.period`로 맞춘다. 라벨을 모르면 짐작하지 않는다.
    """
    runs = store.run_labels()
    labels = runs["run_label"].astype(str).tolist() if not runs.empty else []
    if not run_label:
        return {"groups": _tag_rounds(catalog.tag_runs(groups, labels), None),
                "selected_run": None, "selected_duration": None, "known_run": True}
    period = None
    if not runs.empty and "period" in runs:
        hit = runs.loc[runs["run_label"] == run_label, "period"]
        if len(hit) and pd.notna(hit.iloc[0]):
            period = str(hit.iloc[0])
    return {
        "groups": _tag_rounds(catalog.for_run(groups, run_label, labels,
                                              duration=duration or None, period=period), run_label),
        "selected_run": run_label,
        "selected_duration": duration or None,
        # DB에 기록된 실행인가 — 아니면 '그런 실행이 없습니다'라고 먼저 말한다.
        "known_run": run_label in set(labels),
    }


def _tag_rounds(groups: list, run_label: Optional[str]) -> list:
    """파일마다 회차 코드(`round`)와 읽히는 이름(`round_label`, '05~10시 (출근)')을 단다.

    `/maps` · `/data` 목록이 `clusterd_map_20_05 (…).html`처럼 파일 이름만 보여 줘, 다른 화면이 부르는
    회차 이름과 맞대 보려면 코드를 머릿속으로 바꿔야 했다(2026-12-02 점검). 실행은 고른 것, 없으면
    `tag_runs()`가 단 그 파일의 실행이다. 회차가 없는 파일(스냅샷 · 순수요)은 None이다.
    """
    for group in groups:
        for entry in group.get("entries", []):
            owner = run_label or entry.get("run_label")
            code = catalog.round_of(entry["name"], owner) if owner else None
            entry["round"] = code
            entry["round_label"] = DURATION_LABELS.get(code, code) if code else None
    return groups


@app.get("/maps")
def maps_page(request: Request, run_label: Optional[str] = None,
              duration: Optional[str] = None):
    context = _file_scope(catalog.list_maps(), run_label, duration)
    # 구별 불균형 완화 (1.26.316) — 실행을 골랐을 때만. 회차를 안 골랐으면 그 실행의 첫 회차로
    # 센다(회차마다 계획이 따로라 회차를 더하면 뜻이 없다). 회차 단추는 고른 회차를 바꾼다.
    district = None
    if run_label and context["known_run"]:
        rounds = district_view.run_durations(run_label)
        if rounds:
            pick = duration if duration in rounds else rounds[0]
            found = district_view.summary(run_label, pick)
            if found:
                district = dict(found, duration=pick, durations=rounds,
                                svg=district_view.map_svg(found["rows"]))
    context["district"] = district
    # 미리보기 지도도 **같은 회차**로 (2026-12-02 점검). 실행을 고르고 회차를 안 고르면 구별 표는
    # 첫 회차(출근)인데, 지도 세 장은 분류마다 수정 시각이 가장 늦은 것이라 군집 · 불균형은 옛 야간,
    # 경로는 낮이 떴다. 한 화면에 회차 셋이 섞였다. 회차 이름은 `_tag_rounds()`가 달고, 구별 표의 회차가
    # 있으면 그 지도를 앞세운다(없는 분류는 전처럼 가장 최근 것).
    focus = district["duration"] if district else duration
    for group in context["groups"]:
        matched = [e for e in group["entries"] if focus and e["round"] == focus]
        group["preview"] = (matched or group["entries"] or [None])[0]
    return templates.TemplateResponse(request, "maps.html", context)


@app.get("/data")
def data_page(request: Request, run_label: Optional[str] = None,
              duration: Optional[str] = None):
    return templates.TemplateResponse(
        request, "data.html", _file_scope(catalog.list_csvs(), run_label, duration))


@app.get("/collect")
def collect_page(request: Request):
    """재고 수집 현황. **읽기만 한다** — 타슈 API를 부르지 않는다.

    `stock_history`는 이 프로젝트의 유일한 실측인데 확인하는 길이 터미널뿐이라
    수집이 두 번 조용히 멈췄다(1.26.103·1.26.140).

    열람 전용(클라우드 데모)이면 **올린 시점의 사본**이라고 밝힌다 — 그 서버에는 작업 스케줄러가 없어
    창이 기본값(09~17시)으로 떨어지고, 사본이 멈춰 있으니 멈춤 경보가 뜬다(CLOUD_DEPLOY.md 점검 ②).
    """
    return templates.TemplateResponse(request, "collect.html",
                                      collect_view.context(readonly=readonly_enabled()))


@app.get("/upcoming")
def upcoming_page(request: Request, hours: int = 1):
    """다음 회차 예상 — 1 · 3시간 뒤 계획에서 수거 · 배송 대상이 될 대여소 (1.26.319, EXPERIMENTS 46장).

    **읽기만 한다** — 재고는 수집기가 쌓은 마지막 틱이고 타슈 API를 부르지 않는다. 계획도 바꾸지 않는다.
    """
    return templates.TemplateResponse(request, "upcoming.html", upcoming_view.context(hours))


@app.get("/kpi")
def kpi_page(request: Request, run_label: Optional[str] = None):
    """실행별 성과 지표와 실행 간 비교 (docs/분석/KPI.md)."""
    # 전체를 한 번 읽고 고른 실행은 여기서 거른다 (1.26.284). 증감의 비교 대상은 **필터와
    # 상관없이 전체에서** 고른다 — 예전에는 `store.kpi(run_label=…)`로 읽어 행이 그 실행
    # 뿐이라, 칩으로 한 실행을 고르면 증감이 통째로 사라졌다.
    all_rows = store.kpi()
    # 실행 순서는 `store.kpi()`가 표를 세우며 이미 셌다 — 여기서 한 번만 꺼내 `comparable_previous`·`trends`에 넘긴다.
    # 예전에는 이 화면 하나가 `kpi_run_order()`를 4번 다시 셌다(그때마다 `runs`를 읽었다, 2026-12-02 점검).
    all_order = store.kpi_run_labels(all_rows)
    rows = all_rows
    if run_label and not all_rows.empty and "run_label" in all_rows:
        rows = all_rows[all_rows["run_label"] == run_label].reset_index(drop=True)
    # 실행 이력은 한 번 읽어 비교 조건과 '기록된 실행인가'에 함께 쓴다(1.26.284 검토).
    runs_all = store.run_labels()
    known_labels = set(runs_all["run_label"].astype(str)) if not runs_all.empty else set()

    latest = None
    previous = None
    baseline = None
    if not rows.empty:
        # 라벨 사전순이 아니라 **기록 시각순**이다 — `store.kpi_run_order` 한 벌(`_kpi_labels_newest_first`와 같다).
        present = set(rows["run_label"])
        labels = [label for label in all_order if label in present]
        latest = rows[rows["run_label"] == labels[0]]
        # 🔴 '직전'은 **같은 조건**의 앞선 실행이다 (1.26.284). 예전에는 labels[1] — 기록
        #    시각만 보고 골라, 휴일 계획을 평일 계획과 견줘 *"시간 예산 준수 ▼18%"* 를 붉게
        #    띄웠다(실측). 종류·요일 구분·회차 구성이 같은 것만 짝짓고, 없으면 증감을
        #    비우고 까닭을 말한다 — `kpi_view.comparable_previous`.
        baseline = kpi_view.comparable_previous(all_rows, runs_all, labels[0], order=all_order)
        if baseline["label"]:
            previous = all_rows[all_rows["run_label"] == baseline["label"]]

    def headline(frame, column, weight=None):
        """회차별 값을 하나로 요약한다(가중평균 또는 합계)."""
        if frame is None or frame.empty or frame[column].isna().all():
            return None
        if weight is None:
            return float(frame[column].sum())
        # /kpi와 같은 함수다 — 따로 적어 두었을 때 NULL 회차의 편향(1.26.271)이
        # 두 곳에 같이 있었고, 가중치 합 0에서는 답까지 달랐다.
        return kpi_view.weighted_mean(frame, column, weight)

    stockout = None
    if latest is not None and "stockout_hours_before" in latest \
            and not latest["stockout_hours_before"].isna().all():
        before = headline(latest, "stockout_hours_before", "stations")
        after = headline(latest, "stockout_hours_after", "stations")
        if before is not None and after is not None:
            # 🔴 타일의 ▲▼는 **직전 대비**다 (1.26.284). 예전에는 이 자리에 같은 실행 안의 재배치
            #    전후 차이(`before - after`)를 초록 ▼로 찍었다 — 히어로가 *"증감은 직전 X 대비"* 라고
            #    말한 바로 아래에서 같은 모양이 다른 뜻이었다(실측 '▼ 1.25', 직전 대비 실제는 약
            #    0.12). 전후 차이는 부제로 옮겨 첫 화면과 같은 비율(`stockout_cut_pct`)로 적고,
            #    ▲▼는 다른 타일과 같은 비교 대상으로만 낸다. 결품은 낮을수록 좋다(`lower_is_better`).
            prev_after = (headline(previous, "stockout_hours_after", "stations")
                          if previous is not None and "stockout_hours_after" in previous else None)
            stockout = {"before": before, "after": after,
                        "cut_pct": kpi_view.stockout_cut_pct(before, after),
                        "delta": (after - prev_after) if prev_after is not None else None,
                        # 방향은 `kpi_view.TRENDS` 한 벌에서 읽는다 — 템플릿에 박지 않는다.
                        "lower_is_better": kpi_view.lower_is_better("stockout_hours_after")}

    cards = []
    if latest is not None:
        # 헤드라인에는 **계획이 잘했는지를 재는 값**만 둔다.
        # '목표 도달 비율'은 1.19.7에서 내렸다 — 계획량이 `Q·tanh(격차/Q)`로 눌려
        # 격차가 8대만 넘어도 도달이 구조적으로 불가능하다. 실행을 아무리 잘해도
        # 오르지 않는 값을 헤드라인에 두면 화면이 거짓말을 한다(docs/분석/KPI.md).
        # 그 자리에 두었던 '한 번에 닿는 범위'도 1.26.358에 내렸다 — 계획 **전** 격차가
        # 적재 용량 안인 대여소 비율이라 계획과 상관없는 **일감의 크기**인데, 타일의 ▲▼ 색이
        # 수요가 쉬워진 것을 '계획이 나아졌다'로 읽혔다. 표의 참고 열(격차 옆)에 남는다.
        # 타일마다 용어 설명을 함께 넘긴다(수정안 32번). 아래 표의 머리글과
        # **같은 문구**를 쓴다 — 두 곳이 갈리면 같은 지표를 다르게 설명하게 된다.
        for label, column, weight, fmt, tip in [
            ("평균 개선률", "avg_improvement_rate", "stations", "pct",
             "목표 재고까지 모자란 양을 몇 % 메웠는지입니다."),
            # 단위는 '대/km'다(`Σ improvement / 총 이동거리`) — 예전 설명 *"오른 개선률"* 은 틀렸다.
            ("km당 개선", "improvement_per_km", "total_distance_km", "num",
             "1km 움직여 줄인 불균형 대수입니다."),
            # 분모는 회차가 아니라 **차량(군집)** 이다 — `(군집별 소요시간 ≤ 예산).mean()`.
            ("자체 목표 준수", "time_budget_met", "clusters", "pct",
             "자체 목표 안에 작업을 끝낸 차량의 비율입니다."),
        ]:
            now_value = headline(latest, column, weight)
            before = headline(previous, column, weight) if previous is not None else None
            cards.append({
                "label": label,
                "value": now_value,
                "delta": (now_value - before) if (now_value is not None and before is not None) else None,
                "fmt": fmt,
                "tip": tip,
                # 증감 색의 방향 — `kpi_view.TRENDS` 한 벌에서 읽는다(1.26.284 검토). 처음에는
                # 여기 `False`, 결품 타일은 템플릿에 `true`를 박아 방향을 두 곳이 쥐었다.
                "lower_is_better": kpi_view.lower_is_better(column),
            })

    # ── 그래프 (docs/구현/DESIGN.md '그래프') ──
    # SVG 문자열을 만들어 넘긴다. 라이브러리를 넣지 않고, 색은 CSS 변수를 상속한다.
    trends = []
    for series in kpi_view.trends(rows, order=labels if latest is not None else None):
        trends.append({
            "title": series["title"],
            "hint": series["hint"],
            "svg": charts.line(series["labels"], series["values"],
                               title=series["title"], unit=series["unit"],
                               lower_is_better=series["lower_is_better"],
                               # 시간 길이(최장 작업)는 "3시간 7분 6초"로 — 소수 분을 쓰지 않는다(2026-10-06)
                               fmt=format_minutes if series["unit"] == "분" else None),
            "table": list(zip(series["labels"], series["values"])),
            "unit": series["unit"],
        })

    cost = kpi_view.cost_benefit(rows)
    # 640×260 — 카드 폭을 다 채우면 1400px 화면에서 490px 높이였다(1.26.316 사용자: 줄여라).
    # 높이를 줄이고 화면 폭은 `.viz-compact`가 720px로 묶는다.
    cost_svg = charts.scatter(cost["points"], x_key="x", y_key="y",
                              x_label="총 이동거리 (km)", y_label=cost["y_label"],
                              height=260)

    forecast = kpi_view.forecast_accuracy()
    for series in forecast["series"]:
        series["svg"] = charts.line(series["labels"], series["values"],
                                    title=series["title"], unit=series["unit"],
                                    lower_is_better=True)
        # 표 보기용 쌍은 파이썬에서 만든다 — Jinja에는 zip 필터가 없다.
        series["table"] = list(zip(series["labels"], series["values"]))

    heat = kpi_view.demand_heatmap(latest_period())
    heat_svg = charts.heatmap(heat["rows"], heat["cols"], heat["matrix"], unit="대")
    heat_legend = charts.scale_legend(heat["scale"], "대")

    return templates.TemplateResponse(request, "kpi.html", {
        "rows": store.records(rows),
        "cards": cards,
        "stockout": stockout,
        "calibration": store.stockout_calibration(),
        "trends": trends,
        # 추세 카드 격자의 열 수, 마지막 줄에 한 장만 남지 않게(`kpi_view.grid_columns`).
        "trend_cols": kpi_view.grid_columns(len(trends)),
        "cost": cost, "cost_svg": cost_svg,
        "heat": heat, "heat_svg": heat_svg, "heat_legend": heat_legend,
        "forecast": forecast,
        "capacity": VEHICLE_CAPACITY,
        "latest_label": latest["run_label"].iloc[0] if latest is not None else None,
        "previous_label": previous["run_label"].iloc[0] if previous is not None else None,
        # 비교 조건과 짝이 없을 때의 까닭 — 히어로가 '같은 조건(휴일 · 운영 계획 · 회차 4개)'을
        # 밝히고, 없으면 왜 비었는지 말한다(`kpi_view.comparable_previous`, 1.26.284).
        "baseline": baseline,
        # 실행이 둘 이상이어야 추세를 그린다 — 비었을 때 까닭을 가르는 데 쓴다(1.26.284).
        "runs_total": int(all_rows["run_label"].nunique()) if not all_rows.empty else 0,
        "selected_run": run_label,
        # DB에 기록된 실행인가 — 오타 라벨에 '계획이 아닌 실행이거나…'라고 까닭을 짐작하지 않고
        # '기록된 실행이 아닙니다'라고 먼저 말한다(`/maps`·`/data`의 `_file_scope`와 같은 판정, 1.26.284 검토).
        "known_run": (run_label in known_labels) if run_label else True,
        # 계획이 아닌 실행(도로 수집 등)은 필터에서 뺀다 — 눌러도
        # 빈 표만 나오는 칩이었다(1.26.107).
        "runs": store.records(store.plan_runs()),
    })


@app.get("/api/kpi")
def api_kpi(run_label: Optional[str] = None, duration: Optional[str] = None):
    """실행별 성과 지표. run_label·duration으로 좁힐 수 있다."""
    rows = store.kpi(run_label=run_label, duration=duration)
    return JSONResponse({
        "run_label": run_label,
        "duration": duration,
        "count": len(rows),
        "rows": store.records(rows),
    })


def _row_budgets(frame: pd.DataFrame, limits: dict) -> pd.Series:
    """배정 행마다 그 회차가 계획될 때의 시간 예산(분) — 기록이 없으면 지금 상수 (1.26.273).

    `/vehicles`의 예산 타일·알림과 배정 이력 표의 붉은 행이 **같은 값**을 쓴다(1.26.284 검토).
    `limits`는 `store.time_budgets()` — `(run_label, duration) → 분`.
    """
    empty = pd.Series(index=frame.index, dtype=object)
    keys = zip(frame.get("run_label", empty), frame.get("duration", empty))
    return pd.Series([limits.get((str(r), str(d)), TIME_BUDGET_MINUTES) for r, d in keys],
                     index=frame.index, dtype=float)


@app.get("/vehicles")
def vehicles_page(request: Request, run_label: Optional[str] = None, page: int = 1,
                  vehicle_id: Optional[str] = None):
    """차량별 누적 작업량과 회차 배정 이력 (docs/구현/FLEET.md).

    `vehicle_id`는 **배정 이력과 그 요약(예산 타일·붉은 경고)만** 좁힌다(1.26.284) — 누적
    표의 '이력'이 원자료 JSON으로만 가서, V01 한 대의 45건이 20쪽에 흩어져 있어도 화면 안에서
    차량 하나의 이력을 볼 길이 없었다. 누적 표·막대·출동 타일은 '전체 실행 합계'라 밝혀 둔
    자리라 좁히지 않는다(`run_label`과 같은 규칙). 거르기는 `/api/vehicles/assignments`와 같은
    `store.vehicle_assignments(vehicle_id=…)`다(화면과 API는 같은 계산).
    """
    workload = store.vehicle_workload()

    # 배정 이력은 실행을 거듭할수록 무한히 쌓인다. 한 쪽만 읽고 나머지는
    # 쪽으로 닿게 한다 — 상세는 아래 '쪽 나눔' 주석.
    assignments_total = store.vehicle_assignment_count(vehicle_id=vehicle_id,
                                                       run_label=run_label)
    pages = max(1, -(-assignments_total // ASSIGNMENTS_PER_PAGE))   # 올림
    page = min(max(1, page), pages)
    assignments = store.vehicle_assignments(
        vehicle_id=vehicle_id, run_label=run_label, limit=ASSIGNMENTS_PER_PAGE,
        offset=(page - 1) * ASSIGNMENTS_PER_PAGE)

    # ⚠️ 최소·최대·차이는 **출동한 차량끼리** 잰다. 한 번도 안 나간 차량의
    #    0분을 섞으면 "가장 적게 일한 차량 0분"이 되어 차이가 곧 최대값이 된다
    #    — 로테이션이 고른지를 묻는 자리에서 답이 "안 나간 차가 있다"로 바뀐다.
    #    그것은 바로 옆 '출동한 차량' 타일이 이미 말하고 있다.
    balance = None
    if not workload.empty and workload["rounds"].sum() > 0:
        worked = workload[workload["rounds"] > 0]
        balance = {
            "used": len(worked),
            "idle": int((workload["rounds"] == 0).sum()),
            "min_minutes": float(worked["minutes"].min()),
            "max_minutes": float(worked["minutes"].max()),
            "gap_minutes": round(float(worked["minutes"].max() - worked["minutes"].min()), 1),
        }

    # 시간 예산 준수율 — 회차 단위로 본다(차량 누적이 아니라 한 번의 작업 기준).
    #
    # 🔴 **한 쪽이 아니라 전체를 센다**(1.26.146). 예전에는 바로 위에서 읽은
    #    `assignments`(한 쪽, 50건)로 셌는데, 화면은 그 값을 *"전체 실행"* 이라
    #    밝히고 있었다. 실측: 전체 86회차 중 9건 초과인데 1쪽은 "50회차 중
    #    45회차 · 5건 초과", 2쪽은 "36회차 중 32회차 · 4건 초과"라 답했고
    #    준수율도 90% → 89%로 흔들렸다. 바로 옆 두 타일(`balance`)은 전체를
    #    쓰므로, 한 줄에 선 타일 셋의 기준이 서로 달랐다. 1.26.116이 이 표에
    #    쪽 나눔을 넣을 때 요약 타일을 함께 옮기지 않은 자리다.
    #
    # ⚠️ 쪽 나눔은 **표**를 위한 것이지 요약을 위한 것이 아니다. 요약은 늘
    #    전체를 봐야 하므로 여기서 한 번 더 읽는다(limit 없이).
    budget = None
    all_assignments = store.vehicle_assignments(vehicle_id=vehicle_id, run_label=run_label)
    # 예산은 실행마다 바뀔 수 있다(`kpi_summary.time_budget_minutes`). 상수 하나로
    # 과거 회차 전부를 재면 그때 예산이 달랐던 실행이 틀리게 판정된다 — 그 회차가
    # 계획될 때의 예산으로 재고, 기록이 없는 옛 회차만 지금 상수로 본다(1.26.273).
    # 🔴 표의 붉은 행도 **같은 예산**으로 가른다(1.26.284 검토). 타일·알림은 실행별 예산으로
    #    세고 표는 상수(`time_budget`)로 칠해, 예산이 상수보다 작은 실행에서는 알림이 *"1건이
    #    넘었습니다 · 아래 붉은 행입니다"* 라는데 붉은 행이 0개였다 — `/kpi` 표의 ⚠가 이 화면으로
    #    보내게 되면서 사람이 바로 부딪혔다. 표의 쪽에도 행별 예산(`budget_minutes`)을 싣는다.
    limits = store.time_budgets() if not all_assignments.empty else {}
    if not assignments.empty:
        assignments = assignments.assign(
            budget_minutes=_row_budgets(assignments, limits).to_numpy())
    if not all_assignments.empty:
        per_row = _row_budgets(all_assignments, limits)
        within = int((all_assignments["minutes"] <= per_row).sum())
        distinct = sorted(set(per_row.tolist()))
        budget = {
            # 예산이 하나뿐이면 **그 값**을 적는다 — 예전에는 늘 상수를 적어, 실행 하나를
            # 고른 화면에서 예산 90분 실행을 *"120분 안에 완료"* 라고 불렀다(1.26.284 검토).
            "limit": distinct[0] if len(distinct) == 1 else TIME_BUDGET_MINUTES,
            "limits": distinct,   # 둘 이상이면 화면이 "각 실행의 예산"이라 말한다
            "within": within,
            "total": len(all_assignments),
            "rate": round(within / len(all_assignments) * 100),
            "over": len(all_assignments) - within,
        }

    # 보유 대수는 실행마다 바뀔 수 있으므로(웹 실행 폼의 '차량 대수') 설정 상수가
    # 아니라 DB의 운용 가능 차량 수를 보여준다.
    fleet_size = len(workload) if not workload.empty else FLEET_SIZE

    # 표만으로는 어느 차량에 일이 몰렸는지 행을 다 읽어야 보인다 — 누적 시간
    # 기준 내림차순 막대로 형평성을 한눈에 보여준다(가장 몰린 차량이 위).
    #
    # 표도 같은 순서로 준다. DB는 vehicle_id 순으로 주지만(db.vehicle_workload),
    # 표는 화면에서 위 8행만 펴 두므로(data-row-limit) ID 순이면 v01~v08이라는
    # 아무 뜻 없는 여덟 대가 펴진다. 막대와 순서를 맞추면 위에서 본 그 차량이
    # 표에서도 위에 있다.
    sorted_wl = workload.sort_values("minutes", ascending=False) \
        if not workload.empty else workload

    # balance와 같은 조건이다 — 아직 한 번도 안 나간 새 설치라면 21대가 전부
    # 0분짜리 막대가 되어 아무 뜻이 없다.
    #
    # 🔴 0 기준 막대(`charts.hbar`)로 그렸더니 **21개가 전부 같아 보였다**
    #    (1.26.107). 값이 339~402분이라 폭이 16%뿐이라서, 1000px를 쓰고도
    #    바로 위 타일의 "차이 63.1분"보다 못 알려 줬다. 묻는 것이 *"얼마인가"*
    #    가 아니라 *"고른가"* 라면 기준은 0이 아니라 **고른 상태(평균)** 다.
    #
    # ⚠️ 기준선의 평균에서 **한 번도 안 나간 차량은 뺀다.** `vehicle_workload`는
    #    출동한 적 없는 차량도 0분으로 함께 준다(그래서 바로 위 타일이 "한 번도
    #    나가지 않은 차량 N대"를 셀 수 있다). 그 0을 평균에 넣으면 기준선이
    #    통째로 내려앉아 **일한 차량이 전부 평균 위**로 그려진다 — 21대 중
    #    4대가 놀고 17대가 340분씩이면 기준이 275.2분이 되고 17대가 모두
    #    `+64.8분`이다. "누구에게 몰렸나"에 "일한 사람은 다 평균 이상"이라고
    #    답하는 그림이라 뜻이 없다. 막대는 21대를 다 그리되(0분도 사실이다)
    #    기준만 일한 차량 쪽으로 옮긴다.
    workload_svg = None
    if balance:
        worked_minutes = sorted_wl.loc[sorted_wl["rounds"] > 0, "minutes"]
        workload_svg = charts.deviation_hbar(
            sorted_wl["vehicle_id"].tolist(), sorted_wl["minutes"].tolist(),
            title="차량별 누적 작업 시간: 출동한 차량 평균과의 차이", unit="분",
            fmt=format_minutes,              # "+64.8분" → "+1시간 4분 48초"(2026-10-06)
            baseline=float(worked_minutes.mean()),
            baseline_label="출동한 차량 평균",
            # 줄 높이 25 → 16 (1.26.316 사용자: "위아래로 너무 길다") — 21대가 1400px 화면에서
            # 약 900px이던 것을 380px 남짓으로. 폭은 `.viz-compact`가 720px로 묶는다.
            width=720, bar_h=11, gap=5)

    return templates.TemplateResponse(request, "vehicles.html", {
        "fleet_size": fleet_size,
        "per_round": min(VEHICLES_PER_ROUND, fleet_size),
        "time_budget": TIME_BUDGET_MINUTES,
        "workload": store.records(sorted_wl),
        "workload_svg": workload_svg,
        "assignments": store.records(assignments),
        "assignments_total": assignments_total,
        "page": page,
        "pages": pages,
        "per_page": ASSIGNMENTS_PER_PAGE,
        "balance": balance,
        "budget": budget,
        "selected_run": run_label,
        "selected_vehicle": vehicle_id,
        # 쪽 넘기기·실행 칩이 **두 조건을 함께** 싣는다(1.26.284). 템플릿에서 문자열을 이어
        # 붙이지 않고 여기서 인코딩한다 — `quote(safe="")`로 공백·`&`·`#`이 든 값도 한 값이다.
        "page_base": "/vehicles?" + "".join(
            f"{key}={quote(str(value), safe='')}&"
            for key, value in (("run_label", run_label), ("vehicle_id", vehicle_id)) if value),
        "keep_vehicle": f"vehicle_id={quote(vehicle_id, safe='')}" if vehicle_id else "",
        # 계획이 아닌 실행(도로 수집 등)은 필터에서 뺀다 — 눌러도
        # 빈 표만 나오는 칩이었다(1.26.107).
        "runs": store.records(store.plan_runs()),
    })


@app.get("/api/vehicles")
def api_vehicles():
    """차량별 누적 작업량."""
    workload = store.vehicle_workload()
    fleet_size = len(workload) if not workload.empty else FLEET_SIZE
    return JSONResponse({
        "fleet_size": fleet_size,          # DB의 운용 가능 대수(실행마다 바뀔 수 있음)
        "configured_fleet_size": FLEET_SIZE,   # 웹 프로세스의 설정값(폼 기본값)
        "vehicles_per_round": min(VEHICLES_PER_ROUND, fleet_size),
        "count": len(workload),
        "rows": store.records(workload),
    })


@app.get("/api/vehicles/assignments")
def api_vehicle_assignments(vehicle_id: Optional[str] = None,
                            run_label: Optional[str] = None):
    """회차별 차량 배정 이력. vehicle_id·run_label로 좁힐 수 있다."""
    history = store.vehicle_assignments(vehicle_id=vehicle_id, run_label=run_label)
    return JSONResponse({
        "vehicle_id": vehicle_id,
        "run_label": run_label,
        "count": len(history),
        "rows": store.records(history),
    })


@app.get("/view/{relpath:path}")
def view_map(request: Request, relpath: str):
    """지도 HTML을 대시보드 안(iframe)에서 열람한다."""
    target = catalog.safe_resolve(relpath)
    if target is None or target.suffix.lower() != ".html":
        raise HTTPException(status_code=404, detail="열람할 수 없는 파일입니다.")
    return templates.TemplateResponse(request, "view.html", {
        "name": target.name,
        "relpath": relpath,
    })


def _count_csv_rows(path: Path) -> int:
    """헤더를 뺀 데이터 행 수를 센다.

    전체를 파싱하지 않고 개행만 세므로 큰 파일에서도 가볍다.
    (필드 안에 줄바꿈이 든 CSV는 과다 계산되지만 파이프라인 산출물에는 없다.)
    """
    newlines, last = 0, b""
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            newlines += chunk.count(b"\n")
            last = chunk[-1:]
    # 끝 개행이 없는 파일은 마지막 줄이 세어지지 않았다 — pandas 산출물에는
    # 늘 있지만 /preview는 원천 CSV도 받는다(1.26.263 · 고침 1.26.271).
    if last not in (b"\n", b""):
        newlines += 1
    return max(0, newlines - 1)


@app.get("/preview/{relpath:path}")
def preview_csv(request: Request, relpath: str):
    target = catalog.safe_resolve(relpath)
    if target is None or target.suffix.lower() != ".csv":
        raise HTTPException(status_code=404, detail="미리볼 수 없는 파일입니다.")

    # 미리보기는 앞부분만 필요하므로 전체를 읽지 않는다.
    max_rows = 200
    note = ""
    try:
        try:
            df = pd.read_csv(target, encoding="utf-8", nrows=max_rows)
        except UnicodeDecodeError:
            # 🔴 `data/` 아래에는 산출물(UTF-8)만 있는 것이 아니다 (1.26.263).
            #    원천 대여이력 같은 외부 파일은 cp949이고, `/preview`는 `data/`
            #    아래 `.csv`면 무엇이든 받으므로 그런 파일을 열면 **500**이었다.
            #    한글 윈도우 인코딩으로 한 번 더 읽고, 그 사실을 화면에 적는다.
            df = pd.read_csv(target, encoding="cp949", nrows=max_rows)
            note = "이 파일은 UTF-8이 아니라 cp949(한글 윈도우) 인코딩입니다."
    except pd.errors.EmptyDataError:
        # 🔴 **빈 CSV는 화면이 500으로 죽을 이유가 아니다** (1.26.188).
        #    파이프라인은 빈 산출물을 낼 수 있고(한쪽 후보만 있는 시간대)
        #    그게 정상이다. 그런데 미리보기는 헤더조차 없는 파일에서
        #    EmptyDataError로 터져 **화면 전체가 500**이 됐다.
        #    같은 부류를 ilp(1.26.185)·vrp·step4와 함께 쓸었다.
        df = pd.DataFrame()
    except (pd.errors.ParserError, UnicodeDecodeError) as err:
        # 표로 읽을 수 없는 파일은 그렇다고 말한다 — 내려받기는 그대로 된다.
        raise HTTPException(
            status_code=400,
            detail=f"표로 읽을 수 없는 파일입니다 ({type(err).__name__}). "
                   "내려받아 직접 여세요.") from err
    total_rows = _count_csv_rows(target)
    # 빈 칸은 빈 칸으로 — pandas 기본은 `NaN`이라 대여소 정보의 빈 열이
    # 글자 그대로 "NaN"으로 찍혔다(1.26.263, 실측 세 파일).
    table_html = (df.to_html(classes="preview-table", index=False, border=0, na_rep="")
                  if len(df.columns) else "<p>내용이 없는 파일입니다.</p>")

    return templates.TemplateResponse(request, "preview.html", {
        "name": target.name,
        "relpath": relpath,
        "total_rows": total_rows,
        "shown_rows": len(df),
        "table_html": table_html,
        "note": note,
    })


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """아이콘이 없으므로 404 로그를 남기지 않고 조용히 응답한다."""
    return Response(status_code=204)


# 좁은 틀에서 범례를 줄이는 스타일. 지도 HTML을 내보낼 때 </head> 앞에 끼운다(1.26.406).
# 사용자(11-04): *"모바일 화면에서는 범례를 훨씬 더 작게 해줘"*. 폰 폭 지도에서 범례가 지도의 1/3을 덮었다.
# ⚠️ 그린 파일(`mapviz.legend_html`)을 고치지 않고 여기서 끼우는 이유: mapviz.py를 고치면 지문이 바뀌어
#    이미 그린 지도가 전부 '낡음'이 되고, 다시 그리기 전까지 반영되지 않는다(경로 지도는 TMAP 한도도 쓴다).
# ⚠️ 판정이 `[data-narrow]`가 아니라 `@media`인 이유: 이 문서는 iframe 안이라 바깥의 data-narrow가 닿지 않고,
#    범례가 맞춰야 할 것은 화면 모드가 아니라 **지도 틀의 실제 폭**이다(/maps 미리보기 · 새 창 · 크게 보기 모두).
#    세 지도의 범례는 모두 왼쪽 아래(`legend_html`의 기본 position)라 그 모서리를 기준으로 줄인다.
NARROW_LEGEND_STYLE = (
    '<style data-pbr-narrow-legend>'
    '@media (max-width: 560px) {'
    f'  [{mapviz.STAMP_ATTR}] {{ transform: scale(.5); transform-origin: left bottom;'
    '    left: 8px !important; bottom: 8px !important; }'
    '}'
    '</style>'
)


@app.get("/files/{relpath:path}")
def serve_file(relpath: str):
    """data/ 아래의 지도 HTML·CSV를 서빙한다 (지도는 브라우저에서 바로 열림).

    지도 HTML에는 좁은 틀용 범례 스타일(`NARROW_LEGEND_STYLE`)을 끼워 보낸다. 파일은 그대로 둔다."""
    target = catalog.safe_resolve(relpath)
    if target is None:
        raise HTTPException(status_code=404, detail="파일을 찾을 수 없습니다.")
    if target.suffix.lower() == ".html":
        text = target.read_text(encoding="utf-8", errors="replace")
        if "</head>" in text:
            text = text.replace("</head>", NARROW_LEGEND_STYLE + "</head>", 1)
        return HTMLResponse(text)
    return FileResponse(target)


# ---------------- JSON API ----------------

@app.get("/api/runs/{job_id}")
def api_run_status(job_id: str):
    """웹 작업 하나의 상태. 진행 화면이 3초마다 이걸 받아 부분만 고쳐 그린다.

    예전에는 상태 다섯 칸만 주고 화면은 `<meta refresh>`로 통째로 다시
    그렸다(1.26.265 전). 통째로 그리면 로그를 읽던 자리가 매번 위로 튀고,
    화면을 소리로 듣는 사람에게는 문서를 처음부터 다시 읽는 일이다. 단계·
    로그 꼬리·걸린 시간까지 함께 주어 화면이 바뀐 칸만 고치게 한다.
    """
    job = jobs.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="해당 실행 이력이 없습니다.")
    return {
        "id": job.id,
        "status": job.status,
        "status_label": JOB_STATUS_LABELS.get(job.status, job.status),
        "is_running": job.is_running,
        "returncode": job.returncode,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "args": job.args,
        **_run_view(job),
    }


def _load_or_404(table: str, run_label: Optional[str], duration: Optional[str]):
    """산출물을 읽고, 없으면 404. (DB만 본다 — CSV 폴백은 1.26.165에 없어졌다)"""
    frame, source = store.load(table, run_label=run_label, duration=duration)
    if frame.empty:
        # `?duration=`만 주면 **최신 실행 하나**에서 그 회차를 찾는다(`db.load_frame`). 최신 실행에 그 회차가
        # 없을 뿐인데 "파이프라인을 먼저 실행하세요"라고 답해, 이미 실행된 저장소에서 틀린 안내였다
        # (2026-12-02 점검). 동작은 그대로이고 문구만 사실대로 한다: 이 표가 최신 실행에는 있을 때만.
        if run_label is None and duration:
            latest, _ = store.load(table)
            if not latest.empty:
                latest_label = (str(latest["run_label"].iloc[0])
                                if "run_label" in latest.columns else "최신 실행")
                raise HTTPException(
                    status_code=404,
                    detail=f"최신 실행({latest_label})에는 '{duration}' 회차의 '{table}' 산출물이 없습니다. "
                           "다른 실행의 그 회차를 보려면 run_label을 함께 지정하세요"
                           "(예: ?run_label=<실행 이름>&duration=" + duration + "). "
                           "실행 목록은 /api/pipeline-runs에 있습니다.",
                )
        raise HTTPException(
            status_code=404,
            detail=f"'{table}' 산출물이 없습니다. 파이프라인을 먼저 실행하세요."
                   + (f" (run_label={run_label})" if run_label else ""),
        )
    return frame, source


def _text(value) -> str:
    """결측(None/NaN)은 빈 문자열로. `JSONResponse`는 NaN을 거절해 500이 된다(1.26.271)."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    return str(value)


def _int(value, default=0) -> int:
    """결측이 섞여도 API가 500으로 죽지 않게 한다(1.26.165까지는 CSV 폴백이 원인이었다)."""
    try:
        if pd.isna(value):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _envelope(frame: pd.DataFrame, source: str, run_label: Optional[str],
              duration: Optional[str]) -> dict:
    """레코드 목록에 어느 실행분인지·어디서 읽었는지를 함께 담는다."""
    label = run_label
    if label is None and "run_label" in frame.columns and not frame.empty:
        label = frame["run_label"].iloc[0]
    return {
        "run_label": label,
        "duration": duration,
        "source": source,          # db | none
        "count": len(frame),
        "rows": store.records(frame),
    }


@app.get("/api/pipeline-runs")
def api_pipeline_runs(run_label: Optional[str] = None):
    """DB에 기록된 파이프라인 실행 이력 — 최신순(`runs.created_at`, `store.run_labels()`).

    1.26.283 전까지 이 docstring은 *"최신순"* 이라 적었지만 실제로는 라벨 사전
    역순이었다(`db.list_runs`). 종류로 묶지 않는다 — `/run` '저장된 실행'과 같은 순서다.

    각 행의 `durations`는 경로가 있는 회차 목록(하루 순서)이다 — `duration`은 `runs`에
    남은 첫 회차 하나뿐이다. `/run` '저장된 실행'의 시간대 칸과 같은
    `store.saved_runs()`를 쓴다(화면과 API는 같은 계산, 1.26.283).

    웹에서 띄운 작업 상태를 보는 /api/runs/{job_id}와는 다른 개념이다.
    이쪽은 산출물이 어느 실행(run_label)에 속하는지를 다룬다.

    `run_label`을 주면 그 실행의 행만 준다: `/run` '저장된 실행'에서 수집(`roadprobe-*`) 행은
    지표 · 지시서 · 지도가 비어 있어 이 JSON 링크만 남기는데, 다른 JSON(`/api/stations` 등)은
    수집 실행에 404라 갈 곳이 없었다. 없는 이름이면 빈 목록(`count` 0)이다.
    """
    runs = store.saved_runs()
    if run_label and not runs.empty:
        runs = runs[runs["run_label"] == run_label]
    return JSONResponse({"count": len(runs), "rows": store.records(runs)})


@app.get("/api/stations")
def api_stations(run_label: Optional[str] = None, duration: Optional[str] = None):
    """Pick/Drop 후보를 GeoJSON FeatureCollection으로 반환한다.

    run_label을 주면 그 실행분을, 생략하면 최신 실행분을 돌려준다.
    """
    df, source = _load_or_404("pick_drop", run_label, duration)

    features = []
    for _, row in df.iterrows():
        rebal = _int(row["rebal_qty"])
        # 좌표가 없으면 geometry를 null로 둔다(GeoJSON이 허용한다). NaN을
        # 그대로 넣으면 JSON 직렬화(allow_nan=False)에서 500이 났다(1.26.262).
        lat, lon = row.get("lat"), row.get("lon")
        geometry = None
        if lat is not None and lon is not None and not (pd.isna(lat) or pd.isna(lon)):
            geometry = {"type": "Point", "coordinates": [float(lon), float(lat)]}
        features.append({
            "type": "Feature",
            "geometry": geometry,
            "properties": {
                "station_id": row["station_id"],
                "station_name": _text(row.get("station_name")),
                "rebal_qty": rebal,
                "type": "drop" if rebal > 0 else "pick",
                "cluster": _int(row.get("cluster")),
                "stock": _int(row.get("stock")),
            },
        })

    label = run_label
    if label is None and "run_label" in df.columns and not df.empty:
        label = df["run_label"].iloc[0]

    return JSONResponse({
        "type": "FeatureCollection",
        "run_label": label,
        "source": source,
        "features": features,
    })


@app.get("/api/plans/ilp")
def api_ilp_plan(run_label: Optional[str] = None, duration: Optional[str] = None):
    df, source = _load_or_404("ilp_plan", run_label, duration)
    return JSONResponse(_envelope(df, source, run_label, duration))


@app.get("/api/plans/vrp")
def api_vrp_plan(run_label: Optional[str] = None, duration: Optional[str] = None):
    df, source = _load_or_404("vrp_plan", run_label, duration)
    return JSONResponse(_envelope(df, source, run_label, duration))


@app.get("/api/metrics")
def api_metrics(run_label: Optional[str] = None, duration: Optional[str] = None):
    df, source = _load_or_404("metrics", run_label, duration)
    return JSONResponse(_envelope(df, source, run_label, duration))


@app.get("/api/route-summary")
def api_route_summary(run_label: Optional[str] = None, duration: Optional[str] = None):
    """클러스터별 총 이동거리·운행시간 (step4 산출)."""
    df, source = _load_or_404("route_summary", run_label, duration)
    return JSONResponse(_envelope(df, source, run_label, duration))

