"""파이프라인 스모크 테스트 (step0 → step1 → step2 → step4).

합성 데이터로 전 단계를 실제 실행해 산출물의 존재와 스키마를 확인한다.
API 키가 필요한 step0/tashu_api.py와 step3/main.py(TMAP)는 제외한다.
(모든 step 폴더는 1.26.168부터 `pipeline/` 아래에 있다.)

실데이터를 건드리지 않도록 실행마다 고유한 now/period 라벨을 쓰고, 산출물과 DB는
임시 `PBR_DATA_ROOT` · `PBR_DB_PATH`에만 쌓는다 — 그래서 끝나고 치울 것이 없다(1.26.188).
"""
import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from project_config import PP_ROOT, PROJECT_ROOT

DURATION = "_05_10"
LABEL = f"smoketest-{os.getpid()}"

# 실행 순서 = 데이터 의존 순서
STAGES = [
    Path("pipeline/step0_collect") / "extract_parking_lot.py",
    Path("pipeline/step0_collect") / "api_to_info.py",
    Path("pipeline/step0_collect") / "raw_to_net.py",
    Path("pipeline/step0_collect") / "calculate_target_qty.py",
    Path("pipeline/step1_cluster") / "top_st_clustering.py",
    Path("pipeline/step1_cluster") / "st_visualization.py",
    Path("pipeline/step2_optimize") / "ilp.py",
    Path("pipeline/step2_optimize") / "vrp.py",
    Path("pipeline/step4_metrics") / "imbalance.py",
]


# 🔴 **산출물 뿌리는 `pipeline_run`이 임시 경로로 갈아끼운다** (1.26.188).
# 그전에는 이 모듈의 시험이 **진짜 `data/pp_data`에 산출물을 쌓았다** — 실패하면
# 그대로 남아 실제로 잔여물 63개를 치운 적이 있다(1.26.124). 기본값을 진짜
# 경로로 두는 것은 픽스처 없이 `_out()`을 부르는 실수가 있으면 드러나게 하려는
# 것이다(그런 호출자는 지금 없다).
_PP_ROOT: Path = PP_ROOT


def _out(relative: str) -> Path:
    return _PP_ROOT / relative.format(label=LABEL, duration=DURATION)


@pytest.fixture(scope="module")
def smoke_db(tmp_path_factory):
    """이중 기록이 실제 DB(data/bike_system.db)를 오염시키지 않도록 별도 파일을 쓴다."""
    return tmp_path_factory.mktemp("db") / "smoke.db"


