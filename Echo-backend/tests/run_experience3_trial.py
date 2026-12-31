"""Run the three-paper experience through a real, disposable local backend."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

BACKEND = Path(__file__).resolve().parents[1]
PAPERS = BACKEND.parent / "doc/trials/experience3"
sys.path.insert(0, str(BACKEND))


def serve(port: int) -> None:
    import uvicorn

    from features.agent.application.long_tasks import ReadOnlyPaperComparison

    trace = Path(os.environ["ECHO_TRIAL_TRACE"])
    original = ReadOnlyPaperComparison.evidence

    async def observe(self, *, goal, source):
        marker = re.search(r"^\s*#\s+([ABC])\s", source)
        label = marker.group(1) if marker else "other"
        with (trace / "read-attempts").open("a", encoding="utf-8") as log:
            log.write(label + "\n")
        if label in {"B", "C"}:
            (trace / f"{label}-entered").touch()
            while not (trace / f"release-{label}").exists():
                await asyncio.sleep(0.05)
        return await original(self, goal=goal, source=source)

    ReadOnlyPaperComparison.evidence = observe
    import main

    async def skip_unrelated_housekeeping():
        return None

    main.run_voice_audio_cleanup_once = skip_unrelated_housekeeping
    main.run_sticker_embedding_backfill_once = skip_unrelated_housekeeping
    main.run_bili_scan_loop = skip_unrelated_housekeeping
    uvicorn.run(main.app, host="127.0.0.1", port=port, log_level="warning", access_log=False)


def wait_for(check, description: str, seconds: float = 110):
    expires = time.monotonic() + seconds
    while time.monotonic() < expires:
        value = check()
        if value:
            return value
        time.sleep(0.15)
    raise AssertionError(f"Timed out waiting for {description}")


def run() -> None:
    test_dsn = os.environ["ECHO_A1_TEST_DATABASE_URL"]
    config = conninfo_to_dict(test_dsn)
    assert str(config.get("dbname", "")).startswith(("echo_a1_test", "a1_test_")), "Disposable DB required"
    assert ipaddress.ip_address(config["host"]).is_private, "Local or WSL test host required"
    dbname = f"a1_test_e3_{uuid4().hex[:10]}"
    local_dsn = make_conninfo(test_dsn, dbname=dbname)
    os.environ["DATABASE_URL"] = local_dsn
    process = None

    with psycopg.connect(test_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
        try:
            with tempfile.TemporaryDirectory(prefix="echo-e3-http-") as directory:
                trial = Path(directory)
                with socket.socket() as reservation:
                    reservation.bind(("127.0.0.1", 0))
                    port = reservation.getsockname()[1]
                secret = secrets.token_urlsafe(48)
                env = dict(
                    os.environ,
                    AUTH_TOKEN_SECRET=secret,
                    AUTH_JWT_ISSUER="echo-experience3-local",
                    AUTH_JWT_AUDIENCE="echo-experience3-app",
                    AUTH_JWT_KEY_ID="echo-experience3-trial",
                    AUTH_JWT_PREVIOUS_KEYS_JSON="{}",
                    LONG_TASKS_ENABLED="true",
                    AGENT_ENABLED="true",
                    APP_CHAT_ENABLED="true",
                    CHAT_ASYNC_ENABLED="true",
                    CHAT_BATCH_QUIET_WINDOW_MS="160",
                    CHAT_BATCH_MAX_WINDOW_MS="600",
                    PROACTIVE_CHAT_ENABLED="false",
                    PUSH_ENABLED="false",
                    PRESENCE_ENABLED="false",
                    BILI_SHARE_LOOP_ENABLED="false",
                    DAILY_LETTER_ENABLED="false",
                    STICKER_GENERATION_ENABLED="false",
                    WEB_SEARCH_ENABLED="false",
                    VOICE_CLEANUP_INTERVAL_SECONDS="0",
                    ECHO_TRIAL_TRACE=directory,
                )
                os.environ.update(env)
                from shared.security import TokenService

                trial_auth = TokenService(
                    secret=secret, expires_in=900, issuer=env["AUTH_JWT_ISSUER"],
                    audience=env["AUTH_JWT_AUDIENCE"], key_id=env["AUTH_JWT_KEY_ID"],
                )
                owner = {"Authorization": "Bearer " + trial_auth.issue_token("experience3_trial_owner")}
                other = {"Authorization": "Bearer " + trial_auth.issue_token("experience3_trial_other")}
                with (
                    httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=65, trust_env=False) as client,
                    (trial / "backend.log").open("wb") as backend_log,
                ):
                    def start_backend():
                        nonlocal process
                        process = subprocess.Popen(
                            [sys.executable, "-B", str(Path(__file__).resolve()), "--serve", str(port)],
                            cwd=BACKEND, env=env, stdout=backend_log, stderr=subprocess.STDOUT,
                        )

                        def ready():
                            if process.poll() is not None:
                                log = (trial / "backend.log").read_bytes().decode("utf-8", errors="replace")
                                for value in (secret, local_dsn, config.get("password", "")):
                                    if value:
                                        log = log.replace(value, "[redacted]")
                                raise AssertionError("Trial backend failed to start:\n" + "\n".join(log.splitlines()[-18:]))
                            try:
                                return client.get("/health/ready", timeout=2).is_success
                            except httpx.HTTPError:
                                return False

                        wait_for(ready, "backend readiness", seconds=35)

                    def stop_backend():
                        nonlocal process
                        if process is not None:
                            process.terminate()
                            process.wait(timeout=12)
                            process = None

                    def json_response(method, path, *, headers=owner, payload=None):
                        response = client.request(method, path, headers=headers, json=payload)
                        response.raise_for_status()
                        return response.json()

                    def speak(text: str):
                        return json_response("POST", "/chat/messages", payload={
                            "client_message_id": str(uuid4()), "message_type": "text", "text": text,
                        })["message"]["message_id"]

                    def history():
                        return json_response("GET", "/chat/messages?limit=50")["items"]

                    def list_tasks():
                        response = json_response("GET", "/agent/tasks")
                        return response if isinstance(response, list) else response["items"]

                    def tasks_or_none():
                        items = list_tasks()
                        return items if len(items) == 1 else None

                    try:
                        start_backend()
                        materials = "".join(
                            f"\n[{letter}] 论文 {letter}\n" + (PAPERS / f"materials/{letter}.md").read_text(encoding="utf-8-sig")
                            for letter in "ABC"
                        )
                        speak("比较这三篇论文的研究动机，整理好告诉我。" + materials)
                        task_id = wait_for(tasks_or_none, "one chat-created task")[0]["task_id"]
                        path = f"/agent/tasks/{task_id}"

                        def task():
                            return json_response("GET", path)

                        def status(expected):
                            current = task()
                            return current if current["status"] == expected else None

                        assert client.get(path, headers=other).status_code == 404
                        wait_for(lambda: (trial / "B-entered").exists(), "A checkpoint and B step")
                        assert task()["progress"]["completed"] == 1
                        first_checkpoint = (trial / "read-attempts").read_text(encoding="utf-8").splitlines()
                        assert first_checkpoint.count("A") >= 1
                        dinner_id = speak("晚上吃什么？")
                        wait_for(lambda: any(
                            item["role"] == "assistant" and item["message_id"] > dinner_id for item in history()
                        ), "ordinary assistant reply", seconds=20)
                        assert task()["status"] == "running" and len(list_tasks()) == 1
                        query_id = speak("读到哪了？")
                        wait_for(lambda: any(
                            item["role"] == "assistant" and item["message_id"] > query_id
                            and "已完成 1/3 份材料" in item["content"] for item in history()
                        ), "task progress in chat", seconds=12)
                        print("PASS: chat-created task keeps running during ordinary conversation", flush=True)
                        speak("先暂停")
                        wait_for(lambda: task()["status"] in {"pausing", "paused"}, "pause requested")
                        (trial / "release-B").touch()
                        wait_for(lambda: status("paused"), "paused checkpoint")
                        speak("第二篇先排除")
                        wait_for(lambda: task()["materials"][1]["included"] is False, "B exclusion")
                        assert task()["status"] == "paused"
                        assert [item["included"] for item in task()["materials"]] == [True, False, True]

                        stop_backend()
                        start_backend()
                        assert task()["status"] == "paused"
                        assert task()["materials"][1]["included"] is False
                        print("PASS: paused checkpoint and B exclusion survived backend restart", flush=True)
                        speak("继续")
                        wait_for(lambda: (trial / "C-entered").exists(), "C executing before restart")
                        assert task()["status"] == "running"

                        from features.desktop.public import create_desktop_pairing_code

                        code = create_desktop_pairing_code("experience3_trial_owner").code
                        paired = json_response("POST", "/desktop/nodes/pair", headers={}, payload={
                            "code": code, "name": "experience3-trial", "fingerprint": "experience3-isolated",
                        })
                        image = base64.b64encode((PAPERS / "chart.png").read_bytes()).decode("ascii")
                        picture = json_response("POST", "/desktop/shared-screenshot", headers={
                            "Authorization": f"Bearer {paired['token']}",
                        }, payload={"image_base64": image, "question": "橙线对应哪个系列？"})
                        assert "Proposed" in picture["reply"]
                        assert len(list_tasks()) == 1
                        print("PASS: paired desktop screenshot did not create another task", flush=True)

                        before_crash = (trial / "read-attempts").read_text(encoding="utf-8").splitlines()
                        assert before_crash.count("C") >= 1
                        stop_backend()
                        (trial / "release-C").touch()
                        start_backend()
                        finished = wait_for(lambda: status("completed"), "completion after backend restart")
                        assert finished["task_id"] == task_id
                        assert finished["progress"] == {"completed": 2, "total": 2}
                        result = finished["result"]
                        _, delimiter, raw_evidence = result.partition("\n\n论文依据\n")
                        assert delimiter, result
                        evidence_lines = raw_evidence.splitlines()
                        assert len(evidence_lines) == 2, result
                        for letter, line in zip("AC", evidence_lines, strict=True):
                            prefix = f"- {letter} · 论文 {letter} · "
                            assert line.startswith(prefix), result
                            quote = line.removeprefix(prefix).strip()
                            source = (PAPERS / f"materials/{letter}.md").read_text(encoding="utf-8-sig")
                            assert quote and quote in " ".join(source.split()), result
                        assert all(secret not in result for secret in ("论文 B", "节能", "PRIVATE-X492")), result
                        read_attempts = (trial / "read-attempts").read_text(encoding="utf-8").splitlines()
                        assert read_attempts.count("A") == first_checkpoint.count("A"), read_attempts
                        assert read_attempts.count("C") > before_crash.count("C"), read_attempts
                        def notice():
                            return [item for item in history() if item["client_message_id"].startswith("long-task:")]
                        wait_for(notice, "task completion notification")
                        assert len(notice()) == 1
                        print("PASS: running task recovered, final result uses A/C, one chat reminder", flush=True)

                        quiet_payload = {
                            "goal": "概括这篇论文的研究动机",
                            "materials": [{"title": "A", "text": (PAPERS / "materials/A.md").read_text(encoding="utf-8-sig")}],
                            "notify_on_completion": False,
                        }
                        quiet_headers = dict(owner, **{"Idempotency-Key": str(uuid4())})
                        quiet = json_response("POST", "/agent/tasks", headers=quiet_headers, payload=quiet_payload)
                        replay = json_response("POST", "/agent/tasks", headers=quiet_headers, payload=quiet_payload)
                        assert replay["task_id"] == quiet["task_id"]
                        wait_for(
                            lambda: json_response("GET", f"/agent/tasks/{quiet['task_id']}")["status"] == "completed",
                            "quiet task completion",
                        )
                        assert len(notice()) == 1

                        (trial / "release-B").unlink()
                        (trial / "B-entered").unlink()
                        cancel_target = json_response("POST", "/agent/tasks", payload={
                            "goal": "概括这篇论文的研究动机",
                            "materials": [{"title": "B", "text": (PAPERS / "materials/B.md").read_text(encoding="utf-8-sig")}],
                            "notify_on_completion": True,
                        })
                        cancel_path = f"/agent/tasks/{cancel_target['task_id']}"

                        def cancel_status():
                            return json_response("GET", cancel_path)["status"]

                        wait_for(lambda: (trial / "B-entered").exists(), "separate cancellable step")
                        clarify_id = speak("先等等，材料可能要换。")
                        wait_for(lambda: cancel_status() in {"pausing", "paused"}, "ambiguous instruction pause")
                        (trial / "release-B").touch()
                        wait_for(lambda: cancel_status() == "paused", "cancellation test paused checkpoint")
                        wait_for(lambda: any(
                            item["role"] == "assistant" and item["message_id"] > clarify_id
                            and "换掉哪份材料" in item["content"]
                            for item in history()
                        ), "clarification in chat")
                        speak("取消任务")
                        wait_for(lambda: cancel_status() == "cancelled", "cancellation")
                        stop_backend()
                        start_backend()
                        assert cancel_status() == "cancelled"
                        assert len(notice()) == 1
                        print("PASS: real DB, real local API, chat, pause/exclusion, recovery, screenshot, one notification, quiet completion, clarification, cancellation")
                    finally:
                        stop_backend()
        finally:
            with suppress(psycopg.errors.InvalidCatalogName):
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(dbname)))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        serve(int(sys.argv[2]))
    else:
        run()
