"""Import helpers and test doubles shared by the deterministic tests."""

from pathlib import Path
import shutil
import sys
from typing import AnyStr, Callable, Iterable
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PROJECT_ROOT / "src"


def add_src_to_path() -> None:
    """Import the src-layout package without installation."""
    if str(SRC_ROOT) not in sys.path:
        sys.path.insert(0, str(SRC_ROOT))


def write_old_layout(source: Path) -> None:
    """Replace ``magi_squad`` in the folder ``source`` by the package as it
    was before #245: the package and the command under their old names, also
    inside the files."""
    package = source / "agent_squad"
    shutil.move(source / "magi_squad", package)
    for path in package.rglob("*"):
        if path.suffix in (".py", ".md"):
            path.write_text(path.read_text().replace(
                "magi_squad", "agent_squad").replace(
                "magi-squad", "agent-squad"))


class FakeClock:
    """Stand-in for the time module: sleeping only advances a virtual clock.

    ``time()`` is the wall clock, ``wall`` seconds after the epoch when
    the clock starts, and advances with every sleep (#203).
    """

    def __init__(
        self, on_sleep: Callable[[], None] | None = None, *,
        wall: float = 0.0,
    ) -> None:
        self.now = 0.0
        self.wall = wall
        self.sleeps: list[float] = []
        self.on_sleep = on_sleep

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.wall + self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep()


# The advice that ends the message of a forge failure (#180), written out
# here so that a test never takes its expectation from the code under test.
ADVICE = (
    "The forge or the network may have failed rather than this command;"
    " before repeating a command that writes, re-read the PR or issue to see"
    " whether its write landed."
)


def assert_parts_in_order(
    case: unittest.TestCase, text: AnyStr, parts: Iterable[AnyStr],
) -> None:
    """Assert that ``text`` holds each of ``parts`` after the one before
    it, whatever lies between them (#180)."""
    position = 0
    for part in parts:
        found = text.find(part, position)
        case.assertNotEqual(
            found, -1, f"{part!r} not found after position {position} in"
            f" {text!r}",
        )
        position = found + len(part)


def between(text: str, before: str, after: str) -> str:
    """What lies between the first ``before`` and the next ``after``, so a
    test can check that no other part lies there whatever separates parts
    (#180)."""
    start = text.index(before) + len(before)
    return text[start:text.index(after, start)]
