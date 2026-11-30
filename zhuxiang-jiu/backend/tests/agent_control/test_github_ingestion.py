import asyncio
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone, UTC
from uuid import uuid4

import pytest
from sqlalchemy import text

from agent_control.audit import AuditService, verify_chain
from agent_control.github_ingestion import GitHubIngestion
from agent_control.notifications import (
    InboxNotificationSender,
    NotificationDispatcher,
    NotificationTimeout,
)

pytestmark = pytest.mark.postgres


@pytest.fixture(autouse=True)
async def clean_subscriptions(db):
    async with db.session() as session:
        await session.execute(text("DELETE FROM notification_subscriptions"))
    yield


SECRET = b"test-secret-that-is-longer-than-32-bytes"
ISSUE_BODY = "CANARY_RAW_ISSUE_BODY_DO_NOT_NOTIFY_8ab4b7"


def ready_body(*, number=50, title="控制面", body=ISSUE_BODY, repository=1):
    return json.dumps({
        "action": "labeled",
        "label": {"name": "agent:ready"},
        "repository": {"id": repository},
        "issue": {"number": number, "title": title, "body": body},
    }).encode()


def signature(body):
    return "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()


async def emit(db, topic, payload=None):
    async with db.session() as session:
        return await AuditService().emit(
            session,
            topic=topic,
            aggregate_id="aggregate-" + uuid4().hex,
            payload=payload or {"task_id": str(uuid4()), "status": "ready"},
        )


