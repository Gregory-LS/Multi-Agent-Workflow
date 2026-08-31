"""Read-only status check: shows open issues, open PRs, and branches. Run: python check_status.py"""
from __future__ import annotations

import asyncio
import os

import httpx
from dotenv import load_dotenv

from agentic_workflow.github_client import GitHubClient

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))


async def main() -> None:
    c = GitHubClient(
        os.getenv("GITHUB_URL", ""),
        os.getenv("GITHUB_TOKEN", ""),
        os.getenv("GITHUB_REPO", ""),
    )
    async with httpx.AsyncClient() as client:
        try:
            issues = await c.list_issues(state="opened")
            print(f"OPEN issues: {len(issues)}")
            for i in issues[:20]:
                print(f"  #{i.get('iid')} labels={i.get('labels')} {i.get('title')!r}")
        except Exception as exc:  # noqa: BLE001
            print(f"  error listing issues: {exc}")

        try:
            prs = await c.list_merge_requests(state="opened")
            print(f"OPEN PRs: {len(prs)}")
            for p in prs[:20]:
                print(f"  #{p.get('number')} {p.get('title')!r}")
        except Exception as exc:  # noqa: BLE001
            print(f"  error listing PRs: {exc}")

        try:
            refs = await c._request(client, "GET", f"{c._repo_path}/git/refs/heads", params={"per_page": 100})
            print(f"branches: {[r.get('ref') for r in (refs or [])]}")
        except Exception as exc:  # noqa: BLE001
            print(f"  error listing branches: {exc}")


if __name__ == "__main__":
    asyncio.run(main())