"""
cli.py - Claude-Code-style Interactive Terminal Chat CLI for RepoWeave (v1).

Run with:
    python -m app.cli
    python -m app.cli --conversation-id my-session

Install Rich for full terminal UI (colors, markdown, spinners, mascot):
    pip install rich
"""

from __future__ import annotations

import argparse
import getpass
import logging
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

try:
    import readline

    READLINE_AVAILABLE = True
except ImportError:
    READLINE_AVAILABLE = False

from repoweave import __version__
from repoweave.config import settings
from repoweave.inference.factory import LLMError
from repoweave.inference.llm_client import LLMClient
from repoweave.repositories.in_memory import InMemoryConversationRepository
from repoweave.schemas.chat import ChatRequest
from repoweave.services.artifact_store import ArtifactStore
from repoweave.services.conversation_service import ConversationService
from repoweave.services.provider_config import (
    DEFAULT_CONFIG_PATH,
    PROVIDERS,
    apply_provider_settings,
    format_provider_status,
    hot_swap_service_clients,
    load_provider_config,
    reset_provider_config,
    save_provider_config,
)

try:
    from rich import box
    from rich.console import Console, Group
    from rich.markdown import Markdown
    from rich.panel import Panel
    from rich.rule import Rule
    from rich.table import Table
    from rich.text import Text

    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False

# Terracotta & cyan palette matching assets/repoweave-logo.jpg
BRAND_ORANGE = "#D86744"
BRAND_LIGHT = "#E88B6A"
BRAND_DARK = "#9E442A"
BRAND_CYAN = "#00D4FF"
BRAND_MUTED = "grey62"

HELP_ROWS: list[tuple[str, str]] = [
    ("/deconstruct <repo|url> <query>", "Extract slice & blueprint (local or GitHub URL)"),
    ("/transpose <target_repo>", "Plan, synthesize, verify & repair (LangGraph)"),
    ("/export <output_dir>", "Save CREATE/ADAPT files + APPLY_GUIDE.md"),
    ("/provider [name] [model]", "Inspect or switch LLM provider & API key"),
    ("/artifacts", "Show saved .md / .json session artifacts"),
    ("/compact", "Compress older conversation turns"),
    ("/clear", "Clear the terminal screen"),
    ("/help", "Show this command list"),
    ("/exit | /quit", "Quit RepoWeave"),
]

SLASH_COMMANDS: tuple[str, ...] = (
    "/deconstruct",
    "/transpose",
    "/export",
    "/provider",
    "/artifacts",
    "/compact",
    "/clear",
    "/help",
    "/exit",
    "/quit",
)

PATH_COMMANDS: tuple[str, ...] = ("/deconstruct", "/transpose", "/export")
PROVIDER_ARG_OPTIONS: tuple[str, ...] = (*PROVIDERS.keys(), "reset")


def _complete_candidates(text: str, line_buffer: str, begidx: int) -> list[str]:
    """Returns Tab-completion candidates for slash commands, providers, and local paths."""
    stripped_before = line_buffer[:begidx].lstrip()

    # First token: autocomplete slash commands
    if not stripped_before:
        matches = [cmd for cmd in SLASH_COMMANDS if cmd.startswith(text)]
        # Add trailing space for unambiguous command with arguments
        return [f"{m} " if m in PATH_COMMANDS and len(matches) == 1 else m for m in matches]

    before_tokens = stripped_before.split()
    first_word = before_tokens[0].lower()

    # Provider argument after /provider
    if first_word == "/provider" and len(before_tokens) == 1:
        return [opt for opt in PROVIDER_ARG_OPTIONS if opt.startswith(text.lower())]

    # Path argument after /deconstruct, /transpose, or /export
    if first_word in PATH_COMMANDS and len(before_tokens) == 1:
        expanded = Path(text).expanduser()
        if text.endswith("/"):
            search_dir, prefix = expanded, ""
        else:
            search_dir = expanded.parent if text else Path(".")
            prefix = expanded.name

        if not search_dir.is_dir():
            return []

        results: list[str] = []
        base_prefix = text[: len(text) - len(prefix)] if prefix else text
        try:
            for entry in sorted(search_dir.iterdir(), key=lambda p: p.name.lower()):
                if entry.name.startswith(".") and not prefix.startswith("."):
                    continue
                if entry.name.startswith(prefix):
                    suffix = "/" if entry.is_dir() else ""
                    results.append(f"{base_prefix}{entry.name}{suffix}")
        except OSError:
            return []
        return results

    return []


