"""UI 기준표를 지킨다 — docs/구현/DESIGN.md 'UI 기준표' (2026-10-10).

반복되는 요소(글자 · 단추 · 떠 있는 층 · 상태)를 역할마다 한 값으로 정하고, 실제 화면을 대 본 뒤
어긋난 13건을 고쳤다(docs/기록/UI_기준_점검_2026-10.md). 그때 겪은 것은 대부분 **한 곳만 다르게
적은 것**이었다 — 화면 하나의 `head_extra`가 공통 규칙에 져서 먹지 않거나, 날값 하나가 토큰 밖에
남거나. 여기서는 그 갈래가 다시 생기지 않는지 템플릿 원문을 본다. 보이는 값(계산된 스타일)은
브라우저가 알고, 그 확인 방법은 점검 문서에 있다.
"""
import re
from pathlib import Path

TEMPLATES = Path(__file__).resolve().parents[1] / "webapp" / "templates"
FIELD = sorted(TEMPLATES.glob("m_*.html"))
CONTROL = sorted(p for p in TEMPLATES.glob("*.html")
                 if not p.name.startswith("m_") and p.name not in ("_tokens.html", "device.html"))


def _styles(path: Path) -> str:
    """템플릿의 `<style>` · `style_extra` 안 CSS — 주석은 걷는다(옛 값을 인용한 설명은 규칙이 아니다)."""
    text = path.read_text(encoding="utf-8")
    parts = re.findall(r"<style>(.*?)</style>|{% block style_extra %}(.*?){% endblock %}", text, re.S)
    css = "".join(a + b for a, b in parts)
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _rules(css: str):
    """(감싼 at-규칙들, 선택자, 선언) — 중괄호 깊이를 따라가며 낸다."""
    stack, i, start = [], 0, 0
    while i < len(css):
        ch = css[i]
        if ch == "{":
            head = css[start:i].strip()
            j = css.find("}", i)
            k = css.find("{", i + 1)
            if head.startswith("@") or (k != -1 and k < j):
                stack.append(head)
                start = i + 1
            else:
                yield tuple(stack), head, css[i + 1:j]
                i = j
                start = j + 1
        elif ch == "}":
            if stack:
                stack.pop()
            start = i + 1
        i += 1


def _tokens(block: str) -> dict:
    return dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})\s*;", block))


def _contrast(fg: str, bg: str) -> float:
    def lum(h):
        h = h.lstrip("#")
        v = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        v = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in v]
        return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]
    a, b = lum(fg), lum(bg)
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


# ─────────────────────────── 글자 ───────────────────────────

def test_관제_화면의_굵기는_400과_600뿐이다():
    """500 · 700이 섞여 있었다(결과 묶음 현재 항목 · 접이식 제목 · 경고 기호). 브라우저 기본 `<b>`도
    700이라 강조 글자 300여 곳이 기준 밖이었다 — `b, strong`을 600으로 묶어 둔다."""
    for path in CONTROL:
        for _, sel, body in _rules(_styles(path)):
            if sel.startswith("@font-face"):
                continue
            for w in re.findall(r"font-weight:\s*([^;]+)", body):
                assert w.strip() in ("400", "600"), f"{path.name} {sel}: font-weight {w.strip()}"
    base = _styles(TEMPLATES / "base.html")
    assert re.search(r"(^|\n)\s*b, strong \{ font-weight: 600; \}", base), "브라우저 기본 <b>(700)를 그대로 둔다"


def test_현장_앱의_굵기는_400_600_700뿐이다():
    """현장 앱은 제목만 700이다(1.26.308 밀도 규칙). 끝낸 방문지 이름 · 타일 단위의 500을 걷었다."""
    for path in FIELD:
        for _, sel, body in _rules(_styles(path)):
            if sel.startswith("@font-face"):
                continue
            for w in re.findall(r"font-weight:\s*([^;]+)", body):
                assert w.strip() in ("400", "600", "700"), f"{path.name} {sel}: font-weight {w.strip()}"


