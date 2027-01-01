<div align="center">
  <img src="https://raw.githubusercontent.com/adityadebnath009/RepoWeave/main/assets/repoweave-logo.jpg" alt="RepoWeave Logo" width="380" />
  <h1>RepoWeave</h1>
  <p><strong>Learn a feature from any open-source Python repo. Weave it cleanly into your own.</strong></p>
  <p>
    A local-first, terminal-native repository weaver for Python backends.<br />
    Preview-first. Grounded in AST evidence. Powered by disciplined context engineering.
  </p>
  <p>
    <a href="https://aditya-fefc86ee.mintlify.site"><img src="https://img.shields.io/badge/DOCS-MINTLIFY-D86744?style=flat-square" alt="Documentation" /></a>
    <a href="https://pypi.org/project/repoweave-cli/"><img src="https://img.shields.io/pypi/v/repoweave-cli?style=flat-square&color=2EA44F&label=PyPI" alt="PyPI Version" /></a>
    <img src="https://img.shields.io/badge/PYTHON-3.12%2B%20BACKEND-38BDF8?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+ Backend" />
    <img src="https://img.shields.io/badge/FOCUS-CONTEXT%20ENGINEERING-D86744?style=flat-square" alt="Context Engineering" />
    <img src="https://img.shields.io/badge/LOCAL--FIRST-OLLAMA-6E56CF?style=flat-square" alt="Local-First Ollama" />
    <img src="https://img.shields.io/badge/SAFETY-PREVIEW--FIRST-00D4FF?style=flat-square" alt="Preview-First Safety" />
    <img src="https://img.shields.io/badge/LICENSE-MIT-lightgrey?style=flat-square" alt="MIT License" />
  </p>
  <p>
    <a href="https://aditya-fefc86ee.mintlify.site"><strong>Full Documentation &rarr;</strong></a> &middot;
    <a href="#the-problem">The Problem</a> &middot;
    <a href="#how-it-works">How It Works</a> &middot;
    <a href="#context-engineering">Context Engineering</a> &middot;
    <a href="#quick-installation">Quick Installation</a> &middot;
    <a href="#commands">Commands</a> &middot;
    <a href="#v2-roadmap">v2 Roadmap</a>
  </p>
</div>

<p align="center">
  <img src="https://raw.githubusercontent.com/adityadebnath009/RepoWeave/main/assets/repoweave-cli-demo.jpg" alt="RepoWeave v1.0.0 Terminal CLI" width="760" />
</p>

---

## The Problem

When engineers build production backend features — auth flows, retry policies, background queues — they study how battle-tested open-source projects solved them.

Doing that manually is slow and frustrating:
- You dig through dozens of files just to untangle **one feature**.
- Business logic is buried inside framework boilerplate and legacy baggage.
- Most "chat with your repo" tools chunk text with naive RAG and spit out **generic snippets** that ignore how *your* codebase is structured.

---

## The Solution

Instead of copy-pasting files from another repo, **RepoWeave** extracts a feature's vertical slice, learns your target backend's real structure, and generates **native, syntax-checked Python code + guided `SEARCH / REPLACE` edits** right inside your terminal — **without ever modifying your target repository**.

```text
Reference Feature Logic  +  Your Backend's Real Structure  =  Native Code & Guided Edits (Preview-First)
```

### Inspired by REA & Aider

