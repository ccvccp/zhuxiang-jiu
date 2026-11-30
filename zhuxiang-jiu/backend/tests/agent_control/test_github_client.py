import copy
import json
from dataclasses import asdict

import httpx
import pytest

from agent_control.github_client import GitHubClient, GitHubFactsUnavailable
from agent_control.merge_policy import MergePolicy, evaluate


BASE_URL = "https://api.github.test"
REPOSITORY = "test/repo"
NUMBER = 12
HEAD_SHA = "a" * 40
BASE_SHA = "c" * 40
MERGE_COMMIT = "d" * 40
TOKEN = "test-token-CANARY"


def valid_binding():
    return {
        "repository_id": 99,
        "pull_request": NUMBER,
        "run_id": "run-1",
        "task_id": "task-1",
        "revision": 2,
        "head_sha": HEAD_SHA,
        "base_sha": BASE_SHA,
        "document_source_hash": "doc-1",
        "quota_ok": True,
        "audit_ok": True,
        "service_account_valid": True,
        "lease_valid": True,
        "requested_merge_method": "squash",
    }


def valid_document():
    return {
        "source_hash": "doc-1",
        "review_blockers": (),
        "unresolved_blocking_reviews": 0,
    }


def github_payloads():
    return {
        f"/repos/{REPOSITORY}/pulls/{NUMBER}": {
            "number": NUMBER,
            "state": "open",
            "merged": False,
            "head": {"sha": HEAD_SHA},
            "base": {
                "ref": "main",
                "sha": BASE_SHA,
                "repo": {"id": 99, "full_name": REPOSITORY},
            },
            "user": {"login": "alice"},
        },
        f"/repos/{REPOSITORY}/pulls/{NUMBER}/reviews": [
            {
                "id": 1,
                "state": "CHANGES_REQUESTED",
                "commit_id": HEAD_SHA,
                "user": {"login": "bob"},
            },
            {
                "id": 2,
                "state": "APPROVED",
                "commit_id": HEAD_SHA,
                "user": {"login": "bob"},
            },
        ],
        f"/repos/{REPOSITORY}/pulls/{NUMBER}/comments": [],
        f"/repos/{REPOSITORY}/commits/{HEAD_SHA}/status": {
            "state": "success",
            "sha": HEAD_SHA,
            "total_count": 1,
            "statuses": [{"context": "pytest", "state": "success"}],
        },
        f"/repos/{REPOSITORY}/commits/{HEAD_SHA}/check-runs": {
            "total_count": 2,
            "check_runs": [
                {
                    "name": "ruff",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": HEAD_SHA,
                },
                {
                    "name": "secret-scanning",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": HEAD_SHA,
                },
            ],
        },
        f"/repos/{REPOSITORY}/branches/main/protection": {
            "required_status_checks": {
                "contexts": ["pytest"],
                "checks": [{"context": "ruff", "app_id": 1}],
            },
        },
        f"/repos/{REPOSITORY}/pulls/{NUMBER}/files": [
            {"filename": "src/example.py"},
        ],
        f"/repos/{REPOSITORY}": {
            "id": 99,
            "full_name": REPOSITORY,
            "security_and_analysis": {"secret_scanning": {"status": "enabled"}},
        },
        f"/repos/{REPOSITORY}/secret-scanning/alerts": [],
        "/graphql": {
            "data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [],
            }}}},
        },
    }


