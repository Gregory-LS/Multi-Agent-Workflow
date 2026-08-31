"""Resumable build command. Delegates to supervisor.py.

Usage:
    python _run_build.py           # run current job (exit when done)
    python _run_build.py --watch   # keep running, handle new work
    python _run_build.py --force   # create new orchestration from claude-ui-task.md
"""
import sys

# Handle --force: create a new orchestration from the task spec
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
    task = Path(__file__).with_name("claude-ui-task.md").read_text(encoding="utf-8")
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