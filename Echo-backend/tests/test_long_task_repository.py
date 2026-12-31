"""Focused real PostgreSQL acceptance for read-only task lifecycle and fencing."""

import asyncio
from dataclasses import replace
from os import environ
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from db.postgres_schema import init_db
from features.agent.domain.long_tasks import LongTaskConflict, TaskAction, TaskStatus, TaskSubmission
from features.agent.infrastructure.long_task_repository import PostgresLongTaskRepository
from shared.config import settings


@pytest.fixture
def postgres_trial(monkeypatch):
    admin_url = environ.get("ECHO_A1_TEST_DATABASE_URL", "")
    if not admin_url or not conninfo_to_dict(admin_url).get("dbname", "").startswith(("a1_test_", "echo_a1_test")):
        pytest.skip("Fixture needs an isolated A1 test PostgreSQL database")
    name = f"a1_test_longtask_{uuid4().hex[:10]}"
    url = make_conninfo(admin_url, dbname=name)
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            init_db(url)
            monkeypatch.setattr(settings, "database_url", url)
            yield url
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def submission(request_id="trial-1", notify=True):
    return TaskSubmission(
        "owner", "conversation", "比较论文研究动机", (("A", "遗漏"), ("B", "续航"), ("C", "打断")),
        notify, request_id,
    )


def expire_lease(url, task_id):
    with psycopg.connect(url) as conn:
        conn.execute(
            "UPDATE agent_tasks SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE task_id = %s",
            (task_id,),
        )


def test_pause_scope_restart_and_single_delivery(postgres_trial):
    repo = PostgresLongTaskRepository()
    request = submission()
    task = repo.create(request)
    assert repo.create(request).task_id == task.task_id
    with pytest.raises(LongTaskConflict):
        repo.create(replace(request, goal="different"))
    assert repo.get("another_user", task.task_id) is None
    assert repo.control("another_user", task.task_id, TaskAction.CANCEL, None, None) is None

    a = repo.claim(30)
    assert a.source_text == "遗漏"
    assert repo.complete_step(a, quote="遗漏", result=None)
    b = repo.claim(30)
    assert b.source_text == "续航"
    assert repo.control("owner", task.task_id, TaskAction.PAUSE, None, "pause").status is TaskStatus.PAUSING
    assert not repo.complete_step(b, quote="续航", result=None)
    paused = repo.get("owner", task.task_id)
    assert paused.status is TaskStatus.PAUSED
    assert paused.completed == 1
    material_b = task.materials[1].material_id
    scoped = repo.control("owner", task.task_id, TaskAction.EXCLUDE, material_b, "exclude-b")
    assert [item.included for item in scoped.materials] == [True, False, True]
    assert repo.claim(30) is None

    repo = PostgresLongTaskRepository()
    assert repo.get("owner", task.task_id).status is TaskStatus.PAUSED
    assert repo.control("owner", task.task_id, TaskAction.RESUME, None, "resume").status is TaskStatus.QUEUED
    c = repo.claim(30)
    assert c.source_text == "打断"
    expire_lease(postgres_trial, task.task_id)
    restarted = PostgresLongTaskRepository()
    recovered = restarted.claim(30)
    assert recovered.logical_step_id == c.logical_step_id and recovered.generation > c.generation
    assert not repo.complete_step(c, quote="打断", result=None)
    assert restarted.complete_step(recovered, quote="打断", result=None)
    final = restarted.claim(30)
    assert [item.title for item in final.evidence] == ["A", "C"]
    assert restarted.complete_step(final, quote=None, result="A 遗漏，C 打断")
    delivery = restarted.claim(30)
    assert delivery.notification_key == f"long-task:{task.task_id}:completion"
    assert restarted.finish_notification(delivery, delivered=True)
    assert not restarted.finish_notification(delivery, delivered=True)
    assert restarted.claim(30) is None
    assert restarted.get("owner", task.task_id).result == "A 遗漏，C 打断"


def test_cancel_and_late_worker_write_never_complete(postgres_trial):
    repo = PostgresLongTaskRepository()
    task = repo.create(submission())
    claimed = repo.claim(30)
    assert repo.control("owner", task.task_id, TaskAction.CANCEL, None, "cancel").status is TaskStatus.CANCELLED
    assert not repo.complete_step(claimed, quote="遗漏", result=None)
    restarted = PostgresLongTaskRepository()
    assert restarted.claim(30) is None
    assert restarted.get("owner", task.task_id).status is TaskStatus.CANCELLED


def test_no_notification_when_disabled(postgres_trial):
    repo = PostgresLongTaskRepository()
    task = repo.create(submission(notify=False))
    for quote in ("遗漏", "续航", "打断"):
        claim = repo.claim(30)
        assert claim.source_text == quote
        assert repo.complete_step(claim, quote=quote, result=None)
    assert repo.complete_step(repo.claim(30), quote=None, result="比较结果")
    assert repo.claim(30) is None
    assert repo.get("owner", task.task_id).status is TaskStatus.COMPLETED


def test_queue_is_bounded_and_same_request_can_replay(postgres_trial):
    repo = PostgresLongTaskRepository()
    tasks = [repo.create(submission(f"trial-{index}")) for index in range(8)]
    assert repo.create(submission("trial-0")).task_id == tasks[0].task_id
    with pytest.raises(LongTaskConflict):
        repo.create(submission("over-quota"))
    repo.control("owner", tasks[0].task_id, TaskAction.CANCEL, None, None)
    assert repo.create(submission("after-cancel")).status is TaskStatus.QUEUED


def test_notification_reuses_one_chat_message_in_original_conversation(postgres_trial):
    from features.chat.public import resolve_long_task_conversation
    from main import _deliver_long_task_completion

    origin = resolve_long_task_conversation(user_id="owner")

    async def deliver():
        for _ in range(2):
            await _deliver_long_task_completion("owner", origin, "long-task:test:completion")

    asyncio.run(deliver())
    with psycopg.connect(postgres_trial) as db:
        rows = db.execute(
            "SELECT conversation_id, conversation_channel FROM chat_messages "
            "WHERE user_id = 'owner' AND producer = 'system' AND client_message_id = 'long-task:test:completion'"
        ).fetchall()
    assert rows == [(origin, "app_chat")]
