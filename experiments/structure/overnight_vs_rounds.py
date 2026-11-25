"""새벽 1회 재배치와 하루 네 회차 재배치 가운데 어느 쪽이 하루 결품을 더 줄이나, 그 대가는 얼마인가
(EXPERIMENTS 74장, 사전 등록 2026-11-24).

왜 재나
  원고 2.2.1절 끝에 "야간에 한 번 재배치하는 계획과 성능을 견주지는 않았다"고 적혀 있다. 타슈의 앞선 재배치 연구(임동순, 2016)는
  이용이 멈춘 야간에 한 번 재배치하는 정적 문제였다. 발표에서 "새벽 1회가 아니라 낮에 여러 번 재배치해 실효성이 높다"고 말하려면
  같은 자료 · 같은 자로 두 구조를 견준 값이 있어야 한다. 결과가 어느 쪽으로 나오든 그대로 적는다.

무엇을 견주나 (결과를 보기 전에 정했다. 바꾸지 말 것)
  A   새벽 1회: 05시 직전에 한 번 계획한다. 목표 재고는 같은 식(μ + zσ, z = 1.99)을 05 ~ 20시 하루 순수요(창 `_05_20`)에
      적용해 정한다. 작업 대상 선정 · 군집 · ILP · 그리디는 운영 함수 그대로다. 그 뒤로는 재배치하지 않는다.
  B   네 회차(현행): 05 · 10 · 15 · 20시(`_05_10` → `_10_15` → `_15_20` → `_20_24`)마다 계획한다. 71장 `multi_period.run_day`의
      정책 M을 그대로 부른다. r회차 계획 재고는 S_1 = 스냅샷, S_{r+1} = 날들의 r회차 끝 재고 평균이고, 날마다 r회차 시작 재고는
      앞 회차가 끝난 복원 재고에 집행 증감을 더한 것이다(원고 3.11의 '회차마다 같은 스냅샷'과 다르다. 이 실험 안에서만 이렇게 한다).
  B0  재배치 없음(효율 지표의 기준)
  계절 보정은 원고 6.4처럼 두 안 모두 끈다(warmup 0). 수거 대수 학습(K)은 실험 경로라 섞이지 않는다.

자료 · 채점
  원고 6.4와 같다: 정본 스냅샷 `2026-08-11 real`을 날마다 05시 재고로, 부록 A의 19개월 평일, 씨앗 42 · 7 · 13. 계획 통계와 채점은 같은 달.
  결품 · 포화 = 05 ~ 20시(시각 5 ~ 19) 동안 재고 0 · 거치대 가득인 시간, 모집단은 스냅샷과 그 달 순수요가 겹치는 모든 대여소(고정,
  세 갈래 같음), 대여소 · 일 평균. 궤적 규칙은 step4 `_simulate_stock`과 같다(첫 사례에서 맞대 확인한다).
  20 ~ 24시는 찍기만 한다(00 ~ 05시는 다음 날짜의 행이라 이어 붙이지 않는다).
  비용 = 옮겨 끝낸 대수(min(수거, 배송), route_stats의 bikes_done), 이동거리, 차량 운행 수(회차마다 군집 수의 합), 가장 긴 운행 시간.
  B는 05 ~ 20시에 영향을 주는 앞 세 회차와 20시 회차를 나눠 적는다.

판정 (사전 등록)
  달 단위 19쌍(시드 셋을 달마다 평균)에서 짝 차 d = 결품_B − 결품_A의 중앙값 < 0이고 윌콕슨 부호순위검정(양측) p < 0.05이면 통과.
  57쌍(달 × 씨앗) 값, 포화, 비용, '이동거리 100km당 결품 감소'(B0 대비 하루 결품 감소의 대여소 · 시간 합 / km × 100)는 함께 찍되
  판정에 쓰지 않는다.

찍기만 (판정에 쓰지 않음)
  관측 재고(stock_history, 47장 하네스의 자료)가 있는 평일마다, 그날 05시 관측 재고로 A와 B(05 · 10 · 15시)를 세우고, 정시 관측
  재고의 차(s_h − s_{h+1})를 그 시각의 순유출로 보아 05 ~ 20시를 굴린다. 계획 통계는 26년 03월 평일 순수요, 씨앗 42. B의 r회차 계획
  재고는 그날의 복원 재고다(날마다 따로 계획한다). 모집단은 그날 정시 16개(05 ~ 20시)가 모두 관측된 대여소.
  관측 흐름에는 공사의 실제 재배치와 빈 동안 못 빌린 수요의 절단이 그대로 들어 있어 두 안에 똑같이 걸린다. 방향만 본다.

실행
  python experiments/structure/overnight_vs_rounds.py --sanity      # 입력 점검: B가 71장 원자료를 재현하나, A가 계획을 내나(결품은 찍지 않는다)
  python experiments/structure/overnight_vs_rounds.py --periods "<달들>" --out <CSV>   # 달을 나눠 함께 돌린다
  python experiments/structure/overnight_vs_rounds.py --summary-only <CSV> [<CSV> ...]
  python experiments/structure/overnight_vs_rounds.py --observed --out <CSV>             # 찍기만: 관측 재고의 날
"""
import argparse
import contextlib
import io
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import project_config  # noqa: E402,F401  (콘솔 인코딩을 먼저 맞춘다)

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import db  # noqa: E402
from project_config import duration_hours, holiday_mask  # noqa: E402
from experiments._shared import CANONICAL_RUN_LABEL, load_baseline  # noqa: E402
from experiments.structure import multi_period as mp  # noqa: E402
from experiments.baseline.integrated_repeat import PERIODS, signed_rank  # noqa: E402