def make_transport(payloads=None, *, failures=None, page_sets=None, requests=None):
    payloads = github_payloads() if payloads is None else payloads
    failures = failures or {}
    page_sets = page_sets or {}
    seen = [] if requests is None else requests

    def handler(request):
        seen.append(request)
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert request.headers["Accept"] == "application/vnd.github+json"
        path = request.url.path
        if path in failures:
            failure = failures[path]
            if isinstance(failure, Exception):
                raise failure
            status, body, headers = failure
            return httpx.Response(status, json=body, headers=headers, request=request)
        if path in page_sets:
            key, pages = page_sets[path]
            page = int(request.url.params.get("page", "1"))
            items = pages[page - 1]
            headers = {}
            if page < len(pages):
                next_url = f"{BASE_URL}{path}?per_page=100&page={page + 1}"
                headers["Link"] = f'<{next_url}>; rel="next"'
            if key is None:
                body = items
            else:
                body = payloads[path]
                body[key] = items
                body["total_count"] = sum(len(part) for part in pages)
            return httpx.Response(200, json=body, headers=headers, request=request)
        if path not in payloads:
            return httpx.Response(404, json={"message": "not found"}, request=request)
        return httpx.Response(200, json=payloads[path], request=request)

    return httpx.MockTransport(handler)


_DEFAULT_CURRENT_EXECUTION = object()


def valid_current_execution():
    return {"run_id": "run-1", "task_id": "task-1", "revision": 2}


async def fetch_snapshot(
    transport, binding=None, document=None, current_execution=_DEFAULT_CURRENT_EXECUTION,
):
    if current_execution is _DEFAULT_CURRENT_EXECUTION:
        current_execution = valid_current_execution()
    async with GitHubClient(
        base_url=BASE_URL, token=TOKEN, transport=transport,
    ) as client:
        return await client.fetch_snapshot(
            REPOSITORY,
            NUMBER,
            valid_binding() if binding is None else binding,
            valid_document() if document is None else document,
            current_execution=current_execution,
        )


async def test_current_execution_is_a_required_keyword_only_fact_source():
    requests = []
    async with GitHubClient(
        base_url=BASE_URL, token=TOKEN, transport=make_transport(requests=requests),
    ) as client:
        with pytest.raises(TypeError, match="current_execution"):
            await client.fetch_snapshot(
                REPOSITORY, NUMBER, valid_binding(), valid_document(),
            )
    assert requests == []


@pytest.mark.parametrize("missing", ["run_id", "task_id", "revision"])
async def test_current_execution_fields_are_all_required(missing):
    current_execution = valid_current_execution()
    del current_execution[missing]
    requests = []

    with pytest.raises(ValueError, match="local facts") as caught:
        await fetch_snapshot(
            make_transport(requests=requests), current_execution=current_execution,
        )
    assert requests == []
    assert "run-1" not in str(caught.value)
    assert "task-1" not in str(caught.value)


@pytest.mark.parametrize("revision", [0, -1, True, 1.0, "2", None])
async def test_current_execution_revision_must_be_a_positive_integer(revision):
    current_execution = valid_current_execution()
    current_execution["revision"] = revision
    requests = []

    with pytest.raises(ValueError, match="local facts"):
        await fetch_snapshot(
            make_transport(requests=requests), current_execution=current_execution,
        )
    assert requests == []


@pytest.mark.parametrize(("field", "current_value", "bound_value"), [
    ("run_id", "run-2", "run-1"),
    ("task_id", "task-2", "task-1"),
    ("revision", 3, 2),
])
async def test_current_execution_mismatch_is_preserved_and_evaluate_blocks(
    field, current_value, bound_value,
):
    current_execution = valid_current_execution()
    current_execution[field] = current_value

    snapshot = await fetch_snapshot(
        make_transport(), current_execution=current_execution,
    )

    assert getattr(snapshot, field) == current_value
    assert getattr(snapshot, "bound_" + field) == bound_value
    decision = evaluate(MergePolicy("v1", REPOSITORY, mode="enforced"), snapshot)
    assert decision.eligible is False
    assert "run_binding_mismatch" in decision.blockers


