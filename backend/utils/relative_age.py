"""
Reads rounded ages from app labels: "vor 4 Minuten", "1 hr 5 min ago" (#26).

An app rounds, so a label is a window, not a moment: "vor 4 Minuten" means at
least 4 and less than 5 minutes. parse_age() returns that window.

A wrong age can make old data look new, so the whole label has to be understood:
one age, and around it only words from _FILLER. "vor 3 Monaten, geprüft vor 5
Minuten", "about 5 minutes ago" and "Update failed: 4 minutes ago" are unknown
(None). German and English are supported.
"""

import re
from datetime import timedelta
from typing import NamedTuple, Optional


class AgeWindow(NamedTuple):
    youngest: timedelta
    oldest: timedelta


_SECOND, _MINUTE, _HOUR, _DAY, _WEEK = 1, 60, 3600, 86400, 604800

_UNITS_DE = {
    r"sekunden?|sek\.?": _SECOND,
    r"minuten?|min\.?": _MINUTE,
    r"stunden?|std\.?": _HOUR,
    r"tag(?:en?)?": _DAY,
    r"wochen?": _WEEK,
}
_UNITS_EN = {
    r"seconds?|secs?\.?|s": _SECOND,
    r"minutes?|mins?\.?|m": _MINUTE,
    r"hours?|hrs?\.?|h": _HOUR,
    r"days?|d": _DAY,
    r"weeks?|w": _WEEK,
}
_ONES = r"einem|einer|eine|ein|an|a|one"

# Words that may surround an age without changing what it means. Keep verbs in
# the past: "werden soeben aktualisiert" is a refresh still running.
_FILLER = set(
    "letzte letzter letztes zuletzt aktualisierung aktualisiert stand daten "
    "fahrzeugdaten fahrzeuginformationen synchronisierung synchronisiert wurde wurden "
    "last update updated sync synced refreshed data vehicle was were "
    ": . ( )".split()
)


def _amounts(units: dict, joiner: str) -> str:
    """One or more "<number> <unit>", e.g. "1 Stunde und 5 Minuten"."""
    one = _amount(units)
    return rf"(?P<amounts>{one}(?:(?: ?, ?| {joiner} | )?{one})*)"


def _amount(units: dict, groups: bool = False) -> str:
    number, unit = ("(", "(") if groups else ("(?:", "(?:")
    # A word number needs a space after it, or "and" would read as "an d"
    return (
        rf"{number}(?<!\d)\d{{1,4}}(?= ?\w)|(?<!\w)(?:{_ONES})(?= )) ?"
        rf"{unit}{'|'.join(units)})(?![^\W\d])"
    )


_AGES = [
    (re.compile(rf"\bvor {_amounts(_UNITS_DE, 'und')}"), _UNITS_DE),
    (re.compile(rf"{_amounts(_UNITS_EN, 'and')} ago\b"), _UNITS_EN),
]
_AMOUNT = {id(u): re.compile(_amount(u, groups=True)) for u in (_UNITS_DE, _UNITS_EN)}

# Under a minute
_NOW = re.compile(
    r"\bvor (?:wenigen|einigen) sekunden\b|\bsoeben\b|\bgerade eben\b"
    r"|\bjust now\b|\b(?:a )?few seconds ago\b"
)
# A bare "jetzt" / "now" only alone or as the value of a caption: "Jetzt
# aktualisieren" and "Update: now" can be buttons.
_BARE_NOW = re.compile(
    r"(?:(?:letzte aktualisierung|aktualisiert|stand|last updated?|updated): ?)?(?:jetzt|now)"
)


def _seconds(unit: str, units: dict) -> int:
    return next(s for pattern, s in units.items() if re.fullmatch(pattern, unit))


def _only_filler(text: str) -> bool:
    return all(token in _FILLER for token in re.findall(r"\w+|[^\w\s]", text))


def _normalized(text: Optional[str]) -> str:
    return " ".join((text or "").split()).casefold()


def is_caption(text: Optional[str]) -> bool:
    """A label such as "Letzte Aktualisierung:" that states no time at all."""
    return _only_filler(_normalized(text))


def parse_age(text: Optional[str]) -> Optional[AgeWindow]:
    """The age window a label states, or None when it is not certain."""
    label = _normalized(text)
    if not label or re.search(r"\d\s*M\b", text):  # "3M ago" can mean months
        return None
    if _BARE_NOW.fullmatch(label):
        return AgeWindow(timedelta(0), timedelta(seconds=_MINUTE))

    found = [(m, None) for m in _NOW.finditer(label)]
    found += [(m, units) for regex, units in _AGES for m in regex.finditer(label)]
    if len(found) != 1:
        return None
    match, units = found[0]
    if not _only_filler(label[: match.start()] + " " + label[match.end() :]):
        return None
    if units is None:
        return AgeWindow(timedelta(0), timedelta(seconds=_MINUTE))

    total, smallest = 0, _WEEK
    for number, unit in _AMOUNT[id(units)].findall(match.group("amounts")):
        seconds = _seconds(unit, units)
        total += (int(number) if number.isdigit() else 1) * seconds
        smallest = min(smallest, seconds)
    return AgeWindow(timedelta(seconds=total), timedelta(seconds=total + smallest))