SEEDS = (42, 7, 13)
NIGHT_WINDOW = "_05_20"                    # A의 목표 재고 창
DAY_HOURS = list(range(5, 20))             # 채점: 05 ~ 20시
EVE_HOURS = list(range(20, 24))            # 찍기만: 20 ~ 24시
DAY_ROUNDS = mp.ROUNDS[:3]                 # 05 ~ 20시에 영향을 주는 B의 회차
ARMS = ("B0", "A", "B")
P_LEVEL = 0.05
OBS_PERIOD = "26년 03월"                   # 찍기만: 계획 통계
OBS_UNTIL = "2026-11-24 00:00"             # 찍기만: 관측 자료 끝(등록 때 고정)
OBS_SEED = 42
EMPTY = pd.DataFrame()


# ---------------------------------------------------------------- 궤적

def roll(merged: pd.DataFrame, start: pd.Series, cap: pd.Series, hours: list):
    """clip(재고 − 순수요, 0, 거치대)로 굴린다. 결품 · 포화 시간(행별)과 끝 재고. `_simulate_stock`과 같은 규칙."""
    stock = start.astype(float).copy()
    out = np.zeros(len(stock), dtype=int)
    sat = np.zeros(len(stock), dtype=int)
    for hour in hours:
        column = f"net_{hour:02d}"
        if column not in merged.columns:
            continue
        stock = (stock - merged[column]).clip(lower=0).clip(upper=cap)
        out += (stock <= 0).to_numpy().astype(int)
        sat += (stock >= cap).to_numpy().astype(int)
    return out, sat, stock


def check_roll(bc, merged, start, cap, hours, checked):
    """첫 사례에서 step4 `_simulate_stock`과 결품 · 포화 수가 같은지 본다(어긋나면 멈춘다)."""
    if checked.get("roll"):
        return
    mine_out, mine_sat, _ = roll(merged, start, cap, hours)
    ref = bc.kpi_mod._simulate_stock(merged, start, cap, hours)
    if int(mine_out.sum()) != int(ref["stockout"].sum()) or int(mine_sat.sum()) != int(ref["saturated"].sum()):
        raise SystemExit(f"궤적 규칙이 _simulate_stock과 다르다: 결품 {mine_out.sum()} 대 {ref['stockout'].sum()}, "
                         f"포화 {mine_sat.sum()} 대 {ref['saturated'].sum()}")
    checked["roll"] = True


def plan_once(bc, step1, solver, net, st_plan, window, seed):
    """운영 함수 그대로 한 번 계획한다. (작업 대상, 경로 행)."""
    base = bc.build_candidates(net, st_plan, window, None, EMPTY, 0, step1)
    if base.empty:
        return base, pd.DataFrame()
    _clustered, routes = bc.plan_with_clusters(base.copy(), step1, solver, adjust=True, seed=seed)
    return base, routes


# ---------------------------------------------------------------- 19개월 사례