def test_관제_화면_글자는_12px_아래로_내리지_않는다():
    """예외는 둘이다 — SVG 그래프의 눈금(viewBox 단위라 그래프 크기에 비례한다)과 종이에 찍는
    작업지시서 표(인쇄 매체, 11px ≈ 8pt). 타일 덧말 · 증감 · 탭 이름 · 풍선 제목이 11px이었다."""
    for path in CONTROL:
        for at, sel, body in _rules(_styles(path)):
            for v in re.findall(r"font-size:\s*([\d.]+)px", body):
                if float(v) >= 12:
                    continue
                svg = all(s.strip().startswith(".viz-") for s in sel.split(","))
                printed = any(a.startswith("@media print") for a in at)
                assert svg or printed, f"{path.name} {sel}: font-size {v}px — 12px 아래"


def test_현장_앱_글자_크기는_별칭_단계만_쓴다():
    """14벌(12.5 · 11.5 · 10.5 · 13.5 같은 반 픽셀까지)이던 것을 별칭 층의 단계(`--m-fs-*`)로 모았다.
    날값으로 남겨 둔 것은 둘 — 폭을 따라 움직이는 타일 값과 지도 확대 단추의 기호(+ −)다."""
    allowed = {".m-tile .value": "clamp(16px, 4.8vw, 19px)", ".m-map .leaflet-control-zoom a": "20px"}
    for path in FIELD:
        css = _styles(path).replace('{% include "_tokens.html" %}', "")
        for _, sel, body in _rules(css):
            if sel == ":root" and "--m-accent:" in body:
                continue                                    # 별칭 층 — 값을 정하는 곳
            for v in re.findall(r"font-size:\s*([^;]+)", body):
                v = v.strip()
                if v.startswith("var(--m-fs-"):
                    continue
                assert allowed.get(sel) == v, f"{path.name} {sel}: font-size {v} — --m-fs-* 단계를 써라"


def test_힌트는_자간을_직접_준다():
    """부모 것을 물려받아 같은 12px 힌트가 −0.224 · −0.374 · −0.4 세 가지였다(163곳)."""
    for _, sel, body in _rules(_styles(TEMPLATES / "base.html")):
        if sel == ".hint":
            assert "letter-spacing: -.08px" in body
            return
    raise AssertionError(".hint 규칙이 없다")


# ─────────────────────────── 히어로 ───────────────────────────

def test_작업_화면_히어로는_base의_한_벌을_쓴다():
    """현황판은 `.home-hero h1`로 제목을 24px로 줄였다고 적어 두었는데 base.html의 `.hero h1`과
    특이도가 같고 먼저 실려 **한 번도 먹지 않았다**(제목 40px). 화면 쪽에서 히어로 제목 · 리드의
    크기를 다시 적지 않는다 — `hero compact`를 단다."""
    base = _styles(TEMPLATES / "base.html")
    assert ".hero.compact h1 {" in base
    for name in ("home.html", "index.html"):
        text = (TEMPLATES / name).read_text(encoding="utf-8")
        assert re.search(r'<section class="hero compact[" ]', text), f"{name}가 작업 화면 히어로를 안 쓴다"
    for path in CONTROL:
        if path.name == "base.html":
            continue
        for _, sel, body in _rules(_styles(path)):
            if "hero" in sel and re.search(r"\b(h1|\.lead)\b", sel) and "font-size" in body:
                raise AssertionError(f"{path.name} {sel}: 히어로 글자 크기를 화면에서 다시 적었다")


# ─────────────────────────── 단추 · 상태 ───────────────────────────

def test_채운_단추는_두_테마_모두_올리면_색이_바뀐다():
    """올림 색을 초점 색(--blue-focus)에 기대면 다크에서는 --blue와 같아 변화가 없었다."""
    css = (TEMPLATES / "_tokens.html").read_text(encoding="utf-8")
    light = css[css.index(":root {"):css.index("@media (prefers-color-scheme: dark)")]
    dark_media = css[css.index("@media (prefers-color-scheme: dark)"):css.index(':root[data-theme="dark"]')]
    dark = css[css.index(':root[data-theme="dark"]'):]
    for label, block in (("라이트", light), ("다크(시스템)", dark_media), ("다크(단추)", dark)):
        tok = _tokens(block)
        assert tok["blue-hover"].lower() != tok["blue"].lower(), f"{label}: 올려도 같은 색"
        ratio = _contrast(tok["on-blue"], tok["blue-hover"])
        assert ratio >= 4.5, f"{label}: 올린 단추 위 글자 {ratio:.2f}:1"
    for _, sel, body in _rules(_styles(TEMPLATES / "base.html")):
        if sel == ".btn:hover":
            assert "var(--blue-hover)" in body
            return
    raise AssertionError(".btn:hover 규칙이 없다")