async def subscribe(db, topic, channel="inbox", recipient="owner", **values):
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO notification_subscriptions(
              topic,channel,recipient,quiet_start,quiet_end,timezone
            ) VALUES(:topic,:channel,:recipient,:quiet_start,:quiet_end,:timezone)
        """), {
            "topic": topic,
            "channel": channel,
            "recipient": recipient,
            "quiet_start": values.get("quiet_start"),
            "quiet_end": values.get("quiet_end"),
            "timezone": values.get("timezone", "UTC"),
        })


class FakeSender:
    def __init__(self, outcomes=()):
        self.outcomes = list(outcomes)
        self.calls = []
        self.reconcile_calls = []

    async def send(self, event, channel, recipient):
        self.calls.append((event["delivery_id"], channel, recipient))
        outcome = self.outcomes.pop(0) if self.outcomes else "external-1"
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def reconcile(self, event, channel, recipient, external_id):
        self.reconcile_calls.append((event["delivery_id"], external_id))
        return external_id or None


class DigestSender(FakeSender):
    def __init__(self, outcomes=()):
        super().__init__(outcomes)
        self.digest_calls = []

    async def send_digest(self, events, channel, recipient):
        self.digest_calls.append((events, channel, recipient))
        outcome = self.outcomes.pop(0) if self.outcomes else "digest-external"
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


async def test_signature_validation_and_malformed_payloads_fail_safely(db, run_id):
    ingestion = GitHubIngestion(db, signing_secret=SECRET)
    body = ready_body()
    assert ingestion.verify_signature(body, signature(body)) is None
    with pytest.raises(ValueError, match="signature"):
        ingestion.verify_signature(body, "sha256=" + "0" * 64)
    with pytest.raises(ValueError, match="32 bytes"):
        GitHubIngestion(db, signing_secret=b"short")

    for index, invalid in enumerate((
        b"{", b"[]", b'{"action":"labeled","label":{"name":"agent:ready"}}',
    )):
        with pytest.raises(ValueError):
            await ingestion.ingest(f"invalid-{index}", "issues", invalid, run_id=run_id)
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 0
        assert (await session.execute(text("SELECT count(*) FROM github_events"))).scalar_one() == 0


async def test_duplicate_ready_delivery_creates_one_revision(db, run_id):
    ingestion = GitHubIngestion(db, signing_secret=SECRET)
    body = ready_body()
    first = await ingestion.ingest("delivery-1", "issues", body, run_id=run_id)
    replay = await ingestion.ingest("delivery-1", "issues", body, run_id=run_id)
    assert first.created is True and first.duplicate is False
    assert replay.created is False and replay.duplicate is True
    assert first.task_id == replay.task_id
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 1
        assert (await session.execute(text("SELECT count(*) FROM task_revisions"))).scalar_one() == 1
        event = (await session.execute(text(
            "SELECT status,task_id FROM github_events WHERE delivery_id='delivery-1'"
        ))).mappings().one()
        assert event == {"status": "processed", "task_id": first.task_id}
        assert await verify_chain(session) is True


async def test_concurrent_identical_delivery_converges_without_unique_violation(db, run_id):
    ingestion = GitHubIngestion(db, signing_secret=SECRET)
    body = ready_body(number=51)
    results = await asyncio.gather(*[
        ingestion.ingest("concurrent-delivery", "issues", body, run_id=run_id)
        for _ in range(4)
    ])
    assert len({result.task_id for result in results}) == 1
    assert sum(result.created for result in results) == 1
    assert sum(result.duplicate for result in results) == 3
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM github_events"))).scalar_one() == 1
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 1
        assert await verify_chain(session) is True


async def test_same_delivery_with_changed_payload_or_event_is_rejected(db, run_id):
    ingestion = GitHubIngestion(db, signing_secret=SECRET)
    body = ready_body(number=52)
    await ingestion.ingest("stable-delivery", "issues", body, run_id=run_id)
    with pytest.raises(ValueError, match="different payload"):
        await ingestion.ingest(
            "stable-delivery", "issues", ready_body(number=52, title="changed"), run_id=run_id,
        )
    with pytest.raises(ValueError, match="different event"):
        await ingestion.ingest("stable-delivery", "pull_request", body, run_id=run_id)


async def test_event_task_audit_and_outbox_roll_back_together_then_retry(db, run_id, monkeypatch):
    from agent_control.tasks import TaskService

    original = TaskService.mark_ready
    failed = False

    async def fail_once(self, task_id, *, session=None):
        nonlocal failed
        assert session is not None
        if not failed:
            failed = True
            raise RuntimeError("ready failed")
        return await original(self, task_id, session=session)

    monkeypatch.setattr(TaskService, "mark_ready", fail_once)
    ingestion = GitHubIngestion(db, signing_secret=SECRET)
    body = ready_body(number=53)
    with pytest.raises(RuntimeError, match="ready failed"):
        await ingestion.ingest("rollback-delivery", "issues", body, run_id=run_id)
    async with db.session() as session:
        for table in ("github_events", "tasks", "audit_events", "notification_outbox"):
            assert (await session.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one() == 0
    result = await ingestion.ingest("rollback-delivery", "issues", body, run_id=run_id)
    assert result.created is True and result.duplicate is False


async def test_non_ready_and_label_removal_do_not_activate_or_cancel(db, run_id):
    ingestion = GitHubIngestion(db, signing_secret=SECRET)
    removed = json.dumps({
        "action": "unlabeled", "label": {"name": "agent:ready"},
        "repository": {"id": 1}, "issue": {"number": 54, "title": "ignored"},
    }).encode()
    ignored = await ingestion.ingest("unlabeled-first", "issues", removed, run_id=run_id)
    assert ignored.created is False and ignored.task_id is None and ignored.duplicate is False
    await ingestion.ingest("label-added", "issues", ready_body(number=55), run_id=run_id)
    removed_existing = json.dumps({
        "action": "unlabeled", "label": {"name": "agent:ready"},
        "repository": {"id": 1}, "issue": {"number": 55, "title": "控制面"},
    }).encode()
    result = await ingestion.ingest("label-removed", "issues", removed_existing, run_id=run_id)
    assert result.task_id is None
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 1
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE issue_number=55"
        ))).scalar_one() == "ready"
        assert (await session.execute(text(
            "SELECT count(*) FROM github_events WHERE status='processed' AND task_id IS NULL"
        ))).scalar_one() == 2


async def test_poll_delivery_id_is_stable_and_uses_the_same_ingest(db, run_id):
    body = ready_body(number=56)
    first_id = GitHubIngestion.poll_delivery_id(1, 56, body)
    assert first_id == GitHubIngestion.poll_delivery_id(1, 56, body)
    assert first_id.startswith("poll:1:56:")
    ingestion = GitHubIngestion(db, signing_secret=SECRET)
    first = await ingestion.ingest(first_id, "issues", body, run_id=run_id)
    replay = await ingestion.ingest(first_id, "issues", body, run_id=run_id)
    assert first.created is True and replay.duplicate is True


async def test_inbox_delivery_deduplicates_subscriptions_and_excludes_issue_body(db, run_id):
    ingestion = GitHubIngestion(db, signing_secret=SECRET)
    result = await ingestion.ingest("notify-safe", "issues", ready_body(number=57), run_id=run_id)
    topic = "task.ready"
    await subscribe(db, topic, recipient="alice")
    await subscribe(db, topic, recipient="bob")
    sender = InboxNotificationSender(db)
    report = await NotificationDispatcher(db, sender).dispatch_batch()
    assert report.delivered == 2
    async with db.session() as session:
        rows = (await session.execute(text("""
            SELECT d.status,i.recipient,CAST(i.payload_json AS text) payload_text
            FROM notification_deliveries d
            JOIN notification_inbox i ON i.delivery_id=d.id
            ORDER BY i.recipient
        """))).mappings().all()
        assert [(row["status"], row["recipient"]) for row in rows] == [
            ("delivered", "alice"), ("delivered", "bob"),
        ]
        assert all(ISSUE_BODY not in row["payload_text"] for row in rows)
        audit_text = (await session.execute(text(
            "SELECT coalesce(string_agg(CAST(payload_json AS text), ''), '') FROM audit_events"
        ))).scalar_one()
        assert ISSUE_BODY not in audit_text
        assert result.task_id is not None


async def test_dispatch_batch_limit_and_concurrent_dispatch_send_once(db):
    topic = "batch-" + uuid4().hex
    await subscribe(db, topic, recipient="one")
    await subscribe(db, topic, recipient="two")
    for _ in range(3):
        await emit(db, topic)
    sender = FakeSender()
    dispatcher = NotificationDispatcher(db, sender)
    report = await dispatcher.dispatch_batch(limit=2)
    assert report.delivered == 2 and len(sender.calls) == 2
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_deliveries WHERE status='delivered'"
        ))).scalar_one() == 2
    # Reset the remaining work to make both dispatchers race on the same outbox rows.
    sender.calls.clear()
    await asyncio.gather(dispatcher.dispatch_batch(limit=10), dispatcher.dispatch_batch(limit=10))
    assert len(sender.calls) == 4
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_deliveries WHERE status='delivered'"
        ))).scalar_one() == 6


async def test_external_sender_runs_without_holding_delivery_row_lock(db):
    topic = "locks-" + uuid4().hex
    await subscribe(db, topic, channel="fake", recipient="owner")
    await emit(db, topic)

    class LockCheckingSender(FakeSender):
        async def send(self, event, channel, recipient):
            async with db.session() as session:
                await session.execute(text(
                    "SELECT id FROM notification_deliveries WHERE id=:id FOR UPDATE NOWAIT"
                ), {"id": event["delivery_id"]})
            return await super().send(event, channel, recipient)

    report = await NotificationDispatcher(db, LockCheckingSender()).dispatch_batch()
    assert report.delivered == 1


async def test_failure_backoff_retry_and_dead_letter_do_not_undo_task(db, run_id):
    ingestion = GitHubIngestion(db, signing_secret=SECRET)
    ready = await ingestion.ingest("notify-failure", "issues", ready_body(number=58), run_id=run_id)
    sender = FakeSender([RuntimeError("private failure"), RuntimeError("still failing")])
    clock = [datetime(2026, 1, 1, tzinfo=UTC)]
    dispatcher = NotificationDispatcher(
        db, sender, max_attempts=2, backoff_seconds=60, now=lambda: clock[0],
    )
    await subscribe(db, "task.ready", channel="fake", recipient="owner")
    first = await dispatcher.dispatch_batch()
    assert first.retrying == 1 and first.dead == 0
    async with db.session() as session:
        delivery = (await session.execute(text(
            "SELECT status,attempts,next_attempt_at,last_error FROM notification_deliveries"
        ))).mappings().one()
        assert delivery["status"] == "pending" and delivery["attempts"] == 1
        assert delivery["next_attempt_at"] > clock[0]
        assert "private failure" not in delivery["last_error"]
        assert (await session.execute(text("SELECT status FROM tasks WHERE id=:id"), {"id": ready.task_id})).scalar_one() == "ready"
    clock[0] += timedelta(seconds=61)
    second = await dispatcher.dispatch_batch()
    assert second.dead == 1
    assert len(await dispatcher.dead_letters()) == 1
    async with db.session() as session:
        assert (await session.execute(text("SELECT status FROM tasks WHERE id=:id"), {"id": ready.task_id})).scalar_one() == "ready"


@pytest.mark.parametrize("outcome,report_field,target", [
    ("confirmed", "delivered", "delivered"),
    (False, "retrying", "pending"),
    (None, "reconciling", "reconciling"),
])
async def test_stale_delivering_reconciles_before_any_retry(
    db, outcome, report_field, target,
):
    topic = "recover-" + uuid4().hex
    await subscribe(db, topic, channel="fake", recipient="owner")
    event_id = await emit(db, topic)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO notification_deliveries(
              event_id,channel,recipient,status,attempts,external_id,lease_expires_at
            ) VALUES(:event,'fake','owner','delivering',1,'stale-external',now()-interval '1 second')
        """), {"event": event_id})
        await session.execute(text(
            "UPDATE notification_outbox SET status='delivering' WHERE event_id=:event"
        ), {"event": event_id})
    sender = FakeSender()
    reconciliations = []

    async def reconcile(event, channel, recipient, external_id):
        reconciliations.append((event["delivery_id"], external_id))
        return "after-crash" if outcome == "confirmed" else outcome

    sender.reconcile = reconcile
    dispatcher = NotificationDispatcher(db, sender)
    report = await dispatcher.dispatch_batch()
    assert getattr(report, report_field) == 1
    assert len(reconciliations) == 1 and sender.calls == []
    async with db.session() as session:
        row = (await session.execute(text(
            "SELECT status,attempts,external_id FROM notification_deliveries"
        ))).mappings().one()
        assert row["status"] == target and row["attempts"] == 1
        if outcome == "confirmed":
            assert row["external_id"] == "after-crash"
    if outcome is False:
        sender.outcomes.append("sent-after-not-sent")
        second = await dispatcher.dispatch_batch()
        assert second.delivered == 1 and len(sender.calls) == 1
    if outcome is None:
        dead = await dispatcher.dead_letters()
        assert len(dead) == 1 and dead[0]["status"] == "reconciling"