def run_case(bc, step1, solver, net, st_info, period, seed, checked):
    """한 (달, 씨앗)의 세 갈래. 갈래마다 한 행."""
    merged = net.merge(st_info[["station_id", "parking_lot", "stock"]], on="station_id", how="inner")
    cap = merged["parking_lot"].astype(float)
    stock0 = merged["stock"].astype(float)
    stations = int(merged["station_id"].nunique())
    days = int(merged["날짜"].nunique())
    denom = stations * days
    common = {"period": period, "seed": seed, "stations": stations, "days": days}
    rows = []

    # B0
    check_roll(bc, merged, stock0, cap, DAY_HOURS, checked)
    out, sat, end = roll(merged, stock0, cap, DAY_HOURS)
    b0_out, b0_sat = out.copy(), sat.copy()
    eo, es, _ = roll(merged, end, cap, EVE_HOURS)
    rows.append({**common, "arm": "B0", "stockout": out.sum() / denom, "saturation": sat.sum() / denom,
                 "stockout_eve": eo.sum() / denom, "saturation_eve": es.sum() / denom,
                 "moved": 0, "km": 0.0, "trips": 0, "max_min": 0.0, "over": 0})

    # A: 05시 직전에 한 번, 05 ~ 20시 목표
    t0 = time.time()
    st_plan = st_info.copy()
    st_plan["stock"] = st_plan["stock"].round()          # 71장 run_day의 첫 회차와 같은 계획 재고
    base, routes = plan_once(bc, step1, solver, net, st_plan, NIGHT_WINDOW, seed)
    a_sec = time.time() - t0
    delta = bc.executed_delta(routes)
    stats = bc.route_stats(routes)
    start = stock0 + merged["station_id"].map(delta).fillna(0).astype(float)
    shortfall = float((-start).clip(lower=0).sum())
    overfill = float((start - cap).clip(lower=0).sum())
    out, sat, end = roll(merged, start, cap, DAY_HOURS)
    eo, es, _ = roll(merged, end, cap, EVE_HOURS)
    rows.append({**common, "arm": "A", "stockout": out.sum() / denom, "saturation": sat.sum() / denom,
                 "stockout_eve": eo.sum() / denom, "saturation_eve": es.sum() / denom,
                 "moved": int(stats["bikes_done"]), "km": float(stats["km"]), "trips": int(stats["vehicles"]),
                 "max_min": float(stats["max_min"]), "over": int(stats["over"]), "cand_n": int(len(base)),
                 # merged는 (대여소, 날) 행이라 합이 이미 그 달 모든 날의 합이다(B의 run_day와 같은 단위).
                 # 2026-11-24 첫 실행은 여기에 일수를 한 번 더 곱했다(찍기만 열, 판정과 무관). 고친 뒤 다시 돌렸다
                 "shortfall": shortfall, "overfill": overfill, "plan_sec": a_sec})

    a_out, a_sat = out.copy(), sat.copy()
    a_cand = set(base["station_id"]) if not base.empty else set()

    # B: 71장 정책 M 그대로(05 → 10 → 15 → 20 → 24).
    # 덧붙임(2026-11-25, 사용자 요청 '합집합으로 다시 돌려 봐'): 재배치 대상 합집합 모집단을 내려고 run_day 안의
    # 작업 대상과 집행 증감을 가로채 담는다. run_day의 계산은 바꾸지 않는다(담기만 한다).
    captured = {"cand": [], "delta": []}
    orig_build, orig_delta = bc.build_candidates, bc.executed_delta

    def keep_build(*a, **k):
        got = orig_build(*a, **k)
        captured["cand"].append(got)
        return got

    def keep_delta(routes):
        got = orig_delta(routes)
        captured["delta"].append(got)
        return got

    t0 = time.time()
    bc.build_candidates, bc.executed_delta = keep_build, keep_delta
    try:
        recs = mp.run_day(bc, step1, solver, net, st_info, seed, "M", period, checked)
    finally:
        bc.build_candidates, bc.executed_delta = orig_build, orig_delta
    b_sec = time.time() - t0
    if len(captured["cand"]) != len(mp.ROUNDS) or len(captured["delta"]) != len(mp.ROUNDS):
        raise SystemExit("run_day가 회차마다 작업 대상 · 집행 증감을 한 번씩 부르지 않았다")
    # B의 앞 세 회차를 같은 규칙으로 다시 굴려 행별 결품 · 포화를 얻는다(합이 run_day와 같아야 한다)
    day_stock = stock0.copy()
    b_out = np.zeros(len(merged), dtype=int)
    b_sat = np.zeros(len(merged), dtype=int)
    for i, duration in enumerate(DAY_ROUNDS):
        start_b = day_stock + merged["station_id"].map(captured["delta"][i]).fillna(0).astype(float)
        o, s_, day_stock = roll(merged, start_b, cap, duration_hours(duration))
        b_out, b_sat = b_out + o, b_sat + s_
    b_cand = set().union(*(set(c["station_id"]) for c in captured["cand"][:len(DAY_ROUNDS)] if not c.empty))
    by = {r["round"]: r for r in recs}
    if by[mp.ROUNDS[0]]["stations"] != stations or by[mp.ROUNDS[0]]["days"] != days:
        raise SystemExit("B의 모집단이 A · B0와 다르다")
    day = [by[d] for d in DAY_ROUNDS]
    eve = by[mp.ROUNDS[3]]
    rows.append({**common, "arm": "B",
                 "stockout": sum(r["stockout_h"] for r in day) / denom,
                 "saturation": sum(r["saturated_h"] for r in day) / denom,
                 "stockout_eve": eve["stockout_h"] / denom, "saturation_eve": eve["saturated_h"] / denom,
                 "moved": sum(r["moved"] for r in day), "km": sum(r["km"] for r in day),
                 "trips": sum(r["vehicles"] for r in day), "max_min": max(r["max_min"] for r in day),
                 "over": sum(r["over"] for r in day), "cand_n": sum(r["cand_n"] for r in day),
                 "shortfall": sum(r["shortfall"] for r in day), "overfill": sum(r["overfill"] for r in day),
                 "moved_r20": eve["moved"], "km_r20": eve["km"], "trips_r20": eve["vehicles"],
                 "max_min_r20": eve["max_min"], "plan_sec": b_sec,
                 **{f"moved_{d}": by[d]["moved"] for d in DAY_ROUNDS}})
    if int(b_out.sum()) != int(sum(r["stockout_h"] for r in day)) or int(b_sat.sum()) != int(sum(r["saturated_h"] for r in day)):
        raise SystemExit("B를 다시 굴린 결품 · 포화가 run_day 합과 다르다")

    # 덧붙임(2026-11-25, 찍기만): 재배치 대상 합집합(A의 대상 ∪ B 앞 세 회차의 대상) 위의 05 ~ 20시 결품 · 포화
    union = a_cand | b_cand
    mask = merged["station_id"].isin(union).to_numpy()
    n_u = int(merged.loc[mask, "station_id"].nunique())
    denom_u = max(n_u * days, 1)
    extra = {"union_n": n_u, "union_a_only": len(a_cand - b_cand), "union_b_only": len(b_cand - a_cand),
             "union_both": len(a_cand & b_cand)}
    for row, (o, s_) in zip(rows, ((b0_out, b0_sat), (a_out, a_sat), (b_out, b_sat))):
        row.update(extra, stockout_u=o[mask].sum() / denom_u, saturation_u=s_[mask].sum() / denom_u)
    return rows


