"""Check open PRs + mergeable state."""
import asyncio
import os
from dotenv import load_dotenv
load_dotenv(".env")
from agentic_workflow.cli import _git_client
from agentic_workflow.config import Settings

async def main():
    s = Settings()
    g = _git_client(s)
    prs = await g.list_merge_requests(state="opened")
    print(f"OPEN PR count: {len(prs)}")
    for p in prs:
        print(f"  !{p.get('iid')}  {p.get('state')}  {(p.get('source_branch') or '')[:55]}")
    if prs:
        pr = await g.get_merge_request(prs[0]["iid"])
        print("mergeable_state:", pr.get("mergeable_state"))
        print("mergeable:", pr.get("mergeable"))

asyncio.run(main())