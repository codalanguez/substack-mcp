"""Substack MCP server.

Talks to Substack's private (undocumented) API using a browser session cookie
(`substack.sid`), the only auth Substack exposes for automation. Tools cover
four areas:

  * Notes    - publish, reply, attach image/link, list your own
  * Posts    - draft, update, publish, schedule, list, read
  * Stats    - dashboard KPIs, per-post stats, growth, top posts, earnings
  * Public   - RSS-backed reads that need no auth at all

Auth + config come from environment variables (never hard-code the cookie):

  SUBSTACK_SID         value of the `substack.sid` cookie (raw value, or the
                       full "substack.sid=..." string). Required for anything
                       that isn't a public/RSS read.
  SUBSTACK_SUBDOMAIN   your publication subdomain, e.g. "codalanguez"
                       (default: codalanguez).

This is an UNOFFICIAL integration. Endpoints can change without notice, the
cookie is a bearer secret that stays valid for months, and Substack asks for
~1 request/second — the client throttles to respect that.
"""

from __future__ import annotations

import asyncio
import base64
import os
import time
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

import httpx
from fastmcp import FastMCP

# Route Python's SSL through the OS (Windows) certificate store. Without this,
# OpenSSL on this machine can't build Substack's trust chain and every HTTPS
# call fails with CERTIFICATE_VERIFY_FAILED.
try:
    import truststore

    truststore.inject_into_ssl()
except ImportError:  # pragma: no cover - truststore is a listed dependency
    pass

from prosemirror import md_to_note_body, md_to_prosemirror

# Load SUBSTACK_SID / SUBSTACK_SUBDOMAIN from a local .env (gitignored) so the
# cookie never has to live in the MCP client config. Real env vars still win.
try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).with_name(".env"))
except ImportError:  # pragma: no cover - python-dotenv is a listed dependency
    pass

mcp = FastMCP(
    "Substack",
    instructions=(
        "Publish Substack Notes and posts, manage drafts, and pull analytics "
        "for the configured publication. Publishing tools are public and "
        "irreversible — confirm the exact text with the user before calling "
        "publish_note, publish_post or schedule_post."
    ),
)

GLOBAL_BASE = "https://substack.com/api/v1"
SUBDOMAIN = os.environ.get("SUBSTACK_SUBDOMAIN", "codalanguez").strip()

# Publication-scoped API host. For a plain publication this is
# "<subdomain>.substack.com". For a CUSTOM DOMAIN (like Coda's) the subdomain
# 301-redirects to the custom domain and the private writer API lives there —
# set SUBSTACK_PUB_HOST to that domain. Its session cookie is a *separate*
# cookie from the global substack.com one, so it gets its own env var.
PUB_HOST = os.environ.get("SUBSTACK_PUB_HOST", f"{SUBDOMAIN}.substack.com").strip().lower()

_MIN_INTERVAL = 1.0  # seconds between requests (Substack rate-limit courtesy)


# --------------------------------------------------------------------------- #
# Auth + HTTP plumbing
# --------------------------------------------------------------------------- #
class AuthError(RuntimeError):
    """Raised when the cookie needed for a given host is missing."""


def _pub_base() -> str:
    return f"https://{PUB_HOST}/api/v1"


def _sid_for_host(host: str) -> tuple[str, str]:
    """Pick the right cookie for a host. Returns (env_var_name, raw_value).

    Global substack.com endpoints (Notes, profile) use SUBSTACK_SID. The
    publication host uses SUBSTACK_PUB_SID when set (needed for custom domains),
    otherwise falls back to SUBSTACK_SID (correct for plain *.substack.com pubs).
    """
    host = host.lower()
    if host == PUB_HOST and PUB_HOST != f"{SUBDOMAIN}.substack.com":
        pub = os.environ.get("SUBSTACK_PUB_SID", "").strip()
        if pub:
            return "SUBSTACK_PUB_SID", pub
        return "SUBSTACK_SID", os.environ.get("SUBSTACK_SID", "").strip()
    return "SUBSTACK_SID", os.environ.get("SUBSTACK_SID", "").strip()


