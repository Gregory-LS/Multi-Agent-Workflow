"""Async GitHub REST client for issues, labels, comments, branches, commits, and PRs.

Uses the GitHub REST API v3:
- Issues:    GET/POST /repos/:owner/:repo/issues, PATCH /issues/:number
- Labels:    GET/POST /repos/:owner/:repo/labels
- Comments:  GET/POST /repos/:owner/:repo/issues/:number/comments
- Branches:  POST /repos/:owner/:repo/git/refs
- Commits:   POST /repos/:owner/:repo/git/commits (via blobs + trees)
- PRs:       GET/POST /repos/:owner/:repo/pulls, PUT /pulls/:number/merge
"""

from __future__ import annotations

import logging
import urllib.parse
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = httpx.Timeout(30.0, connect=15.0)


class GitHubError(RuntimeError):
    pass


class GitHubClient:
    """GitHub client exposing the same interface as GitLabClient.

    The orchestrator, worker, and reviewer use this interface so either
    provider can be swapped in via the ``GIT_PROVIDER`` setting.
    """

    def __init__(self, base_url: str, token: str, repo: str) -> None:
        # base_url is the API root, e.g. https://api.github.com
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.repo = repo
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        }
        self._repo_path = f"/repos/{urllib.parse.quote(repo, safe='/')}"

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        response = await client.request(
            method, url, headers=self._headers, params=params, json=json, timeout=DEFAULT_TIMEOUT
        )
        if response.status_code >= 400:
            raise GitHubError(
                f"GitHub {method} {path} -> {response.status_code}: {response.text[:500]}"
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
                f"{self._repo_path}/labels",
                params={"per_page": 100},
            )
            if any(isinstance(lab, dict) and lab.get("name") == name for lab in existing or []):
                return
            try:
                await self._request(
                    client,
                    "POST",
                    f"{self._repo_path}/labels",
                    json={"name": name, "color": color.lstrip("#")},
                )
                logger.info("Created GitHub label '%s'", name)
            except GitHubError as exc:
                # Race: another process created it between GET and POST.
                if "already exists" in str(exc).lower():
                    return
                raise

    # ------------------------------------------------------------------ issues

    def _normalise_issue(self, issue: dict[str, Any]) -> dict[str, Any]:
        """Normalise GitHub issue fields to match GitLabClient interface."""
        issue["iid"] = issue.get("number")
        # GitLab exposes issue text as "description"; GitHub calls it "body".
        if "description" not in issue and issue.get("body") is not None:
            issue["description"] = issue.get("body")
        # GitHub returns labels as [{"name": "todo", ...}], flatten to ["todo"]
        if issue.get("labels") and isinstance(issue["labels"], list) and issue["labels"] and isinstance(issue["labels"][0], dict):
            issue["labels"] = [lab["name"] for lab in issue["labels"] if "name" in lab]
        return issue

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
            payload["body"] = description
        if labels:
            payload["labels"] = labels
        # GitHub uses usernames, not numeric IDs; assignee_ids is ignored.
        async with httpx.AsyncClient() as client:
            issue = await self._request(
                client, "POST", f"{self._repo_path}/issues", json=payload
            )
        self._normalise_issue(issue)
        logger.info("Created GitHub issue #%s: %s", issue.get("number"), title)
        return issue

    async def list_issues(self, *, labels: str | None = None, state: str = "opened") -> list[dict[str, Any]]:
        """List issues, optionally filtered by a comma-separated label list."""
        # GitHub uses "open" not "opened" — normalise to be compatible with GitLab-style callers.
        gh_state = "open" if state == "opened" else state
        params: dict[str, Any] = {
            "state": gh_state,
            "per_page": 100,
            "sort": "created",
            "direction": "desc",
        }
        if labels:
            params["labels"] = labels
        async with httpx.AsyncClient() as client:
            issues = await self._request(
                client, "GET", f"{self._repo_path}/issues", params=params
            )
        # Normalise GitHub fields to match GitLab interface.
        for issue in issues or []:
            issue["iid"] = issue.get("number")
            if "description" not in issue and issue.get("body") is not None:
                issue["description"] = issue.get("body")
            # GitHub returns labels as [{"name": "todo", ...}], flatten to ["todo"]
            if issue.get("labels") and isinstance(issue["labels"][0], dict):
                issue["labels"] = [lab["name"] for lab in issue["labels"] if "name" in lab]
        return issues or []

    async def get_issue(self, iid: int) -> dict[str, Any]:
        async with httpx.AsyncClient() as client:
            issue = await self._request(
                client, "GET", f"{self._repo_path}/issues/{iid}"
            )
        if issue:
            self._normalise_issue(issue)
        return issue

    async def update_issue(
        self, iid: int, *, labels: list[str] | None = None, state_event: str | None = None
    ) -> dict[str, Any]:
        """Update an issue. GitHub's PATCH replaces the full label set."""
        payload: dict[str, Any] = {}
        if labels is not None:
            # GitHub's PATCH replaces the full label set, so fetch the current
            # labels and merge. ``get_issue`` normalizes labels to plain strings
            # (GitLab-style), so only fall back to dicts if we got raw GitHub data.
            current = await self.get_issue(iid)
            current_raw = current.get("labels") or []
            if current_raw and isinstance(current_raw[0], dict):
                current_labels = [
                    lab.get("name", "") for lab in current_raw if lab.get("name")
                ]
            else:
                current_labels = [str(x) for x in current_raw if x]
            merged = list(dict.fromkeys([*current_labels, *labels]))
            payload["labels"] = merged
        if state_event in ("close", "reopen"):
            payload["state"] = "closed" if state_event == "close" else "open"
        async with httpx.AsyncClient() as client:
            return await self._request(
                client, "PATCH", f"{self._repo_path}/issues/{iid}", json=payload
            )

    async def replace_labels(
        self, iid: int, *, remove: list[str] | None = None, add: list[str] | None = None
    ) -> dict[str, Any]:
        """Add/remove labels on an issue."""
        async with httpx.AsyncClient() as client:
            if add:
                await self._request(
                    client,
                    "POST",
                    f"{self._repo_path}/issues/{iid}/labels",
                    json={"labels": add},
                )
            if remove:
                for name in remove:
                    try:
                        await self._request(
                            client,
                            "DELETE",
                            f"{self._repo_path}/issues/{iid}/labels/{urllib.parse.quote(name, safe='')}",
                        )
                    except GitHubError as exc:
                        # GitHub returns 404 when the label is not currently
                        # on the issue (e.g. removing a state label twice).
                        # That is not an error — treat it as a no-op so callers
                        # can remove a set of labels blindly.
                        if "404" not in str(exc):
                            raise
        return {}

    # ------------------------------------------------------------------ comments

    async def add_note(self, iid: int, body: str) -> dict[str, Any]:
        """Add a comment to an issue."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "POST",
                f"{self._repo_path}/issues/{iid}/comments",
                json={"body": body},
            )

    async def list_notes(self, iid: int) -> list[dict[str, Any]]:
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "GET",
                f"{self._repo_path}/issues/{iid}/comments",
                params={"per_page": 100},
            )

    # ------------------------------------------------------------------ branches / commits / PRs

    async def get_project(self) -> dict[str, Any]:
        """Fetch repo metadata (e.g. ``default_branch``)."""
        async with httpx.AsyncClient() as client:
            return await self._request(client, "GET", f"{self._repo_path}")

    async def get_repository_tree(self, branch: str) -> list[dict[str, Any]]:
        """List all files in a branch (recursive)."""
        async with httpx.AsyncClient() as client:
            # Get the branch ref to find the tree SHA.
            ref = await self._request(
                client,
                "GET",
                f"{self._repo_path}/git/ref/heads/{urllib.parse.quote(branch, safe='')}",
            )
            commit_sha = ref.get("object", {}).get("sha", "")
            if not commit_sha:
                return []
            commit = await self._request(
                client, "GET", f"{self._repo_path}/git/commits/{commit_sha}"
            )
            tree_sha = commit.get("tree", {}).get("sha", "")
            if not tree_sha:
                return []
            tree = await self._request(
                client,
                "GET",
                f"{self._repo_path}/git/trees/{tree_sha}",
                params={"recursive": "1"},
            )
            return tree.get("tree", [])

    async def create_branch(self, branch: str, ref: str) -> dict[str, Any]:
        """Create a new branch from ``ref`` (a branch name)."""
        async with httpx.AsyncClient() as client:
            try:
                # Resolve the SHA of the ref branch.
                # GitHub API uses / as literal path separator in branch names.
                ref_data = await self._request(
                    client,
                    "GET",
                    f"{self._repo_path}/git/ref/heads/{ref}",
                )
                sha = ref_data.get("object", {}).get("sha", "")
                if not sha:
                    raise GitHubError(f"Could not resolve ref branch '{ref}'")
                return await self._request(
                    client,
                    "POST",
                    f"{self._repo_path}/git/refs",
                    json={"ref": f"refs/heads/{branch}", "sha": sha},
                )
            except GitHubError as exc:
                # 409 = empty repo — skip branch creation, create_commit handles it.
                if "409" in str(exc) or "empty" in str(exc).lower():
                    logger.info("Empty repo, skipping branch creation: %s", exc)
                    return {}
                raise

    async def delete_branch(self, branch: str) -> None:
        """Delete a remote branch (used to reset a stale worker branch on retry)."""
        async with httpx.AsyncClient() as client:
            try:
                await self._request(
                    client,
                    "DELETE",
                    f"{self._repo_path}/git/refs/heads/{branch}",
                )
                logger.info("Deleted branch '%s'", branch)
            except GitHubError as exc:
                if "404" in str(exc) or "not found" in str(exc).lower():
                    logger.info("Branch '%s' did not exist (nothing to delete)", branch)
                    return
                raise

    async def create_commit(
        self, branch: str, message: str, actions: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Create a commit on ``branch`` with file actions (create/update/delete).

        ``actions`` uses the same format as the GitLab client:
        ``[{"action": "create", "file_path": "...", "content": "..."}]``

        Handles empty repos by using the Contents API for the first file.
        """
        # Check if the repo is empty (no refs/heads/main).
        repo_empty = await self._is_empty_repo()

        if repo_empty:
            return await self._create_initial_commit(branch, message, actions)

        return await self._create_git_commit(branch, message, actions)

    async def _is_empty_repo(self) -> bool:
        """Check if the repo has any commits yet."""
        async with httpx.AsyncClient() as client:
            try:
                await self._request(
                    client,
                    "GET",
                    f"{self._repo_path}/git/ref/heads/main",
                )
                return False
            except GitHubError:
                return True

    async def _create_initial_commit(
        self, branch: str, message: str, actions: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Create the first commit on an empty repo using the Contents API.

        The Contents API creates the initial commit and branch automatically.
        We create the first file, then switch to Git Data API for subsequent files.
        """
        if not actions:
            return {}

        async with httpx.AsyncClient() as client:
            # Create the first file using the Contents API (creates the initial commit).
            first = actions[0]
            file_path = str(first.get("file_path", "README.md")).replace("\\", "/").lstrip("/")
            content = str(first.get("content", ""))
            import base64
            encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")

            try:
                result = await self._request(
                    client,
                    "PUT",
                    f"{self._repo_path}/contents/{file_path}",
                    json={
                        "message": message,
                        "content": encoded,
                        "branch": branch,
                    },
                )
                commit_sha = result.get("commit", {}).get("sha", "")
                logger.info(
                    "Created initial commit %s on branch '%s' via Contents API",
                    commit_sha, branch,
                )
            except GitHubError as exc:
                # If the file already exists, just note it.
                if "already exists" in str(exc).lower():
                    logger.info("File %s already exists on branch %s", file_path, branch)
                else:
                    raise

            # For remaining files, use the Git Data API (repo now has commits).
            if len(actions) > 1:
                remaining = actions[1:]
                try:
                    await self._create_git_commit(branch, message, remaining)
                except Exception as exc:
                    logger.warning("Failed to add extra files: %s", exc)

            return {"sha": commit_sha if 'commit_sha' in dir() else ""}

    async def _create_git_commit(
        self, branch: str, message: str, actions: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Create a commit using the Git Data API (blobs → tree → commit → ref)."""
        async with httpx.AsyncClient() as client:
            # 1. Get the current branch ref (parent commit).
            parent_sha: str | None = None
            base_tree_sha: str | None = None
            try:
                ref = await self._request(
                    client,
                    "GET",
                    f"{self._repo_path}/git/ref/heads/{branch}",
                )
                parent_sha = ref.get("object", {}).get("sha", "")
                if parent_sha:
                    parent_commit = await self._request(
                        client, "GET", f"{self._repo_path}/git/commits/{parent_sha}"
                    )
                    base_tree_sha = parent_commit.get("tree", {}).get("sha", "")
            except GitHubError as exc:
                logger.info("No existing ref on branch '%s': %s", branch, exc)

            # 2. Create blobs for each file.
            tree_items: list[dict[str, Any]] = []
            for action in actions:
                file_path = str(action.get("file_path", "")).replace("\\", "/").lstrip("/")
                content = str(action.get("content", ""))
                blob = await self._request(
                    client,
                    "POST",
                    f"{self._repo_path}/git/blobs",
                    json={"content": content, "encoding": "utf-8"},
                )
                tree_items.append(
                    {
                        "path": file_path,
                        "mode": "100644",
                        "type": "blob",
                        "sha": blob.get("sha", ""),
                    }
                )

            # 3. Create a new tree.
            tree_payload: dict[str, Any] = {"tree": tree_items}
            if base_tree_sha:
                tree_payload["base_tree"] = base_tree_sha
            new_tree = await self._request(
                client, "POST", f"{self._repo_path}/git/trees", json=tree_payload
            )
            new_tree_sha = new_tree.get("sha", "")

            # 4. Create the commit.
            parents: list[str] = ([parent_sha] if parent_sha else [])  # type: ignore[list-item]
            commit_payload: dict[str, Any] = {
                "message": message,
                "tree": new_tree_sha,
                "parents": parents,
            }
            commit = await self._request(
                client, "POST", f"{self._repo_path}/git/commits", json=commit_payload
            )
            commit_sha = commit.get("sha", "")

            # 5. Create or update the branch ref.
            try:
                await self._request(
                    client,
                    "PATCH",
                    f"{self._repo_path}/git/refs/heads/{branch}",
                    json={"sha": commit_sha, "force": False},
                )
            except GitHubError:
                await self._request(
                    client,
                    "POST",
                    f"{self._repo_path}/git/refs",
                    json={"ref": f"refs/heads/{branch}", "sha": commit_sha},
                )
            return commit

    def _normalise_pr(self, pr: dict[str, Any]) -> dict[str, Any]:
        """Normalise GitHub pull-request fields to the GitLab MR interface."""
        pr["iid"] = pr.get("number")
        # GitLab exposes the PR/MR text as "description"; GitHub calls it "body".
        if "description" not in pr and pr.get("body") is not None:
            pr["description"] = pr.get("body")
        if "source_branch" not in pr:
            pr["source_branch"] = (pr.get("head") or {}).get("ref", "")
        if "target_branch" not in pr:
            pr["target_branch"] = (pr.get("base") or {}).get("ref", "")
        if not pr.get("web_url"):
            pr["web_url"] = pr.get("html_url", "")
        return pr

    async def create_merge_request(
        self,
        *,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Create a pull request from ``source_branch`` into ``target_branch``."""
        async with httpx.AsyncClient() as client:
            pr = await self._request(
                client,
                "POST",
                f"{self._repo_path}/pulls",
                json={
                    "title": title,
                    "head": source_branch,
                    "base": target_branch,
                    "body": description or "",
                },
            )
        return self._normalise_pr(pr) if isinstance(pr, dict) else pr

    async def list_merge_requests(self, *, state: str = "opened") -> list[dict[str, Any]]:
        """List pull requests, optionally filtered by state."""
        async with httpx.AsyncClient() as client:
            prs = await self._request(
                client,
                "GET",
                f"{self._repo_path}/pulls",
                params={"state": state, "per_page": 100},
            )
        # Normalise to the same shape as GitLabClient.list_merge_requests.
        return [self._normalise_pr(pr) for pr in prs or [] if isinstance(pr, dict)]

    async def get_merge_request_changes(self, mr_iid: int) -> dict[str, Any]:
        """Fetch a pull request's changed files."""
        async with httpx.AsyncClient() as client:
            files = await self._request(
                client,
                "GET",
                f"{self._repo_path}/pulls/{mr_iid}/files",
                params={"per_page": 100},
            )
            # Normalise to the same shape as GitLab's /changes endpoint.
            changes = []
            for f in files or []:
                changes.append(
                    {
                        "old_path": f.get("filename", ""),
                        "new_path": f.get("filename", ""),
                        "diff": f.get("patch", ""),
                    }
                )
            return {"changes": changes}

    async def merge_merge_request(self, mr_iid: int) -> dict[str, Any]:
        """Merge (accept) a pull request."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "PUT",
                f"{self._repo_path}/pulls/{mr_iid}/merge",
                json={"merge_method": "merge"},
            )

    async def get_merge_request(self, mr_iid: int) -> dict[str, Any]:
        """Fetch a single open pull request (includes mergeable state)."""
        async with httpx.AsyncClient() as client:
            pr = await self._request(
                client,
                "GET",
                f"{self._repo_path}/pulls/{mr_iid}",
            )
        return self._normalise_pr(pr) if isinstance(pr, dict) else pr

    async def update_merge_request_branch(self, mr_iid: int) -> dict[str, Any]:
        """Bring a pull request's branch up to date with its target branch.

        This is the programmatic equivalent of GitHub's "Update branch" button:
        it merges the latest target branch (e.g. ``main``) into the PR's source
        branch. Parallel workers each branch from ``main`` at slightly different
        times; once one PR merges, the others go stale and GitHub refuses to
        merge them with 405 "Pull Request has merge conflicts" even when their
        changes don't overlap. Syncing first resolves those stale conflicts.

        Uses ``POST /repos/{owner}/{repo}/merges`` (base=PR source branch,
        head=target branch) which creates the merge commit directly. Raises
        ``GitHubError`` on 409 (genuine conflict) or if merging is not possible.
        """
        pr = await self.get_merge_request(mr_iid)
        source_branch = (pr.get("source_branch") or "").strip()
        target_branch = (pr.get("target_branch") or "").strip()
        if not source_branch or not target_branch:
            raise GitHubError(f"Could not resolve branches for PR #{mr_iid}")
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "POST",
                f"{self._repo_path}/merges",
                json={
                    "base": source_branch,
                    "head": target_branch,
                    "commit_message": f"Merge {target_branch} into {source_branch} (auto-sync PR)",
                },
            )

    async def close_merge_request(self, mr_iid: int) -> dict[str, Any]:
        """Close (decline) a pull request."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "PATCH",
                f"{self._repo_path}/pulls/{mr_iid}",
                json={"state": "closed"},
            )

    async def add_mr_note(self, mr_iid: int, body: str) -> dict[str, Any]:
        """Add a comment to a pull request (PRs are issues for comments)."""
        async with httpx.AsyncClient() as client:
            return await self._request(
                client,
                "POST",
                f"{self._repo_path}/issues/{mr_iid}/comments",
                json={"body": body},
            )

    # ------------------------------------------------------------------ helpers

    async def add_labels(self, iid: int, labels: list[str]) -> None:
        await self.replace_labels(iid, add=labels)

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
                    f"{self._repo_path}/contents/{urllib.parse.quote(path)}",
                    params={"ref": ref},
                )
                if isinstance(data, dict) and "content" in data:
                    import base64
                    return base64.b64decode(data["content"]).decode("utf-8")
            except GitHubError:
                pass
        return None