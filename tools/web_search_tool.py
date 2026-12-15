import asyncio
import os
import re
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

import ipaddress
import socket

from prompt_guard import sanitize_untrusted_text, strip_hidden_html

SEARXNG_URL = os.getenv("SEARXNG_URL", "http://searxng:8888").rstrip("/")
DEFAULT_TIMEOUT = float(os.getenv("WEB_FETCH_TIMEOUT", "15.0"))
MAX_EXTRACT_CHARS = int(os.getenv("WEB_MAX_EXTRACT_CHARS", "6000"))

_STD_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_BOT_BLOCK_MARKERS = (
    "just a moment...",
    "checking your browser before accessing",
    "attention required! | cloudflare",
    "cf-browser-verification",
    "enable javascript and cookies to continue",
    "access denied |",
    "pardon our interruption",
    "perimeterx",
    "datadome",
)

_BLOCKED_HOSTS = frozenset({
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "::1",
    "host.docker.internal",
    "gateway.docker.internal",
    "qdrant",
    "postgres-sql-db",
    "redis-cache",
    "llama-cpp-server",
    "llama-cpp-embedding",
    "llama-cpp-reranker",
    "kiwix-server",
    "searxng",
    "open-terminal",
    "aria-ui-backend",
    "aria-ui-frontend",
})

def _is_non_public_ip(ip: ipaddress._BaseAddress) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )

def _validate_public_url(url: str) -> Optional[str]:
    """Return an error reason if the URL targets a local/private/internal host, else None."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return "Only http:// and https:// URLs are supported."

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return "URL is missing a valid hostname."

    if host in _BLOCKED_HOSTS or "." not in host or host.endswith((".local", ".internal", ".localhost")):
        return f"Blocked internal or local hostname: '{host}'."

    # 1. If host is a literal IP address, validate it directly
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_non_public_ip(literal_ip):
            return f"Blocked non-public IP address: '{host}'."
        return None

    # 2. Otherwise resolve DNS and verify every A/AAAA record is a public routable IP
    try:
        addr_infos = socket.getaddrinfo(
            host,
            parsed.port or (443 if parsed.scheme == "https" else 80),
            proto=socket.IPPROTO_TCP,
        )
    except socket.gaierror:
        return f"Could not resolve hostname: '{host}'."

    if not addr_infos:
        return f"No DNS records found for hostname: '{host}'."

    for info in addr_infos:
        resolved_str = info[4][0]
        try:
            resolved_ip = ipaddress.ip_address(resolved_str)
        except ValueError:
            return f"Invalid resolved IP '{resolved_str}' for '{host}'."
        if _is_non_public_ip(resolved_ip):
            return f"Blocked hostname '{host}' resolving to non-public IP '{resolved_str}'."

    return None


def _is_blocked_response(status_code: int, html: str) -> bool:
    if status_code in (401, 403, 406, 429, 503):
        return True
    sample = html[:4096].lower()
    if len(html.strip()) < 2500 and any(m in sample for m in _BOT_BLOCK_MARKERS):
        return True
    return False


def _extract_clean_markdown(html: str, url: str, max_chars: int = MAX_EXTRACT_CHARS) -> tuple[str, str]:
    """Convert raw HTML into clean, compact Markdown for LLM context."""
    soup = BeautifulSoup(html, "html.parser")
    strip_hidden_html(soup)
    title = ""
    if soup.title and soup.title.string:
        title = re.sub(r"\s+", " ", soup.title.string).strip()

    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "aside", "form", "iframe"]):
        tag.decompose()

    root = soup.find("article") or soup.find("main") or soup.body or soup
    lines: list[str] = []
    if title:
        lines.append(f"# {title}")
    lines.append(f"*URL: {url}*\n")

    seen: set[str] = set()
    for el in root.find_all(["h1", "h2", "h3", "p", "li", "pre", "blockquote"]):
        if el.name == "pre":
            code = el.get_text("\n", strip=True)
            if code and code not in seen:
                seen.add(code)
                lines.append(f"```\n{code[:1500]}\n```")
            continue

        txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
        if len(txt) < 20 and el.name not in ("h1", "h2", "h3"):
            continue
        if txt in seen:
            continue
        seen.add(txt)

        if el.name == "h1":
            lines.append(f"\n# {txt}")
        elif el.name == "h2":
            lines.append(f"\n## {txt}")
        elif el.name == "h3":
            lines.append(f"\n### {txt}")
        elif el.name == "li":
            lines.append(f"- {txt}")
        elif el.name == "blockquote":
            lines.append(f"> {txt}")
        else:
            lines.append(txt)

    out = "\n".join(lines).strip()
    if len(out) > max_chars:
        out = out[:max_chars].rsplit("\n", 1)[0] + "\n\n...[truncated]"
    return title, out


async def _tier1_httpx(url: str, timeout: float) -> tuple[int, str]:
    async with httpx.AsyncClient(headers=_STD_HEADERS, follow_redirects=True, timeout=timeout) as client:
        resp = await client.get(url)
        return resp.status_code, resp.text


async def _tier2_curl_cffi(url: str, timeout: float) -> Optional[tuple[int, str]]:
    try:
        from curl_cffi.requests import AsyncSession
    except ImportError:
        return None

    async with AsyncSession(impersonate="chrome124", timeout=timeout) as session:
        resp = await session.get(url, allow_redirects=True)
        return resp.status_code, resp.text


async def _tier3_stealth_browser(url: str, timeout: float) -> Optional[tuple[int, str]]:
    # Prefer Camoufox if installed, otherwise fall back to Playwright
    try:
        from camoufox.async_api import AsyncCamoufox

        async with AsyncCamoufox(headless=True) as browser:
            page = await browser.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout * 1000))
            await page.wait_for_timeout(1800)
            status = resp.status if resp else 200
            return status, await page.content()
    except ImportError:
        pass

    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                context = await browser.new_context(user_agent=_STD_HEADERS["User-Agent"])
                page = await context.new_page()
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout * 1000))
                await page.wait_for_timeout(1800)
                status = resp.status if resp else 200
                return status, await page.content()
            finally:
                await browser.close()
    except ImportError:
        return None


async def _tier4_wayback(url: str, timeout: float) -> Optional[str]:
    try:
        async with httpx.AsyncClient(headers=_STD_HEADERS, follow_redirects=True, timeout=timeout) as client:
            avail = await client.get("https://archive.org", params={"url": url})
            snap = (avail.json().get("archived_snapshots") or {}).get("closest") or {}
            if snap.get("available") and snap.get("url"):
                page = await client.get(snap["url"])
                if page.status_code == 200:
                    return page.text
    except Exception:
        return None
    return None


async def web_fetch_url(
    url: str,
    stealth: str = "auto",
    max_chars: int = MAX_EXTRACT_CHARS,
    save_to_kb: bool = False,
    domain: str = "reference",
    sub_domain: str = "web",
) -> dict[str, Any]:
    """Fetch a webpage and extract clean Markdown with adaptive anti-bot escalation.

    Args:
        url: Target http/https URL.
        stealth: 'auto' (escalate only if blocked), 'off' (fast httpx only), or 'force' (start at TLS/browser stealth).
        max_chars: Maximum characters of extracted Markdown to return.
        save_to_kb: Set True only when persisting the extracted page into the long-term Qdrant knowledge base.
        domain: Target KB domain when save_to_kb=True (default: 'reference').
        sub_domain: Target KB sub_domain when save_to_kb=True (default: 'web').
    """
    
    block_reason = _validate_public_url(url)
    if block_reason:
        return {"status": "blocked", "url": url, "error": f"SSRF protection: {block_reason}"}

    mode = stealth.lower().strip()
    html = ""
    used_tier = "none"
    last_status = 0

    # Tier 1: Fast HTTPX (skipped when stealth='force')
    if mode != "force":
        try:
            last_status, html = await _tier1_httpx(url, DEFAULT_TIMEOUT)
            if not _is_blocked_response(last_status, html):
                used_tier = "tier1_httpx"
            elif mode == "off":
                return {
                    "status": "blocked",
                    "url": url,
                    "http_status": last_status,
                    "error": "Blocked by target site with stealth='off'. Retry with stealth='auto'.",
                }
            else:
                html = ""
        except Exception as exc:
            if mode == "off":
                return {"status": "error", "url": url, "error": str(exc)}

    # Tier 2: TLS Fingerprint Impersonation (curl_cffi)
    if not html:
        try:
            t2 = await _tier2_curl_cffi(url, DEFAULT_TIMEOUT)
            if t2 is not None:
                last_status, cand_html = t2
                if not _is_blocked_response(last_status, cand_html):
                    html = cand_html
                    used_tier = "tier2_curl_cffi"
        except Exception:
            pass

    # Tier 3: Headless Stealth Browser (Camoufox / Playwright)
    if not html:
        try:
            t3 = await _tier3_stealth_browser(url, DEFAULT_TIMEOUT + 5.0)
            if t3 is not None:
                last_status, cand_html = t3
                if not _is_blocked_response(last_status, cand_html):
                    html = cand_html
                    used_tier = "tier3_stealth_browser"
        except Exception:
            pass

    # Tier 4: Wayback Machine Snapshot Fallback
    if not html:
        wb_html = await _tier4_wayback(url, DEFAULT_TIMEOUT)
        if wb_html:
            html = wb_html
            used_tier = "tier4_wayback_cache"

    if not html:
        return {
            "status": "blocked",
            "url": url,
            "http_status": last_status,
            "error": "All fetch tiers were blocked or timed out.",
        }

    title, markdown = _extract_clean_markdown(html, url, max_chars=max_chars)
    safe_markdown, guard_warnings = sanitize_untrusted_text(markdown, source=url, wrap=True)
    res: dict[str, Any] = {
        "status": "ok",
        "url": url,
        "title": title,
        "fetch_tier": used_tier,
        "content": safe_markdown,
    }
    if guard_warnings:
        res["security_warnings"] = guard_warnings
        
    if save_to_kb:
        tools_dir = os.path.dirname(os.path.abspath(__file__))
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        from knowledge_memory import kb_ingest_path

        clean_for_disk, _ = sanitize_untrusted_text(markdown, source=url, wrap=False)
        safe_sub = re.sub(r"[^a-zA-Z0-9_/-]+", "_", sub_domain).strip("_/").lower() or "web"
        slug_base = title or urlparse(url).path.strip("/") or urlparse(url).netloc
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", slug_base).strip("_").lower()[:80] or "page"

        target_dir = WEB_KB_DIR / safe_sub
        target_dir.mkdir(parents=True, exist_ok=True)
        md_path = target_dir / f"{slug}.md"
        md_path.write_text(clean_for_disk + "\n", encoding="utf-8")

        ingest_res = await kb_ingest_path(
            target_path=str(md_path),
            domain=domain,
            sub_domain=safe_sub,
        )
        res["kb_saved_path"] = str(md_path)
        res["kb_ingest"] = ingest_res

    return res

def _normalize_result_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url or url.startswith("http:///") or url.startswith("https:///"):
        return ""
    parsed = urlparse(url)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return url
    return ""

async def web_search(
    query: str,
    limit: int = 5,
    categories: str = "general",
    time_range: Optional[str] = None,
    fetch_top_n: int = 0,
    stealth: str = "auto",
) -> dict[str, Any]:
    """Search the web via local SearXNG and optionally fetch/extract top results adaptively.

    Args:
        query: Search query string.
        limit: Number of search results to return (1-10).
        categories: SearXNG category (e.g., 'general', 'news', 'it', 'science').
        time_range: Optional filter ('day', 'week', 'month', 'year').
        fetch_top_n: If > 0 (up to 3), automatically fetch and extract clean Markdown from the top N URLs.
        stealth: 'auto', 'off', or 'force' when fetch_top_n > 0.
    """
    clamped_limit = max(1, min(limit, 10))
    clamped_fetch = max(0, min(fetch_top_n, 3))

    params: dict[str, Any] = {
        "q": query,
        "format": "json",
        "categories": categories,
        "language": "en",
    }
    if time_range in ("day", "week", "month", "year"):
        params["time_range"] = time_range
        
    searx_headers = {
        **_STD_HEADERS,
        "X-Forwarded-For": "127.0.0.1",
        "X-Real-IP": "127.0.0.1",
    }
    try:
        async with httpx.AsyncClient(headers=searx_headers, timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(f"{SEARXNG_URL}/search", params=params)
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:
        return {"status": "error", "error": f"SearXNG query failed: {exc}"}

    raw_results = data.get("results") or []
    results: list[dict[str, Any]] = []
    for item in raw_results:
        clean_url = _normalize_result_url(item.get("url", ""))
        if not clean_url:
            continue

        raw_title = item.get("title", "")
        raw_snip = re.sub(r"\s+", " ", item.get("content") or "").strip()
        clean_title, _ = sanitize_untrusted_text(raw_title, source=clean_url, wrap=False)
        clean_snip, _ = sanitize_untrusted_text(raw_snip, source=clean_url, wrap=False)

        results.append(
            {
                "title": clean_title,
                "url": clean_url,
                "snippet": clean_snip,
                "engine": item.get("engine", ""),
            }
        )
        if len(results) >= clamped_limit:
            break

    if clamped_fetch > 0 and results:
        targets = [r for r in results[:clamped_fetch] if r["url"]]
        fetched = await asyncio.gather(
            *(web_fetch_url(r["url"], stealth=stealth, max_chars=3500) for r in targets)
        )
        for res_item, page_data in zip(targets, fetched):
            res_item["fetch_tier"] = page_data.get("fetch_tier", page_data.get("status"))
            if page_data.get("status") == "ok":
                res_item["extracted_content"] = page_data.get("content", "")
            else:
                res_item["fetch_error"] = page_data.get("error", "blocked")

    return {
        "status": "ok",
        "query": query,
        "result_count": len(results),
        "results": results,
    }
