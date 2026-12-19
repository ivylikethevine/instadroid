"""Instagram version profiles: one package per point where Instagram's UI changed (see docs/PROFILES.md
and igprofiles/base.py).

    igprofiles/
      base.py            BaseProfile, the contract every profile follows
      screens.py         which selector keys each screen needs (profile development and tests)
      v424/              __init__.py (Profile), selectors.py, fixtures/

A profile vXYZ covers Instagram XYZ.x up to the next profile, and the scraper picks the highest one at
or below the installed version (covering()). There is no profile for a version that changes nothing.
IG_PROFILE ("v424", or just "424") overrides the automatic choice.
"""

import importlib
import re
from pathlib import Path

from .base import BUILD, BaseProfile, build_major, major_of

MIN_MAJOR: int = 424  # oldest Instagram version this project supports: the lowest profile's major
# The build installed when nothing more specific is asked for (auto-install, `scraper.py install`,
# `new-profile restore`). Pinned, so validating a newer build doesn't change what gets installed.
# None means the newest validated build. tests/test_profiles.py checks it's a validated build.
DEFAULT_BUILD: str | None = "450.0.0.50.77"
_NAME: re.Pattern[str] = re.compile(r"^v(\d{3})$")


def _roots() -> list[Path]:
    """The directories profile packages are found in: this package's import path, read at call time (a
    scratch directory put ahead of it, as profile development's tests do, is searched first)."""
    return [Path(p) for p in __path__]


def version_key(build: str) -> tuple[int, ...]:
    """A build as a sortable tuple: "446.0.0.49.77" -> (446, 0, 0, 49, 77)."""
    return tuple(int(part.group()) for part in re.finditer(r"\d+", build))


def normalize(name: str) -> str:
    """ "445", "v445" and " V445 " all mean "v445"."""
    name = name.strip().lower()
    return name if name.startswith("v") else f"v{name}"


def available() -> list[str]:
    """Profile directory names at or above MIN_MAJOR, ascending: every vXYZ/ with an __init__.py."""
    names: set[str] = set()
    d: Path
    for d in (d for root in _roots() for d in root.iterdir()):
        m: re.Match[str] | None = _NAME.match(d.name)
        if m and (d / "__init__.py").is_file() and int(m.group(1)) >= MIN_MAJOR:
            names.add(d.name)
    return sorted(names)


def profile_dir(name: str) -> Path:
    """The directory of profile `name`: where its package is, or where a new one goes (the first root)."""
    name = normalize(name)
    return next((r / name for r in _roots() if (r / name / "__init__.py").is_file()), _roots()[0] / name)


def load(name: str) -> BaseProfile:
    """Import igprofiles/<name>/ and return an instance of its Profile. Raises ValueError for a name
    that isn't a valid, present profile, or a profile whose contents don't match its directory."""
    name = normalize(name)
    m: re.Match[str] | None = _NAME.match(name)
    if not m:
        raise ValueError(f"{name!r} is not a profile name (expected vXYZ, e.g. v{MIN_MAJOR})")
    if int(m.group(1)) < MIN_MAJOR:
        raise ValueError(f"{name} is below the supported floor (v{MIN_MAJOR})")
    if name not in available():
        raise ValueError(f"no profile directory igprofiles/{name}/ (available: {', '.join(available())})")
    profile_cls: type[BaseProfile] | None = getattr(
        importlib.import_module(f"igprofiles.{name}"), "Profile", None
    )
    if not (isinstance(profile_cls, type) and BaseProfile in profile_cls.__mro__):
        raise ValueError(f"igprofiles/{name}/__init__.py must define Profile(BaseProfile)")
    profile: BaseProfile = profile_cls()
    missing: list[str] = [a for a in ("major", "selectors") if not hasattr(profile, a)]
    if missing:
        raise ValueError(f"{name} Profile is missing {', '.join(missing)}")
    if profile.name != name:
        raise ValueError(f"igprofiles/{name}/ defines major={profile.major}, expected {int(m.group(1))}")
    wrong: list[str]
    if wrong := [b for b in profile.validated if not BUILD.fullmatch(b)]:
        raise ValueError(f"{name} lists validated builds that aren't full builds: {', '.join(wrong)}")
    if wrong := [b for b in profile.validated if build_major(b) < profile.major]:
        raise ValueError(f"{name} lists validated builds below {profile.major}: {', '.join(wrong)}")
    return profile


def covering(major: int | None, clamp: bool = False) -> str | None:
    """The profile that handles Instagram `major`: the highest one at or below it. None when `major`
    is None, or below every profile unless `clamp`, which gives the lowest one then."""
    if major is None:
        return None
    names: list[str] = available()
    return next((n for n in reversed(names) if int(n[1:]) <= major), names[0] if clamp else None)


def newest_build(profile: str | None = None) -> str | None:
    """The newest validated build of `profile`, or across every profile: default_build()'s fallback, and
    what check_new_builds.py compares APKPure against. None if nothing is validated."""
    names: list[str] = [normalize(profile)] if profile else available()
    builds: list[str] = [b for n in names for b in load(n).validated]
    return max(builds, key=version_key) if builds else None


def default_build(profile: str | None = None) -> str | None:
    """The build to install by default: DEFAULT_BUILD, unless `profile` is given and hasn't validated
    it, then the newest validated build (of `profile`, or of any profile)."""
    if DEFAULT_BUILD and (profile is None or DEFAULT_BUILD in load(profile).validated):
        return DEFAULT_BUILD
    return newest_build(profile)


def newer_build(installed: str | None) -> str | None:
    """The validated build to replace `installed` with when Instagram refuses to run until it's updated:
    DEFAULT_BUILD if that is newer, else the newest validated build if that is. None when nothing
    validated is newer, or the installed version is unknown."""
    if major_of(installed) is None:
        return None
    candidate: str | None
    for candidate in (DEFAULT_BUILD, newest_build()):
        if candidate and version_key(candidate) > version_key(installed or ""):
            return candidate
    return None


def select(requested: str = "", installed: str | None = None) -> tuple[BaseProfile, str | None]:
    """(profile, warning). IG_PROFILE (`requested`) when it names a loadable profile; otherwise the
    profile covering the `installed` version, or the newest profile when nothing is installed (or its
    version is unknown). A bad IG_PROFILE, or an installed version below every profile, still returns
    a profile, with a warning, rather than stopping the scraper."""
    warning: str | None = None
    if requested.strip():
        try:
            return load(requested), None
        except ValueError as e:
            warning = f"IG_PROFILE={requested!r}: {e}; choosing by installed version instead"
    major: int | None = major_of(installed)
    name: str = covering(major, clamp=True) or available()[-1]  # the newest when the version is unknown
    if major is not None and int(name[1:]) > major:
        below: str = f"Instagram {installed} is older than the oldest profile ({name}); using it anyway"
        warning = f"{warning}; {below}" if warning else below
    return load(name), warning


def fixtures_dir(name: str) -> Path:
    """The directory of the test fixtures shipped with a profile."""
    return profile_dir(name) / "fixtures"


def fixture(name: str, filename: str) -> Path:
    """Path to a test fixture shipped with a profile, e.g. fixture("v424", "feed_445.xml")."""
    return fixtures_dir(name) / filename
