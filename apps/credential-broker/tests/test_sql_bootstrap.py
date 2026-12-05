"""Bootstrap requires exact app database identities and verified SQL writes."""

import io
import json
import os
import struct
import sys
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

from credential_broker import bootstrap_sql


SERVER = f"sql-dev-gateway.{bootstrap_sql.SQL_DNS_SUFFIX}"
CREDENTIALS_ID = str(UUID(int=1, version=4))
PORTAL_ID = str(UUID(int=2, version=4))
ENVIRONMENT = {
    "SQL_BOOTSTRAP_SERVER": SERVER,
    "SQL_BOOTSTRAP_RESOURCE_STEM": "dev-gateway",
    "SQL_BOOTSTRAP_CREDENTIAL_SCHEMA_CLIENT_ID": CREDENTIALS_ID,
    "SQL_BOOTSTRAP_PORTAL_SCHEMA_CLIENT_ID": PORTAL_ID,
    "IDENTITY_ENDPOINT": "http://localhost/identity",
    "IDENTITY_HEADER": "synthetic-identity-header",
}


class SqlDriverError(Exception):
    pass


def _sql_session(verified=True):
    session = Mock()
    cursor = session.cursor.return_value
    cursor.fetchone.side_effect = [(int(verified),), None]
    cursor.nextset.return_value = None
    return session, cursor


class SqlBootstrapTests(unittest.TestCase):
    def test_exact_names_and_distinct_schema_identities(self):
        self.assertEqual(bootstrap_sql._targets(ENVIRONMENT), (SERVER, {
            "credentials": ("sqldb-dev-gateway-credentials", "id-dev-gateway-credential-schema", CREDENTIALS_ID),
            "portal": ("sqldb-dev-gateway-portal", "id-dev-gateway-portal-schema", PORTAL_ID),
        }))
        invalid = (
            {"SQL_BOOTSTRAP_SERVER": f"other.{bootstrap_sql.SQL_DNS_SUFFIX}"},
            {"SQL_BOOTSTRAP_SERVER": SERVER + ";TrustServerCertificate=yes"},
            {"SQL_BOOTSTRAP_RESOURCE_STEM": "dev-other"},
            {"SQL_BOOTSTRAP_PORTAL_SCHEMA_CLIENT_ID": CREDENTIALS_ID},
            {"SQL_BOOTSTRAP_PORTAL_SCHEMA_CLIENT_ID": "00000000-0000-0000-0000-000000000000"},
        )
        for overrides in invalid:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                bootstrap_sql._targets(ENVIRONMENT | overrides)

    def test_connect_retries_login_only_and_uses_validated_tls(self):
        driver = SimpleNamespace(Error=SqlDriverError, connect=Mock(side_effect=[
            SqlDriverError("28000", "synthetic credential detail"), "connection",
        ]))
        with patch.object(bootstrap_sql.time, "sleep") as sleep:
            self.assertEqual(bootstrap_sql._connect(driver, SERVER, "fixture-db", "fixture-token"), "connection")
        sleep.assert_called_once_with(8)
        call = driver.connect.call_args
        self.assertIn("Encrypt=yes;TrustServerCertificate=no;", call.args[0])
        self.assertIn(f"Server=tcp:{SERVER},1433;Database=fixture-db;", call.args[0])
        self.assertNotIn("fixture-token", call.args[0])
        self.assertFalse(call.kwargs["autocommit"])
        self.assertEqual(call.kwargs["timeout"], 8)
        encoded = "fixture-token".encode("utf-16-le")
        self.assertEqual(call.kwargs["attrs_before"], {1256: struct.pack("<I", len(encoded)) + encoded})

        driver.connect.reset_mock(side_effect=True)
        driver.connect.side_effect = SqlDriverError("42000", "fixture database is unavailable")
        with patch.object(bootstrap_sql.time, "sleep") as sleep, self.assertRaises(SqlDriverError):
            bootstrap_sql._connect(driver, SERVER, "fixture-db", "fixture-token")
        driver.connect.assert_called_once()
        sleep.assert_not_called()

    def test_sql_batch_commits_only_after_readback(self):
        target = ("sqldb-dev-gateway-credentials", "id-dev-gateway-credential-schema", CREDENTIALS_ID)
        session, cursor = _sql_session()
        self.assertEqual(bootstrap_sql._apply_database(session, target), "ready")
        cursor.execute.assert_called_once_with(bootstrap_sql.BOOTSTRAP_SQL, *target)
        for condition in ("DB_NAME() <> @database", "USER_NAME() <> N'dbo'", "QUOTENAME(@migration)",
                          "principal.sid = @sid", "principal.type = 'E'", "DATABASE_PRINCIPAL_ID(N'db_owner')"):
            self.assertIn(condition, cursor.execute.call_args.args[0])
        session.commit.assert_called_once()
        session.rollback.assert_not_called()

        session, _ = _sql_session(verified=False)
        self.assertEqual(bootstrap_sql._apply_database(session, target), "verification_failed")
        session.commit.assert_not_called()
        session.rollback.assert_called_once()

        session, _ = _sql_session()
        session.commit.side_effect = SqlDriverError("Commit acknowledgement lost")
        self.assertEqual(bootstrap_sql._apply_database(session, target), "commit_unconfirmed")
        session.commit.assert_called_once()
        session.rollback.assert_called_once()

    def test_second_database_failure_reports_first_commit_without_secrets(self):
        credentials, _ = _sql_session()
        portal, cursor = _sql_session()
        cursor.execute.side_effect = SqlDriverError("fixture failure containing private material")
        credential = Mock()
        credential.get_token.return_value = SimpleNamespace(token="fixture-token")
        factory = Mock(return_value=credential)
        azure_identity = SimpleNamespace(ManagedIdentityCredential=factory)
        driver = SimpleNamespace(Error=SqlDriverError, drivers=lambda: [bootstrap_sql.SQL_DRIVER],
                                 connect=Mock(side_effect=[credentials, portal]))
        output = io.StringIO()
        with patch.dict(os.environ, ENVIRONMENT, clear=True), patch.dict(sys.modules, {
            "azure": SimpleNamespace(identity=azure_identity), "azure.identity": azure_identity, "pyodbc": driver,
        }), redirect_stdout(output):
            self.assertEqual(bootstrap_sql.main(), 1)
        self.assertEqual(json.loads(output.getvalue()), {
            "status": "failed", "databases": {"credentials": "ready", "portal": "sql_failed"},
        })
        self.assertNotIn("client_id", factory.call_args.kwargs)
        credential.get_token.assert_called_once_with(bootstrap_sql.SQL_SCOPE)
        credential.close.assert_called_once()
        credentials.commit.assert_called_once()
        credentials.close.assert_called_once()
        portal.commit.assert_not_called()
        portal.rollback.assert_called_once()
        portal.close.assert_called_once()

    def test_job_identity_required_before_sql(self):
        environment = ENVIRONMENT | {"IDENTITY_ENDPOINT": ""}
        output = io.StringIO()
        with patch.dict(os.environ, environment, clear=True), redirect_stdout(output):
            self.assertEqual(bootstrap_sql.main(), 1)
        self.assertEqual(json.loads(output.getvalue()), {
            "status": "failed", "error": "identity_unavailable",
            "databases": {"credentials": "pending", "portal": "pending"},
        })