async def test_snapshot_contains_current_binding_base_sha_merge_method_and_all_facts():
    requests = []
    snapshot = await fetch_snapshot(make_transport(requests=requests))

    assert snapshot.repository == REPOSITORY
    assert snapshot.repository_id == 99
    assert snapshot.number == NUMBER
    assert snapshot.run_id == snapshot.bound_run_id == "run-1"
    assert snapshot.task_id == snapshot.bound_task_id == "task-1"
    assert snapshot.revision == snapshot.bound_revision == 2
    assert evaluate(
        MergePolicy("v1", REPOSITORY, mode="enforced"), snapshot,
    ).eligible is True
    assert snapshot.head_sha == snapshot.bound_head_sha == HEAD_SHA
    assert snapshot.base_sha == snapshot.bound_base_sha == BASE_SHA
    assert snapshot.base_ref == "main"
    assert snapshot.base_repository == REPOSITORY
    assert snapshot.author == "alice"
    assert snapshot.approved_reviewers == ("bob",)
    assert snapshot.changes_requested_reviewers == ()
    assert snapshot.checks == {
        "pytest": "success", "ruff": "success", "secret-scanning": "success",
    }
    assert snapshot.branch_protected is True
    assert snapshot.required_checks_from_github == ("pytest", "ruff")
    assert snapshot.document_source_hash == snapshot.reviewed_source_hash == "doc-1"
    assert snapshot.review_blockers == ()
    assert snapshot.changed_files == ("src/example.py",)
    assert snapshot.secret_scan == "passed"
    assert snapshot.quota_ok is True
    assert snapshot.audit_ok is True
    assert snapshot.service_account_valid is True
    assert snapshot.lease_valid is True
    assert snapshot.requested_merge_method == "squash"
    assert TOKEN not in json.dumps(asdict(snapshot))
    assert len(requests) == 10


async def test_all_list_and_wrapped_endpoints_follow_every_next_link():
    reviews_path = f"/repos/{REPOSITORY}/pulls/{NUMBER}/reviews"
    comments_path = f"/repos/{REPOSITORY}/pulls/{NUMBER}/comments"
    files_path = f"/repos/{REPOSITORY}/pulls/{NUMBER}/files"
    status_path = f"/repos/{REPOSITORY}/commits/{HEAD_SHA}/status"
    checks_path = f"/repos/{REPOSITORY}/commits/{HEAD_SHA}/check-runs"
    requests = []
    transport = make_transport(
        requests=requests,
        page_sets={
            reviews_path: (None, [[{
                "id": 1, "state": "CHANGES_REQUESTED", "commit_id": HEAD_SHA,
                "user": {"login": "carol"},
            }], [{
                "id": 2, "state": "APPROVED", "commit_id": HEAD_SHA,
                "user": {"login": "bob"},
            }]]),
            comments_path: (None, [[{"id": 1}], [{"id": 2}]]),
            files_path: (None, [[{"filename": "one.py"}], [{"filename": "two.py"}]]),
            status_path: ("statuses", [
                [{"context": "pytest", "state": "success"}],
                [{"context": "coverage", "state": "success"}],
            ]),
            checks_path: ("check_runs", [
                [{"name": "ruff", "status": "completed", "conclusion": "success",
                  "head_sha": HEAD_SHA}],
                [{"name": "mypy", "status": "completed", "conclusion": "success",
                  "head_sha": HEAD_SHA}],
            ]),
        },
    )

    snapshot = await fetch_snapshot(transport)

    assert snapshot.approved_reviewers == ("bob",)
    assert snapshot.changes_requested_reviewers == ("carol",)
    assert snapshot.changed_files == ("one.py", "two.py")
    assert snapshot.checks == {
        "pytest": "success", "coverage": "success", "ruff": "success", "mypy": "success",
    }
    for path in (reviews_path, comments_path, files_path, status_path, checks_path):
        pages = [request.url.params.get("page", "1") for request in requests
                 if request.url.path == path]
        assert pages == ["1", "2"]


