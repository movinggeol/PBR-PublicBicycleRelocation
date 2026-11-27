"""논문 화면 캡처 도구 (`tools/capture_thesis_screens.py`).

브라우저를 띄우는 시험은 하지 않는다(Playwright는 검증 도구라 requirements.txt에 없다).
지키는 것은 **찍기 전의 판단**이다:
  1. 파일 이름이 그림 번호를 따른다. 원고의 `![그림 4-5](…그림4-5_…)`와 어긋나면 엉뚱한 화면이 실린다.
  2. 모르는 번호면 아무것도 하지 않고 1로 끝난다. 원고에서 뺀 화면(옛 4-6 · 4-7, 2026-11-28)도 모르는 번호다.
  3. 대시보드가 없으면 무엇을 띄울지 말하고 1로 끝난다.
"""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def tool(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "capture_thesis_screens", ROOT / "tools/capture_thesis_screens.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "OUT", tmp_path)
    return module


def test_파일_이름이_그림_번호를_따르고_원고와_맞는다(tool):
    items = tool.plan()
    assert [i["key"] for i in items] == ["4-4", "4-5"]
    chapter = (ROOT / "docs/연구/논문/4장_시스템설계.md").read_text(encoding="utf-8")
    for item in items:
        assert item["name"].startswith(f"그림{item['key']}_")
        assert f"{item['name']}.png" in chapter, f"원고가 {item['name']}을 가리키지 않는다"


def test_모르는_번호면_아무것도_하지_않는다(tool, tmp_path, capsys):
    assert tool.main(["--only", "4-4,4-9"]) == 1
    assert "모르는 그림" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_원고에서_뺀_화면은_찍지_않는다(tool, monkeypatch, capsys):
    """작업지시서 · 실시간 대조(옛 [그림 4-6] · [그림 4-7])는 2026-11-28 원고에서 빠졌다. 목록에 되살리면
    원고가 싣지 않는 그림 파일이 생긴다(check_consistency의 그림 검사가 잡는 자리). 서버에 닿기 전에 1로 끝난다."""
    monkeypatch.setattr(tool, "server_up", lambda *a, **k: pytest.fail("서버를 불렀다"))
    for key in ("4-6", "4-7"):
        assert tool.main(["--only", key]) == 1
        assert "모르는 그림" in capsys.readouterr().out


def test_대시보드가_없으면_띄울_명령을_말한다(tool, capsys):
    assert tool.main(["--only", "4-5", "--base", "http://127.0.0.1:9"]) == 1
    assert "python -m webapp" in capsys.readouterr().out


def test_화면은_본문_폭에서_글자가_읽히는_폭으로_찍는다(tool):
    """1280px로 찍어 132mm에 실으면 화면 14px 글자가 4pt 남짓이었다(2026-10-21). 모든 화면을 760px 이하로,
    2배 밀도로 찍는다."""
    assert tool.WIDTH <= 760 and tool.SCALE >= 2
    items = tool.plan("http://x")
    assert all(i["viewport"][0] == tool.WIDTH for i in items)
