"""한글 변환의 인용 번호 매기기(tools/hwp/refs.py).

refs.py는 한글 프로그램 없이 도는 순수 계산이라 따로 시험한다.
"""
import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def refs():
    spec = importlib.util.spec_from_file_location("hwp_refs", ROOT / "tools" / "hwp" / "refs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_괄호형_인용을_처음_나온_순서의_번호로_바꾼다(refs):
    r = refs.Refs()
    assert r.cite("두 정식화를 제시하였다(Raviv, 2013).") == "두 정식화를 제시하였다[1]."
    assert r.cite("다시 보면(Raviv, 2013)") == "다시 보면[1]"


def test_라틴_확장_글자가_든_저자도_번호로_바꾼다(refs):
    """🔴 회귀(1.26.434) — 이름 규칙이 A-Za-z뿐이어서 Demšar의 인용이 글자로 남았다."""
    r = refs.Refs()
    assert r.cite("권장되는 방법이다(Demšar, 2006).") == "권장되는 방법이다[1]."
    assert r.cite("Demšar(2006)는 두 검정을 권한다.") == "Demšar[1]는 두 검정을 권한다."
    assert r.unknown == []


def test_곱셈_기호는_이름으로_세지_않는다(refs):
    r = refs.Refs()
    text = "19개월 × 시드 셋(2026)"
    assert r.cite(text) == text


def test_참고문헌의_모든_항목이_한글_변환_목록에_있다(refs):
    """🔴 회귀(1.26.456) — 참고문헌.md에 세 편(임동순 2016 · Kim 외 2016 · Liang 외 2024)을 더하면서 refs.ENTRIES는 고치지 않아,
    한글 파일에서 그 인용이 번호 없이 글자로 남고 참고문헌 목록에서도 빠졌다(정합성 검사는 .md끼리만 보므로 통과했다).
    """
    spec = importlib.util.spec_from_file_location("checker_for_refs", ROOT / "tools" / "check_consistency.py")
    checker = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = checker  # dataclass가 자기 모듈을 찾으므로 먼저 등록한다
    spec.loader.exec_module(checker)
    text = (ROOT / "docs" / "연구" / "논문" / "참고문헌.md").read_text(encoding="utf-8")
    wanted = {(checker._surnames(authors)[0], int(year))
              for authors, year, _ in checker._ref_entries(text) if year}
    missing = sorted(wanted - set(refs.ENTRIES))
    assert missing == [], f"refs.ENTRIES에 없는 참고문헌: {missing}"


def test_참고문헌과_한글_변환_목록의_권호와_쪽이_같다(refs):
    """🔴 회귀(1.26.464): 지창훈 외(2007)의 쪽이 참고문헌.md와 refs.ENTRIES 양쪽에 143–156으로 잘못 적혀 있었다
    (원문 첫 쪽 머리는 43). 두 목록을 따로 고치면 한쪽만 맞는 일이 다시 생기므로 권(호)와 쪽 범위가 서로 같은지 본다.
    쪽 번호가 원문과 맞는지는 이 검사가 볼 수 없다(원문 PDF로만 확인된다).
    """
    spec = importlib.util.spec_from_file_location("checker_for_refs_pages", ROOT / "tools" / "check_consistency.py")
    checker = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = checker
    spec.loader.exec_module(checker)
    text = (ROOT / "docs" / "연구" / "논문" / "참고문헌.md").read_text(encoding="utf-8")

    def numbers(s):
        return sorted(re.findall(r"\d+\(\d+\)", s)), sorted(re.findall(r"\d+–\d+", s))

    diffs = []
    for authors, year, full in checker._ref_entries(text):
        if not year:
            continue
        key = (checker._surnames(authors)[0], int(year))
        entry = refs.ENTRIES.get(key)
        if entry is not None and numbers(full) != numbers(entry):
            diffs.append((key, numbers(full), numbers(entry)))
    assert diffs == [], f"참고문헌.md와 refs.ENTRIES의 권(호) · 쪽이 다르다: {diffs}"
