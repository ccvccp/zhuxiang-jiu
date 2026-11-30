import asyncio
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import text

from .audit import AuditService, lock_audit_chain
from .rbac import RBACService

_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SOURCE_HASH = re.compile(r"[0-9a-f]{64}")


class ChapterEditConflict(RuntimeError):
    """The run changed before the file result could be registered."""


@dataclass(frozen=True)
class ChapterEditResult:
    run_id: str
    request_id: str
    before_source_hash: str
    after_source_hash: str
    document_revision: int
    word_ready: bool
    result: str
    run_relative_path: str

    @property
    def revision(self) -> int:
        return self.document_revision


def update_chapters(run_dir, expected_revision, expected_source_hash, updates):
    """Load the existing Zhuchuang entry point without starting a pipeline."""
    zhuchuang = Path(__file__).resolve().parents[2] / "agent-infra" / "zhuchuang"
    if not zhuchuang.is_dir():
        raise RuntimeError("Zhuchuang orchestrator is unavailable")
    directory = str(zhuchuang)
    if directory not in sys.path:
        sys.path.insert(0, directory)
    from orchestrator import update_chapters as existing_update

    return existing_update(run_dir, expected_revision, expected_source_hash, updates)


class ChapterService:
    def __init__(self, db, runs_root, *, updater=None, rbac=None, audit=None):
        self.db = db
        self.runs_root = Path(runs_root).resolve()
        self.updater = updater or update_chapters
        self.rbac = rbac or RBACService(db)
        self.audit = audit or AuditService()

    @staticmethod
    def _validate_identity(run_id, request_id, expected_revision, expected_source_hash):
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or run_id in {".", ".."}:
            raise ValueError("run_id must be a safe run identifier")
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
            raise ValueError("request_id must be a non-empty bounded string")
        if any(ord(character) < 32 for character in request_id):
            raise ValueError("request_id cannot contain control characters")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("expected document revision must be a non-negative integer")
        if not isinstance(expected_source_hash, str) or not _SOURCE_HASH.fullmatch(expected_source_hash):
            raise ValueError("expected source hash must be a lowercase SHA-256 digest")

    @staticmethod
    def _details(
        run_id, request_id, before_hash, after_hash, revision, result, path="", *,
        before_revision, file_result=None, database_registered=False,
    ):
        return {
            "run_id": run_id,
            "request_id": request_id,
            "before_source_hash": before_hash,
            "before_document_revision": before_revision,
            "after_source_hash": after_hash,
            "document_revision": revision,
            "result": result,
            "file_result": file_result or result,
            "database_registered": database_registered,
            "run_relative_path": path,
        }

    async def _record(self, session, *, actor, action, request_id, result, run_id, details, reason=""):
        await self.audit.append(
            session,
            actor=str(actor),
            action=action,
            resource_type="run",
            resource_id=run_id,
            request_id=request_id,
            result=result,
            run_id=run_id,
            reason=reason,
            before={
                "source_hash": details["before_source_hash"],
                "document_revision": details["before_document_revision"],
            },
            after={
                "source_hash": details["after_source_hash"],
                "document_revision": details["document_revision"],
            },
            payload=details,
        )
        await self.audit.emit(
            session,
            topic=action,
            aggregate_id=run_id,
            payload=details,
        )

    def _run_dir(self, run_id):
        candidate = (self.runs_root / run_id).resolve()
        if candidate.parent != self.runs_root or candidate.name != run_id:
            raise ValueError("run_id must resolve directly below the configured runs root")
        return candidate

    @staticmethod
    def _file_result(manifest, run_dir, expected_revision, before_hash):
        if not isinstance(manifest, dict):
            raise ValueError("chapter update returned an invalid manifest")
        document = manifest.get("document")
        review = manifest.get("review")
        lifecycle = manifest.get("lifecycle")
        artifacts = manifest.get("artifacts")
        if not all(isinstance(value, dict) for value in (document, review, lifecycle, artifacts)):
            raise ValueError("chapter update result is missing document, review, lifecycle or artifacts")
        revision = document.get("revision")
        after_hash = document.get("source_hash")
        word_ready = review.get("word_ready")
        if type(revision) is not int or revision < 0:
            raise ValueError("chapter update returned an invalid document revision")
        if not isinstance(after_hash, str) or not _SOURCE_HASH.fullmatch(after_hash):
            raise ValueError("chapter update returned an invalid source hash")
        if type(word_ready) is not bool:
            raise ValueError("chapter update returned an invalid review result")
        if revision < expected_revision or (
            after_hash != before_hash and word_ready and revision <= expected_revision
        ):
            raise ValueError("chapter update returned an inconsistent document revision")
        raw_path = artifacts.get("docx", "")
        if not isinstance(raw_path, str):
            raise ValueError("chapter update returned an invalid Word path")
        relative_path = ""
        if raw_path:
            candidate = Path(raw_path)
            if not candidate.is_absolute():
                candidate = run_dir / candidate
            try:
                relative_path = candidate.resolve().relative_to(run_dir).as_posix()
            except (OSError, ValueError) as exc:
                raise ValueError("结果 Word 路径必须位于 run 目录内") from exc
            if not relative_path or relative_path.startswith("../"):
                raise ValueError("结果 Word 路径必须是安全 run-relative 路径")
        if word_ready and document.get("status") == "delivered" and not relative_path:
            raise ValueError("已交付结果缺少安全 run-relative Word 路径")
        result = "completed" if word_ready and document.get("status") == "delivered" else "blocked"
        return revision, after_hash, word_ready, result, relative_path, str(lifecycle.get("stage", ""))

    async def edit(
        self, principal, run_id, expected_revision, expected_source_hash, updates, request_id,
    ) -> ChapterEditResult:
        self._validate_identity(run_id, request_id, expected_revision, expected_source_hash)
        run_dir = self._run_dir(run_id)

        # Phase 1: database validation, one-time MFA, request audit and outbox.
        async with self.db.session() as session:
            await lock_audit_chain(session)
            run = (await session.execute(text(
                "SELECT repository_id,document_revision,state_version FROM runs WHERE run_id=:run FOR UPDATE"
            ), {"run": run_id})).mappings().one_or_none()
            if run is None:
                raise KeyError("run not found")
            await self.rbac._require_in_session(
                session,
                principal,
                "chapter.edit",
                repository_id=run["repository_id"],
                run_id=run_id,
                reauth_token=getattr(principal, "reauth_token", ""),
            )
            if run["document_revision"] != expected_revision:
                raise ValueError("document revision does not match the database")
            details = self._details(
                run_id, request_id, expected_source_hash, "", expected_revision, "requested",
                before_revision=expected_revision,
            )
            await self._record(
                session,
                actor=principal.user_id,
                action="chapter.edit.requested",
                request_id=request_id,
                result="allowed",
                run_id=run_id,
                details=details,
            )
            state_version = run["state_version"]

        # Phase 2: no database transaction or row lock is held during file work.
        try:
            manifest = await asyncio.to_thread(
                self.updater, run_dir, expected_revision, expected_source_hash, updates,
            )
            revision, after_hash, ready, outcome, path, lifecycle = self._file_result(
                manifest, run_dir, expected_revision, expected_source_hash,
            )
        except Exception as exc:
            # There is no completed/blocked file result to register. In particular,
            # a stale loser must not consume the winner's state_version.
            async with self.db.session() as session:
                await lock_audit_chain(session)
                details = self._details(
                    run_id, request_id, expected_source_hash, "", expected_revision, "failed",
                    before_revision=expected_revision,
                )
                details["error_type"] = type(exc).__name__
                await self._record(
                    session,
                    actor=principal.user_id,
                    action="chapter.edit.failed",
                    request_id=request_id,
                    result="failed",
                    run_id=run_id,
                    details=details,
                    reason=type(exc).__name__,
                )
            raise

        # Phase 3: only an actual file result may consume the original state version.
        conflict = False
        async with self.db.session() as session:
            await lock_audit_chain(session)
            changed = (await session.execute(text(
                "UPDATE runs SET document_revision=:revision,lifecycle=:lifecycle,"
                "state_version=state_version+1 "
                "WHERE run_id=:run AND state_version=:version AND document_revision=:expected "
                "RETURNING state_version"
            ), {
                "run": run_id,
                "version": state_version,
                "expected": expected_revision,
                "revision": revision,
                "lifecycle": lifecycle,
            })).scalar_one_or_none()
            conflict = changed is None
            details = self._details(
                run_id,
                request_id,
                expected_source_hash,
                after_hash,
                revision,
                "conflict" if conflict else outcome,
                path,
                before_revision=expected_revision,
                file_result=outcome,
                database_registered=not conflict,
            )
            action = "chapter.edit.conflict" if conflict else f"chapter.edit.{outcome}"
            await self._record(
                session,
                actor=principal.user_id,
                action=action,
                request_id=request_id,
                result="conflict" if conflict else ("succeeded" if outcome == "completed" else "blocked"),
                run_id=run_id,
                details=details,
                reason="stale state_version or document revision" if conflict else "",
            )
        if conflict:
            raise ChapterEditConflict("run state_version changed; 文件结果登记冲突")
        return ChapterEditResult(
            run_id=run_id,
            request_id=request_id,
            before_source_hash=expected_source_hash,
            after_source_hash=after_hash,
            document_revision=revision,
            word_ready=ready,
            result=outcome,
            run_relative_path=path,
        )

    async def recover(
        self, principal, run_id, expected_revision, expected_source_hash, updates, request_id,
    ) -> ChapterEditResult:
        """Reconcile a verified file result without executing the updater again."""
        import hashlib
        import json

        self._validate_identity(run_id, request_id, expected_revision, expected_source_hash)
        run_dir = self._run_dir(run_id)
        zhuchuang = Path(__file__).resolve().parents[2] / "agent-infra" / "zhuchuang"
        directory = str(zhuchuang)
        if directory not in sys.path:
            sys.path.insert(0, directory)
        from evidence import redact_text
        from lifecycle import lifecycle_lock

        def redacted(value):
            if isinstance(value, str):
                return redact_text(value)
            if isinstance(value, list):
                return [redacted(item) for item in value]
            if isinstance(value, dict):
                return {key: redacted(item) for key, item in value.items()}
            return value

        try:
            with lifecycle_lock(run_dir):
                manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
                chapters = json.loads((run_dir / "chapters.json").read_text(encoding="utf-8"))
                actual_hash = hashlib.sha256(json.dumps(
                    chapters, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                ).encode("utf-8")).hexdigest()
                revision, after_hash, ready, outcome, path, lifecycle = self._file_result(
                    manifest, run_dir, expected_revision, expected_source_hash,
                )
                if actual_hash != after_hash:
                    raise ChapterEditConflict("磁盘 chapters 与 manifest source hash 不一致")
                if not isinstance(updates, dict) or not updates:
                    raise ChapterEditConflict("恢复请求缺少有效章节更新")
                for stage, patch in updates.items():
                    if (stage not in chapters or not isinstance(patch, dict)
                            or set(patch) != {"content"}
                            or chapters[stage].get("content") != redacted(patch["content"])):
                        raise ChapterEditConflict("当前四章内容不能证明属于原请求")
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, ChapterEditConflict):
                raise
            raise ChapterEditConflict("无法验证原四章文件结果") from exc

        async with self.db.session() as session:
            await lock_audit_chain(session)
            run = (await session.execute(text("""
                SELECT repository_id,document_revision,state_version
                FROM runs WHERE run_id=:run FOR UPDATE
            """), {"run": run_id})).mappings().one_or_none()
            if run is None:
                raise KeyError("run not found")
            # Recovery is still a high-risk registration write. Recheck the current
            # resource scope and consume a fresh MFA ticket in the same transaction.
            await self.rbac._require_in_session(
                session,
                principal,
                "chapter.edit",
                repository_id=run["repository_id"],
                run_id=run_id,
                reauth_token=getattr(principal, "reauth_token", ""),
            )
            events = (await session.execute(text("""
                SELECT action,payload_json FROM audit_events
                WHERE request_id=:request AND run_id=:run AND action LIKE 'chapter.edit.%'
                ORDER BY sequence
            """), {"request": request_id, "run": run_id})).mappings().all()
            if sum(row["action"] == "chapter.edit.requested" for row in events) != 1:
                raise ChapterEditConflict("原请求缺少唯一 requested 审计事实")
            terminal = [row for row in events if row["action"] in {
                "chapter.edit.completed", "chapter.edit.blocked",
                "chapter.edit.failed", "chapter.edit.conflict",
            }]
            if terminal:
                row = terminal[-1]
                payload = row["payload_json"]
                if (row["action"] not in {"chapter.edit.completed", "chapter.edit.blocked"}
                        or payload.get("after_source_hash") != after_hash
                        or payload.get("document_revision") != revision
                        or run["document_revision"] != revision):
                    raise ChapterEditConflict("原请求已有冲突或失败审计，不能恢复为成功")
            else:
                if run["document_revision"] == expected_revision:
                    changed = await session.execute(text("""
                        UPDATE runs SET document_revision=:revision,lifecycle=:lifecycle,
                          state_version=state_version+1
                        WHERE run_id=:run AND document_revision=:expected
                    """), {
                        "run": run_id, "revision": revision, "lifecycle": lifecycle,
                        "expected": expected_revision,
                    })
                    if changed.rowcount != 1:
                        raise ChapterEditConflict("四章恢复登记发生版本冲突")
                elif run["document_revision"] != revision:
                    raise ChapterEditConflict("数据库修订与已验证文件结果不一致")
                details = self._details(
                    run_id, request_id, expected_source_hash, after_hash, revision, outcome,
                    path, before_revision=expected_revision, file_result=outcome,
                    database_registered=True,
                )
                await self._record(
                    session, actor=principal.user_id, action=f"chapter.edit.{outcome}",
                    request_id=request_id,
                    result="succeeded" if outcome == "completed" else "blocked",
                    run_id=run_id, details=details, reason="verified crash recovery",
                )
        return ChapterEditResult(
            run_id=run_id, request_id=request_id, before_source_hash=expected_source_hash,
            after_source_hash=after_hash, document_revision=revision, word_ready=ready,
            result=outcome, run_relative_path=path,
        )