def _cookie_name_for_host(host: str) -> str:
    """The session cookie NAME a host expects.

    substack.com uses `substack.sid`. A custom domain (Substack's older stack)
    uses `connect.sid` — override with SUBSTACK_PUB_COOKIE_NAME if needed.
    """
    if host == PUB_HOST and PUB_HOST != f"{SUBDOMAIN}.substack.com":
        return os.environ.get("SUBSTACK_PUB_COOKIE_NAME", "connect.sid").strip()
    return "substack.sid"


def _cookie_header(host: str) -> str:
    name, sid = _sid_for_host(host)
    if not sid:
        where = "the custom domain" if name == "SUBSTACK_PUB_SID" else "substack.com"
        cname = _cookie_name_for_host(host)
        raise AuthError(
            f"{name} is not set. Extract the `{cname}` cookie from a logged-in "
            f"browser (DevTools -> Application -> Cookies -> {where}) and set it "
            f"as the {name} env var."
        )
    # Accept a verbatim "name=value" (either known session cookie), else prefix
    # the host's expected cookie name onto a bare value.
    if sid.startswith("connect.sid=") or sid.startswith("substack.sid="):
        return sid
    return f"{_cookie_name_for_host(host)}={sid}"


def _headers(host: str) -> dict[str, str]:
    return {
        "Cookie": _cookie_header(host),
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "substack-mcp/1.0",
    }


def _assert_allowed(host: str) -> None:
    """Refuse to send a cookie anywhere except substack.com or the pub host."""
    host = host.lower()
    if host == "substack.com" or host.endswith(".substack.com") or host == PUB_HOST:
        return
    raise AuthError(f"refused to send cookie to disallowed host: {host!r}")


_throttle_lock = asyncio.Lock()
_last_call = 0.0


async def _throttle() -> None:
    global _last_call
    async with _throttle_lock:
        wait = _MIN_INTERVAL - (time.monotonic() - _last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_call = time.monotonic()


async def _request(method: str, url: str, *, json=None, data=None, params=None):
    """Authenticated request with throttling and friendly error surfacing."""
    host = (urlparse(url).hostname or "").lower()
    try:
        _assert_allowed(host)
        headers = _headers(host)
    except AuthError as exc:
        return {"error": str(exc)}

    if data is not None:  # form-encoded upload; drop the JSON content-type
        headers = {**headers, "Content-Type": "application/x-www-form-urlencoded"}

    await _throttle()
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=30) as client:
            r = await client.request(method, url, headers=headers, json=json, data=data, params=params)
    except httpx.HTTPError as exc:
        return {"error": f"network error: {exc}"}

    if r.status_code in (401, 403):
        which = "SUBSTACK_PUB_SID" if host == PUB_HOST and PUB_HOST != f"{SUBDOMAIN}.substack.com" else "SUBSTACK_SID"
        return {"error": f"Auth failed on {host} (HTTP {r.status_code}) — the cookie in "
                         f"{which} is missing, wrong for this host, or expired. Re-extract "
                         f"`substack.sid` from that domain and update {which}."}
    if r.status_code >= 400:
        try:
            body = r.json()
        except ValueError:
            body = r.text[:500]
        return {"error": f"HTTP {r.status_code}", "response": body}
    if not r.content:
        return {}
    try:
        return r.json()
    except ValueError:
        return {"raw": r.text[:2000]}


async def _get(url, params=None):
    return await _request("GET", url, params=params)


async def _post(url, json=None):
    return await _request("POST", url, json=json)


async def _put(url, json=None):
    return await _request("PUT", url, json=json)


def _is_err(x) -> bool:
    return isinstance(x, dict) and "error" in x


async def _user_id():
    profile = await _get(f"{GLOBAL_BASE}/user/profile/self")
    if _is_err(profile):
        return profile
    return profile.get("id")


# --------------------------------------------------------------------------- #
# Connection check
# --------------------------------------------------------------------------- #
@mcp.tool
async def test_connection() -> dict:
    """Verify the session cookie works. Returns your Substack user id and name,
    or an auth error if SUBSTACK_SID is missing/expired. Read-only."""
    profile = await _get(f"{GLOBAL_BASE}/user/profile/self")
    if _is_err(profile):
        return profile
    return {
        "ok": True,
        "user_id": profile.get("id"),
        "name": profile.get("name"),
        "handle": profile.get("handle"),
        "publication": SUBDOMAIN,
    }


