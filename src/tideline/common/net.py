"""How TIDELINE identifies itself to the free services it reads.

Every public feed and every government publisher this system depends on is somebody else's
infrastructure, offered for nothing. The least a client owes them is to say what it is, so an
operator looking at a log can tell an automated reader from a browser and can throttle or contact
it rather than guess. Digitraffic asks for it outright; Wikidata's policy requires it; the
sanctions publishers do not ask, and get it anyway.

The string names the software and its purpose and **carries no personal detail**: no email, no
account, no machine name. One constant, in one place, because three modules each inventing their
own was three chances for one of them to leak something (D-115).
"""

from __future__ import annotations

from typing import Final

#: What TIDELINE calls itself in an HTTP request. No contact detail: see the module docstring.
USER_AGENT: Final[str] = "TIDELINE/0.1 (maritime sanctions risk research; automated client)"


def request_headers(**extra: str) -> dict[str, str]:
    """Return the headers every outbound request carries, plus any the caller adds."""
    headers = {"User-Agent": USER_AGENT}
    headers.update(extra)
    return headers