# ---------------------------------------------------------------- 판정

def paired(frame: pd.DataFrame, column: str, left: str = "B", right: str = "A") -> pd.Series:
    """(달, 씨앗) 짝 차 left − right."""
    a = frame[frame["arm"] == left].set_index(["period", "seed"])[column]
    b = frame[frame["arm"] == right].set_index(["period", "seed"])[column]
    keys = a.index.intersection(b.index)
    return (a.loc[keys] - b.loc[keys]).astype(float)


def monthly(diff: pd.Series) -> pd.Series:
    return diff.groupby(level="period").mean()


def efficiency(frame: pd.DataFrame, arm: str, km_col: str = "km") -> float:
    """B0 대비 하루 결품 감소(대여소 · 시간 합) / 이동거리 100km. (달, 씨앗) 합으로 낸다."""
    b0 = frame[frame["arm"] == "B0"].set_index(["period", "seed"])
    x = frame[frame["arm"] == arm].set_index(["period", "seed"])
    keys = b0.index.intersection(x.index)
    gain = ((b0.loc[keys, "stockout"] - x.loc[keys, "stockout"]) * x.loc[keys, "stations"]).sum()
    km = x.loc[keys, km_col].sum()
    return float(gain / km * 100) if km else float("nan")


def summarize(frame: pd.DataFrame) -> dict:
    cases = frame[["period", "seed"]].drop_duplicates()
    print("\n" + "=" * 100)
    print(f"사례 {len(cases)}개 (달 {cases['period'].nunique()} × 씨앗 {cases['seed'].nunique()})")
    pops = frame.groupby(["period", "seed"])["stations"].nunique()
    print(f"모집단: 사례마다 세 갈래의 대여소 수가 같은 사례 {(pops == 1).sum()}/{len(pops)} · "
          f"달마다 {frame['stations'].min()} ~ {frame['stations'].max()}곳")
    print("=" * 100)

    g = frame.groupby("arm")
    cols = ["stockout", "saturation", "stockout_eve", "saturation_eve", "moved", "km", "trips", "max_min", "over"]
    print("\n갈래 평균 (사례 평균. 결품 · 포화는 대여소 · 일 평균 시간, 05 ~ 20시 / 20 ~ 24시)")
    print(g[cols].mean().reindex(list(ARMS)).round(4).to_string())
    b = frame[frame["arm"] == "B"]
    if "moved_r20" in b.columns:
        print(f"\nB의 20시 회차(채점 밖, 찍기만): 옮긴 대수 {b['moved_r20'].mean():.1f} · 거리 {b['km_r20'].mean():.1f}km · "
              f"운행 {b['trips_r20'].mean():.1f}대 · 가장 긴 운행 {b['max_min_r20'].mean():.0f}분(평균)")
        print("B 회차별 옮긴 대수: " + " · ".join(f"{d} {b[f'moved_{d}'].mean():.1f}" for d in DAY_ROUNDS))
    for arm in ("A", "B"):
        x = frame[frame["arm"] == arm]
        if "shortfall" in x.columns:
            print(f"{arm}: 그날 재고보다 많이 뺀 양(달 합, 평균) {x['shortfall'].mean():.1f}대 · 거치대를 넘게 채운 양 "
                  f"{x['overfill'].mean():.1f}대")

    # 판정: 달 단위 19쌍
    d57 = paired(frame, "stockout")
    d19 = monthly(d57)
    p19 = signed_rank(d19)
    passed = bool(d19.median() < 0 and p19 < P_LEVEL)
    print("\n" + "-" * 100)
    print("판정 (사전 등록): 달 단위 짝 차 d = 결품_B − 결품_A, 중앙값 < 0 · 부호순위(양측) p < 0.05")
    print(f"  19쌍: 중앙값 {d19.median():+.4f}h · 평균 {d19.mean():+.4f}h · B가 낮은 달 {(d19 < 0).sum()}/{len(d19)} · "
          f"p = {p19:.2e}")
    print(f"  → {'통과' if passed else '실패'}")
    print("-" * 100)

    # 찍기만
    p57 = signed_rank(d57)
    print(f"\n찍기만 57쌍: 중앙값 {d57.median():+.4f}h · 평균 {d57.mean():+.4f}h · B가 낮은 쌍 {(d57 < 0).sum()}/{len(d57)} · "
          f"p = {p57:.2e}")
    for col, name in (("saturation", "포화"), ("stockout_eve", "20 ~ 24시 결품"), ("saturation_eve", "20 ~ 24시 포화")):
        dd = paired(frame, col)
        m = monthly(dd)
        print(f"  {name}: 57쌍 중앙값 {dd.median():+.4f}h (p {signed_rank(dd):.2e}) · 19쌍 중앙값 {m.median():+.4f}h "
              f"(p {signed_rank(m):.2e}, B가 높은 달 {(m > 0).sum()}/{len(m)})")
    for col, name in (("moved", "옮긴 대수"), ("km", "이동거리(km)"), ("trips", "차량 운행 수"), ("max_min", "가장 긴 운행(분)")):
        a = frame[frame["arm"] == "A"][col].mean()
        bb = frame[frame["arm"] == "B"][col].mean()
        print(f"  {name}: A {a:.1f} · B(05 · 10 · 15시) {bb:.1f} · 비 {bb / a if a else float('nan'):.2f}배")
    print(f"  이동거리 100km당 하루 결품 감소(B0 대비, 대여소 · 시간): A {efficiency(frame, 'A'):.1f} · "
          f"B(05 · 10 · 15시) {efficiency(frame, 'B'):.1f}")
    b0 = frame[frame["arm"] == "B0"]["stockout"].mean()
    for arm in ("A", "B"):
        x = frame[frame["arm"] == arm]["stockout"].mean()
        print(f"  B0 대비 결품 감소: {arm} {b0 - x:.4f}h ({(b0 - x) / b0 * 100:.1f}%)")

    if "stockout_u" in frame.columns:
        u = frame.drop_duplicates(["period", "seed"])
        print(f"\n덧붙임(찍기만, 2026-11-25): 재배치 대상 합집합 모집단 · 사례당 {u['union_n'].min()} ~ {u['union_n'].max()}곳 "
              f"(평균 {u['union_n'].mean():.1f} · A만 {u['union_a_only'].mean():.1f} · B만 {u['union_b_only'].mean():.1f} · "
              f"둘 다 {u['union_both'].mean():.1f})")
        gu = frame.groupby("arm")[["stockout_u", "saturation_u"]].mean().reindex(list(ARMS))
        print(gu.round(4).to_string())
        b0u = gu.loc["B0", "stockout_u"]
        for arm in ("A", "B"):
            x = gu.loc[arm, "stockout_u"]
            print(f"  B0 대비 결품 감소: {arm} {b0u - x:.4f}h ({(b0u - x) / b0u * 100:.1f}%)")
        for col, name in (("stockout_u", "결품"), ("saturation_u", "포화")):
            dd = paired(frame, col)
            m = monthly(dd)
            print(f"  {name} B − A: 57쌍 중앙값 {dd.median():+.4f}h (p {signed_rank(dd):.2e}, B가 낮은 쌍 {(dd < 0).sum()}/{len(dd)}) · "
                  f"19쌍 중앙값 {m.median():+.4f}h (p {signed_rank(m):.2e}, B가 낮은 달 {(m < 0).sum()}/{len(m)})")

    print("\n달별 (시드 평균, 05 ~ 20시 결품)")
    table = frame.groupby(["period", "arm"])["stockout"].mean().unstack()[list(ARMS)]
    table["B − A"] = table["B"] - table["A"]
    order = [p for p in PERIODS if p in table.index]
    print(table.loc[order].round(4).to_string())
    return {"passed": passed, "median19": float(d19.median()), "p19": p19}


