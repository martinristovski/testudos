import sys


def add(a: int, b: int) -> int:
    return a + b


def interpreter() -> str:
    # One branch per side of 3.13: a run on one version covers half of this,
    # and only versions on both sides together reach 100%. CI's fan-out job
    # checks its threshold across versions with exactly that.
    if sys.version_info >= (3, 13):
        return "3.13 or later"
    return "before 3.13"