async def test_timeout_reconciles_external_result_before_marking_delivered(db):
    topic = "timeout-" + uuid4().hex
    await subscribe(db, topic, channel="fake", recipient="owner")
    await emit(db, topic)
    sender = FakeSender([NotificationTimeout("remote-42")])
    dispatcher = NotificationDispatcher(db, sender)
    first = await dispatcher.dispatch_batch()
    assert first.reconciling == 1 and first.delivered == 0
    async with db.session() as session:
        row = (await session.execute(text(
            "SELECT status,external_id FROM notification_deliveries"
        ))).mappings().one()
        assert row == {"status": "reconciling", "external_id": "remote-42"}
    second = await dispatcher.dispatch_batch()
    assert second.delivered == 1 and len(sender.reconcile_calls) == 1
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM notification_deliveries"
        ))).scalar_one() == "delivered"


async def test_unknown_timeout_stays_visible_for_reconciliation(db):
    topic = "unknown-" + uuid4().hex
    await subscribe(db, topic, channel="fake", recipient="owner")
    await emit(db, topic)
    sender = FakeSender([NotificationTimeout()])
    dispatcher = NotificationDispatcher(db, sender)
    report = await dispatcher.dispatch_batch()
    assert report.reconciling == 1
    dead = await dispatcher.dead_letters()
    assert len(dead) == 1 and dead[0]["status"] == "reconciling"
    second = await dispatcher.dispatch_batch()
    assert second.reconciling == 1
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM notification_deliveries"
        ))).scalar_one() == "reconciling"


