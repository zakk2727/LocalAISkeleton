---
name: wikipedia-research
description: Progressive encyclopedic lookup and section-level fact verification using English Wikipedia with automatic offline Kiwix ZIM failover.
tools:
  - search_wikipedia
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

## 3. Query Formatting Rules
* **Use canonical entity names:** Pass `"Linux"`, `"Apollo 11"`, or `"Python (programming language)"` rather than full conversational questions like `"When was Linux first released?"`.
* **Disambiguate when needed:** If a broad term returns a disambiguation summary, re-query with the qualified title (e.g., `"Mercury (planet)"` vs. `"Mercury (element)"`).
* **Handle offline failover transparently:** The tool automatically falls back from live English Wikipedia (`[Source: Live Wikipedia - ...]`) to your local Kiwix ZIM archive (`[Source: Offline Kiwix - ...]`). Treat both sources as valid, and note if a post-cutoff current event is missing when operating in offline mode.

## 4. Sub-Agent Delegation
* **ARIA Core:** Use directly for quick, single-fact lookups during a conversation.
* **Researcher Sub-Agent:** Delegate multi-entity comparisons or deep historical/technical synthesis to `spawn_subagent(agent_role="researcher", ...)` so multi-section reads stay isolated from the main context window.
