"""CLI entry point: `python -m agentic_workflow run "task"` etc."""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

# Windows consoles default to cp1252, which cannot encode characters used in
# user tasks (e.g. "≤", "→"). Force UTF-8 so rich/logging never crash with a
# UnicodeEncodeError while printing task text.
for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - best effort, never break startup
            pass

from . import __version__
from .config import Settings, get_settings
from .github_client import GitHubClient
from .gitlab_client import GitLabClient
from .orchestrator import (
    LABEL_BLOCKED,
    LABEL_DONE,
    LABEL_IN_PROGRESS,
    LABEL_TODO,
    Orchestrator,
)
from .reviewer import Reviewer
from .worker import Worker

app = typer.Typer(help="Orchestrate multiple AI agents via OpenRouter and GitLab or GitHub tickets.")
console = Console()

logger = logging.getLogger(__name__)

_logging_configured = False


def _configure_logging(verbose: bool) -> None:
    global _logging_configured
    if _logging_configured and not verbose:
        return
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    _logging_configured = True


def _settings_or_exit(verbose: bool = False) -> Settings:
    _configure_logging(verbose)
    settings = get_settings()
    try:
        settings.validate()
    except RuntimeError as exc:
        console.print(f"[bold red]Configuration error:[/bold red] {exc}", style="bold red")
        raise typer.Exit(code=1) from None
    return settings


def _git_client(settings: Settings):
    """Return the configured Git provider client (GitHub or GitLab)."""
    if settings.git_provider == "github":
        return GitHubClient(settings.github_url, settings.github_token, settings.github_repo)
    return GitLabClient(settings.gitlab_url, settings.gitlab_token, settings.gitlab_project)