| Project | What Inspired RepoWeave |
| :--- | :--- |
| **[REA (`morluto/rea`)](https://github.com/morluto/rea)** | **Evidence-first reverse engineering.** Inspect code deterministically, trace real AST relationships, and validate AI claims against concrete proof. |
| **[Aider (`Aider-AI/aider`)](https://github.com/Aider-AI/aider)** | **Terminal-first developer workflow.** Clear `SEARCH / REPLACE` edit blocks, lightweight local execution, and developer control over every change. |

---

## How It Works

RepoWeave uses a **hybrid architecture**: a deterministic workflow for known steps, paired with **two small, bounded agent loops** only where iteration or on-demand lookup genuinely helps.

```mermaid
flowchart LR
    subgraph Workflow["Deterministic Pipeline"]
        SRC["GitHub URL or\nLocal Reference Repo"] --> S["Slice & Mermaid Blueprint"]
        TGT["Target Python Backend"] --> P["Index · Profile · Validate"]
        S --> IR["IR Extraction"]
        P --> PL["Adaptation Plan\n(REUSE / EXTEND / ADAPT / CREATE)"]
        IR --> PL
    end

    subgraph Loop1["Agent Loop #1 (LangGraph StateGraph)"]
        PL --> SC["Scaffold Native Code\n& Proposed SEARCH/REPLACE"]
        SC --> V["Static Verify\ncompile() + AST Import Check"]
        V -- "fail (retry < 3)" --> SC
    end

    V -- "pass / done" --> OUT["Terminal Preview +\n.md Artifacts + Optional /export"]
    OUT -. "Agent Loop #2\nread_artifact · search_codebase" .-> CHAT["Interactive Follow-Up Chat"]
```

- **Deterministic Pipeline:** AST slicing (`repoweave/slicing/`), target indexing + hallucination validation (`repoweave/transposition/target_indexer.py`, `target_architect.py`, `profile_validator.py`), IR distillation (`ir_extractor.py`), and adaptation planning (`planner.py`).
- **Agent Loop #1 — Static Self-Repair (`repoweave/transposition/pipeline.py`):** Compiled LangGraph `StateGraph` loops `scaffold ↔ verify` up to 3 times. `verifier.py` runs `ast.parse()`, `compile()`, and external import checks against target/planned dependencies, feeding exact errors back so `scaffolder.py` regenerates **only the failed files**.
- **Agent Loop #2 — Read-Only Chat Tools (`repoweave/services/chat_tools.py`):** Follow-up chat binds two strictly read-only, conversation-scoped tools — `read_artifact(name, query)` and `search_codebase(query)` — capped at 3 rounds with graceful plain-text fallback for small local models.

---

## Context Engineering

> **More code does not make a model smarter — it makes it confused.**

RepoWeave budgets every token sent to the LLM so local 7B models stay fast, grounded, and accurate:

```text
Prompt Assembly (strictly budgeted):
┌──────────────────────────────────────────────────────────┐
│ 1. Role & Rules           (always kept)                  │
│ 2. User Preferences       (cross-session, capped)        │
│ 3. Project Facts          (cross-session, capped)        │
│ 4. Active Feature Slice   (compact summary + disk path)  │
│ 5. Rolling Summary        (watermarked older turns)      │
│ 6. Recent Messages        (newest question protected)    │
└──────────────────────────────────────────────────────────┘
```

- **Zero-overflow budgeting:** Measures tokens before every call and protects the active user turn.
- **80% auto-compaction & watermarking:** Compresses older turns into a structured operational ledger (never re-summarizing the same message twice).
- **Disk-offloaded artifacts (`~/.repoweave/artifacts/<session_id>/`):** Writes full `blueprint.md`, `adaptation_plan.md`, `transposition.md`, and `slice.json` outside the prompt window. Sessions survive CLI restarts by reloading `slice.json`, and the LLM fetches details on demand via `read_artifact`.
- **Cross-session hierarchical memory:** Separates durable user preferences and project conventions from ephemeral chat noise.

---

## Quick Installation

**Requires Python 3.12+.**

### Option 1: Install from PyPI with `pipx` (Recommended)
Isolates RepoWeave in its own environment so it works globally from any backend folder:
```bash
pipx install repoweave-cli
repoweave
```

### Option 2: Install with `pip`
```bash
pip install repoweave-cli
# Optional cloud / Postgres extras:
pip install "repoweave-cli[openai]"   # or gemini | groq | postgres | all
repoweave
```

### Option 3: Install from Source
```bash
git clone https://github.com/adityadebnath009/RepoWeave.git
cd RepoWeave
python3 -m venv venv
source venv/bin/activate
pip install -e .
repoweave
```

### Choose Your Model
- **Local-first default (no API key needed):** Run [Ollama](https://ollama.com) with `ollama pull qwen2.5:7b` and launch `repoweave`.
- **Switch providers anytime inside the CLI** (hidden `getpass` key prompt, saved to `~/.repoweave/config.json` with `0o600` permissions):
  ```text
  ❯ /provider openai gpt-4o-mini
  ```
- **Or configure via `.env`:**
  ```env
  LLM_PROVIDER=ollama          # ollama | openai | gemini | groq
  MODEL=qwen2.5:7b
  OLLAMA_BASE_URL=http://127.0.0.1:11434/v1
  ```

### First 60-Second Demo
```text
❯ /deconstruct https://github.com/jd/tenacity retry
❯ /transpose /path/to/your_backend
❯ /export ./repoweave_out/retry
```

Useful launch flags (`repoweave` or `python -m repoweave.cli`):
- `--conversation-id <id>` — resume a previous session (reloads `slice.json` from disk).
- `--artifacts-dir <path>` — override `~/.repoweave/artifacts/`.
- `--verbose` — print structured JSON logs to `stderr` instead of `~/.repoweave/logs/repoweave.log`.

---

## Commands

Press **`Tab`** to autocomplete slash commands and local folder paths.

| Command | Description |
| :--- | :--- |
| `/deconstruct <repo\|url> <query>` | Extract vertical slice, Mermaid blueprint, `blueprint.md`, and `slice.json` (local path or public GitHub URL) |
| `/transpose <target_repo>` | Run Phase 7A–7D LangGraph pipeline (plan, synthesize, verify & repair) and preview results |
| `/export <output_dir>` | Write `CREATE`/`ADAPT` modules, generated smoke test, and `APPLY_GUIDE.md` to an isolated folder |
| `/provider [name] [model]` | Inspect or switch LLM provider (`ollama`, `openai`, `gemini`, `groq`) with hidden API key prompt |
| `/artifacts` | List all saved `.md` / `.json` artifacts for the current session |
| `/compact` | Manually compress older conversation turns into a versioned summary |
| `/help` | Show available commands |
| `/exit` \| `/quit` | Quit RepoWeave |

### Safety Guarantees
- **Safe zero-Git GitHub ingestion:** `/deconstruct https://github.com/owner/repo <query>` streams public tarballs from `codeload.github.com` into `~/.repoweave/cache/sources/` (no Git CLI needed), with `main → master` fallback, 50 MB download cap, 150 MB / 10,000-file bomb guards, and Tar-Slip/symlink blocking.
- **Read-only source & target repos:** RepoWeave never modifies your reference or target codebase.
- **Guided edits only:** `EXTEND` changes are displayed as copy-ready proposed `SEARCH / REPLACE` blocks for human review.
- **Export isolation:** `/export` refuses to write inside `target_repo` and blocks path-traversal entries.
- **Safe provider switching:** `/provider` prompts for API keys via hidden `getpass` input, rejects inline keys, never logs secrets, and writes `~/.repoweave/config.json` atomically with `0o600` owner-only permissions.
- **Clean terminal UI:** Structured JSON logs route to `~/.repoweave/logs/repoweave.log` by default so the Rich spinner stays spotless.

---

## Testing

All core pipelines, slicing, verification, LangGraph self-repair, artifact storage, read-only tools, exporter safety, and CLI flows have offline tests (mocked LLM — no network or GPU required):

```bash
# Run the v1 provider, GitHub ingestion, transposition, artifact, tool, exporter & CLI suite (49 tests)
python -m pytest repoweave/test/test_provider_config.py repoweave/test/test_github_source.py repoweave/test/test_scaffolder.py repoweave/test/test_exporter.py repoweave/test/test_cli_e2e.py -v
```

*(Repo-wide suite also includes AST slicing, call-graph, blueprint, target indexing/validation, IR extraction, adaptation planning, and real-repo fixture tests — with **733+** offline tests passing in addition to the 49 new v1 tests.)*

---

## v2 Roadmap

Intentionally scoped out of v1 to keep the release clean, reliable, and safe:

- Automated in-place `SEARCH / REPLACE` file patching, isolated Git branch creation, and atomic `/undo`.
- Scratch Git worktree execution for running generated `pytest` smoke tests and target regression suites.
- Advanced context engineering (dynamic/elastic memory budgeting, hierarchical chapter-tree summaries, temporal memory decay).
- Optional local web visualizer (`--ui`).

---

<p align="center">
  Made by <strong>adityadebnath009</strong>
</p>