@pytest.mark.parametrize("topic,expected", [("ordinary.notice", 0), ("production.safety_alert", 1)])
async def test_quiet_hours_defer_ordinary_but_not_production_safety(db, topic, expected):
    topic = topic + "-" + uuid4().hex
    await subscribe(
        db, topic, channel="fake", recipient="owner",
        quiet_start=22, quiet_end=6, timezone="Asia/Shanghai",
    )
    await emit(db, topic)
    # 2026-01-01 16:00 UTC is 2026-01-02 00:00 in Shanghai.
    sender = FakeSender()
    dispatcher = NotificationDispatcher(
        db, sender, now=lambda: datetime(2026, 1, 1, 16, tzinfo=UTC),
    )
    report = await dispatcher.dispatch_batch()
    assert report.delivered == expected
    assert len(sender.calls) == expected
    if expected == 0:
        assert report.deferred == 1
        async with db.session() as session:
            next_attempt = (await session.execute(text(
                "SELECT next_attempt_at FROM notification_deliveries"
            ))).scalar_one()
            assert next_attempt > datetime(2026, 1, 1, 16, tzinfo=UTC)


async def test_late_sender_failure_cannot_overwrite_recovered_success(db):
    topic = "fencing-" + uuid4().hex
    await subscribe(db, topic, channel="fake", recipient="owner")
    await emit(db, topic)
    entered = asyncio.Event()
    release = asyncio.Event()

    class LateFailureSender(FakeSender):
        async def send(self, event, channel, recipient):
            entered.set()
            await release.wait()
            raise RuntimeError("late failure")

    old = asyncio.create_task(NotificationDispatcher(db, LateFailureSender()).dispatch_batch())
    await entered.wait()
    async with db.session() as session:
        await session.execute(text(
            "UPDATE notification_deliveries SET external_id='recovered-external',"
            "lease_expires_at=now()-interval '1 second'"
        ))
    recovery_sender = FakeSender()
    recovered = await NotificationDispatcher(db, recovery_sender).dispatch_batch()
    assert recovered.delivered == 1 and recovery_sender.calls == []
    release.set()
    await old
    async with db.session() as session:
        row = (await session.execute(text(
            "SELECT status,attempts,external_id FROM notification_deliveries"
        ))).mappings().one()
        assert row == {
            "status": "delivered", "attempts": 1, "external_id": "recovered-external",
        }


