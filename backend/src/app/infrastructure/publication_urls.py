"""Allowlisted public publication links, never provider media or token URLs."""

import re
from urllib.parse import urlsplit


def safe_reel_permalink(value: str | None) -> str | None:
    if not value:
        return None
    try:
        url = urlsplit(value)
        if (
            url.scheme == "https"
            and url.netloc in {"www.instagram.com", "instagram.com"}
            and not url.query
            and not url.fragment
            and re.fullmatch(r"/reel/[A-Za-z0-9_-]+/?", url.path)
        ):
            return value
    except ValueError:
        pass
    return None
