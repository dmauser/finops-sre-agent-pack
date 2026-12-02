"""Cross-platform interpreter resolution for tests that shell out.

On Windows, ``subprocess.run(["bash", ...])`` resolves to ``System32\\bash.exe``
(WSL) before PATH, and ``python3`` is often the Microsoft Store stub. Resolve the
real tools once so the suite behaves the same on Linux, macOS and Windows.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

PYTHON = sys.executable


def _candidates():
    found = shutil.which("bash")
    if found:
        yield found
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432")):
            if base:
                yield str(Path(base) / "Git" / "bin" / "bash.exe")


def _works(path):
    if os.name == "nt" and Path(path).parent.name.lower() == "system32":
        return False
    try:
        probe = subprocess.run(
            [path, "-c", "echo ok"], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0 and probe.stdout.strip() == "ok"


BASH = next((path for path in _candidates() if Path(path).is_file() and _works(path)), None)


def bash_path(path):
    """Return a path string bash accepts on every platform (forward slashes)."""
    return Path(path).as_posix()
