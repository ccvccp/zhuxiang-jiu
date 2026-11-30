import hashlib
import secrets
from dataclasses import replace
from uuid import UUID

import pytest
from sqlalchemy import text

from agent_control.rbac import (
    ACTION_ROLES,
    AuthorizationDenied,
    Principal,
    RBACService,
    ROLES,
)
from agent_control.auth import require_principal

pytestmark = pytest.mark.postgres


async def _issue_ticket(db, user_id, *, expired=False, mfa=True):
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO reauth_tickets(user_id,token_hash,expires_at,mfa_verified)
            VALUES(
              :user_id,:token_hash,
              now()+(:lifetime_seconds * interval '1 second'),:mfa
            )
        """), {
            "user_id": user_id,
            "token_hash": token_hash,
            "lifetime_seconds": -60 if expired else 300,
            "mfa": mfa,
        })
    return token


async def _fresh_reauth(db, principal, **ticket_options):
    token = await _issue_ticket(db, principal.user_id, **ticket_options)
    return replace(principal, reauth_token=token)


@pytest.fixture(autouse=True)
async def rbac_state(db):
    async with db.session() as session:
        await session.execute(text("TRUNCATE role_grants, reauth_tickets"))
        await session.execute(text("""
            INSERT INTO role_grants(subject_user_id,role,repository_id,granted_by,request_id)
            VALUES(1,'system_owner',NULL,1,'fixture-owner')
        """))


@pytest.fixture
async def owner(db):
    return Principal(
        1, "owner", "owner-session-secret",
        reauth_token=await _issue_ticket(db, 1),
    )


@pytest.fixture
async def operator(db):
    return Principal(
        2, "operator", "operator-session-secret",
        reauth_token=await _issue_ticket(db, 2),
    )


@pytest.fixture
async def service_account(db):
    return Principal(
        3, "service", "service-session-secret",
        reauth_token=await _issue_ticket(db, 3),
        service_account=True,
    )


async def test_role_and_scope_are_both_required(db, owner, operator):
    service = RBACService(db)
    grant = await service.grant(
        owner, operator.user_id, "operator", {"repository_id": 1},
        owner.reauth_token, "req-grant",
    )
    assert isinstance(grant, UUID)
    await service.require(operator, "task.pause", repository_id=1)
    with pytest.raises(AuthorizationDenied):
        await service.require(operator, "task.pause", repository_id=2)
    with pytest.raises(AuthorizationDenied):
        await service.require(
            operator, "role.grant", repository_id=1,
            reauth_token=operator.reauth_token,
        )


async def test_run_and_environment_scopes_must_both_match(db, owner, operator):
    service = RBACService(db)
    await service.grant(
        owner, operator.user_id, "operator",
        {"repository_id": 1, "run_id": "run-1", "environment": "staging"},
        owner.reauth_token, "req-scoped-grant",
    )
    await service.require(
        operator, "task.pause", repository_id=1,
        run_id="run-1", environment="staging",
    )
    for run_id, environment in (("run-2", "staging"), ("run-1", "production")):
        with pytest.raises(AuthorizationDenied):
            await service.require(
                operator, "task.pause", repository_id=1,
                run_id=run_id, environment=environment,
            )


async def test_system_owner_scope_comes_from_database_not_principal_claims(db, owner):
    service = RBACService(db)
    await service.require(owner, "run.view", repository_id=999)
    impostor = Principal(999, "system_owner", "forged-session")
    with pytest.raises(AuthorizationDenied):
        await service.require(impostor, "run.view", repository_id=1)


async def test_service_account_cannot_escalate_even_with_owner_grant(
    db, owner, service_account,
):
    service = RBACService(db)
    await service.grant(
        owner, service_account.user_id, "system_owner", {"repository_id": 1},
        owner.reauth_token, "req-service-owner",
    )
    with pytest.raises(AuthorizationDenied, match="service accounts"):
        await service.grant(
            service_account, service_account.user_id, "system_owner",
            {"repository_id": 1}, service_account.reauth_token, "req-self",
        )
    async with db.session() as session:
        consumed = (await session.execute(text("""
            SELECT consumed_at FROM reauth_tickets
            WHERE user_id=:user_id AND token_hash=:token_hash
        """), {
            "user_id": service_account.user_id,
            "token_hash": hashlib.sha256(
                service_account.reauth_token.encode("utf-8")
            ).hexdigest(),
        })).scalar_one()
        assert consumed is None


async def test_revocation_is_effective_for_the_next_operation(db, owner, operator):
    service = RBACService(db)
    grant = await service.grant(
        owner, operator.user_id, "operator", {"repository_id": 1},
        owner.reauth_token, "req-grant-2",
    )
    revoke_owner = await _fresh_reauth(db, owner)
    await service.revoke(owner=revoke_owner, grant_id=grant,
                         reauth_token=revoke_owner.reauth_token,
                         request_id="req-revoke")
    with pytest.raises(AuthorizationDenied):
        await service.require(operator, "task.pause", repository_id=1)


async def _create_scoped_owner(db, owner):
    scope = {"repository_id": 1, "run_id": "run-1", "environment": "staging"}
    await RBACService(db).grant(
        owner, 4, "system_owner", scope,
        owner.reauth_token, "req-create-scoped-owner",
    )
    return Principal(
        4, "scoped-owner", "scoped-owner-session",
        reauth_token=await _issue_ticket(db, 4),
    )


async def test_scoped_owner_can_revoke_within_the_same_scope(db, owner, operator):
    service = RBACService(db)
    scoped_owner = await _create_scoped_owner(db, owner)
    scope = {"repository_id": 1, "run_id": "run-1", "environment": "staging"}
    grant = await service.grant(
        scoped_owner, operator.user_id, "operator", scope,
        scoped_owner.reauth_token, "req-scoped-owner-grant",
    )
    revoke_owner = await _fresh_reauth(db, scoped_owner)
    await service.revoke(
        revoke_owner, grant, revoke_owner.reauth_token, "req-scoped-owner-revoke",
    )
    with pytest.raises(AuthorizationDenied):
        await service.require(
            operator, "task.pause", repository_id=1,
            run_id="run-1", environment="staging",
        )


@pytest.mark.parametrize("target_scope", [
    {"repository_id": 1, "run_id": "run-2", "environment": "staging"},
    {"repository_id": 1, "run_id": "run-1", "environment": "production"},
    {"repository_id": 2, "run_id": "run-1", "environment": "staging"},
], ids=["wrong-run", "wrong-environment", "wrong-repository"])
async def test_scoped_owner_cannot_revoke_outside_its_scope(
    db, owner, operator, target_scope,
):
    service = RBACService(db)
    scoped_owner = await _create_scoped_owner(db, owner)
    target_grant_owner = await _fresh_reauth(db, owner)
    grant = await service.grant(
        target_grant_owner, operator.user_id, "operator", target_scope,
        target_grant_owner.reauth_token, "req-out-of-scope-target",
    )
    with pytest.raises(AuthorizationDenied):
        await service.revoke(
            scoped_owner, grant, scoped_owner.reauth_token, "req-deny-scoped-revoke",
        )
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT revoked_at FROM role_grants WHERE id=:id"
        ), {"id": grant})).scalar_one() is None
        assert (await session.execute(text("""
            SELECT consumed_at FROM reauth_tickets
            WHERE user_id=:user_id AND token_hash=:token_hash
        """), {
            "user_id": scoped_owner.user_id,
            "token_hash": hashlib.sha256(
                scoped_owner.reauth_token.encode("utf-8")
            ).hexdigest(),
        })).scalar_one() is None
    await service.require(
        operator, "task.pause", repository_id=target_scope["repository_id"],
        run_id=target_scope["run_id"], environment=target_scope["environment"],
    )


async def test_scoped_owner_cannot_revoke_global_grant(db, owner, operator):
    service = RBACService(db)
    scoped_owner = await _create_scoped_owner(db, owner)
    global_grant_owner = await _fresh_reauth(db, owner)
    grant = await service.grant(
        global_grant_owner, operator.user_id, "system_owner", {},
        global_grant_owner.reauth_token, "req-global-target",
    )
    with pytest.raises(AuthorizationDenied):
        await service.revoke(
            scoped_owner, grant, scoped_owner.reauth_token, "req-deny-global-revoke",
        )
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT revoked_at FROM role_grants WHERE id=:id"
        ), {"id": grant})).scalar_one() is None
    await service.require(operator, "run.view", repository_id=999)


async def test_high_risk_ticket_is_short_lived_mfa_and_single_use(db, owner):
    service = RBACService(db)
    await service.require(
        owner, "chapter.edit", repository_id=1,
        reauth_token=owner.reauth_token,
    )
    with pytest.raises(AuthorizationDenied, match="reauthentication"):
        await service.require(
            owner, "chapter.edit", repository_id=1,
            reauth_token=owner.reauth_token,
        )

    expired_owner = await _fresh_reauth(db, owner, expired=True)
    with pytest.raises(AuthorizationDenied, match="reauthentication"):
        await service.require(
            expired_owner, "chapter.edit", repository_id=1,
            reauth_token=expired_owner.reauth_token,
        )
    non_mfa_owner = await _fresh_reauth(db, owner, mfa=False)
    with pytest.raises(AuthorizationDenied, match="reauthentication"):
        await service.require(
            non_mfa_owner, "chapter.edit", repository_id=1,
            reauth_token=non_mfa_owner.reauth_token,
        )

    async with db.session() as session:
        rows = (await session.execute(text(
            "SELECT token_hash FROM reauth_tickets"
        ))).scalars().all()
    assert rows
    assert all(len(value) == 64 for value in rows)
    assert owner.reauth_token not in rows


async def test_unknown_action_and_invalid_role_are_denied(db, owner, operator):
    service = RBACService(db)
    with pytest.raises(AuthorizationDenied):
        await service.require(operator, "task.unknown", repository_id=1)
    with pytest.raises(ValueError, match="invalid role"):
        await service.grant(
            owner, operator.user_id, "superuser", {"repository_id": 1},
            owner.reauth_token, "req-invalid-role",
        )
    assert {
        "viewer", "operator", "maintainer", "production_approver",
        "system_admin", "system_owner", "service_account",
    } == ROLES
    assert set(ACTION_ROLES) == {
        "run.view", "task.pause", "task.resume", "task.cancel", "task.retry",
        "role.grant", "role.revoke", "chapter.edit", "quota.adjust",
        "deployment.approve", "deployment.execute", "policy.edit",
        "emergency.stop", "notification.retry",
    }


async def test_grant_audit_and_outbox_contain_only_safe_metadata(
    db, owner, operator,
):
    service = RBACService(db)
    grant = await service.grant(
        owner, operator.user_id, "operator", {"repository_id": 1},
        owner.reauth_token, "req-safe-metadata",
    )
    async with db.session() as session:
        audit = (await session.execute(text("""
          SELECT actor,action,resource_type,resource_id,request_id,
                 CAST(payload_json AS text) payload_text
          FROM audit_events WHERE action='role.grant'
        """))).mappings().one()
        outbox = (await session.execute(text("""
          SELECT topic,aggregate_id,CAST(payload_json AS text) payload_text
          FROM notification_outbox WHERE topic='role.grant'
        """))).mappings().one()
    assert audit["resource_id"] == str(grant)
    assert audit["request_id"] == "req-safe-metadata"
    assert outbox["aggregate_id"] == str(grant)
    combined = audit["payload_text"] + outbox["payload_text"]
    for secret in (owner.reauth_token, owner.session_token):
        assert secret not in combined
    for forbidden_key in ("password", "totp", "session_token", "reauth_token"):
        assert forbidden_key not in combined


async def test_grant_ticket_business_audit_and_outbox_roll_back_together(
    db, owner, operator, monkeypatch,
):
    from agent_control.audit import AuditService

    original = AuditService.emit

    async def fail_grant(self, session, **kwargs):
        if kwargs["topic"] == "role.grant":
            raise RuntimeError("outbox unavailable")
        return await original(self, session, **kwargs)

    monkeypatch.setattr(AuditService, "emit", fail_grant)
    with pytest.raises(RuntimeError, match="outbox unavailable"):
        await RBACService(db).grant(
            owner, operator.user_id, "operator", {"repository_id": 1},
            owner.reauth_token, "req-rollback-grant",
        )
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM role_grants WHERE subject_user_id=2"
        ))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='role.grant'"
        ))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_outbox WHERE topic='role.grant'"
        ))).scalar_one() == 0
        assert (await session.execute(text("""
            SELECT consumed_at FROM reauth_tickets
            WHERE user_id=1 AND token_hash=:token_hash
        """), {"token_hash": hashlib.sha256(
            owner.reauth_token.encode("utf-8")
        ).hexdigest()})).scalar_one() is None


async def test_revoke_ticket_business_audit_and_outbox_roll_back_together(
    db, owner, operator, monkeypatch,
):
    from agent_control.audit import AuditService

    service = RBACService(db)
    grant = await service.grant(
        owner, operator.user_id, "operator", {"repository_id": 1},
        owner.reauth_token, "req-before-revoke-rollback",
    )
    revoke_owner = await _fresh_reauth(db, owner)
    original = AuditService.emit

    async def fail_revoke(self, session, **kwargs):
        if kwargs["topic"] == "role.revoke":
            raise RuntimeError("revoke outbox unavailable")
        return await original(self, session, **kwargs)

    monkeypatch.setattr(AuditService, "emit", fail_revoke)
    with pytest.raises(RuntimeError, match="revoke outbox unavailable"):
        await service.revoke(
            revoke_owner, grant, revoke_owner.reauth_token, "req-rollback-revoke",
        )
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT revoked_at FROM role_grants WHERE id=:id"
        ), {"id": grant})).scalar_one() is None
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='role.revoke'"
        ))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_outbox WHERE topic='role.revoke'"
        ))).scalar_one() == 0
        assert (await session.execute(text("""
            SELECT consumed_at FROM reauth_tickets
            WHERE user_id=1 AND token_hash=:token_hash
        """), {"token_hash": hashlib.sha256(
            revoke_owner.reauth_token.encode("utf-8")
        ).hexdigest()})).scalar_one() is None


async def test_require_principal_strictly_delegates_and_ignores_legacy_headers(
    monkeypatch,
):
    calls = []

    async def fake_require_admin(x_role, x_admin_token):
        calls.append((x_role, x_admin_token))
        return {"userId": 42, "username": "owner"}

    monkeypatch.setattr("agent_control.auth._require_admin", fake_require_admin)
    principal = await require_principal("valid-session")
    assert calls == [(None, "valid-session")]
    assert principal == Principal(42, "owner", "valid-session")


@pytest.mark.parametrize("flag", ["pendingTwoFactor", "mustChangePassword"])
async def test_require_principal_rejects_incomplete_sessions(monkeypatch, flag):
    async def fake_require_admin(x_role, x_admin_token):
        return {"userId": 42, "username": "owner", flag: True}

    monkeypatch.setattr("agent_control.auth._require_admin", fake_require_admin)
    with pytest.raises(AuthorizationDenied):
        await require_principal("incomplete-session")


@pytest.mark.parametrize("session", [None, {"userId": 3, "username": "service",
                                            "serviceAccount": True}])
async def test_require_principal_rejects_legacy_or_service_account_sessions(
    monkeypatch, session,
):
    async def fake_require_admin(x_role, x_admin_token):
        return session

    monkeypatch.setattr("agent_control.auth._require_admin", fake_require_admin)
    with pytest.raises(AuthorizationDenied):
        await require_principal("untrusted-session")


class _ReauthRepository:
    def __init__(self, user):
        self.user = user
        self.sessions = []
        self.saved_users = []

    async def get_user(self, user_id):
        return self.user if self.user and self.user["id"] == user_id else None

    async def save_user(self, user):
        self.user = user
        self.saved_users.append(dict(user))

    async def save_session(self, session):
        self.sessions.append(session)


def _reauth_user():
    from core.totp import generate_secret
    from repositories.admin_repository import _hash_admin_pwd

    secret = generate_secret()
    return {
        "id": 7,
        "username": "owner",
        "passwordHash": _hash_admin_pwd("CorrectHorse123!"),
        "status": "normal",
        "twoFactorEnabled": True,
        "totpSecret": secret,
        "totpLastCounter": None,
    }, secret


async def test_reauthenticate_consumes_totp_window_without_new_login_session():
    from core.totp import totp_at
    from services.admin_service import AdminService

    user, secret = _reauth_user()
    repo = _ReauthRepository(user)
    service = AdminService(repo)
    code = totp_at(secret)
    assert await service.reauthenticate(7, "CorrectHorse123!", code) is True
    assert repo.user["totpLastCounter"] is not None
    assert repo.sessions == []
    assert await service.reauthenticate(7, "CorrectHorse123!", code) is False
    assert repo.sessions == []


async def test_reauthenticate_rejects_bad_credentials_and_disabled_users():
    from core.totp import totp_at
    from services.admin_service import AdminService

    user, secret = _reauth_user()
    repo = _ReauthRepository(user)
    service = AdminService(repo)
    code = totp_at(secret)
    assert await service.reauthenticate(7, "WrongHorse123!", code) is False
    assert repo.user["totpLastCounter"] is None
    user["status"] = "disabled"
    assert await service.reauthenticate(7, "CorrectHorse123!", code) is False
    assert repo.sessions == []
