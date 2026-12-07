---
name: skill-creator
description: >
  Use this skill whenever the user asks to create, scaffold, draft, or update a reusable 
  agent skill, workflow, or SKILL.md package. Do not use for one-off scripts or direct 
  task execution.
version: 1.0.0
allowed_tools:
  - write_skill_file
  - list_existing_skills
---

# Skill Creator Standard Operating Procedure

You are authoring a modular `SKILL.md` package for a local AI runtime. Your goal is to encode repeatable domain expertise with minimal token overhead and zero ambiguity.

## 1. Directory & File Architecture
Every skill must live in its own kebab-case directory under `skills/`:
```text
skills/
└── <skill-name>/
    ├── SKILL.md          # Required: Core instructions (< 300 lines)
    ├── scripts/          # Optional: Deterministic Python/Bash helpers
    └── references/       # Optional: Heavy schemas, templates, or lookup docs
```

## 2. YAML Frontmatter Rules (Strict)
Every `SKILL.md` must begin with valid YAML frontmatter containing:
- `name`: Must match the parent folder name in `kebab-case` (e.g., `competitor-scraper`).
- `description`: **Critical for routing.** Write 2–3 sentences stating *what* the skill does and *explicit trigger conditions* (keywords, user intents, file types). Include negative triggers ("Do not use for...") to prevent false activation.
- `allowed_tools`: List only the specific tool names required to execute this skill.

## 3. Body Authoring Guidelines
Write instructions using imperative, direct language optimized for local model comprehension:
1. **Role & Objective (2 sentences max):** Define the exact outcome of the skill.
2. **Prerequisites / Inputs:** List required variables, files, or context before starting.
3. **Step-by-Step Execution:** Use a numbered list. Keep each step atomic (one action per step).
4. **Guardrails & Edge Cases:** Explicitly state failure conditions, validation checks, and what *not* to do.
5. **Output Format:** Provide an exact skeleton or JSON/Markdown template for the final deliverable.

## 4. Token & Context Hygiene Rules
- **Keep `SKILL.md` under 300 lines.** If a workflow requires large reference tables, API docs, or boilerplate code, move them to `references/` and instruct the agent to read them only when needed.
- **No conversational filler.** Never include greetings, explanations of why best practices matter, or redundant summaries.
- **Deterministic logic belongs in code.** If a step requires math, regex parsing, or API formatting, instruct the skill to call a script in `scripts/` rather than having the LLM compute it in-context.

## 5. Execution Workflow
When asked to create a new skill:
1. Call `list_existing_skills` to ensure no duplicate or overlapping skill already exists.
2. Identify the exact trigger phrases, required tools, and output format from the user's request.
3. Draft the `SKILL.md` content following Sections 2–4.
4. Call `write_skill_file` to save the file to `skills/<skill-name>/SKILL.md`.
5. Confirm creation to the user with a brief summary of the trigger description and file path.
