"""A scripted stand-in for a uiautomator2 device, driven by synthetic hierarchy XML.

Each screen is a hierarchy string built with node()/hierarchy(). Nodes may carry two attributes a
real dump never has (parse_hierarchy() ignores unknown attributes):

  goto="<screen>"  tapping the node switches to that screen ("" = the tap does nothing)
  clip="<text>"    tapping the node copies that text to the clipboard

Back presses and swipes use per-screen maps: `back`, `scroll` (swipe up) and `hswipe` (horizontal); a
swipe down does nothing. The launcher screen is outside Instagram: app_current() reports the launcher
there, and app_start() brings Instagram back on `launch_screen`. A screenshot is noise seeded by the
screen's name, so crops of different screens hash differently and the same screen's alike.

A device can misbehave on request: `shell_replies` maps a command prefix to the output it gets or the
exception it raises ("" matches every command, the first match wins; a list answers one entry per call,
its last repeating), `fail_taps` lists nodes (by content-desc or the id after the slash) whose next tap
raises LookupError, once per entry, `fail_info` does the same for reading a node's bounds,
`launch_blocked` ignores that many launches, and `clipboard_error` makes reading the clipboard raise.

What the scraper did is recorded: `history` (every screen shown, the current one last), `taps`, `presses`,
`swipes`, `typed`, `launches`, `queries` (each selector's keyword arguments), `waits` (each exists()
timeout), `shell_trips` (each shell round trip) and `shell_calls` (each command a round trip ran).

Only the slice of the uiautomator2 API the scraper actually uses is implemented.
"""

import functools
import random
import re
import zlib
from collections.abc import Iterable

from instadroid.common import parse_bounds
from lxml import etree
from PIL import Image, ImageOps

from tests.support import scripted_reply

IG_PKG: str = "com.instagram.android"
LAUNCHER_PKG: str = "com.android.launcher3"
WIDTH: int = 1080
HEIGHT: int = 2340

type Node = tuple[dict[str, str], list[Node]]


def node(
    rid: str = "",
    cls: str = "android.view.View",
    text: str = "",
    desc: str = "",
    bounds: tuple[int, int, int, int] = (0, 0, WIDTH, 100),
    children: Iterable[Node] = (),
    **extra: str | None,
) -> Node:
    """One hierarchy node. A bare `rid` is expanded to Instagram's "<pkg>:id/<rid>" form."""
    if rid and ":" not in rid:
        rid = f"{IG_PKG}:id/{rid}"
    attrs: dict[str, str] = {
        "class": cls,
        "package": IG_PKG,
        "resource-id": rid,
        "text": text,
        "content-desc": desc,
        "bounds": "[{},{}][{},{}]".format(*bounds),
    }
    attrs.update({k: v for k, v in extra.items() if v is not None})
    return attrs, list(children)


def hierarchy(*children: Node) -> str:
    root: etree._Element = etree.Element("hierarchy", rotation="0")

    def add(parent: etree._Element, n: Node) -> None:
        attrs: dict[str, str]
        kids: list[Node]
        attrs, kids = n
        el: etree._Element = etree.SubElement(parent, "node", attrs)
        kid: Node
        for kid in kids:
            add(el, kid)

    add(root, node(cls="android.widget.FrameLayout", bounds=(0, 0, WIDTH, HEIGHT), children=children))
    return etree.tostring(root, encoding="unicode")


LAUNCHER: str = hierarchy()


@functools.lru_cache(maxsize=256)
def _parsed(xml: str) -> tuple[etree._Element, ...]:
    """A screen's nodes, parsed once per distinct XML: the fakes only read them."""
    return tuple(etree.fromstring(xml.encode()).iter("node"))


