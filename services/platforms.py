import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit


@dataclass(frozen=True)
class Source:
    url: str
    platform: str


SITES = {
    "youtube": (("youtube.com", "youtu.be"), r"/(?:watch|shorts/[^/]+|live/[^/]+|embed/[^/]+|[^/]+)"),
    "instagram": (("instagram.com",), r"/(?:(?:p|reels?|tv)/[^/]+|stories/[^/]+/\d+)"),
    "twitter": (("twitter.com", "x.com"), r"/(?:[\w]+/status|i/web/status)/\d+(?:/(?:photo|video)/\d+)?"),
    "pinterest": (("pinterest.com", "pin.it"), r"/(?:pin/[^/]+|[^/]+)"),
}


def detect(text: str) -> Source | None:
    try:
        parts = urlsplit(text.strip())
        if (
            parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.port is not None or any(c.isspace() for c in text.strip())
        ):
            return None
    except ValueError:
        return None
    host = parts.hostname
    path = parts.path.rstrip("/")
    if host in {"tiktok.com", "www.tiktok.com", "m.tiktok.com"} and re.fullmatch(
        r"/(?:@[\w.-]+/video/[0-9]+|t/[A-Za-z0-9_]+)", path,
    ):
        return Source(urlunsplit(("https", "www.tiktok.com", path, parts.query, "")), "tiktok")
    if host in {"vm.tiktok.com", "vt.tiktok.com"} and re.fullmatch(r"/[A-Za-z0-9_]+", path):
        return Source(urlunsplit(("https", host, path, parts.query, "")), "tiktok")
    for platform, (domains, pattern) in SITES.items():
        domain = next((
            candidate for candidate in domains
            if host in (candidate, f"www.{candidate}", f"m.{candidate}", f"mobile.{candidate}")
        ), None)
        if domain is None:
            continue
        if not re.fullmatch(pattern, path):
            return None
        if domain == "pinterest.com" and not path.startswith("/pin/"):
            return None
        if domain == "pin.it" and path.count("/") != 1:
            return None
        if domain == "youtube.com" and (
            path != "/watch" and not path.startswith(("/shorts/", "/live/", "/embed/"))
        ):
            return None
        return Source(urlunsplit(("https", host, path, parts.query, "")), platform)
    return None