def test_누름_반응은_하나다():
    """관제 화면은 .95, 현장 앱은 .97이었다."""
    for path in CONTROL + FIELD:
        for _, sel, body in _rules(_styles(path)):
            if ":active" in sel:
                for v in re.findall(r"scale\(([^)]+)\)", body):
                    assert v == ".97", f"{path.name} {sel}: scale({v})"


def test_작은_단추는_한_벌이다():
    """작업 흐름 줄의 '계획 실행'만 `.flow-nav .btn`으로 7 · 18을 따로 받았다."""
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert ".flow-nav .btn" not in _styles(TEMPLATES / "base.html")
    assert '<a class="btn sm" href="/run#run"' in base


def test_입력칸과_선택_상자는_같은_높이다():
    """/run 한 줄에서 글 입력칸 38px · 선택 상자 40px로 바닥이 2px 어긋났다."""
    for _, sel, body in _rules(_styles(TEMPLATES / "base.html")):
        if sel.startswith(".field input[type=text]"):
            assert "min-height: 40px" in body
            return
    raise AssertionError("입력칸 규칙이 없다")


def test_비활성은_한_벌이다():
    """회색 채움(단추) · 투명도 .35(칩) · 투명도 .55(입력칸)로 셋이었다. 현장 앱 단추와 같은 모양
    (옅은 면 · 흐린 글자 · 헤어라인)으로 모은다. 줄 단추(m-row)는 여러 색의 글이 들어 줄째 흐린다."""
    found = False
    for _, sel, body in _rules(_styles(TEMPLATES / "base.html")):
        if ":disabled" in sel and "opacity" in body:
            assert "opacity: 1" in body, f"{sel}: 투명도로 흐리지 않는다"
        if sel.startswith(".btn:disabled"):
            found = True
            assert ".chip:disabled" in sel
            for want in ("var(--surface-2)", "var(--ink-4)", "var(--hairline)", "not-allowed"):
                assert want in body
    assert found, "단추 비활성 규칙이 없다"


# ─────────────────────────── 그림자 ───────────────────────────

def test_그림자는_토큰으로만_쓴다():
    """떠 있는 층(표 창 · 고르기 판 · 풍선)의 그림자가 토큰 밖 날값 두 벌이었다. 그림자 값은
    `_tokens.html`에만 있고 규칙은 `var(--shadow-*)`를 읽는다. 선으로 쓰는 `inset` · `0 0 0 3px`
    고리는 그림자가 아니라 테두리 대용이라 여기서 보지 않는다."""
    for path in CONTROL + FIELD:
        assert "rgba(0, 0, 0" not in _styles(path).replace('{% include "_tokens.html" %}', ""), (
            f"{path.name}: 그림자 날값 — _tokens.html의 --shadow-*를 써라")
    base = _styles(TEMPLATES / "base.html")
    for sel in (".table-panel", ".pick-panel"):
        body = next(b for _, s, b in _rules(base) if s == sel)
        assert "box-shadow: var(--shadow-float)" in body, sel
    tip = next(b for _, s, b in _rules(base) if s == "#tipbox" and "box-shadow" in b)
    assert "var(--shadow-float-sm)" in tip


# ─────────────────────────── 모바일 — 누르는 면 44px ───────────────────────────

