import json
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import IntegrityError

from .auth import require_principal
from .chapters import ChapterEditConflict
from .operations import ControlOperations
from .rbac import AuthorizationDenied, RequestValidationError

router = APIRouter(prefix="/api/agent-control", tags=["Agent 控制面"])


class TaskOperation(BaseModel):
    expectedVersion: int = Field(ge=1)
    requestId: str = Field(min_length=8, max_length=128)
    reason: str = Field(min_length=1, max_length=500)
    reauthToken: str | None = Field(default=None, max_length=512)

    @field_validator("reason")
    @classmethod
    def trimmed_reason(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("reason must contain non-whitespace text")
        return value


class GrantOperation(BaseModel):
    operation: Literal["grant", "revoke"] = "grant"
    expectedVersion: int = Field(ge=1)
    requestId: str = Field(min_length=8, max_length=128)
    reauthToken: str = Field(min_length=8, max_length=512)
    reason: str = Field(min_length=1, max_length=500)
    targetUserId: int | None = Field(default=None, ge=1)
    role: str | None = Field(default=None, max_length=64)
    scope: dict = Field(default_factory=dict)
    grantId: str | None = Field(default=None, max_length=64)

    @field_validator("reason")
    @classmethod
    def trimmed_reason(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("reason must contain non-whitespace text")
        return value


class ChapterOperation(BaseModel):
    expectedVersion: int = Field(ge=0)
    requestId: str = Field(min_length=8, max_length=128)
    reauthToken: str = Field(min_length=8, max_length=512)
    expectedSourceHash: str = Field(pattern=r"^[0-9a-f]{64}$")
    updates: dict


class ProtectedOperation(BaseModel):
    expectedVersion: int = Field(ge=1)
    requestId: str = Field(min_length=8, max_length=128)
    reauthToken: str = Field(min_length=8, max_length=512)
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def trimmed_reason(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("reason must contain non-whitespace text")
        return value


class PolicyOperation(ProtectedOperation):
    policyKey: str = Field(min_length=3, max_length=200)
    repositoryId: int = Field(ge=1)
    config: dict = Field(default_factory=dict)
    enabled: bool = False


class QuotaOperation(ProtectedOperation):
    maxConcurrency: int | None = Field(default=None, ge=0)
    maxModelCalls: int | None = Field(default=None, ge=0)
    maxTokens: int | None = Field(default=None, ge=0)
    maxRuntimeSeconds: int | None = Field(default=None, ge=0)
    maxGithubCalls: int | None = Field(default=None, ge=0)


class EmergencyStopOperation(ProtectedOperation):
    operation: Literal["stop", "revoke"] = "stop"
    scopeType: Literal["global", "repository", "environment"]
    scopeKey: str = Field(default="", max_length=128)
    repositoryId: int | None = Field(default=None, ge=1)


class NotificationRetryOperation(ProtectedOperation):
    pass


class DeploymentStepInput(BaseModel):
    step_id: str = Field(min_length=2, max_length=101)
    driver: str = Field(min_length=1, max_length=64)
    arguments: dict = Field(default_factory=dict)
    reversible: bool
    safe_point: bool = True


class DeploymentPlanInput(BaseModel):
    runId: str = Field(min_length=1, max_length=128)
    environment: str = Field(min_length=2, max_length=63)
    mergeCommit: str = Field(pattern=r"^[0-9a-f]{40}$")
    steps: list[DeploymentStepInput] = Field(min_length=1)
    healthChecks: list[DeploymentStepInput] = Field(min_length=1)
    rollbackSteps: list[DeploymentStepInput] = Field(default_factory=list)
    irreversibleSteps: list[DeploymentStepInput] = Field(default_factory=list)
    expectedRevision: int = Field(ge=1)


class DeploymentSummaryOperation(BaseModel):
    plan: DeploymentPlanInput
    reauthToken: str = Field(min_length=8, max_length=512)


class DeploymentApprovalOperation(ProtectedOperation):
    plan: DeploymentPlanInput
    confirmation: str = Field(min_length=1, max_length=500)


class DeploymentExecuteOperation(ProtectedOperation):
    approvalId: str
    planHash: str = Field(pattern=r"^[0-9a-f]{64}$")
    dryRun: Literal[True] = True
    production: Literal[False] = False


def _deployment_plan(data, expected_version=None):
    from .deployment_contracts import DeploymentPlan, DeploymentStep

    if expected_version is not None and data.expectedRevision != expected_version:
        raise RequestValidationError("expectedVersion must match plan.expectedRevision")

    def steps(values):
        return tuple(DeploymentStep(
            step_id=value.step_id, driver=value.driver, arguments=value.arguments,
            reversible=value.reversible, safe_point=value.safe_point,
        ) for value in values)

    return DeploymentPlan(
        run_id=data.runId, environment=data.environment,
        merge_commit=data.mergeCommit, steps=steps(data.steps),
        health_checks=steps(data.healthChecks),
        rollback_steps=steps(data.rollbackSteps),
        irreversible_steps=steps(data.irreversibleSteps),
        expected_revision=data.expectedRevision,
    )


async def _principal(token):
    if not token:
        raise HTTPException(status_code=401, detail="a verified administrator session is required")
    try:
        return await require_principal(token)
    except AuthorizationDenied as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


def _operations(request):
    operations = getattr(request.app.state, "agent_control_operations", None)
    if operations is None:
        operations = request.app.state.agent_control_operations_factory()
        request.app.state.agent_control_operations = operations
    return operations


async def _result(call):
    try:
        return {"success": True, "data": await call()}
    except HTTPException:
        raise
    except AuthorizationDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=exc.args[0]) from exc
    except ChapterEditConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RequestValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="database uniqueness conflict") from exc


def _cursor(value):
    if value is None:
        return None
    if not value.isdigit() or int(value) < 1:
        raise HTTPException(status_code=422, detail="cursor must be a positive audit sequence")
    return int(value)


def _audit_filters(action, from_time, to_time, request_id, result, cursor):
    return {
        "action": action, "from_time": from_time, "to_time": to_time,
        "request_id": request_id, "result": result, "cursor": _cursor(cursor),
    }


@router.get("/session")
async def get_session(
    request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).get_session(principal))


