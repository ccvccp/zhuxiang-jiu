import hashlib
import json
import os
from dataclasses import replace
from datetime import datetime, UTC
from uuid import UUID

from sqlalchemy import text

from .audit import AuditService, lock_audit_chain, task_snapshot
from .chapters import ChapterEditConflict, ChapterService
from .config import ControlSettings
from .db import Database
from .quota import QuotaService
from .rbac import ACTION_ROLES, AuthorizationDenied, RBACService


_TASK_SOURCES = {
    "pause": ({"pending", "ready", "retry_wait", "leased", "running"}, "blocked"),
    "resume": ({"blocked"}, "ready"),
    "cancel": (
        {"pending", "ready", "retry_wait", "leased", "running", "blocked"},
        "cancelled",
    ),
    "retry": ({"failed"}, "ready"),
}


def _json_hash(value):
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def _uuid(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise KeyError("resource not found") from exc


class ControlOperations:
    def __init__(self, db, *, runs_root=None, chapter_updater=None):
        self.db = db
        self.runs_root = runs_root
        self.chapter_updater = chapter_updater
        self.audit = AuditService()
        self.rbac = RBACService(db)

    @classmethod
    def from_env(cls):
        return cls(
            Database(ControlSettings.from_env()),
            runs_root=os.environ.get("AGENT_CONTROL_RUNS_ROOT", ""),
        )

    async def dispose(self):
        await self.db.dispose()

    async def _claim_request(
        self, session, principal, action, resource_id, request_id, details,
        *, recover_incomplete=False,
    ):
        inserted = (await session.execute(text("""
            INSERT INTO control_requests(request_id,actor,action,resource_id,request_hash)
            VALUES(:request,:actor,:action,:resource,:hash)
            ON CONFLICT(request_id) DO NOTHING
            RETURNING request_id
        """), {
            "request": request_id,
            "actor": str(principal.user_id),
            "action": action,
            "resource": resource_id,
            "hash": _json_hash(details),
        })).scalar_one_or_none()
        if inserted is not None:
            return None
        existing = (await session.execute(text("""
            SELECT actor,action,resource_id,request_hash,response_json
            FROM control_requests WHERE request_id=:request FOR UPDATE
        """), {"request": request_id})).mappings().one()
        if existing["actor"] != str(principal.user_id):
            raise AuthorizationDenied("requestId belongs to a different administrator")
        if (existing["action"] != action or existing["resource_id"] != resource_id
                or existing["request_hash"] != _json_hash(details)):
            raise ValueError("requestId was already used for a different operation")
        if existing["response_json"] is None:
            if recover_incomplete:
                return {"state": "in_progress"}
            raise ValueError("requestId is still being processed")
        return dict(existing["response_json"])

    @staticmethod
    async def _complete_request(session, request_id, response):
        await session.execute(text("""
            UPDATE control_requests
            SET response_json=CAST(:response AS jsonb),completed_at=now()
            WHERE request_id=:request
        """), {"request": request_id, "response": _json(response)})

    async def _transition(
        self, principal, task_id, expected_version, request_id, reason, operation,
    ):
        try:
            return await self._transition_atomic(
                principal, task_id, expected_version, request_id, reason, operation,
            )
        except AuthorizationDenied:
            # The denied business transaction has rolled back. Persist only safe
            # request metadata in a new transaction, never credentials or payloads.
            normalized_id = _uuid(task_id)
            async with self.db.session() as session:
                await lock_audit_chain(session)
                task = (await session.execute(text(
                    "SELECT run_id FROM tasks WHERE id=:id"
                ), {"id": normalized_id})).mappings().one_or_none()
                details = {
                    "task_id": normalized_id, "request_id": request_id,
                    "operation": operation, "expected_version": expected_version,
                }
                await self.audit.append(
                    session, actor=str(principal.user_id), action=f"task.{operation}",
                    resource_type="task", resource_id=normalized_id,
                    run_id="" if task is None else task["run_id"], task_id=normalized_id,
                    request_id=request_id, result="denied", reason=reason,
                    payload=details,
                )
            raise

    async def _transition_atomic(
        self, principal, task_id, expected_version, request_id, reason, operation,
    ):
        task_id = _uuid(task_id)
        source_states, target = _TASK_SOURCES[operation]
        action = f"task.{operation}"
        details = {
            "expected_version": expected_version,
            "operation": operation,
            "reason": reason,
            "task_id": task_id,
        }
        async with self.db.session() as session:
            await lock_audit_chain(session)
            task = (await session.execute(text(
                "SELECT * FROM tasks WHERE id=:id FOR UPDATE"
            ), {"id": task_id})).mappings().one_or_none()
            if task is None:
                raise KeyError("task not found")
            replay = await self._claim_request(
                session, principal, action, task_id, request_id, details,
            )
            if replay is not None:
                return replay
            await self.rbac._require_in_session(
                session, principal, action, repository_id=task["repository_id"],
                run_id=task["run_id"],
            )
            if task["state_version"] != expected_version:
                raise ValueError("task state version conflict")
            if task["status"] not in source_states:
                raise ValueError(f"cannot {operation} from {task['status']}")

            attempt_id = task["current_attempt_id"]
            released = 0
            resumed_attempt = False
            if attempt_id is not None and operation in {"pause", "cancel", "resume"}:
                expected_attempt_states = (
                    {"paused"} if operation == "resume" else {"leased", "running"}
                )
                attempt = (await session.execute(text("""
                    SELECT id,status FROM task_attempts
                    WHERE id=:id AND task_id=:task AND status=ANY(:states)
                    FOR UPDATE
                """), {
                    "id": attempt_id, "task": task_id, "states": list(expected_attempt_states),
                })).mappings().one_or_none()
                if operation == "pause" and attempt is not None:
                    await session.execute(text("""
                        UPDATE task_attempts
                        SET status='paused',lease_expires_at=now(),heartbeat_at=now()
                        WHERE id=:id
                    """), {"id": attempt_id})
                elif operation == "cancel" and attempt is not None:
                    await session.execute(text("""
                        UPDATE task_attempts
                        SET status='cancelled',finished_at=now(),lease_expires_at=now()
                        WHERE id=:id
                    """), {"id": attempt_id})
                    released = await QuotaService(self.db).release_attempt_in_session(
                        session, task_id, attempt_id,
                    )
                elif operation == "resume" and attempt is not None:
                    resumed_attempt = True
                    await session.execute(text("""
                        UPDATE task_attempts
                        SET status='running',lease_expires_at=now()+interval '60 seconds',
                            heartbeat_at=now(),finished_at=NULL
                        WHERE id=:id
                    """), {"id": attempt_id})
                elif operation != "resume":
                    attempt_id = None

            if resumed_attempt:
                target = "running"
            clear_attempt = operation == "cancel" or (operation == "resume" and not resumed_attempt)
            after = (await session.execute(text("""
                UPDATE tasks
                SET status=:target,
                    current_attempt_id=CASE WHEN :clear_attempt THEN NULL ELSE current_attempt_id END,
                    state_version=state_version+1,updated_at=now()
                WHERE id=:id AND state_version=:version
                RETURNING *
            """), {
                "target": target, "clear_attempt": clear_attempt,
                "id": task_id, "version": expected_version,
            })).mappings().one()
            version = after["state_version"]
            response = {
                "taskId": task_id,
                "status": target,
                "version": version,
                "attemptId": str(after["current_attempt_id"]) if after["current_attempt_id"] else None,
            }
            safe_details = {
                "task_id": task_id, "request_id": request_id,
                "status": target, "version": version,
                "attempt_id": response["attemptId"],
                "attempt_disposition": (
                    "resumed" if resumed_attempt else
                    "paused" if operation == "pause" and attempt_id is not None else
                    "cancelled" if operation == "cancel" and attempt_id is not None else "none"
                ),
                "quota_reservations_released": released,
            }
            await self.audit.append(
                session, actor=principal.username, action=action,
                resource_type="task", resource_id=task_id, run_id=task["run_id"],
                task_id=task_id, request_id=request_id, result="allowed", reason=reason,
                before=task_snapshot(task), after=task_snapshot(after), payload=safe_details,
            )
            await self.audit.emit(
                session, topic=action, aggregate_id=task_id, payload=safe_details,
            )
            await self._complete_request(session, request_id, response)
            return response

    async def pause(self, principal, task_id, version, request_id, reason):
        return await self._transition(principal, task_id, version, request_id, reason, "pause")

    async def resume(self, principal, task_id, version, request_id, reason):
        return await self._transition(principal, task_id, version, request_id, reason, "resume")

    async def cancel(self, principal, task_id, version, request_id, reason):
        return await self._transition(principal, task_id, version, request_id, reason, "cancel")

    async def retry(self, principal, task_id, version, request_id, reason):
        return await self._transition(principal, task_id, version, request_id, reason, "retry")

    async def grant(
        self, principal, expected_version, request_id, reauth_token, target_user_id,
        role, scope, reason,
    ):
        if expected_version != 1:
            raise ValueError("a new role grant requires expectedVersion 1")
        repository_id, run_id, environment = self.rbac._scope(role, scope)
        normalized_scope = {
            "repository_id": repository_id, "run_id": run_id, "environment": environment,
        }
        resource_id = f"{target_user_id}:{role}"
        details = {
            "expected_version": expected_version,
            "target_user_id": target_user_id,
            "role": role,
            "scope": normalized_scope,
            "reason": reason,
        }
        async with self.db.session() as session:
            await lock_audit_chain(session)
            replay = await self._claim_request(
                session, principal, "role.grant", resource_id, request_id, details,
            )
            if replay is not None:
                return replay
            grant_id = await self.rbac.grant_in_session(
                session, principal, target_user_id, role, normalized_scope,
                reauth_token, request_id, reason=reason,
            )
            response = {
                "grantId": str(grant_id), "targetUserId": target_user_id,
                "role": role, "scope": normalized_scope, "version": 1,
            }
            await self._complete_request(session, request_id, response)
            return response

    async def revoke(
        self, principal, grant_id, expected_version, request_id, reauth_token, reason,
    ):
        grant_id = _uuid(grant_id)
        details = {
            "expected_version": expected_version, "grant_id": grant_id, "reason": reason,
        }
        async with self.db.session() as session:
            await lock_audit_chain(session)
            replay = await self._claim_request(
                session, principal, "role.revoke", grant_id, request_id, details,
            )
            if replay is not None:
                return replay
            await self.rbac.revoke_in_session(
                session, principal, grant_id, reauth_token, request_id,
                expected_version=expected_version, reason=reason,
            )
            response = {
                "grantId": grant_id, "revoked": True, "version": expected_version + 1,
            }
            await self._complete_request(session, request_id, response)
            return response

    async def edit_chapters(
        self, principal, run_id, expected_version, expected_source_hash, updates,
        request_id, reauth_token,
    ):
        if not self.runs_root:
            raise ValueError("AGENT_CONTROL_RUNS_ROOT is not configured")
        details = {
            "run_id": run_id,
            "expected_version": expected_version,
            "expected_source_hash": expected_source_hash,
            "updates": updates,
        }
        async with self.db.session() as session:
            replay = await self._claim_request(
                session, principal, "chapter.edit", run_id, request_id, details,
                recover_incomplete=True,
            )
        recovering = replay is not None and replay.get("state") == "in_progress"
        if replay is not None and not recovering:
            if replay.get("state") == "completed":
                return replay["data"]
            raise ChapterEditConflict("the original chapter edit did not complete")
        service = ChapterService(
            self.db, self.runs_root, updater=self.chapter_updater,
        )
        try:
            if recovering:
                result = await service.recover(
                    replace(principal, reauth_token=reauth_token),
                    run_id, expected_version, expected_source_hash, updates, request_id,
                )
            else:
                result = await service.edit(
                    replace(principal, reauth_token=reauth_token),
                    run_id, expected_version, expected_source_hash, updates, request_id,
                )
        except Exception as exc:
            if not recovering:
                async with self.db.session() as session:
                    await self._complete_request(session, request_id, {
                        "state": "failed", "errorType": type(exc).__name__,
                    })
            raise
        response = {
            "runId": result.run_id,
            "requestId": result.request_id,
            "beforeSourceHash": result.before_source_hash,
            "afterSourceHash": result.after_source_hash,
            "documentRevision": result.document_revision,
            "wordReady": result.word_ready,
            "result": result.result,
            "runRelativePath": result.run_relative_path,
        }
        async with self.db.session() as session:
            await self._complete_request(session, request_id, {
                "state": "completed", "data": response,
            })
        return response

    async def edit_policy(
        self, principal, expected_version, request_id, reauth_token, reason,
        policy_key, repository_id, config, enabled,
    ):
        if not isinstance(config, dict):
            raise ValueError("policy config must be an object")
        canonical_config = _json(config)
        details = {
            "expected_version": expected_version, "policy_key": policy_key,
            "repository_id": repository_id, "config_sha256": hashlib.sha256(
                canonical_config.encode("utf-8"),
            ).hexdigest(), "enabled": enabled, "reason": reason,
        }
        async with self.db.session() as session:
            await lock_audit_chain(session)
            replay = await self._claim_request(
                session, principal, "policy.edit", policy_key, request_id, details,
            )
            if replay is not None:
                return replay
            await self.rbac._require_in_session(
                session, principal, "policy.edit", repository_id=repository_id,
                reauth_token=reauth_token,
            )
            current = (await session.execute(text("""
                SELECT * FROM policies WHERE policy_key=:key
                ORDER BY created_at DESC,id DESC LIMIT 1 FOR UPDATE
            """), {"key": policy_key})).mappings().one_or_none()
            if current is None:
                if expected_version != 1:
                    raise ValueError("a new policy requires expectedVersion 1")
                numeric_version = 1
            else:
                try:
                    current_version = int(current["version"])
                except (TypeError, ValueError):
                    raise ValueError("stored policy version is not numeric") from None
                if current_version != expected_version:
                    raise ValueError("policy version conflict")
                numeric_version = current_version + 1
                await session.execute(text("""
                    UPDATE policies SET enabled=false WHERE id=:id
                """), {"id": current["id"]})
            row = (await session.execute(text("""
                INSERT INTO policies(
                  policy_key,version,config_json,enabled,created_by
                ) VALUES(
                  :key,:version,CAST(:config AS jsonb),:enabled,:actor
                ) RETURNING id,policy_key,version,enabled,created_at
            """), {
                "key": policy_key, "version": str(numeric_version),
                "config": canonical_config, "enabled": enabled,
                "actor": str(principal.user_id),
            })).mappings().one()
            response = {
                "id": str(row["id"]), "policyKey": row["policy_key"],
                "policyVersion": row["version"], "version": numeric_version,
                "enabled": row["enabled"], "createdAt": _iso(row["created_at"]),
            }
            safe_details = {
                "policy_id": response["id"], "policy_key": policy_key,
                "repository_id": repository_id, "version": numeric_version,
                "enabled": enabled, "config_sha256": details["config_sha256"],
            }
            await self.audit.append(
                session, actor=str(principal.user_id), action="policy.edit",
                resource_type="policy", resource_id=response["id"],
                request_id=request_id, result="allowed", reason=reason,
                after=safe_details, payload=safe_details,
            )
            await self.audit.emit(
                session, topic="policy.edit", aggregate_id=response["id"],
                payload=safe_details,
            )
            await self._complete_request(session, request_id, response)
            return response

    async def adjust_quota(
        self, principal, quota_id, expected_version, request_id, reauth_token,
        reason, limits,
    ):
        quota_id = _uuid(quota_id)
        columns = {
            "maxConcurrency": "max_concurrency", "maxModelCalls": "max_model_calls",
            "maxTokens": "max_tokens", "maxRuntimeSeconds": "max_runtime_seconds",
            "maxGithubCalls": "max_github_calls",
        }
        if not isinstance(limits, dict) or set(limits) - set(columns):
            raise ValueError("quota limits contain unknown fields")
        normalized = {}
        for key, value in limits.items():
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("quota limits must be non-negative integers or null")
            normalized[columns[key]] = value
        details = {
            "expected_version": expected_version, "quota_id": quota_id,
            "limits": normalized, "reason": reason,
        }
        async with self.db.session() as session:
            await lock_audit_chain(session)
            replay = await self._claim_request(
                session, principal, "quota.adjust", quota_id, request_id, details,
            )
            if replay is not None:
                return replay
            row = (await session.execute(text("""
                SELECT * FROM quota_accounts WHERE id=:id FOR UPDATE
            """), {"id": quota_id})).mappings().one_or_none()
            if row is None:
                raise KeyError("quota account not found")
            run_id = row["scope_key"] if row["scope_type"] == "run" else ""
            repository_id = None
            if row["scope_type"] == "run":
                repository_id = (await session.execute(text(
                    "SELECT repository_id FROM runs WHERE run_id=:run"
                ), {"run": run_id})).scalar_one_or_none()
                if repository_id is None:
                    raise KeyError("quota run scope not found")
            elif row["scope_type"] == "repository":
                try:
                    repository_id = int(row["scope_key"])
                except ValueError:
                    raise ValueError("quota repository scope is invalid") from None
            await self.rbac._require_in_session(
                session, principal, "quota.adjust", repository_id=repository_id,
                run_id=run_id, reauth_token=reauth_token,
            )
            if row["version"] != expected_version:
                raise ValueError("quota version conflict")
            values = {
                column: normalized[column] if column in normalized else row[column]
                for column in columns.values()
            }
            updated = (await session.execute(text("""
                UPDATE quota_accounts SET
                  max_concurrency=:max_concurrency,max_model_calls=:max_model_calls,
                  max_tokens=:max_tokens,max_runtime_seconds=:max_runtime_seconds,
                  max_github_calls=:max_github_calls,version=version+1
                WHERE id=:id AND version=:version RETURNING *
            """), {
                **values, "id": quota_id, "version": expected_version,
            })).mappings().one()
            response = {
                "id": quota_id, "version": updated["version"],
                "maxConcurrency": updated["max_concurrency"],
                "maxModelCalls": updated["max_model_calls"],
                "maxTokens": updated["max_tokens"],
                "maxRuntimeSeconds": updated["max_runtime_seconds"],
                "maxGithubCalls": updated["max_github_calls"],
            }
            safe_details = {"quota_id": quota_id, "version": updated["version"], **response}
            await self.audit.append(
                session, actor=str(principal.user_id), action="quota.adjust",
                resource_type="quota_account", resource_id=quota_id, run_id=run_id,
                request_id=request_id, result="allowed", reason=reason,
                before={key: row[key] for key in normalized},
                after={key: updated[key] for key in normalized}, payload=safe_details,
            )
            await self.audit.emit(
                session, topic="quota.adjust", aggregate_id=quota_id, payload=safe_details,
            )
            await self._complete_request(session, request_id, response)
            return response

    async def change_emergency_stop(
        self, principal, expected_version, request_id, reauth_token, reason,
        operation, scope_type, scope_key, repository_id=None,
    ):
        from .emergency_stop_extensions import EmergencyStopExtensions

        scope_key, scope_params = EmergencyStopExtensions._validate(
            scope_type, scope_key, str(principal.user_id), reason,
        )
        if scope_type == "repository":
            repository_id = int(scope_key)
        resource_id = f"{scope_type}:{scope_key}"
        enabled = operation == "stop"
        details = {
            "expected_version": expected_version, "operation": operation,
            "scope_type": scope_type, "scope_key": scope_key, "reason": reason,
        }
        async with self.db.session() as session:
            await lock_audit_chain(session)
            replay = await self._claim_request(
                session, principal, "emergency.stop", resource_id, request_id, details,
            )
            if replay is not None:
                return replay
            environment = scope_key if scope_type == "environment" else ""
            await self.rbac._require_in_session(
                session, principal, "emergency.stop", repository_id=repository_id,
                environment=environment, reauth_token=reauth_token,
            )
            current = (await session.execute(text("""
                SELECT * FROM emergency_stops
                WHERE scope_type=:scope AND scope_key=:key FOR UPDATE
            """), {"scope": scope_type, "key": scope_key})).mappings().one_or_none()
            if current is None:
                if expected_version != 1 or not enabled:
                    raise ValueError("emergency stop version or initial operation is invalid")
            elif current["version"] != expected_version:
                raise ValueError("emergency stop version conflict")
            elif current["enabled"] == enabled:
                raise ValueError("emergency stop is already in the requested state")
            if current is None:
                row = (await session.execute(text("""
                    INSERT INTO emergency_stops(
                      scope_type,scope_key,enabled,reason,actor,requested_by,request_id
                    ) VALUES(:scope,:key,true,:reason,:actor,:actor_id,:request)
                    RETURNING *
                """), {
                    "scope": scope_type, "key": scope_key, "reason": reason,
                    "actor": str(principal.user_id), "actor_id": principal.user_id,
                    "request": request_id,
                })).mappings().one()
            else:
                row = (await session.execute(text("""
                    UPDATE emergency_stops SET enabled=:enabled,reason=:reason,
                      actor=:actor,version=version+1,
                      requested_by=CASE WHEN :enabled THEN :actor_id ELSE requested_by END,
                      request_id=CASE WHEN :enabled THEN :request ELSE request_id END,
                      revoked_at=CASE WHEN :enabled THEN NULL ELSE now() END,
                      revoked_by=CASE WHEN :enabled THEN NULL ELSE :actor_id END,
                      revoke_request_id=CASE WHEN :enabled THEN '' ELSE :request END
                    WHERE id=:id AND version=:version RETURNING *
                """), {
                    "enabled": enabled, "reason": reason, "actor": str(principal.user_id),
                    "actor_id": principal.user_id, "request": request_id,
                    "id": current["id"], "version": expected_version,
                })).mappings().one()
            stopped_attempts = []
            if enabled:
                if scope_type == "repository":
                    condition = "r.repository_id=:repository_id"
                elif scope_type == "environment":
                    condition = "a.environment=:environment_key"
                else:
                    condition = "TRUE"
                stopped_attempts = (await session.execute(text(f"""
                    UPDATE deployment_attempts a SET status='awaiting_safe_stop'
                    FROM runs r
                    WHERE r.run_id=a.run_id AND a.status IN ('authorized','running')
                      AND {condition} RETURNING a.id
                """), scope_params)).scalars().all()
            response = {
                "id": str(row["id"]), "scopeType": scope_type, "scopeKey": scope_key,
                "enabled": row["enabled"], "version": row["version"],
                "stoppedAttemptIds": [str(value) for value in stopped_attempts],
            }
            safe_details = dict(response)
            await self.audit.append(
                session, actor=str(principal.user_id), action="emergency.stop",
                resource_type="emergency_stop", resource_id=str(row["id"]),
                request_id=request_id, result="allowed", reason=reason,
                after=safe_details, payload=safe_details,
            )
            await self.audit.emit(
                session, topic="emergency.stop", aggregate_id=str(row["id"]),
                payload=safe_details,
            )
            await self._complete_request(session, request_id, response)
            return response

    async def retry_notification(
        self, principal, delivery_id, expected_version, request_id, reauth_token, reason,
    ):
        delivery_id = _uuid(delivery_id)
        details = {
            "delivery_id": delivery_id, "expected_version": expected_version,
            "reason": reason,
        }
        async with self.db.session() as session:
            await lock_audit_chain(session)
            replay = await self._claim_request(
                session, principal, "notification.retry", delivery_id, request_id, details,
            )
            if replay is not None:
                return replay
            row = (await session.execute(text("""
                SELECT d.*,o.aggregate_id,t.repository_id task_repository_id,
                  t.run_id task_run_id,r.repository_id run_repository_id
                FROM notification_deliveries d
                JOIN notification_outbox o ON o.event_id=d.event_id
                LEFT JOIN tasks t ON CAST(t.id AS text)=o.aggregate_id
                LEFT JOIN runs r ON r.run_id=o.aggregate_id
                WHERE d.id=:id FOR UPDATE OF d
            """), {"id": delivery_id})).mappings().one_or_none()
            if row is None:
                raise KeyError("notification delivery not found")
            repository_id = row["task_repository_id"] or row["run_repository_id"]
            run_id = row["task_run_id"] or (
                row["aggregate_id"] if row["run_repository_id"] is not None else ""
            )
            await self.rbac._require_in_session(
                session, principal, "notification.retry", repository_id=repository_id,
                run_id=run_id, reauth_token=reauth_token,
            )
            if row["version"] != expected_version:
                raise ValueError("notification delivery version conflict")
            if row["status"] not in {"dead", "reconciling"}:
                raise ValueError("only dead or reconciling deliveries can be retried")
            updated = (await session.execute(text("""
                UPDATE notification_deliveries SET status='pending',attempts=0,
                  next_attempt_at=now(),lease_expires_at=NULL,last_error='',
                  delivery_fence=delivery_fence+1,version=version+1,updated_at=now()
                WHERE id=:id AND version=:version
                RETURNING id,status,version,delivery_fence
            """), {"id": delivery_id, "version": expected_version})).mappings().one()
            response = {
                "deliveryId": str(updated["id"]), "status": updated["status"],
                "version": updated["version"], "deliveryFence": updated["delivery_fence"],
            }
            await self.audit.append(
                session, actor=str(principal.user_id), action="notification.retry",
                resource_type="notification_delivery", resource_id=delivery_id,
                run_id=run_id, request_id=request_id, result="allowed", reason=reason,
                after=response, payload=response,
            )
            await self.audit.emit(
                session, topic="notification.retry", aggregate_id=delivery_id,
                payload=response,
            )
            await self._complete_request(session, request_id, response)
            return response

    async def deployment_summary(self, principal, plan, reauth_token):
        from .deployment_approval import DeploymentApprovalService

        async with self.db.session() as session:
            repository_id = (await session.execute(text(
                "SELECT repository_id FROM runs WHERE run_id=:run"
            ), {"run": plan.run_id})).scalar_one_or_none()
        if repository_id is None:
            raise KeyError("deployment run not found")
        await self.rbac.require(
            principal, "run.view", repository_id=repository_id, run_id=plan.run_id,
            environment=plan.environment,
        )
        await self.rbac.require_fresh_reauth(principal, reauth_token)
        summary = DeploymentApprovalService.present(plan)
        return {
            "scope": summary.scope, "planHash": summary.plan_hash,
            "confirmation": summary.confirmation, "humanReadable": summary.human_readable,
            "redactedPlan": json.loads(summary.redacted_json),
        }

    async def approve_deployment(
        self, principal, plan, reauth_token, confirmation, request_id,
    ):
        from .deployment_approval import DeploymentApprovalService

        approval = await DeploymentApprovalService(self.db).approve(
            principal, plan, reauth_token, confirmation, request_id,
        )
        return {
            "approvalId": str(approval.id), "planId": str(approval.plan_id),
            "runId": approval.run_id, "environment": approval.environment,
            "mergeCommit": approval.merge_commit, "planHash": approval.plan_hash,
            "scope": approval.scope, "approvedBy": approval.approved_by,
            "requestId": approval.request_id, "approvedAt": _iso(approval.approved_at),
            "expiresAt": _iso(approval.expires_at),
        }

    async def request_deployment_execution(
        self, principal, approval_id, plan_hash, expected_version, request_id,
        reauth_token, reason, dry_run, production,
    ):
        approval_id = _uuid(approval_id)
        if dry_run is not True or production is not False:
            raise ValueError("only dry-run non-production execution requests are supported")
        details = {
            "approval_id": approval_id, "plan_hash": plan_hash,
            "expected_version": expected_version, "dry_run": dry_run,
            "production": production, "reason": reason,
        }
        async with self.db.session() as session:
            await lock_audit_chain(session)
            replay = await self._claim_request(
                session, principal, "deployment.execute", approval_id, request_id, details,
            )
            if replay is not None:
                return replay
            approval = (await session.execute(text("""
                SELECT a.*,p.expected_revision,p.plan_json,r.repository_id
                FROM deployment_approvals a
                JOIN deployment_plans p ON p.id=a.plan_id
                JOIN runs r ON r.run_id=a.run_id
                WHERE a.id=:id FOR UPDATE OF a
            """), {"id": approval_id})).mappings().one_or_none()
            if approval is None:
                raise KeyError("deployment approval not found")
            if (
                approval["plan_hash"] != plan_hash
                or approval["expected_revision"] != expected_version
                or approval["consumed_at"] is not None
                or approval["revoked_at"] is not None
                or approval["expires_at"] <= datetime.now(UTC)
            ):
                raise ValueError("deployment approval is expired, consumed, or mismatched")
            stopped = (await session.execute(text("""
                SELECT 1 FROM emergency_stops WHERE enabled=true AND (
                  scope_type='global'
                  OR (scope_type='repository' AND scope_key=:repository)
                  OR (scope_type='environment' AND scope_key=:environment)
                ) LIMIT 1
            """), {
                "repository": str(approval["repository_id"]),
                "environment": approval["environment"],
            })).scalar_one_or_none()
            if stopped is not None:
                raise ValueError("deployment execution is blocked by emergency stop")
            await self.rbac._require_in_session(
                session, principal, "deployment.execute",
                repository_id=approval["repository_id"], run_id=approval["run_id"],
                environment=approval["environment"], reauth_token=reauth_token,
            )
            row = (await session.execute(text("""
                INSERT INTO deployment_execution_requests(
                  approval_id,requested_by,request_id,dry_run,production
                ) VALUES(:approval,:actor,:request,true,false)
                RETURNING id,status,dry_run,production,created_at
            """), {
                "approval": approval_id, "actor": principal.user_id, "request": request_id,
            })).mappings().one()
            response = {
                "executionRequestId": str(row["id"]), "approvalId": approval_id,
                "status": row["status"], "dryRun": row["dry_run"],
                "production": row["production"], "createdAt": _iso(row["created_at"]),
            }
            safe_details = {
                **response, "run_id": approval["run_id"], "plan_hash": plan_hash,
                "expected_revision": expected_version,
            }
            await self.audit.append(
                session, actor=str(principal.user_id), action="deployment.execute",
                resource_type="deployment_execution_request", resource_id=response["executionRequestId"],
                run_id=approval["run_id"], request_id=request_id, result="allowed",
                reason=reason, after=safe_details, payload=safe_details,
            )
            await self.audit.emit(
                session, topic="deployment.execute",
                aggregate_id=response["executionRequestId"], payload=safe_details,
            )
            await self._complete_request(session, request_id, response)
            return response

    @staticmethod
    def _visibility(alias):
        return f"""EXISTS(
            SELECT 1 FROM role_grants g
            WHERE g.subject_user_id=:user AND g.revoked_at IS NULL
              AND g.valid_from<=now() AND (g.expires_at IS NULL OR g.expires_at>now())
              AND g.role=ANY(:roles)
              AND (g.repository_id={alias}.repository_id
                   OR (g.role='system_owner' AND g.repository_id IS NULL))
              AND (g.run_id='' OR g.run_id={alias}.run_id)
              AND g.environment=''
        )"""

    @staticmethod
    def _scope_params(principal):
        return {
            "user": principal.user_id,
            "roles": sorted(ACTION_ROLES["run.view"]),
        }

    async def _active_grants(self, session, principal):
        return (await session.execute(text("""
            SELECT role,repository_id,run_id,environment FROM role_grants
            WHERE subject_user_id=:user AND revoked_at IS NULL AND valid_from<=now()
              AND (expires_at IS NULL OR expires_at>now())
        """), {"user": principal.user_id})).mappings().all()

    @staticmethod
    def _can_view(grant, repository_id, run_id):
        return (
            bool(ACTION_ROLES["run.view"].intersection({grant["role"]}))
            and grant["environment"] == ""
            and (grant["repository_id"] == repository_id
                 or (grant["role"] == "system_owner" and grant["repository_id"] is None))
            and (grant["run_id"] == "" or grant["run_id"] == run_id)
        )

    @staticmethod
    def _allowed_actions(grants, task):
        roles = {
            grant["role"] for grant in grants
            if ControlOperations._can_view(grant, task["repository_id"], task["run_id"])
        }
        result = []
        for operation, (sources, _target) in _TASK_SOURCES.items():
            if task["status"] in sources and ACTION_ROLES[f"task.{operation}"].intersection(roles):
                result.append(operation)
        return result

    @staticmethod
    def _artifact_view(row):
        return {
            "id": str(row["id"]), "runId": row["run_id"],
            "attemptId": str(row["attempt_id"]) if row["attempt_id"] else None,
            "type": row["artifact_type"], "path": row["path"],
            "sha256": row["sha256"], "source": row["source"],
            "createdAt": _iso(row["created_at"]),
        }

    @staticmethod
    def _revision_view(row):
        if row is None:
            return None
        return {
            "id": str(row["id"]), "revision": row["revision"],
            "inputHash": row["input_hash"], "createdReason": row["created_reason"],
            "createdBy": row["created_by"],
            "previousRevisionId": (
                str(row["previous_revision_id"]) if row["previous_revision_id"] else None
            ),
            "externalSideEffect": row["external_side_effect"],
            "createdAt": _iso(row["created_at"]),
        }

    @staticmethod
    def _task_view(row, grants, dependencies, artifacts, revision):
        return {
            "id": str(row["id"]), "runId": row["run_id"],
            "repositoryId": row["repository_id"], "issueNumber": row["issue_number"],
            "taskType": row["task_type"], "topic": row["topic"], "status": row["status"],
            "priority": row["priority"], "assignee": row["assignee"],
            "currentAttemptId": str(row["current_attempt_id"]) if row["current_attempt_id"] else None,
            "version": row["state_version"], "stateVersion": row["state_version"],
            "retryCount": row["retry_count"], "nextRunAt": _iso(row["next_run_at"]),
            "createdAt": _iso(row["created_at"]), "updatedAt": _iso(row["updated_at"]),
            "allowedActions": ControlOperations._allowed_actions(grants, row),
            "currentRevision": ControlOperations._revision_view(revision),
            "dependencies": dependencies, "artifacts": artifacts,
        }

    async def _task_dependencies(self, session, task_ids):
        if not task_ids:
            return {}
        rows = (await session.execute(text("""
            SELECT d.task_id,d.prerequisite_task_id,d.required_status,
                   p.status prerequisite_status
            FROM task_dependencies d JOIN tasks p ON p.id=d.prerequisite_task_id
            WHERE d.task_id=ANY(:tasks)
            ORDER BY d.task_id,d.prerequisite_task_id
        """), {"tasks": task_ids})).mappings().all()
        result = {task_id: [] for task_id in task_ids}
        for row in rows:
            result[row["task_id"]].append({
                "prerequisiteTaskId": str(row["prerequisite_task_id"]),
                "requiredStatus": row["required_status"],
                "prerequisiteStatus": row["prerequisite_status"],
            })
        return result

    async def _task_artifacts(self, session, task_ids):
        if not task_ids:
            return {}
        rows = (await session.execute(text("""
            SELECT a.task_id,ar.* FROM artifacts ar JOIN task_attempts a ON a.id=ar.attempt_id
            WHERE a.task_id=ANY(:tasks)
            ORDER BY a.task_id,ar.created_at DESC,ar.id
        """), {"tasks": task_ids})).mappings().all()
        result = {task_id: [] for task_id in task_ids}
        for row in rows:
            result[row["task_id"]].append(self._artifact_view(row))
        return result

    async def list_tasks(self, principal, limit=200):
        async with self.db.session() as session:
            rows = (await session.execute(text(f"""
                SELECT t.*,run.topic,rev.revision,rev.input_hash,rev.created_reason,
                       rev.created_by,rev.previous_revision_id,rev.external_side_effect,
                       rev.created_at revision_created_at,rev.id revision_row_id
                FROM tasks t JOIN runs run ON run.run_id=t.run_id
                LEFT JOIN task_revisions rev ON rev.id=t.current_revision_id
                WHERE {self._visibility('t')} ORDER BY t.updated_at DESC,t.id LIMIT :limit
            """), {**self._scope_params(principal), "limit": limit})).mappings().all()
            grants = await self._active_grants(session, principal)
            task_ids = [row["id"] for row in rows]
            dependencies = await self._task_dependencies(session, task_ids)
            artifacts = await self._task_artifacts(session, task_ids)
            result = []
            for row in rows:
                revision = None
                if row["current_revision_id"] is not None:
                    revision = dict(row)
                    revision["id"] = row["revision_row_id"]
                    revision["created_at"] = row["revision_created_at"]
                view_row = dict(row)
                view_row["id"] = row["id"]
                result.append(self._task_view(
                    view_row, grants, dependencies[row["id"]], artifacts[row["id"]], revision,
                ))
            return result

    @staticmethod
    def _run_view(row, tasks, artifacts):
        issues = sorted({task["issue_number"] for task in tasks})
        pull_requests = []
        seen_prs = set()
        blockers = []
        if row["paused"]:
            blockers.append("run_paused")
        if row["lifecycle"] == "blocked":
            blockers.append("run_blocked")
        for task in sorted(tasks, key=lambda item: item["issue_number"]):
            if task["status"] not in {"succeeded", "cancelled"}:
                blockers.append(f"{task['issue_number']}:{task['status']}")
            payload = task["input_json"] or {}
            candidates = []
            if isinstance(payload.get("pull_request"), dict):
                candidates.append(payload["pull_request"])
            if isinstance(payload.get("pull_requests"), list):
                candidates.extend(item for item in payload["pull_requests"] if isinstance(item, dict))
            for candidate in candidates:
                number = candidate.get("number")
                url = candidate.get("url")
                if type(number) is not int or number < 1 or not isinstance(url, str):
                    continue
                key = (number, url)
                if key not in seen_prs:
                    seen_prs.add(key)
                    pull_requests.append({"number": number, "url": url})
        document_artifacts = [
            ControlOperations._artifact_view(artifact) for artifact in artifacts
            if artifact["artifact_type"].lower() in {"docx", "document", "word"}
        ]
        return {
            "runId": row["run_id"], "repositoryId": row["repository_id"],
            "topic": row["topic"], "lifecycle": row["lifecycle"], "paused": row["paused"],
            "documentRevision": row["document_revision"], "version": row["state_version"],
            "createdAt": _iso(row["created_at"]), "issues": issues,
            "pullRequests": pull_requests, "blockers": blockers,
            "currentDocument": {
                "revision": row["document_revision"], "lifecycle": row["lifecycle"],
                "artifacts": document_artifacts,
            },
            "artifacts": [ControlOperations._artifact_view(artifact) for artifact in artifacts],
        }

    async def _run_details(self, session, rows):
        if not rows:
            return []
        run_ids = [row["run_id"] for row in rows]
        tasks = (await session.execute(text("""
            SELECT t.run_id,t.issue_number,t.status,rev.input_json
            FROM tasks t LEFT JOIN task_revisions rev ON rev.id=t.current_revision_id
            WHERE t.run_id=ANY(:runs) ORDER BY t.run_id,t.issue_number,t.id
        """), {"runs": run_ids})).mappings().all()
        artifacts = (await session.execute(text("""
            SELECT * FROM artifacts WHERE run_id=ANY(:runs)
            ORDER BY run_id,created_at DESC,id
        """), {"runs": run_ids})).mappings().all()
        tasks_by_run = {run_id: [] for run_id in run_ids}
        artifacts_by_run = {run_id: [] for run_id in run_ids}
        for task in tasks:
            tasks_by_run[task["run_id"]].append(task)
        for artifact in artifacts:
            artifacts_by_run[artifact["run_id"]].append(artifact)
        return [
            self._run_view(row, tasks_by_run[row["run_id"]], artifacts_by_run[row["run_id"]])
            for row in rows
        ]

    async def list_runs(self, principal, limit=200):
        async with self.db.session() as session:
            rows = (await session.execute(text(f"""
                SELECT r.* FROM runs r WHERE {self._visibility('r')}
                ORDER BY r.created_at DESC,r.run_id LIMIT :limit
            """), {**self._scope_params(principal), "limit": limit})).mappings().all()
            return await self._run_details(session, rows)

    async def get_run(self, principal, run_id):
        async with self.db.session() as session:
            row = (await session.execute(text(f"""
                SELECT r.* FROM runs r WHERE r.run_id=:run AND {self._visibility('r')}
            """), {**self._scope_params(principal), "run": run_id})).mappings().one_or_none()
            if row is None:
                raise KeyError("run not found")
            return (await self._run_details(session, [row]))[0]

    async def list_attempts(self, principal, task_id):
        task_id = _uuid(task_id)
        async with self.db.session() as session:
            task = (await session.execute(text(f"""
                SELECT t.id FROM tasks t WHERE t.id=:task AND {self._visibility('t')}
            """), {**self._scope_params(principal), "task": task_id})).first()
            if task is None:
                raise KeyError("task not found")
            rows = (await session.execute(text("""
                SELECT a.*,r.revision,r.input_hash,r.created_reason,r.created_by,
                       r.previous_revision_id,r.external_side_effect,r.created_at revision_created_at
                FROM task_attempts a JOIN task_revisions r ON r.id=a.revision_id
                WHERE a.task_id=:task ORDER BY a.attempt_number DESC LIMIT 100
            """), {"task": task_id})).mappings().all()
            attempt_ids = [row["id"] for row in rows]
            artifact_rows = []
            if attempt_ids:
                artifact_rows = (await session.execute(text("""
                    SELECT * FROM artifacts WHERE attempt_id=ANY(:attempts)
                    ORDER BY attempt_id,created_at,id
                """), {"attempts": attempt_ids})).mappings().all()
            artifacts_by_attempt = {attempt_id: [] for attempt_id in attempt_ids}
            for artifact in artifact_rows:
                artifacts_by_attempt[artifact["attempt_id"]].append(artifact)
            result = []
            for row in rows:
                artifacts = artifacts_by_attempt[row["id"]]
                revision = dict(row)
                revision["id"] = row["revision_id"]
                revision["created_at"] = row["revision_created_at"]
                result.append({
                    "id": str(row["id"]), "taskId": str(row["task_id"]),
                    "revisionId": str(row["revision_id"]), "attemptNumber": row["attempt_number"],
                    "workerId": row["worker_id"], "fencingToken": row["fencing_token"],
                    "status": row["status"], "leasedAt": _iso(row["leased_at"]),
                    "leaseExpiresAt": _iso(row["lease_expires_at"]),
                    "heartbeatAt": _iso(row["heartbeat_at"]), "finishedAt": _iso(row["finished_at"]),
                    "error": row["error_text"], "result": row["result_json"],
                    "revision": self._revision_view(revision),
                    "artifacts": [self._artifact_view(artifact) for artifact in artifacts],
                })
            return result

    async def list_nodes(self, principal):
        async with self.db.session() as session:
            rows = (await session.execute(text(f"""
                SELECT a.worker_id,array_agg(DISTINCT t.task_type ORDER BY t.task_type) capabilities,
                  count(*) FILTER (WHERE a.status IN ('leased','running')) active_attempts,
                  count(*) FILTER (WHERE a.status IN ('leased','running')
                                   AND a.lease_expires_at<=now()) expired_attempts,
                  max(a.heartbeat_at) last_heartbeat,
                  max(a.lease_expires_at) FILTER (WHERE a.status IN ('leased','running')) lease_expires_at
                FROM task_attempts a JOIN tasks t ON t.id=a.task_id
                WHERE {self._visibility('t')}
                GROUP BY a.worker_id ORDER BY a.worker_id LIMIT 200
            """), self._scope_params(principal))).mappings().all()
        return [{
            "id": row["worker_id"], "workerId": row["worker_id"],
            "capabilities": list(row["capabilities"]),
            "activeAttempts": row["active_attempts"], "expiredAttempts": row["expired_attempts"],
            "lastHeartbeat": _iso(row["last_heartbeat"]),
            "leaseExpiresAt": _iso(row["lease_expires_at"]),
            "recoveryState": "expired" if row["expired_attempts"] else (
                "active" if row["active_attempts"] else "idle"
            ),
        } for row in rows]

    async def get_cluster(self, principal):
        async with self.db.session() as session:
            backlog = (await session.execute(text(f"""
                SELECT count(*) FILTER (WHERE t.status='ready') ready,
                  count(*) FILTER (WHERE t.status='pending') pending,
                  count(*) FILTER (WHERE t.status='retry_wait') retry_wait,
                  count(*) FILTER (WHERE t.status='blocked') blocked,
                  count(*) FILTER (WHERE t.status IN ('ready','retry_wait')
                                   AND t.next_run_at<=now()) due
                FROM tasks t WHERE {self._visibility('t')}
            """), self._scope_params(principal))).mappings().one()
            recovery = (await session.execute(text(f"""
                SELECT count(*) FILTER (WHERE a.status IN ('leased','running')
                                        AND a.lease_expires_at<=now()) expired_attempts,
                  count(*) FILTER (WHERE a.status='reconciling') reconciling,
                  count(*) FILTER (WHERE a.status='retry_wait') retry_wait
                FROM task_attempts a JOIN tasks t ON t.id=a.task_id
                WHERE {self._visibility('t')}
            """), self._scope_params(principal))).mappings().one()
            leader = (await session.execute(text("""
                SELECT owner_id,fencing_token,expires_at,(expires_at>now()) active
                FROM scheduler_leases WHERE lease_name='primary'
            """))).mappings().one_or_none()
        return {
            "leader": None if leader is None else {
                "ownerId": leader["owner_id"], "fencingToken": leader["fencing_token"],
                "expiresAt": _iso(leader["expires_at"]), "active": leader["active"],
            },
            "backlog": dict(backlog), "recovery": {
                "expiredAttempts": recovery["expired_attempts"],
                "reconciling": recovery["reconciling"], "retryWait": recovery["retry_wait"],
            },
        }

    async def list_schedules(self, principal):
        async with self.db.session() as session:
            rows = (await session.execute(text("""
                SELECT * FROM schedules ORDER BY next_fire_at,schedule_key LIMIT 200
            """))).mappings().all()
            grants = await self._active_grants(session, principal)
            result = []
            for row in rows:
                template = row["task_template"]
                repository_id = template.get("repository_id")
                run_id = template.get("run_id", "")
                if not any(self._can_view(grant, repository_id, run_id) for grant in grants):
                    continue
                history = (await session.execute(text("""
                    SELECT scheduled_for,actual_at,task_id,result FROM schedule_runs
                    WHERE schedule_id=:schedule ORDER BY scheduled_for DESC LIMIT 10
                """), {"schedule": row["id"]})).mappings().all()
                result.append({
                    "id": str(row["id"]), "scheduleKey": row["schedule_key"],
                    "repositoryId": repository_id, "runId": run_id,
                    "taskType": template.get("task_type", ""), "cron": row["cron"],
                    "timezone": row["timezone"], "enabled": row["enabled"],
                    "nextFireAt": _iso(row["next_fire_at"]),
                    "misfirePolicy": row["misfire_policy"], "version": row["version"],
                    "recentRuns": [{
                        "scheduledFor": _iso(item["scheduled_for"]),
                        "actualAt": _iso(item["actual_at"]),
                        "taskId": str(item["task_id"]) if item["task_id"] else None,
                        "result": item["result"],
                    } for item in history],
                })
            return result

    async def list_grants(self, principal):
        global_owner = any(
            grant["role"] == "system_owner" and grant["repository_id"] is None
            for grant in await self._all_active_grants(principal)
        )
        query = "SELECT * FROM role_grants"
        params = {}
        if not global_owner:
            query += " WHERE subject_user_id=:user"
            params["user"] = principal.user_id
        query += " ORDER BY created_at DESC,id LIMIT 200"
        async with self.db.session() as session:
            rows = (await session.execute(text(query), params)).mappings().all()
        return [{
            "id": str(row["id"]), "targetUserId": row["subject_user_id"],
            "role": row["role"], "repositoryId": row["repository_id"],
            "runId": row["run_id"], "environment": row["environment"],
            "validFrom": _iso(row["valid_from"]), "expiresAt": _iso(row["expires_at"]),
            "revokedAt": _iso(row["revoked_at"]), "version": row["version"],
        } for row in rows]

    async def _all_active_grants(self, principal):
        async with self.db.session() as session:
            return await self._active_grants(session, principal)

    async def get_session(self, principal):
        grants = await self._all_active_grants(principal)
        operational_roles = set().union(*(
            ACTION_ROLES[f"task.{operation}"] for operation in _TASK_SOURCES
        ))
        return {
            "userId": principal.user_id, "username": principal.username,
            "roles": sorted({grant["role"] for grant in grants}),
            "canOperate": any(grant["role"] in operational_roles for grant in grants),
        }

    async def list_quotas(self, principal):
        async with self.db.session() as session:
            rows = (await session.execute(text("""
                SELECT a.*,run_scope.repository_id run_repository_id,
                  count(r.id) FILTER (WHERE r.status='reserved') active_reservations,
                  coalesce(sum(r.model_calls) FILTER (WHERE r.status='reserved'),0) reserved_model_calls,
                  coalesce(sum(r.tokens) FILTER (WHERE r.status='reserved'),0) reserved_tokens,
                  coalesce(sum(r.runtime_seconds) FILTER (WHERE r.status='reserved'),0) reserved_runtime_seconds,
                  coalesce(sum(r.github_calls) FILTER (WHERE r.status='reserved'),0) reserved_github_calls,
                  coalesce(sum(r.model_calls) FILTER (WHERE r.status='settled'),0) model_calls,
                  coalesce(sum(r.tokens) FILTER (WHERE r.status='settled'),0) tokens,
                  coalesce(sum(r.runtime_seconds) FILTER (WHERE r.status='settled'),0) runtime_seconds,
                  coalesce(sum(r.github_calls) FILTER (WHERE r.status='settled'),0) github_calls
                FROM quota_accounts a
                LEFT JOIN runs run_scope ON a.scope_type='run' AND run_scope.run_id=a.scope_key
                LEFT JOIN quota_reservations r ON r.account_id=a.id
                GROUP BY a.id,run_scope.repository_id ORDER BY a.scope_type,a.scope_key LIMIT 200
            """))).mappings().all()
            grants = await self._active_grants(session, principal)
        result = []
        for row in rows:
            global_owner = any(
                grant["role"] == "system_owner" and grant["repository_id"] is None
                for grant in grants
            )
            if row["scope_type"] == "run":
                allowed = global_owner or any(
                    self._can_view(grant, row["run_repository_id"], row["scope_key"])
                    for grant in grants
                )
            elif row["scope_type"] == "repository":
                try:
                    repository_id = int(row["scope_key"])
                except ValueError:
                    continue
                allowed = global_owner or any(
                    self._can_view(grant, repository_id, "") and grant["run_id"] == ""
                    for grant in grants
                )
            else:
                allowed = global_owner
            if not allowed:
                continue
            result.append({
                "id": str(row["id"]), "scopeType": row["scope_type"],
                "scopeKey": row["scope_key"], "maxConcurrency": row["max_concurrency"],
                "maxModelCalls": row["max_model_calls"], "maxTokens": row["max_tokens"],
                "maxRuntimeSeconds": row["max_runtime_seconds"],
                "maxGithubCalls": row["max_github_calls"], "version": row["version"],
                "activeReservations": row["active_reservations"],
                "modelCalls": int(row["model_calls"]), "tokens": int(row["tokens"]),
                "runtimeSeconds": int(row["runtime_seconds"]),
                "githubCalls": int(row["github_calls"]),
                "budget": {
                    "concurrency": row["max_concurrency"], "modelCalls": row["max_model_calls"],
                    "tokens": row["max_tokens"], "runtimeSeconds": row["max_runtime_seconds"],
                    "githubCalls": row["max_github_calls"],
                },
                "reserved": {
                    "concurrency": row["active_reservations"],
                    "modelCalls": int(row["reserved_model_calls"]),
                    "tokens": int(row["reserved_tokens"]),
                    "runtimeSeconds": int(row["reserved_runtime_seconds"]),
                    "githubCalls": int(row["reserved_github_calls"]),
                },
                "actual": {
                    "modelCalls": int(row["model_calls"]), "tokens": int(row["tokens"]),
                    "runtimeSeconds": int(row["runtime_seconds"]),
                    "githubCalls": int(row["github_calls"]),
                },
            })
        return result

    async def list_notifications(self, principal):
        async with self.db.session() as session:
            grants = await self._active_grants(session, principal)
            global_owner = any(
                grant["role"] == "system_owner" and grant["repository_id"] is None
                for grant in grants
            )
            rows = (await session.execute(text(f"""
                SELECT o.event_id,o.topic,o.aggregate_id,
                       o.status outbox_status,o.attempts outbox_attempts,
                       o.available_at,o.created_at,d.id delivery_id,
                       d.status delivery_status,d.attempts delivery_attempts,
                       d.next_attempt_at,d.version delivery_version,
                       d.channel,d.recipient
                FROM notification_outbox o
                LEFT JOIN notification_deliveries d ON d.event_id=o.event_id
                LEFT JOIN tasks t ON CAST(t.id AS text)=o.aggregate_id
                LEFT JOIN runs r ON r.run_id=o.aggregate_id
                WHERE :global_owner
                   OR (t.id IS NOT NULL AND {self._visibility('t')})
                   OR (r.run_id IS NOT NULL AND {self._visibility('r')})
                ORDER BY o.created_at DESC,o.event_id,d.id LIMIT 200
            """), {
                **self._scope_params(principal), "global_owner": global_owner,
            })).mappings().all()
        return [{
            "id": str(row["event_id"]), "eventId": str(row["event_id"]),
            "deliveryId": str(row["delivery_id"]) if row["delivery_id"] else None,
            "topic": row["topic"], "aggregateId": row["aggregate_id"],
            "status": row["delivery_status"] or row["outbox_status"],
            "outboxStatus": row["outbox_status"],
            "attempts": (
                row["delivery_attempts"] if row["delivery_id"] is not None
                else row["outbox_attempts"]
            ),
            "version": row["delivery_version"],
            "channel": row["channel"], "recipient": row["recipient"],
            "availableAt": _iso(row["next_attempt_at"] or row["available_at"]),
            "createdAt": _iso(row["created_at"]),
        } for row in rows]

    @staticmethod
    def _audit_view(row):
        return {
            "id": str(row["event_id"]), "sequence": row["sequence"], "actor": row["actor"],
            "action": row["action"], "resourceType": row["resource_type"],
            "resourceId": row["resource_id"], "runId": row["run_id"],
            "taskId": row["task_id"], "requestId": row["request_id"],
            "occurredAt": _iso(row["occurred_at"]), "result": row["result"],
            "reason": row["reason"], "beforeHash": row["before_hash"],
            "afterHash": row["after_hash"], "chainHash": row["chain_hash"],
        }

    async def _audit_query(
        self, principal, limit, *, action=None, from_time=None, to_time=None,
        request_id=None, result=None, cursor=None,
    ):
        filters = []
        params = {**self._scope_params(principal), "actor": str(principal.user_id)}
        for column, value, parameter in (
            ("action", action, "filter_action"), ("request_id", request_id, "filter_request"),
            ("result", result, "filter_result"), ("occurred_at", from_time, "from_time"),
            ("occurred_at", to_time, "to_time"), ("sequence", cursor, "cursor"),
        ):
            if value is None:
                continue
            operator = ">=" if parameter == "from_time" else "<=" if parameter == "to_time" else "<" if parameter == "cursor" else "="
            filters.append(f"a.{column}{operator}:{parameter}")
            params[parameter] = value
        scope = f"(a.actor=:actor OR EXISTS(SELECT 1 FROM runs r WHERE r.run_id=a.run_id AND {self._visibility('r')}))"
        where = " AND ".join([scope, *filters])
        async with self.db.session() as session:
            rows = (await session.execute(text(f"""
                SELECT a.event_id,a.sequence,a.actor,a.action,a.resource_type,a.resource_id,
                       a.run_id,a.task_id,a.request_id,a.occurred_at,a.result,a.reason,
                       a.before_hash,a.after_hash,a.chain_hash
                FROM audit_events a WHERE {where}
                ORDER BY a.sequence DESC LIMIT :limit
            """), {**params, "limit": limit + 1})).mappings().all()
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = str(rows[-1]["sequence"]) if has_more and rows else None
        return [self._audit_view(row) for row in rows], next_cursor

    async def list_audit(self, principal, limit=200, **filters):
        return await self._audit_query(principal, limit, **filters)

    async def export_audit(self, principal, **filters):
        filters.pop("cursor", None)
        rows = []
        cursor = None
        while True:
            page, next_cursor = await self._audit_query(
                principal, 5000, cursor=cursor, **filters,
            )
            rows.extend(page)
            if next_cursor is None:
                break
            next_sequence = int(next_cursor)
            if next_sequence == cursor:
                raise RuntimeError("audit export cursor did not advance")
            cursor = next_sequence
        return {"data": rows, "meta": {
            "readOnly": True, "truncated": False, "complete": True, "count": len(rows),
        }}
