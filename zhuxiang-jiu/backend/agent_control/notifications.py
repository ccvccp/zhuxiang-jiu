import json
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, UTC
from typing import Protocol
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import text


class NotificationSender(Protocol):
    async def send(self, event, channel, recipient) -> str:
        ...


class NotificationTimeout(TimeoutError):
    """The sender cannot prove whether the remote side accepted the notification."""

    def __init__(self, external_id: str = ""):
        super().__init__("notification outcome is unknown")
        self.external_id = external_id


class _Superseded(Exception):
    pass


@dataclass
class DeliveryReport:
    claimed: int = 0
    delivered: int = 0
    retrying: int = 0
    dead: int = 0
    reconciling: int = 0
    deferred: int = 0
    superseded: int = 0
    delivery_ids: list[UUID] = field(default_factory=list)


class InboxNotificationSender:
    def __init__(self, db):
        self.db = db

    async def send(self, event, channel, recipient) -> str:
        if channel != "inbox":
            raise ValueError("inbox sender only supports the inbox channel")
        async with self.db.session() as session:
            await session.execute(text("""
                INSERT INTO notification_inbox(delivery_id,recipient,topic,payload_json)
                VALUES(:delivery,:recipient,:topic,CAST(:payload AS jsonb))
                ON CONFLICT(delivery_id) DO NOTHING
            """), {
                "delivery": event["delivery_id"],
                "recipient": recipient,
                "topic": event["topic"],
                "payload": json.dumps(event["payload_json"], ensure_ascii=False),
            })
        return f"inbox:{event['delivery_id']}"

    async def send_digest(self, events, channel, recipient) -> str:
        if channel != "inbox":
            raise ValueError("inbox sender only supports the inbox channel")
        if not events:
            raise ValueError("digest requires at least one event")
        delivery_id = events[0]["delivery_id"]
        payload = {
            "count": len(events),
            "items": [
                {"topic": event["topic"], "aggregate_id": event["aggregate_id"]}
                for event in events
            ],
        }
        async with self.db.session() as session:
            await session.execute(text("""
                INSERT INTO notification_inbox(delivery_id,recipient,topic,payload_json)
                VALUES(:delivery,:recipient,'digest',CAST(:payload AS jsonb))
                ON CONFLICT(delivery_id) DO NOTHING
            """), {
                "delivery": delivery_id,
                "recipient": recipient,
                "payload": json.dumps(payload, ensure_ascii=False),
            })
        return f"inbox-digest:{delivery_id}"

    async def reconcile(self, event, channel, recipient, external_id) -> str | bool | None:
        delivery_id = event["delivery_id"]
        if isinstance(external_id, str) and external_id.startswith("inbox-digest:"):
            encoded = external_id.removeprefix("inbox-digest:")
            try:
                shared_id = UUID(encoded)
            except ValueError:
                return None
            if encoded != str(shared_id):
                return None
            delivery_id = shared_id
        async with self.db.session() as session:
            topic = (await session.execute(text("""
                SELECT topic FROM notification_inbox
                WHERE delivery_id=:delivery AND recipient=:recipient
            """), {"delivery": delivery_id, "recipient": recipient})).scalar_one_or_none()
        if topic is None:
            return None
        prefix = "inbox-digest" if topic == "digest" else "inbox"
        return f"{prefix}:{delivery_id}"


# Concise alias for integrations that do not need the explicit transport name.
InboxSender = InboxNotificationSender


