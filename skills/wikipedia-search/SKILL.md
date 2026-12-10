---
name: wikipedia-search
description: Progressive encyclopedic lookup and section-level fact verification using English Wikipedia with automatic offline Kiwix ZIM failover.
tools:
  - search_wikipedia
  - extract_wikipedia_tables
roles:
  - core
  - researcher
---

# Wikipedia Research Skill

Use `search_wikipedia` to retrieve verified background knowledge, historical context, biographies, technical concepts, and structured reference material without bloating your context window.

## 1. When to Use This Skill
* **Use `search_wikipedia` for:** Established facts, definitions, historical timelines, scientific/technical overviews, organizations, places, and biographies.
* **Do NOT use `search_wikipedia` for:** Breaking news from today, live stock/weather data, local codebase files, or niche software troubleshooting logs (use SearXNG or local workspace tools instead).

## 2. Progressive Lookup Workflow (Two-Step Pattern)
Always follow a progressive two-step retrieval pattern to keep context usage low:

1. **Step 1 — Fetch Summary & Section Map:**
   * Call `search_wikipedia(query="<Exact Topic>")` with `section=None`.
   * Read the returned lead summary and inspect the `Available sections:` list at the bottom of the output.
2. **Step 2 — Drill Into Relevant Sections Only:**
   * If the lead summary does not contain the specific detail you need, call `search_wikipedia(query="<Exact Topic>", section="<Section Name>")` using one of the headings listed in `Available sections`.
   * Limit section drill-downs to 1–2 targeted headings per topic rather than pulling the entire article.

3. **Step 3 — Handle Parent Articles & Disambiguation:**
   * Because `search_wikipedia` performs full-text matching, searching for a secondary character or sub-topic (e.g., `"Darth Zannah"`) may return the parent article (`Darth Bane`) along with `Other matching articles: ...`.
   * Inspect `Available sections:` on that parent article to drill into the relevant section, or re-query using one of the titles listed under `Other matching articles:`.

4. **Step 4 — Extract Large Data Tables to Disk:**
   * When an article contains structured tables (e.g., timelines, release histories, statistics, or rosters), call `extract_wikipedia_tables(query="<Exact Topic>", section="<Optional Section>", output_format="csv")` instead of trying to read tabular data through prose search.
   * The tool saves the table(s) to `/ai-platform/workspace/tmp/` and returns the file path and a 3-row preview so you can inspect or analyze the file without bloating context.

## 3. Query Formatting Rules
* **Use canonical entity names:** Pass `"Linux"`, `"Apollo 11"`, or `"Python (programming language)"` rather than full conversational questions like `"When was Linux first released?"`.
* **Disambiguate when needed:** If a broad term returns a disambiguation summary, re-query with the qualified title (e.g., `"Mercury (planet)"` vs. `"Mercury (element)"`).
* **Handle offline failover transparently:** The tool automatically falls back from live English Wikipedia (`[Source: Live Wikipedia - ...]`) to your local Kiwix ZIM archive (`[Source: Offline Kiwix - ...]`). Treat both sources as valid, and note if a post-cutoff current event is missing when operating in offline mode.

## 4. Sub-Agent Delegation
* **ARIA Core:** Use directly for quick, single-fact lookups during a conversation.
* **Researcher Sub-Agent:** Delegate multi-entity comparisons or deep historical/technical synthesis to `spawn_subagent(agent_role="researcher", ...)` so multi-section reads stay isolated from the main context window.
