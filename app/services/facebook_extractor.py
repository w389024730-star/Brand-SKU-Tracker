from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup


FACEBOOK_HOST_PATTERN = re.compile(r"(^|\.)facebook\.com$", re.IGNORECASE)
FACEBOOK_SHORT_HOSTS = {"fb.watch"}
POST_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{6,40}$")
COUNT_UNIT_PATTERN = (
    r"(?:k|m|b|t|thousand|million|billion|trillion|\u4e07|\u842c|\u4ebf|\u5104|\u0e25\u0e49\u0e32\u0e19)"
)


class FacebookErrorCode:
    INVALID_URL = "INVALID_URL"
    NOT_POST_URL = "NOT_POST_URL"
    NOT_FOUND = "NOT_FOUND"
    PARSE_FAILED = "PARSE_FAILED"
    RATE_LIMITED = "RATE_LIMITED"
    INTERNAL = "INTERNAL"


@dataclass
class FacebookExtractError(RuntimeError):
    code: str
    message: str
    status_code: int = 400
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return self.message


def extract_post_id_hint(url: str) -> str | None:
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return None

    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]
    query = parse_qs(parsed.query)

    for key in ("story_fbid", "fbid", "v"):
        value = (query.get(key) or [None])[0]
        if value and POST_ID_PATTERN.match(value):
            return value

    if host in FACEBOOK_SHORT_HOSTS and parts:
        value = parts[0]
        return value if POST_ID_PATTERN.match(value) else None

    if FACEBOOK_HOST_PATTERN.search(host):
        patterns = [
            r"/posts/([A-Za-z0-9_-]+)",
            r"/videos/([A-Za-z0-9_-]+)",
            r"/reel/([A-Za-z0-9_-]+)",
            r"/permalink/([A-Za-z0-9_-]+)",
            r"/share/r/([A-Za-z0-9_-]+)",
        ]
        for pattern in patterns:
            m = re.search(pattern, parsed.path, flags=re.IGNORECASE)
            if m and POST_ID_PATTERN.match(m.group(1)):
                return m.group(1)
        for part in reversed(parts):
            if POST_ID_PATTERN.match(part):
                return part

    return None


def _extract_author_hint(url: str) -> str | None:
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if not FACEBOOK_HOST_PATTERN.search(host):
        return None

    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None

    first = parts[0].lstrip("@")
    reserved = {
        "reel",
        "watch",
        "video.php",
        "share",
        "groups",
        "events",
        "marketplace",
        "plugins",
        "login",
        "story.php",
        "photo.php",
    }
    if first.lower() in reserved:
        return None
    if re.fullmatch(r"\d+", first):
        return None
    return first or None


def _extract_author_from_mirror_text(text: str) -> tuple[str | None, str | None]:
    if not text:
        return None, None

    name_match = re.search(
        r"\[\*\*([^\]]+)\*\*\]\(https?://www\.facebook\.com/([A-Za-z0-9_.-]+)",
        text,
        flags=re.IGNORECASE,
    )
    if name_match:
        name = name_match.group(1).strip() or None
        handle = name_match.group(2).strip() or None
        return name, handle

    handle_match = re.search(
        r"https?://www\.facebook\.com/([A-Za-z0-9_.-]+)/videos/\d+",
        text,
        flags=re.IGNORECASE,
    )
    if handle_match:
        return None, (handle_match.group(1).strip() or None)

    return None, None


def _validate_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        raise FacebookExtractError(
            FacebookErrorCode.INVALID_URL,
            "Invalid URL. Please input a complete http/https Facebook post link.",
            status_code=400,
        )
    host = (parsed.hostname or "").lower()
    if not (FACEBOOK_HOST_PATTERN.search(host) or host in FACEBOOK_SHORT_HOSTS):
        raise FacebookExtractError(
            FacebookErrorCode.INVALID_URL,
            "Only facebook.com or fb.watch links are supported.",
            status_code=400,
        )
    return cleaned


def _headers() -> dict[str, str]:
    return {"User-Agent": "Mozilla/5.0"}


