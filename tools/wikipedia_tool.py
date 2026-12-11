from collections import OrderedDict
import os
import re
from urllib.parse import quote
from bs4 import BeautifulSoup
import httpx
from dotenv import load_dotenv
import csv
from datetime import datetime, timezone

# Anchor to the canonical .env regardless of CWD (utils/ -> /ai-platform/).
_ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
load_dotenv(_ENV_PATH)

USER_AGENT = os.getenv("WIKIPEDIA_USER_AGENT")
KIWIX_URL = os.getenv("KIWIX_URL").rstrip("/")
WIKI_API_URL = "https://en.wikipedia.org/w/api.php"
WIKI_REST_URL = "https://en.wikipedia.org/api/rest_v1/page/summary"
TABLE_EXPORT_DIR = os.getenv("WIKI_TABLE_EXPORT_DIR", "/ai-platform/workspace/tmp")

MAX_CHARS = 2200
CACHE_MAX_SIZE = 128

_cache: OrderedDict[tuple[str, str, int], str] = OrderedDict()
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

def _format_footer(
    sections: list[str] | None = None,
    other_titles: list[str] | None = None,
) -> str:
    lines = []
    if sections:
        lines.append(f"Available sections: {', '.join(sections[:12])}")
    if other_titles:
        lines.append(f"Other matching articles: {', '.join(other_titles)}")
    return ("\n\n" + "\n".join(lines)) if lines else ""

def _extract_infobox_fields(soup) -> list[str]:
    """Pull 'Label: value' pairs from the article infobox (first table.infobox)."""
    table = soup.select_one("table.infobox") or soup.select_one(
        "table[class*='infobox']"
    )
    if not table:
        return []
    fields: list[str] = []
    for row in table.find_all("tr"):
        label = row.find("th")
        if not label:
            continue
        label_text = label.get_text(" ", strip=True)
        if not label_text:
            continue
        value_cell = row.find("td")
        if value_cell is None:
            ths = row.find_all("th")
            value_cell = ths[1] if len(ths) > 1 else None
        if value_cell is None:
            continue
        value = value_cell.get_text(" ", strip=True)
        if value:
            fields.append(f"{label_text}: {value}")
    return fields


def _format_infobox(fields: list[str] | None) -> str:
    if not fields:
        return ""
    lines = [f"- {f}" for f in fields[:12]]
    return "\n\nInfobox:\n" + "\n".join(lines)


def _extract_section_from_html(
    html: str,
    section: str | None,
    other_titles: list[str] | None = None,
    max_chars: int = MAX_CHARS,
) -> str:
    soup = BeautifulSoup(html, "html.parser")
    infobox_fields = _extract_infobox_fields(soup)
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
        return (
            body
            + _format_infobox(infobox_fields)
            + _format_footer(available_sections, other_titles)
        )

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
            f"Section '{section}' not found."
            + _format_footer(available_sections, other_titles)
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

    return (
        _clean_text(" ".join(section_chunks), max_chars)
        + _format_infobox(infobox_fields)
        + _format_footer(None, other_titles)
    )


def _assert_not_main_page(resp: httpx.Response) -> None:
    final_url = str(resp.url)
    if "Main_Page" in final_url or resp.url.host == "www.wikipedia.org":
        raise httpx.RequestError("Wikipedia request redirected to Main_Page.")


async def _fetch_online(
    client: httpx.AsyncClient, query: str, section: str | None, limit: int
) -> str:
    # Full-text search finds both exact titles and characters/subtopics inside parent articles
    search_resp = await client.get(
        WIKI_API_URL,
        params={
            "action": "query",
            "list": "search",
            "srsearch": query,
            "srlimit": limit,
            "format": "json",
        },
        timeout=3.0,
    )
    search_resp.raise_for_status()
    _assert_not_main_page(search_resp)

    results = search_resp.json().get("query", {}).get("search", [])
    if not results:
        return f"[Online] No English Wikipedia article found for '{query}'."

    titles = [r["title"] for r in results]
    title = titles[0]
    other_titles = titles[1:]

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

        footer = _format_footer(sec_list, other_titles)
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
    content = _extract_section_from_html(html, section, other_titles)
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
    client: httpx.AsyncClient, query: str, section: str | None, limit: int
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

    # 2. Fall back to Kiwix full-text search with multi-result disambiguation
    search_resp = await client.get(
        f"{KIWIX_URL}/search",
        params={"pattern": clean_q, "pageLength": max(limit, 5)},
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

    other_titles = []
    for a in links:
        t = a.get_text(strip=True)
        if t and t != chosen_link.get_text(strip=True) and t not in other_titles:
            other_titles.append(t)
        if len(other_titles) >= limit - 1:
            break

    href = chosen_link["href"]
    article_url = (
        href if href.startswith("http") else f"{KIWIX_URL}/{href.lstrip('/')}"
    )
    article_resp = await client.get(article_url, timeout=5.0)
    article_resp.raise_for_status()

    title = chosen_link.get_text(strip=True)
    content = _extract_section_from_html(article_resp.text, section, other_titles)
    label = f"{title} ({section})" if section else title
    return f"[Source: Offline Kiwix - {label}]\n{content}"


async def search_wikipedia(
    query: str, section: str | None = None, limit: int = 3
) -> str:
    """Search English Wikipedia for an article summary and top matching candidates, or pass a section name to read a specific heading."""
    clamped_limit = max(1, min(limit, 5))
    cache_key = (
        query.strip().lower(),
        (section or "").strip().lower(),
        clamped_limit,
    )
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    
    async with httpx.AsyncClient(headers=headers, follow_redirects=True) as client:
        try:
            result = await _fetch_online(client, query, section, clamped_limit)
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError, KeyError):
    
            try:
                result = await _fetch_offline(
                client, query, section, clamped_limit
                )
            except (httpx.RequestError, httpx.HTTPStatusError):
                return (
            "Error: Both live Wikipedia and local Kiwix fallback are"
            " unavailable."
            )
        if not result.startswith("Error:"):
            _cache_set(cache_key, result)
    return result