def _setup_readline_completion() -> None:
    """Enables Tab autocomplete for slash commands and paths (macOS libedit + GNU readline)."""
    if not READLINE_AVAILABLE:
        return

    def _completer(text: str, state: int) -> str | None:
        line_buffer = readline.get_line_buffer()
        begidx = readline.get_begidx()
        matches = _complete_candidates(text, line_buffer, begidx)
        return matches[state] if state < len(matches) else None

    # Keep '/' and '-' inside a single token so '/dec' and 'dir/sub' complete cleanly
    readline.set_completer_delims(" \t\n")
    readline.set_completer(_completer)
    if "libedit" in (readline.__doc__ or ""):
        readline.parse_and_bind("bind ^I rl_complete")
    else:
        readline.parse_and_bind("tab: complete")

HELP_TEXT = "Available commands:\n" + "\n".join(
    f"  {cmd:<30} {desc}" for cmd, desc in HELP_ROWS
)


def _build_wordmark_text() -> Text:
    """Compact pixelated 'REPO / WEAVE' wordmark with a subtle cyan weave thread."""
    font = {
        "R": ["████.", "█...█", "████.", "█..█.", "█...█"],
        "E": ["█████", "█....", "████.", "█....", "█████"],
        "P": ["████.", "█...█", "████.", "█....", "█...."],
        "O": [".███.", "█...█", "█...█", "█...█", ".███."],
        "W": ["█...█", "█...█", "█.█.█", "██.██", "█...█"],
        "A": [".███.", "█...█", "█████", "█...█", "█...█"],
        "V": ["█...█", "█...█", "█...█", ".█.█.", "..█.."],
    }

    def _to_bitmap(word: str, pad_left: int = 0) -> list[str]:
        prefix = "." * pad_left
        rows = [prefix + ".".join(font[ch][r] for ch in word) for r in range(5)]
        rows.append("." * len(rows[0]))
        return rows

    # Width: WEAVE = 5*5+4 = 29 cols; center REPO (23 cols) with 3 leading dots
    repo_rows = _to_bitmap("REPO", pad_left=3)
    weave_rows = _to_bitmap("WEAVE", pad_left=0)

    # Cyan weave thread coordinates (row_index, col_index) across REPO and WEAVE
    repo_thread = {(2, 7), (2, 8), (2, 9), (2, 13), (2, 14), (2, 15), (3, 16), (4, 17)}
    weave_thread = {(0, 16), (1, 15), (2, 12), (2, 13), (2, 14), (2, 7), (2, 8), (2, 9), (3, 5), (3, 6)}

    def _render_block(rows: list[str], thread: set[tuple[int, int]], target: Text) -> None:
        for r in range(0, len(rows), 2):
            top_row, bot_row = rows[r], rows[r + 1]
            for c, (t, b) in enumerate(zip(top_row, bot_row, strict=True)):
                top_on, bot_on = t == "█", b == "█"
                top_col = BRAND_CYAN if (r, c) in thread else BRAND_ORANGE
                bot_col = BRAND_CYAN if (r + 1, c) in thread else BRAND_ORANGE
                if not top_on and not bot_on:
                    target.append(" ")
                elif top_on and bot_on:
                    if top_col == bot_col:
                        target.append("█", style=top_col)
                    else:
                        target.append("▀", style=f"{top_col} on {bot_col}")
                elif top_on:
                    target.append("▀", style=top_col)
                else:
                    target.append("▄", style=bot_col)
            target.append("\n")

    text = Text()
    _render_block(repo_rows, repo_thread, text)
    _render_block(weave_rows, weave_thread, text)
    # Remove trailing newline so Table cell aligns tightly
    text.rstrip()
    return text


def _short_cwd() -> str:
    cwd = Path.cwd()
    home = Path.home()
    try:
        return f"~/{cwd.relative_to(home)}"
    except ValueError:
        return str(cwd)


def _short_path(path: Path) -> str:
    home = Path.home()
    try:
        return f"~/{path.relative_to(home)}"
    except ValueError:
        return str(path)


