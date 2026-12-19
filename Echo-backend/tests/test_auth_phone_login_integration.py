"""手机号登录对占位用户身份的回归（仅使用隔离 PostgreSQL 测试库）。"""

from __future__ import annotations

import hashlib
import os
import sys
import unittest
import uuid
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import db.postgres_connection as postgres_connection
from db.postgres_schema import init_db
from features.auth.infrastructure.postgres_repositories import PostgresAuthRepository
from features.auth.infrastructure.tokens import AuthSessionTokenIssuer
from shared.security import TokenService

TEST_URL_ENV = "ECHO_A1_TEST_DATABASE_URL"
ALLOWED_DBNAME_PREFIXES = ("echo_a1_test", "a1_test")


def _with_dbname(url: str, dbname: str) -> str:
    params = psycopg.conninfo.conninfo_to_dict(url)
    params["dbname"] = dbname
    return psycopg.conninfo.make_conninfo(**params)


def _dbname_of(url: str) -> str:
    return str(psycopg.conninfo.conninfo_to_dict(url).get("dbname") or "")


class PhoneLoginPlaceholderIntegrationTests(unittest.TestCase):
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
        self.dbname = f"echo_a1_test_login_{uuid.uuid4().hex[:10]}"
        self.url = _with_dbname(self.admin_url, self.dbname)
        self._original_get_database_url = postgres_connection.get_database_url
        postgres_connection.get_database_url = lambda: self.url
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{self.dbname}"')
        init_db(self.url)

    def tearDown(self):
        postgres_connection.get_database_url = self._original_get_database_url
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self.dbname}" WITH (FORCE)')

    def test_phone_verification_binds_existing_placeholder_user(self):
        phone = "+8613800138000"
        user_id = f"phone_{hashlib.sha256(phone.encode()).hexdigest()[:24]}"
        request_id = f"sms_{uuid.uuid4().hex}"
        device_id = "76e8584a-1c97-43eb-a560-555eaabeaca9"
        repository = PostgresAuthRepository()
        repository.upsert_user(user_id)
        repository.create_challenge(
            request_id=request_id,
            phone=phone,
            code_hash="test-code-hash",
            purpose="login",
            device_id=device_id,
            expires_in=300,
            resend_after=60,
        )
        issuer = AuthSessionTokenIssuer(
            access_token_service=TokenService(
                secret="login-integration-test-secret",
                expires_in=900,
                issuer="echo-backend",
                audience="echo-app",
                key_id="test-v1",
            ),
            refresh_token_pepper="login-integration-refresh-pepper",
        )

        session = repository.verify_challenge_and_create_session(
            request_id=request_id,
            phone=phone,
            code_hash="test-code-hash",
            device_id=device_id,
            maximum_attempts=5,
            access_expires_in=900,
            refresh_expires_in=2592000,
            onboarding_completed=False,
            token_issuer=issuer,
        )

        self.assertEqual(session.user_id, user_id)
        self.assertTrue(session.is_new_user)
        with psycopg.connect(self.url) as conn:
            user = conn.execute(
                "SELECT phone, phone_verified_at FROM users WHERE user_id = %s",
                (user_id,),
            ).fetchone()
            self.assertIsNotNone(user)
            self.assertEqual(user[0], phone)
            self.assertIsNotNone(user[1])
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM user_personas WHERE user_id = %s", (user_id,)
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM relationship_states WHERE user_id = %s",
                    (user_id,),
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM auth_refresh_tokens WHERE user_id = %s",
                    (user_id,),
                ).fetchone()[0],
                1,
            )


if __name__ == "__main__":
    unittest.main()