async def test_reconciliation_is_not_claimed_twice_while_lookup_is_running(db):
    topic = "reconcile-lock-" + uuid4().hex
    await subscribe(db, topic, channel="fake", recipient="owner")
    await emit(db, topic)
    await NotificationDispatcher(db, FakeSender([NotificationTimeout("remote-77")])).dispatch_batch()
    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingReconcileSender(FakeSender):
        async def reconcile(self, event, channel, recipient, external_id):
            entered.set()
            await release.wait()
            return external_id

    active = asyncio.create_task(
        NotificationDispatcher(db, BlockingReconcileSender()).dispatch_batch()
    )
    await entered.wait()
    other_sender = FakeSender()
    other = await NotificationDispatcher(db, other_sender).dispatch_batch()
    assert other.claimed == 0
    assert other_sender.reconcile_calls == []
    release.set()
    await active


async def test_two_ordinary_events_use_one_digest_inbox_and_deliver_both(db):
    topic = "digest-" + uuid4().hex
    await subscribe(db, topic, recipient="owner")
    first_event = await emit(db, topic, {"task_id": "safe-1", "status": "ready"})
    second_event = await emit(db, topic, {"task_id": "safe-2", "status": "ready"})
    sender = InboxNotificationSender(db)
    report = await NotificationDispatcher(db, sender).dispatch_batch()
    assert report.delivered == 2
    async with db.session() as session:
        deliveries = (await session.execute(text(
            "SELECT event_id,status,external_id FROM notification_deliveries ORDER BY event_id"
        ))).mappings().all()
        assert {row["event_id"] for row in deliveries} == {first_event, second_event}
        assert {row["status"] for row in deliveries} == {"delivered"}
        assert len({row["external_id"] for row in deliveries}) == 1
        inbox = (await session.execute(text(
            "SELECT topic,payload_json FROM notification_inbox"
        ))).mappings().one()
        assert inbox["topic"] == "digest"
        assert set(inbox["payload_json"]) == {"count", "items"}
        assert inbox["payload_json"]["count"] == 2
        assert len(inbox["payload_json"]["items"]) == 2
        assert all(set(item) == {"topic", "aggregate_id"} for item in inbox["payload_json"]["items"])


