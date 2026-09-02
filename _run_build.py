"""Resumable build command. Delegates to supervisor.py.

Usage:
    python _run_build.py           # run current job (exit when done)
    python _run_build.py --watch   # keep running, handle new work
    python _run_build.py --force   # create new orchestration from PROJECT.md
    TASK_FILE=myproject.md python _run_build.py --force   # use a custom spec file
"""
import sys

# Handle --force: create a new orchestration from the spec file
if "--force" in sys.argv:
    import asyncio, os
    from pathlib import Path
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).with_name(".env"))
    from agentic_workflow.config import Settings
    from agentic_workflow.cli import _git_client
    from agentic_workflow.orchestrator import Orchestrator

    settings = Settings(git_provider="github",
        openrouter_api_key=os.getenv("OPENROUTER_API_KEY", ""),
        github_token=os.getenv("GITHUB_TOKEN", ""), github_url=os.getenv("GITHUB_URL", ""),
        github_repo=os.getenv("GITHUB_REPO", ""),
        num_workers=int(os.getenv("NUM_WORKERS", "3")), force_new=True)

    # The single source of truth for the build: PROJECT.md by default,
    # overridable with the TASK_FILE env var. Its content is entirely
    # user-defined — the framework never assumes what the project is.
    spec_name = os.getenv("TASK_FILE", "PROJECT.md")
    spec_path = Path(__file__).with_name(spec_name)
    if not spec_path.exists():
        raise SystemExit(
            f"No spec file '{spec_name}' found. "
            "Create PROJECT.md (or set TASK_FILE=/path/to/your.md) describing the project."
        )
    task = spec_path.read_text(encoding="utf-8")
    git = _git_client(settings)

    async def _run():
        created = await Orchestrator(settings, git).run(task)
        print(f"Created {len(created)} tickets.")
        for t in created:
            print(f"  #{t['iid']}  {t['title']}")
    asyncio.run(_run())

# Delegate to supervisor
from supervisor import main as supervisor_main
sys.argv = [a for a in sys.argv if a != "--force"]
supervisor_main()