@router.get("/runs")
async def list_runs(
    request: Request, limit: int = Query(default=200, ge=1, le=500),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).list_runs(principal, limit))


@router.get("/runs/{run_id}")
async def get_run(
    run_id: str, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).get_run(principal, run_id))


@router.get("/tasks")
async def list_tasks(
    request: Request, limit: int = Query(default=200, ge=1, le=500),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).list_tasks(principal, limit))


@router.get("/tasks/{task_id}/attempts")
async def list_attempts(
    task_id: str, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).list_attempts(principal, task_id))


@router.get("/nodes")
async def list_nodes(
    request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).list_nodes(principal))


@router.get("/cluster")
async def get_cluster(
    request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).get_cluster(principal))


@router.get("/schedules")
async def list_schedules(
    request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).list_schedules(principal))


@router.get("/grants")
async def list_grants(
    request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).list_grants(principal))


@router.get("/quotas")
async def list_quotas(
    request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).list_quotas(principal))


@router.get("/notifications")
async def list_notifications(
    request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).list_notifications(principal))


@router.get("/audit")
async def list_audit(
    request: Request, limit: int = Query(default=200, ge=1, le=500),
    action: str | None = Query(default=None, max_length=128),
    from_time: datetime | None = Query(default=None, alias="from"),
    to_time: datetime | None = Query(default=None, alias="to"),
    request_id: str | None = Query(default=None, alias="requestId", max_length=200),
    result: str | None = Query(default=None, max_length=64),
    cursor: str | None = Query(default=None, max_length=32),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    filters = _audit_filters(action, from_time, to_time, request_id, result, cursor)
    rows, next_cursor = await _operations(request).list_audit(principal, limit, **filters)
    return {"success": True, "data": rows, "meta": {
        "nextCursor": next_cursor, "limit": limit, "readOnly": True,
    }}


@router.get("/audit/export")
async def export_audit(
    request: Request,
    action: str | None = Query(default=None, max_length=128),
    from_time: datetime | None = Query(default=None, alias="from"),
    to_time: datetime | None = Query(default=None, alias="to"),
    request_id: str | None = Query(default=None, alias="requestId", max_length=200),
    result: str | None = Query(default=None, max_length=64),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    filters = _audit_filters(action, from_time, to_time, request_id, result, None)
    payload = await _operations(request).export_audit(principal, **filters)
    return Response(
        content=json.dumps({"success": True, **payload}, ensure_ascii=False),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="agent-control-audit.json"'},
    )


async def _task_operation(request, token, operation, task_id, data):
    principal = await _principal(token)
    method = getattr(_operations(request), operation)
    return await _result(lambda: method(
        principal, task_id, data.expectedVersion, data.requestId, data.reason,
    ))


@router.post("/tasks/{task_id}/pause")
async def pause_task(
    task_id: str, data: TaskOperation, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    return await _task_operation(request, x_admin_token, "pause", task_id, data)


@router.post("/tasks/{task_id}/resume")
async def resume_task(
    task_id: str, data: TaskOperation, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    return await _task_operation(request, x_admin_token, "resume", task_id, data)


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(
    task_id: str, data: TaskOperation, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    return await _task_operation(request, x_admin_token, "cancel", task_id, data)


@router.post("/tasks/{task_id}/retry")
async def retry_task(
    task_id: str, data: TaskOperation, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    return await _task_operation(request, x_admin_token, "retry", task_id, data)


@router.post("/grants")
async def change_grant(
    data: GrantOperation, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    operations = _operations(request)
    if data.operation == "grant":
        if data.targetUserId is None or data.role is None:
            raise HTTPException(status_code=422, detail="targetUserId and role are required")
        return await _result(lambda: operations.grant(
            principal, data.expectedVersion, data.requestId, data.reauthToken,
            data.targetUserId, data.role, data.scope, data.reason,
        ))
    if data.grantId is None:
        raise HTTPException(status_code=422, detail="grantId is required")
    return await _result(lambda: operations.revoke(
        principal, data.grantId, data.expectedVersion, data.requestId,
        data.reauthToken, data.reason,
    ))


@router.post("/chapters/{run_id}")
async def edit_chapters(
    run_id: str, data: ChapterOperation, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).edit_chapters(
        principal, run_id, data.expectedVersion, data.expectedSourceHash,
        data.updates, data.requestId, data.reauthToken,
    ))


@router.post("/policies")
async def edit_policy(
    data: PolicyOperation, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).edit_policy(
        principal, data.expectedVersion, data.requestId, data.reauthToken,
        data.reason, data.policyKey, data.repositoryId, data.config, data.enabled,
    ))


@router.post("/quotas/{quota_id}")
async def adjust_quota(
    quota_id: str, data: QuotaOperation, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    names = (
        "maxConcurrency", "maxModelCalls", "maxTokens",
        "maxRuntimeSeconds", "maxGithubCalls",
    )
    limits = {name: getattr(data, name) for name in names if name in data.model_fields_set}
    return await _result(lambda: _operations(request).adjust_quota(
        principal, quota_id, data.expectedVersion, data.requestId,
        data.reauthToken, data.reason, limits,
    ))


@router.post("/emergency-stops")
async def change_emergency_stop(
    data: EmergencyStopOperation, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).change_emergency_stop(
        principal, data.expectedVersion, data.requestId, data.reauthToken,
        data.reason, data.operation, data.scopeType, data.scopeKey, data.repositoryId,
    ))


@router.post("/notifications/{delivery_id}/retry")
async def retry_notification(
    delivery_id: str, data: NotificationRetryOperation, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).retry_notification(
        principal, delivery_id, data.expectedVersion, data.requestId,
        data.reauthToken, data.reason,
    ))


@router.post("/deployments/summary")
async def deployment_summary(
    data: DeploymentSummaryOperation, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).deployment_summary(
        principal, _deployment_plan(data.plan), data.reauthToken,
    ))


@router.post("/deployments/approve")
async def approve_deployment(
    data: DeploymentApprovalOperation, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).approve_deployment(
        principal, _deployment_plan(data.plan, data.expectedVersion),
        data.reauthToken, data.confirmation, data.requestId,
    ))


@router.post("/deployments/execute")
async def execute_deployment(
    data: DeploymentExecuteOperation, request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
):
    principal = await _principal(x_admin_token)
    return await _result(lambda: _operations(request).request_deployment_execution(
        principal, data.approvalId, data.planHash, data.expectedVersion,
        data.requestId, data.reauthToken, data.reason, data.dryRun, data.production,
    ))


def register_agent_control_routes(app, operations_factory=None):
    app.state.agent_control_operations_factory = operations_factory or ControlOperations.from_env
    app.state.agent_control_operations = None
    app.include_router(router)

    if operations_factory is None:
        @app.on_event("shutdown")
        async def dispose_agent_control_operations():
            operations = getattr(app.state, "agent_control_operations", None)
            if operations is not None:
                await operations.dispose()
                app.state.agent_control_operations = None
