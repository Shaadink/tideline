"""Transliteration-aware name screening (feature M5).

Sanctions lists publish names as the designating authority wrote them. The same ship appears as
"NORDIC EMBER", "M/V Nordic Ember", "NORDIC AMBER" after a typo, and "НОРДИК ЭМБЕР" in a Russian
register. A screening engine that compares strings exactly finds none of those, and one that
compares them loosely drowns a desk in noise.

So matching here is a pipeline, and every stage is visible in the result:

1. **Transliterate.** Cyrillic and Greek are mapped to Latin with a fixed table, and diacritics
   are stripped by Unicode decomposition. No language detection, no guessing.
2. **Normalise.** Case folded, punctuation removed, vessel prefixes ("M/V", "MT", "MOTOR
   TANKER") and corporate suffixes ("LTD", "LLC", "PTE") dropped, whitespace collapsed.
3. **Compare twice.** Jaro-Winkler over the whole normalised string catches typos and
   transpositions; a token-set ratio catches re-ordered and partial names. The score is the
   larger, because the two failure modes are different and either is a real match.

Every match carries its score, which stage produced it, and both normalised forms, because a
screening hit that a human cannot check is a liability. Nothing here decides anything: the caller
sets the threshold and a person reviews what crosses it.

Implemented from the definitions rather than taken from a library: the comparison has to produce
the same number on this machine, in CI, on Databricks and in an evidence pack five years from
now, and a scoring function that changed with a dependency upgrade would make past decisions
unreproducible.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

#: Cyrillic to Latin, the transliteration the lists themselves tend to use.
CYRILLIC: Final[Mapping[str, str]] = {
    "А": "A",  # noqa: RUF001
    "Б": "B",
    "В": "V",  # noqa: RUF001
    "Г": "G",
    "Д": "D",
    "Е": "E",  # noqa: RUF001
    "Ё": "E",
    "Ж": "ZH",
    "З": "Z",  # noqa: RUF001
    "И": "I",
    "Й": "I",
    "К": "K",  # noqa: RUF001
    "Л": "L",
    "М": "M",  # noqa: RUF001
    "Н": "N",  # noqa: RUF001
    "О": "O",  # noqa: RUF001
    "П": "P",
    "Р": "R",  # noqa: RUF001
    "С": "S",  # noqa: RUF001
    "Т": "T",  # noqa: RUF001
    "У": "U",  # noqa: RUF001
    "Ф": "F",
    "Х": "KH",  # noqa: RUF001
    "Ц": "TS",
    "Ч": "CH",
    "Ш": "SH",
    "Щ": "SHCH",
    "Ъ": "",
    "Ы": "Y",
    "Ь": "",  # noqa: RUF001
    "Э": "E",
    "Ю": "YU",
    "Я": "YA",
}

#: Greek to Latin, for the Greek registers.
GREEK: Final[Mapping[str, str]] = {
    "Α": "A",  # noqa: RUF001
    "Β": "V",  # noqa: RUF001
    "Γ": "G",
    "Δ": "D",
    "Ε": "E",  # noqa: RUF001
    "Ζ": "Z",  # noqa: RUF001
    "Η": "I",  # noqa: RUF001
    "Θ": "TH",
    "Ι": "I",  # noqa: RUF001
    "Κ": "K",  # noqa: RUF001
    "Λ": "L",
    "Μ": "M",  # noqa: RUF001
    "Ν": "N",  # noqa: RUF001
    "Ξ": "X",
    "Ο": "O",  # noqa: RUF001
    "Π": "P",
    "Ρ": "R",  # noqa: RUF001
    "Σ": "S",
    "Τ": "T",  # noqa: RUF001
    "Υ": "Y",  # noqa: RUF001
    "Φ": "F",
    "Χ": "CH",  # noqa: RUF001
    "Ψ": "PS",
    "Ω": "O",
}

#: Vessel-type prefixes that carry no identity.
VESSEL_PREFIXES: Final[frozenset[str]] = frozenset(
    {
        "MV",
        "MT",
        "SS",
        "MS",
        "FV",
        "TS",
        "MOTOR",
        "TANKER",
        "VESSEL",
        "SHIP",
    }
)

#: A run of single letters joined by dots or slashes: "M/V", "S.A.", "U.S.A.".
ABBREVIATION: Final = re.compile(r"(?<![A-Z0-9])((?:[A-Z0-9][./])+[A-Z0-9]?)(?![A-Z0-9])")

#: Corporate suffixes that carry no identity either.
COMPANY_SUFFIXES: Final[frozenset[str]] = frozenset(
    {
        "LTD",
        "LIMITED",
        "LLC",
        "LLP",
        "INC",
        "CORP",
        "CORPORATION",
        "CO",
        "COMPANY",
        "PTE",
        "PVT",
        "PLC",
        "GMBH",
        "AG",
        "SA",
        "SAS",
        "SRL",
        "BV",
        "NV",
        "AS",
        "OY",
        "JSC",
        "OOO",
        "OAO",
        "PAO",
        "FZE",
        "FZC",
        "DMCC",
        "SHIPPING",
        "MARITIME",
        "MARINE",
        "GROUP",
        "HOLDINGS",
        "HOLDING",
        "TRADING",
        "MANAGEMENT",
    }
)

#: Jaro-Winkler's prefix bonus and the longest prefix it applies to.
WINKLER_SCALE: Final[float] = 0.1
WINKLER_MAX_PREFIX: Final[int] = 4


class MatchKind(StrEnum):
    """Which comparison produced a score."""

    #: The normalised strings are identical.
    EXACT = "EXACT"
    #: Jaro-Winkler similarity over the whole string: typos and transpositions.
    EDIT = "EDIT"
    #: Token-set similarity: re-ordered, partial or extended names.
    #: (S105 below: this is a comparison method, not a credential.)
    TOKEN = "TOKEN"  # noqa: S105


@dataclass(frozen=True, slots=True)
class NameMatch:
    """One candidate, scored, with everything a human needs to check it."""

    query: str
    candidate: str
    score: float
    kind: MatchKind
    normalised_query: str
    normalised_candidate: str
    subject_key: str | None = None

    @property
    def is_exact(self) -> bool:
        """True when the two names are the same once normalised."""
        return self.kind is MatchKind.EXACT

    def explain(self) -> str:
        """One line a reviewer can read."""
        return (
            f"{self.score:.2f} {self.kind}: {self.query!r} ~ {self.candidate!r} "
            f"({self.normalised_query!r} ~ {self.normalised_candidate!r})"
        )

    def to_row(self) -> dict[str, Any]:
        """Return the row form carried in the API and in evidence packs."""
        return {
            "query": self.query,
            "candidate": self.candidate,
            "subject_key": self.subject_key,
            "score": round(self.score, 4),
            "kind": str(self.kind),
            "normalised_query": self.normalised_query,
            "normalised_candidate": self.normalised_candidate,
        }


def transliterate(text: str) -> str:
    """Return *text* in Latin letters, with diacritics removed.

    Decomposition first, so "Ø" and "é" lose their marks, then the fixed Cyrillic and Greek
    tables. No language is detected and nothing is guessed: a character with no mapping is kept
    as it is, so an unmapped script degrades into a name that simply will not match rather than
    into a wrong one.
    """
    upper = text.upper()
    mapped = "".join(
        CYRILLIC.get(character, GREEK.get(character, character)) for character in upper
    )
    decomposed = unicodedata.normalize("NFKD", mapped)
    stripped = "".join(
        character for character in decomposed if not unicodedata.combining(character)
    )
    return stripped.replace("Ø", "O").replace("Æ", "AE").replace("Đ", "D").replace("Ł", "L")


def _join_abbreviations(text: str) -> str:
    """Return *text* with dotted and slashed abbreviations closed up into single words."""
    return ABBREVIATION.sub(lambda found: found.group(0).replace(".", "").replace("/", ""), text)


def tokens(text: str) -> tuple[str, ...]:
    """Return the identifying words of a name, prefixes and corporate suffixes removed."""
    # "M/V" and "S.A." are one word each. Splitting on the punctuation first would leave the
    # letters "M", "V", "S", "A", none of which is a known prefix or suffix, so the whole point
    # of the two tables would be lost on exactly the forms the lists use most.
    joined = _join_abbreviations(transliterate(text))
    cleaned = "".join(character if character.isalnum() else " " for character in joined)
    words = [word for word in cleaned.split() if word]
    kept = [word for word in words if word not in VESSEL_PREFIXES and word not in COMPANY_SUFFIXES]
    # A name that is *nothing but* prefixes keeps them: "M/V" alone is a bad name, but dropping
    # it to the empty string would make it match everything.
    return tuple(kept or words)


def normalise_name(text: str) -> str:
    """Return the canonical form two names are compared in."""
    return " ".join(tokens(text))


def jaro(first: str, second: str) -> float:
    """Return the Jaro similarity of two strings, 0.0 to 1.0."""
    if first == second:
        return 1.0
    if not first or not second:
        return 0.0
    window = max(len(first), len(second)) // 2 - 1
    window = max(window, 0)

    first_matched = [False] * len(first)
    second_matched = [False] * len(second)
    matches = 0
    for index, character in enumerate(first):
        start = max(0, index - window)
        end = min(index + window + 1, len(second))
        for other in range(start, end):
            if second_matched[other] or second[other] != character:
                continue
            first_matched[index] = True
            second_matched[other] = True
            matches += 1
            break
    if matches == 0:
        return 0.0

    transpositions = 0
    position = 0
    for index, character in enumerate(first):
        if not first_matched[index]:
            continue
        while not second_matched[position]:
            position += 1
        if character != second[position]:
            transpositions += 1
        position += 1

    half = transpositions / 2
    return (matches / len(first) + matches / len(second) + (matches - half) / matches) / 3


def jaro_winkler(first: str, second: str) -> float:
    """Return the Jaro-Winkler similarity, which favours a shared prefix.

    Ships and companies are routinely renamed by changing the last word, so a shared opening is
    genuinely more informative here than a shared ending.
    """
    base = jaro(first, second)
    if base == 0.0:
        return 0.0
    prefix = 0
    for left, right in zip(first, second, strict=False):
        if left != right or prefix >= WINKLER_MAX_PREFIX:
            break
        prefix += 1
    return base + prefix * WINKLER_SCALE * (1 - base)


def token_set_ratio(first: str, second: str) -> float:
    """Return how far one name's words are contained in the other's, 0.0 to 1.0.

    Catches what edit distance cannot: a re-ordering ("EMBER NORDIC"), a partial name ("NORDIC"),
    and an extended one ("NORDIC EMBER II"). Scored on the smaller token set, because a short
    name fully contained in a long one is the case that matters - "ROSNEFT" inside "ROSNEFT
    TRADING SA" is a hit, not a coincidence.
    """
    left = set(tokens(first))
    right = set(tokens(second))
    if not left or not right:
        return 0.0
    shared = left & right
    if not shared:
        return 0.0
    return len(shared) / min(len(left), len(right))


def score_names(query: str, candidate: str) -> NameMatch:
    """Score one pair of names, keeping whichever comparison found more."""
    left = normalise_name(query)
    right = normalise_name(candidate)
    if left == right:
        return NameMatch(
            query=query,
            candidate=candidate,
            score=1.0,
            kind=MatchKind.EXACT,
            normalised_query=left,
            normalised_candidate=right,
        )
    edit = jaro_winkler(left, right)
    token = token_set_ratio(query, candidate)
    kind = MatchKind.EDIT if edit >= token else MatchKind.TOKEN
    return NameMatch(
        query=query,
        candidate=candidate,
        score=max(edit, token),
        kind=kind,
        normalised_query=left,
        normalised_candidate=right,
    )


@dataclass(frozen=True, slots=True)
class Candidate:
    """A name to screen against, and what it belongs to."""

    name: str
    subject_key: str
    aliases: tuple[str, ...] = ()

    def names(self) -> tuple[str, ...]:
        """Every spelling this subject is known by."""
        return (self.name, *self.aliases)


def screen_name(
    query: str,
    candidates: Iterable[Candidate],
    *,
    threshold: float = 0.88,
    limit: int = 20,
) -> tuple[NameMatch, ...]:
    """Return the candidates whose name resembles *query*, best first.

    Args:
        query: the name being screened.
        candidates: the subjects to screen against, each with its aliases.
        threshold: the score below which a match is not reported. The default is deliberately
            high: at 0.88 a one-character typo in a ten-character name still matches, and two
            unrelated ship names do not.
        limit: the most matches to return.

    Returns:
        Matches sorted by score, then by subject key so the order never depends on input order.
    """
    best: dict[str, NameMatch] = {}
    for candidate in candidates:
        for name in candidate.names():
            match = score_names(query, name)
            if match.score < threshold:
                continue
            scored = NameMatch(
                query=match.query,
                candidate=match.candidate,
                score=match.score,
                kind=match.kind,
                normalised_query=match.normalised_query,
                normalised_candidate=match.normalised_candidate,
                subject_key=candidate.subject_key,
            )
            existing = best.get(candidate.subject_key)
            if existing is None or scored.score > existing.score:
                best[candidate.subject_key] = scored
    ordered = sorted(best.values(), key=lambda item: (-item.score, item.subject_key or ""))
    return tuple(ordered[:limit])


def candidates_from_rows(rows: Sequence[Mapping[str, Any]]) -> tuple[Candidate, ...]:
    """Build screening candidates from sanctions assertion rows."""
    out: list[Candidate] = []
    for row in rows:
        name = str(row.get("subject_name") or "").strip()
        key = str(row.get("subject_key") or "").strip()
        if not name or not key:
            continue
        raw_aliases = row.get("subject_aliases") or ()
        aliases = tuple(str(item) for item in raw_aliases if str(item).strip())
        out.append(Candidate(name=name, subject_key=key, aliases=aliases))
    return tuple(out)