@functools.cache
def _screen_image(screen: str) -> Image.Image:
    rng: random.Random = random.Random(zlib.crc32(screen.encode()))
    noise: Image.Image = Image.frombytes(
        "L", (WIDTH // 8, HEIGHT // 8), rng.randbytes(WIDTH // 8 * (HEIGHT // 8))
    )
    return ImageOps.fit(noise, (WIDTH, HEIGHT)).convert("RGB")


def screen_image(screen: str) -> Image.Image:
    """The screenshot FakeDevice takes on `screen`: photo-like noise seeded by its name (a copy, free to draw
    on)."""
    return _screen_image(screen).copy()


class Out:
    def __init__(self, output: str) -> None:
        self.output: str = output


def _bounds(n: etree._Element) -> tuple[int, int, int, int]:
    return parse_bounds(n.get("bounds")) or (0, 0, 0, 0)


def _area(n: etree._Element) -> int:
    x1: int
    x2: int
    y1: int
    y2: int
    x1, y1, x2, y2 = _bounds(n)
    return (x2 - x1) * (y2 - y1)


def _labels(n: etree._Element) -> tuple[str, str]:
    """What fail_taps and fail_info name a node by: its content-desc and the id after the slash."""
    return n.get("content-desc") or "", (n.get("resource-id") or "").rpartition("/")[2]


def _matches(n: etree._Element, key: str, value: str | list[str]) -> bool:
    if not isinstance(value, str):
        raise NotImplementedError(f"selector {key!r} with a list value")
    if key == "text":
        return (n.get("text") or "") == value
    if key == "textContains":  # ignores case, as UiSelector's does
        return value.lower() in (n.get("text") or "").lower()
    if key == "textMatches":
        return re.fullmatch(value, n.get("text") or "") is not None
    if key == "description":
        return (n.get("content-desc") or "") == value
    if key == "descriptionMatches":
        return re.fullmatch(value, n.get("content-desc") or "") is not None
    if key == "resourceIdMatches":
        return re.fullmatch(value, n.get("resource-id") or "") is not None
    if key == "className":
        return n.get("class") == value
    raise NotImplementedError(f"selector {key!r}")


class FakeSelector:
    def __init__(self, dev: FakeDevice, kw: dict[str, str | list[str]], index: int | None = None) -> None:
        self._dev, self._kw, self._index = dev, kw, index

    def _all(self) -> list[etree._Element]:
        return [n for n in self._dev.nodes() if all(_matches(n, k, v) for k, v in self._kw.items())]

    def _nodes(self) -> list[etree._Element]:
        found: list[etree._Element] = self._all()
        return found if self._index is None else found[self._index : self._index + 1]

    def exists(self, timeout: float = 0) -> bool:
        self._dev.waits.append(timeout)
        return bool(self._nodes())

    @property
    def count(self) -> int:
        return len(self._all())

    def __getitem__(self, instance: int) -> FakeSelector:
        return FakeSelector(self._dev, self._kw, instance)

    def click(self, timeout: float | None = None) -> None:
        found: list[etree._Element] = self._nodes()
        if not found:
            raise LookupError(f"no node matches {self._kw}")
        self._dev.tap(found[0])

    def set_text(self, text: str, timeout: float | None = None) -> None:
        self._dev.typed.append((self._index, text))

    @property
    def info(self) -> dict[str, dict[str, int]]:
        found: list[etree._Element] = self._nodes()
        if not found:
            raise LookupError(f"no node matches {self._kw}")
        label: str
        for label in _labels(found[0]):
            if label in self._dev.fail_info:
                self._dev.fail_info.remove(label)
                raise LookupError(f"node vanished: {label}")
        x1: int
        x2: int
        y1: int
        y2: int
        x1, y1, x2, y2 = _bounds(found[0])
        return {"bounds": {"left": x1, "top": y1, "right": x2, "bottom": y2}}


class FakeDevice:
    @property
    def info(self) -> dict[str, str | int | bool | None]:
        return {"productName": "redroid_x86_64"}

    def __init__(
        self,
        screens: dict[str, str],
        start: str,
        *,
        back: dict[str, str] | None = None,
        scroll: dict[str, str] | None = None,
        hswipe: dict[str, str] | None = None,
        launch_screen: str = "home",
        launch_blocked: int = 0,
        installed: Iterable[str] = (IG_PKG,),
        ig_version: str = "445.0.0.45.83",
        shell_replies: dict[str, str | Exception | list[str | Exception]] | None = None,
        fail_taps: Iterable[str] = (),
    ) -> None:
        self.screens = {"launcher": LAUNCHER, **screens}
        self.history = [start]
        self.back, self.scroll, self.hswipe = back or {}, scroll or {}, hswipe or {}
        self.launch_screen, self.launch_blocked = launch_screen, launch_blocked
        self.installed, self.ig_version = list(installed), ig_version
        self.props = {
            "ro.build.version.release": "13",
            "ro.build.version.sdk": "33",
            "ro.product.name": "redroid",
        }
        self._clipboard: str | None = ""
        self.clipboard_settable: bool = True  # False: set_clipboard() changes nothing
        self.clipboard_error: Exception | None = None
        self.shell_replies: dict[str, str | Exception | list[str | Exception]] = shell_replies or {}
        self.fail_taps: list[str] = list(fail_taps)
        self.fail_info: list[str] = []
        self.taps: list[tuple[int, int]] = []
        self.presses: list[str] = []
        self.swipes: list[tuple[int, int, int, int]] = []
        self.typed: list[tuple[int | None, str]] = []
        self.launches: list[tuple[str, str | None]] = []
        self.queries: list[dict[str, str | list[str]]] = []
        self.waits: list[float] = []
        self.shell_trips: list[str] = []
        self.shell_calls: list[str] = []

    # --- state --------------------------------------------------------------------------------
    @property
    def screen(self) -> str:
        return self.history[-1]

    @screen.setter
    def screen(self, screen: str) -> None:
        self._go(screen)

    def _go(self, screen: str | None) -> None:
        if screen:
            self.history.append(screen)

    def nodes(self) -> list[etree._Element]:
        return list(_parsed(self.screens[self.screen]))

    def tap(self, n: etree._Element) -> None:
        label: str
        for label in _labels(n):
            if label in self.fail_taps:
                self.fail_taps.remove(label)
                raise LookupError(f"node gone: {label}")
        if n.get("clip") is not None:
            self.clipboard = n.get("clip")
        self._go(n.get("goto") or None)

    # --- uiautomator2 API ---------------------------------------------------------------------
    def __call__(self, **kwargs: str | list[str]) -> FakeSelector:
        self.queries.append(kwargs)
        return FakeSelector(self, kwargs)

    @property
    def clipboard(self) -> str | None:
        if self.clipboard_error is not None:
            raise self.clipboard_error
        return self._clipboard

    @clipboard.setter
    def clipboard(self, text: str | None) -> None:
        self._clipboard = text

    def set_clipboard(self, text: str, label: str | None = None) -> None:
        if self.clipboard_settable:
            self.clipboard = text

    def dump_hierarchy(self) -> str:
        return self.screens[self.screen]

    def screenshot(self) -> Image.Image:
        return screen_image(self.screen)

    def window_size(self) -> tuple[int, int]:
        return WIDTH, HEIGHT

    def implicitly_wait(self, seconds: float | None = None) -> float:
        return 0.0 if seconds is None else seconds

    def app_list(self) -> list[str]:
        return list(self.installed)

    def install(self, pkg: str = IG_PKG) -> None:
        """Not part of the real uiautomator2 API; a test hook so a fake `adb install` can flip app_list()
        from absent to present."""
        if pkg not in self.installed:
            self.installed.append(pkg)

    def app_current(self) -> dict[str, str]:
        return {"package": LAUNCHER_PKG if self.screen == "launcher" else IG_PKG}

    def app_start(self, package_name: str, activity: str | None = None, stop: bool = False) -> None:
        self.launches.append((package_name, activity))
        if self.launch_blocked > 0:
            self.launch_blocked -= 1
        elif package_name == IG_PKG and self.screen == "launcher":
            self._go(self.launch_screen)

    def shell(self, cmdargs: str | list[str], timeout: float = 60) -> Out:
        joined: str = " ".join(cmdargs) if isinstance(cmdargs, list) else cmdargs
        self.shell_trips.append(joined)
        self.shell_calls.extend(joined.split("; "))  # one entry per command, as the device's sh runs them
        reply: str | Exception | None = scripted_reply(self.shell_replies, joined, None)
        if isinstance(reply, Exception):
            raise reply
        if reply is not None:
            return Out(reply)
        if "resolve-activity" in joined:
            return Out(f"priority=0 preferredOrder=0\n{IG_PKG}/com.instagram.mainactivity.LauncherActivity")
        if joined.startswith("pm path"):
            return Out(f"package:/data/app/{IG_PKG}-1/base.apk" if IG_PKG in self.installed else "")
        if joined.startswith("dumpsys package"):
            installed: bool = IG_PKG in self.installed
            return Out(f"  Package [{IG_PKG}]\n    versionName={self.ig_version}\n" if installed else "")
        if joined.startswith("getprop "):
            return Out("\n".join(self.props.get(c.split()[-1], "") for c in joined.split("; ")))
        return Out("")

    def press(self, key: str) -> None:
        self.presses.append(key)
        if key == "home":
            self._go("launcher")
        elif key == "back":
            self._go(self.back.get(self.screen))

    def swipe(self, fx: int, fy: int, tx: int, ty: int, duration: float | None = None) -> None:
        self.swipes.append((fx, fy, tx, ty))
        if abs(tx - fx) > abs(ty - fy):
            self._go(self.hswipe.get(self.screen))
        elif ty < fy:
            self._go(self.scroll.get(self.screen))

    def click(self, x: int, y: int) -> None:
        """Coordinate tap: the smallest node under the point that does something, else the smallest."""
        self.taps.append((x, y))
        hits: list[etree._Element] = [n for n in self.nodes() if _contains(n, x, y)]
        actionable: list[etree._Element] = [
            n for n in hits if n.get("goto") is not None or n.get("clip") is not None
        ]
        pool: list[etree._Element] = actionable or hits
        if pool:
            self.tap(min(pool, key=_area))


def _contains(n: etree._Element, x: int, y: int) -> bool:
    x1: int
    x2: int
    y1: int
    y2: int
    x1, y1, x2, y2 = _bounds(n)
    return x1 <= x <= x2 and y1 <= y <= y2