# ---------------------------------------------------------------- 찍기만: 관측 재고의 날

def load_observed(conn, until: str):
    """정시(05 ~ 20시) 관측 재고를 (날짜, 시) × 대여소로. 하루 30틱 이상인 평일만."""
    ticks = pd.read_sql("SELECT substr(observed_at, 1, 10) AS d, COUNT(DISTINCT observed_at) AS n FROM stock_history "
                        "WHERE observed_at < ? GROUP BY d", conn, params=(until,))
    ticks = ticks[ticks["n"] >= 30]
    hol = holiday_mask(pd.Series(pd.to_datetime(ticks["d"]))).to_numpy()
    days = sorted(ticks.loc[~hol, "d"])
    raw = pd.read_sql("SELECT observed_at, station_id, stock FROM stock_history WHERE observed_at < ? "
                      "AND substr(observed_at, 15, 2) = '00' AND CAST(substr(observed_at, 12, 2) AS INTEGER) BETWEEN 5 AND 20",
                      conn, params=(until,))
    raw["d"] = raw["observed_at"].str[:10]
    raw["h"] = raw["observed_at"].str[11:13].astype(int)
    raw = raw[raw["d"].isin(days)]
    return days, raw


def observed_day(bc, step1, solver, net, st_info, obs: pd.DataFrame, day: str):
    """한 관측일의 B0 · A · B(05 · 10 · 15시). None이면 그날을 건너뛴다."""
    wide = obs.pivot_table(index="station_id", columns="h", values="stock")
    hours = list(range(5, 21))
    if any(h not in wide.columns for h in hours):
        return None
    info = st_info.set_index("station_id")
    cap_all = info["parking_lot"]
    full = wide[hours].dropna()
    pop = full.index[full.index.isin(cap_all[cap_all > 0].index)]
    if len(pop) < 0.5 * len(info):
        return None
    s = full.loc[pop]
    cap = cap_all.loc[pop].astype(float)
    flows = pd.DataFrame({f"net_{h:02d}": (s[h] - s[h + 1]).to_numpy() for h in range(5, 20)}, index=pop)
    flows = flows.reset_index().rename(columns={"index": "station_id"})
    cap_r = pd.Series(cap.to_numpy(), index=flows.index)

    def stock_at(hour, sim=None):
        """계획 재고: 모집단은 복원 재고, 그 밖은 그 시각 관측, 관측이 없으면 비운다."""
        plan = st_info.copy()
        seen = wide[hour] if hour in wide.columns else pd.Series(dtype=float)
        plan["stock"] = plan["station_id"].map(seen).round()
        if sim is not None:
            plan.loc[plan["station_id"].isin(sim.index), "stock"] = plan["station_id"].map(sim).round()
        return plan

    def apply(start, routes):
        delta = bc.executed_delta(routes)
        return start + flows["station_id"].map(delta).fillna(0).astype(float)

    start0 = pd.Series(s[5].to_numpy(), index=flows.index)
    n = len(pop)
    rows = []
    out, sat, _ = roll(flows, start0, cap_r, DAY_HOURS)
    rows.append({"day": day, "arm": "B0", "stations": n, "stockout": out.sum() / n, "saturation": sat.sum() / n,
                 "moved": 0, "km": 0.0, "trips": 0})

    _b, routes = plan_once(bc, step1, solver, net, stock_at(5), NIGHT_WINDOW, OBS_SEED)
    st = bc.route_stats(routes)
    out, sat, _ = roll(flows, apply(start0, routes), cap_r, DAY_HOURS)
    rows.append({"day": day, "arm": "A", "stations": n, "stockout": out.sum() / n, "saturation": sat.sum() / n,
                 "moved": st["bikes_done"], "km": st["km"], "trips": st["vehicles"]})

    stock, tot_out, tot_sat, moved, km, trips = start0.copy(), 0, 0, 0, 0.0, 0
    for duration in DAY_ROUNDS:
        hrs = duration_hours(duration)
        sim = pd.Series(stock.to_numpy(), index=flows["station_id"])
        _b, routes = plan_once(bc, step1, solver, net, stock_at(hrs[0], sim), duration, OBS_SEED)
        st = bc.route_stats(routes)
        moved, km, trips = moved + st["bikes_done"], km + st["km"], trips + st["vehicles"]
        out, sat, stock = roll(flows, apply(stock, routes), cap_r, hrs)
        tot_out, tot_sat = tot_out + out.sum(), tot_sat + sat.sum()
    rows.append({"day": day, "arm": "B", "stations": n, "stockout": tot_out / n, "saturation": tot_sat / n,
                 "moved": moved, "km": km, "trips": trips})
    return rows


