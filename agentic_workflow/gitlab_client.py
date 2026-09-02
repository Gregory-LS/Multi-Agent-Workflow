"""Async GitLab REST client for issues, labels, and notes (comments).

Uses the GitLab v4 API:
- Issues:    GET/POST /projects/:id/issues, PUT /issues/:iid
- Labels:    GET/POST /projects/:id/labels
- Notes:     GET/POST /projects/:id/issues/:iid/notes
"""

from __future__ import annotations

import logging
import urllib.parse
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = httpx.Timeout(30.0, connect=15.0)


class GitLabError(RuntimeError):
    pass


class GitLabClient:
    def __init__(self, base_url: str, token: str, project: str) -> None:
        # Ensure base URL has no trailing slash.
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.project = project
        self._headers = {
            "PRIVATE-TOKEN": token,
            "Content-Type": "application/json",
        }
        self._project_path = urllib.parse.quote(project, safe="/")

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base_url}/api/v4{path}"
        response = await client.request(
            method, url, headers=self._headers, params=params, json=json, timeout=DEFAULT_TIMEOUT
        )
        if response.status_code >= 400:
            raise GitLabError(
                f"GitLab {method} {path} -> {response.status_code}: {response.text[:500]}"
            )
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    # ------------------------------------------------------------------ labels

    async def ensure_label(self, name: str, color: str = "#428BCA") -> None:
        """Create a label if it doesn't already exist (idempotent)."""
        async with httpx.AsyncClient() as client:
            existing = await self._request(
                client,
                "GET",
                f"/projects/{self._project_path}/labels",
                params={"search": name, "per_page": 50},
            )
            if any(isinstance(lab, dict) and lab.get("name") == name for lab in existing or []):
                return
            try:
                await self._request(
                    client,
                    "POST",
                    f"/projects/{self._project_path}/labels",
                    json={"name": name, "color": color},
                )
                logger.info("Created GitLab label '%s'", name)
            except GitLabError as exc:
                # Race: another process created it between GET and POST.
                if "already exists" in str(exc).lower() or exc.args and "already" in str(exc.args[0]).lower():
                    return
                raise

    # ------------------------------------------------------------------ issues

    async def create_issue(
        self,
        *,
        title: str,
        description: str | None = None,
        labels: list[str] | None = None,
        assignee_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        """Create an issue and return its JSON representation."""
        payload: dict[str, Any] = {"title": title}
        if description:
            payload["description"] = description
        if labels:
            payload["labels"] = ",".join(labels)
        if assignee_ids:
            payload["assignee_ids"] = assignee_ids
        async with httpx.AsyncClient() as client:
            issue = await self._request(
                client, "POST", f"/projects/{self._project_path}/issues", json=payload
            )
        logger.info("Created GitLab issue #%s: %s", issue.get("iid"), title)
        return issue

    async def list_issues(self, *, labels: str | None = None, state: str = "opened") -> list[dict[str, Any]]:
        """List issues, optionally filtered by a comma-separated label list."""
        params: dict[str, Any] = {"state": state, "per_page": 100, "order_by": "created_at", "sort": "desc"}
        if labels:
            params["labels"] = labels
        async with httpx.AsyncClient() as client:
            return await self._request(client, "GET", f"/projects/{self._project_path}/issues", params=params)

    async def get_issue(self, iid: int) -> dict[str, Any]:
        async with httpx.AsyncClient() as client:
            return await self._request(client, "GET", f"/projects/{self._project_path}/issues/{iid}")

    async def update_issue(
        self, iid: int, *, labels: list[str] | None = None, state_event: str | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if labels is not None:
            payload["add_labels"] = ",".join(labels)  # additive; existing labels preserved
        if state_event in ("close", "reopen"):
            payload["state_event"] = state_event
        async with httpx.AsyncClient() as client:
            return await self._request(
                client, "PUT", f"/projects/{self._project_path}/issues/{iid}", json=payload
            )

    async def replace_labels(
        self, iid: int, *, remove: list[str] | None = None, add: list[str] | None = None
    ) -> dict[str, Any]:
        """Atomically replace/add labels on an issue."""
        payload: dict[str, Any] = {}
        if remove:
            payload["remove_labels"] = ",".join(remove)
        if add:
            payload["add_labels"] = ",".join(add)
        if not payload:
            return {}
        async with httpx.AsyncClient() as client:
            return await self._request(
                client, "PUT", f"/projects/{self._project_path}/issues/{iid}", json=payload
            )

    # ------------------------------------------------------------------ notes

    async def add_note(self, iid: int, body: str) -> dict[str, Any]:
        """Add a comment (note) to an issue."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "POST",
                f"/projects/{self._project_path}/issues/{iid}/notes",
                json={"body": body},
            )

    async def list_notes(self, iid: int) -> list[dict[str, Any]]:
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "GET",
                f"/projects/{self._project_path}/issues/{iid}/notes",
                params={"per_page": 100, "sort": "asc"},
            )

    # ------------------------------------------------------------------ branches / commits / MRs

    async def get_project(self) -> dict[str, Any]:
        """Fetch project metadata (e.g. ``default_branch``)."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client, "GET", f"/projects/{self._project_path}"
            )

    async def get_repository_tree(self, branch: str) -> list[dict[str, Any]]:
        """List all files in a branch (recursive)."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "GET",
                f"/projects/{self._project_path}/repository/tree",
                params={"ref": branch, "recursive": True, "per_page": 100},
            )

    async def create_branch(self, branch: str, ref: str) -> dict[str, Any]:
        """Create a new branch from ``ref``."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "POST",
                f"/projects/{self._project_path}/repository/branches",
                json={"branch": branch, "ref": ref},
            )

    async def delete_branch(self, branch: str) -> None:
        """Delete a remote branch (used to reset a stale worker branch on retry)."""
        async with httpx.AsyncClient() as client:
            try:
                await self._request(
                    client,
                    "DELETE",
                    f"/projects/{self._project_path}/repository/branches/{urllib.parse.quote(branch, safe='')}",
                )
                logger.info("Deleted branch '%s'", branch)
            except GitLabError as exc:
                if "404" in str(exc) or "not found" in str(exc).lower():
                    logger.info("Branch '%s' did not exist (nothing to delete)", branch)
                    return
                raise

    async def create_commit(
        self, branch: str, message: str, actions: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Create a commit on ``branch`` with file actions (create/update/delete)."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "POST",
                f"/projects/{self._project_path}/repository/commits",
                json={"branch": branch, "commit_message": message, "actions": actions},
            )

    async def create_merge_request(
        self,
        *,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Create a merge request from ``source_branch`` into ``target_branch``."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "POST",
                f"/projects/{self._project_path}/merge_requests",
                json={
                    "source_branch": source_branch,
                    "target_branch": target_branch,
                    "title": title,
                    "description": description or "",
                },
            )

    async def list_merge_requests(self, *, state: str = "opened") -> list[dict[str, Any]]:
        """List merge requests, optionally filtered by state."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "GET",
                f"/projects/{self._project_path}/merge_requests",
                params={"state": state, "per_page": 100},
            )

    async def get_merge_request_changes(self, mr_iid: int) -> dict[str, Any]:
        """Fetch a merge request's diff/changes."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "GET",
                f"/projects/{self._project_path}/merge_requests/{mr_iid}/changes",
            )

    async def get_merge_request(self, mr_iid: int) -> dict[str, Any]:
        """Fetch a single merge request (includes merge status)."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "GET",
                f"/projects/{self._project_path}/merge_requests/{mr_iid}",
            )

    async def update_merge_request_branch(self, mr_iid: int) -> dict[str, Any]:
        """Rebase a merge request's branch onto its target branch.

        GitLab equivalent of 'update branch': rebases the source branch onto the
        latest target branch so stale-branch conflicts resolve automatically.
        """
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "PUT",
                f"/projects/{self._project_path}/merge_requests/{mr_iid}/rebase",
            )

    async def merge_merge_request(self, mr_iid: int) -> dict[str, Any]:
        """Merge (accept) a merge request."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "PUT",
                f"/projects/{self._project_path}/merge_requests/{mr_iid}/merge",
            )

    async def close_merge_request(self, mr_iid: int) -> dict[str, Any]:
        """Close (decline) a merge request."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "PUT",
                f"/projects/{self._project_path}/merge_requests/{mr_iid}",
                json={"state_event": "close"},
            )

    async def add_mr_note(self, mr_iid: int, body: str) -> dict[str, Any]:
        """Add a comment (note) to a merge request."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "POST",
                f"/projects/{self._project_path}/merge_requests/{mr_iid}/notes",
                json={"body": body},
            )

    # ------------------------------------------------------------------ helpers

    async def add_labels(self, iid: int, labels: list[str]) -> None:
        await self.update_issue(iid, labels=labels)

    async def remove_labels(self, iid: int, labels: list[str]) -> None:
        if labels:
            await self.replace_labels(iid, remove=labels)

    async def close_issue(self, iid: int) -> None:
        await self.update_issue(iid, state_event="close")

    async def get_file_content(self, path: str, ref: str = "main") -> str | None:
        """Fetch the contents of a file from the repo at a given ref."""
        async with httpx.AsyncClient() as client:
            try:
                data = await self._request(
                    client,
                    "GET",
                    f"/projects/{self._project_path}/repository/files/{urllib.parse.quote(path, safe='')}",
                    params={"ref": ref},
                )
                if isinstance(data, dict) and "content" in data:
                    import base64
                    return base64.b64decode(data["content"]).decode("utf-8")
            except GitLabError:
                pass
        return None

    async def get_repository_tree(self, branch: str) -> list[dict[str, Any]]:
        """List all files in a branch (recursive)."""
        async with httpx.AsyncClient() as client:
            tree = await self._request(
                client,
                "GET",
                f"/projects/{self._project_path}/repository/tree",
                params={"ref": branch, "recursive": True, "per_page": 1000},
            )
            return [
                {**t, "path": t.get("path", "")}
                for t in tree or []
                if t.get("type") == "blob"
            ]