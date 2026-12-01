"""군집 조정(step1 `adjust_clustering`)의 최적화가 **결과를 바꾸지 않는지** 옛 구현과 맞댄다 (2026-12-02 점검).

왜 이 시험이 필요한가. 조정은 대여소 하나를 옮길 때마다 DataFrame을 자르고 정렬하고 `iterrows()`로 돌며,
군집별 목적함수 항의 캐시도 호출마다 비웠다. 실계획 16세트에서 215초가 걸렸다. 지금은 좌표 · 수량 · 이름을
배열로 한 번만 꺼내고 군집 라벨만 한 칸씩 바꾸며, 캐시를 조정 전체가 공유한다.

**성능만 바꿨으므로 군집 배정은 한 칸도 달라지면 안 된다.** 그래서 옛 구현(`get_movable_nodes` ·
`try_move_node` · `adjust_clustering`)을 이 파일에 **그대로** 두고 씨앗을 고정한 무작위 입력에서 표와 로그
(`✅ MOVE` 문구 포함)가 같은지 본다. 거리가 같은 대여소의 시험 순서(pandas `sort_values`의 quicksort)까지
같아야 하므로, 입력 좌표를 거친 격자에 놓아 동률을 일부러 만든다.
"""
import contextlib
import importlib.util
import io
import sys

import numpy as np
import pandas as pd
import pytest

from project_config import (
    ADJUST_BALANCE_LIMIT, ADJUST_BALANCE_OK, ADJUST_MAX_ITER,
    CLUSTER_ALPHA, CLUSTER_BETA, CLUSTER_GAMMA, PROJECT_ROOT,
)

STEP1 = PROJECT_ROOT / "pipeline" / "step1_cluster"


@pytest.fixture(scope="module")
def modules():
    """(step1 `top_st_clustering`, `adjust_module`). 운영과 같은 import 경로로 올린다."""
    sys.path.insert(0, str(STEP1))
    spec = importlib.util.spec_from_file_location("_top_st_equiv", STEP1 / "top_st_clustering.py")
    step1 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step1)
    return step1, sys.modules["adjust_module"]


# ---------------------------------------------------------------- 옛 구현 사본 (고치기 전 그대로)

def _old_get_movable_nodes(pick_drop, from_c, to_c, balance, centers):
    nodes = pick_drop[pick_drop['cluster'] == from_c].copy()

    if balance[from_c] < 0:                     # balance < 0 : pick 이동
        nodes = nodes[nodes['rebal_qty'] < 0]
    else:                                       # balance > 0 : drop 이동
        nodes = nodes[nodes['rebal_qty'] > 0]

    if nodes.empty:
        return nodes

    # '보낼 군집'과 가까운 node 우선 (맨해튼 거리 기반)
    nodes['dist'] = (
        abs(nodes['lat'] - centers.loc[to_c, 'lat']) +
        abs(nodes['lon'] - centers.loc[to_c, 'lon'])
    )

    nodes = nodes.sort_values('dist')

    return nodes


def _old_try_move_node(am, pick_drop, nodes, to_c, current_score, K, alpha, beta, gamma):
    labels = pick_drop['cluster'].to_numpy().copy()
    coords = pick_drop[['lat', 'lon']].to_numpy()
    qty = pick_drop['rebal_qty'].to_numpy()

    cache = {}

    position = {label: i for i, label in enumerate(pick_drop.index)}

    for idx, row in nodes.iterrows():
        i = position.get(idx)
        if i is None:
            continue

        before = labels[i]
        if before == to_c:
            continue

        labels[i] = to_c
        new_score = am._objective_parts(labels, coords, qty, K, alpha, beta, gamma,
                                        cache=cache)

        if new_score < current_score:
            print(
                f"✅ MOVE "
                f"{row['station_name']} "
                f"({row['rebal_qty']})"
                f"\n 현재 점수 : {current_score}"
            )
            moved = pick_drop.copy()
            moved.loc[idx, 'cluster'] = to_c
            return moved, True

        labels[i] = before          # 되돌린다 — 다음 후보를 같은 조건에서 본다

    return pick_drop, False


