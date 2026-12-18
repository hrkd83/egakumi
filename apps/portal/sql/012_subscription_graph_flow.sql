-- Graph 購読キーテストの本人接続中だけ保持する取引です。
SET XACT_ABORT ON;

IF OBJECT_ID(N'dbo.portalSubscriptionGraphFlow', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.portalSubscriptionGraphFlow (
        bindingHash char(64) NOT NULL CONSTRAINT PK_portalSubscriptionGraphFlow PRIMARY KEY,
        sessionId varchar(36) NOT NULL,
        challengeCiphertext varbinary(max) NOT NULL,
        expiresAt datetime2(3) NOT NULL,
        leaseId uniqueidentifier NULL,
        availableAt datetime2(3) NOT NULL CONSTRAINT DF_portalSubscriptionGraphFlow_available DEFAULT SYSUTCDATETIME(),
        CONSTRAINT FK_portalSubscriptionGraphFlow_session FOREIGN KEY(sessionId)
            REFERENCES dbo.portalSession(id) ON DELETE CASCADE,
        CONSTRAINT CK_portalSubscriptionGraphFlow_cipher CHECK(DATALENGTH(challengeCiphertext) BETWEEN 30 AND 32797)
    );
    CREATE INDEX IX_portalSubscriptionGraphFlow_expiresAt ON dbo.portalSubscriptionGraphFlow(expiresAt);
    CREATE INDEX IX_portalSubscriptionGraphFlow_session ON dbo.portalSubscriptionGraphFlow(sessionId);
END;

IF NOT EXISTS(SELECT 1 FROM dbo.portalSchemaVersions WHERE [version]=12)
    INSERT dbo.portalSchemaVersions([version]) VALUES(12);