def summarize_observed(frame: pd.DataFrame) -> None:
    a = frame[frame["arm"] == "A"].set_index("day")
    b = frame[frame["arm"] == "B"].set_index("day")
    b0 = frame[frame["arm"] == "B0"].set_index("day")
    d = (b["stockout"] - a["stockout"]).dropna()
    ds = (b["saturation"] - a["saturation"]).dropna()
    print("\n" + "=" * 100)
    print(f"찍기만: 관측 재고의 평일 {len(d)}일 (모집단 {int(a['stations'].min())} ~ {int(a['stations'].max())}곳, 계획 통계 "
          f"{OBS_PERIOD}, 씨앗 {OBS_SEED})")
    print("=" * 100)
    print(frame.groupby("arm")[["stockout", "saturation", "moved", "km", "trips"]].mean().reindex(list(ARMS))
          .round(4).to_string())
    print(f"결품 B − A: 중앙값 {d.median():+.4f}h · B가 낮은 날 {(d < 0).sum()}/{len(d)} · 부호순위 p {signed_rank(d):.2e}")
    print(f"포화 B − A: 중앙값 {ds.median():+.4f}h · B가 높은 날 {(ds > 0).sum()}/{len(ds)} · 부호순위 p {signed_rank(ds):.2e}")
    print(f"B0 대비 결품 감소: A {(b0['stockout'] - a['stockout']).mean():.4f}h · B {(b0['stockout'] - b['stockout']).mean():.4f}h")


