import pytest
from sqlalchemy import text
from agent_control.tasks import TaskService

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_db_fixture_url_guard_accepts_loopback_test_database(host):
    from conftest import _validate_test_database_url

    _validate_test_database_url(
        f"postgresql+asyncpg://user:password@{host}:5432/agent_control_test"
    )


@pytest.mark.parametrize("url", [
    "postgresql+asyncpg://user:password@127.0.0.1:5432/business",
    "postgresql+asyncpg://user:password@192.0.2.1:5432/agent_control_test",
])
def test_db_fixture_url_guard_rejects_non_disposable_targets(url):
    from conftest import _validate_test_database_url

    with pytest.raises(ValueError, match="agent_control_test.*loopback"):
        _validate_test_database_url(url)


async def test_identical_input_reuses_revision_and_changed_input_invalidates_old_one(db, run_id):
    service = TaskService(db)
    first = await service.upsert_revision(
        repository_id=1, issue_number=8, task_type="develop", run_id=run_id,
        input_payload={"title": "统一控制面", "body": "A"}, created_by="owner",
    )
    replay = await service.upsert_revision(
        repository_id=1, issue_number=8, task_type="develop", run_id=run_id,
        input_payload={"body": "A", "title": "统一控制面"}, created_by="owner",
    )
    changed = await service.upsert_revision(
        repository_id=1, issue_number=8, task_type="develop", run_id=run_id,
        input_payload={"title": "统一控制面", "body": "B"}, created_by="owner",
    )
    assert replay.task_id == first.task_id
    assert replay.revision_id == first.revision_id
    assert replay.created is False
    assert changed.task_id == first.task_id
    assert changed.revision == first.revision + 1
    assert changed.created is True
    async with db.session() as session:
        revisions = (await session.execute(text(
            "SELECT id,revision,previous_revision_id FROM task_revisions "
            "WHERE task_id=:task ORDER BY revision"
        ), {"task": first.task_id})).mappings().all()
        assert [(row["id"], row["revision"], row["previous_revision_id"]) for row in revisions] == [
            (first.revision_id, 1, None),
            (changed.revision_id, 2, first.revision_id),
        ]
        task = (await session.execute(text(
            "SELECT current_revision_id,status FROM tasks WHERE id=:task"
        ), {"task": first.task_id})).mappings().one()
        assert task["current_revision_id"] == changed.revision_id
        assert task["status"] == "pending"
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 1
        assert (await session.execute(text("SELECT count(*) FROM task_revisions"))).scalar_one() == 2


async def test_retry_does_not_create_a_second_logical_task(db, run_id):
    service = TaskService(db)
    one = await service.upsert_revision(
        repository_id=1, issue_number=9, task_type="review", run_id=run_id,
        input_payload={"attempt": 1}, created_by="owner",
    )
    two = await service.upsert_revision(
        repository_id=1, issue_number=9, task_type="review", run_id=run_id,
        input_payload={"attempt": 1}, created_by="owner",
    )
    assert one.task_id == two.task_id
