<div align="center">
  <img src="assets/repoweave-logo.jpg" alt="RepoWeave Logo" width="420" />
  <h1>RepoWeave</h1>
  <p><strong>Learn a feature from any open-source Python repo. Weave it cleanly into your own.</strong></p>
  <p>
    Built for Python backends. Powered by smart context engineering.<br />
    No copy-pasting. No messy AI guesswork.
  </p>
  <p>
    <img src="https://img.shields.io/badge/PYTHON-BACKEND%20ONLY-38BDF8?style=flat-square&logo=python&logoColor=white" alt="Python Backend" />
    <img src="https://img.shields.io/badge/FOCUS-CONTEXT%20ENGINEERING-F97316?style=flat-square" alt="Context Engineering" />
    <img src="https://img.shields.io/badge/LOCAL--FIRST-OLLAMA-6E56CF?style=flat-square" alt="Local-First Ollama" />
    <img src="https://img.shields.io/badge/TESTS-475%20OFFLINE%20PASSED-2EA44F?style=flat-square" alt="475 Offline Tests Passed" />
    <img src="https://img.shields.io/badge/STATUS-IN%20PROGRESS-EAB308?style=flat-square" alt="In Progress" />
  </p>
  <p>
    <a href="#whats-the-problem">The Problem</a> &middot;
    <a href="#inspired-by-rea--aider">Inspiration</a> &middot;
    <a href="#the-solution">The Solution</a> &middot;
    <a href="#context-engineering-the-core">Context Engineering</a> &middot;
    <a href="#overview">Overview</a> &middot;
    <a href="#how-you-will-use-it-in-progress--tentative">CLI (Tentative)</a>
  </p>
</div>

---

## What's the Problem

When developers want to build a solid backend feature — like login, retries, or background queues — they usually look at how a great open-source project already built it.

Doing that manually is slow and painful:
- You dig through dozens of files just to understand **one feature**.
- Most of the code is tangled up with the other project's framework and old baggage.
- Most AI chat tools just grab random code chunks and spit out **generic snippets** that don't match how *your* project is structured.

So you end up spending days untangling code and rewriting it by hand anyway.

---

## Inspired by REA & Aider

RepoWeave borrows the best ideas from two standout open-source projects:

| Project | What Inspired RepoWeave |
| :--- | :--- |
| **[REA (`morluto/rea`)](https://github.com/morluto/rea)** | **Evidence-first reverse engineering.** Don't guess what code does — inspect it locally, trace real relationships, and hand the AI concrete proof instead of vague text. |
| **[Aider (`Aider-AI/aider`)](https://github.com/Aider-AI/aider)** | **Safe, terminal-first coding.** Work right inside your project, make small targeted edits on a safe Git branch, keep your unrelated work untouched, and let you undo cleanly anytime. |

In short: **REA** inspired how RepoWeave *understands* code. **Aider** inspired how RepoWeave *edits* your project safely.

---

## The Solution

Instead of copy-pasting files from another repo, RepoWeave **translates the idea** of a feature into code that fits *your* project:

```text
Reference Feature Logic  +  Your Project's Structure  =  Clean Native Code
```

1. **Pull out only what matters:** Finds the starting point of a feature (like `/login`) and follows its connections to collect only the code tied to it.
2. **Understand your project first:** Scans your codebase's real files, classes, packages, and naming habits — then double-checks every AI claim against your real code so it doesn't make things up.
3. **Strip away framework noise:** Rewrites the extracted feature into a simple blueprint: inputs, outputs, steps, and rules.
4. **Build a clear plan:** Tells you what to **reuse**, **extend**, **adapt**, or **create** so the feature fits naturally into your backend.

---

## Context Engineering (The Core)

> **This is the most important part of RepoWeave.**

Giving an AI *more* code doesn't make it smarter — it makes it **confused**. When prompts get huge and noisy, models forget early instructions, blend old and new facts together, and start hallucinating. Worse, if bad answers get saved to memory, they poison future sessions too.

RepoWeave solves this by carefully managing **every single token** the AI sees:

```text
What goes into the AI on each turn (strictly budgeted):
┌──────────────────────────────────────────────────────────┐
│ 1. Role & Rules          (always kept)                   │
│ 2. Your Preferences      (saved across chats, capped)    │
│ 3. Your Project Facts    (saved across chats, capped)    │
│ 4. Active Code Slice     (only the feature you picked)   │
│ 5. Rolling Summary       (compressed older turns)        │
│ 6. Recent Messages       (newest question always kept)   │
└──────────────────────────────────────────────────────────┘
```

In plain English, here is what RepoWeave does behind the scenes:
- **Never overflows the window:** Measures token usage before every call and protects your latest message so it never gets cut off.
- **Compresses before things get messy:** When a chat hits **80%** of its budget (or when you run `/compact`), older messages get folded into a short, structured note (goal, decisions, rules, files, tasks) — instead of a rambling paragraph.
- **Never summarizes the same turn twice:** A simple marker (*watermark*) tracks the last summarized message, so old raw messages are never re-read and your newest unanswered question stays untouched.
- **Remembers what matters across chats:** Separates lasting preferences (how you like to work) and lasting project rules (your database, architecture, patterns) from small talk and one-off bugs.
- **Checks code before trusting the AI:** Code structure, connections, and validation are handled deterministically in Python first — the AI only fills in the reasoning.

---

## Overview

```mermaid
flowchart LR
    A["Reference Repo + Feature"] --> B["Slice Only Relevant Code"]
    B --> C["Simple Blueprint & Logic"]
    D["Your Target Backend"] --> E["Scan & Verify Real Structure"]
    C --> F["Adaptation Plan (Reuse / Extend / Create)"]
    E --> F
    G["Context & Memory Engine"] -. "keeps prompts small & focused" .-> F
    F -. "in progress" .-> H["Write Code on Safe Branch"]
    H -. "in progress" .-> I["Test & Self-Fix Loop"]
```

*Solid lines are built today. Dotted lines are the next step to complete the first full release.*

---

## How You Will Use It *(In Progress / Tentative)*

The goal is a simple, terminal-first CLI you run right inside your backend project — no dashboards or complicated setup.

```bash
# 1. Weave a feature from a reference repo into your project
repoweave transpose <source-repo> --feature "/login" --target .

# 2. If you don't like the result, undo it cleanly in one step
repoweave undo
```

What the planned flow will look like:
1. Pick a reference Python repo (local folder or public GitHub repo) and name the feature you want.
2. RepoWeave extracts the feature, shows you the **blueprint** and **adaptation plan** before making changes.
3. It writes the adapted files onto a separate Git branch so your existing work stays completely safe.
4. It runs a quick syntax check and smoke test — and tries to fix small errors automatically before handing the branch back to you to review or undo.

> **Note:** The CLI commands above are **tentative and still in progress**. The underlying slicing, context engineering, memory, target scanning, logic extraction, and planning engines are already built and verified against real open-source Python codebases (including FastAPI, HTTPX, Starlette, Tenacity, RQ, and Celery — with **475 offline tests passing**).