class NotificationDispatcher:
    def __init__(
        self,
        db,
        senders,
        *,
        max_attempts: int = 5,
        backoff_seconds: int = 30,
        lease_seconds: int = 60,
        now=None,
    ):
        if max_attempts < 1 or backoff_seconds < 0 or lease_seconds < 1:
            raise ValueError("invalid notification retry settings")
        self.db = db
        self.senders = senders
        self.max_attempts = max_attempts
        self.backoff_seconds = backoff_seconds
        self.lease_seconds = lease_seconds
        self.now = now or (lambda: datetime.now(UTC))

    def _sender_for(self, channel):
        return self.senders.get(channel) if isinstance(self.senders, dict) else self.senders

    @staticmethod
    def _production_safety(topic: str) -> bool:
        return topic.startswith("production.safety") or topic.startswith("security.alert")

    @staticmethod
    def _quiet_until(row, now: datetime):
        start, end = row["quiet_start"], row["quiet_end"]
        if start is None or end is None or start == end:
            return None
        try:
            zone = ZoneInfo(row["timezone"])
        except (ZoneInfoNotFoundError, TypeError):
            zone = UTC
        local = now.astimezone(zone)
        hour = local.hour
        active = start <= hour < end if start < end else hour >= start or hour < end
        if not active:
            return None
        end_date = local.date()
        if start > end and hour >= start:
            end_date += timedelta(days=1)
        local_end = datetime.combine(end_date, time(hour=end), tzinfo=zone)
        return local_end.astimezone(UTC)

    async def _recover_stale(self, now: datetime) -> None:
        async with self.db.session() as session:
            await session.execute(text("""
                WITH recovered AS (
                  UPDATE notification_deliveries
                  SET status='reconciling',next_attempt_at=:now,lease_expires_at=NULL,
                      delivery_fence=delivery_fence+1,
                      last_error='delivery lease expired; reconciliation required',updated_at=now()
                  WHERE status='delivering' AND lease_expires_at<=now()
                  RETURNING event_id
                )
                UPDATE notification_outbox o
                SET status='delivering'
                WHERE o.event_id IN (SELECT event_id FROM recovered)
            """), {"now": now})

    async def _claim(self, now: datetime, handled: set[UUID]):
        async with self.db.session() as session:
            outbox = (await session.execute(text("""
                SELECT o.event_id,o.topic,o.aggregate_id,o.payload_json
                FROM notification_outbox o
                WHERE (
                  (o.status='pending' AND o.available_at<=now())
                  OR (o.status='delivering' AND EXISTS(
                    SELECT 1 FROM notification_deliveries r
                    WHERE r.event_id=o.event_id AND r.status='reconciling'
                      AND r.next_attempt_at<=:now
                  ))
                )
                AND EXISTS(
                  SELECT 1 FROM notification_subscriptions s
                  LEFT JOIN notification_deliveries d
                    ON d.event_id=o.event_id AND d.channel=s.channel AND d.recipient=s.recipient
                      AND d.digest_window_seconds=s.digest_window_seconds
                  WHERE s.topic=o.topic AND s.enabled AND (
                    d.id IS NULL OR (
                      NOT (d.id=ANY(CAST(:handled AS uuid[]))) AND (
                        (d.status='pending' AND d.next_attempt_at<=:now)
                        OR (d.status='reconciling' AND d.next_attempt_at<=:now)
                      )
                    )
                  )
                )
                ORDER BY o.created_at,o.event_id
                FOR UPDATE OF o SKIP LOCKED
                LIMIT 1
            """), {"now": now, "handled": list(handled)})).mappings().first()
            if outbox is None:
                return None

            await session.execute(text("""
                INSERT INTO notification_deliveries(
                  event_id,channel,recipient,digest_window_seconds,next_attempt_at
                )
                SELECT :event,s.channel,s.recipient,s.digest_window_seconds,:now
                FROM notification_subscriptions s
                WHERE s.topic=:topic AND s.enabled
                ON CONFLICT(event_id,channel,recipient,digest_window_seconds) DO NOTHING
            """), {"event": outbox["event_id"], "topic": outbox["topic"], "now": now})
            delivery = (await session.execute(text("""
                SELECT d.*,s.quiet_start,s.quiet_end,s.timezone
                FROM notification_deliveries d
                JOIN notification_subscriptions s
                  ON s.topic=:topic AND s.channel=d.channel AND s.recipient=d.recipient
                    AND s.digest_window_seconds=d.digest_window_seconds
                WHERE d.event_id=:event AND s.enabled
                  AND NOT (d.id=ANY(CAST(:handled AS uuid[])))
                  AND (
                    (d.status='pending' AND d.next_attempt_at<=:now)
                    OR (d.status='reconciling' AND d.next_attempt_at<=:now)
                  )
                ORDER BY d.channel,d.recipient
                LIMIT 1
            """), {
                "event": outbox["event_id"], "topic": outbox["topic"],
                "now": now, "handled": list(handled),
            })).mappings().first()
            if delivery is None:
                await self._refresh_outbox(session, outbox["event_id"])
                return None

            previous_status = delivery["status"]
            if previous_status == "pending":
                quiet_until = self._quiet_until(delivery, now)
                if quiet_until is not None and not self._production_safety(outbox["topic"]):
                    await session.execute(text("""
                        UPDATE notification_deliveries
                        SET next_attempt_at=:until,updated_at=now() WHERE id=:id
                    """), {"until": quiet_until, "id": delivery["id"]})
                    await self._refresh_outbox(session, outbox["event_id"])
                    return {"deferred": True, "delivery_id": delivery["id"]}
                await session.execute(text("""
                    UPDATE notification_deliveries
                    SET status='delivering',attempts=attempts+1,
                        lease_expires_at=:lease,delivery_fence=delivery_fence+1,updated_at=now()
                    WHERE id=:id
                """), {
                    "lease": now + timedelta(seconds=self.lease_seconds),
                    "id": delivery["id"],
                })
            else:
                await session.execute(text("""
                    UPDATE notification_deliveries
                    SET lease_expires_at=:lease,next_attempt_at=:lease,
                        delivery_fence=delivery_fence+1,updated_at=now()
                    WHERE id=:id
                """), {
                    "lease": now + timedelta(seconds=self.lease_seconds),
                    "id": delivery["id"],
                })
            await session.execute(text(
                "UPDATE notification_outbox SET status='delivering' WHERE event_id=:event"
            ), {"event": outbox["event_id"]})
            return {
                "deferred": False,
                "delivery_id": delivery["id"],
                "event_id": outbox["event_id"],
                "topic": outbox["topic"],
                "aggregate_id": outbox["aggregate_id"],
                "payload_json": outbox["payload_json"],
                "channel": delivery["channel"],
                "recipient": delivery["recipient"],
                "external_id": delivery["external_id"],
                "delivery_fence": delivery["delivery_fence"] + 1,
                "digest_window_seconds": delivery["digest_window_seconds"],
                "previous_status": previous_status,
                "attempts": delivery["attempts"] + (1 if previous_status == "pending" else 0),
            }

    async def _claim_digest_group(self, anchor, now: datetime, remaining: int):
        """Claim due ordinary events for the same destination in one short transaction."""
        if remaining < 1:
            return []
        async with self.db.session() as session:
            outboxes = (await session.execute(text("""
                SELECT o.event_id,o.topic,o.aggregate_id,o.payload_json,o.created_at
                FROM notification_outbox o
                WHERE o.event_id<>:anchor AND o.status='pending' AND o.available_at<=now()
                  AND o.topic NOT LIKE 'production.safety%'
                  AND o.topic NOT LIKE 'security.alert%'
                  AND EXISTS(
                    SELECT 1 FROM notification_subscriptions s
                    LEFT JOIN notification_deliveries d
                      ON d.event_id=o.event_id AND d.channel=s.channel AND d.recipient=s.recipient
                      AND d.digest_window_seconds=s.digest_window_seconds
                    WHERE s.topic=o.topic AND s.channel=:channel AND s.recipient=:recipient
                      AND s.digest_window_seconds=:window AND s.enabled AND (
                        d.id IS NULL OR (d.status='pending' AND d.next_attempt_at<=:now)
                      )
                  )
                ORDER BY o.created_at,o.event_id
                FOR UPDATE OF o SKIP LOCKED
                LIMIT :remaining
            """), {
                "anchor": anchor["event_id"], "channel": anchor["channel"],
                "recipient": anchor["recipient"], "window": anchor["digest_window_seconds"],
                "now": now, "remaining": remaining,
            })).mappings().all()
            if not outboxes:
                return []
            for outbox in outboxes:
                await session.execute(text("""
                    INSERT INTO notification_deliveries(
                      event_id,channel,recipient,digest_window_seconds,next_attempt_at
                    )
                    SELECT :event,s.channel,s.recipient,s.digest_window_seconds,:now
                    FROM notification_subscriptions s
                    WHERE s.topic=:topic AND s.enabled
                    ON CONFLICT(event_id,channel,recipient,digest_window_seconds) DO NOTHING
                """), {
                    "event": outbox["event_id"], "topic": outbox["topic"], "now": now,
                })
            rows = (await session.execute(text("""
                SELECT d.*,o.topic,o.aggregate_id,o.payload_json,o.created_at,
                       s.quiet_start,s.quiet_end,s.timezone
                FROM notification_deliveries d
                JOIN notification_outbox o ON o.event_id=d.event_id
                JOIN notification_subscriptions s
                  ON s.topic=o.topic AND s.channel=d.channel AND s.recipient=d.recipient
                    AND s.digest_window_seconds=d.digest_window_seconds
                WHERE d.event_id=ANY(CAST(:events AS uuid[]))
                  AND d.channel=:channel AND d.recipient=:recipient
                  AND d.digest_window_seconds=:window AND s.enabled
                  AND d.status='pending' AND d.next_attempt_at<=:now
                ORDER BY o.created_at,o.event_id
            """), {
                "events": [row["event_id"] for row in outboxes],
                "channel": anchor["channel"], "recipient": anchor["recipient"],
                "window": anchor["digest_window_seconds"], "now": now,
            })).mappings().all()
            claims = []
            lease = now + timedelta(seconds=self.lease_seconds)
            for delivery in rows:
                quiet_until = self._quiet_until(delivery, now)
                if quiet_until is not None:
                    await session.execute(text("""
                        UPDATE notification_deliveries
                        SET next_attempt_at=:until,updated_at=now() WHERE id=:id
                    """), {"until": quiet_until, "id": delivery["id"]})
                    await self._refresh_outbox(session, delivery["event_id"])
                    continue
                await session.execute(text("""
                    UPDATE notification_deliveries
                    SET status='delivering',attempts=attempts+1,
                        lease_expires_at=:lease,delivery_fence=delivery_fence+1,updated_at=now()
                    WHERE id=:id
                """), {"lease": lease, "id": delivery["id"]})
                await session.execute(text(
                    "UPDATE notification_outbox SET status='delivering' WHERE event_id=:event"
                ), {"event": delivery["event_id"]})
                claims.append({
                    "deferred": False,
                    "delivery_id": delivery["id"],
                    "event_id": delivery["event_id"],
                    "topic": delivery["topic"],
                    "aggregate_id": delivery["aggregate_id"],
                    "payload_json": delivery["payload_json"],
                    "channel": delivery["channel"],
                    "recipient": delivery["recipient"],
                    "external_id": delivery["external_id"],
                    "delivery_fence": delivery["delivery_fence"] + 1,
                    "digest_window_seconds": delivery["digest_window_seconds"],
                    "previous_status": "pending",
                    "attempts": delivery["attempts"] + 1,
                })
            return claims

    @staticmethod
    async def _refresh_outbox(session, event_id) -> None:
        await session.execute(text("""
            UPDATE notification_outbox o
            SET status=summary.status,
                available_at=coalesce(summary.available_at,o.available_at)
            FROM (
              SELECT d.event_id,
                CASE
                  WHEN bool_or(d.status='delivering') THEN 'delivering'
                  WHEN bool_or(d.status='reconciling') THEN 'delivering'
                  WHEN bool_or(d.status='pending') THEN 'pending'
                  WHEN bool_or(d.status='dead') THEN 'dead'
                  ELSE 'delivered'
                END status,
                min(d.next_attempt_at) FILTER(WHERE d.status='pending') available_at
              FROM notification_deliveries d WHERE d.event_id=:event
              GROUP BY d.event_id
            ) summary
            WHERE o.event_id=summary.event_id
        """), {"event": event_id})

    async def renew(self, claim):
        now = self.now()
        async with self.db.session() as session:
            result = await session.execute(text("""
                UPDATE notification_deliveries
                SET lease_expires_at=:lease,updated_at=now()
                WHERE id=:id AND delivery_fence=:fence
                  AND status IN ('delivering','reconciling')
            """), {
                "id": claim["delivery_id"], "fence": claim["delivery_fence"],
                "lease": now + timedelta(seconds=self.lease_seconds),
            })
            return result.rowcount == 1

    async def _success(self, claim, external_id: str) -> str:
        async with self.db.session() as session:
            updated = (await session.execute(text("""
                UPDATE notification_deliveries
                SET status='delivered',external_id=:external,delivered_at=now(),
                    lease_expires_at=NULL,last_error='',updated_at=now()
                WHERE id=:id AND attempts=:attempts AND delivery_fence=:fence
                  AND status IN ('delivering','reconciling')
                RETURNING id
            """), {
                "id": claim["delivery_id"], "external": external_id,
                "attempts": claim["attempts"], "fence": claim["delivery_fence"],
            })).scalar_one_or_none()
            if updated is None:
                return "superseded"
            await self._refresh_outbox(session, claim["event_id"])
        return "delivered"

    async def _not_sent(self, claim, now: datetime) -> str:
        async with self.db.session() as session:
            updated = (await session.execute(text("""
                UPDATE notification_deliveries
                SET status='pending',next_attempt_at=:now,lease_expires_at=NULL,
                    last_error='remote confirmed not sent; retry scheduled',updated_at=now()
                WHERE id=:id AND attempts=:attempts AND delivery_fence=:fence AND status='reconciling'
                RETURNING id
            """), {
                "id": claim["delivery_id"], "attempts": claim["attempts"],
                        "fence": claim["delivery_fence"], "now": now,
            })).scalar_one_or_none()
            if updated is None:
                return "superseded"
            await self._refresh_outbox(session, claim["event_id"])
        return "retrying"

    async def _digest_success(self, claims, external_id: str) -> str:
        try:
            async with self.db.session() as session:
                for claim in claims:
                    updated = (await session.execute(text("""
                        UPDATE notification_deliveries
                        SET status='delivered',external_id=:external,delivered_at=now(),
                            lease_expires_at=NULL,last_error='',updated_at=now()
                        WHERE id=:id AND attempts=:attempts AND delivery_fence=:fence
                          AND status IN ('delivering','reconciling')
                        RETURNING id
                    """), {
                        "id": claim["delivery_id"], "attempts": claim["attempts"],
                        "fence": claim["delivery_fence"],
                        "external": external_id,
                    })).scalar_one_or_none()
                    if updated is None:
                        raise _Superseded()
                for event_id in {claim["event_id"] for claim in claims}:
                    await self._refresh_outbox(session, event_id)
        except _Superseded:
            return "superseded"
        return "delivered"

    async def _digest_failure(self, claims, now: datetime) -> str:
        attempts = max(claim["attempts"] for claim in claims)
        dead = attempts >= self.max_attempts
        next_attempt = now + timedelta(
            seconds=self.backoff_seconds * (2 ** max(0, attempts - 1))
        )
        try:
            async with self.db.session() as session:
                for claim in claims:
                    updated = (await session.execute(text("""
                        UPDATE notification_deliveries
                        SET status=:status,next_attempt_at=:next,lease_expires_at=NULL,
                            last_error=:error,updated_at=now()
                        WHERE id=:id AND attempts=:attempts AND delivery_fence=:fence AND status='delivering'
                        RETURNING id
                    """), {
                        "id": claim["delivery_id"], "attempts": claim["attempts"],
                        "fence": claim["delivery_fence"],
                        "status": "dead" if dead else "pending", "next": next_attempt,
                        "error": (
                            "digest delivery attempts exhausted" if dead
                            else "digest send failed; group retry scheduled"
                        ),
                    })).scalar_one_or_none()
                    if updated is None:
                        raise _Superseded()
                for event_id in {claim["event_id"] for claim in claims}:
                    await self._refresh_outbox(session, event_id)
        except _Superseded:
            return "superseded"
        return "dead" if dead else "retrying"

    async def _digest_reconciling(self, claims, now: datetime, external_id="") -> str:
        try:
            async with self.db.session() as session:
                for claim in claims:
                    updated = (await session.execute(text("""
                        UPDATE notification_deliveries
                        SET status='reconciling',
                            external_id=CASE WHEN :external<>'' THEN :external ELSE external_id END,
                            next_attempt_at=:now,lease_expires_at=NULL,
                            last_error='digest outcome unknown; group reconciliation required',
                            updated_at=now()
                        WHERE id=:id AND attempts=:attempts AND delivery_fence=:fence
                          AND status IN ('delivering','reconciling')
                        RETURNING id
                    """), {
                        "id": claim["delivery_id"], "attempts": claim["attempts"],
                        "fence": claim["delivery_fence"],
                        "external": external_id, "now": now,
                    })).scalar_one_or_none()
                    if updated is None:
                        raise _Superseded()
                for event_id in {claim["event_id"] for claim in claims}:
                    await self._refresh_outbox(session, event_id)
        except _Superseded:
            return "superseded"
        return "reconciling"

    async def _failure(self, claim, now: datetime) -> str:
        attempts = claim["attempts"]
        dead = attempts >= self.max_attempts
        async with self.db.session() as session:
            updated = (await session.execute(text("""
                UPDATE notification_deliveries
                SET status=:status,next_attempt_at=:next,lease_expires_at=NULL,
                    last_error=:error,updated_at=now()
                WHERE id=:id AND attempts=:attempts AND delivery_fence=:fence AND status='delivering'
                RETURNING id
            """), {
                "id": claim["delivery_id"], "attempts": attempts,
                "fence": claim["delivery_fence"],
                "status": "dead" if dead else "pending",
                "next": now + timedelta(seconds=self.backoff_seconds * (2 ** max(0, attempts - 1))),
                "error": "delivery attempts exhausted" if dead else "notification send failed; retry scheduled",
            })).scalar_one_or_none()
            if updated is None:
                return "superseded"
            await self._refresh_outbox(session, claim["event_id"])
        return "dead" if dead else "retrying"

    async def _reconciling(self, claim, now: datetime, external_id="", *, retry_later=False) -> str:
        async with self.db.session() as session:
            updated = (await session.execute(text("""
                UPDATE notification_deliveries
                SET status='reconciling',external_id=CASE WHEN :external<>'' THEN :external ELSE external_id END,
                    next_attempt_at=:next,lease_expires_at=NULL,
                    last_error='send outcome unknown; reconciliation required',updated_at=now()
                WHERE id=:id AND attempts=:attempts AND delivery_fence=:fence
                  AND status IN ('delivering','reconciling')
                RETURNING id
            """), {
                "id": claim["delivery_id"], "attempts": claim["attempts"],
                        "fence": claim["delivery_fence"],
                "external": external_id,
                "next": now + timedelta(seconds=self.backoff_seconds if retry_later else 0),
            })).scalar_one_or_none()
            if updated is None:
                return "superseded"
            await self._refresh_outbox(session, claim["event_id"])
        return "reconciling"

    async def _reconcile(self, claim, now: datetime) -> str:
        sender = self._sender_for(claim["channel"])
        reconcile = getattr(sender, "reconcile", None) or getattr(sender, "lookup", None)
        if reconcile is None:
            return await self._reconciling(claim, now, retry_later=True)
        try:
            external_id = await reconcile(
                self._public_event(claim), claim["channel"], claim["recipient"], claim["external_id"],
            )
        except Exception:
            external_id = None
        if external_id is False:
            return await self._not_sent(claim, now)
        if isinstance(external_id, str) and external_id.strip():
            return await self._success(claim, external_id)
        return await self._reconciling(claim, now, retry_later=True)

    @staticmethod
    def _public_event(claim):
        return {
            key: claim[key]
            for key in ("delivery_id", "event_id", "topic", "aggregate_id", "payload_json")
        }

    async def dispatch_batch(self, limit: int = 100) -> DeliveryReport:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 1000:
            raise ValueError("notification batch limit must be between 1 and 1000")
        report = DeliveryReport()
        handled: set[UUID] = set()
        now = self.now()
        if now.tzinfo is None:
            raise ValueError("notification clock must be timezone-aware")
        now = now.astimezone(UTC)
        await self._recover_stale(now)

        while report.claimed < limit:
            claim = await self._claim(now, handled)
            if claim is None:
                break
            delivery_id = claim["delivery_id"]
            handled.add(delivery_id)
            if claim["deferred"]:
                report.deferred += 1
                continue
            report.claimed += 1
            report.delivery_ids.append(delivery_id)
            outcome_count = 1
            if claim["previous_status"] == "reconciling":
                outcome = await self._reconcile(claim, now)
            else:
                sender = self._sender_for(claim["channel"])
                claims = [claim]
                try:
                    if sender is None:
                        raise RuntimeError("no sender configured")
                    send_digest = getattr(sender, "send_digest", None)
                    if callable(send_digest) and not self._production_safety(claim["topic"]):
                        extra = await self._claim_digest_group(
                            claim, now, limit - report.claimed,
                        )
                        if extra:
                            claims.extend(extra)
                            handled.update(item["delivery_id"] for item in extra)
                            report.claimed += len(extra)
                            report.delivery_ids.extend(item["delivery_id"] for item in extra)
                    if len(claims) > 1:
                        outcome_count = len(claims)
                        external_id = await send_digest(
                            [self._public_event(item) for item in claims],
                            claim["channel"], claim["recipient"],
                        )
                        if not isinstance(external_id, str) or not external_id.strip():
                            outcome = await self._digest_reconciling(claims, now)
                        else:
                            outcome = await self._digest_success(claims, external_id)
                    else:
                        external_id = await sender.send(
                            self._public_event(claim), claim["channel"], claim["recipient"],
                        )
                        if not isinstance(external_id, str) or not external_id.strip():
                            outcome = await self._reconciling(claim, now)
                        else:
                            outcome = await self._success(claim, external_id)
                except (TimeoutError, NotificationTimeout) as exc:
                    if len(claims) > 1:
                        outcome_count = len(claims)
                        outcome = await self._digest_reconciling(
                            claims, now, getattr(exc, "external_id", ""),
                        )
                    else:
                        outcome = await self._reconciling(
                            claim, now, getattr(exc, "external_id", ""),
                        )
                except Exception:
                    if len(claims) > 1:
                        outcome_count = len(claims)
                        outcome = await self._digest_failure(claims, now)
                    else:
                        outcome = await self._failure(claim, now)
            setattr(report, outcome, getattr(report, outcome) + outcome_count)
        return report

    async def dead_letters(self) -> list[dict]:
        async with self.db.session() as session:
            rows = (await session.execute(text("""
                SELECT d.id,d.event_id,o.topic,d.channel,d.recipient,d.status,d.attempts,
                       d.external_id,d.last_error,d.updated_at
                FROM notification_deliveries d
                JOIN notification_outbox o ON o.event_id=d.event_id
                WHERE d.status IN ('dead','reconciling')
                ORDER BY d.updated_at,d.id
            """))).mappings().all()
        return [dict(row) for row in rows]
