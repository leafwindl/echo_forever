# ruff: noqa: ARG002
"""A7 详情接口与微信事件幂等的真实 PostgreSQL 回归（仅使用隔离测试库）。"""

from __future__ import annotations

import os
import sys
import unittest
import uuid
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import db.postgres_connection as postgres_connection
from db.postgres_schema import init_db
from features.agent.domain.entities import ContentPart
from features.chat.domain.entities import InboundEventConflictError
from features.chat.infrastructure.postgres_repositories import add_inbound_message
from shared.config import settings

TEST_URL_ENV = "ECHO_A1_TEST_DATABASE_URL"
ALLOWED_DBNAME_PREFIXES = ("echo_a1_test", "a1_test")


def _with_dbname(url: str, dbname: str) -> str:
    params = psycopg.conninfo.conninfo_to_dict(url)
    params["dbname"] = dbname
    return psycopg.conninfo.make_conninfo(**params)


def _dbname_of(url: str) -> str:
    return str(psycopg.conninfo.conninfo_to_dict(url).get("dbname") or "")


class ChatDetailIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin_url = os.environ.get(TEST_URL_ENV, "").strip()
        if not cls.admin_url:
            raise unittest.SkipTest(f"{TEST_URL_ENV} not set; integration test skipped")
        if not _dbname_of(cls.admin_url).startswith(ALLOWED_DBNAME_PREFIXES):
            raise unittest.SkipTest(
                f"{TEST_URL_ENV} dbname must start with {ALLOWED_DBNAME_PREFIXES}; "
                "refusing to run against a non-isolated database"
            )

    def setUp(self):
        self.dbname = f"echo_a1_test_a7_{uuid.uuid4().hex[:10]}"
        self.url = _with_dbname(self.admin_url, self.dbname)
        self._original_get_database_url = postgres_connection.get_database_url
        self._original_auth_secret = settings.auth_token_secret
        postgres_connection.get_database_url = lambda: self.url
        settings.auth_token_secret = "a7-integration-test-signing-secret"
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{self.dbname}"')
        init_db(self.url)
        self.user_id = f"u_a7_{uuid.uuid4().hex[:8]}"
        self.conversation_id = f"conv_a7_{uuid.uuid4().hex[:8]}"
        self.image_url = "data:image/png;base64,iVBORw0KGgo="

    def tearDown(self):
        postgres_connection.get_database_url = self._original_get_database_url
        settings.auth_token_secret = self._original_auth_secret
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self.dbname}" WITH (FORCE)')

    def _add_event(
        self,
        client_message_id: str,
        image_url: str,
        *,
        conversation_channel: str = "wechat",
        conversation_id: str | None = None,
    ):
        return add_inbound_message(
            user_id=self.user_id,
            conversation_id=conversation_id or self.conversation_id,
            message="看图",
            content_parts=(ContentPart(type="image", url=image_url),),
            conversation_channel=conversation_channel,
            client_message_id=client_message_id,
        )

    def _stable_message_id(self, row_id: int) -> str:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT message_id FROM chat_messages WHERE id = %s", (row_id,)
            )
            return str(cursor.fetchone()[0])

    def test_detail_route_returns_http_200_for_real_repository_image_part(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from features.chat.interface import router as chat_router
        from shared.interface.dependencies import (
            CurrentUser,
            _token_service,
            get_current_user,
        )

        row_id, _conv_id, created = self._add_event("a7-pg-detail-1", self.image_url)
        self.assertTrue(created)
        stable_id = self._stable_message_id(row_id)
        app_row_id, _app_conv_id, app_created = self._add_event(
            "a7-pg-detail-app-1",
            self.image_url,
            conversation_channel="app_chat",
            conversation_id=f"conv_a7_app_{uuid.uuid4().hex[:8]}",
        )
        self.assertTrue(app_created)
        app_stable_id = self._stable_message_id(app_row_id)

        app = FastAPI()
        app.include_router(chat_router.router)
        # 默认客户端由真实签名 Bearer 解析为只获准 app_chat 的会话。
        token = _token_service().issue_token(self.user_id)
        auth_client = TestClient(app)
        auth_headers = {"Authorization": f"Bearer {token}"}
        app_response = auth_client.get(
            f"/chat/messages/{app_stable_id}?channel=app_chat",
            headers=auth_headers,
        )
        self.assertEqual(app_response.status_code, 200, app_response.text)
        app_payload = app_response.json()
        self.assertEqual(app_payload["conversation_channel"], "app_chat")
        app_images = [
            part
            for part in app_payload["content_parts"]
            if part["type"] == "image"
        ]
        self.assertEqual(len(app_images), 1)
        self.assertEqual(app_images[0]["url"], self.image_url)

        # 同一 APP Bearer 不能凭 query 读取微信原文/图片，即使账号归属正确。
        self.assertEqual(
            auth_client.get(
                f"/chat/messages/{stable_id}?channel=wechat",
                headers=auth_headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            auth_client.get(f"/chat/messages/{stable_id}?channel=wechat").status_code,
            401,
        )

        # 服务端显式授予双频道范围后，真实仓储→HTTP 边界可以返回微信图片。
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            user_id=self.user_id, readable_channels=("app_chat", "wechat")
        )
        client = TestClient(app)
        response = client.get(f"/chat/messages/{stable_id}?channel=wechat")

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["message_id"], stable_id)
        self.assertEqual(payload["role"], "user")
        self.assertEqual(payload["content"], "看图")
        self.assertEqual(payload["conversation_channel"], "wechat")
        images = [part for part in payload["content_parts"] if part["type"] == "image"]
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["url"], self.image_url)

        # 默认 APP 会话只能读取 app_chat，不能凭 query 扩大频道范围。
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            user_id=self.user_id
        )
        self.assertEqual(
            client.get(f"/chat/messages/{stable_id}?channel=wechat").status_code,
            403,
        )
        # 其他账号即使拥有微信频道范围也查不到本人的消息。
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            user_id="other-user", readable_channels=("app_chat", "wechat")
        )
        self.assertEqual(
            client.get(f"/chat/messages/{stable_id}?channel=wechat").status_code,
            404,
        )

    def test_reused_event_with_different_attachment_conflicts_in_real_repository(self):
        row_id, conversation_id, created = self._add_event(
            "a7-pg-conflict-1", self.image_url
        )
        self.assertTrue(created)
        self.assertEqual(
            self._add_event("a7-pg-conflict-1", self.image_url),
            (row_id, conversation_id, False),
        )
        with self.assertRaises(InboundEventConflictError):
            self._add_event(
                "a7-pg-conflict-1", "data:image/png;base64,AAAAAAAAAAA="
            )


if __name__ == "__main__":
    unittest.main()
