using System.IO.Compression;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading.Channels;
using Azure.Identity;
using Azure.Messaging.EventHubs;
using Azure.Messaging.EventHubs.Producer;

internal sealed record AuditRecord(string Kind, string AuditId, string Direction, long Sequence,
    DateTimeOffset ObservedAt, [property: JsonIgnore] byte[]? Body = null, long? ObservedBytes = null, long? CapturedBytes = null,
    bool? Complete = null, string? Reason = null, int? StatusCode = null, string? MediaType = null,
    string? AppGatewayTraceId = null, string? ApimRequestId = null, string? BinarySha256 = null,
    string? OperationId = null, bool? CodexClient = null, string? ConnectionId = null, long? TurnSequence = null,
    string? TurnStatus = null, string? CaptureStatus = null)
{
    public int SchemaVersion => 1;

    [JsonPropertyName("bodyGzipBase64")]
    public byte[]? BodyGzipBase64 => Body;

}

internal interface IAuditQueue
{
    bool TryEnqueue(AuditRecord record);
    void ReportLoss(string reason, string? auditId, int recordCount = 1);
}

internal sealed class AuditPublisher : BackgroundService, IAuditQueue
{
    private const string ResponseTraceProperty = "egakumiResponseTrace";
    private const string AuditIdProperty = "egakumiAuditId";
    private static readonly JsonSerializerOptions Serialization = new(JsonSerializerDefaults.Web)
    {
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
    };

    private readonly Channel<AuditRecord> queue = Channel.CreateBounded<AuditRecord>(new BoundedChannelOptions(1024)
    {
        SingleReader = true,
        FullMode = BoundedChannelFullMode.Wait,
    });
    private readonly EventHubBufferedProducerClient producer;
    private readonly ILogger logger;

    public AuditPublisher(RelaySettings settings, ILoggerFactory loggerFactory)
    {
        logger = loggerFactory.CreateLogger("GatewayAudit");
        producer = new(settings.EventHubNamespace, settings.EventHubName,
            new ManagedIdentityCredential(ManagedIdentityId.FromUserAssignedClientId(settings.ManagedIdentityClientId)),
            new EventHubBufferedProducerClientOptions
            {
                ConnectionOptions = new() { TransportType = EventHubsTransportType.AmqpWebSockets },
                MaximumWaitTime = TimeSpan.FromMilliseconds(500),
                MaximumEventBufferLengthPerPartition = 128,
                RetryOptions = new() { MaximumRetries = 2, TryTimeout = TimeSpan.FromSeconds(10) },
            });
        producer.SendEventBatchSucceededAsync += args =>
        {
            foreach (var accepted in args.EventBatch)
            {
                if (accepted.Properties.TryGetValue(ResponseTraceProperty, out var traceId) &&
                    accepted.Properties.TryGetValue(AuditIdProperty, out var auditId))
                    logger.LogInformation("audit_response_accepted {AppGatewayTraceId} {AuditId}", traceId, auditId);
            }
            return Task.CompletedTask;
        };
        producer.SendEventBatchFailedAsync += args =>
        {
            ReportLoss("event_hubs_batch_failed", null, args.EventBatch.Count);
            return Task.CompletedTask;
        };
    }

    public bool TryEnqueue(AuditRecord record) => queue.Writer.TryWrite(record);

    public void ReportLoss(string reason, string? auditId, int recordCount = 1) =>
        logger.LogWarning("audit_loss {Reason} {AuditId} {RecordCount}", reason, auditId, recordCount);

    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        try
        {
            await foreach (var record in queue.Reader.ReadAllAsync(stoppingToken))
            {
                try
                {
                    var message = CreateMessage(record);
                    using var deadline = CancellationTokenSource.CreateLinkedTokenSource(stoppingToken);
                    deadline.CancelAfter(TimeSpan.FromSeconds(10));
                    await producer.EnqueueEventAsync(message, new EnqueueEventOptions { PartitionKey = record.AuditId },
                        deadline.Token);
                }
                catch (Exception) when (!stoppingToken.IsCancellationRequested)
                {
                    ReportLoss("event_hubs_enqueue_failed", record.AuditId);
                }
                catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested)
                {
                    ReportLoss("relay_shutdown", record.AuditId);
                    break;
                }
            }
        }
        catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested)
        {
        }
        finally
        {
            if (queue.Reader.Count is int remaining && remaining > 0)
                ReportLoss("relay_shutdown", null, remaining);
        }
    }

    public override async Task StopAsync(CancellationToken cancellationToken)
    {
        queue.Writer.TryComplete();
        try
        {
            if (ExecuteTask is not null)
                await ExecuteTask.WaitAsync(cancellationToken);
            await producer.CloseAsync(true, cancellationToken);
        }
        catch (Exception)
        {
            ReportLoss("event_hubs_shutdown_unconfirmed", null);
        }
        finally
        {
            await base.StopAsync(cancellationToken);
        }
    }

    internal static EventData CreateMessage(AuditRecord record)
    {
        if (record.Body is byte[] body)
        {
            using var bytes = new MemoryStream();
            using (var compressor = new GZipStream(bytes, CompressionLevel.Fastest, true))
                compressor.Write(body);
            record = record with { Body = bytes.ToArray() };
        }

        var message = new EventData(new BinaryData(JsonSerializer.SerializeToUtf8Bytes(record, Serialization)))
        {
            ContentType = "application/json",
            MessageId = $"{record.AuditId}/{record.Direction}/{record.Sequence}",
        };
        // The success callback receives only EventData. Keep acknowledgement metadata with the terminal.
        if (record is { Kind: "terminal", Direction: "response", AppGatewayTraceId: not null })
        {
            message.Properties[ResponseTraceProperty] = record.AppGatewayTraceId;
            message.Properties[AuditIdProperty] = record.AuditId;
        }
        return message;
    }
}
