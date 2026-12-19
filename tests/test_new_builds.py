"""devtools/check_new_builds.py: which Instagram majors APKPure has past the newest validated build, as the
tracking issue's body or one build a line."""

from pathlib import Path

import igprofiles
import pytest
from devtools import check_new_builds

LISTING: str = "440.1.0.46.86, 446.0.0.49.77, 447.0.0.12.3, 447.0.0.40.1,\n448.0.0.1.2 garbage 39.0.0.0.0"


def _listing(tmp_path: Path, text: str) -> list[str]:
    """The arguments that point check_new_builds at a versions listing holding `text`."""
    listing: Path = tmp_path / "versions.txt"
    listing.write_text(text)
    return ["--versions-file", str(listing)]


def test_only_majors_above_the_newest_validated_build_count() -> None:
    assert check_new_builds.newer_builds(LISTING, "446.0.0.49.77") == {
        447: "447.0.0.40.1",
        448: "448.0.0.1.2",
    }
    assert check_new_builds.newer_builds(LISTING, "448.0.0.1.2") == {}


def test_issue_body_lists_each_major_and_how_to_baseline_it() -> None:
    body: str = check_new_builds.issue_body({447: "447.0.0.40.1"}, "446.0.0.49.77")
    assert f"| 447 | `447.0.0.40.1` | `{igprofiles.covering(447)}` |" in body
    assert "new-profile baseline 447.0.0.40.1" in body
    assert check_new_builds.issue_body({}, "446.0.0.49.77") == ""


def test_main_prints_an_issue_only_for_newer_majors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check_new_builds.main(_listing(tmp_path, "440.1.0.46.86, 999.0.0.1.2\n")) == 0
    assert "| 999 | `999.0.0.1.2` |" in capsys.readouterr().out
    assert check_new_builds.main(_listing(tmp_path, "440.1.0.46.86\n")) == 0
    assert capsys.readouterr().out == ""


def test_main_fails_on_a_listing_without_builds(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert check_new_builds.main(_listing(tmp_path, "error: apkpure unreachable\n")) == 1
    assert "did apkeep fail?" in capsys.readouterr().err


def test_main_can_list_the_builds_themselves(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        check_new_builds.main([*_listing(tmp_path, "440.1.0.46.86, 998.0.0.1.2, 999.0.0.3.4\n"), "--builds"])
        == 0
    )
    assert capsys.readouterr().out == (
        f"validated {igprofiles.newest_build()}\nnew 998.0.0.1.2\nnew 999.0.0.3.4\n"
    )
    assert check_new_builds.build_lines({}, None) == ""