def test_현장_앱의_누르는_면은_44px이다():
    """2026-10-10 모바일 실측에서 넷이 모자랐다 — 체크 원 40(덧면 `inset: -7px`이 테두리 안쪽 26px 기준이라
    44가 안 됐다) · 방문지 이름 35 · 앱 이름 42 · 내 정보 선택 상자 40. 덧면은 **가운데에서 22px씩**
    (`inset: calc(50% - 22px)`)으로 잡아 보이는 크기 · 테두리와 상관없이 44px이 되게 한다."""
    rules = {sel: body for path in FIELD for _, sel, body in _rules(_styles(path))}
    for sel in (".m-check::after", ".m-pin::after"):
        assert "inset: calc(50% - 22px)" in rules[sel], sel
    assert "height: 44px" in rules[".m-stop-main::after"]
    assert "min-height: 44px" in rules[".m-brand"]
    assert "min-height: 44px" in rules[".m-input"]
    for path in FIELD:
        assert not re.search(r"::after\s*\{[^}]*inset:\s*-\d", _styles(path)), (
            f"{path.name}: 고정값 inset 덧면 — 테두리 안쪽 기준이라 44px이 안 된다")


def test_관제_화면_좁은_폭의_누르는_면은_44px이다():
    """좁은 화면에서 설명 풍선 딱지 19곳(15px) · 표 안 종류 고르기 10곳(24px) · 쪽 넘기기 `btn sm`(42.8px) ·
    사용 안내의 홀로 선 링크 다섯(14~20px)이 모자랐다."""
    rules = {sel: body for _, sel, body in _rules(_styles(TEMPLATES / "base.html"))}
    assert "padding: 15px 0" in rules["[data-narrow] .tip"]
    assert "min-height: 44px" in rules["[data-narrow] .kind-form select"]
    assert "min-height: 44px" in rules["[data-narrow] .pager button, [data-narrow] .pager a"]
    assert "[data-narrow] .step-state a" in "".join(rules)
    # 딱지 점선이 테두리면 위 여백만큼 글자에서 떨어진다 — 글자 밑줄로 긋는다
    tip = "".join(b for _, sel, b in _rules(_styles(TEMPLATES / "base.html")) if sel == ".tip")
    assert "border-bottom" not in tip and "underline dotted" in tip


def test_좁은_화면의_통계_타일은_2열이고_360px_아래에서는_1열이다():
    """1열이면 홈의 타일 넷이 첫 화면(844px)을 넘었다. 2열은 열 폭이 190px 아래라 값 글자를 22px로 내리고
    (`/collect`의 '2026-12-02'가 하이픈에서 꺾이지 않는 크기), 폭 360px 아래(400% 확대의 320px)에서는
    2열로 두면 '1811.7km'가 낱말 중간에서 꺾여 1열로 둔다. 2열 규칙은 `min-width: 360px` 안에만 있다.
    상단 `/kpi` 타일(논문 그림 4-5, 760px)은 `[data-narrow]` 밖이라 영향이 없다."""
    rules = list(_rules(_styles(TEMPLATES / "base.html")))
    tiles = [(wrap, body) for wrap, sel, body in rules if sel == "[data-narrow] .tiles"]
    assert tiles, "좁은 화면의 타일 규칙이 없다"
    wrap, body = tiles[0]
    assert wrap == ("@media (min-width: 360px)",), f"2열 규칙이 360px 이상에만 걸려야 한다: {wrap}"
    assert "repeat(2, minmax(0, 1fr))" in body, "2열 + minmax(0, 1fr)이 아니면 긴 값이 열을 밀어낸다"
    assert "--fs-stat: 22px" in body
    # 규칙은 `.tiles`(통계 타일 묶음)에만 걸린다. 다른 곳의 큰 글자 토큰은 그대로다
    assert not any("--fs-stat" in b for _, sel, b in rules if sel == ":root")
    assert any(sel == "[data-narrow] .tile .value" and "overflow-wrap: break-word" in b
               for _, sel, b in rules), "긴 값을 접는 규칙이 없다"
    # 기본(넓은 화면) 규칙은 그대로 자동 맞춤이다
    base = next(b for w, sel, b in rules if sel == ".tiles" and not w)
    assert "repeat(auto-fit, minmax(190px, 1fr))" in base