def _configure_cli_logging(verbose: bool = False) -> Path | None:
    """
    Prevents structured JSON logs from colliding with the Rich spinner by routing
    app.* log records to ~/.repoweave/logs/repoweave.log unless --verbose is set.
    """
    if verbose:
        return None

    log_dir = Path.home() / ".repoweave" / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "repoweave.log"
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(logging.Formatter("%(message)s"))
    except OSError:
        log_file = None
        file_handler = None

    # Detach stderr StreamHandlers on already-created app.* loggers and swap to file
    for name, obj in list(logging.root.manager.loggerDict.items()):
        if not name.startswith("repoweave") or not isinstance(obj, logging.Logger):
            continue
        for handler in list(obj.handlers):
            if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler):
                obj.removeHandler(handler)
        if file_handler is not None and file_handler not in obj.handlers:
            obj.addHandler(file_handler)

    return log_file


def _render_rich_header(console: Console, conversation_id: str, artifacts_dir: Path) -> None:
    """Prints the Claude-Code-style top-left RepoWeave welcome box."""
    wordmark = _build_wordmark_text()

    info = Text()
    info.append("Terminal Repository Weaver\n", style="bold white")
    info.append("made by ", style="dim")
    info.append("adityadebnath009\n", style=f"bold {BRAND_LIGHT}")
    info.append(f"{settings.llm_provider}", style=f"bold {BRAND_CYAN}")
    info.append(f" · {settings.model_name}\n", style=BRAND_MUTED)
    info.append(f"{_short_cwd()}\n", style=BRAND_MUTED)
    info.append(f"session {conversation_id} · preview-first\n", style="dim")
    info.append(f"artifacts {_short_path(artifacts_dir)}\n", style="dim")
    info.append("Type ", style="dim")
    info.append("/help", style=f"bold {BRAND_LIGHT}")
    info.append(" · ", style="dim")
    info.append("Tab", style=f"bold {BRAND_CYAN}")
    info.append(" to autocomplete · ", style="dim")
    info.append("/exit", style=f"bold {BRAND_LIGHT}")

    layout = Table.grid(padding=(0, 3))
    layout.add_column(vertical="middle")
    layout.add_column(vertical="middle")
    layout.add_row(wordmark, info)

    title = Text()
    title.append(">_ ", style=f"bold {BRAND_CYAN}")
    title.append("RepoWeave ", style=f"bold {BRAND_ORANGE}")
    title.append(f"v{__version__}", style=BRAND_MUTED)

    panel = Panel(
        layout,
        title=title,
        title_align="left",
        border_style=BRAND_ORANGE,
        box=box.ROUNDED,
        padding=(1, 2),
        expand=False,
    )
    console.print()
    console.print(panel)
    console.print()


def _render_rich_help(console: Console) -> None:
    table = Table(
        box=box.SIMPLE,
        show_header=True,
        header_style=f"bold {BRAND_LIGHT}",
        padding=(0, 2),
    )
    table.add_column("Command", style=f"bold {BRAND_CYAN}", no_wrap=True)
    table.add_column("Description", style="white")
    for cmd, desc in HELP_ROWS:
        table.add_row(cmd, desc)
    console.print(
        Panel(
            table,
            title=f"[bold {BRAND_ORANGE}]Commands[/]",
            title_align="left",
            border_style=BRAND_MUTED,
            box=box.ROUNDED,
            expand=False,
        )
    )


def _render_rich_artifacts(console: Console, artifacts: dict[str, str]) -> None:
    if not artifacts:
        console.print(f"[{BRAND_MUTED}]No artifacts saved for this session yet.[/]")
        return
    table = Table(box=box.SIMPLE, show_header=True, header_style=f"bold {BRAND_LIGHT}")
    table.add_column("Artifact", style=f"bold {BRAND_CYAN}", no_wrap=True)
    table.add_column("Path", style="white")
    for name, path in artifacts.items():
        table.add_row(name, path)
    console.print(
        Panel(
            table,
            title=f"[bold {BRAND_ORANGE}]Saved Artifacts[/]",
            title_align="left",
            border_style=BRAND_MUTED,
            box=box.ROUNDED,
            expand=False,
        )
    )


def _status_label(text: str) -> str:
    lower = text.lower()
    if lower.startswith("/deconstruct"):
        return f"[{BRAND_CYAN}]Slicing repository & building blueprint...[/]"
    if lower.startswith("/transpose"):
        return f"[{BRAND_ORANGE}]Weaving feature (plan → scaffold → verify)...[/]"
    if lower.startswith("/export"):
        return f"[{BRAND_CYAN}]Exporting bundle safely...[/]"
    if lower.startswith("/compact"):
        return f"[{BRAND_LIGHT}]Compacting conversation history...[/]"
    return f"[{BRAND_ORANGE}]Thinking...[/]"