@pytest.mark.parametrize(
    ("status", "conclusion"),
    [("completed", "failure"), ("completed", "timed_out"), ("in_progress", None)],
)
async def test_failed_or_pending_checks_are_preserved_not_normalized(status, conclusion):
    payloads = github_payloads()
    run = payloads[f"/repos/{REPOSITORY}/commits/{HEAD_SHA}/check-runs"]["check_runs"][0]
    run["status"] = status
    run["conclusion"] = conclusion

    snapshot = await fetch_snapshot(make_transport(payloads))

    expected = conclusion if status == "completed" else status
    assert snapshot.checks["ruff"] == expected
    decision = evaluate(
        MergePolicy("v1", REPOSITORY, mode="enforced", required_checks=("ruff",)),
        snapshot,
    )
    assert not decision.eligible
    assert "required_checks_not_green" in decision.blockers


async def test_missing_required_check_remains_missing_for_policy_evaluation():
    payloads = github_payloads()
    status_path = f"/repos/{REPOSITORY}/commits/{HEAD_SHA}/status"
    payloads[status_path]["statuses"] = []
    payloads[status_path]["total_count"] = 0

    snapshot = await fetch_snapshot(make_transport(payloads))

    assert "pytest" not in snapshot.checks
    assert snapshot.checks["ruff"] == "success"
    assert "required_checks_not_green" in evaluate(
        MergePolicy("v1", REPOSITORY, mode="enforced"), snapshot,
    ).blockers


@pytest.mark.parametrize("status_code", [401, 403, 404, 429, 500, 502])
async def test_http_facts_errors_fail_closed_and_redact_sensitive_content(status_code):
    path = f"/repos/{REPOSITORY}/pulls/{NUMBER}/reviews"
    secret_payload = f"payload-CANARY-{TOKEN}"
    transport = make_transport(failures={
        path: (status_code, {"message": secret_payload}, {}),
    })

    with pytest.raises(GitHubFactsUnavailable) as caught:
        await fetch_snapshot(transport)

    message = str(caught.value)
    assert str(status_code) in message
    assert TOKEN not in message
    assert secret_payload not in message
    assert "Authorization" not in message


async def test_rate_limit_header_on_success_still_blocks_snapshot():
    path = f"/repos/{REPOSITORY}/pulls/{NUMBER}/reviews"
    transport = make_transport(failures={
        path: (200, [], {"X-RateLimit-Remaining": "0"}),
    })

    with pytest.raises(GitHubFactsUnavailable, match="rate limit"):
        await fetch_snapshot(transport)


async def test_snapshot_timeout_is_not_converted_to_empty_or_successful_facts():
    path = f"/repos/{REPOSITORY}/pulls/{NUMBER}/reviews"
    transport = make_transport(failures={path: httpx.ReadTimeout("timeout")})

    with pytest.raises(httpx.ReadTimeout):
        await fetch_snapshot(transport)


@pytest.mark.parametrize(
    "protection",
    [
        {},
        {"required_status_checks": None},
        {"required_status_checks": {}},
        {"required_status_checks": {"contexts": "pytest"}},
        {"required_status_checks": {"contexts": [""]}},
        {"required_status_checks": {"contexts": [], "checks": {}}},
    ],
)
async def test_missing_or_malformed_branch_protection_blocks(protection):
    payloads = github_payloads()
    payloads[f"/repos/{REPOSITORY}/branches/main/protection"] = protection

    with pytest.raises(ValueError, match="branch protection"):
        await fetch_snapshot(make_transport(payloads))


@pytest.mark.parametrize("secret_config", [
    {},
    {"security_and_analysis": {}},
    {"security_and_analysis": {"secret_scanning": {}}},
    {"security_and_analysis": {"secret_scanning": {"status": True}}},
])
async def test_missing_or_malformed_secret_scanning_config_blocks(secret_config):
    payloads = github_payloads()
    payloads[f"/repos/{REPOSITORY}"] = {
        "id": 99, "full_name": REPOSITORY, **secret_config,
    }

    with pytest.raises(ValueError, match="secret scanning"):
        await fetch_snapshot(make_transport(payloads))


