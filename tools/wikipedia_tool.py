from collections import OrderedDict
import os
import re
from urllib.parse import quote
from bs4 import BeautifulSoup
import httpx
from dotenv import load_dotenv

# Anchor to the canonical .env regardless of CWD (utils/ -> /ai-platform/).
_ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
load_dotenv(_ENV_PATH)

USER_AGENT = os.getenv("WIKIPEDIA_USER_AGENT")
KIWIX_URL = os.getenv("KIWIX_URL").rstrip("/")
WIKI_API_URL = "https://en.wikipedia.org/w/api.php"
WIKI_REST_URL = "https://en.wikipedia.org/api/rest_v1/page/summary"

MAX_CHARS = 2200
CACHE_MAX_SIZE = 128

_cache: OrderedDict[tuple[str, str], str] = OrderedDict()
_kiwix_book_name: str | None = None


def _cache_get(key: tuple[str, str]) -> str | None:
    if key not in _cache:
        return None
    _cache.move_to_end(key)
    return _cache[key]


def _cache_set(key: tuple[str, str], value: str) -> None:
    _cache[key] = value
    _cache.move_to_end(key)
    if len(_cache) > CACHE_MAX_SIZE:
        _cache.popitem(last=False)


def _clean_text(text: str, max_chars: int = MAX_CHARS) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    return (
        cleaned[:max_chars] + "... [truncated]"
        if len(cleaned) > max_chars
        else cleaned
    )


def _extract_section_from_html(
    html: str, section: str | None, max_chars: int = MAX_CHARS
) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer", "table", "sup"]):
        tag.decompose()

    headings = soup.find_all(["h2", "h3"])
    available_sections = [
        h.get_text(" ", strip=True).replace("[edit]", "").strip()
        for h in headings
    ]
    available_sections = [
        s for s in available_sections if s and s.lower() != "contents"
    ]

    if not section:
        lead_chunks = []
        for elem in soup.find_all(["p", "h2"]):
            if elem.name == "h2":
                break
            txt = elem.get_text(" ", strip=True)
            if txt:
                lead_chunks.append(txt)
        body = _clean_text(" ".join(lead_chunks), max_chars)
        if available_sections:
            body += f"\n\nAvailable sections: {', '.join(available_sections[:12])}"
        return body

    target = section.strip().lower()
    matched_heading = next(
        (
            h
            for h in headings
            if target
            in h.get_text(" ", strip=True).replace("[edit]", "").strip().lower()
        ),
        None,
    )
    if not matched_heading:
        return (
            f"Section '{section}' not found. "
            f"Available sections: {', '.join(available_sections[:12])}"
        )

    stop_tags = ["h2"] if matched_heading.name == "h2" else ["h2", "h3"]
    section_chunks = []
    for sibling in matched_heading.find_all_next():
        if sibling.name in stop_tags:
            break
        if sibling.name in ["p", "li"]:
            txt = sibling.get_text(" ", strip=True)
            if txt:
                section_chunks.append(txt)

    return _clean_text(" ".join(section_chunks), max_chars)


def _assert_not_main_page(resp: httpx.Response) -> None:
    final_url = str(resp.url)
    if "Main_Page" in final_url or resp.url.host == "www.wikipedia.org":
        raise httpx.RequestError("Wikipedia request redirected to Main_Page.")


async def _fetch_online(
    client: httpx.AsyncClient, query: str, section: str | None
) -> str:
    search_resp = await client.get(
        WIKI_API_URL,
        params={
            "action": "opensearch",
            "search": query,
            "limit": 1,
            "format": "json",
        },
        timeout=3.0,
    )
    search_resp.raise_for_status()
    _assert_not_main_page(search_resp)

    titles = search_resp.json()[1]
    if not titles:
        return f"[Online] No English Wikipedia article found for '{query}'."

    title = titles[0]

    if not section:
        encoded = quote(title.replace(" ", "_"), safe="")
        summary_resp = await client.get(
            f"{WIKI_REST_URL}/{encoded}",
            timeout=3.0,
        )
        summary_resp.raise_for_status()
        _assert_not_main_page(summary_resp)

        extract = _clean_text(summary_resp.json().get("extract", ""))

        sec_resp = await client.get(
            WIKI_API_URL,
            params={
                "action": "parse",
                "page": title,
                "prop": "sections",
                "format": "json",
            },
            timeout=3.0,
        )
        sec_list = []
        if sec_resp.is_success and "Main_Page" not in str(sec_resp.url):
            raw_secs = sec_resp.json().get("parse", {}).get("sections", [])
            sec_list = [s["line"] for s in raw_secs if s.get("toclevel") == 1]

        footer = (
            f"\n\nAvailable sections: {', '.join(sec_list[:12])}"
            if sec_list
            else ""
        )
        return f"[Source: Live Wikipedia - {title}]\n{extract}{footer}"

    parse_resp = await client.get(
        WIKI_API_URL,
        params={
            "action": "parse",
            "page": title,
            "prop": "text",
            "format": "json",
        },
        timeout=4.0,
    )
    parse_resp.raise_for_status()
    _assert_not_main_page(parse_resp)

    html = parse_resp.json().get("parse", {}).get("text", {}).get("*", "")
    content = _extract_section_from_html(html, section)
    return f"[Source: Live Wikipedia - {title} ({section})]\n{content}"


