from pathlib import Path

import pytest
from instadroid import config
from shared.fileenv import env_secret


def test_plain_variable_when_no_file_is_set() -> None:
    assert env_secret("IG_PASSWORD", {"IG_PASSWORD": "hunter2"}) == "hunter2"
    assert env_secret("IG_PASSWORD", {}) == ""


def test_file_contents_win_with_one_trailing_newline_stripped(tmp_path: Path) -> None:
    secret: Path = tmp_path / "pw"
    secret.write_text("  hunter2 \n\n")  # only the last newline is `echo`'s; the rest is the value
    assert env_secret("IG_PASSWORD", {"IG_PASSWORD_FILE": str(secret)}) == "  hunter2 \n"
    secret.write_text("hunter2\r\n")
    assert env_secret("IG_PASSWORD", {"IG_PASSWORD_FILE": str(secret)}) == "hunter2"


def test_an_empty_file_variable_is_ignored() -> None:
    assert env_secret("IG_PASSWORD", {"IG_PASSWORD": "hunter2", "IG_PASSWORD_FILE": ""}) == "hunter2"


def test_both_set_is_an_error(tmp_path: Path) -> None:
    secret: Path = tmp_path / "pw"
    secret.write_text("hunter2")
    with pytest.raises(RuntimeError, match="both IG_PASSWORD and IG_PASSWORD_FILE"):
        env_secret("IG_PASSWORD", {"IG_PASSWORD": "x", "IG_PASSWORD_FILE": str(secret)})


def test_an_unreadable_file_is_an_error_not_an_empty_secret(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="IG_PASSWORD_FILE=.*can't be read"):
        env_secret("IG_PASSWORD", {"IG_PASSWORD_FILE": str(tmp_path / "missing")})


def test_a_choice_setting_falls_back_to_its_default_with_a_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    allowed: tuple[str, ...] = ("following", "chrono")
    assert (
        config.env_choice("IG_TEST_CHOICE", "following", allowed, {"IG_TEST_CHOICE": " Chrono "}) == "chrono"
    )
    assert (
        config.env_choice("IG_TEST_CHOICE", "following", allowed, {"IG_TEST_CHOICE": "sideways"})
        == "following"
    )
    assert "WARN: unknown IG_TEST_CHOICE 'sideways'; falling back to following" in capsys.readouterr().out
    assert config.env_choice("IG_TEST_CHOICE", "following", allowed, {}) == "following"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", True),
        (" Yes ", True),
        ("on", True),
        ("TRUE", True),
        ("0", False),
        ("no", False),
        ("Off", False),
        ("", False),
    ],
)
def test_a_flag_setting_reads_the_usual_spellings(value: str, expected: bool) -> None:
    assert config.env_flag("IG_TEST_FLAG", not expected, {"IG_TEST_FLAG": value}) is expected


def test_a_flag_setting_falls_back_to_its_default_with_a_warning(capsys: pytest.CaptureFixture[str]) -> None:
    assert config.env_flag("IG_TEST_FLAG", False, {"IG_TEST_FLAG": "maybe"}) is False
    assert "WARN: unknown IG_TEST_FLAG 'maybe'; falling back to 0" in capsys.readouterr().out
    assert config.env_flag("IG_TEST_FLAG", True, {}) is True
