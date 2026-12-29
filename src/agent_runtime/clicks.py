"""Click tracking: the links in an outgoing email go through our own redirect (/r/<token>), and a click is an event
Brain_Hands can read (kind "click").

Off until DAXAGENT_PUBLIC_URL is set: a link on localhost cannot be opened by whoever gets the email. There is no
open-tracking pixel: it is unreliable (mail apps preload images) and it hurts delivery.
"""

import html
import os
import re
import secrets

from src.database import save_link

BARE = re.compile(r"https?://[^\s<>\"')\]]+")
HTML_BARE = re.compile(r"(?<![\"'=(])" + BARE.pattern)  # in HTML a URL straight after a quote, "=" or "(" is an attribute or a style, not a link
ANCHOR = re.compile(r"(<a\b.*?</a>)", re.I | re.S)  # a link's own words are left as they are, only where it goes changes
HREF = re.compile(r'(?<=href=")https?://[^"]+', re.I)
TRAILING = ".,;:!?"  # punctuation after a link in prose is not part of it


def base() -> str:
    return os.getenv("DAXAGENT_PUBLIC_URL", "").rstrip("/")


async def rewrite(body: str, is_html: bool, recipient: str, plan_id: str, step: int | None, subject: str) -> str:
    """The body with every link sent through its own redirect for this recipient; unchanged while no public URL is set."""
    if not base():
        return body
    pieces = ANCHOR.split(body) if is_html else [body]  # in HTML every second piece is an <a>...</a>
    patterns = [(HREF if i % 2 else HTML_BARE) if is_html else BARE for i in range(len(pieces))]

    def link(match: re.Match) -> str:
        return match.group(0) if match.re is HREF else match.group(0).rstrip(TRAILING)

    tracked = {}
    for piece, pattern in zip(pieces, patterns):
        for url in {link(m) for m in pattern.finditer(piece)} - tracked.keys():
            token = secrets.token_urlsafe(8)
            await save_link({"token": token, "url": html.unescape(url) if is_html else url, "recipient": recipient.lower(), "plan_id": plan_id,
                             "step": step, "subject": subject})
            tracked[url] = f"{base()}/r/{token}"
    return "".join(pattern.sub(lambda m: tracked[link(m)] + m.group(0)[len(link(m)):], piece) for piece, pattern in zip(pieces, patterns))
