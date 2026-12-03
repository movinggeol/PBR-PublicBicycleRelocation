"""숫자 환경변수 파싱 검증 (1.26.125에서 발견, 1.26.144에서 고침).

**지키려는 것은 값이 아니라 문구다.** `PBR_*` 스무 개가 날것으로
`int(os.getenv(...))`를 부르고 있었는데, 잘못된 값을 주면 `project_config`를
import 하는 순간 *"invalid literal for int() with base 10: 'abc'"* 로 죽었다 —
**어느 변수 탓인지가 그 문구에 없다.** 스무 개 중 하나를 잘못 준 사용자는
스택 추적을 읽고 줄 번호를 세는 수밖에 없었다.

그래서 이 테스트가 확인하는 것은 *"오류가 나는가"* 가 아니라
**"오류 문구에 변수 이름이 있는가"** 다.
"""
import pytest

from project_config import env_float, env_int


def test_안_주면_기본값을_쓴다(monkeypatch):
    monkeypatch.delenv("PBR_TEST_INT", raising=False)
    monkeypatch.delenv("PBR_TEST_FLOAT", raising=False)
    assert env_int("PBR_TEST_INT", 42) == 42
    assert env_float("PBR_TEST_FLOAT", 1.99) == 1.99


def test_주면_그_값을_쓴다_공백은_턴다(monkeypatch):
    monkeypatch.setenv("PBR_TEST_INT", " 7 ")
    monkeypatch.setenv("PBR_TEST_FLOAT", " 2.5 ")
    assert env_int("PBR_TEST_INT", 42) == 7
    assert env_float("PBR_TEST_FLOAT", 1.99) == 2.5


@pytest.mark.parametrize("name,value", [
    ("PBR_CLUSTER_SEED", "abc"),
    ("PBR_ADJUST_MAX_ITER", "2.5"),      # 정수 자리에 실수도 오류다
])
def test_정수가_아니면_변수_이름을_밝히고_죽는다(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError) as err:
        env_int(name, 42)
    assert name in str(err.value), "어느 변수 탓인지 문구에 있어야 한다"
    assert value in str(err.value), "무엇을 줬는지도 함께 보여야 한다"


def test_실수가_아니면_변수_이름을_밝히고_죽는다(monkeypatch):
    monkeypatch.setenv("PBR_TARGET_Z", "많이")
    with pytest.raises(ValueError) as err:
        env_float("PBR_TARGET_Z", 1.99)
    assert "PBR_TARGET_Z" in str(err.value)
    assert "많이" in str(err.value)


def test_빈_값은_기본값이_아니라_오류다(monkeypatch):
    """값을 주려다 비운 것과 아예 안 준 것을 가를 수 없다 — 조용히 도는 쪽이 나쁘다."""
    monkeypatch.setenv("PBR_TARGET_Z", "")
    with pytest.raises(ValueError) as err:
        env_float("PBR_TARGET_Z", 1.99)
    assert "PBR_TARGET_Z" in str(err.value)

# ---------------------------------------------------------------------------
# 출발 리드 `PBR_DEPART_LEAD_MINUTES` (2026-10-14 — EXPERIMENTS 51장 · 사용자 결정)
#
# 0은 끄는 값이다(원고 수치 재현). 범위 밖은 조용히 자르지 않고 멈춘다 —
# 300분을 넘겨 당기면 출발이 앞 회차와 겹치는데, 잘라서 돌면 흔적이 안 남는다.
# ---------------------------------------------------------------------------

def test_출발_리드_기본은_30분이고_회차_시작에서_뺀다(monkeypatch):
    import project_config as pc

    monkeypatch.delenv("PBR_DEPART_LEAD_MINUTES", raising=False)
    assert pc._depart_lead_minutes() == pc.DEFAULT_DEPART_LEAD_MINUTES == 30
    # 출발 = 회차 시작 − 리드. `_05_10`이면 04:30이다(현장 앱 · step3 지도가 이 식으로 센다).
    assert pc.duration_start_hour("_05_10") * 60 - pc._depart_lead_minutes() == 4 * 60 + 30
    # 회차 시작 · 수요 창은 그대로다. 바뀌는 것은 출발 시각 하나다.
    assert pc.duration_start_hour("_05_10") == 5
    assert pc.duration_hours("_05_10")[0] == 5


def test_출발_리드_0이면_회차_시작에_떠난다(monkeypatch):
    import project_config as pc

    monkeypatch.setenv("PBR_DEPART_LEAD_MINUTES", "0")
    assert pc._depart_lead_minutes() == 0
    assert pc.duration_start_hour("_05_10") * 60 - pc._depart_lead_minutes() == 5 * 60


