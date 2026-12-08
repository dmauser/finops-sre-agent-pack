"""Guards that keep the suite and the helpers portable across operating systems."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# A bare read_text() / write_text(x) decodes with the locale codec (cp1252 on Windows before
# Python 3.15), which fails on the UTF-8 punctuation in the skills, prompts and docs.
_BARE_READ = re.compile(r"\.read_text\(\s*\)")
_WRITE = re.compile(r"\.write_text\(")


def _python_files():
    listed = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "*.py"], capture_output=True, text=True, check=False
    )
    names = listed.stdout.split() if listed.returncode == 0 else []
    paths = [ROOT / name for name in names] or [
        path for path in ROOT.rglob("*.py") if ".venv" not in path.parts
    ]
    return [path for path in paths if path.is_file() and path != Path(__file__).resolve()]


def test_every_read_text_names_its_encoding():
    offenders = []
    for path in _python_files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _BARE_READ.search(line):
                offenders.append(f"{path.relative_to(ROOT).as_posix()}:{number}")
    assert not offenders, f"read_text() without encoding='utf-8': {offenders}"


def test_plugin_code_names_its_encoding_when_writing_text():
    offenders = []
    for path in _python_files():
        if "plugins" not in path.relative_to(ROOT).parts:
            continue
        text = path.read_text(encoding="utf-8")
        for match in _WRITE.finditer(text):
            # Look at the whole call, which may span several lines.
            depth, end = 0, match.end() - 1
            for end in range(match.end() - 1, len(text)):
                depth += {"(": 1, ")": -1}.get(text[end], 0)
                if depth == 0:
                    break
            if "encoding=" not in text[match.start():end]:
                line = text.count("\n", 0, match.start()) + 1
                offenders.append(f"{path.relative_to(ROOT).as_posix()}:{line}")
    assert not offenders, f"write_text() without encoding='utf-8': {offenders}"