def _old_adjust_clustering(am, pick_drop):
    MAX_ITER = ADJUST_MAX_ITER
    THRESHOLD = ADJUST_BALANCE_OK
    BALANCE_LIMIT = ADJUST_BALANCE_LIMIT

    K = pick_drop['cluster'].nunique()
    K_SIZE = len(pick_drop) / K

    MIN_SIZE = int(np.floor(K_SIZE - 1))
    MAX_SIZE = int(np.ceil(K_SIZE + 1))

    alpha = CLUSTER_ALPHA
    beta = CLUSTER_BETA
    gamma = CLUSTER_GAMMA
    print(f"목적함수 가중치: alpha={alpha}, beta={beta}, gamma={gamma}")

    for iter in range(MAX_ITER):
        print("\n" + "="*70)
        print(f"{iter} 번째 iteration")

        balance = pick_drop.groupby('cluster')['rebal_qty'].sum()
        c_size = pick_drop.groupby('cluster').size()

        if balance.abs().max() <= THRESHOLD:
            print("balance threshold 만족")
            break

        current_score = am.compute_objective(pick_drop, K, alpha, beta, gamma)

        centers = am.compute_medoids(pick_drop)

        from_cand, to_cand = am.select_cluster_candidates(balance, c_size, K_SIZE, BALANCE_LIMIT)

        if not from_cand or not to_cand:
            print("후보 cluster 없음")
            break

        pairs = am.make_cluster_pairs(centers, from_cand, to_cand)

        improved = False

        for _, from_c, to_c in pairs:

            if from_c == to_c:
                continue

            if not am.check_size_constraint(from_c, to_c, c_size, balance, MIN_SIZE, MAX_SIZE, BALANCE_LIMIT):
                continue

            nodes = _old_get_movable_nodes(pick_drop, from_c, to_c, balance, centers)
            if nodes.empty:
                continue

            pick_drop, improved = (
                _old_try_move_node(am, pick_drop, nodes, to_c, current_score, K, alpha, beta, gamma)
            )

            if improved:
                break

        if not improved:

            print("더 이상 개선 없음")
            break

    return pick_drop


# ---------------------------------------------------------------- 입력 만들기

def _candidates(seed: int, n: int, k: int, grid: bool = False) -> pd.DataFrame:
    """무작위 후보표. 경도 순으로 k개 구역에 나누고 15%를 섞어 군집 크기와 balance가 한쪽으로 쏠리게 한다.

    좌표는 소수 셋째 자리로(grid=True면 0.01도 격자로) 굳혀 거리가 같은 대여소가 생기게 한다.
    색인은 0부터가 아닌 뒤섞인 정수다(운영 후보표의 색인은 원 재배치표의 것이라 0부터 이어지지 않는다).
    """
    rng = np.random.default_rng(seed)
    if grid:
        lat = 36.30 + rng.integers(0, 8, n) / 100
        lon = 127.33 + rng.integers(0, 8, n) / 100
    else:
        lat = np.round(36.30 + rng.random(n) * 0.12, 3)
        lon = np.round(127.33 + rng.random(n) * 0.12, 3)
    qty = rng.integers(3, 13, n) * rng.choice([-1, 1], n)

    order = np.argsort(lon, kind="stable")
    cluster = np.empty(n, dtype=int)
    cluster[order] = np.arange(n) * k // n
    flip = rng.random(n) < 0.15
    cluster[flip] = rng.integers(0, k, flip.sum())

    return pd.DataFrame({
        "station_id": [f"ST{i:04d}" for i in range(n)],
        "station_name": [f"가{i}" for i in range(n)],
        "lat": lat, "lon": lon, "parking_lot": 20, "stock": 10, "target_qty": 10.0,
        "rebal_qty": qty, "mu": 0.1, "sigma": 1.0, "cluster": cluster,
    }, index=rng.permutation(np.arange(1000, 1000 + n)))


def _quiet(fn, *args):
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        result = fn(*args)
    return result, buffer.getvalue()


CASES = [(1, 30, 4, False), (2, 40, 5, True), (3, 50, 6, False), (4, 60, 8, False),
         (5, 70, 8, True), (6, 45, 5, False), (7, 36, 6, True), (8, 80, 10, False)]


# ---------------------------------------------------------------- 시험