# --------------------------------------------------------------------------- #
# NOTES
# --------------------------------------------------------------------------- #
@mcp.tool
async def publish_note(text: str, attachment_ids: list[str] | None = None) -> dict:
    """Publish a Note (Substack's short-form posts) immediately. PUBLIC and
    irreversible — confirm the wording with the user first.

    Args:
        text: Note body. Markdown supported (bold, italic, links, lists).
              Pass a single space for an image-only note.
        attachment_ids: Optional UUIDs from create_note_attachment (images/links).
    """
    payload = {
        "bodyJson": md_to_note_body(text or " "),
        "tabId": "for-you",
        "surface": "feed",
        "replyMinimumRole": "everyone",
        "attachmentIds": attachment_ids or [],
    }
    result = await _post(f"{GLOBAL_BASE}/comment/feed/", payload)
    if _is_err(result):
        return result
    note_id = result.get("id", "")
    return {
        "status": "published",
        "note_id": note_id,
        "date": result.get("date"),
        "url": f"https://substack.com/notes/post/p-{note_id}",
    }


@mcp.tool
async def reply_to_note(note_id: int, text: str) -> dict:
    """Reply to an existing Note by id. PUBLIC. Markdown supported."""
    payload = {"bodyJson": md_to_note_body(text or " "), "parentCommentId": note_id}
    result = await _post(f"{GLOBAL_BASE}/comment/feed/", payload)
    if _is_err(result):
        return result
    return {"status": "replied", "reply_id": result.get("id"), "parent_note_id": note_id}


@mcp.tool
async def create_note_attachment(
    image_path: str | None = None,
    image_url: str | None = None,
    link_url: str | None = None,
) -> dict:
    """Create an attachment for a Note and return its UUID (pass to publish_note
    via attachment_ids). Provide exactly one of image_path, image_url, link_url.

    Args:
        image_path: Local image file — uploaded to Substack's CDN first.
        image_url:  Already-hosted image URL (skips upload).
        link_url:   URL to attach as a link card.
    """
    if link_url:
        result = await _post(f"{GLOBAL_BASE}/comment/attachment", {"type": "link", "url": link_url})
        if _is_err(result):
            return result
        return {"attachment_id": result.get("id"), "type": "link", "url": link_url}

    cdn_url = image_url
    if image_path:
        cdn_url = await _upload_to_cdn(image_path)
        if isinstance(cdn_url, dict):  # error dict
            return cdn_url
    if not cdn_url:
        return {"error": "Provide image_path, image_url or link_url."}

    # Note-scoped image attachment. Endpoint needs the trailing slash and the
    # field is "url" (not "imageUrl").
    result = await _post(f"{GLOBAL_BASE}/comment/attachment/", {"type": "image", "url": cdn_url})
    if _is_err(result):
        return result
    return {"attachment_id": result.get("id"), "type": "image", "image_url": cdn_url}


@mcp.tool
async def list_my_notes(limit: int = 20) -> list[dict]:
    """List your own recent Notes with engagement counts. Read-only."""
    uid = await _user_id()
    if _is_err(uid):
        return [uid]
    result = await _get(
        f"{GLOBAL_BASE}/reader/feed/profile/{uid}",
        params={"types": "note", "limit": str(limit)},
    )
    if _is_err(result):
        return [result]
    notes = []
    for item in (result.get("items", []) or [])[:limit]:
        c = item.get("comment", item)
        notes.append({
            "id": c.get("id"),
            "date": c.get("date"),
            "preview": (c.get("body", "") or "")[:200],
            "reactions": c.get("reaction_count", 0),
            "replies": c.get("children_count", 0),
        })
    return notes


