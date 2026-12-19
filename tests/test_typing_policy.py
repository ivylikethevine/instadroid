"""The escape hatches from the typing rules: ruff bans importing Any and cast (TID251) and blanket ignores
(PGH); basedpyright ignores `# type: ignore` (enableTypeIgnoreComments=false) and reports Any values
(reportAny). What's left is a suppression comment that silences basedpyright itself, or a noqa that switches
off the annotation rules (ruff's ANN or constricter's LVA), and that's what this test catches. constricter
itself runs in scripts/check.sh's python group."""

import os
import re
from pathlib import Path

import pytest
from devtools import ROOT

FORBIDDEN: re.Pattern[str] = re.compile(
    r"#\s*(?:type:\s*ignore|(?:based)?pyright:\s*ignore|noqa:[^\n]*\b(?:ANN|LVA)\d*)"
)


@pytest.fixture(scope="module")
def sources() -> dict[Path, str]:
    """Every .py and .pyi file's text under app, tests and typings, bytecode folders left unvisited."""
    found: dict[Path, str] = {}
    top: str
    folder: str
    dirs: list[str]
    files: list[str]
    for top in ("app", "tests", "typings"):
        for folder, dirs, files in os.walk(ROOT / top):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            name: str
            for name in files:
                if name.endswith((".py", ".pyi")) and name != "test_typing_policy.py":
                    path: Path = Path(folder) / name
                    found[path] = path.read_text()
    return found


def test_there_are_sources_to_check(sources: dict[Path, str]) -> None:
    assert len(sources) > 20


def test_no_type_checker_suppressions_or_annotation_noqa(sources: dict[Path, str]) -> None:
    offences: list[str] = [
        f"{path.relative_to(ROOT)}:{number}: {line.strip()}"
        for path, text in sorted(sources.items())
        if FORBIDDEN.search(text)
        for number, line in enumerate(text.splitlines(), start=1)
        if FORBIDDEN.search(line)
    ]
    assert not offences, "type-checker suppressions aren't allowed:\n" + "\n".join(offences)