async def _get_kiwix_book(client: httpx.AsyncClient) -> str | None:
    global _kiwix_book_name
    if _kiwix_book_name:
        return _kiwix_book_name

    resp = await client.get(
        f"{KIWIX_URL}/search",
        params={"pattern": "Wikipedia", "pageLength": 1},
        timeout=5.0,
    )
    if resp.is_success:
        soup = BeautifulSoup(resp.text, "html.parser")
        link = soup.select_one("a[href*='/content/']")
        if link:
            parts = link["href"].strip("/").split("/")
            if len(parts) >= 2 and parts[0] == "content":
                _kiwix_book_name = parts[1]
                return _kiwix_book_name
    return None


async def _fetch_offline(
    client: httpx.AsyncClient, query: str, section: str | None
) -> str:
    if not KIWIX_URL:
        raise httpx.RequestError("KIWIX_URL is not configured.")

    clean_q = query.strip()
    book = await _get_kiwix_book(client)

    # 1. Try direct exact-title URL lookup first (e.g., /content/<book>/Linux)
    if book:
        candidates = list(
            dict.fromkeys(
                [
                    clean_q.replace(" ", "_"),
                    (clean_q[:1].upper() + clean_q[1:]).replace(" ", "_"),
                    clean_q.title().replace(" ", "_"),
                ]
            )
        )
        for slug in candidates:
            encoded_slug = quote(slug, safe="()_:-")
            direct_url = f"{KIWIX_URL}/content/{book}/{encoded_slug}"
            direct_resp = await client.get(direct_url, timeout=5.0)
            if direct_resp.status_code == 200:
                soup = BeautifulSoup(direct_resp.text, "html.parser")
                h1 = soup.find("h1")
                title = h1.get_text(strip=True) if h1 else clean_q
                content = _extract_section_from_html(direct_resp.text, section)
                label = f"{title} ({section})" if section else title
                return f"[Source: Offline Kiwix - {label}]\n{content}"

    # 2. Fall back to Kiwix full-text search if direct title URL did not match
    search_resp = await client.get(
        f"{KIWIX_URL}/search",
        params={"pattern": clean_q, "pageLength": 10},
        timeout=5.0,
    )
    search_resp.raise_for_status()

    soup = BeautifulSoup(search_resp.text, "html.parser")
    links = soup.select("a[href*='/content/']")
    if not links:
        return f"[Offline] No local Wikipedia article found for '{query}'."

    target_lower = clean_q.lower()
    chosen_link = next(
        (a for a in links if a.get_text(strip=True).lower() == target_lower),
        links[0],
    )

    href = chosen_link["href"]
    article_url = (
        href if href.startswith("http") else f"{KIWIX_URL}/{href.lstrip('/')}"
    )
    article_resp = await client.get(article_url, timeout=5.0)
    article_resp.raise_for_status()

    title = chosen_link.get_text(strip=True)
    content = _extract_section_from_html(article_resp.text, section)
    label = f"{title} ({section})" if section else title
    return f"[Source: Offline Kiwix - {label}]\n{content}"


async def search_wikipedia(query: str, section: str | None = None) -> str:
    """Search English Wikipedia for an article summary, or pass a section name to read a specific heading."""
    cache_key = (query.strip().lower(), (section or "").strip().lower())
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    async with httpx.AsyncClient(headers=headers, follow_redirects=True) as client:
        try:
            result = await _fetch_online(client, query, section)
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError, KeyError):
            try:
                result = await _fetch_offline(client, query, section)
            except (httpx.RequestError, httpx.HTTPStatusError):
                return (
                    "Error: Both live Wikipedia and local Kiwix fallback are"
                    " unavailable."
                )

    if not result.startswith("Error:"):
        _cache_set(cache_key, result)

    return result