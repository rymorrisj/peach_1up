"""External link handling for the Fetch Metadata flow.

A link is stored on GameItemBundle.external_links as exactly
{"type", "url", "source"}. source is set here by who wrote the entry,
"provider" or "user", because replace_provider_links drops provider entries
on the next fetch and keeps the rest. The server never fetches or follows
these URLs, and nothing but a plain http(s) URL is ever kept.
"""

from __future__ import annotations

from typing import Iterable, Optional
from urllib.parse import urlsplit

PROVIDER_SOURCE = "provider"
USER_SOURCE = "user"
PROVIDER_LINK_CAP = 20
_MAX_URL_LENGTH = 2048
LINK_TYPES = frozenset({"official", "store", "wiki", "social", "trailer", "other"})

# IGDB Website.category enum value to its site name. The name (or the
# Website.type name when IGDB returns one) is what _SITE_LINK_TYPES keys on.
_IGDB_CATEGORY_SITES = {
    1: "official",
    2: "wikia",
    3: "wikipedia",
    4: "facebook",
    5: "twitter",
    6: "twitch",
    8: "instagram",
    9: "youtube",
    10: "iphone",
    11: "ipad",
    12: "android",
    13: "steam",
    14: "reddit",
    15: "itch",
    16: "epicgames",
    17: "gog",
    18: "discord",
    19: "bluesky",
}
_SITE_LINK_TYPES = {
    "official": "official",
    "wikia": "wiki",
    "wikipedia": "wiki",
    "facebook": "social",
    "twitter": "social",
    "twitch": "social",
    "instagram": "social",
    "youtube": "social",
    "reddit": "social",
    "discord": "social",
    "bluesky": "social",
    "iphone": "store",
    "ipad": "store",
    "android": "store",
    "steam": "store",
    "itch": "store",
    "epicgames": "store",
    "gog": "store",
}


def igdb_link_type(category: object, type_name: object) -> str:
    """Link type for one IGDB website: its type name when present, else its
    category enum value, else "other"."""
    site = type_name.strip().lower() if isinstance(type_name, str) else None
    if not site and isinstance(category, int):
        site = _IGDB_CATEGORY_SITES.get(category)
    return _SITE_LINK_TYPES.get(site or "", "other")


def _is_web_url(url: object) -> bool:
    if not isinstance(url, str) or not url or len(url) > _MAX_URL_LENGTH:
        return False
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    try:
        parts = urlsplit(url)
        parts.port
    except ValueError:
        return False
    return (
        parts.scheme in ("http", "https") and bool(parts.hostname) and parts.username is None and parts.password is None
    )


def _entry(link: dict, source: str) -> dict:
    link_type = link.get("type")
    known = isinstance(link_type, str) and link_type in LINK_TYPES
    return {"type": link_type if known else "other", "url": link["url"], "source": source}


def web_links(raw: Optional[list], *, strict: bool = False, stored: Optional[list] = None) -> Optional[list]:
    """*raw* limited to dict entries with a plain http(s) url, each rebuilt
    by _entry. Without *strict*, for reading what is already stored, bad
    entries are dropped. With it, for a user's write, a bad entry or more
    than PROVIDER_LINK_CAP entries raises ValueError (the message never
    carries a value), and an entry keeps the provider source only when it
    repeats one already in *stored*."""
    if raw is None:
        return None
    if strict and len(raw) > PROVIDER_LINK_CAP:
        raise ValueError(f"external_links holds at most {PROVIDER_LINK_CAP} links.")
    kept = [e for e in raw if isinstance(e, dict) and _is_web_url(e.get("url"))]
    if strict and len(kept) != len(raw):
        raise ValueError("Every external link needs a plain http or https url.")
    out = [_entry(e, PROVIDER_SOURCE if e.get("source") == PROVIDER_SOURCE else USER_SOURCE) for e in kept]
    if strict:
        trusted = web_links(stored) or []
        out = [e if e in trusted else {**e, "source": USER_SOURCE} for e in out]
    return out


def clean_provider_links(raw: Optional[Iterable[object]]) -> list[dict]:
    """*raw* reduced to unique, http(s)-only entries tagged as provider links,
    at most PROVIDER_LINK_CAP. Anything else is dropped."""
    seen: set[str] = set()
    out: list[dict] = []
    for entry in raw or []:
        if not isinstance(entry, dict):
            continue
        url = entry.get("url")
        if not _is_web_url(url) or url in seen:
            continue
        seen.add(url)
        out.append(_entry(entry, PROVIDER_SOURCE))
        if len(out) == PROVIDER_LINK_CAP:
            break
    return out


def trailer_links(video_urls: Iterable[str]) -> list[dict]:
    return [{"type": "trailer", "url": url} for url in video_urls]


def replace_provider_links(existing: Optional[list[dict]], fetched: list[dict]) -> Optional[list[dict]]:
    """*existing* with every provider-sourced entry replaced by *fetched*.
    Entries not marked source "provider" (added by hand, or stored before the
    marker existed) are kept, except one repeating a fetched URL."""
    fetched_urls = {link["url"] for link in fetched}
    kept = [
        link
        for link in existing or []
        if not (isinstance(link, dict) and link.get("source") == PROVIDER_SOURCE)
        and not (isinstance(link, dict) and link.get("url") in fetched_urls)
    ]
    return (kept + fetched) or None