async def _fetch_article_html(
    client: httpx.AsyncClient, query: str
) -> tuple[str, str, str]:
    """Resolve an article and return (source_label, resolved_title, raw_html)."""
    try:
        search_resp = await client.get(
            WIKI_API_URL,
            params={
                "action": "query",
                "list": "search",
                "srsearch": query,
                "srlimit": 1,
                "format": "json",
            },
            timeout=3.0,
        )
        search_resp.raise_for_status()
        _assert_not_main_page(search_resp)

        results = search_resp.json().get("query", {}).get("search", [])
        if not results:
            raise ValueError(f"No online article found for '{query}'.")

        title = results[0]["title"]
        parse_resp = await client.get(
            WIKI_API_URL,
            params={
                "action": "parse",
                "page": title,
                "prop": "text",
                "format": "json",
            },
            timeout=5.0,
        )
        parse_resp.raise_for_status()
        _assert_not_main_page(parse_resp)

        html = parse_resp.json().get("parse", {}).get("text", {}).get("*", "")
        if html:
            return "Live Wikipedia", title, html
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError, KeyError):
        pass

    if not KIWIX_URL:
        raise httpx.RequestError("Both live Wikipedia and Kiwix are unavailable.")

    clean_q = query.strip()
    book = await _get_kiwix_book(client)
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
            direct_resp = await client.get(
                f"{KIWIX_URL}/content/{book}/{encoded_slug}", timeout=5.0
            )
            if direct_resp.status_code == 200:
                soup = BeautifulSoup(direct_resp.text, "html.parser")
                h1 = soup.find("h1")
                title = h1.get_text(strip=True) if h1 else clean_q
                return "Offline Kiwix", title, direct_resp.text

    search_resp = await client.get(
        f"{KIWIX_URL}/search",
        params={"pattern": clean_q, "pageLength": 5},
        timeout=5.0,
    )
    search_resp.raise_for_status()
    soup = BeautifulSoup(search_resp.text, "html.parser")
    links = soup.select("a[href*='/content/']")
    if not links:
        raise ValueError(f"No local Wikipedia article found for '{query}'.")

    chosen = next(
        (a for a in links if a.get_text(strip=True).lower() == clean_q.lower()),
        links[0],
    )
    href = chosen["href"]
    article_url = (
        href if href.startswith("http") else f"{KIWIX_URL}/{href.lstrip('/')}"
    )
    article_resp = await client.get(article_url, timeout=5.0)
    article_resp.raise_for_status()
    return "Offline Kiwix", chosen.get_text(strip=True), article_resp.text


