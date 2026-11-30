import hashlib
import hmac
import json
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text

from .tasks import TaskService


@dataclass(frozen=True)
class IngestResult:
    created: bool
    task_id: UUID | None
    duplicate: bool


class GitHubIngestion:
    def __init__(self, db, signing_secret: bytes):
        if not isinstance(signing_secret, bytes) or len(signing_secret) < 32:
            raise ValueError("GitHub webhook secret must contain at least 32 bytes")
        self.db = db
        self.secret = signing_secret

    def verify_signature(self, raw_body: bytes, signature: str) -> None:
        if not isinstance(raw_body, bytes) or not isinstance(signature, str):
            raise ValueError("invalid GitHub webhook signature")
        expected = "sha256=" + hmac.new(self.secret, raw_body, hashlib.sha256).hexdigest()
        try:
            valid = hmac.compare_digest(signature, expected)
        except TypeError:
            valid = False
        if not valid:
            raise ValueError("invalid GitHub webhook signature")

    @staticmethod
    def poll_delivery_id(repository_id: int, issue_number: int, raw_body: bytes) -> str:
        payload_hash = hashlib.sha256(raw_body).hexdigest()
        return f"poll:{repository_id}:{issue_number}:{payload_hash}"

    @staticmethod
    def _decode(raw_body: bytes) -> dict:
        if not isinstance(raw_body, bytes):
            raise ValueError("invalid GitHub webhook JSON")
        try:
            payload = json.loads(raw_body)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
            raise ValueError("invalid GitHub webhook JSON") from None
        if not isinstance(payload, dict):
            raise ValueError("GitHub webhook payload must be an object")
        return payload

    @staticmethod
    def _ready_input(payload: dict) -> tuple[int, int, dict] | None:
        label = payload.get("label")
        if (payload.get("action") != "labeled" or not isinstance(label, dict)
                or label.get("name") != "agent:ready"):
            return None
        repository = payload.get("repository")
        issue = payload.get("issue")
        if not isinstance(repository, dict) or not isinstance(issue, dict):
            raise ValueError("invalid agent:ready issue fields")
        repository_id = repository.get("id")
        issue_number = issue.get("number")
        title = issue.get("title")
        body = issue.get("body", "")
        if (not isinstance(repository_id, int) or isinstance(repository_id, bool)
                or repository_id < 1 or not isinstance(issue_number, int)
                or isinstance(issue_number, bool) or issue_number < 1
                or not isinstance(title, str) or not title.strip()
                or not isinstance(body, str)):
            raise ValueError("invalid agent:ready issue fields")
        return repository_id, issue_number, {"title": title, "body": body}

    async def ingest(self, delivery_id: str, event: str, raw_body: bytes, *, run_id: str) -> IngestResult:
        if not isinstance(delivery_id, str) or not delivery_id.strip() or not isinstance(event, str) or not event.strip():
            raise ValueError("delivery_id and event are required")
        payload = self._decode(raw_body)
        ready_input = self._ready_input(payload) if event == "issues" else None
        payload_hash = hashlib.sha256(raw_body).hexdigest()
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False)

        async with self.db.session() as session:
            # The advisory lock closes the check-then-insert gap for concurrent replays.
            await session.execute(text(
                "SELECT pg_advisory_xact_lock(hashtextextended(:delivery, 0))"
            ), {"delivery": delivery_id})
            existing = (await session.execute(text(
                "SELECT * FROM github_events WHERE delivery_id=:id FOR UPDATE"
            ), {"id": delivery_id})).mappings().first()
            if existing is not None:
                if existing["payload_hash"] != payload_hash:
                    raise ValueError("delivery id was reused for a different payload")
                if existing["event_type"] != event:
                    raise ValueError("delivery id was reused for a different event")
                return IngestResult(False, existing["task_id"], True)

            inserted = (await session.execute(text("""
                INSERT INTO github_events(delivery_id,event_type,payload_hash,payload_json)
                VALUES(:id,:event,:hash,CAST(:payload AS jsonb)) RETURNING event_id
            """), {
                "id": delivery_id, "event": event, "hash": payload_hash, "payload": encoded,
            })).scalar_one()

            if ready_input is None:
                await session.execute(text("""
                    UPDATE github_events SET status='processed',processed_at=now()
                    WHERE event_id=:event
                """), {"event": inserted})
                return IngestResult(False, None, False)

            repository_id, issue_number, input_payload = ready_input
            tasks = TaskService(self.db)
            view = await tasks.upsert_revision(
                repository_id=repository_id,
                issue_number=issue_number,
                task_type="develop",
                run_id=run_id,
                input_payload=input_payload,
                created_by="github:" + delivery_id,
                session=session,
            )
            status = (await session.execute(text(
                "SELECT status FROM tasks WHERE id=:id"
            ), {"id": view.task_id})).scalar_one()
            if status in {"pending", "retry_wait", "blocked"}:
                await tasks.mark_ready(view.task_id, session=session)
            await session.execute(text("""
                UPDATE github_events
                SET status='processed',task_id=:task,processed_at=now()
                WHERE event_id=:event
            """), {"task": view.task_id, "event": inserted})
            return IngestResult(view.created, view.task_id, False)