@app.command()
def run(
    task: str = typer.Argument(..., help="Main task for the orchestrator to decompose."),
    context: Optional[str] = typer.Option(None, "--context", "-c", help="Optional extra context."),
    num_workers: Optional[int] = typer.Option(None, "--workers", "-w", help="Override NUM_WORKERS."),
    force_new: bool = typer.Option(False, "--force-new", help="Override FORCE_NEW."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Run the full workflow: orchestrator creates tickets; then run one processing pass."""
    settings = _settings_or_exit(verbose)
    if num_workers is not None:
        settings = Settings(**{**settings.__dict__, "num_workers": num_workers})
    if force_new:
        settings = Settings(**{**settings.__dict__, "force_new": True})

    orchestrator = Orchestrator(settings, _git_client(settings))
    console.print(f"[bold cyan]Orchestrating task:[/bold cyan] {task}")
    try:
        created = asyncio.run(orchestrator.run(task, context))
    except Exception as exc:  # noqa: BLE001 - never fail silently
        logger.exception("Orchestration failed")
        console.print(f"[bold red]Orchestration failed:[/bold red] {exc}")
        raise typer.Exit(code=1) from None
    console.print(f"[bold green]Created {len(created)} tickets.[/bold green]")
    _print_tickets(created)


@app.command()
def go(
    task: str = typer.Argument(..., help="Main task for the orchestrator to decompose."),
    context: Optional[str] = typer.Option(None, "--context", "-c", help="Optional extra context."),
    num_workers: Optional[int] = typer.Option(None, "--workers", "-w", help="Override NUM_WORKERS."),
    force_new: bool = typer.Option(False, "--force-new", help="Override FORCE_NEW."),
    poll_interval: Optional[int] = typer.Option(None, "--poll-interval", help="Override POLL_INTERVAL_SECONDS."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """One-command workflow: orchestrate, run all workers, review MRs/PRs, print summary."""
    settings = _settings_or_exit(verbose)
    if num_workers is not None:
        settings = Settings(**{**settings.__dict__, "num_workers": num_workers})
    if force_new:
        settings = Settings(**{**settings.__dict__, "force_new": True})
    if poll_interval is not None:
        settings = Settings(**{**settings.__dict__, "poll_interval_seconds": poll_interval})

    git_client = _git_client(settings)
    orchestrator = Orchestrator(settings, git_client)
    console.print(f"[bold cyan]Orchestrating task:[/bold cyan] {task}")
    try:
        created = asyncio.run(orchestrator.run(task, context))
    except Exception as exc:  # noqa: BLE001 - never fail silently
        logger.exception("Orchestration failed")
        console.print(f"[bold red]Orchestration failed:[/bold red] {exc}")
        raise typer.Exit(code=1) from None
    console.print(f"[bold green]Created {len(created)} tickets.[/bold green]")
    _print_tickets(created)

    # Run all workers concurrently until all tickets are done/blocked.
    names = [f"worker-{i}" for i in range(1, settings.num_workers + 1)]
    console.print(f"[bold cyan]Starting {len(names)} workers:[/bold cyan] {', '.join(names)}")
    workers_list = [Worker(name, settings, git_client) for name in names]

    async def _run_until_done() -> None:
        # Initial delay to let GitHub index the newly created tickets.
        # GitHub's label-based search is eventually consistent, so we
        # need a generous wait before the first poll.
        await asyncio.sleep(settings.poll_interval_seconds)

        # Track consecutive empty polls to avoid exiting too early.
        empty_polls = 0
        max_empty_polls = 3

        while True:
            # Run one pass for each worker, tolerating transient failures.
            await asyncio.gather(
                *[_safe_run_once(w) for w in workers_list]
            )

            # Check if any tickets remain in todo/in_progress.
            open_issues = await git_client.list_issues(state="opened")
            remaining = [
                i for i in open_issues
                if LABEL_TODO in (i.get("labels") or [])
                or LABEL_IN_PROGRESS in (i.get("labels") or [])
            ]
            if not remaining:
                empty_polls += 1
                if empty_polls >= max_empty_polls:
                    logger.info("No remaining tickets after %d polls — done.", empty_polls)
                    return
                logger.info(
                    "No tickets found yet (poll %d/%d) — waiting for GitHub consistency...",
                    empty_polls, max_empty_polls,
                )
            else:
                empty_polls = 0  # Reset — tickets exist.

            await asyncio.sleep(settings.poll_interval_seconds)

    async def _safe_run_once(worker: Worker) -> None:
        try:
            await worker.run_once()
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            logger.warning("Worker '%s' pass failed: %s", worker.name, exc)

    try:
        asyncio.run(_run_until_done())
    except KeyboardInterrupt:
        console.print("\n[yellow]Stopping workers...[/yellow]")
        raise typer.Exit(code=1) from None

    # Review all open MRs/PRs.
    console.print("[bold cyan]Reviewing merge requests...[/bold cyan]")
    reviewer = Reviewer(settings, git_client)
    outcomes = asyncio.run(reviewer.review_all())
    _print_reviews(outcomes)


@app.command()
def agent(
    name: str = typer.Option("worker-1", "--name", "-n", help="Worker name (label suffix)."),
    one_shot: bool = typer.Option(False, "--once", help="Do a single poll pass, then exit."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Run a single worker agent (polls its assigned tickets)."""
    settings = _settings_or_exit(verbose)
    worker = Worker(name, settings, _git_client(settings))
    console.print(f"[bold cyan]Starting worker[/bold cyan] [bold]{name}[/bold]")
    asyncio.run(worker.run_forever(one_shot=one_shot))


@app.command()
def daemon(
    workers: Optional[int] = typer.Option(None, "--workers", "-w", help="Override NUM_WORKERS."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Run all worker agents concurrently until interrupted (Ctrl+C)."""
    settings = _settings_or_exit(verbose)
    if workers is not None:
        settings = Settings(**{**settings.__dict__, "num_workers": workers})
    names = [f"worker-{i}" for i in range(1, settings.num_workers + 1)]
    console.print(f"[bold cyan]Starting {len(names)} workers:[/bold cyan] {', '.join(names)}")
    workers_list = [Worker(name, settings, _git_client(settings)) for name in names]

    async def _run_all() -> None:
        await asyncio.gather(*[w.run_forever() for w in workers_list])

    try:
        asyncio.run(_run_all())
    except KeyboardInterrupt:
        console.print("\n[yellow]Stopping workers...[/yellow]")


@app.command()
def review(
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Review all open merge requests (accept/decline) and print outcomes."""
    settings = _settings_or_exit(verbose)
    reviewer = Reviewer(settings, _git_client(settings))
    outcomes = asyncio.run(reviewer.review_all())
    _print_reviews(outcomes)


@app.command()
def status(
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Show a table of all open tickets and their states."""
    settings = _settings_or_exit(verbose)
    git_client = _git_client(settings)
    issues = asyncio.run(git_client.list_issues(state="all"))

    if not issues:
        console.print("[yellow]No issues found in this project.[/yellow]")
        return

    project_name = settings.github_repo if settings.git_provider == "github" else settings.gitlab_project
    table = Table(title=f"Issues in {project_name}")
    table.add_column("IID", style="bold")
    table.add_column("Title")
    table.add_column("State", style="cyan")
    table.add_column("Labels", style="magenta")

    for issue in issues:
        iid = issue.get("iid")
        title = issue.get("title", "")
        state = issue.get("state", "")
        labels = ", ".join(issue.get("labels") or [])
        # Color the state cell.
        if state == "opened":
            state_txt = Text(state, style="green")
        elif state == "closed":
            state_txt = Text(state, style="dim")
        else:
            state_txt = Text(state, style="yellow")
        table.add_row(str(iid), title, state_txt, labels)

    console.print(table)


@app.command()
def version() -> None:
    """Print the package version."""
    console.print(f"agentic-workflow v{__version__}")


def _print_tickets(issues: list[dict]) -> None:
    for issue in issues:
        labels = ", ".join(issue.get("labels") or [])
        console.print(f"  #{issue['iid']} [bold]{issue['title']}[/bold]  [magenta]{labels}[/magenta]")


def _print_reviews(outcomes: list[dict]) -> None:
    if not outcomes:
        console.print("[yellow]No open merge requests to review.[/yellow]")
        return
    table = Table(title="Merge request reviews")
    table.add_column("MR", style="bold")
    table.add_column("Title")
    table.add_column("Verdict", style="cyan")
    table.add_column("Result", style="magenta")
    table.add_column("Feedback")

    for outcome in outcomes:
        mr_iid = outcome.get("mr_iid")
        title = outcome.get("title", "")
        verdict = outcome.get("verdict", "")
        result = outcome.get("result", "")
        feedback = outcome.get("feedback", "")

        if result == "merged":
            result_txt = Text(result, style="green")
        elif result == "declined":
            result_txt = Text(result, style="red")
        else:
            result_txt = Text(result, style="yellow")

        table.add_row(f"!{mr_iid}", title, verdict, result_txt, feedback)

    console.print(table)


if __name__ == "__main__":
    app()