"""한글 변환의 문단 모양(tools/hwp/md2hwp.py · hwpkit.py). 한글 프로그램 없이 부를 수 있는 쪽만 시험한다.

🔴 회귀(1.26.470): 캡션 문단에 문단 보호를 걸지 않아 여러 줄 캡션이 쪽 끝에서 나뉘었다. 1.26.469의 중간 빌드에서
[그림 3-3]의 캡션 다섯 줄이 34쪽과 35쪽으로 갈렸다. 그림 문단의 '다음 문단과 함께'는 캡션의 첫 줄에만 붙는다.
"""
import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HWP_DIR = ROOT / "tools" / "hwp"


def _load(name, monkeypatch):
    monkeypatch.syspath_prepend(str(HWP_DIR))
    spec = importlib.util.spec_from_file_location(f"hwp_{name}", HWP_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Recorder:
    """Writer가 부르는 한글 도구 자리에 둔다. 문단 모양 호출만 적고 나머지 호출은 흘려보낸다."""

    def __init__(self):
        self.paras = []

    def para(self, *args, **kwargs):
        self.paras.append(kwargs)

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


def test_그림과_표의_캡션은_문단_보호를_걸어_쪽_끝에서_나뉘지_않는다(monkeypatch):
    md2hwp = _load("md2hwp", monkeypatch)
    for caption, fig in (("[그림 3-3] 그리디 휴리스틱이 만든 한 군집의 방문 순서와 적재량 (05~10시). "
                          "구간 위의 수는 그 구간을 달릴 때의 적재량이다.", True),
                         ("<표 3-1> 기호와 기본값", False)):
        rec = _Recorder()
        md2hwp.Writer(rec, str(ROOT)).caption(caption, fig)
        assert len(rec.paras) == 1
        assert rec.paras[0].get("protect") is True, f"{caption[:8]} 캡션에 문단 보호가 없다"


def test_문단_보호는_요청한_문단에만_걸리고_다음_문단으로_번지지_않는다(monkeypatch):
    """한글은 새 문단이 앞 문단의 모양을 물려받는다. 보호를 켤 때만 1로 두면 캡션 뒤의 본문까지 보호된다."""
    fake = types.ModuleType("comtypes")
    fake.client = types.ModuleType("comtypes.client")
    monkeypatch.setitem(sys.modules, "comtypes", fake)
    monkeypatch.setitem(sys.modules, "comtypes.client", fake.client)
    hwpkit = _load("hwpkit", monkeypatch)

    shape = types.SimpleNamespace(HSet=object())
    hwp = object.__new__(hwpkit.Hwp)
    hwp._boxed = False
    hwp.ps = types.SimpleNamespace(HParaShape=shape)
    hwp.act = types.SimpleNamespace(GetDefault=lambda *args: None, Execute=lambda *args: True)
    hwp.h = types.SimpleNamespace(PointToHwpUnit=float, MiliToHwpUnit=float)

    hwp.para("center", 160, protect=True)
    assert shape.KeepLinesTogether == 1
    hwp.para("justify", 200)
    assert shape.KeepLinesTogether == 0
