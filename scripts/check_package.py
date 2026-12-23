"""Does YBM work for somebody who has only the package? Builds it, installs it in an empty environment, and uses it with an empty home folder.

python scripts/check_package.py [--latest] [--keep FOLDER]     the console must be built first: npm ci, npm run build in frontend/

The dependencies are the ones of backend/uv.lock. `--latest` takes the newest that pyproject.toml allows, which is what `uvx ybm` gives a person.
`--keep` puts the package that was tried into a folder.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"


def run(*command: object, env: dict[str, str] | None = None, cwd: Path = BACKEND) -> str:
    print("+", *command, flush=True)
    done = subprocess.run([str(part) for part in command], check=False, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", timeout=280)
    if done.returncode:
        raise SystemExit(f"{done.stdout[-4000:]}\nFAILED with {done.returncode}: {' '.join(map(str, command))}")
    return done.stdout


def read(url: str) -> str:
    with urllib.request.urlopen(url, timeout=20) as answer:
        return answer.read().decode("utf-8", errors="replace")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="ybm-package-", ignore_cleanup_errors=True) as folder:
        root = Path(folder)
        person, elsewhere = root / "person", root / "elsewhere"
        person.mkdir()
        elsewhere.mkdir()
        run("uv", "build", "--wheel", "--out-dir", root / "dist")
        wheel = next((root / "dist").glob("ybm-*.whl"))
        run("uv", "venv", "--python", "3.12", root / "env")
        programs = root / "env" / ("Scripts" if os.name == "nt" else "bin")
        locked: list[object] = []
        if "--latest" not in sys.argv:
            run("uv", "export", "--frozen", "--no-emit-project", "--no-hashes", "-o", root / "locked.txt")
            locked = ["--constraint", root / "locked.txt"]
        run("uv", "pip", "install", "--python", programs / ("python.exe" if os.name == "nt" else "python"), wheel, *locked)

        keep = {name: value for name, value in os.environ.items() if name not in {"PYTHONPATH", "VIRTUAL_ENV", "YBM_HOME"} and not name.startswith(("AGENT_", "TELEGRAM_"))}
        env = {**keep, "HOME": str(person), "USERPROFILE": str(person)}
        ybm = shutil.which("ybm", path=str(programs))

        def use(*words: str) -> str:
            return run(ybm, *words, env=env, cwd=elsewhere)

        use("setup", "--quiet")
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        use("config-set", "server.port", str(port))
        try:
            print(use("start", "--no-telegram", "--no-localdeploy"))
            assert '"ok"' in read(f"http://127.0.0.1:{port}/health"), "the backend does not say it is well"
            assert "/admin/assets/" in read(f"http://127.0.0.1:{port}/admin/"), "the console is not in the package"
            assert "worker" in use("status")
        finally:
            use("stop")
        mine = sorted(path.name for path in (person / ".ybm").iterdir())
        assert mine == [".agent_control", ".env", "config"], f"the person's folder holds {mine}"
        assert not list(elsewhere.iterdir()), "something was written in the folder the command was given in"
        if "--keep" in sys.argv:
            shutil.copy(wheel, sys.argv[sys.argv.index("--keep") + 1])
    print("The package works on its own.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