@pytest.mark.parametrize("clock, expected", [
    ("04:29", "_00_05"),   # 04:59가 드는 새벽 회차. 05~10시 계획(출발 04:30)에는 이르다
    ("04:30", "_05_10"),   # 출발 시각 그 분부터 다음 회차
    ("09:29", "_05_10"),
    ("09:30", "_10_15"),
    ("14:30", "_15_20"),
    ("19:29", "_15_20"),
    ("19:30", "_20_24"),
    ("23:11", "_20_24"),   # 2026-10-18 사용자 화면의 시각
    ("23:29", "_20_24"),
    ("23:30", "_00_05"),   # 출발이 23:30이라 그 분부터 새벽 회차(1.26.410 — 밤을 둘로 나눴다)
    ("23:59", "_00_05"),
    ("02:00", "_00_05"),
])
def test_회차는_재고_시각에_출발_앞당김을_더한_시각으로_정한다(monkeypatch, clock, expected):
    """2026-10-18 사용자 결정(*"자동으로 하자"*). 재고는 한 장만 받으므로 맞는 회차는 그 재고로 곧 출발하는
    하나다. 경계는 출발 시각(회차 시작 − 30분)이다."""
    from datetime import datetime

    import project_config as pc

    monkeypatch.setattr(pc, "DEPART_LEAD_MINUTES", 30)
    hour, minute = map(int, clock.split(":"))
    assert pc.auto_duration(datetime(2026, 10, 18, hour, minute)) == expected


def test_출발_앞당김을_끄면_회차_시작이_경계다(monkeypatch):
    from datetime import datetime

    import project_config as pc

    monkeypatch.setattr(pc, "DEPART_LEAD_MINUTES", 0)
    assert pc.auto_duration(datetime(2026, 10, 18, 4, 59)) == "_00_05"
    assert pc.auto_duration(datetime(2026, 10, 18, 23, 59)) == "_20_24"
    assert pc.auto_duration(datetime(2026, 10, 18, 5, 0)) == "_05_10"


def test_모든_시각에_회차가_하나씩_걸린다():
    import project_config as pc

    # 1.26.410부터 밤은 둘이다 — 옛 `_20_05`(9시간)는 고르지 않는다(명령줄에서만 받는 옛 회차)
    assert "_20_05" not in [pc.duration_at(h) for h in range(24)]
    assert pc.duration_hours("_20_24") == [20, 21, 22, 23] and pc.duration_hours("_00_05") == [0, 1, 2, 3, 4]
    for name in pc.DURATIONS:
        assert sum(pc.duration_at(h) == name for h in range(24)) == len(pc.duration_hours(name))


@pytest.mark.parametrize("value", ["-1", "300", "600"])
def test_출발_리드_범위_밖은_멈춘다(monkeypatch, value):
    import project_config as pc

    monkeypatch.setenv("PBR_DEPART_LEAD_MINUTES", value)
    with pytest.raises(ValueError) as err:
        pc._depart_lead_minutes()
    assert "PBR_DEPART_LEAD_MINUTES" in str(err.value)
    assert value in str(err.value)


def test_출발_리드가_정수가_아니면_변수_이름을_밝힌다(monkeypatch):
    import project_config as pc

    monkeypatch.setenv("PBR_DEPART_LEAD_MINUTES", "30분")
    with pytest.raises(ValueError, match="PBR_DEPART_LEAD_MINUTES"):
        pc._depart_lead_minutes()


# ---------------------------------------------------------------------------
# `.env`가 실제로 읽히는가 (1.26.208에서 고침)
#
# 🔴 2026-09-14 실측: `.env`에 `PBR_TARGET_Z=9.9`를 적어도 코드는 1.99를,
# `PBR_FLEET_SIZE=77`을 적어도 21을 썼다. `.env.example`이 안내하는 `PBR_*`
# 28개가 **전부 조용히 무시**되고 있었다 — `project_config`가 이들을 import
# 시점에 상수로 굳히는데, 저장소에서 `load_dotenv()`를 부르던 네 곳이 모두
# 자기 함수 안이라 **이미 늦었기** 때문이다.
#
# 하필 [수집완료_계획.md](../docs/기록/수집완료_계획.md) 2-4의 ③-1이
# *"계수를 .env에 적는다"* 라 게이트 A 채택일에 **옛 계수로 조용히 도는**
# 결함이었다. 표는 그럴듯하게 찍히고 그대로 논문에 간다.
#
# ⚠️ 시험이 실제 `.env`를 만지므로 **아무도 읽지 않는 탐침 변수만** 쓴다.
# 중간에 죽어 한 줄이 남더라도 동작이 바뀌지 않는다 — 진짜 `PBR_*`를 썼다면
# 남은 줄이 바로 위 문단의 사고를 일으킨다.
# ---------------------------------------------------------------------------
import subprocess
import sys
import textwrap
from pathlib import Path as _Path