@pytest.mark.parametrize("missing", [
    "repository_id", "pull_request", "run_id", "task_id", "revision", "head_sha",
    "base_sha", "document_source_hash", "quota_ok", "audit_ok",
    "service_account_valid", "lease_valid", "requested_merge_method",
])
async def test_every_required_binding_fact_is_explicit(missing):
    binding = valid_binding()
    del binding[missing]
    requests = []

    with pytest.raises(ValueError, match="local facts"):
        await fetch_snapshot(make_transport(requests=requests), binding=binding)
    assert requests == []


@pytest.mark.parametrize("missing", [
    "source_hash", "review_blockers", "unresolved_blocking_reviews",
])
async def test_every_required_document_review_fact_is_explicit(missing):
    document = valid_document()
    del document[missing]

    with pytest.raises(ValueError, match="local facts"):
        await fetch_snapshot(make_transport(), document=document)


@pytest.mark.parametrize("field", [
    "quota_ok", "audit_ok", "service_account_valid", "lease_valid",
])
async def test_boolean_facts_require_real_booleans_and_preserve_verified_false(field):
    binding = valid_binding()
    binding[field] = 1
    with pytest.raises(ValueError, match="local facts"):
        await fetch_snapshot(make_transport(), binding=binding)

    binding[field] = False
    snapshot = await fetch_snapshot(make_transport(), binding=binding)
    assert getattr(snapshot, field) is False


async def test_malformed_paginated_response_fails_closed_without_secret_leak():
    path = f"/repos/{REPOSITORY}/pulls/{NUMBER}/files"
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == path:
            if request.url.params.get("page") == "2":
                return httpx.Response(200, content=(
                    f'{{"secret":"{TOKEN}"}}'.encode()
                ), headers={"Content-Type": "application/json"}, request=request)
            return httpx.Response(200, json=[{"filename": "one.py"}], headers={
                "Link": f'<{BASE_URL}{path}?page=2>; rel="next"',
            }, request=request)
        return httpx.Response(
            200, json=github_payloads()[request.url.path], request=request,
        )

    with pytest.raises(ValueError) as caught:
        await fetch_snapshot(httpx.MockTransport(handler))
    assert TOKEN not in str(caught.value)
    assert len([request for request in requests if request.url.path == path]) == 2


async def test_pagination_loop_fails_closed():
    path = f"/repos/{REPOSITORY}/pulls/{NUMBER}/files"

    def handler(request):
        if request.url.path == path:
            return httpx.Response(200, json=[], headers={
                "Link": f'<{BASE_URL}{path}?page=2>; rel="next"',
            }, request=request)
        return httpx.Response(
            200, json=github_payloads()[request.url.path], request=request,
        )

    with pytest.raises(ValueError, match="pagination"):
        await fetch_snapshot(httpx.MockTransport(handler))


async def test_next_link_cannot_redirect_authorization_to_another_origin():
    path = f"/repos/{REPOSITORY}/pulls/{NUMBER}/files"

    def handler(request):
        if request.url.path == path:
            return httpx.Response(200, json=[], headers={
                "Link": '<https://attacker.invalid/steal>; rel="next"',
            }, request=request)
        return httpx.Response(
            200, json=github_payloads()[request.url.path], request=request,
        )

    with pytest.raises(ValueError, match="pagination"):
        await fetch_snapshot(httpx.MockTransport(handler))


async def test_merge_passes_expected_head_method_and_idempotency_key_exactly():
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "PUT"
        assert request.url.path == f"/repos/{REPOSITORY}/pulls/{NUMBER}/merge"
        return httpx.Response(200, json={
            "merged": True, "sha": MERGE_COMMIT, "message": "merged",
        }, request=request)

    async with GitHubClient(
        base_url=BASE_URL, token=TOKEN, transport=httpx.MockTransport(handler),
    ) as client:
        state = await client.merge(
            REPOSITORY, NUMBER, HEAD_SHA, "rebase", "merge-op-1",
        )

    request = requests[0]
    assert json.loads(request.content) == {"sha": HEAD_SHA, "merge_method": "rebase"}
    assert request.headers["Idempotency-Key"] == "merge-op-1"
    assert state.merged is True
    assert state.merge_commit == MERGE_COMMIT
    assert state.head_sha == HEAD_SHA