def _parse_html_tables(
    html: str, section: str | None = None
) -> list[tuple[str, list[list[str]]]]:
    """Extract clean 2D grids from data tables in Wikipedia HTML."""
    soup = BeautifulSoup(html, "html.parser")
    for sup in soup.find_all("sup"):
        sup.decompose()

    search_root = soup
    if section:
        target = section.strip().lower()
        headings = soup.find_all(["h2", "h3"])
        matched = next(
            (
                h
                for h in headings
                if target
                in h.get_text(" ", strip=True)
                .replace("[edit]", "")
                .strip()
                .lower()
            ),
            None,
        )
        if not matched:
            return []
        stop_tags = ["h2"] if matched.name == "h2" else ["h2", "h3"]
        section_html = []
        for sib in matched.find_all_next():
            if sib.name in stop_tags:
                break
            if sib.name == "table":
                section_html.append(str(sib))
        search_root = BeautifulSoup("".join(section_html), "html.parser")

    ignore_classes = {
        "infobox",
        "navbox",
        "vertical-navbox",
        "sidebar",
        "metadata",
        "ambox",
        "mbox-small",
        "toc",
    }
    extracted: list[tuple[str, list[list[str]]]] = []

    for idx, table in enumerate(search_root.find_all("table"), start=1):
        classes = set(table.get("class") or [])
        if classes & ignore_classes:
            continue
        if table.find_parent("table") is not None:
            continue

        caption_tag = table.find("caption")
        caption = (
            re.sub(r"\s+", " ", caption_tag.get_text(" ", strip=True)).strip()
            if caption_tag
            else f"Table {idx}"
        )

        grid: list[list[str]] = []
        rowspans: dict[int, tuple[int, str]] = {}

        for tr in table.find_all("tr"):
            row: list[str] = []
            col_idx = 0
            cells = tr.find_all(["th", "td"], recursive=False)
            if not cells:
                continue

            for cell in cells:
                while col_idx in rowspans:
                    rem, val = rowspans[col_idx]
                    row.append(val)
                    if rem - 1 > 0:
                        rowspans[col_idx] = (rem - 1, val)
                    else:
                        del rowspans[col_idx]
                    col_idx += 1

                text = re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).strip()
                cspan = max(1, int(cell.get("colspan", 1) or 1))
                rspan = max(1, int(cell.get("rowspan", 1) or 1))

                for offset in range(cspan):
                    row.append(text)
                    if rspan > 1:
                        rowspans[col_idx + offset] = (rspan - 1, text)
                col_idx += cspan

            while col_idx in rowspans:
                rem, val = rowspans[col_idx]
                row.append(val)
                if rem - 1 > 0:
                    rowspans[col_idx] = (rem - 1, val)
                else:
                    del rowspans[col_idx]
                col_idx += 1

            if any(cell.strip() for cell in row):
                grid.append(row)

        if len(grid) >= 2 and max(len(r) for r in grid) >= 2:
            width = max(len(r) for r in grid)
            padded = [r + [""] * (width - len(r)) for r in grid]
            extracted.append((caption, padded))

    return extracted


async def extract_wikipedia_tables(
    query: str,
    section: str | None = None,
    output_format: str = "csv",
    table_index: int | None = None,
) -> str:
    """Extract data tables from an English Wikipedia article, save them to /ai-platform/workspace/tmp/ to prevent context bloat, and return file paths with a compact preview."""
    fmt = output_format.strip().lower()
    if fmt not in {"csv", "md", "markdown"}:
        fmt = "csv"
    ext = "md" if fmt in {"md", "markdown"} else "csv"

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    async with httpx.AsyncClient(headers=headers, follow_redirects=True) as client:
        try:
            source, title, html = await _fetch_article_html(client, query)
        except Exception as exc:
            return f"Error extracting tables for '{query}': {exc}"

    tables = _parse_html_tables(html, section=section)
    if not tables:
        loc = f" in section '{section}'" if section else ""
        return f"[{source} - {title}] No data tables found{loc}."

    if table_index is not None:
        if table_index < 1 or table_index > len(tables):
            return (
                f"[{source} - {title}] table_index={table_index} is out of"
                f" range (found {len(tables)} data table(s))."
            )
        selected = [(table_index, tables[table_index - 1])]
    else:
        selected = list(enumerate(tables, start=1))

    os.makedirs(TABLE_EXPORT_DIR, exist_ok=True)
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", title).strip("_").lower()[:40]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    summary_lines = [
        f"[Source: {source} - {title}] Extracted {len(selected)} of {len(tables)} data table(s) to disk:"
    ]

    for idx, (caption, rows) in selected:
        filename = f"wiki_{slug}_t{idx}_{stamp}.{ext}"
        filepath = os.path.join(TABLE_EXPORT_DIR, filename)

        if ext == "csv":
            with open(filepath, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerows(rows)
        else:
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(f"# {title} — {caption}\n\n")
                header = rows[0]
                f.write("| " + " | ".join(header) + " |\n")
                f.write("| " + " | ".join(["---"] * len(header)) + " |\n")
                for r in rows[1:]:
                    f.write("| " + " | ".join(r) + " |\n")

        preview_rows = rows[:3]
        preview_str = " | ".join(
            [", ".join(r[:5]) + ("..." if len(r) > 5 else "") for r in preview_rows]
        )
        summary_lines.append(
            f"- Table {idx} ({caption}): {len(rows)} rows x {len(rows[0])} cols -> `{filepath}`\n"
            f"  Preview: {preview_str[:220]}"
        )

    summary_lines.append(
        "Use file/analyst tools to inspect or query the saved file(s) without loading full tables into chat context."
    )
    return "\n".join(summary_lines)