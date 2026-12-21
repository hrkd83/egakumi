-- 購読キーで開始した文書解析と音声通話の、本人セッションに限定した暗号化操作参照です。
SET XACT_ABORT ON;

IF OBJECT_ID(N'dbo.portalSubscriptionOperation', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.portalSubscriptionOperation (
        bindingHash char(64) NOT NULL CONSTRAINT PK_portalSubscriptionOperation PRIMARY KEY,
        sessionId varchar(36) NOT NULL,
        operationCiphertext varbinary(max) NOT NULL,
        expiresAt datetime2(3) NOT NULL,
        stopLease uniqueidentifier NULL,
        stopLeaseUntil datetime2(3) NULL,
        stopConfirmed bit NOT NULL CONSTRAINT DF_portalSubscriptionOperation_stop DEFAULT 0,
        CONSTRAINT FK_portalSubscriptionOperation_session FOREIGN KEY(sessionId)
            REFERENCES dbo.portalSession(id) ON DELETE CASCADE,
        CONSTRAINT CK_portalSubscriptionOperation_cipher CHECK(DATALENGTH(operationCiphertext) BETWEEN 30 AND 65565)
    );
    CREATE INDEX IX_portalSubscriptionOperation_expiresAt ON dbo.portalSubscriptionOperation(expiresAt);
    CREATE INDEX IX_portalSubscriptionOperation_session ON dbo.portalSubscriptionOperation(sessionId);
END;

IF NOT EXISTS(SELECT 1 FROM dbo.portalSchemaVersions WHERE [version]=13)
    INSERT dbo.portalSchemaVersions([version]) VALUES(13);