# --------------------------------------------------------------------------- #
# POSTS
# --------------------------------------------------------------------------- #
@mcp.tool
async def create_draft(
    title: str,
    body: str,
    subtitle: str | None = None,
    audience: str = "everyone",
    section_id: int | None = None,
) -> dict:
    """Create an unpublished post draft. Body is markdown. Not public.

    Args:
        title: Post title.
        body: Markdown body.
        subtitle: Optional deck/subtitle.
        audience: "everyone", "only_free", "only_paid" or "founding".
        section_id: Section to file under (see list_sections). Required if your
                    publication uses sections.
    """
    uid = await _user_id()
    if _is_err(uid):
        return uid
    payload = {
        "draft_title": title,
        "draft_subtitle": subtitle or None,
        "draft_body": _dumps(md_to_prosemirror(body)),
        "draft_bylines": [{"id": uid, "is_guest": False}],
        "audience": audience,
        "should_send_email": False,
        "section_chosen": False,
    }
    result = await _post(f"{_pub_base()}/drafts", payload)
    if _is_err(result):
        return result
    draft_id = result.get("id")
    if section_id is not None and draft_id is not None:
        patch = await _put(f"{_pub_base()}/drafts/{draft_id}",
                           {"draft_section_id": section_id, "section_chosen": True})
        if _is_err(patch):
            return patch
    return {
        "status": "draft_created",
        "draft_id": draft_id,
        "title": title,
        "edit_url": f"https://{SUBDOMAIN}.substack.com/publish/post/{draft_id}",
    }


@mcp.tool
async def update_draft(
    draft_id: int,
    title: str | None = None,
    body: str | None = None,
    subtitle: str | None = None,
    audience: str | None = None,
    section_id: int | None = None,
) -> dict:
    """Edit an existing draft. Only the fields you pass are changed. Not public."""
    payload: dict = {}
    if title is not None:
        payload["draft_title"] = title
    if subtitle is not None:
        payload["draft_subtitle"] = subtitle
    if body is not None:
        payload["draft_body"] = _dumps(md_to_prosemirror(body))
    if audience is not None:
        payload["audience"] = audience
    if section_id is not None:
        payload["draft_section_id"] = section_id
        payload["section_chosen"] = True
    if not payload:
        return {"error": "Nothing to update — pass at least one field."}
    result = await _put(f"{_pub_base()}/drafts/{draft_id}", payload)
    if _is_err(result):
        return result
    return {"status": "updated", "draft_id": draft_id}


@mcp.tool
async def publish_post(
    draft_id: int,
    send_email: bool = True,
    audience: str = "everyone",
    section_id: int | None = None,
) -> dict:
    """Publish a draft live to subscribers. PUBLIC and irreversible — and with
    send_email=True it emails the whole list. Confirm with the user first.

    Args:
        draft_id: Draft to publish.
        send_email: Email subscribers on publish (default True).
        audience: "everyone", "only_free", "only_paid" or "founding".
        section_id: Section id, required if your publication uses sections.
    """
    if section_id is not None:
        patch = await _put(f"{_pub_base()}/drafts/{draft_id}",
                           {"draft_section_id": section_id, "section_chosen": True})
        if _is_err(patch):
            return patch
    result = await _post(
        f"{_pub_base()}/drafts/{draft_id}/publish",
        {"send": send_email, "share_automatically": False, "audience": audience},
    )
    if _is_err(result):
        return result
    slug = result.get("slug", "")
    return {"status": "published", "post_id": result.get("id"), "slug": slug,
            "url": f"https://{SUBDOMAIN}.substack.com/p/{slug}"}


@mcp.tool
async def schedule_post(draft_id: int, publish_at: str, section_id: int | None = None) -> dict:
    """Schedule a draft for future publication. PUBLIC (it will go out).

    Args:
        draft_id: Draft to schedule.
        publish_at: ISO-8601 UTC, e.g. "2026-08-01T14:00:00.000Z".
        section_id: Section id, required if your publication uses sections.
    """
    if section_id is not None:
        patch = await _put(f"{_pub_base()}/drafts/{draft_id}",
                           {"draft_section_id": section_id, "section_chosen": True})
        if _is_err(patch):
            return patch
    result = await _post(f"{_pub_base()}/drafts/{draft_id}/schedule", {"post_date": publish_at})
    if _is_err(result):
        return result
    return {"status": "scheduled", "draft_id": draft_id, "publish_at": publish_at}