async def test_quiet_hours_end_dispatches_one_digest_for_due_events(db):
    topic = "quiet-digest-" + uuid4().hex
    await subscribe(
        db, topic, channel="fake", recipient="owner",
        quiet_start=22, quiet_end=6, timezone="Asia/Shanghai",
    )
    await emit(db, topic)
    await emit(db, topic)
    clock = [datetime(2026, 1, 1, 16, tzinfo=UTC)]
    sender = DigestSender()
    dispatcher = NotificationDispatcher(db, sender, now=lambda: clock[0])
    deferred = await dispatcher.dispatch_batch()
    assert deferred.deferred == 2 and sender.digest_calls == []
    clock[0] = datetime(2026, 1, 1, 22, tzinfo=UTC)
    delivered = await dispatcher.dispatch_batch()
    assert delivered.delivered == 2
    assert len(sender.digest_calls) == 1 and len(sender.digest_calls[0][0]) == 2
    assert sender.calls == []


async def test_production_safety_alerts_are_never_aggregated(db):
    topic = "production.safety_digest-" + uuid4().hex
    await subscribe(db, topic, channel="fake", recipient="owner")
    await emit(db, topic)
    await emit(db, topic)
    sender = DigestSender()
    report = await NotificationDispatcher(db, sender).dispatch_batch()
    assert report.delivered == 2
    assert len(sender.calls) == 2 and sender.digest_calls == []


@pytest.mark.parametrize("failure,target,report_field", [
    (RuntimeError("digest failed"), "pending", "retrying"),
    (NotificationTimeout("digest-remote"), "reconciling", "reconciling"),
])
async def test_digest_failure_is_group_consistent_and_does_not_undo_task(
    db, run_id, failure, target, report_field,
):
    ingestion = GitHubIngestion(db, signing_secret=SECRET)
    ready = await ingestion.ingest(
        "digest-failure-" + uuid4().hex, "issues", ready_body(number=59), run_id=run_id,
    )
    await subscribe(db, "task.revision_created", channel="fake", recipient="owner")
    await subscribe(db, "task.ready", channel="fake", recipient="owner")
    sender = DigestSender([failure])
    report = await NotificationDispatcher(db, sender).dispatch_batch()
    assert getattr(report, report_field) == 2
    assert len(sender.digest_calls) == 1 and sender.calls == []
    async with db.session() as session:
        statuses = (await session.execute(text(
            "SELECT status FROM notification_deliveries"
        ))).scalars().all()
        assert statuses == [target, target]
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:id"
        ), {"id": ready.task_id})).scalar_one() == "ready"


