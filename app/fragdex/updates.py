"""Checks GitHub for a newer Fragdex release, every CHECK_HOURS.

Only the latest published release counts: drafts and pre-releases don't. A check that fails keeps what the last good
one found, and says why on the notifications bell. Nothing about this server or its players is sent: the request is a
plain GET with a User-Agent naming the Fragdex version.
"""
import datetime as dt
import logging
import re

import httpx

from . import __version__, db

log = logging.getLogger("fragdex.updates")

REPO = "D00MSDAYDEVICE/fragdex"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
CHECK_HOURS = 4
VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

# what the last check found, kept in memory for every page and in the settings table across restarts
state = {"latest": "", "url": "", "checked_at": "", "error": ""}
KEYS = {"latest": "update_latest", "url": "update_url", "checked_at": "update_checked_at", "error": "update_error"}


def parse_version(value):
    """'v1.5.0' or '1.5.0' -> (1, 5, 0); None when it isn't a version."""
    m = VERSION_RE.match(str(value or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def is_newer(latest, current=__version__):
    a, b = parse_version(latest), parse_version(current)
    return bool(a and b and a > b)


def load(conn):
    """Read what the last check found, after a restart."""
    for k, key in KEYS.items():
        state[k] = db.get_setting(conn, key)


def _save(conn, **values):
    state.update(values)
    for k, v in values.items():
        db.set_setting(conn, KEYS[k], v)


def _client():
    return httpx.Client(timeout=20, follow_redirects=True,
                        headers={"User-Agent": f"Fragdex/{__version__}", "Accept": "application/vnd.github+json"})


def check(conn, client=None):
    """Ask GitHub for the latest release. Returns the error, or '' when the check worked."""
    own = client is None
    client = client or _client()
    try:
        r = client.get(LATEST_URL)
    except httpx.TimeoutException:
        error = "Couldn't reach GitHub: it timed out."
    except httpx.HTTPError as e:
        error = f"Couldn't reach GitHub: {type(e).__name__}."
    else:
        error = ""
        if r.status_code == 404:        # no release published yet
            _save(conn, latest="", url="", checked_at=db.now(), error="")
            return ""
        if r.status_code != 200:
            error = f"GitHub answered HTTP {r.status_code}."
        else:
            try:
                data = r.json()
                tag = str(data.get("tag_name") or "")
            except (ValueError, AttributeError):
                data, tag = {}, ""
            if not parse_version(tag):
                error = "GitHub's answer didn't name a release version."
            else:
                url = str(data.get("html_url") or "")
                if not url.startswith(f"https://github.com/{REPO}/"):
                    url = RELEASES_PAGE
                _save(conn, latest=tag.lstrip("v"), url=url, checked_at=db.now(), error="")
    finally:
        if own:
            client.close()
    if error:
        log.info("update check: %s", error)
        _save(conn, checked_at=db.now(), error=error)     # what the last good check found is kept
    return error


def due(now=None):
    """Seconds until the next check is due; 0 when it is."""
    if not state["checked_at"]:
        return 0
    try:
        last = dt.datetime.strptime(state["checked_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return 0
    now = now or dt.datetime.now(dt.timezone.utc)
    return max(0, int((last + dt.timedelta(hours=CHECK_HOURS) - now).total_seconds()))


def status(enabled=True):
    """For the notifications bell on every page."""
    return {"enabled": enabled, "available": enabled and is_newer(state["latest"]), "current": __version__,
            "latest": state["latest"], "url": state["url"] or RELEASES_PAGE, "checked_at": state["checked_at"],
            "error": state["error"] if enabled else ""}
