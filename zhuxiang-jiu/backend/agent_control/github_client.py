import asyncio
import re
from dataclasses import dataclass
from collections.abc import Mapping
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx

from .merge_policy import PullRequestSnapshot


_MISSING = object()
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_SHA = re.compile(r"[0-9a-f]{40}")
_MERGE_METHODS = {"squash", "merge", "rebase"}


class GitHubFactsUnavailable(ValueError):
    """A sanitized, fail-closed GitHub API error."""


@dataclass(frozen=True)
class MergeState:
    merged: bool
    merge_commit: str
    head_sha: str
    base_ref: str


def _positive_integer(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _nonnegative_integer(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def _valid_sha(value):
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _read(source, name):
    if isinstance(source, Mapping):
        return source.get(name, _MISSING)
    return getattr(source, name, _MISSING)


def _local_error():
    return ValueError("incomplete or invalid local facts for pull request snapshot")


def _required(source, name):
    value = _read(source, name)
    if value is _MISSING:
        raise _local_error()
    return value


def _shared_fact(binding, document, name):
    from_binding = _read(binding, name)
    from_document = _read(document, name)
    if from_binding is _MISSING and from_document is _MISSING:
        raise _local_error()
    if from_binding is not _MISSING and from_document is not _MISSING:
        if from_binding != from_document:
            raise _local_error()
        return from_binding
    return from_binding if from_binding is not _MISSING else from_document


def _identifier(value):
    if not isinstance(value, (str, UUID)):
        raise _local_error()
    normalized = str(value).strip()
    if not normalized:
        raise _local_error()
    return normalized


def _local_facts(binding, document, current_execution):
    if binding is None or document is None or current_execution is None:
        raise _local_error()
    facts = {
        name: _required(binding, name)
        for name in (
            "repository_id", "pull_request", "head_sha", "base_sha",
            "document_source_hash",
        )
    }
    for name in ("run_id", "task_id"):
        facts[name] = _identifier(_required(current_execution, name))
        facts["bound_" + name] = _identifier(_required(binding, name))
    facts["revision"] = _required(current_execution, "revision")
    facts["bound_revision"] = _required(binding, "revision")
    for name in ("repository_id", "pull_request", "revision", "bound_revision"):
        if not _positive_integer(facts[name]):
            raise _local_error()
    for name in ("head_sha", "base_sha"):
        if not _valid_sha(facts[name]):
            raise _local_error()
    if not _nonempty_text(facts["document_source_hash"]):
        raise _local_error()

    source_hash = _read(document, "source_hash")
    reviewed_source_hash = _read(document, "reviewed_source_hash")
    if source_hash is _MISSING and reviewed_source_hash is _MISSING:
        raise _local_error()
    if (source_hash is not _MISSING and reviewed_source_hash is not _MISSING
            and source_hash != reviewed_source_hash):
        raise _local_error()
    facts["reviewed_source_hash"] = (
        source_hash if source_hash is not _MISSING else reviewed_source_hash
    )
    if not _nonempty_text(facts["reviewed_source_hash"]):
        raise _local_error()

    for name in ("quota_ok", "audit_ok", "service_account_valid", "lease_valid"):
        value = _shared_fact(binding, document, name)
        if not isinstance(value, bool):
            raise _local_error()
        facts[name] = value

    review_blockers = _shared_fact(binding, document, "review_blockers")
    if (not isinstance(review_blockers, (tuple, list))
            or not all(_nonempty_text(item) for item in review_blockers)):
        raise _local_error()
    facts["review_blockers"] = tuple(review_blockers)
    unresolved = _shared_fact(binding, document, "unresolved_blocking_reviews")
    if not _nonnegative_integer(unresolved):
        raise _local_error()
    facts["unresolved_blocking_reviews"] = unresolved
    method = _shared_fact(binding, document, "requested_merge_method")
    if method not in _MERGE_METHODS:
        raise _local_error()
    facts["requested_merge_method"] = method
    return facts


class GitHubClient:
    def __init__(
        self, base_url="https://api.github.com", token="", timeout=15.0, transport=None,
    ):
        if not _nonempty_text(token):
            raise ValueError("GitHub service token is required")
        self._base_url = base_url.rstrip("/")
        self._base_parts = urlsplit(self._base_url)
        if self._base_parts.scheme not in {"http", "https"} or not self._base_parts.hostname:
            raise ValueError("invalid GitHub API base URL")
        self.client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout,
            transport=transport,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        await self.aclose()

    async def aclose(self):
        await self.client.aclose()

    @staticmethod
    def _validate_repository_number(repository, number):
        if (not isinstance(repository, str) or _REPOSITORY.fullmatch(repository) is None
                or not _positive_integer(number)):
            raise ValueError("invalid GitHub repository or pull request number")

    async def _request(self, method, url, *, allowed_statuses=(), **kwargs):
        response = await self.client.request(method, url, **kwargs)
        if response.headers.get("X-RateLimit-Remaining", "").strip() == "0":
            raise GitHubFactsUnavailable("GitHub rate limit exhausted; facts unavailable")
        if response.status_code in allowed_statuses:
            return response
        if not 200 <= response.status_code < 300:
            raise GitHubFactsUnavailable(
                f"GitHub facts unavailable: HTTP {response.status_code}"
            )
        return response

    @staticmethod
    def _json(response):
        try:
            return response.json()
        except (ValueError, UnicodeDecodeError):
            raise GitHubFactsUnavailable("GitHub response was not valid JSON") from None

    async def _get_json(self, path):
        response = await self._request("GET", path)
        return self._json(response)

    def _next_url(self, response):
        raw_link = response.headers.get("Link", "")
        try:
            links = response.links
        except Exception:
            raise ValueError("GitHub pagination metadata was malformed") from None
        if raw_link and not links:
            raise ValueError("GitHub pagination metadata was malformed")
        next_link = links.get("next")
        if next_link is None:
            if re.search(r"rel\s*=\s*[\"']?next", raw_link, re.IGNORECASE):
                raise ValueError("GitHub pagination metadata was malformed")
            return None
        url = next_link.get("url")
        if not isinstance(url, str) or not url:
            raise ValueError("GitHub pagination metadata was malformed")
        parts = urlsplit(url)
        base_path = self._base_parts.path.rstrip("/")
        valid_origin = (
            parts.scheme == self._base_parts.scheme
            and parts.hostname == self._base_parts.hostname
            and parts.port == self._base_parts.port
            and parts.username is None
            and parts.password is None
            and not parts.fragment
        )
        if not valid_origin or not parts.path.startswith(base_path + "/"):
            raise ValueError("GitHub pagination next URL was not safely scoped")
        return url

    async def _get_collection(self, path, key=None):
        url = path
        params = {"per_page": 100}
        visited = set()
        items = []
        first_body = None
        total_count = None
        for _ in range(1000):
            if url in visited:
                raise ValueError("GitHub pagination did not advance")
            visited.add(url)
            response = await self._request("GET", url, params=params)
            body = self._json(response)
            if key is None:
                page = body
            else:
                if not isinstance(body, dict):
                    raise ValueError("GitHub pagination data was incomplete or malformed")
                page = body.get(key, _MISSING)
                page_total = body.get("total_count", _MISSING)
                if not _nonnegative_integer(page_total):
                    raise ValueError("GitHub pagination data was incomplete or malformed")
                if total_count is None:
                    total_count = page_total
                    first_body = dict(body)
                elif page_total != total_count:
                    raise ValueError("GitHub pagination totals changed between pages")
                for metadata in ("sha", "state"):
                    if metadata in first_body and body.get(metadata) != first_body[metadata]:
                        raise ValueError("GitHub pagination facts changed between pages")
            if not isinstance(page, list):
                raise ValueError("GitHub pagination data was incomplete or malformed")
            items.extend(page)
            url = self._next_url(response)
            params = None
            if url is None:
                break
        else:
            raise ValueError("GitHub pagination exceeded the safety limit")
        if total_count is not None and len(items) != total_count:
            raise ValueError("GitHub pagination data was incomplete")
        if key is None:
            return items
        first_body[key] = items
        return first_body

    @staticmethod
    def _pr_facts(pr, repository, number):
        error = ValueError("incomplete or invalid GitHub pull request data")
        if not isinstance(pr, dict):
            raise error
        if pr.get("number") != number or not _positive_integer(pr.get("number")):
            raise error
        if not _nonempty_text(pr.get("state")) or not isinstance(pr.get("merged"), bool):
            raise error
        head = pr.get("head")
        base = pr.get("base")
        user = pr.get("user")
        if not isinstance(head, dict) or not isinstance(base, dict) or not isinstance(user, dict):
            raise error
        base_repo = base.get("repo")
        if not isinstance(base_repo, dict):
            raise error
        if not _valid_sha(head.get("sha")) or not _valid_sha(base.get("sha")):
            raise error
        if not _nonempty_text(base.get("ref")) or not _nonempty_text(user.get("login")):
            raise error
        if (base_repo.get("full_name") != repository
                or not _positive_integer(base_repo.get("id"))):
            raise error
        return {
            "repository": repository,
            "repository_id": base_repo["id"],
            "number": number,
            "head_sha": head["sha"],
            "base_ref": base["ref"],
            "base_sha": base["sha"],
            "base_repository": base_repo["full_name"],
            "state": pr["state"],
            "merged": pr["merged"],
            "author": user["login"],
        }

    @staticmethod
    def _reviewers(reviews, head_sha):
        error = ValueError("incomplete or invalid GitHub review data")
        latest = {}
        for review in reviews:
            if not isinstance(review, dict):
                raise error
            user = review.get("user")
            state = review.get("state")
            if not isinstance(user, dict) or not _nonempty_text(user.get("login")):
                raise error
            if not _valid_sha(review.get("commit_id")):
                raise error
            if state in {"PENDING"} or state not in {
                "APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED",
            }:
                raise error
            if state != "COMMENTED":
                latest[user["login"]] = review
        approved = []
        changes_requested = []
        for reviewer, review in latest.items():
            if review["state"] == "APPROVED" and review["commit_id"] == head_sha:
                approved.append(reviewer)
            elif (review["state"] == "CHANGES_REQUESTED"
                  and review["commit_id"] == head_sha):
                changes_requested.append(reviewer)
        return tuple(sorted(approved)), tuple(sorted(changes_requested))

    @staticmethod
    def _unresolved_review_threads(threads, head_sha):
        if not _valid_sha(head_sha) or not isinstance(threads, list):
            raise ValueError("incomplete or invalid GitHub review thread data")
        unresolved = 0
        for thread in threads:
            try:
                if (not isinstance(thread, dict) or not _nonempty_text(thread.get("id"))
                        or type(thread.get("isResolved")) is not bool
                        or type(thread.get("isOutdated")) is not bool):
                    raise ValueError
                comments = thread.get("comments")
                nodes = comments.get("nodes") if isinstance(comments, dict) else None
                if not isinstance(nodes, list) or not nodes:
                    raise ValueError
                commits = []
                for comment in nodes:
                    commit = comment.get("commit") if isinstance(comment, dict) else None
                    oid = commit.get("oid") if isinstance(commit, dict) else None
                    if not _valid_sha(oid):
                        raise ValueError
                    commits.append(oid)
            except (AttributeError, TypeError, ValueError):
                raise ValueError("incomplete or invalid GitHub review thread data") from None
            if (not thread["isResolved"] and not thread["isOutdated"]
                    and head_sha in commits):
                unresolved += 1
        return unresolved

    async def _fetch_review_threads(self, repository, number):
        owner, name = repository.split("/", 1)
        query = """
          query($owner:String!,$name:String!,$number:Int!,$after:String) {
            repository(owner:$owner,name:$name) {
              pullRequest(number:$number) {
                reviewThreads(first:100,after:$after) {
                  pageInfo { hasNextPage endCursor }
                  nodes {
                    id isResolved isOutdated
                    comments(first:100) { nodes { commit { oid } } }
                  }
                }
              }
            }
          }
        """
        threads = []
        after = None
        for _ in range(100):
            response = await self._request("POST", "/graphql", json={
                "query": query,
                "variables": {
                    "owner": owner, "name": name, "number": number, "after": after,
                },
            })
            body = self._json(response)
            try:
                if body.get("errors"):
                    raise ValueError
                page = body["data"]["repository"]["pullRequest"]["reviewThreads"]
                nodes = page["nodes"]
                page_info = page["pageInfo"]
                if not isinstance(nodes, list) or type(page_info["hasNextPage"]) is not bool:
                    raise ValueError
                threads.extend(nodes)
                has_next = page_info["hasNextPage"]
                after = page_info["endCursor"]
                if has_next and not _nonempty_text(after):
                    raise ValueError
            except (KeyError, TypeError, ValueError, IndexError):
                raise GitHubFactsUnavailable("GitHub review thread facts unavailable") from None
            if not has_next:
                return threads
        raise GitHubFactsUnavailable("GitHub review thread pagination exceeded its limit")

    @staticmethod
    def _validate_comments(comments):
        if any(
            not isinstance(comment, dict) or not _positive_integer(comment.get("id"))
            for comment in comments
        ):
            raise ValueError("incomplete or invalid GitHub comment data")

    @staticmethod
    def _checks(status, check_runs, head_sha):
        error = ValueError("incomplete or invalid GitHub check data")
        if not isinstance(status, dict) or not isinstance(check_runs, dict):
            raise error
        if status.get("sha") != head_sha:
            raise error
        checks = {}

        def add(name, result):
            if name in checks and checks[name] != result:
                raise ValueError("conflicting GitHub check facts")
            checks[name] = result

        for item in status["statuses"]:
            if (not isinstance(item, dict) or not _nonempty_text(item.get("context"))
                    or not _nonempty_text(item.get("state"))):
                raise error
            add(item["context"], item["state"])
        for run in check_runs["check_runs"]:
            if (not isinstance(run, dict) or not _nonempty_text(run.get("name"))
                    or not _nonempty_text(run.get("status"))
                    or run.get("head_sha") != head_sha):
                raise error
            if run["status"] == "completed":
                if not _nonempty_text(run.get("conclusion")):
                    raise error
                result = run["conclusion"]
            else:
                result = run["status"]
            add(run["name"], result)
        return checks

    @staticmethod
    def _required_checks(protection):
        error = ValueError("incomplete or invalid GitHub branch protection data")
        if not isinstance(protection, dict):
            raise error
        required = protection.get("required_status_checks", _MISSING)
        if not isinstance(required, dict):
            raise error
        contexts = required.get("contexts")
        if (not isinstance(contexts, list)
                or not all(_nonempty_text(context) for context in contexts)):
            raise error
        names = list(contexts)
        checks = required.get("checks", [])
        if not isinstance(checks, list):
            raise error
        for check in checks:
            if not isinstance(check, dict) or not _nonempty_text(check.get("context")):
                raise error
            names.append(check["context"])
        return tuple(sorted(set(names)))

    @staticmethod
    def _changed_files(files):
        if any(not isinstance(item, dict) or not _nonempty_text(item.get("filename"))
               for item in files):
            raise ValueError("incomplete or invalid GitHub changed-file data")
        return tuple(item["filename"] for item in files)

    async def _secret_scanning_alerts(self, root, number=None):
        suffix = "" if number is None else f"/{number}/locations"
        try:
            return await self._get_collection(f"{root}/secret-scanning/alerts{suffix}")
        except Exception:
            raise ValueError(
                "incomplete or invalid GitHub secret scanning alerts"
            ) from None

    async def _secret_scan(self, repository_config, expected, alerts, check_runs):
        config_error = ValueError(
            "incomplete or invalid GitHub secret scanning configuration"
        )
        alert_error = ValueError("incomplete or invalid GitHub secret scanning alerts")
        if not isinstance(repository_config, dict):
            raise config_error
        if (repository_config.get("id") != expected["repository_id"]
                or repository_config.get("full_name") != expected["repository"]):
            raise config_error
        security = repository_config.get("security_and_analysis")
        if not isinstance(security, dict):
            raise config_error
        scanning = security.get("secret_scanning")
        if not isinstance(scanning, dict) or not _nonempty_text(scanning.get("status")):
            raise config_error
        status = scanning["status"]
        if status != "enabled":
            return status
        if not isinstance(check_runs, dict) or not isinstance(check_runs.get("check_runs"), list):
            raise config_error
        scan_names = {
            "secret-scan", "secret-scanning", "github-secret-scanning",
            "secret-scanning-alerts",
        }
        completed_for_head = any(
            isinstance(run, dict)
            and _nonempty_text(run.get("name"))
            and re.sub(r"[^a-z0-9]+", "-", run["name"].lower()).strip("-") in scan_names
            and run.get("head_sha") == expected["head_sha"]
            and run.get("status") == "completed"
            and run.get("conclusion") == "success"
            for run in check_runs["check_runs"]
        )
        if not completed_for_head:
            return "incomplete"
        if not isinstance(alerts, list):
            raise alert_error
        unresolved = False
        for alert in alerts:
            if (not isinstance(alert, dict)
                    or not _positive_integer(alert.get("number"))
                    or not _nonempty_text(alert.get("state"))):
                raise alert_error
            state = alert["state"]
            if state == "resolved":
                continue
            if state != "open":
                unresolved = True
                continue
            locations = await self._secret_scanning_alerts(
                f"/repos/{expected['repository']}", alert["number"],
            )
            if not any(
                isinstance(location, dict)
                and location.get("type") == "commit"
                and isinstance(location.get("details"), dict)
                and location["details"].get("commit_sha") == expected["head_sha"]
                for location in locations
            ):
                raise alert_error
            unresolved = True
        return "open" if unresolved else "passed"

    async def fetch_snapshot(
        self, repository, number, binding, document, *, current_execution,
    ):
        self._validate_repository_number(repository, number)
        local = _local_facts(binding, document, current_execution)
        root = f"/repos/{repository}"
        pull_path = f"{root}/pulls/{number}"
        pr = await self._get_json(pull_path)
        current = self._pr_facts(pr, repository, number)
        if (current["repository_id"] != local["repository_id"]
                or current["number"] != local["pull_request"]):
            raise ValueError("pull request binding does not match GitHub repository facts")
        head_sha = current["head_sha"]
        base_path = quote(current["base_ref"], safe="")
        (
            reviews,
            comments,
            status,
            check_runs,
            protection,
            files,
            repository_config,
            secret_alerts,
            review_threads,
        ) = await asyncio.gather(
            self._get_collection(f"{pull_path}/reviews"),
            self._get_collection(f"{pull_path}/comments"),
            self._get_collection(f"{root}/commits/{head_sha}/status", "statuses"),
            self._get_collection(f"{root}/commits/{head_sha}/check-runs", "check_runs"),
            self._get_json(f"{root}/branches/{base_path}/protection"),
            self._get_collection(f"{pull_path}/files"),
            self._get_json(root),
            self._secret_scanning_alerts(root),
            self._fetch_review_threads(repository, number),
        )
        self._validate_comments(comments)
        approved, changes_requested = self._reviewers(reviews, head_sha)
        unresolved_threads = self._unresolved_review_threads(review_threads, head_sha)
        return PullRequestSnapshot(
            **current,
            run_id=local["run_id"],
            task_id=local["task_id"],
            revision=local["revision"],
            approved_reviewers=approved,
            changes_requested_reviewers=changes_requested,
            unresolved_blocking_reviews=unresolved_threads,
            checks=self._checks(status, check_runs, head_sha),
            branch_protected=True,
            required_checks_from_github=self._required_checks(protection),
            document_source_hash=local["document_source_hash"],
            reviewed_source_hash=local["reviewed_source_hash"],
            review_blockers=local["review_blockers"],
            changed_files=self._changed_files(files),
            secret_scan=await self._secret_scan(
                repository_config, current, secret_alerts, check_runs,
            ),
            quota_ok=local["quota_ok"],
            audit_ok=local["audit_ok"],
            service_account_valid=local["service_account_valid"],
            lease_valid=local["lease_valid"],
            bound_run_id=local["bound_run_id"],
            bound_task_id=local["bound_task_id"],
            bound_revision=local["bound_revision"],
            bound_head_sha=local["head_sha"],
            bound_base_sha=local["base_sha"],
            requested_merge_method=local["requested_merge_method"],
        )

    async def fetch_merge_state(self, repository, number):
        self._validate_repository_number(repository, number)
        pr = await self._get_json(f"/repos/{repository}/pulls/{number}")
        current = self._pr_facts(pr, repository, number)
        merge_commit = pr.get("merge_commit_sha")
        if merge_commit is None:
            merge_commit = ""
        if merge_commit and not _valid_sha(merge_commit):
            raise ValueError("incomplete or invalid GitHub merge commit")
        if current["merged"] and not merge_commit:
            raise ValueError("merged GitHub pull request has no verifiable merge commit")
        return MergeState(
            current["merged"], merge_commit, current["head_sha"], current["base_ref"],
        )

    async def merge(
        self, repository, number, expected_head_sha, merge_method, idempotency_key,
    ):
        self._validate_repository_number(repository, number)
        if not _valid_sha(expected_head_sha):
            raise ValueError("expected head SHA must be a full lowercase commit SHA")
        if merge_method not in _MERGE_METHODS:
            raise ValueError("unsupported GitHub merge method")
        if not _nonempty_text(idempotency_key):
            raise ValueError("merge idempotency key is required")
        response = await self._request(
            "PUT",
            f"/repos/{repository}/pulls/{number}/merge",
            json={"sha": expected_head_sha, "merge_method": merge_method},
            headers={"Idempotency-Key": idempotency_key},
            allowed_statuses={405},
        )
        if response.status_code == 405:
            raise ValueError("GitHub rejected merge; reconcile current PR facts")
        body = self._json(response)
        if not isinstance(body, dict) or body.get("merged") is not True:
            raise ValueError("GitHub did not return a verified merge result")
        if not _valid_sha(body.get("sha")):
            raise ValueError("GitHub merge result has no verifiable merge commit")
        return MergeState(True, body["sha"], expected_head_sha, "")
