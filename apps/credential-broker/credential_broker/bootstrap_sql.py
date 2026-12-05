"""Prepare both application database principals from a one-shot ACA Job."""

from contextlib import closing, suppress
import json
import logging
import os
import re
import struct
import time
import uuid


SQL_DRIVER = "ODBC Driver 18 for SQL Server"
SQL_DNS_SUFFIX = "database.windows.net"
SQL_SCOPE = f"https://{SQL_DNS_SUFFIX}/.default"
SQL_COPT_SS_ACCESS_TOKEN = 1256
DATABASES = {
    "credentials": ("credential", "SQL_BOOTSTRAP_CREDENTIAL_SCHEMA_CLIENT_ID"),
    "portal": ("portal", "SQL_BOOTSTRAP_PORTAL_SCHEMA_CLIENT_ID"),
}

# Bind the inputs as data. QUOTENAME is used for the fixed, derived user
# identifier; the only concatenated literal is a hex SID from a GUID.
BOOTSTRAP_SQL = """
SET NOCOUNT ON;
SET XACT_ABORT ON;
SET LOCK_TIMEOUT 15000;
SET TRANSACTION ISOLATION LEVEL SERIALIZABLE;
DECLARE @database sysname = ?;
DECLARE @migration sysname = ?;
DECLARE @client_id nvarchar(36) = ?;
DECLARE @sid binary(16) = CONVERT(binary(16), TRY_CONVERT(uniqueidentifier, @client_id));
IF DB_NAME() <> @database OR USER_NAME() <> N'dbo' OR @sid IS NULL
    THROW 51000, 'Unexpected SQL bootstrap database or principal.', 1;
IF EXISTS (
    SELECT 1 FROM sys.database_principals WHERE (name = @migration OR sid = @sid)
    AND (name <> @migration OR sid IS NULL OR sid <> @sid OR type <> 'E')
)
    THROW 51000, 'The configured schema identity differs from an existing SQL principal.', 1;
DECLARE @statement nvarchar(400);
IF USER_ID(@migration) IS NULL
BEGIN
    SET @statement = N'CREATE USER ' + QUOTENAME(@migration) + N' WITH SID='
        + CONVERT(varchar(34), @sid, 1) + N', TYPE=E;';
    EXEC sys.sp_executesql @statement;
END;
IF NOT EXISTS (
    SELECT 1 FROM sys.database_role_members
    WHERE role_principal_id = DATABASE_PRINCIPAL_ID(N'db_owner')
        AND member_principal_id = USER_ID(@migration)
)
BEGIN
    SET @statement = N'ALTER ROLE [db_owner] ADD MEMBER ' + QUOTENAME(@migration) + N';';
    EXEC sys.sp_executesql @statement;
END;
SELECT CASE WHEN EXISTS (
    SELECT 1 FROM sys.database_principals AS principal
    JOIN sys.database_role_members AS membership ON principal.principal_id = membership.member_principal_id
    WHERE principal.name = @migration AND principal.sid = @sid AND principal.type = 'E'
        AND membership.role_principal_id = DATABASE_PRINCIPAL_ID(N'db_owner')
) THEN 1 ELSE 0 END AS verified;
"""


def _targets(environment):
    stem = environment.get("SQL_BOOTSTRAP_RESOURCE_STEM", "")
    server = environment.get("SQL_BOOTSTRAP_SERVER", "")
    # Same product and environment naming grammar as the deployment. A stem
    # can include hyphens in either component, so check each possible boundary.
    component = r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*"
    if (len(stem) > 17
            or not any(len(stem[:i]) <= 4 and len(stem[i+1:]) <= 12
                       and re.fullmatch(component, stem[:i]) and re.fullmatch(component, stem[i+1:])
                       for i, char in enumerate(stem) if char == "-")
            or server != f"sql-{stem}.{SQL_DNS_SUFFIX}"):
        raise ValueError("Invalid SQL bootstrap server or deployment name")

    targets = {}
    for alias, (purpose, key) in DATABASES.items():
        supplied = environment[key]
        client_id = uuid.UUID(supplied)
        if not client_id.int or str(client_id) != supplied.lower():
            raise ValueError("Invalid schema identity")
        targets[alias] = (f"sqldb-{stem}-{alias}", f"id-{stem}-{purpose}-schema", str(client_id))
    if targets["credentials"][2] == targets["portal"][2]:
        raise ValueError("Schema identities must differ")
    return server, targets


def _connect(driver, server, database, token):
    encoded = token.encode("utf-16-le")
    attributes = {SQL_COPT_SS_ACCESS_TOKEN: struct.pack("<I", len(encoded)) + encoded}
    connection_string = (f"Driver={{{SQL_DRIVER}}};Server=tcp:{server},1433;Database={database};"
                         "Encrypt=yes;TrustServerCertificate=no;")
    for attempt in range(6):
        try:
            return driver.connect(connection_string, attrs_before=attributes, autocommit=False, timeout=8)
        except driver.Error as error:
            # ARM may accept the administrator change before SQL recognizes it.
            # Retry only login, before any SQL batch or transaction is sent.
            if error.args[:1] != ("28000",) or attempt == 5:
                raise
            time.sleep(8)


def _apply_database(connection, target):
    failure = "sql_failed"
    try:
        connection.timeout = 30
        with closing(connection.cursor()) as cursor:
            cursor.execute(BOOTSTRAP_SQL, *target)
            row = cursor.fetchone()
            if row is None or row[0] != 1 or cursor.fetchone() is not None or cursor.nextset():
                failure = "verification_failed"
                raise RuntimeError("SQL bootstrap readback did not match")
        failure = "commit_unconfirmed"
        connection.commit()
        return "ready"
    except Exception:
        with suppress(Exception):
            connection.rollback()
        return failure


def _run(environment, result):
    result["error"] = "invalid_configuration"
    server, targets = _targets(environment)
    # Select the system-assigned identity on the Job's managed identity
    # endpoint. No AZURE_CLIENT_ID, developer chain, or interactive login.
    result["error"] = "identity_unavailable"
    if not environment.get("IDENTITY_ENDPOINT") or not environment.get("IDENTITY_HEADER"):
        return 1
    from azure.identity import ManagedIdentityCredential

    with closing(ManagedIdentityCredential(retry_total=0, connection_timeout=5, read_timeout=5)) as credential:
        token = credential.get_token(SQL_SCOPE).token

    result["error"] = "driver_unavailable"
    import pyodbc

    if SQL_DRIVER not in pyodbc.drivers():
        return 1
    pyodbc.pooling = False
    del result["error"]
    for alias, target in targets.items():
        result["databases"][alias] = "connection_failed"
        with closing(_connect(pyodbc, server, target[0], token)) as connection:
            result["databases"][alias] = _apply_database(connection, target)
        if result["databases"][alias] != "ready":
            return 1
    result["status"] = "ready"
    return 0


def main():
    result = {"status": "failed", "databases": dict.fromkeys(DATABASES, "pending")}
    try:
        exit_code = _run(os.environ, result)
    except Exception:
        # Azure SDK and ODBC failures can contain IDs, host names and token
        # data. Preserve only the fixed execution stage on this log surface.
        exit_code = 1
    print(json.dumps(result), flush=True)
    return exit_code


if __name__ == "__main__":
    # Some SDK transport failures log their exception before raising it.
    logging.disable(logging.CRITICAL)
    raise SystemExit(main())
