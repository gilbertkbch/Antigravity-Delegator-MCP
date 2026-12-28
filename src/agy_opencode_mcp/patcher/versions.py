"""Semantic-version parsing and update decision helpers for the patcher.

The patcher intentionally treats an unknown/unreadable *installed* version as
outdated (so a valid release always offers an update), while an
unknown/unreadable/unavailable *latest* version always means "do nothing".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import total_ordering

_STRICT_VERSION_RE = re.compile(
    r"^[vV]?(?P<major>\d+)(?:\.(?P<minor>\d+))?(?:\.(?P<patch>\d+))?"
    r"(?:-(?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)

# Extract a semver-looking token from free-form output such as
# "opencode v2.6.7" or "opencode version 2.7.0-beta.1 (build ...)".
_EXTRACT_VERSION_RE = re.compile(
    r"(?<![0-9A-Za-z])[vV]?"
    r"(?P<version>\d+(?:\.\d+){1,2}"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)"
)


def _prerelease_key(identifier: str) -> tuple[int, int, str]:
    if identifier.isdigit():
        return (0, int(identifier), "")
    return (1, 0, identifier)


@total_ordering
@dataclass(frozen=True, slots=True)
class SemVer:
    """A parsed semantic version.

    Leading ``v``/``V`` prefixes and build metadata are ignored for ordering.
    Missing minor/patch components default to ``0``.
    """

    major: int
    minor: int = 0
    patch: int = 0
    prerelease: tuple[str, ...] = ()

    @property
    def is_prerelease(self) -> bool:
        return bool(self.prerelease)

    def __str__(self) -> str:
        core = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            return f"{core}-{'.'.join(self.prerelease)}"
        return core

    def _compare_prerelease(self, other: "SemVer") -> int:
        # A release version has higher precedence than any pre-release with
        # the same numeric triple.
        if not self.prerelease and not other.prerelease:
            return 0
        if not self.prerelease:
            return 1
        if not other.prerelease:
            return -1
        left = [_prerelease_key(part) for part in self.prerelease]
        right = [_prerelease_key(part) for part in other.prerelease]
        if left == right:
            return 0
        # Python compares tuples lexicographically, with a shorter prefix
        # sorting before a longer one (matching semver precedence).
        return -1 if tuple(left) < tuple(right) else 1

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return (
            self.major == other.major
            and self.minor == other.minor
            and self.patch == other.patch
            and self.prerelease == other.prerelease
        )

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        if (self.major, self.minor, self.patch) != (
            other.major,
            other.minor,
            other.patch,
        ):
            return (self.major, self.minor, self.patch) < (
                other.major,
                other.minor,
                other.patch,
            )
        return self._compare_prerelease(other) < 0


def _parse_strict(raw: str) -> SemVer | None:
    match = _STRICT_VERSION_RE.match(raw.strip())
    if match is None:
        return None
    prerelease = match.group("prerelease")
    parts = tuple(part for part in prerelease.split(".") if part) if prerelease else ()
    return SemVer(
        major=int(match.group("major")),
        minor=int(match.group("minor") or 0),
        patch=int(match.group("patch") or 0),
        prerelease=parts,
    )


def extract_version(raw: str | None) -> str | None:
    """Extract the first semver-like token from free-form text.

    ``"opencode v2.6.7"`` -> ``"2.6.7"``. Returns ``None`` when no version
    token is present.
    """

    if not isinstance(raw, str) or not raw.strip():
        return None
    match = _EXTRACT_VERSION_RE.search(raw)
    if match is None:
        return None
    token = match.group("version").strip()
    parsed = _parse_strict(token)
    if parsed is None:
        return None
    return token


def parse_version(raw: str | None) -> SemVer | None:
    """Parse a version string (optionally prefixed with ``v``/``V``).

    Returns ``None`` when the value is absent, blank, or not a valid version.
    Surrounding text is tolerated via :func:`extract_version`.
    """

    if not isinstance(raw, str) or not raw.strip():
        return None
    parsed = _parse_strict(raw)
    if parsed is not None:
        return parsed
    extracted = extract_version(raw)
    if extracted is None:
        return None
    return _parse_strict(extracted)


def should_update_version(
    installed_version: str | None,
    latest_version: str | None,
) -> bool:
    """Return True when ``latest_version`` is a strictly newer valid version.

    - Unavailable/unreadable ``latest_version`` -> False (do nothing).
    - Unreadable/blank ``installed_version`` + valid ``latest_version`` -> True.
    - Both valid -> strict semver comparison (never downgrade).
    """

    latest = parse_version(latest_version)
    if latest is None:
        return False
    installed = parse_version(installed_version)
    if installed is None:
        return True
    return installed < latest


def should_update_to_supported_version(
    detected_version: str | None,
    supported_version: str | None,
) -> bool:
    """Return True only when both versions are valid and detected < supported.

    Missing, empty, or unreadable detected/supported versions return False,
    and equal or newer detected versions also return False.
    """

    supported = parse_version(supported_version)
    if supported is None:
        return False
    detected = parse_version(detected_version)
    if detected is None:
        return False
    return detected < supported


__all__ = [
    "SemVer",
    "extract_version",
    "parse_version",
    "should_update_to_supported_version",
    "should_update_version",
]
