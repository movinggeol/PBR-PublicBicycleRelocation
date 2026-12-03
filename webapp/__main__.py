"""`python -m webapp` 실행 진입점."""
import argparse
import socket
import sys

import uvicorn


def check_dependencies() -> None:
    """서버를 띄우기 전에 런타임 의존성을 확인한다.

    빠진 게 있으면 **페이지마다 500이 나는 대신** 지금 멈춘다 —
    .venv가 아닌 시스템 python으로 실행하면 실제로 겪는 상황이다.
    """
    missing = []
    for module, why in (("holidays", "평일/휴일 판정"),
                        ("pandas", "산출물 조회"),
                        ("jinja2", "화면 렌더링")):
        try:
            __import__(module)
        except ImportError:
            missing.append(f"{module} ({why})")

    if missing:
        print("실행에 필요한 패키지가 없습니다: " + ", ".join(missing), file=sys.stderr)
        print(r"  가상환경으로 실행:  .\.venv\Scripts\python.exe -m webapp", file=sys.stderr)
        print("  또는 지금 환경에 설치:  python -m pip install -r requirements.txt",
              file=sys.stderr)
        raise SystemExit(1)


def venv_notice(prefix: str, base_prefix: str, root) -> str | None:
    """저장소에 `.venv`가 있는데 그 밖의 python으로 띄웠으면 알리는 한 줄, 아니면 None.

    `check_dependencies()`는 패키지가 **없을 때**만 멈춘다. 시스템 python에 같은 이름의 패키지가 다른
    판으로 깔려 있으면 조용히 그대로 뜬다. 2026-12-03 점검에서 VS Code 터미널의 `python -m webapp`이
    시스템 Python 3.14로 떠 있었다(`requirements.txt`의 판을 보장하지 않는다). 멈추지는 않고 알리기만 한다.
    """
    from pathlib import Path
    venv = Path(root) / ".venv"
    if prefix != base_prefix or not venv.is_dir():
        return None
    return (r"[안내] 가상환경 밖의 python으로 띄웠습니다. 패키지 판이 requirements.txt와 다를 수 있습니다."
            r" 가상환경으로 실행: .\.venv\Scripts\python.exe -m webapp")


def read_port() -> int:
    """`PBR_PORT`(기본 8000)를 읽는다. 잘못된 값이면 **변수 이름을 밝힌** `ValueError`다.

    예전에는 환경변수를 날것으로 `int()`에 넣어 `PBR_PORT=abc`면 *"invalid literal for int() with
    base 10: 'abc'"* 로 죽었고, 어느 환경변수가 틀렸는지 문구에 없었다. 다른 숫자 환경변수와 같은
    `project_config.env_int`를 쓴다. 의존성 확인(`check_dependencies`) **뒤에** 불러온다. 그 전에 가져오면
    `python-dotenv`가 없을 때 친절한 안내 대신 ImportError가 먼저 난다.
    """
    from project_config import env_int
    return env_int("PBR_PORT", 8000)


def _lan_ip() -> str | None:
    """같은 와이파이에서 이 PC로 접속할 주소를 알려준다.

    실제로 패킷을 보내지는 않는다 — UDP 소켓을 그 목적지로 "연결"만 해 두면
    OS가 라우팅에 쓸 로컬 인터페이스의 IP를 알려준다(8.8.8.8은 도달하지 않아도 된다).
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return None


if __name__ == "__main__":
    # 인자를 받지 않는다(DB는 PBR_DB_PATH). 받지 않던 때는 `--help`에도 서버를 띄웠다(2026-10-24).
    argparse.ArgumentParser(prog="python -m webapp",
                            description="웹 대시보드를 0.0.0.0:8000에 띄운다(같은 와이파이에서도 열린다). "
                                        "PBR_PORT로 포트를, PBR_READONLY=1로 열람 전용을 고른다.").parse_args()
    check_dependencies()
    from pathlib import Path
    notice = venv_notice(sys.prefix, sys.base_prefix, Path(__file__).resolve().parents[1])
    if notice:
        print(notice, file=sys.stderr)
    try:
        port = read_port()
    except ValueError as err:               # 변수 이름이 든 문구, 트레이스백 없이 한 줄로
        print(f"[오류] {err}", file=sys.stderr)
        raise SystemExit(1)
    lan_ip = _lan_ip()
    if lan_ip:
        print(f"같은 와이파이 기기에서: http://{lan_ip}:{port}"
              "  (인증이 없습니다. 신뢰하는 네트워크에서만 쓰세요)")
    uvicorn.run("webapp.app:app", host="0.0.0.0", port=port)