async def test_merge_timeout_is_exposed_for_reconciliation():
    def handler(request):
        raise httpx.ReadTimeout("timeout", request=request)

    async with GitHubClient(
        base_url=BASE_URL, token=TOKEN, transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.merge(REPOSITORY, NUMBER, HEAD_SHA, "squash", "merge-op-1")


async def test_merge_405_requires_reconciliation_without_echoing_response():
    def handler(request):
        return httpx.Response(405, json={"message": f"blocked {TOKEN}"}, request=request)

    async with GitHubClient(
        base_url=BASE_URL, token=TOKEN, transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(ValueError, match="reconcile") as caught:
            await client.merge(REPOSITORY, NUMBER, HEAD_SHA, "squash", "merge-op-1")
    assert TOKEN not in str(caught.value)


@pytest.mark.parametrize("body", [
    {"merged": False, "sha": MERGE_COMMIT},
    {"merged": True},
    {"merged": "true", "sha": MERGE_COMMIT},
])
async def test_malformed_merge_success_is_never_fabricated(body):
    def handler(request):
        return httpx.Response(200, json=body, request=request)

    async with GitHubClient(
        base_url=BASE_URL, token=TOKEN, transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(ValueError):
            await client.merge(REPOSITORY, NUMBER, HEAD_SHA, "squash", "merge-op-1")


async def test_fetch_merge_state_returns_only_verified_current_fields():
    async with GitHubClient(
        base_url=BASE_URL, token=TOKEN, transport=make_transport(),
    ) as client:
        state = await client.fetch_merge_state(REPOSITORY, NUMBER)
    assert state.merged is False
    assert state.merge_commit == ""
    assert state.head_sha == HEAD_SHA
    assert state.base_ref == "main"


async def test_async_context_closes_client_and_empty_token_is_rejected():
    transport = make_transport()
    client = GitHubClient(base_url=BASE_URL, token=TOKEN, transport=transport)
    async with client as entered:
        assert entered is client
        assert not client.client.is_closed
    assert client.client.is_closed
    with pytest.raises(ValueError, match="token"):
        GitHubClient(base_url=BASE_URL, token="", transport=transport)


async def test_I14_empty_alerts_without_current_head_completion_evidence_do_not_pass():
    payloads = github_payloads()
    checks_path = f"/repos/{REPOSITORY}/commits/{HEAD_SHA}/check-runs"
    payloads[checks_path]["check_runs"] = [
        run for run in payloads[checks_path]["check_runs"]
        if run["name"] != "secret-scanning"
    ]
    payloads[checks_path]["total_count"] = 1
    snapshot = await fetch_snapshot(make_transport(payloads))
    assert snapshot.secret_scan != "passed"


@pytest.mark.parametrize("status,conclusion", [
    ("queued", None),
    ("in_progress", None),
    ("completed", "failure"),
    ("completed", "timed_out"),
])
async def test_I14_incomplete_or_unsuccessful_secret_scan_cannot_pass(status, conclusion):
    payloads = github_payloads()
    checks_path = f"/repos/{REPOSITORY}/commits/{HEAD_SHA}/check-runs"
    scan = next(
        run for run in payloads[checks_path]["check_runs"]
        if run["name"] == "secret-scanning"
    )
    scan["status"] = status
    scan["conclusion"] = conclusion
    snapshot = await fetch_snapshot(make_transport(payloads))
    assert snapshot.secret_scan != "passed"


async def test_I14_secret_scan_evidence_for_another_head_fails_closed():
    payloads = github_payloads()
    checks_path = f"/repos/{REPOSITORY}/commits/{HEAD_SHA}/check-runs"
    scan = next(
        run for run in payloads[checks_path]["check_runs"]
        if run["name"] == "secret-scanning"
    )
    scan["head_sha"] = "b" * 40
    with pytest.raises(ValueError, match="check"):
        await fetch_snapshot(make_transport(payloads))