def _render_plain_header(output_fn: Callable[[str], None], conversation_id: str, artifacts_dir: Path) -> None:
    output_fn(f">_ RepoWeave v{__version__} — Terminal Repository Weaver")
    output_fn("Made by : adityadebnath009")
    output_fn(f"Provider: {settings.llm_provider} | Model: {settings.model_name}")
    output_fn(f"Session : {conversation_id} | {_short_cwd()}")
    output_fn(f"Artifact: {_short_path(artifacts_dir)} | preview-first")
    output_fn("Type /help for commands · Tab to autocomplete · /exit to quit\n")


def build_default_service(artifact_store: ArtifactStore | None = None) -> ConversationService:
    """Builds a local-first ConversationService backed by in-memory history + ArtifactStore."""
    repo = InMemoryConversationRepository()
    client = LLMClient(settings=settings, temperature=0.0)
    store = artifact_store or ArtifactStore()
    return ConversationService(
        conversation_repository=repo,
        inference_client=client,
        artifact_store=store,
    )


def _handle_provider_command(
    text: str,
    service: ConversationService,
    secret_input_fn: Callable[[str], str],
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> str:
    """
    Handles /provider entirely inside the CLI layer so secrets never enter
    chat history, compaction summaries, or memory extraction.
    """
    parts = text.split()
    if len(parts) == 1:
        return format_provider_status(settings)

    if len(parts) == 2 and parts[1].lower() == "reset":
        removed = reset_provider_config(config_path)
        if removed:
            return f"Cleared saved provider config ({_short_path(config_path)}). Restart to use .env defaults."
        return "No saved provider config to clear."

    if len(parts) > 3:
        return (
            "Rejected: do NOT pass API keys inline in `/provider`.\n"
            "Use `/provider <name> [model]` and enter your key at the hidden prompt.\n"
            "If you pasted a real key, consider rotating it."
        )

    provider = parts[1].strip().lower()
    model_arg = parts[2].strip() if len(parts) == 3 else None
    spec = PROVIDERS.get(provider)
    if spec is None:
        valid = ", ".join(PROVIDERS)
        return f"Unsupported provider '{provider}'. Valid providers: {valid}"

    saved = load_provider_config(config_path)
    saved_keys = dict(saved.get("keys", {})) if isinstance(saved.get("keys"), dict) else {}

    api_key: str | None = None
    if spec.requires_key and spec.key_attr:
        has_existing = bool(getattr(settings, spec.key_attr, None) or saved_keys.get(provider))
        prompt = (
            f"API key for {provider} (hidden, press Enter to reuse saved key): "
            if has_existing
            else f"API key for {provider} (hidden): "
        )
        entered = secret_input_fn(prompt).strip()
        if entered:
            api_key = entered
        elif not getattr(settings, spec.key_attr, None) and saved_keys.get(provider):
            api_key = str(saved_keys[provider])

    try:
        apply_provider_settings(
            settings,
            provider=provider,
            model_name=model_arg,
            api_key=api_key,
        )
        hot_swap_service_clients(service, settings)
    except (ValueError, LLMError) as exc:
        return f"Failed to switch provider: {exc}"

    # Preserve other providers' saved keys when switching (e.g. openai -> ollama -> openai)
    if api_key and spec.requires_key:
        saved_keys[provider] = api_key
    new_config: dict[str, object] = {
        "provider": settings.llm_provider,
        "model": settings.model_name,
        "keys": saved_keys,
    }
    save_provider_config(new_config, config_path=config_path)
    return f"Connected: {settings.llm_provider} / {settings.model_name} (saved to {_short_path(config_path)})"


def run_repl(
    service: ConversationService,
    conversation_id: str,
    user_id: str = "default_user",
    input_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] | None = None,
    secret_input_fn: Callable[[str], str] = getpass.getpass,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> None:
    """Runs the interactive Claude-Code-style terminal chat loop."""
    use_rich = RICH_AVAILABLE and input_fn is None and output_fn is None
    console = Console() if use_rich else None
    read_input = input_fn or input
    emit = output_fn or print

    if input_fn is None and output_fn is None:
        _setup_readline_completion()

    artifacts_dir = service.artifact_store.base_dir / conversation_id
    if use_rich and console is not None:
        _render_rich_header(console, conversation_id, artifacts_dir)
    else:
        _render_plain_header(emit, conversation_id, artifacts_dir)

    while True:
        try:
            # Plain prompt string keeps readline/libedit cursor math accurate during Tab completion
            raw = read_input("❯ ")
        except (EOFError, KeyboardInterrupt):
            if use_rich and console is not None:
                console.print(f"\n[{BRAND_MUTED}]Exiting RepoWeave.[/]")
            else:
                emit("\nExiting RepoWeave.")
            break

        text = raw.strip()
        if not text:
            continue

        lower = text.lower()
        if lower in {"/exit", "/quit", "exit", "quit"}:
            if use_rich and console is not None:
                console.print(f"[{BRAND_MUTED}]Goodbye.[/]")
            else:
                emit("Goodbye.")
            break

        if lower in {"/clear", "clear"}:
            if use_rich and console is not None:
                console.clear()
                _render_rich_header(console, conversation_id, artifacts_dir)
            else:
                emit("\033[2J\033[H")
            continue

        if lower == "/help":
            if use_rich and console is not None:
                _render_rich_help(console)
            else:
                emit(HELP_TEXT)
            continue

        if lower == "/provider" or lower.startswith("/provider "):
            msg = _handle_provider_command(
                text=text,
                service=service,
                secret_input_fn=secret_input_fn,
                config_path=config_path,
            )
            if use_rich and console is not None:
                console.print(f"\n{msg}\n")
            else:
                emit(msg)
            continue

        if lower == "/artifacts":
            artifacts = service.artifact_store.list_artifacts(conversation_id)
            if use_rich and console is not None:
                _render_rich_artifacts(console, artifacts)
            elif not artifacts:
                emit("No artifacts saved for this session yet.")
            else:
                emit("Saved artifacts:")
                for name, path in artifacts.items():
                    emit(f"  - {name}: {path}")
            continue

        try:
            req = ChatRequest(
                conversation_id=conversation_id,
                user_id=user_id,
                message=text,
            )
            if use_rich and console is not None:
                with console.status(_status_label(text), spinner="dots", spinner_style=BRAND_ORANGE):
                    response = service.process_chat_request(req)
                console.print()
                header = Text("● RepoWeave", style=f"bold {BRAND_ORANGE}")
                console.print(Group(header, Markdown(response.message)))
                console.print(Rule(style="grey23"))
            else:
                response = service.process_chat_request(req)
                emit(f"\nrepoweave>\n{response.message}\n")
        except Exception as exc:
            if use_rich and console is not None:
                console.print(f"\n[bold red]✗ error:[/] {exc}\n")
            else:
                emit(f"\n[error] {exc}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RepoWeave interactive terminal chat CLI")
    parser.add_argument(
        "--conversation-id",
        default=None,
        help="Optional session ID to resume a previous session's saved slice artifacts.",
    )
    parser.add_argument(
        "--user-id",
        default="default_user",
        help="User identifier for the session (default: default_user).",
    )
    parser.add_argument(
        "--artifacts-dir",
        default=None,
        help="Optional custom directory for disk-offloaded session artifacts.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print structured JSON logs to stderr instead of ~/.repoweave/logs/repoweave.log.",
    )
    args = parser.parse_args(argv)

    conv_id = args.conversation_id or f"rw-{uuid.uuid4().hex[:8]}"
    saved = load_provider_config()
    if saved.get("provider"):
        saved_provider = str(saved["provider"])
        saved_keys = saved.get("keys", {}) if isinstance(saved.get("keys"), dict) else {}
        saved_key = saved_keys.get(saved_provider)
        try:
            apply_provider_settings(
                settings,
                provider=saved_provider,
                model_name=str(saved["model"]) if saved.get("model") else None,
                api_key=str(saved_key) if saved_key else None,
            )
        except (ValueError, LLMError) as exc:
            print(f"[warning] Ignoring saved provider config: {exc}", file=sys.stderr)

    store = ArtifactStore(args.artifacts_dir) if args.artifacts_dir else ArtifactStore()
    service = build_default_service(artifact_store=store)
    _configure_cli_logging(verbose=args.verbose)
    run_repl(service=service, conversation_id=conv_id, user_id=args.user_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