async def test_digest_materializes_all_subscriptions_for_every_grouped_outbox(db):
    topic = "digest-all-subscriptions-" + uuid4().hex
    await subscribe(db, topic, recipient="alice")
    await subscribe(db, topic, recipient="bob")
    events = {await emit(db, topic), await emit(db, topic)}

    class CountingInboxSender(InboxNotificationSender):
        def __init__(self, database):
            super().__init__(database)
            self.digest_calls = []
            self.calls = []

        async def send(self, event, channel, recipient):
            self.calls.append((event, channel, recipient))
            return await super().send(event, channel, recipient)

        async def send_digest(self, events, channel, recipient):
            self.digest_calls.append((events, channel, recipient))
            return await super().send_digest(events, channel, recipient)

    sender = CountingInboxSender(db)
    report = await NotificationDispatcher(db, sender).dispatch_batch()
    assert report.delivered == 4
    assert sender.calls == []
    assert len(sender.digest_calls) == 2
    assert {call[2] for call in sender.digest_calls} == {"alice", "bob"}
    assert all(len(call[0]) == 2 for call in sender.digest_calls)
    async with db.session() as session:
        deliveries = (await session.execute(text(
            "SELECT event_id,recipient,status,external_id FROM notification_deliveries"
        ))).mappings().all()
        assert len(deliveries) == 4
        assert {row["event_id"] for row in deliveries} == events
        assert {row["recipient"] for row in deliveries} == {"alice", "bob"}
        assert {row["status"] for row in deliveries} == {"delivered"}
        for recipient in ("alice", "bob"):
            own = [row for row in deliveries if row["recipient"] == recipient]
            assert len(own) == 2 and len({row["external_id"] for row in own}) == 1
        inbox = (await session.execute(text(
            "SELECT recipient,payload_json FROM notification_inbox ORDER BY recipient"
        ))).mappings().all()
        assert [row["recipient"] for row in inbox] == ["alice", "bob"]
        assert all(row["payload_json"]["count"] == 2 for row in inbox)
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_outbox WHERE status='delivered'"
        ))).scalar_one() == 2


async def test_digest_timeout_reconciles_every_member_through_shared_external_id(db):
    topic = "digest-shared-reconcile-" + uuid4().hex
    await subscribe(db, topic, recipient="owner")
    await emit(db, topic)
    await emit(db, topic)

    class TimeoutAfterInboxDigest(InboxNotificationSender):
        async def send_digest(self, events, channel, recipient):
            external_id = await super().send_digest(events, channel, recipient)
            raise NotificationTimeout(external_id)

    dispatcher = NotificationDispatcher(db, TimeoutAfterInboxDigest(db))
    first = await dispatcher.dispatch_batch()
    assert first.reconciling == 2 and first.delivered == 0
    async with db.session() as session:
        rows = (await session.execute(text(
            "SELECT status,external_id FROM notification_deliveries"
        ))).mappings().all()
        assert {row["status"] for row in rows} == {"reconciling"}
        assert len({row["external_id"] for row in rows}) == 1
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_inbox"
        ))).scalar_one() == 1
    second = await dispatcher.dispatch_batch()
    assert second.delivered == 2
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_deliveries WHERE status='delivered'"
        ))).scalar_one() == 2
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_inbox"
        ))).scalar_one() == 1


async def test_unknown_digest_outcome_keeps_whole_group_in_dead_letter_view(db):
    topic = "digest-unknown-" + uuid4().hex
    await subscribe(db, topic, channel="fake", recipient="owner")
    await emit(db, topic)
    await emit(db, topic)
    dispatcher = NotificationDispatcher(db, DigestSender([NotificationTimeout()]))
    report = await dispatcher.dispatch_batch()
    assert report.reconciling == 2
    dead = await dispatcher.dead_letters()
    assert len(dead) == 2
    assert {row["status"] for row in dead} == {"reconciling"}


@pytest.mark.parametrize("external_id", ["plain-external-id", "inbox-digest:not-a-uuid"])
async def test_inbox_reconcile_handles_non_uuid_external_ids_safely(db, external_id):
    event = {"delivery_id": uuid4()}
    result = await InboxNotificationSender(db).reconcile(
        event, "inbox", "owner", external_id,
    )
    assert result is None