def test_지시서의_복사_단추는_한_쌍으로_붙어_한_줄에_선다():
    """대여소 칸 안쪽 폭이 88px뿐이라 '좌표'·'이름'이 세로로 쌓여 한 행이 118px(1400px 실측)이었다.
    붙은 한 쌍(사이 선 하나, 바깥 모서리만 둥글다)으로 42 + 42px에 두고 줄은 바꾸지 않는다(누르면 '복사됨'으로 늘어도
    쌓이지 않는다). 종이에는 필요 없다(`no-print`)."""
    base = {sel: body for _, sel, body in _rules(_styles(TEMPLATES / "base.html"))}
    row = base[".copy-row"]
    assert "flex-wrap: nowrap" in row and "gap: 0" in row, row
    assert "min-width: 42px" in base[".copy-btn"]
    assert "margin-left: -1px" in base[".copy-row .copy-btn + .copy-btn"]
    assert ".copy-row .copy-btn:has(+ .copy-btn)" in base, "앞 단추의 오른쪽 모서리를 펴는 규칙이 없다"
    macro = (TEMPLATES / "orders.html").read_text(encoding="utf-8")
    assert '<span class="copy-row no-print">' in macro, "복사 단추는 인쇄에서 빠져야 한다"


def test_지시서_카드는_좁은_화면에서_세_줄이고_인쇄는_그대로다():
    """방문지 하나가 310px이었다(폰 한 화면에 두 곳도 안 들었다). 카드 모드(`[data-narrow]`)에서만:
    ① `1번째 ……… 수거 6대`(할 일 + 수량) ② 이름 + `ID [좌표|이름]` ③ 흐린 한 줄(싣고 남는 수 · 이동 · 누적).
    표 구조(DOM 순서)는 그대로고 `order`로 보이는 순서만 바꾼다. 인쇄 규칙은 하나도 달라지지 않는다."""
    rules = list(_rules(_styles(TEMPLATES / "orders.html")))
    narrow = {sel: body for wrap, sel, body in rules if sel.startswith("[data-narrow] .sheet table.sheet-table")}
    base = "[data-narrow] .sheet table.sheet-table"
    assert "display: flex" in narrow[f"{base} tr"] and "flex-wrap: wrap" in narrow[f"{base} tr"]
    orders = {"td.seq": 1, 'td[data-label="할 일"]': 2, 'td[data-label="수량"]': 3, "td.station": 4}
    for cell, number in orders.items():
        assert f"order: {number}" in narrow[f"{base} {cell}"], f"{cell}의 보이는 순서가 {number}번이 아니다"
    assert "flex: 0 0 100%" in narrow[f"{base} td.station"], "이름 줄이 한 줄을 다 쓰지 않는다"
    joined = "".join(f"{s}{{{b}}}" for s, b in narrow.items())
    assert "--ink-4" in joined and "--fs-fine" in joined, "흐린 한 줄(작은 글자 · 흐린 색) 규칙이 없다"
    for number, cell in ((5, "싣고 남는 수"), (6, "이동"), (7, "누적")):
        assert f"order: {number}" in narrow[f'{base} td[data-label="{cell}"]']
    # 새 규칙은 전부 `[data-narrow]`가 걸어 데스크톱 · 인쇄에 닿지 않는다
    for wrap, sel, _ in rules:
        for part in (p.strip() for p in sel.split(",")):
            if ".sheet tr:has(" in part or "td.station .copy-row" in part:
                assert part.startswith("[data-narrow]"), f"좁은 화면 전용이어야 한다: {part}"

    # 인쇄 블록은 그대로다. 복사 단추를 한 쌍으로 붙인 것은 종이에 나오지 않는다(`no-print`)
    printed = {sel: body for wrap, sel, body in rules if any("print" in w for w in wrap)}
    assert set(printed) == {".global-nav, .flow-nav, .group-nav, footer.site, .no-print", "main", ".data-grid",
                            ".sheet", ".sheet:last-of-type", "thead", "table", "a",
                            ".sheet table.sheet-table th:nth-child(7)"}, sorted(printed)
    assert "break-after: page" in printed[".sheet"] and "break-inside: avoid" in printed[".sheet"]
    assert "width: 124px" in printed[".sheet table.sheet-table th:nth-child(7)"]
    assert not any("copy" in sel or "data-narrow" in sel for sel in printed)