@pytest.fixture(scope="module")
def pipeline_run(tmp_path_factory, smoke_db):
    """합성 데이터를 만들고 파이프라인을 한 번 실행한다.

    🔴 **산출물은 진짜 `data/`가 아니라 임시 경로에 쌓인다** (1.26.188).
    예전에는 `PBR_DB_PATH`만 격리하고 `PBR_DATA_ROOT`는 두지 않아 이 시험이
    사용자의 `data/pp_data`에 파일을 만들었고, 실패하면 그대로 남았다.

    ⚠️ **그때 댄 이유는 이제 낡았다** — *"스텝 스크립트는 경로를 `DATA_ROOT`로
    직접 조립해서 임시 경로로 돌릴 수도 없다."* 1.26.141이 44곳을 `DATA_ROOT`
    기준으로 바꿨고, `test_CSV를_전부_지워도_DB만으로_다시_돈다`가
    `PBR_DATA_ROOT`만으로 파이프라인을 완주시켜 **실증했다**(1.26.185).
    """
    global _PP_ROOT
    raw_path = tmp_path_factory.mktemp("raw") / "합성_대여이력.csv"
    data_root = tmp_path_factory.mktemp("data")
    _PP_ROOT = data_root / "pp_data"

    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
               PBR_DATA_ROOT=str(data_root), PBR_DB_PATH=str(smoke_db))

    # 합성 데이터도 하위 프로세스로 만든다 — `generate()`를 여기서 부르면
    # import 시점에 굳은 `DATA_ROOT`(=진짜 `data/`)에 대여소 파일이 쓰인다.
    지음 = subprocess.run(
        [sys.executable, "tools/make_sample_data.py",
         "--now", LABEL, "--period", LABEL, "--stations", "70",
         "--days", "12", "--rentals-per-day", "500", "--raw-file", str(raw_path)],
        cwd=PROJECT_ROOT, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    if 지음.returncode != 0:
        pytest.fail("합성 데이터 생성 실패:" + 지음.stdout + 지음.stderr)

    results = []

    # 예전에는 여기서 `try/finally`로 **진짜 `data/`에 남은 잔여물**을 치웠다.
    # 이제 산출물이 임시 경로에만 쌓이므로 치울 것이 없다 — pytest가 tmp를
    # 알아서 걷는다. **치우는 것보다 애초에 안 만드는 것이 낫다.**
    for script in STAGES:
        completed = subprocess.run(
            [sys.executable, str(script),
             "--now", LABEL, "--period", LABEL,
             "--duration", DURATION, "--raw-file", str(raw_path)],
            cwd=PROJECT_ROOT, env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        results.append((script, completed))
        if completed.returncode != 0:
            pytest.fail(
                f"{script} 실패 (exit {completed.returncode})\n"
                f"--- stdout ---\n{completed.stdout[-2000:]}\n"
                f"--- stderr ---\n{completed.stderr[-2000:]}"
            )

    yield results


def test_all_stages_succeed(pipeline_run):
    assert len(pipeline_run) == len(STAGES)
    assert all(c.returncode == 0 for _, c in pipeline_run)


@pytest.mark.parametrize("relative", [
    "대여소별 주차대수/대여소별_주차대수 ({label}).csv",
    "대여소 정보/st_info ({label}).csv",
    "순수요/st_net_daily ({label}).csv",
    "재배치 정보/rebal_qty{duration} ({label}).csv",
    "ILP/후보/top{duration} ({label}).csv",
    "ILP/visualization/clusterd_map{duration} ({label}).html",
    "ILP/ILP_plan{duration} ({label}).csv",
    "VRP/VRP_plan{duration} ({label}).csv",
    "성능 지표/verification{duration} ({label}).csv",
    "성능 지표/route_summary{duration} ({label}).csv",
    "성능 지표/visualization/imbalance_map{duration} ({label}).html",
])
def test_output_exists(pipeline_run, relative):
    path = _out(relative)
    assert path.is_file(), f"산출물 없음: {path}"
    assert path.stat().st_size > 0, f"산출물이 비어 있음: {path}"


def test_pick_drop_candidates_schema(pipeline_run):
    """step1 후보 파일에 다음 단계가 요구하는 컬럼과 Pick·Drop이 모두 있다."""
    df = pd.read_csv(_out("ILP/후보/top{duration} ({label}).csv"), encoding="utf-8")
    for col in ["station_id", "lat", "lon", "rebal_qty", "cluster", "stock", "target_qty"]:
        assert col in df.columns, f"{col} 컬럼 없음"
    assert (df["rebal_qty"] < 0).any(), "Pick 대상이 없다"
    assert (df["rebal_qty"] > 0).any(), "Drop 대상이 없다"
    assert df["station_id"].is_unique


def test_ilp_plan_respects_supply(pipeline_run):
    """ILP 이동량이 Pick 대여소의 공급 가능량을 넘지 않는다."""
    top = pd.read_csv(_out("ILP/후보/top{duration} ({label}).csv"), encoding="utf-8")
    plan = pd.read_csv(_out("ILP/ILP_plan{duration} ({label}).csv"), encoding="utf-8")
    assert not plan.empty and (plan["qty"] > 0).all()

    supply = (-top.set_index("station_id")["rebal_qty"].clip(upper=0))
    moved = plan.groupby("pick_station_id")["qty"].sum()
    for station_id, qty in moved.items():
        assert qty <= supply[station_id], f"{station_id} 공급량 초과: {qty} > {supply[station_id]}"


def test_vrp_plan_has_time_columns(pipeline_run):
    """1.2.0에서 추가한 거리·시간 컬럼이 실제로 채워진다(step4 경로요약의 입력)."""
    df = pd.read_csv(_out("VRP/VRP_plan{duration} ({label}).csv"), encoding="utf-8")
    for col in ["cluster", "from_id", "to_id", "action", "qty",
                "distance_km", "travel_sec", "work_sec", "cum_sec"]:
        assert col in df.columns, f"{col} 컬럼 없음"
    assert set(df["action"]) <= {"pick", "drop", "return"}
    assert (df["cum_sec"] >= 0).all()


def test_vrp_assigns_real_vehicles(pipeline_run, smoke_db):
    """클러스터마다 실제 차량이 배정되고 기록된다 (docs/구현/FLEET.md)."""
    import db

    plan = pd.read_csv(_out("VRP/VRP_plan{duration} ({label}).csv"), encoding="utf-8")
    assert "vehicle_id" in plan.columns
    assert plan["vehicle_id"].notna().all(), "배정되지 않은 구간이 있다"

    # 클러스터 1개 = 차량 1대 (중복 배정 금지)
    pairs = plan[["cluster", "vehicle_id"]].drop_duplicates()
    assert pairs["cluster"].is_unique
    assert pairs["vehicle_id"].is_unique

    with db.session(smoke_db) as conn:
        history = db.assignment_history(conn, run_label=LABEL)
        assert len(history) == plan["cluster"].nunique()
        assert (history["minutes"] > 0).all()
        assert (history["bikes"] > 0).all()

        workload = db.vehicle_workload(conn)
        assert (workload["rounds"] > 0).sum() == len(history)


def test_assigned_bikes_match_ilp_plan(pipeline_run, smoke_db):
    """기록된 '처리 대수'가 실제로 옮긴 자전거 수와 같아야 한다.

    pick과 drop의 qty를 모두 더하면 한 대를 두 번 세어 2배가 된다(과거 결함).
    ILP 계획 대수가 정답이다.
    """
    import db

    ilp_total = pd.read_csv(
        _out("ILP/ILP_plan{duration} ({label}).csv"), encoding="utf-8")["qty"].sum()

    with db.session(smoke_db) as conn:
        assigned_total = db.assignment_history(conn, run_label=LABEL)["bikes"].sum()

    assert assigned_total == ilp_total, \
        f"배정 기록 {assigned_total}대 vs ILP 계획 {ilp_total}대"


def test_route_summary_schema(pipeline_run):
    df = pd.read_csv(_out("성능 지표/route_summary{duration} ({label}).csv"), encoding="utf-8")
    for col in ["cluster", "방문수", "처리대수", "총이동거리_km", "총소요시간_분"]:
        assert col in df.columns, f"{col} 컬럼 없음"
    assert (df["총이동거리_km"] > 0).all()


def test_improvement_is_positive(pipeline_run):
    """재배치가 불균형을 실제로 줄인다(개선량 음수 없음)."""
    df = pd.read_csv(_out("성능 지표/verification{duration} ({label}).csv"), encoding="utf-8")
    assert (df["improvement"] >= 0).all()
    assert df["improvement_rate"].mean() > 0


@pytest.mark.parametrize("table", [
    "parking_lot", "station_info", "net_demand", "rebalance_plan",
    "pick_drop", "ilp_plan", "vrp_plan", "metrics", "route_summary",
])
def test_stages_write_to_database(pipeline_run, smoke_db, table):
    """각 단계가 CSV와 함께 DB에도 기록한다 (DB_PLAN 2단계 이중 기록).

    tashu_api(station_stock)는 API 키가 필요해 이 테스트 범위 밖이다.
    """
    import db

    with db.session(smoke_db) as conn:
        stored = db.load_frame(conn, table)
        assert not stored.empty, f"{table} 테이블이 비어 있다(이중 기록 누락)"


def test_database_matches_csv(pipeline_run, smoke_db):
    """이중 기록된 DB 내용이 CSV와 일치한다."""
    import db

    checks = [
        ("pick_drop", "ILP/후보/top{duration} ({label}).csv"),
        ("ilp_plan", "ILP/ILP_plan{duration} ({label}).csv"),
        ("vrp_plan", "VRP/VRP_plan{duration} ({label}).csv"),
        ("metrics", "성능 지표/verification{duration} ({label}).csv"),
        ("route_summary", "성능 지표/route_summary{duration} ({label}).csv"),
    ]
    with db.session(smoke_db) as conn:
        for table, relative in checks:
            csv_rows = len(pd.read_csv(_out(relative), encoding="utf-8"))
            stored = db.load_frame(conn, table, run_label=LABEL, duration=DURATION)
            assert len(stored) == csv_rows, f"{table}: DB {len(stored)}행 vs CSV {csv_rows}행"
            assert set(stored["run_label"]) == {LABEL}


def test_kpi_summary_written(pipeline_run, smoke_db):
    """step4가 실행 지표를 kpi_summary에 한 줄로 기록한다 (docs/분석/KPI.md)."""
    import db

    with db.session(smoke_db) as conn:
        rows = db.load_kpi(conn, run_label=LABEL, duration=DURATION)

    assert len(rows) == 1, "실행 1건 = 1행이어야 한다"
    row = rows.iloc[0]

    for column in ["stations", "clusters", "vehicles_used", "bikes_moved",
                   "avg_improvement_rate", "target_met_ratio",
                   "total_distance_km", "max_cluster_minutes",
                   "time_budget_met", "improvement_per_km"]:
        assert pd.notna(row[column]), f"{column}이 비어 있다"

    assert 0 <= row["avg_improvement_rate"] <= 1
    assert 0 <= row["time_budget_met"] <= 1
    assert row["total_distance_km"] > 0

    # 결품 시뮬레이션 (KPI.md 4단계) — 재배치 후가 전보다 나빠지면 안 된다
    assert pd.notna(row["stockout_hours_before"]), "결품 시뮬레이션이 실행되지 않았다"
    assert row["stockout_hours_after"] <= row["stockout_hours_before"] + 1e-9

    # 다른 산출물과 숫자가 맞아야 한다
    plan = pd.read_csv(_out("VRP/VRP_plan{duration} ({label}).csv"), encoding="utf-8")
    picked = plan[plan["action"] == "pick"].groupby("cluster")["qty"].sum()
    dropped = plan[plan["action"] == "drop"].groupby("cluster")["qty"].sum()
    assert picked.equals(dropped), "예산을 걸지 않은 계획은 군집마다 실은 것과 내린 것이 같다"
    assert row["bikes_moved"] == picked.sum()
    assert row["clusters"] == plan["cluster"].nunique()


def test_run_registry_populated(pipeline_run, smoke_db):
    """실행 라벨이 runs 테이블에 기록되고, 라벨 생략 조회가 최신을 찾는다."""
    import db

    with db.session(smoke_db) as conn:
        assert db.list_runs(conn)["run_label"].tolist() == [LABEL]
        assert db.latest_label(conn, "metrics") == LABEL
        assert not db.load_frame(conn, "metrics").empty      # 웹 API가 쓸 경로


def test_csv_to_db_tool_imports_outputs(pipeline_run, tmp_path, monkeypatch):
    """CSV → DB 적재 도구도 같은 결과를 낸다(이관 검증·복구 경로).

    파이프라인이 방금 만든 CSV를 적재하므로 컬럼이 하나라도 어긋나면 여기서 잡힌다.
    """
    import db
    import tools.csv_to_db as csv_to_db
    from tools.csv_to_db import import_outputs

    # 이 도구는 자기 모듈의 `PP_ROOT`(=진짜 `data/`)를 본다. 픽스처가 산출물을
    # 임시 경로로 옮겼으므로(1.26.188) 그쪽을 보게 한다.
    monkeypatch.setattr(csv_to_db, "PP_ROOT", _PP_ROOT)

    with db.session(tmp_path / "imported.db") as conn:
        loaded = import_outputs(conn, now=LABEL, period=LABEL, durations=[DURATION])

        assert {"station_info", "parking_lot", "net_demand",
                f"rebalance_plan{DURATION}", f"pick_drop{DURATION}",
                f"ilp_plan{DURATION}", f"vrp_plan{DURATION}",
                f"metrics{DURATION}", f"route_summary{DURATION}"} <= set(loaded)
        assert all(rows > 0 for rows in loaded.values())

        csv_rows = len(pd.read_csv(_out("ILP/후보/top{duration} ({label}).csv"), encoding="utf-8"))
        assert len(db.load_frame(conn, "pick_drop", run_label=LABEL)) == csv_rows

# ---------------------------------------------------------------- --skip-api

def test_skip_api_inherits_the_latest_snapshot(tmp_path, monkeypatch):
    """`--skip-api`는 **가장 최근 실행의 재고를 물려받는다.**

    API 수집이 만드는 세 파일은 실행 라벨마다 따로다. 그래서 예전에는 `--skip-api`를
    켠 채 **새 실행 이름**을 쓰면 파일이 없어 다음 단계가 바로 멈췄다 — 웹 폼의
    "API 수집 생략"도 같았다.
    """
    import project_config
    import run_pipeline

    monkeypatch.setattr(project_config, "PP_ROOT", tmp_path)
    for subdir, name in project_config.API_SNAPSHOTS:
        folder = tmp_path / subdir
        folder.mkdir(parents=True)
        (folder / name.format(now="어제")).write_text("x", encoding="utf-8")

    assert project_config.snapshot_labels() == ("어제",)
    assert run_pipeline.inherit_snapshot("오늘") == 3

    for path in project_config.snapshot_paths("오늘"):
        assert path.exists(), f"{path.name}을 물려받지 못했다"

    # 이미 다 있으면 아무것도 하지 않는다(덮어쓰지 않는다).
    assert run_pipeline.inherit_snapshot("오늘") == 0


def test_skip_api_refuses_when_there_is_nothing_to_inherit(tmp_path, monkeypatch):
    """물려받을 것이 없으면 **시작 전에** 멈춘다 — 한참 뒤에 파일 없다고 죽지 않는다."""
    import project_config
    import run_pipeline

    monkeypatch.setattr(project_config, "PP_ROOT", tmp_path)
    assert run_pipeline.inherit_snapshot("오늘") == -1


def test_snapshot_labels_skips_half_finished_runs(tmp_path, monkeypatch):
    """세 파일이 다 있는 라벨만 후보다.

    반쯤 있는 라벨을 물려받으면 그 다음 단계에서 멈춘다 — 그러면 고친 의미가 없다.
    """
    import project_config

    monkeypatch.setattr(project_config, "PP_ROOT", tmp_path)
    for index, (subdir, name) in enumerate(project_config.API_SNAPSHOTS):
        folder = tmp_path / subdir
        folder.mkdir(parents=True)
        (folder / name.format(now="온전한")).write_text("x", encoding="utf-8")
        if index == 0:      # 첫 파일만 있는 라벨
            (folder / name.format(now="반쪽")).write_text("x", encoding="utf-8")

    assert project_config.snapshot_labels() == ("온전한",)


def _스냅샷_세_파일(root, label, content, mtime):
    """그 라벨의 재고 스냅샷 세 파일을 **내용과 수정 시각을 정해** 만든다."""
    import project_config

    for subdir, name in project_config.API_SNAPSHOTS:
        path = root / subdir / name.format(now=label)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        os.utime(path, (mtime, mtime))


def test_skip_api는_시험이_남긴_합성_재고를_물려받지_않는다(tmp_path, monkeypatch):
    """🔴 가장 최근 스냅샷이라도 **시험이 남긴 합성 재고**면 물려받지 않는다 (1.26.218).

    회사환경에서 `snapshot_labels()` 1순위가 `smoketest-20236`(대여소 70곳 —
    `대여소1` …)이었다. 고장수거 로드맵 D-1 명령을 그대로 돌렸다면 합성 재고로
    계획했을 것이고, 로그에 물려받은 라벨이 한 줄 찍힐 뿐 결과 표로는 모른다.
    """
    import project_config
    import run_pipeline

    monkeypatch.setattr(project_config, "PP_ROOT", tmp_path)
    _스냅샷_세_파일(tmp_path, "2026-09-01 18", "진짜", 1_000_000)
    _스냅샷_세_파일(tmp_path, "smoketest-20236", "합성", 2_000_000)

    # 전제: 파일 시각으로만 고르면 합성 쪽이 1순위다 — 이게 깨지면 시험이 공허하다.
    assert project_config.snapshot_labels()[0] == "smoketest-20236"

    assert run_pipeline.inherit_snapshot("오늘") == 3
    for path in project_config.snapshot_paths("오늘"):
        assert path.read_text(encoding="utf-8") == "진짜", f"{path.name}: 합성 재고를 물려받았다"


def test_skip_api는_계획_실행일_때만_계획을_최근_실험보다_먼저_고른다(tmp_path, monkeypatch):
    """**계획으로 선언된 실행**(웹 실행 폼의 *API 수집 생략*)이면 더 최근의 실험을
    제치고 계획을 고른다 (1.26.218).

    🔴 반대쪽도 같이 지킨다 — **선언이 없거나 실험이면 예전처럼 최근 순서다.**
    격자 실험이 `sweep-10`을 받은 뒤 12·14·…를 `--skip-api`로 돌려 *"같은 재고를
    물려받는다"* 에 기대고 있어서, 계획을 늘 앞에 두면 그 사슬이 조용히 운영
    계획의 재고를 받는다.

    기증자 종류는 선언(`runs.kind`)이 먼저고, 없을 때만 라벨로 짐작한다 — 라벨은
    계획처럼 보여도(`0914 격자`) 실험으로 선언됐으면 실험이다.
    """
    import db
    import project_config
    import run_pipeline

    monkeypatch.setattr(project_config, "PP_ROOT", tmp_path)
    _스냅샷_세_파일(tmp_path, "0901 계획", "계획", 1_000_000)
    _스냅샷_세_파일(tmp_path, "sweep-21", "실험", 2_000_000)       # 라벨로 '실험'이라 짐작된다
    _스냅샷_세_파일(tmp_path, "0914 격자", "선언된 실험", 3_000_000)
    with db.session() as conn:
        conn.execute("INSERT INTO runs (run_label, kind, created_at) VALUES (?, ?, ?)",
                     ("0914 격자", "experiment", "2026-09-14 10:00:00"))
        conn.commit()

    # 선언이 없거나 실험이면 예전처럼 최근 순서다 — 격자 실험 사슬이 여기에 기댄다.
    최근순 = ["0914 격자", "sweep-21", "0901 계획"]
    assert run_pipeline.donor_labels("오늘") == 최근순
    assert run_pipeline.donor_labels("오늘", kind="experiment") == 최근순

    # 계획으로 선언된 실행이면 계획이 앞에 온다(실험은 최근 순서 그대로 뒤에).
    assert run_pipeline.donor_labels("오늘", kind="plan") == ["0901 계획", "0914 격자", "sweep-21"]
    assert run_pipeline.inherit_snapshot("오늘", kind="plan") == 3
    for path in project_config.snapshot_paths("오늘"):
        assert path.read_text(encoding="utf-8") == "계획"


def test_skip_api가_쓸_재고는_자기_것이_먼저고_없으면_기증자다(tmp_path, monkeypatch):
    """`stock_source()`는 `inherit_snapshot()`이 실제로 고르는 것과 같아야 한다 (2026-10-18). 웹 실행 폼이
    이 라벨의 재고 시각으로 회차를 정하므로, 둘이 갈리면 화면이 말한 회차와 다른 재고로 계획이 선다.
    그리고 물려받은 파일의 수정 시각은 원래 수집 시각이어야 한다(`copy2`)."""
    from datetime import datetime

    import project_config
    import run_pipeline

    monkeypatch.setattr(project_config, "PP_ROOT", tmp_path)
    _스냅샷_세_파일(tmp_path, "0901 계획", "계획", 1_000_000)
    assert run_pipeline.stock_source("오늘", kind="plan") == "0901 계획"
    assert run_pipeline.inherit_snapshot("오늘", kind="plan") == 3
    assert run_pipeline.stock_source("오늘", kind="plan") == "오늘"       # 물려받은 뒤에는 자기 것
    assert project_config.snapshot_time("오늘") == datetime.fromtimestamp(1_000_000)
    monkeypatch.setattr(project_config, "PP_ROOT", tmp_path / "빈 곳")
    assert run_pipeline.stock_source("오늘", kind="plan") is None


def test_skip_api는_계획이_없으면_실험이라도_물려받고_그렇다고_말한다(
        tmp_path, monkeypatch, capsys):
    """실험을 **버리지는 않는다** — 뒤로 보낼 뿐이다. 계획이 하나도 없는 PC에서
    `--skip-api`가 아예 멈추면 1.26.167 전의 막힘으로 되돌아간다. 대신 실험의
    재고라는 사실을 로그에 남긴다."""
    import project_config
    import run_pipeline

    monkeypatch.setattr(project_config, "PP_ROOT", tmp_path)
    _스냅샷_세_파일(tmp_path, "sweep-21", "실험", 1_000_000)

    assert run_pipeline.inherit_snapshot("오늘", kind="plan") == 3
    assert "실험 실행의 재고" in capsys.readouterr().out


def test_skip_api_물려받기에_이_실행의_종류가_실제로_넘어간다():
    """`donor_labels()`가 종류에 따라 순서를 바꿔도, `main()`이 `--run-kind`를
    넘기지 않으면 **웹 실행 폼(언제나 `plan`)에서 한 번도 안 쓰인다.** 판정 함수만
    시험하면 배선이 끊겨도 통과하므로 호출부를 따로 본다."""
    import ast
    import inspect

    import run_pipeline

    calls = [node for node in ast.walk(ast.parse(inspect.getsource(run_pipeline.main)))
             if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "inherit_snapshot"]
    assert calls, "main()이 inherit_snapshot을 부르지 않는다"
    for call in calls:
        assert len(call.args) + len(call.keywords) >= 2, "실행 종류를 넘기지 않는다"
        assert "run_kind" in ast.unparse(call), "넘기는 값이 --run-kind가 아니다"


def test_지도_다시_그리기가_실패를_종료_코드로_말한다(monkeypatch, capsys):
    """도구가 **실패했는데 0으로 끝나면** 부르는 쪽이 성공으로 읽는다.

    `tools/redraw_maps.py`는 회차마다 예외를 잡아 "건너뜁니다"만 찍고 넘어간
    뒤, 마지막에 늘 0을 돌려주었다. 12쌍이 전부 깨져도 "지도 0장을 다시
    그렸습니다."에 `$?`=0이라, 화면을 읽는 사람에게만 경고가 보이고
    CI·래퍼·`&&` 사슬에는 성공으로 보였다.
    """
    import tools.redraw_maps as redraw_maps

    _가짜_대상(monkeypatch, redraw_maps, 2)   # 이 PC의 `data/`에 기대지 않는다 — CI에서도 돈다

    # 자식이 전부 실패하는 상황
    def 늘_실패(*args, **kwargs):
        raise RuntimeError("흉내 낸 실패")

    monkeypatch.setattr(redraw_maps, "redraw", 늘_실패)
    monkeypatch.setattr(sys, "argv", ["redraw_maps.py", "--all"])

    code = redraw_maps.main()
    out = capsys.readouterr().out

    assert code != 0, "전부 실패했는데 성공(0)으로 끝난다"
    assert "실패했습니다" in out, "무엇이 실패했는지 안 적는다"


def test_지도_다시_그리기_dry_run은_성공이다(monkeypatch):
    """세어만 보는 것은 실패가 아니다 — 위 시험이 0을 무조건 막지 않는지 함께 본다."""
    import tools.redraw_maps as redraw_maps

    _가짜_대상(monkeypatch, redraw_maps, 2)   # 이 PC의 `data/`에 기대지 않는다 — CI에서도 돈다

    monkeypatch.setattr(sys, "argv", ["redraw_maps.py", "--all", "--dry-run"])
    assert redraw_maps.main() == 0


def _가짜_예산_환경(monkeypatch, redraw_maps, 필요=0):
    """예산 장치(1.26.219)가 실제 DB·패널을 읽지 않게, 회차당 필요 호출 수와 오늘
    도로 수집 상태를 고정한다. 바깥 `PBR_TMAP_MAX_CALLS`도 치운다."""
    monkeypatch.delenv("PBR_TMAP_MAX_CALLS", raising=False)
    monkeypatch.setattr(redraw_maps, "route_calls_needed", lambda label, dur: 필요)
    monkeypatch.setattr(redraw_maps, "road_collection_today",
                        lambda day=None: {"label": "roadprobe-2026-09-15", "collected": 0,
                                          "expected": 400, "reserve": 20})


def _가짜_다시그리기(monkeypatch, redraw_maps, 부른것):
    """군집·불균형은 성공한 척, 경로는 부른 사실만 적는다 (TMAP을 안 부른다)."""
    monkeypatch.setattr(redraw_maps, "redraw",
                        lambda label, dur, cand: [f"{label}{dur}.html"])
    monkeypatch.setattr(redraw_maps, "redraw_route",
                        lambda label, dur, cand, max_calls=None: 부른것.append((label, dur))
                        or ([f"vrp_{label}{dur}.html"], 0))
    _가짜_예산_환경(monkeypatch, redraw_maps)


def test_경로_지도는_with_route를_줘야_TMAP을_부른다(monkeypatch, capsys):
    """🔴 TMAP 호출은 **기본값이 되면 안 된다** — 요금은 없지만 일일 호출 한도를
    쓰기 때문이다(1.26.210, 사용자 확인). 모르고 `--all`을 돌린 사람이 그날
    남은 호출을 통째로 태우는 일이 없어야 한다.

    반대쪽도 같이 지킨다 — **깃발을 줬는데 안 부르면** 경로 지도가 영영 낡은
    채로 남는다. 실제로 그 상태로 오래 있었다: 도구가 *"TMAP 호출이 필요해
    여기서 다루지 않습니다"* 라고만 말하고 길을 안 줬다.
    """
    import tools.redraw_maps as redraw_maps

    _가짜_대상(monkeypatch, redraw_maps, 2)   # 이 PC의 `data/`에 기대지 않는다 — CI에서도 돈다

    부른것 = []
    _가짜_다시그리기(monkeypatch, redraw_maps, 부른것)

    monkeypatch.setattr(sys, "argv", ["redraw_maps.py", "--all"])
    assert redraw_maps.main() == 0
    assert 부른것 == [], "깃발을 안 줬는데 TMAP을 부른다"
    assert "--with-route" in capsys.readouterr().out, "부르는 길을 알려 주지 않는다"

    monkeypatch.setattr(sys, "argv", ["redraw_maps.py", "--all", "--with-route"])
    assert redraw_maps.main() == 0
    assert 부른것, "깃발을 줬는데 경로 지도를 안 그린다"


def test_경로_지도가_안_나와도_나머지는_실패가_아니다(monkeypatch, capsys):
    """🔴 VRP 계획이 없는 회차는 **흔하다** — step2가 '대상 없음'으로 건너뛴
    시간대가 그렇다. 그걸 실패로 세면 종료 코드가 거짓말을 한다: 군집·불균형은
    멀쩡히 나왔는데 `$?`가 1이라 `&&` 사슬이 끊긴다.
    """
    import tools.redraw_maps as redraw_maps

    _가짜_대상(monkeypatch, redraw_maps, 2)   # 이 PC의 `data/`에 기대지 않는다 — CI에서도 돈다

    monkeypatch.setattr(redraw_maps, "redraw",
                        lambda label, dur, cand: [f"{label}{dur}.html"])

    def 계획_없음(label, dur, cand, max_calls=None):
        raise RuntimeError("입력이 없습니다 (VRP 계획)")

    monkeypatch.setattr(redraw_maps, "redraw_route", 계획_없음)
    _가짜_예산_환경(monkeypatch, redraw_maps)
    monkeypatch.setattr(sys, "argv", ["redraw_maps.py", "--all", "--with-route"])

    assert redraw_maps.main() == 0, "경로 지도만 없는데 전체를 실패로 센다"
    assert "경로 지도는 건너뜁니다" in capsys.readouterr().out


def _가짜_대상(monkeypatch, redraw_maps, 개수):
    """실제 산출물 없이 (실행, 회차) 대상을 만든다 — 이 PC의 `data/`에 기대지 않는다."""
    대상 = [(f"실행{i}", "_05_10", Path(f"top_05_10 (실행{i}).csv")) for i in range(개수)]
    monkeypatch.setattr(redraw_maps, "available", lambda: 대상)
    monkeypatch.setattr(redraw_maps, "redraw", lambda label, dur, cand: [f"{label}{dur}.html"])


def test_경로_지도는_하루_호출_예산을_넘겨_부르지_않는다(monkeypatch, capsys):
    """🔴 2026-09-14에 이 도구가 하루 138건을 부르자 이튿날 07:14 도로 수집이 두
    엔드포인트 모두 429로 **0구간**이 됐다 — 게이트 A 10일째 날이었다(1.26.215).

    문서는 *"20건을 남기고 불러라"* 라고 적었지만 이 도구는 회차마다 프로세스를 따로
    띄워 `PBR_TMAP_MAX_CALLS`가 프로세스마다 새로 걸렸다. 그래서 **실행 전체**를 본다:
    기본 예산 80건(100 − 수집기 20)에 16건짜리 회차 여섯이면 다섯만 부르고, 자식에게는
    **남은 예산보다 큰 상한을 주지 않는다.** 모자란 회차는 아예 안 그린다(반쯤 부르면
    직선이 섞인 지도가 '최신' 지문을 받는다) — 실패가 아니라 건너뜀이라 종료 코드는 0이다.
    """
    import tools.redraw_maps as redraw_maps

    _가짜_대상(monkeypatch, redraw_maps, 6)
    _가짜_예산_환경(monkeypatch, redraw_maps, 필요=16)
    상한 = []
    monkeypatch.setattr(redraw_maps, "redraw_route",
                        lambda label, dur, cand, max_calls=None:
                        상한.append(max_calls) or ([f"vrp_{label}.html"], 16))
    monkeypatch.setattr(sys, "argv", ["redraw_maps.py", "--all", "--with-route"])

    assert redraw_maps.main() == 0
    out = capsys.readouterr().out
    assert 상한 == [80, 64, 48, 32, 16], f"자식에게 준 상한이 남은 예산과 다르다: {상한}"
    assert "예산이 모자라 경로 지도 1장을 안 그렸습니다" in out
    assert "20건을 남기고" in out, "도로 수집기 몫을 남긴다는 말을 안 한다"


def test_경로_지도_예산은_쓴_만큼_깎고_모르면_필요량으로_센다(monkeypatch):
    """실제로 쓴 호출(자식이 찍은 `TMAP 호출 N건`)로 깎아야 한도를 헛되이 남기지
    않는다. 반대로 **몇 건 썼는지 모르는 실패**는 필요량을 다 쓴 것으로 센다 — 적게
    세는 쪽이 한도를 태운다. 바깥 `PBR_TMAP_MAX_CALLS`는 실행 전체의 예산으로 읽는다
    (TESTING.md 4장 3단계가 *"이번 작업의 호출 수"* 로 그 변수를 쓰라고 적었다)."""
    import tools.redraw_maps as redraw_maps

    _가짜_대상(monkeypatch, redraw_maps, 4)
    _가짜_예산_환경(monkeypatch, redraw_maps, 필요=10)
    monkeypatch.setenv("PBR_TMAP_MAX_CALLS", "30")
    상한 = []

    def 경로(label, dur, cand, max_calls=None):
        상한.append(max_calls)
        if len(상한) == 1:
            raise redraw_maps.RouteRedrawError("자식이 먼저 죽었다", calls=None)
        return [f"vrp_{label}.html"], 4

    monkeypatch.setattr(redraw_maps, "redraw_route", 경로)
    monkeypatch.setattr(sys, "argv", ["redraw_maps.py", "--all", "--with-route"])

    assert redraw_maps.main() == 0
    # 30 → (실패, 필요량 10으로 셈) 20 → (4) 16 → (4) 12
    assert 상한 == [30, 20, 16, 12]


def test_오늘_도로_수집이_어디까지_찼는지_이_PC의_DB로_말한다(monkeypatch):
    """예산을 정하기 전에 **오늘 수집 상태**를 말한다. 휴일이면 라벨이 갈리고
    (`roadprobe-holiday-…`), 이 PC에 기록이 없으면 *"다른 PC가 수집하는지 알 수 없다"*
    고 말해야 한다 — 회사환경은 도로 수집이 꺼져 있어 늘 0구간이라, *"수집이 안 됐다"*
    로 읽으면 틀린다. 예산이 수집기 몫을 안 남기면 그렇다고 경고한다."""
    from datetime import date

    import tools.collect_road_time as road
    import tools.redraw_maps as redraw_maps

    monkeypatch.setattr(road, "collected_legs", lambda label: {"_05_10": 100, "_10_15": 100})
    state = redraw_maps.road_collection_today(date(2026, 9, 26))      # 토요일
    assert state["label"] == "roadprobe-holiday-2026-09-26"
    assert state["collected"] == 200
    assert (state["expected"], state["reserve"]) == (400, 20)         # 사슬 5 × 20구간 × 회차 4

    def 말(collected, budget=80):
        return " ".join(redraw_maps.road_status_lines(dict(state, collected=collected), budget))

    assert "끝났습니다" in 말(400)
    assert "--if-needed" in 말(200)
    assert "알 수 없습니다" in 말(0)
    assert "남기지 않습니다" in 말(400, budget=95)


def test_자식이_찍은_TMAP_호출_수를_읽는다():
    """예산은 자식 출력의 한 줄로 깎는다 — step3가 그 줄 모양을 바꾸면 예산이 조용히
    '모름'(= 필요량으로 셈)이 되므로 실제 문구(`pipeline/step3_map/main.py` 끝)와 함께
    못박는다."""
    import tools.redraw_maps as redraw_maps

    out = "...\nTMAP 호출 14건 (예산 35건)\n  사용 가능한 엔드포인트: routeSequential100\n"
    assert redraw_maps.calls_in(out) == 14
    assert redraw_maps.calls_in("[건너뜀] _05_10: 입력이 없습니다") is None
    src = Path(redraw_maps.STEP3_MAIN).read_text(encoding="utf-8")
    assert 'print(f"\\nTMAP 호출 {call_count()}건' in src, "step3가 호출 수 줄의 모양을 바꿨다"


def test_파이프라인도_경로_지도가_끼면_오늘_도로_수집과_TMAP_예산을_먼저_말한다(monkeypatch, capsys):
    """🔴 `--skip-map` 없는 파이프라인에는 1.26.219의 안내가 없었다 — 웹 실행 폼은 지도를
    늘 그리므로 계획 한 번이 최대 35건을 쓰는데, 로그에 그날 도로 수집 상태도 예산도 안
    남았다(1.26.222). `--dry-run`에서도 보여야 부르기 전에 판단한다.

    기본 예산은 step3 `module.MAX_CALLS`의 기본값과 같아야 한다 — 파이프라인은 그 모듈을
    import하지 않고 숫자를 적는다."""
    import importlib.util

    import run_pipeline
    import tools.redraw_maps as redraw_maps

    monkeypatch.delenv("PBR_TMAP_MAX_CALLS", raising=False)
    monkeypatch.setattr(redraw_maps, "road_collection_today",
                        lambda day=None: {"label": "roadprobe-2026-09-15", "collected": 0,
                                          "expected": 400, "reserve": 20})
    monkeypatch.setattr(sys, "argv", ["run_pipeline.py", "--dry-run"])
    assert run_pipeline.main() == 0
    out = capsys.readouterr().out
    assert "알 수 없습니다" in out, "오늘 도로 수집 상태를 말하지 않는다"
    assert "최대 35건" in out and "PBR_TMAP_MAX_CALLS로 조정" in out, out

    monkeypatch.setattr(sys, "argv", ["run_pipeline.py", "--dry-run", "--skip-map"])
    assert run_pipeline.main() == 0
    assert "TMAP" not in capsys.readouterr().out, "지도를 안 그리는데 TMAP 안내를 찍는다"

    spec = importlib.util.spec_from_file_location(
        "step3_module_기본값", run_pipeline.ROOT / "pipeline" / "step3_map" / "module.py")
    step3 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step3)
    assert run_pipeline.STEP3_DEFAULT_MAX_CALLS == step3.MAX_CALLS


# ───────── step 모듈을 패키지로 import할 수 있는가 (1.26.154) ─────────

STEP_MODULES = [
    "pipeline.step0_collect.calculate_target_qty",
    "pipeline.step0_collect.raw_to_net",
    "pipeline.step1_cluster.top_st_clustering",
    "pipeline.step2_optimize.ilp",
    "pipeline.step2_optimize.vrp",
    "pipeline.step4_metrics.imbalance",
]


@pytest.mark.parametrize("module", STEP_MODULES)
def test_step_모듈을_폴더_이름으로_import할_수_있다(module):
    """`from pipeline.step2_optimize import vrp`가 되는가 (1.26.154, 1.26.168).

    실험 **48개**가 `sys.path`에 step 폴더를 밀어 넣는 여섯 줄을 각자 이고
    있다. 이유는 단 둘이었다 — `vrp.py`가 `from ilp import ...`, 그리고
    `top_st_clustering.py`가 `from adjust_module import ...`로 **형제 모듈을
    맨 이름으로** 부른다. 그러면 그 폴더가 `sys.path`에 있을 때만 import된다.

    step 폴더에는 `__init__.py`가 없지만 파이썬 3.3+의 네임스페이스 패키지라
    **폴더 이름으로 부르는 것 자체는 원래 됐다** — 위 두 줄만 막고 있었다.
    1.26.168에서 step 폴더들을 `pipeline/` 아래로 모으면서 패키지 경로에
    `pipeline.` 접두어가 붙었다.

    ⚠️ **직접 실행도 계속 돼야 한다.** `run_pipeline.py`는 이 파일들을
    `python pipeline/step2_optimize/vrp.py`로 띄운다(스크립트 경로). 그때는
    폴더가 `sys.path[0]`이라 맨 이름 import가 맞고, 패키지 경로는 없다. 그래서
    둘 다 되게 두고 어느 쪽이 실패하든 다른 쪽으로 넘어가게 했다.
    """
    import importlib

    mod = importlib.import_module(module)
    assert mod is not None


def test_step_모듈은_직접_실행도_된다(tmp_path):
    """파이프라인이 부르는 방식(스크립트 경로)이 안 깨졌는지 본다.

    위 테스트를 통과시키려고 맨 이름 import를 지우면 이쪽이 깨진다 —
    `run_pipeline.py`가 쓰는 것은 이 경로다. 둘은 함께 지켜야 한다.

    🔴 **`--help`가 정말 계산 없이 끝나는지도 함께 잰다** (1.26.190). 전에는
    공용 파서가 `add_help=False`라 `--help`를 아무도 받지 않았다 — `vrp.py`는 자료가
    없으면 건너뛰기 가드로 0을 내 통과했고, `top_st_clustering.py`는 기본 라벨 자료가
    **있는 PC에서만** 통과했다(그 PC에서는 도움말 대신 군집을 실제로 계산했다).
    그래서 자료 경로를 빈 임시 폴더로 돌리고, **도움말이 찍혔는지**와 **아무것도
    만들지 않았는지**를 본다.
    """
    data_root = tmp_path / "data"
    help_db = tmp_path / "help.db"
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
               PBR_DATA_ROOT=str(data_root), PBR_DB_PATH=str(help_db))
    for script in ("pipeline/step2_optimize/vrp.py", "pipeline/step1_cluster/top_st_clustering.py"):
        # run_pipeline.py와 **같은 형태**로 부른다: `python <경로>`. 이때
        # 파이썬이 그 폴더를 sys.path[0]에 놓으므로 맨 이름 import가 성립한다.
        result = subprocess.run(
            [sys.executable, str(PROJECT_ROOT / script), "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(PROJECT_ROOT), env=env, timeout=180,
        )
        assert result.returncode == 0, (
            f"{script}를 스크립트로 띄울 수 없다 — 파이프라인이 이 경로를 쓴다:\n"
            f"{(result.stderr or '')[-600:]}")
        assert "--now" in result.stdout, (
            f"{script} --help가 도움말을 찍지 않았다(계산으로 흘러갔을 수 있다):\n"
            f"{result.stdout[-600:]}")

    made = sorted(p for p in data_root.rglob("*") if p.is_file()) if data_root.exists() else []
    assert not made, f"--help가 산출물을 만들었다: {made[:5]}"
    assert not help_db.exists(), "--help가 DB를 만들었다"


def test_파이프라인이_띄우는_스크립트는_일하기_전에_도움말부터_받는다():
    """`run_pipeline.STAGES`의 스크립트 전부가 일을 시작하기 전에 `exit_if_help`를 부른다.

    위 시험은 두 파일만 실제로 띄운다(파일마다 import에 수 초가 든다). 나머지에서
    호출이 빠지면 그 스크립트의 `--help`는 다시 **계산으로 흘러간다** — 한 곳만
    고치고 덮는 것을 막으려고 전부를 정적으로 본다(1.26.190). 도움말보다 앞에
    와도 되는 것은 자기 파서를 세우는 줄뿐이다 — 그렇게 하던 `concat_1year_file.py`는
    2026-10-08에 STAGES에서 빠져, 지금 이 허용을 쓰는 단계는 없다(허용은 남겨 둔다).
    """
    import ast
    import importlib

    allowed_before = {"argparse.ArgumentParser", "parser.add_argument"}
    stages = importlib.import_module("run_pipeline").STAGES
    problems = []
    for script in [path for paths in stages.values() for path in paths]:
        tree = ast.parse((PROJECT_ROOT / script).read_text(encoding="utf-8"))
        blocks = [node for node in tree.body
                  if isinstance(node, ast.If) and "__main__" in ast.unparse(node.test)]
        if len(blocks) != 1:
            problems.append(f"{script}: __main__ 블록이 {len(blocks)}개")
            continue
        for stmt in blocks[0].body:
            calls = {ast.unparse(node.func) for node in ast.walk(stmt)
                     if isinstance(node, ast.Call)}
            if "exit_if_help" in calls:
                break
            early = calls - allowed_before
            if early:
                problems.append(f"{script}: 도움말보다 먼저 {sorted(early)}를 부른다")
                break
        else:
            problems.append(f"{script}: exit_if_help를 부르지 않는다")
    assert not problems, "\n".join(problems)


# ---- 단계 간 배선이 DB로 옮겨졌다 (1.26.166) ----

def test_앞_단계를_DB에서_읽고_없으면_CSV로_물러선다(tmp_path, monkeypatch):
    """파이프라인이 **자기가 만든 것을 자기가 되읽는** 자리의 규약.

    🔴 CSV는 산출물이면서 **단계 간 배선**이기도 했다 — 그래서 이중 기록을
    걷으려 하면 파이프라인이 먼저 끊겼다(1.26.163). 이제 `db.read_step_output()`
    하나를 거친다. **두 방향을 모두 지킨다**:

      - DB에 있으면 CSV가 없어도 읽는다 (배선이 DB로 옮겨졌다)
      - DB가 비면 CSV로 물러선다 (원천만 있는 환경도 돌아야 한다)
    """
    import db
    import pandas as pd

    monkeypatch.setenv("PBR_DB_PATH", str(tmp_path / "wire.db"))

    표 = pd.DataFrame({"station_id": ["ST1", "ST2"], "lat": [36.3, 36.4],
                       "lon": [127.3, 127.4], "rebal_qty": [5, -5],
                       "cluster": [0, 0]})

    # ① DB에만 있는 경우 — 없는 CSV 경로를 줘도 읽힌다
    with db.session() as conn:
        db.save_frame(conn, "pick_drop", 표, run_label="배선", duration="_05_10")
    frame, source = db.read_step_output("pick_drop", tmp_path / "없는파일.csv",
                                        run_label="배선", duration="_05_10")
    assert source == "db" and len(frame) == 2

    # ② DB에 없는 경우 — CSV로 물러선다
    csv = tmp_path / "폴백.csv"
    표.to_csv(csv, index=False, encoding="utf-8")
    frame, source = db.read_step_output("pick_drop", csv,
                                        run_label="없는라벨", duration="_05_10")
    assert source == "csv" and len(frame) == 2

    # ③ 둘 다 없으면 빈 프레임 — 부르는 쪽이 '건너뜀'을 정한다(예외 아님)
    frame, source = db.read_step_output("pick_drop", tmp_path / "없다.csv",
                                        run_label="없는라벨", duration="_05_10")
    assert source == "none" and frame.empty

    # ④ 🔴 **헤더조차 없는 파일도 '비었다'이지 크래시가 아니다** (1.26.185).
    #    이 함수의 docstring이 *"여기서 예외를 던지면 한쪽 후보만 있는 시간대가
    #    크래시가 된다"* 고 약속해 놓고, `read_csv`가 EmptyDataError를 던졌다.
    #    실제로 ilp.py가 그런 파일을 만들어 vrp가 죽었다 — vrp의
    #    `if ilp_plan.empty: 건너뜀` 가드는 **도달조차 못 했다.**
    빈파일 = tmp_path / "헤더없음.csv"
    빈파일.write_text("\n", encoding="utf-8")
    frame, source = db.read_step_output("pick_drop", 빈파일,
                                        run_label="없는라벨", duration="_05_10")
    assert frame.empty, "헤더 없는 파일에서 예외가 나면 회차 하나가 크래시가 된다"


# ---- 빈 ILP 계획은 크래시가 아니라 건너뜀이다 (1.26.185) ----

def test_빈_ILP_계획도_헤더를_갖춘_표로_저장된다(tmp_path, monkeypatch):
    """🔴 **빈 계획은 정상이다** — 한쪽 후보만 있는 시간대에서 늘 생긴다.
    파이프라인 규약도 *"크래시가 아니라 건너뛴다"* 고 못박고 있다.

    그런데 `pd.DataFrame([])`를 그냥 저장하면 **헤더조차 없는 2바이트 파일**이
    나오고, 되읽는 쪽이 `EmptyDataError`로 죽었다. 2026-09-13에 실측했다 —
    `ILP_plan_05_10 (dbonly).csv`가 2바이트였고 vrp가 거기서 멈췄다.

    여기서 지키는 것은 **헤더가 있다**는 것 하나다. 그래야 vrp의 건너뛰기
    가드까지 **도달한다.**
    """
    import importlib
    import pandas as pd

    monkeypatch.setenv("PBR_DB_PATH", str(tmp_path / "빈계획.db"))
    monkeypatch.setenv("PBR_DATA_ROOT", str(tmp_path / "data"))
    ilp = importlib.import_module("pipeline.step2_optimize.ilp")

    저장 = tmp_path / "빈계획.csv"
    monkeypatch.setattr(ilp, "ilp_plan_path", str(저장).replace("{", "{{"))

    # 후보가 한쪽뿐이라 옮길 것이 없는 입력 — rebal_qty가 전부 음수라
    # pick만 있고 drop이 없다(`solve_cluster_moves`가 바로 []를 돌려준다).
    metrics = pd.DataFrame({
        "station_id": ["ST0001", "ST0002"], "cluster": [0, 0],
        "rebal_qty": [-5, -3],
        "lat": [36.35, 36.36], "lon": [127.38, 127.39],
    })
    ilp.run_ilp_plan(metrics, "_05_10", ilp.build_solver())

    assert 저장.exists(), "빈 계획이어도 파일은 남아야 한다"
    내용 = 저장.read_text(encoding="utf-8")
    assert 내용.strip(), "2바이트 빈 파일을 만들면 되읽는 쪽이 죽는다"

    다시 = pd.read_csv(저장)          # EmptyDataError가 나면 여기서 터진다
    assert 다시.empty
    assert list(다시.columns) == ilp.ILP_PLAN_COLUMNS


# ---- CSV를 다 지워도 DB만으로 돈다 (1.26.167) ----

def test_CSV를_전부_지워도_DB만으로_다시_돈다(tmp_path):
    """🔴 **이 저장소의 배선이 정말 DB로 옮겨졌는지 재는 시험이다.**

    한 번 완주시켜 DB와 CSV를 모두 만든 뒤 **산출물 CSV를 전부 지우고** 다시
    돌린다. 배선이 파일에 남아 있으면 그 단계가 *"입력이 없습니다"* 로 조용히
    건너뛰므로, 건너뛴 줄이 하나도 없어야 한다.

    실제로 이 시험이 두 곳을 찾아냈다(1.26.167): `step3_map/main.py`가 파일만
    보고 있었고, `run_pipeline.inherit_snapshot()`이 DB를 안 봐서 **단계가
    시작되기도 전에** 멈췄다. 그전까지는 단계별 읽기 함수만 확인했을 뿐,
    CSV를 실제로 지우고 완주시켜 본 적이 없었다.

    원천(합성 대여이력)은 남긴다 — 그건 입력이지 단계 간 배선이 아니다.

    🔴 **1차 실행도 `--skip-fetch`로 돈다**(1.26.185). 예전에는 이 줄이 없어
    **라이브 타슈 API를 불렀다** — 그래서 (1) `TASHU_API_KEY`가 없는 CI에서는
    아예 못 돌고, (2) 합성 대여소 40곳과 **실재 대여소 1,374곳**이 섞여
    계획이 설 때도 안 설 때도 있었다. 2026-09-13에 같은 날 한 번은 통과하고
    한 번은 실패하는 것을 보고 찾았다. 배선을 재는 시험이 **바깥 세계의
    지금 재고**에 기대고 있었던 것이다.
    """
    raw = tmp_path / "합성.csv"
    data_root = tmp_path / "data"
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
               PBR_DATA_ROOT=str(data_root), PBR_DB_PATH=str(tmp_path / "d.db"))

    # 🔴 **합성 데이터도 하위 프로세스로 만든다.** `generate()`를 여기서 직접
    #    부르면 이 프로세스가 import할 때 굳은 `DATA_ROOT`(=진짜 `data/`)에
    #    대여소 파일을 쓴다 — 아래 실행은 tmp를 보므로 **못 찾고**, 덤으로
    #    사용자의 `data/`를 더럽힌다. 원천 CSV만 tmp로 간 탓에 겉보기엔
    #    격리된 듯 보였다(1.26.185).
    지음 = subprocess.run(
        [sys.executable, "tools/make_sample_data.py",
         "--now", "dbonly", "--period", "dbonly", "--stations", "40",
         "--days", "8", "--rentals-per-day", "300", "--raw-file", str(raw)],
        cwd=PROJECT_ROOT, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    assert 지음.returncode == 0, (
        "합성 데이터 생성 실패:" + 지음.stdout + 지음.stderr)
    공통 = ["--now", "dbonly", "--period", "dbonly",
           "--duration", DURATION, "--raw-file", str(raw)]

    def 돌린다(*추가):
        return subprocess.run(
            [sys.executable, "run_pipeline.py",
             "--skip-eda", "--skip-map", "--skip-fetch", *공통, *추가],
            cwd=PROJECT_ROOT, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace")

    첫판 = 돌린다()
    assert 첫판.returncode == 0, f"1차 실행 실패:\n{첫판.stdout[-1500:]}"

    산출물 = sorted((data_root / "pp_data").rglob("*.csv"))
    assert 산출물, "1차 실행이 CSV를 하나도 안 만들었다 — 시험이 성립하지 않는다"
    for path in 산출물:
        path.unlink()

    둘째판 = 돌린다("--skip-api")
    assert 둘째판.returncode == 0, f"CSV 없이 재실행 실패:\n{둘째판.stdout[-1500:]}"

    출력 = 둘째판.stdout + 둘째판.stderr
    assert "물려받을 재고 스냅샷이 없습니다" not in 출력, "스냅샷 가드가 DB를 못 봤다"
    건너뜀 = [줄 for 줄 in 출력.splitlines() if "입력이 없습니다" in 줄]
    assert not 건너뜀, "아직 파일에 매인 단계가 있다:\n" + "\n".join(건너뜀)


# ---- 빈 산출물은 크래시가 아니다 — 같은 부류 쓸기 (1.26.188) ----

def test_빈_경로도_헤더를_갖춘_표로_저장된다(tmp_path, monkeypatch):
    """ilp와 **같은 결함이 vrp에도 있었다**(1.26.188).

    `results`가 비면 `pd.DataFrame([])`라 컬럼이 통째로 사라진다. 빈 경로는
    실제로 나올 수 있다 — **시간 예산이 전부를 잘라 내면** `greedy_route()`가
    첫 방문에서 멈춰 한 행도 못 만든다(`budget_enforce.py`가 그 실험이다).
    여기서는 그 상황을 `greedy_route`를 비우는 것으로 만든다.
    """
    import importlib
    import pandas as pd

    monkeypatch.setenv("PBR_DB_PATH", str(tmp_path / "빈경로.db"))
    monkeypatch.setenv("PBR_DATA_ROOT", str(tmp_path / "data"))
    vrp = importlib.import_module("pipeline.step2_optimize.vrp")

    저장 = tmp_path / "빈경로.csv"
    monkeypatch.setattr(vrp, "vrp_plan_file", str(저장).replace("{", "{{"))
    monkeypatch.setattr(vrp, "greedy_route", lambda *a, **k: [])   # 예산이 다 잘랐다
    monkeypatch.setattr(vrp.db, "read_step_output", lambda *a, **k: (pd.DataFrame({
        "station_id": ["ST0001", "ST0002"],
        "lat": [36.35, 36.36], "lon": [127.38, 127.39],
    }), "db"))

    ilp_plan = pd.DataFrame({
        "cluster": [0], "pick_station_id": ["ST0001"],
        "drop_station_id": ["ST0002"], "qty": [3], "travel_time_sec": [60.0],
    })
    vrp.run_vrp_plan(ilp_plan, "_05_10")

    다시 = pd.read_csv(저장)          # EmptyDataError가 나면 여기서 터진다
    assert 다시.empty
    for 컬럼 in ("cluster", "to_id", "action", "qty"):
        assert 컬럼 in 다시.columns, f"빈 경로에서 '{컬럼}'이 사라지면 step4가 KeyError를 낸다"


def test_step4도_헤더_없는_파일을_비었다로_읽는다(tmp_path, monkeypatch):
    """🔴 `db.read_step_output()`은 1.26.185에서 고쳤는데 **판박이인 step4의
    `load_step_output()`만 남아 있었다**(1.26.188).

    두 함수의 docstring이 **같은 약속**을 적고 있다 — *"여기서 예외를 던지면
    한쪽 후보만 있는 시간대가 크래시가 된다."* 한쪽만 고치면 그 약속은 반만
    지켜진다.
    """
    import importlib
    import pandas as pd

    monkeypatch.setenv("PBR_DB_PATH", str(tmp_path / "step4.db"))
    monkeypatch.setenv("PBR_DATA_ROOT", str(tmp_path / "data"))
    imbalance = importlib.import_module("pipeline.step4_metrics.imbalance")

    빈파일 = tmp_path / "헤더없음.csv"
    빈파일.write_bytes(b"")

    frame = imbalance.load_step_output("vrp_plan", str(빈파일),
                                       duration="_05_10", run_label="없는라벨")
    assert isinstance(frame, pd.DataFrame) and frame.empty


def test_군집_지도의_점은_눌러도_값이_남는다(tmp_path, monkeypatch):
    """🔴 세 지도 중 **군집 지도만** 풍선(tooltip)뿐이었다(1.26.209, 사용자 확인).

    풍선은 커서를 떼면 사라진다 — 점이 촘촘한 도심에서 옆 점으로 커서가
    한 칸만 넘어가도 읽던 값이 그대로 날아갔다. 경로 지도(step3)와 불균형
    지도(step4)는 진작 풍선과 **팝업**(클릭해 고정되는 창)을 짝으로 달아
    두었는데 여기만 빠져 있었다.

    ⚠️ 소스에 `folium.Popup`이 적혀 있는지가 아니라 **그려 낸 HTML에
    `bindPopup`이 나오는지**를 본다 — 마커에 안 달고 만들기만 해도 소스
    검사는 통과한다.
    """
    import importlib
    import pandas as pd

    monkeypatch.setenv("PBR_DB_PATH", str(tmp_path / "step1.db"))
    monkeypatch.setenv("PBR_DATA_ROOT", str(tmp_path / "data"))
    stviz = importlib.import_module("pipeline.step1_cluster.st_visualization")

    후보 = pd.DataFrame([
        {"station_name": "둔산동", "lat": 36.35, "lon": 127.38, "cluster": 0,
         "rebal_qty": 4, "stock": 1, "target_qty": 5.0, "mu": 4.2, "sigma": 1.1},
        {"station_name": "유성온천", "lat": 36.36, "lon": 127.34, "cluster": 1,
         "rebal_qty": -3, "stock": 9, "target_qty": 6.0, "mu": 5.8, "sigma": 0.9},
    ])
    monkeypatch.setattr(stviz, "load_candidates", lambda duration: 후보)
    나온곳 = tmp_path / "지도{duration} ({now}).html"
    monkeypatch.setattr(stviz, "clusterd_map", str(나온곳))
    monkeypatch.setattr(stviz, "now", "시험")

    stviz.make_clustered_map(["_05_10"])
    html = (tmp_path / "지도_05_10 (시험).html").read_text(encoding="utf-8")

    assert "bindPopup" in html, "점을 눌러도 값이 고정되지 않는다"
    assert "bindTooltip" in html, "커서를 대도 값이 뜨지 않는다"
    # 팝업은 멈춰 서서 읽는 것이라 풍선보다 더 싣는다 — 같은 글을 두 벌
    # 띄우면 클릭이 아무것도 더 주지 않는다.
    assert "수요 표준편차(sigma)" in html, "팝업이 풍선과 같은 것만 말한다"


def test_운영_계획의_기본_라벨은_지금_시각이고_다른_날_만든_실행은_덮지_않는다(tmp_path, monkeypatch, capsys):
    """🔴 2026-10-21 — `--now` 없이 띄운 운영 계획이 기본 라벨 '2026-05-21 18'로 써서 08-23에 만든 실제 실행의
    스냅샷을 덮었다(1.26.382). 운영 계획은 지금 시각을 라벨로 쓰고, 다른 날 만든 같은 라벨은 `--overwrite-run`
    없이는 멈춘다. 같은 날 다시 돌리는 것(웹 폼에서 같은 시각 재실행)은 막지 않는다."""
    from datetime import datetime

    import db
    import run_pipeline

    assert run_pipeline.plan_label_now(datetime(2026, 10, 21, 5, 36)) == "2026-10-21 05"

    path = tmp_path / "t.db"
    monkeypatch.setenv("PBR_DB_PATH", str(path))
    with db.session() as conn:
        pass
        conn.execute("INSERT INTO runs (run_label, duration, created_at, kind) VALUES (?, ?, ?, ?)",
                     ("2026-05-21 18", "_05_10", "2026-08-23 16:49:20", "plan"))
        conn.execute("INSERT INTO runs (run_label, duration, created_at, kind) VALUES (?, ?, ?, ?)",
                     ("2026-10-21 05", "_05_10", "2026-10-21 05:38:00", "plan"))
        conn.commit()
    now = datetime(2026, 10, 21, 7, 0)
    assert "2026-08-23" in run_pipeline.label_conflict("2026-05-21 18", now)
    assert run_pipeline.label_conflict("2026-10-21 05", now) == ""     # 같은 날 다시 돌리기
    assert run_pipeline.label_conflict("새 라벨", now) == ""

    monkeypatch.setattr(sys, "argv", ["run_pipeline.py", "--now", "2026-05-21 18", "--skip-map"])
    assert run_pipeline.main() == 2
    assert "--overwrite-run" in capsys.readouterr().out


def test_운영_계획은_회차를_주지_않으면_재고_시각으로_정한다(tmp_path, monkeypatch):
    """🔴 2026-10-25 14시에 `--duration` 없이 띄운 확인 실행이 14시 재고로 05 ~ 10시 회차를 세웠다(1.26.393).
    웹 실행 폼은 1.26.372부터 재고 시각으로 회차를 정하는데 명령줄만 옛 기본값(`_05_10`)이었다.
    재고를 지금 받으면 지금 시각, 받지 않으면(`--skip-api`) 쓰게 될 재고를 받은 시각이다."""
    from datetime import datetime

    import db
    import project_config
    import run_pipeline

    at = datetime(2026, 10, 25, 14, 0)
    assert run_pipeline.plan_duration("오늘", False, at)[0] == "_10_15"
    assert run_pipeline.plan_duration("오늘", False, datetime(2026, 10, 25, 23, 11))[0] == "_20_24"

    # 물려받는 재고가 04:40 것이면 14시에 띄워도 그 재고로 곧 출발하는 05 ~ 10시다.
    monkeypatch.setattr(project_config, "PP_ROOT", tmp_path)
    _스냅샷_세_파일(tmp_path, "1025 새벽 계획", "계획", datetime(2026, 10, 25, 4, 40).timestamp())
    duration, source = run_pipeline.plan_duration("오늘", True, at)
    assert duration == "_05_10" and "1025 새벽 계획" in source

    # 그 라벨의 스냅샷이 파일 없이 DB에만 있으면 그 실행의 기록 시각이다(웹 폼의 `store.inherited_stock`과 같은 한 벌).
    monkeypatch.setattr(project_config, "PP_ROOT", tmp_path / "빈 곳")
    monkeypatch.setenv("PBR_DB_PATH", str(tmp_path / "t.db"))
    with db.session() as conn:
        conn.execute("INSERT INTO runs (run_label, kind, created_at) VALUES (?, ?, ?)",
                     ("1024 저녁 계획", "plan", "2026-10-24 21:05:00"))
        for table in run_pipeline.SNAPSHOT_TABLES:
            conn.execute(f"INSERT INTO {table} (run_label, station_id) VALUES (?, ?)", ("1024 저녁 계획", "ST1"))
        conn.commit()
    assert run_pipeline.stock_time("1024 저녁 계획") == datetime(2026, 10, 24, 21, 5)
    assert run_pipeline.plan_duration("1024 저녁 계획", True, at)[0] == "_20_24"   # 21:05 재고 → 21:35
    # 쓸 재고가 없으면 지금 시각으로 정하고 그렇다고 말한다(파이프라인은 물려받기에서 멈춘다).
    monkeypatch.setenv("PBR_DB_PATH", str(tmp_path / "빈.db"))
    duration, source = run_pipeline.plan_duration("오늘", True, at)
    assert duration == "_10_15" and "몰라" in source


def test_회차를_재고_시각으로_정하는_것은_운영_계획뿐이다(tmp_path, monkeypatch, capsys):
    """실험 · 재현(종류 선언이 plan이 아님)과 `PBR_DURATION`을 건 실행은 예전 기본값 그대로다. 원고를 다시 내는
    명령이 띄우는 시각에 따라 다른 회차를 세우면 안 된다. 배선(`main()`)을 함께 본다."""
    import run_pipeline

    monkeypatch.setenv("PBR_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.delenv("PBR_DURATION", raising=False)

    monkeypatch.setattr(sys, "argv", ["run_pipeline.py", "--run-kind", "plan", "--now", "시험 계획",
                                      "--skip-map", "--dry-run"])
    assert run_pipeline.main() == 0
    assert "회차를 주지 않아 재고 시각으로 정했습니다" in capsys.readouterr().out

    for argv in (["--now", "시험 실험", "--run-kind", "experiment"], ["--now", "시험 선언 없음"],
                 ["--run-kind", "plan", "--now", "시험 계획", "--duration", "_15_20"]):
        monkeypatch.setattr(sys, "argv", ["run_pipeline.py", *argv, "--skip-map", "--dry-run"])
        assert run_pipeline.main() == 0
        assert "회차를 주지 않아" not in capsys.readouterr().out, argv

    monkeypatch.setenv("PBR_DURATION", "_15_20")
    monkeypatch.setattr(sys, "argv", ["run_pipeline.py", "--run-kind", "plan", "--now", "시험 계획",
                                      "--skip-map", "--dry-run"])
    assert run_pipeline.main() == 0
    assert "회차를 주지 않아" not in capsys.readouterr().out


# ---- step1: 수거나 배송 한쪽만 남은 회차는 건너뛴다 (2026-12-02 점검) ----

def test_step1은_배송만_남은_회차를_건너뛴다(tmp_path):
    """🔴 `.empty`만 보던 가드는 **배송만 남은 표**(수거 -8 · 배송 +3, 컷 3에 수거가 모두 잘림)를 통과시켜
    군집 · 조정으로 흘려보냈다. 실제 스크립트를 격리 DB로 돌려 `[건너뜀]`으로 끝나고(종료 코드 0),
    후보(`pick_drop`)가 DB에 남지 않는지 본다."""
    import db

    db_path = tmp_path / "한쪽.db"
    label = "한쪽만-시험"
    station_info = pd.DataFrame({
        "station_id": ["ST0101", "ST0102", "ST0103"], "station_name": ["가", "나", "다"],
        "lat": [36.35, 36.36, 36.37], "lon": [127.38, 127.39, 127.40],
        "parking_lot": [20, 20, 20], "stock": [18, 2, 10]})
    rebalance_plan = pd.DataFrame({
        "station_id": ["ST0101", "ST0102", "ST0103"], "mu": [0.1] * 3, "sigma": [1.0] * 3,
        "parking_lot": [20] * 3, "stock": [18, 2, 10], "target_qty": [10, 5, 10],
        "rebal_qty": [-8, 3, 0]})
    assert db.save_output("station_info", station_info, run_label=label, db_path=db_path) == 3
    assert db.save_output("rebalance_plan", rebalance_plan, run_label=label,
                          duration=DURATION, db_path=db_path) == 3

    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
               PBR_DATA_ROOT=str(tmp_path / "data"), PBR_DB_PATH=str(db_path))
    done = subprocess.run(
        [sys.executable, "pipeline/step1_cluster/top_st_clustering.py",
         "--now", label, "--period", "한쪽", "--duration", DURATION],
        cwd=PROJECT_ROOT, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace")

    assert done.returncode == 0, done.stdout[-1500:] + done.stderr[-1500:]
    assert f"[건너뜀] {DURATION}" in done.stdout
    with db.session(db_path) as conn:
        left = conn.execute("SELECT COUNT(*) FROM pick_drop WHERE run_label = ?", (label,)).fetchone()[0]
    assert left == 0