# ---------------------------------------------------------------- 실행

def prepare():
    with contextlib.redirect_stdout(io.StringIO()):
        bc = load_baseline()
    step1 = bc.load_step1()
    bc.align_day_type("weekday", bc.ilp_mod, bc.vrp_mod, bc.kpi_mod, step1)
    solver = bc.ilp_mod.build_solver()
    return bc, step1, solver


def save(rows, out):
    if out:
        tmp = f"{out}.tmp"
        pd.DataFrame(rows).to_csv(tmp, index=False, encoding="utf-8")
        os.replace(tmp, out)


def sanity() -> int:
    """B가 71장 원자료(25년 11월 · 씨앗 42 · 정책 M)를 재현하나, A가 계획을 내나. 결품 비교는 찍지 않는다."""
    bc, step1, solver = prepare()
    period, seed = "25년 11월", 42
    net, st_info, _w = bc.load_inputs(period, CANONICAL_RUN_LABEL, "weekday", 0, "")
    bad = 0
    recs = mp.run_day(bc, step1, solver, net, st_info, seed, "M", period, {})
    ref_path = ROOT / "experiments" / "structure" / "multi_period_261121.csv"
    if ref_path.exists():
        ref = pd.read_csv(ref_path)
        ref = ref[(ref["period"] == period) & (ref["seed"] == seed) & (ref["policy"] == "M")].set_index("round")
        for r in recs:
            x = ref.loc[r["round"]]
            same = (r["stockout_h"] == x["stockout_h"] and r["saturated_h"] == x["saturated_h"]
                    and r["moved"] == x["moved"] and abs(r["km"] - x["km"]) < 1e-6)
            bad += not same
            print(f"  B {r['round']}: 결품 시간 합 {r['stockout_h']:.0f} 대 71장 {x['stockout_h']:.0f} · 옮긴 대수 {r['moved']} 대 "
                  f"{int(x['moved'])} → {'같다' if same else '다르다'}")
    else:
        print(f"  71장 원자료가 없어 재현은 보지 못했다: {ref_path}")
    st_plan = st_info.copy()
    st_plan["stock"] = st_plan["stock"].round()
    base, routes = plan_once(bc, step1, solver, net, st_plan, NIGHT_WINDOW, seed)
    print(f"  A({NIGHT_WINDOW}): 작업 대상 {len(base)}곳 (수거 {(base['rebal_qty'] < 0).sum()} · 배송 {(base['rebal_qty'] > 0).sum()}) · "
          f"경로 행 {len(routes)}")
    bad += routes.empty
    merged = net.merge(st_info[["station_id", "parking_lot", "stock"]], on="station_id", how="inner")
    check_roll(bc, merged, merged["stock"].astype(float), merged["parking_lot"].astype(float), DAY_HOURS, {})
    print("  궤적 규칙: _simulate_stock과 같다")
    with db.session() as conn:
        days, obs = load_observed(conn, OBS_UNTIL)
    usable = 0
    for day in days:
        wide = obs[obs["d"] == day].pivot_table(index="station_id", columns="h", values="stock")
        if all(h in wide.columns for h in range(5, 21)) and len(wide[list(range(5, 21))].dropna()) >= 0.5 * len(st_info):
            usable += 1
    print(f"  관측 재고: 하루 30틱 이상 평일 {len(days)}일 중 05 ~ 20시 정시가 대여소 절반 이상 모두 관측된 날 {usable}일")
    print("입력 점검 " + ("✅" if bad == 0 else f"❌ {bad}건"))
    return 0 if bad == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="새벽 1회 대 하루 네 회차 (사전 등록 2026-11-24)")
    parser.add_argument("--periods", default=",".join(PERIODS), help="달(쉼표 구분, 기본: 부록 A의 19개월)")
    parser.add_argument("--out", default="", help="사례별 결과 CSV(사례마다 덮어쓴다)")
    parser.add_argument("--sanity", action="store_true", help="입력 점검만")
    parser.add_argument("--summary-only", nargs="+", default=None, help="이미 만든 CSV(여럿)로 판정만 다시")
    parser.add_argument("--observed", action="store_true", help="찍기만: 관측 재고의 날로 같은 비교")
    parser.add_argument("--observed-summary", nargs="+", default=None, help="찍기만 CSV로 요약만 다시")
    args = parser.parse_args()

    if args.summary_only:
        summarize(pd.concat([pd.read_csv(f) for f in args.summary_only], ignore_index=True))
        return 0
    if args.observed_summary:
        summarize_observed(pd.concat([pd.read_csv(f) for f in args.observed_summary], ignore_index=True))
        return 0
    if args.sanity:
        return sanity()

    bc, step1, solver = prepare()
    rows = []
    started = time.time()
    if args.observed:
        net, st_info, _w = bc.load_inputs(OBS_PERIOD, CANONICAL_RUN_LABEL, "weekday", 0, "")
        with db.session() as conn:
            days, obs = load_observed(conn, OBS_UNTIL)
        print(f"관측 평일 {len(days)}일 ({days[0]} ~ {days[-1]}, {OBS_UNTIL} 전)", flush=True)
        for day in days:
            got = observed_day(bc, step1, solver, net, st_info, obs[obs["d"] == day], day)
            if got is None:
                print(f"  [건너뜀] {day}: 05 ~ 20시 정시 관측이 모자란다", flush=True)
                continue
            rows.extend(got)
            save(rows, args.out)
            print(f"  [{day}] 끝 · 누적 {time.time() - started:.0f}초", flush=True)
        summarize_observed(pd.DataFrame(rows))
        return 0

    periods = [p.strip() for p in args.periods.split(",") if p.strip()]
    checked = {}
    for period in periods:
        net, st_info, _w = bc.load_inputs(period, CANONICAL_RUN_LABEL, "weekday", 0, "")
        for seed in SEEDS:
            t0 = time.time()
            rows.extend(run_case(bc, step1, solver, net, st_info, period, seed, checked))
            save(rows, args.out)
            print(f"  [{period} 씨앗 {seed}] {time.time() - t0:.0f}초 · 누적 {time.time() - started:.0f}초", flush=True)
    summarize(pd.DataFrame(rows))
    if args.out:
        print(f"\n결과를 저장했습니다: {args.out}")
    return 0


if __name__ == "__main__":
    project_config.exit_if_help(__doc__)
    raise SystemExit(main())
