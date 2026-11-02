import sys

from smoke import add, interpreter


def test_add() -> None:
    assert add(2, 3) == 5


def test_interpreter() -> None:
    expected = "3.13 or later" if sys.version_info >= (3, 13) else "before 3.13"
    assert interpreter() == expected