async def _fetch_html(url: str) -> tuple[str, str]:
    timeout = httpx.Timeout(30.0, connect=10.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        response = await client.get(url, headers=_headers())
    if response.status_code >= 400:
        raise FacebookExtractError(
            FacebookErrorCode.INTERNAL,
            f"Facebook returned HTTP {response.status_code}",
            status_code=502,
            details={"status_code": response.status_code},
        )
    response.encoding = "utf-8"
    return str(response.url), response.text


def _to_int(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    digits = re.sub(r"[^\d]", "", text)
    if not digits:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def _parse_number_token(token: str) -> float | None:
    text = (token or "").strip().replace(" ", "")
    if not text:
        return None
    if "," in text and "." in text:
        text = text.replace(",", "")
    elif "," in text:
        head, tail = text.rsplit(",", 1)
        text = f"{head}.{tail}" if len(tail) <= 2 else text.replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None


def _to_count_int(text: Any) -> int | None:
    if text is None:
        return None
    raw = str(text).strip().replace("\xa0", " ").replace("\u202f", " ")
    if not raw:
        return None

    compact = re.search(rf"(\d+(?:[.,]\d+)?)\s*({COUNT_UNIT_PATTERN})\b", raw, flags=re.IGNORECASE)
    if compact:
        base = _parse_number_token(compact.group(1)) or 0.0
        unit = compact.group(2).lower()
        multiplier = {
            "k": 1_000,
            "m": 1_000_000,
            "b": 1_000_000_000,
            "t": 1_000_000_000_000,
            "thousand": 1_000,
            "million": 1_000_000,
            "billion": 1_000_000_000,
            "trillion": 1_000_000_000_000,
            "\u4e07": 10_000,
            "\u842c": 10_000,
            "\u4ebf": 100_000_000,
            "\u5104": 100_000_000,
            "\u0e25\u0e49\u0e32\u0e19": 1_000_000,
        }.get(unit, 1)
        if base > 0:
            return int(base * multiplier)
    return _to_int(raw)


def _normalize_published_iso(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        return f"{text}T00:00:00+00:00"
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        return None


def _extract_json_ld_items(soup: BeautifulSoup) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for node in soup.find_all("script", attrs={"type": "application/ld+json"}):
        text = node.string or node.text or ""
        if not text.strip():
            continue
        try:
            data = json.loads(text)
        except Exception:
            continue
        if isinstance(data, list):
            items.extend([p for p in data if isinstance(p, dict)])
        elif isinstance(data, dict):
            graph = data.get("@graph")
            if isinstance(graph, list):
                items.extend([p for p in graph if isinstance(p, dict)])
            items.append(data)
    return items


def _pick_post_json_ld(items: list[dict[str, Any]]) -> dict[str, Any]:
    for item in items:
        t = item.get("@type")
        joined = " ".join(str(x) for x in t) if isinstance(t, list) else str(t or "")
        low = joined.lower()
        if any(k in low for k in ("socialmediaposting", "videoobject", "article")):
            return item
    return {}


def _extract_stat_from_html(html: str, keys: tuple[str, ...]) -> int | None:
    for key in keys:
        m = re.search(rf'"{re.escape(key)}"\s*:\s*("?)([\d.,]+)\1', html)
        if not m:
            continue
        value = _to_count_int(m.group(2))
        if value is not None:
            return value
    return None


def _extract_count_from_text(text: str, keywords: tuple[str, ...]) -> int | None:
    if not text:
        return None
    escaped = "|".join(re.escape(k) for k in keywords)
    number = rf"\d+(?:[.,]\d+)?(?:\s*{COUNT_UNIT_PATTERN})?"
    patterns = [
        rf"({number})\s*(?:\u4e2a|\u500b|\u6b21|\u6761|\u689d|\u5247|\u0e04\u0e23\u0e31\u0e49\u0e07)?\s*(?:{escaped})",
        rf"(?:{escaped})\s*[:\uff1a]?\s*({number})",
    ]
    for pattern in patterns:
        m = re.search(pattern, text, flags=re.IGNORECASE)
        if not m:
            continue
        value = _to_count_int(m.group(1))
        if value is not None:
            return value
    return None


def _extract_stats_from_texts(*texts: str) -> dict[str, int | None]:
    view_keys = ("views", "view", "\u64ad\u653e", "\u6b21\u64ad\u653e", "\u89c2\u770b", "\u0e23\u0e31\u0e1a\u0e0a\u0e21")
    like_keys = ("reactions", "reaction", "likes", "like", "\u5fc3\u60c5", "\u0e16\u0e39\u0e01\u0e43\u0e08")
    comment_keys = ("comments", "comment", "\u8bc4\u8bba", "\u0e04\u0e27\u0e32\u0e21\u0e04\u0e34\u0e14\u0e40\u0e2b\u0e47\u0e19")
    share_keys = ("shares", "share", "\u5206\u4eab", "\u0e41\u0e0a\u0e23\u0e4c")
    result: dict[str, int | None] = {"views": None, "likes": None, "comments": None, "shares": None}
    for text in texts:
        if not text:
            continue
        if result["views"] is None:
            result["views"] = _extract_count_from_text(text, view_keys)
        if result["likes"] is None:
            result["likes"] = _extract_count_from_text(text, like_keys)
        if result["comments"] is None:
            result["comments"] = _extract_count_from_text(text, comment_keys)
        if result["shares"] is None:
            result["shares"] = _extract_count_from_text(text, share_keys)
    return result


def _clean_fb_title(raw_title: str) -> str:
    text = (raw_title or "").strip()
    if not text:
        return ""
    parts = [p.strip() for p in text.split("|")]
    if len(parts) >= 2 and _looks_like_metric_text(parts[0]):
        cleaned = " | ".join(parts[1:]).strip()
        return cleaned or text
    return text


def _looks_like_metric_text(text: str) -> bool:
    normalized = (text or "").strip().lower()
    if not normalized:
        return False
    metric_keywords = (
        "view",
        "views",
        "reaction",
        "reactions",
        "like",
        "likes",
        "comment",
        "comments",
        "share",
        "shares",
        "\u64ad\u653e",
        "\u89c2\u770b",
        "\u5fc3\u60c5",
        "\u8bc4\u8bba",
        "\u5206\u4eab",
        "\u0e23\u0e31\u0e1a\u0e0a\u0e21",
        "\u0e16\u0e39\u0e01\u0e43\u0e08",
        "\u0e04\u0e27\u0e32\u0e21\u0e04\u0e34\u0e14\u0e40\u0e2b\u0e47\u0e19",
        "\u0e41\u0e0a\u0e23\u0e4c",
        "\u1000\u103c\u100a\u1037\u103a\u101b\u103e\u102f\u1019\u103e\u102f",
        "\u1010\u102f\u1036\u1037\u1015\u103c\u1014\u103a\u1019\u103e\u102f",
    )
    if any(keyword in normalized for keyword in metric_keywords):
        return True
    if "\u00b7" in normalized and len(re.findall(r"\d", normalized)) >= 2:
        return True
    return False


def _extract_mirror_title(text: str) -> str | None:
    if not text:
        return None
    match = re.search(r"(?im)^Title:\s*(.+)$", text)
    if not match:
        return None
    title = (match.group(1) or "").strip()
    return title or None


def _extract_author_from_title(text: str) -> str | None:
    title = (text or "").strip()
    if not title or "|" not in title:
        return None
    parts = [p.strip() for p in title.split("|") if p.strip()]
    if len(parts) < 2:
        return None
    candidate = parts[-1]
    if len(candidate) > 80:
        return None
    if "http://" in candidate or "https://" in candidate:
        return None
    if _looks_like_metric_text(candidate):
        return None
    return candidate


def _strip_author_suffix_from_title(text: str) -> str:
    title = (text or "").strip()
    if not title or "|" not in title:
        return title
    author = _extract_author_from_title(title)
    if not author:
        return title
    parts = [p.strip() for p in title.split("|") if p.strip()]
    cleaned = " | ".join(parts[:-1]).strip()
    return cleaned or title


def _looks_like_login_wall(text: str) -> bool:
    lowered = (text or "").lower()
    if not lowered:
        return False
    markers = (
        "log into facebook",
        "log in",
        "forgot password",
        "create new account",
        "/login/",
    )
    hit = sum(1 for marker in markers if marker in lowered)
    return hit >= 2


async def _fetch_mirror_text(url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return None
    if not FACEBOOK_HOST_PATTERN.search((parsed.hostname or "").lower()):
        return None
    mirror_url = f"https://r.jina.ai/http://{url.split('://', 1)[1]}"
    timeout = httpx.Timeout(10.0, connect=5.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(mirror_url, headers=_headers())
    except Exception:
        return None
    if response.status_code != 200:
        return None
    response.encoding = "utf-8"
    text = response.text or ""
    return text if text.strip() else None


def _mirror_candidates(validated_url: str, resolved_url: str, post_id: str | None) -> list[str]:
    candidates = [resolved_url, validated_url]
    if post_id and post_id.isdigit():
        candidates.append(f"https://www.facebook.com/watch/?v={post_id}")
    uniq: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        key = item.strip()
        if key and key not in seen:
            seen.add(key)
            uniq.append(key)
    return uniq


def _quality_score(
    post_id: str | None,
    title: str | None,
    description: str | None,
    cover: str | None,
    author_name: str | None,
    views: int | None,
    likes: int | None,
    comments: int | None,
    shares: int | None,
) -> int:
    score = 0
    if post_id:
        score += 1
    normalized_title = (title or "").strip().lower()
    if normalized_title and normalized_title not in {"facebook", "log into facebook"}:
        score += 2
    if description:
        score += 2
    if author_name:
        score += 1
    if cover:
        score += 1
    if any(value is not None for value in (views, likes, comments, shares)):
        score += 2
    return score


async def extract_public_post(url: str) -> dict[str, Any]:
    validated_url = _validate_url(url)
    resolved_url, html = await _fetch_html(validated_url)
    soup = BeautifulSoup(html, "html.parser")

    raw_title = (
        (soup.find("meta", attrs={"property": "og:title"}) or {}).get("content")
        or (soup.find("meta", attrs={"name": "title"}) or {}).get("content")
        or ""
    )
    title = _clean_fb_title(raw_title)
    description = (
        (soup.find("meta", attrs={"property": "og:description"}) or {}).get("content")
        or (soup.find("meta", attrs={"name": "description"}) or {}).get("content")
        or ""
    )
    cover = ((soup.find("meta", attrs={"property": "og:image"}) or {}).get("content") or "").strip()
    video_url = ((soup.find("meta", attrs={"property": "og:video"}) or {}).get("content") or "").strip()
    published_raw = ((soup.find("meta", attrs={"property": "article:published_time"}) or {}).get("content") or "").strip()

    json_ld_items = _extract_json_ld_items(soup)
    post_ld = _pick_post_json_ld(json_ld_items)
    if not title:
        title = str(post_ld.get("name") or post_ld.get("headline") or "").strip()
    if title:
        title = _strip_author_suffix_from_title(title)
    if title and _looks_like_metric_text(title):
        title = ""
    if not description:
        description = str(post_ld.get("description") or post_ld.get("articleBody") or "").strip()
    if not cover:
        cover = str(post_ld.get("thumbnailUrl") or post_ld.get("image") or "").strip()
    if not video_url:
        video_url = str(post_ld.get("contentUrl") or "").strip()
    if not published_raw:
        published_raw = str(post_ld.get("datePublished") or post_ld.get("uploadDate") or "").strip()

    input_post_id = extract_post_id_hint(validated_url)
    resolved_post_id = extract_post_id_hint(resolved_url)
    post_id = resolved_post_id or input_post_id
    if not post_id:
        m = re.search(r'"post_id"\s*:\s*"([A-Za-z0-9_-]{6,40})"', html)
        if m:
            post_id = m.group(1)

    raw_author = post_ld.get("author")
    author = raw_author if isinstance(raw_author, dict) else (raw_author[0] if isinstance(raw_author, list) and raw_author and isinstance(raw_author[0], dict) else {})
    author_name = str(author.get("name") or "").strip() or None
    author_url = str(author.get("url") or author.get("@id") or "").strip() or None
    author_id = extract_post_id_hint(author_url) if author_url else None
    author_hint = _extract_author_hint(resolved_url) or _extract_author_hint(validated_url)
    author_from_title = _extract_author_from_title(raw_title) or _extract_author_from_title(title)
    if not author_name and author_from_title:
        author_name = author_from_title
    if not author_name and author_hint:
        author_name = author_hint
    if not author_url and author_hint:
        author_url = f"https://www.facebook.com/{author_hint}/"
    if author_url and author_url.rstrip("/").endswith("/people"):
        author_url = None

    likes = _extract_stat_from_html(html, ("reaction_count", "reactioncount", "like_count", "reactionCount"))
    comments = _extract_stat_from_html(html, ("comment_count", "commentcount", "commentCount", "comments_count"))
    shares = _extract_stat_from_html(html, ("share_count", "sharecount", "shareCount", "shares_count"))
    views = _extract_stat_from_html(html, ("play_count", "view_count", "video_view_count", "viewCount", "videoPlayCount"))

    text_stats = _extract_stats_from_texts(raw_title, description)
    if views is None:
        views = text_stats["views"]
    if likes is None:
        likes = text_stats["likes"]
    if comments is None:
        comments = text_stats["comments"]
    if shares is None:
        shares = text_stats["shares"]

    mirror_used = False
    if comments is None or shares is None or not author_name or not title:
        mirror_post_id = resolved_post_id or post_id
        for candidate in _mirror_candidates(validated_url, resolved_url, mirror_post_id):
            mirror_text = await _fetch_mirror_text(candidate)
            if not mirror_text:
                continue
            mirror_stats = _extract_stats_from_texts(mirror_text)
            if views is None and mirror_stats["views"] is not None:
                views = mirror_stats["views"]
                mirror_used = True
            if likes is None and mirror_stats["likes"] is not None:
                likes = mirror_stats["likes"]
                mirror_used = True
            if comments is None and mirror_stats["comments"] is not None:
                comments = mirror_stats["comments"]
                mirror_used = True
            if shares is None and mirror_stats["shares"] is not None:
                shares = mirror_stats["shares"]
                mirror_used = True
            if not author_name or not author_url:
                mirror_author_name, mirror_author_handle = _extract_author_from_mirror_text(mirror_text)
                if not author_name and mirror_author_name:
                    author_name = mirror_author_name
                    mirror_used = True
                if not author_url and mirror_author_handle:
                    author_url = f"https://www.facebook.com/{mirror_author_handle}/"
                    mirror_used = True
            mirror_title = _extract_mirror_title(mirror_text)
            if mirror_title:
                cleaned_mirror_title = _strip_author_suffix_from_title(_clean_fb_title(mirror_title))
                mirror_author_from_title = _extract_author_from_title(mirror_title)
                if mirror_author_from_title and not author_name:
                    author_name = mirror_author_from_title
                    mirror_used = True
                if cleaned_mirror_title and (not title or _looks_like_metric_text(title)):
                    title = cleaned_mirror_title
                    mirror_used = True
            if comments is not None and shares is not None and author_name and title:
                break

    if not title and description:
        title = description.strip()
    if (title or "").strip().lower() in {"facebook", "log into facebook"} and not description:
        title = ""

    published_iso = _normalize_published_iso(published_raw)
    quality = _quality_score(post_id, title, description, cover, author_name, views, likes, comments, shares)
    if quality < 4:
        error_message = "Unable to parse enough public fields from this Facebook URL."
        if _looks_like_login_wall(html):
            error_message = "Facebook returned a login wall/private page. Public fields are unavailable for this URL."
        elif "/share/r/" in validated_url or "/share/r/" in resolved_url:
            error_message = "Facebook share short URL is hard to parse. Please use the final reel/posts/video URL."
        raise FacebookExtractError(
            FacebookErrorCode.PARSE_FAILED,
            error_message,
            status_code=502,
            details={"quality_score": quality, "login_wall": _looks_like_login_wall(html)},
        )

    return {
        "platform": "facebook",
        "input_url": validated_url,
        "resolved_url": resolved_url,
        "post_id": post_id,
        "title": title or None,
        "description": description or None,
        "published_time_iso_utc": published_iso,
        "published_time_raw": published_raw or None,
        "stats": {
            "views": views,
            "likes": likes,
            "comments": comments,
            "shares": shares,
        },
        "author": {
            "id": author_id,
            "name": author_name,
            "url": author_url,
        },
        "media": {
            "cover": cover or None,
            "video_url": video_url or None,
        },
        "source_script": "og/meta+jsonld+mirror" if mirror_used else "og/meta+jsonld",
        "fetch_method": "httpx",
        "quality_score": quality,
        "extracted_at_utc": datetime.now(tz=timezone.utc).isoformat(),
    }
