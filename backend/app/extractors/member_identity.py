from __future__ import annotations

import hashlib
import re
from urllib.parse import urlsplit


def member_id(kind: str, url: str, explicit_id: object = None) -> str | None:
    """Opaque, work-local identity. Never use a proxy token or a signed query."""
    value = str(explicit_id or '').strip()
    if not value or '://' in value:
        try:
            path = urlsplit(value or url).path
        except ValueError:
            return None
        if kind == 'image':
            # Image CDN hosts, resize prefixes and transformation suffixes rotate.
            value = re.split(r'[!~]', path.rsplit('/', 1)[-1])[0]
        else:
            match = re.search(r'/(?:ext_tw_video|amplify_video|tweet_video)/([^/]+)', path)
            value = match[1] if match else path.strip('/')
        if not value or value.lower() in {'download', 'stream', 'image', 'video', 'api/v1/stream'}:
            return None
    return f"{kind}:" + hashlib.sha256(value.encode()).hexdigest()[:32]