@mcp.tool
async def list_drafts(limit: int = 25) -> list[dict]:
    """List unpublished drafts. Read-only."""
    result = await _get(f"{_pub_base()}/drafts", params={"offset": "0", "limit": str(limit)})
    if _is_err(result):
        return [result]
    drafts = result if isinstance(result, list) else result.get("drafts", result.get("items", []))
    return [{
        "id": d.get("id"),
        "title": d.get("draft_title", d.get("title", "Untitled")),
        "subtitle": d.get("draft_subtitle"),
        "created": d.get("draft_created_at", d.get("created_at")),
        "word_count": d.get("word_count", 0),
    } for d in drafts[:limit]]


@mcp.tool
async def list_published(limit: int = 25) -> list[dict]:
    """List published posts with basic engagement counts. Read-only."""
    result = await _get(
        f"{_pub_base()}/post_management/published",
        params={"offset": "0", "limit": str(limit), "order_by": "post_date", "order_direction": "desc"},
    )
    if _is_err(result):
        return [result]
    posts = result if isinstance(result, list) else result.get("posts", result.get("items", []))
    return [{
        "id": p.get("id"),
        "title": p.get("title", "Untitled"),
        "slug": p.get("slug"),
        "date": p.get("post_date"),
        "audience": p.get("audience"),
        "reactions": p.get("reaction_count", 0),
        "comments": p.get("comment_count", 0),
        "url": f"https://{SUBDOMAIN}.substack.com/p/{p.get('slug', '')}",
    } for p in posts[:limit]]


@mcp.tool
async def get_post(identifier: str) -> dict:
    """Get a post by slug (e.g. "my-post") or numeric id. Read-only."""
    if identifier.isdigit():
        result = await _get(f"{GLOBAL_BASE}/posts/by-id/{identifier}")
        result = result.get("post", result) if isinstance(result, dict) else result
    else:
        result = await _get(f"{_pub_base()}/posts/{identifier}")
    if _is_err(result):
        return result
    return {
        "id": result.get("id"),
        "title": result.get("title"),
        "subtitle": result.get("subtitle"),
        "slug": result.get("slug"),
        "date": result.get("post_date"),
        "audience": result.get("audience"),
        "reactions": result.get("reaction_count", 0),
        "comments": result.get("comment_count", 0),
        "body_html": (result.get("body_html", "") or "")[:4000],
    }


@mcp.tool
async def list_sections() -> list[dict]:
    """List the publication's sections (needed for section_id on posts). Read-only."""
    result = await _get(f"{_pub_base()}/subscriber_sections")
    if _is_err(result):
        # Fallback: sections are also embedded in the publication object.
        pub = await _get(f"{_pub_base()}/publication")
        if _is_err(pub):
            return [result]
        result = pub.get("sections", []) if isinstance(pub, dict) else []
    sections = result if isinstance(result, list) else result.get("sections", [])
    return [{"id": s.get("id"), "name": s.get("name"), "slug": s.get("slug")} for s in sections]


@mcp.tool
async def upload_image(image_path: str) -> dict:
    """Upload a local image to Substack's CDN and return its URL (for use in
    post markdown). Not public."""
    cdn_url = await _upload_to_cdn(image_path)
    if isinstance(cdn_url, dict):
        return cdn_url
    return {"url": cdn_url}


# --------------------------------------------------------------------------- #
# STATS
# --------------------------------------------------------------------------- #
@mcp.tool
async def get_dashboard(days: int = 30) -> dict:
    """Dashboard KPIs: total/paid subscribers, views, growth over `days`
    (30/60/90). Read-only."""
    result = await _get(f"{_pub_base()}/publish-dashboard/summary-v2", params={"range": str(days)})
    if _is_err(result):
        return result
    end = lambda k: result.get(k, 0) or 0  # noqa: E731
    return {
        "publication": SUBDOMAIN,
        "period_days": days,
        "subscribers_total": result.get("totalSubscribersEnd"),
        "subscribers_growth": end("totalSubscribersEnd") - end("totalSubscribersStart"),
        "paid_subscribers": result.get("paidSubscribersEnd"),
        "arr": result.get("arrEnd"),
        "views_total": result.get("totalViewsEnd"),
        "views_growth": end("totalViewsEnd") - end("totalViewsStart"),
    }