@pytest.mark.parametrize("seed, n, k, grid", CASES)
def test_조정_결과가_옛_구현과_표_로그_모두_같다(modules, seed, n, k, grid):
    step1, am = modules
    frame = _candidates(seed, n, k, grid)
    before = frame.copy()

    old, old_log = _quiet(_old_adjust_clustering, am, frame.copy())
    new, new_log = _quiet(step1.adjust_clustering, frame)

    assert new.equals(old), "군집 배정이 옛 구현과 다르다"
    assert new.index.equals(old.index) and list(new.columns) == list(old.columns)
    assert new["cluster"].dtype == old["cluster"].dtype
    assert new_log == old_log, "로그(✅ MOVE 문구 · 점수 · 반복 번호)가 옛 구현과 다르다"
    assert frame.equals(before), "받은 표를 제자리에서 고쳤다"


def test_무작위_입력에서_실제로_옮기는_경우가_섞여_있다(modules):
    """이 시험이 지키는 대상은 '옮기는 경로'다. 입력이 전부 이미 균형이면 같음이 당연해 아무것도 지키지 못한다."""
    step1, _ = modules
    moved = 0
    logs = 0
    for seed, n, k, grid in CASES:
        frame = _candidates(seed, n, k, grid)
        out, log = _quiet(step1.adjust_clustering, frame)
        moved += int((out["cluster"] != frame["cluster"]).sum())
        logs += log.count("✅ MOVE")
    assert moved >= 40 and logs >= 40, (moved, logs)


def test_이미_균형이면_받은_표를_그대로_돌려준다(modules):
    step1, am = modules
    frame = _candidates(9, 40, 4)
    frame["rebal_qty"] = np.where(np.arange(40) % 2 == 0, 5, -5)
    frame["cluster"] = (np.arange(40) // 2) % 4   # 군집마다 +5와 −5가 짝으로 들어 balance가 0
    out, log = _quiet(step1.adjust_clustering, frame)
    old, old_log = _quiet(_old_adjust_clustering, am, frame.copy())
    assert "balance threshold 만족" in log and log == old_log
    assert out.equals(old) and out["cluster"].tolist() == frame["cluster"].tolist()


@pytest.mark.parametrize("seed", range(6))
def test_이동_후보_순서가_옛_get_movable_nodes와_같다_동률_포함(modules, seed):
    """거리가 같은 대여소는 pandas의 quicksort가 정한 순서대로 시험한다. 안정 정렬로 바꾸면 여기서 갈린다."""
    _, am = modules
    frame = _candidates(100 + seed, 60, 6, grid=True)
    balance = frame.groupby("cluster")["rebal_qty"].sum()
    centers = am.compute_medoids(frame)
    labels = frame["cluster"].to_numpy()
    qty = frame["rebal_qty"].to_numpy()
    lat, lon = frame["lat"].to_numpy(), frame["lon"].to_numpy()

    checked = ties = 0
    for from_c in balance.index:
        for to_c in balance.index:
            if from_c == to_c:
                continue
            nodes = _old_get_movable_nodes(frame, from_c, to_c, balance, centers)
            positions = am.movable_positions(
                labels, qty, lat, lon, from_c, balance[from_c],
                centers.loc[to_c, "lat"], centers.loc[to_c, "lon"])
            assert frame.index[positions].tolist() == nodes.index.tolist(), (from_c, to_c)
            checked += 1
            if len(nodes) and nodes["dist"].duplicated().any():
                ties += 1
    assert checked and ties, "동률이 없으면 순서 시험이 되지 않는다"


def test_공유_캐시를_써도_목적함수_값은_같다(modules):
    """군집 구성이 바뀌어도(키가 구성원 집합이라) 캐시가 낡은 값을 주지 않는다."""
    _, am = modules
    frame = _candidates(11, 50, 6)
    cache = {}
    K = frame["cluster"].nunique()
    rng = np.random.default_rng(3)
    for _ in range(30):
        frame = frame.copy()
        frame.iloc[int(rng.integers(0, len(frame))), frame.columns.get_loc("cluster")] = int(rng.integers(0, 6))
        with_cache = am.compute_objective(frame, K, CLUSTER_ALPHA, CLUSTER_BETA, CLUSTER_GAMMA, cache=cache)
        without = am.compute_objective(frame, K, CLUSTER_ALPHA, CLUSTER_BETA, CLUSTER_GAMMA)
        assert with_cache == without       # 부동소수 마지막 자리까지 같다
    assert cache, "캐시가 쓰이지 않았다"
