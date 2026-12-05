# This file is subject to the terms and conditions defined
# in file 'LICENSE', which is part of this source code package.

"""EResult values that survive the steam library knowing fewer of them than Steam sends.

The steam library's EResult lags behind SteamKit's (and Steam's): ``EResult(121)`` raises
ValueError, and names such as ``InvalidSignature`` don't exist. Code ported from SteamKit uses
``eresult()`` to convert and ``members()`` to name sets of results, so an unexpected value is
reported instead of crashing the error handling.
"""

from steam.enums import EResult


class UnknownEResult(int):
    """An EResult value the steam library has no member for; compares like its number."""

    @property
    def name(self):
        return f"EResult {int(self)}"

    def __repr__(self):
        return f"<UnknownEResult {int(self)}>"


def eresult(value):
    """The EResult member for value, or an UnknownEResult."""
    try:
        return EResult(int(value))
    except ValueError:
        return UnknownEResult(int(value))


def members(*names):
    """The EResult members with these names that the steam library knows (others are skipped)."""
    return tuple(getattr(EResult, name) for name in names if hasattr(EResult, name))