@mcp.tool
async def get_post_stats(post_id: int) -> dict:
    """Detailed stats for one post: views, opens, clicks, shares, conversions.
    Read-only."""
    result = await _get(f"{_pub_base()}/post_management/detail/{post_id}")
    if _is_err(result):
        return result
    return {"post_id": post_id, **result}


@mcp.tool
async def get_subscriber_growth() -> dict:
    """Subscriber count over time (chart data). Read-only."""
    result = await _get(f"{_pub_base()}/publication/stats/subscribers")
    if _is_err(result):
        return result
    return {"publication": SUBDOMAIN, **result}


@mcp.tool
async def get_top_posts(limit: int = 10) -> list[dict]:
    """Posts ranked by engagement (reactions weighted with comments). Read-only."""
    # Substack's post_management/published only sorts by post_date (reaction_count
    # is rejected with HTTP 400), so we fetch a recent window and rank locally.
    result = await _get(
        f"{_pub_base()}/post_management/published",
        params={"offset": "0", "limit": "50", "order_by": "post_date", "order_direction": "desc"},
    )
    if _is_err(result):
        return [result]
    posts = result if isinstance(result, list) else result.get("posts", result.get("items", []))
    ranked = [{
        "id": p.get("id"),
        "title": p.get("title", "Untitled"),
        "reactions": p.get("reaction_count", 0),
        "comments": p.get("comment_count", 0),
        "date": p.get("post_date"),
        "engagement_score": (p.get("reaction_count", 0) or 0) + (p.get("comment_count", 0) or 0) * 5,
    } for p in posts]
    ranked.sort(key=lambda p: p["engagement_score"], reverse=True)
    return ranked[:limit]


@mcp.tool
async def get_earnings() -> dict:
    """Revenue / pledge summary for paid publications. Read-only."""
    result = await _get(f"{_pub_base()}/publication/stats/payment_pledges/summary")
    if _is_err(result):
        return result
    return {"publication": SUBDOMAIN, **result}


# --------------------------------------------------------------------------- #
# PUBLIC (no auth — RSS)
# --------------------------------------------------------------------------- #
@mcp.tool
async def get_public_posts(subdomain: str | None = None, limit: int = 20) -> list[dict]:
    """Read a publication's recently published posts from its public RSS feed.
    No auth needed — works for ANY Substack, not just yours. Read-only.

    Args:
        subdomain: Publication to read (default: the configured one).
        limit: Max items.
    """
    sub = subdomain or SUBDOMAIN
    url = f"https://{sub}.substack.com/feed"
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=20) as client:
            r = await client.get(url, headers={"User-Agent": "substack-mcp/1.0"})
            r.raise_for_status()
            root = ET.fromstring(r.content)
    except (httpx.HTTPError, ET.ParseError) as exc:
        return [{"error": f"could not read RSS for {sub}: {exc}"}]

    items = []
    for item in root.findall(".//item")[:limit]:
        get = lambda tag: (item.findtext(tag) or "").strip()  # noqa: E731
        items.append({
            "title": get("title"),
            "link": get("link"),
            "date": get("pubDate"),
            "description": get("description")[:300],
        })
    return items


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
async def _upload_to_cdn(image_path: str):
    """Upload a local image, returning its CDN URL or an error dict."""
    path = Path(image_path).expanduser()
    if not path.exists():
        return {"error": f"file not found: {image_path}"}
    mime = {".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png",
            ".gif": "gif", ".webp": "webp"}.get(path.suffix.lower(), "png")
    data_uri = f"data:image/{mime};base64," + base64.b64encode(path.read_bytes()).decode()
    result = await _post(f"{_pub_base()}/image", {"image": data_uri})
    if _is_err(result):
        return result
    url = result.get("url")
    return url or {"error": "CDN upload returned no URL", "detail": result}


def _dumps(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False)


if __name__ == "__main__":
    mcp.run(show_banner=False)