_ROOT = _Path(__file__).resolve().parents[1]
_PROBE = "PBR_TEST_DOTENV_PROBE"


@pytest.fixture
def dotenv_probe():
    """`.env` 끝에 탐침 한 줄을 붙였다 되돌린다."""
    env = _ROOT / ".env"
    before = env.read_text(encoding="utf-8") if env.exists() else None
    try:
        env.write_text(f"{before or ''}\n{_PROBE}=from-dotenv\n",
                       encoding="utf-8")
        yield
    finally:
        if before is None:
            env.unlink(missing_ok=True)
        else:
            env.write_text(before, encoding="utf-8")


def _probe_in_subprocess(extra_env=None):
    """새 프로세스에서 project_config를 import한 뒤 탐침 값을 돌려준다."""
    import os as _os
    env = dict(_os.environ)
    env.pop(_PROBE, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(extra_env or {})
    code = textwrap.dedent(f"""
        import os
        import project_config          # noqa: F401
        print(os.getenv({_PROBE!r}, ''))
    """)
    out = subprocess.run([sys.executable, "-c", code], cwd=_ROOT, env=env,
                         capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def test_env파일의_값이_import만으로_읽힌다(dotenv_probe):
    assert _probe_in_subprocess() == "from-dotenv"


def test_진짜_환경변수가_env파일을_이긴다(dotenv_probe):
    """`override=False`여야 한다 — 실험 하네스가 자식에게 꽂는 값이 `.env`에
    가려지면 격자 탐색이 통째로 같은 값을 돌고도 다른 값을 돈 것처럼 보인다."""
    assert _probe_in_subprocess({_PROBE: "from-environ"}) == "from-environ"


def test_env파일_적재가_첫_환경변수_읽기보다_앞선다():
    """순서가 곧 결함이었다 — 늦게 부르면 상수는 이미 굳어 있다."""
    lines = (_ROOT / "project_config.py").read_text(encoding="utf-8").splitlines()

    load_at = next(
        (i for i, ln in enumerate(lines) if ln.startswith("load_dotenv(")), None)
    assert load_at is not None, (
        "project_config.py가 모듈 수준에서 load_dotenv를 부르지 않는다 — "
        ".env의 PBR_*가 전부 무시된다")

    first_read = next(
        i for i, ln in enumerate(lines)
        if ln[:1].strip()                      # 모듈 수준(들여쓰기 없음)
        and any(k in ln for k in ("os.getenv(", "env_float(", "env_int("))
        and not ln.startswith(("def ", "#"))
    )
    assert load_at < first_read, (
        f"load_dotenv가 {load_at + 1}번째 줄인데 첫 환경변수 읽기가 "
        f"{first_read + 1}번째 줄이다 — .env가 상수에 반영되지 않는다")


def test_이용이_없는_날은_0으로_채우고_없던_날짜는_지어내지_않는다():
    """순수요 표는 대여 · 반납이 있던 (날짜, 대여소)만 행이 있어 0건인 날이 **없는 날**이 됐다 —
    mu · sigma의 분모가 '활동한 날'이었다(24년 11월 조합의 11.0%). 사용자 결정(2026-11-05
    "표본에 넣어라")으로 표에 나온 날짜 × 대여소로 펴서 0으로 채운다(1.26.409)."""
    import pandas as pd

    from project_config import fill_idle_days

    frame = pd.DataFrame({
        "period": ["25년 11월"] * 3,
        "date": ["2025-11-03", "2025-11-03", "2025-11-05"],   # 11-04는 도시 전체에 행이 없다
        "station_id": ["A", "B", "A"],
        "net_00": [1, -2, 3], "net_01": [0, 1, 0],
    })
    filled = fill_idle_days(frame)

    assert list(filled.columns) == list(frame.columns)
    assert len(filled) == 4, "날짜 2 × 대여소 2"
    assert "2025-11-04" not in set(filled["date"]), "행이 없던 날(장애일)을 지어냈다"
    idle = filled[(filled["date"] == "2025-11-05") & (filled["station_id"] == "B")].iloc[0]
    assert idle["net_00"] == 0 and idle["net_01"] == 0 and idle["period"] == "25년 11월"
    assert filled["net_00"].dtype.kind == "i"
    assert len(fill_idle_days(filled)) == 4, "두 번 채워도 같아야 한다"


def test_순수요_옛_정의_스위치는_오타를_받지_않는다():
    """`PBR_LEGACY_NET_DEMAND=1`은 원고의 옛 수치(빈 날 안 채움 · 반납을 대여 날짜에)를 재현할 때만 쓴다.
    오타가 조용히 꺼지면 재현했다고 믿고 새 정의로 돈다 — `PBR_USE_ROAD_MODEL`과 같이 import에서
    멈춘다(1.26.410 — 1.26.409의 `PBR_FILL_IDLE_DAYS`는 반납 귀속이 바뀐 뒤 반쯤만 되돌려 이것으로 바꿨다)."""
    import os
    import subprocess
    import sys

    def flag(value):
        env = {**os.environ, "PBR_LEGACY_NET_DEMAND": value}
        return subprocess.run([sys.executable, "-c", "import project_config as p; print(p.LEGACY_NET_DEMAND)"],
                              cwd=_ROOT, env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")

    done = flag("예")
    assert done.returncode != 0 and "PBR_LEGACY_NET_DEMAND" in done.stderr
    assert flag("1").stdout.strip() == "True"
    assert flag("").stdout.strip() == "False" and flag("0").stdout.strip() == "False"


# ── 웹 서버 포트(`PBR_PORT`)도 같은 규약이다 (2026-12-02) ────────────────────

def test_웹_서버_포트는_env_int로_읽는다(monkeypatch):
    """`webapp/__main__.py`만 `int(os.environ.get("PBR_PORT", "8000"))`로 날것 파싱했다.
    `PBR_PORT=abc`면 변수 이름 없는 *"invalid literal for int()"* 로 죽었다."""
    from webapp import __main__ as entry

    monkeypatch.delenv("PBR_PORT", raising=False)
    assert entry.read_port() == 8000
    monkeypatch.setenv("PBR_PORT", " 8012 ")
    assert entry.read_port() == 8012
    for bad in ("abc", "80.5", ""):
        monkeypatch.setenv("PBR_PORT", bad)
        with pytest.raises(ValueError) as err:
            entry.read_port()
        assert "PBR_PORT" in str(err.value), f"어느 변수 탓인지 문구에 없다: {err.value}"


def test_잘못된_포트로_띄우면_변수_이름을_한_줄로_알리고_멈춘다():
    """진짜 진입점(`python -m webapp`)으로 확인한다. 서버를 띄우기 전에 멈추고(종료 코드 1),
    트레이스백 없이 변수 이름이 든 안내만 낸다."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    done = subprocess.run([sys.executable, "-m", "webapp"], cwd=root, capture_output=True, text=True,
                          encoding="utf-8", timeout=60, env={**os.environ, "PBR_PORT": "abc",
                                                             "PYTHONIOENCODING": "utf-8"})
    assert done.returncode == 1, (done.returncode, done.stderr[-300:])
    assert "PBR_PORT" in done.stderr and "Traceback" not in done.stderr, done.stderr[-300:]
    assert "같은 와이파이" not in done.stdout, "서버를 띄우려 했다"


def test_가상환경_밖의_python으로_띄우면_알린다(tmp_path):
    """2026-12-03 점검: 서버가 시스템 Python 3.14로 떠 있었는데 아무 안내가 없었다. 패키지가 있으면
    `check_dependencies()`는 통과하므로, 저장소에 `.venv`가 있고 그 밖에서 띄웠을 때 한 줄로 알린다."""
    from webapp import __main__ as entry

    (tmp_path / ".venv").mkdir()
    notice = entry.venv_notice("C:/py314", "C:/py314", tmp_path)
    assert notice and ".venv" in notice, "가상환경 밖인데 알리지 않는다"
    assert entry.venv_notice("C:/repo/.venv", "C:/py314", tmp_path) is None   # 가상환경 안
    assert entry.venv_notice("C:/py314", "C:/py314", tmp_path / "없음") is None  # .venv가 없는 PC


def test_웹_진입점에_날것_정수_파싱이_남지_않는다():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "webapp" / "__main__.py").read_text(encoding="utf-8")
    assert 'int(os.environ.get("PBR_PORT"' not in source and "int(os.getenv(" not in source
    assert 'env_int("PBR_PORT", 8000)' in source
