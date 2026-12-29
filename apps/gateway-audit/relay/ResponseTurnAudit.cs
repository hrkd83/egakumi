using System.Buffers;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.Extensions.Logging;

// Each response.create gets its own audit partition, separate from the WebSocket handshake.
internal sealed class ResponseTurnAudit : IProtectedTurn
{
    private readonly BodyObservation requestBody;
    private readonly BodyObservation responseBody;
    private readonly ILogger logger;
    private readonly string auditId;
    private readonly bool warmup;
    private string? apimRequestId;
    private int? statusCode;
    private string? outcome;
    private int finished;

    public string Subject { get; }

    public ResponseTurnAudit(IAuditQueue queue, SemaphoreSlim slots, string subject, string? traceId,
        string auditId, bool warmup, ILogger logger)
    {
        if (!Guid.TryParseExact(auditId, "N", out var id) || id == Guid.Empty)
            throw new ArgumentException("Invalid turn audit identifier.", nameof(auditId));
        this.auditId = id.ToString("N");
        this.warmup = warmup;
        this.logger = logger;
        Subject = subject;
        var trace = Correlation(traceId);
        requestBody = new BodyObservation(queue, slots, this.auditId, "request", trace,
            "application/json", "", null, null, new RequestHints("responses-create", null));
        responseBody = new BodyObservation(queue, slots, this.auditId, "response", trace,
            () => ("text/event-stream", ""), () => (statusCode, apimRequestId), null);
    }

    private static string? Correlation(string? value) =>
        Guid.TryParse(value, out var id) && id != Guid.Empty ? id.ToString("D") : null;

    public void Request(JsonObject request)
    {
        requestBody.Accept(JsonSerializer.SerializeToUtf8Bytes(request));
        requestBody.ReadEnded();
    }

    public void Authorized(string apimId)
    {
        apimRequestId = Correlation(apimId);
        statusCode = 200;
    }

    public void Reject(int status)
    {
        statusCode = status is >= 400 and <= 599 ? status : 502;
        LogUsage("rejected", null);
        Finish();
    }

    public ValueTask ObserveAsync(JsonObject message, CancellationToken token)
    {
        // Reconstruct one complete SSE data event for the existing streaming sanitizer.
        var buffer = new ArrayBufferWriter<byte>();
        buffer.Write("data: "u8);
        using (var writer = new Utf8JsonWriter(buffer))
            message.WriteTo(writer);
        buffer.Write("\n\n"u8);
        responseBody.Accept(buffer.WrittenSpan);

        // An interrupt acknowledgement can follow the terminal event. Capture it without
        // replacing usage or counting a second turn. Never log arbitrary event fields.
        if (outcome == null && message["type"] is JsonValue type && type.TryGetValue<string>(out var name))
        {
            var terminal = name switch
            {
                "response.completed" => "completed",
                "response.incomplete" => "incomplete",
                "response.failed" => "failed",
                "response.cancelled" => "cancelled",
                "error" => "error",
                _ => null
            };
            if (terminal != null)
                LogUsage(terminal, (message["response"] as JsonObject)?["usage"] as JsonObject);
        }
        return ValueTask.CompletedTask;
    }

    private static long? Count(JsonNode? node)
    {
        if (node is not JsonValue value) return null;
        if (value.TryGetValue<long>(out var n) && n >= 0) return n;
        return value.TryGetValue<int>(out var i) && i >= 0 ? i : null;
    }

    private void LogUsage(string result, JsonObject? usage)
    {
        if (Interlocked.CompareExchange(ref outcome, result, null) != null) return;
        var details = usage?["input_tokens_details"] as JsonObject;
        logger.LogInformation(
            "responses_ws_usage {AuditId} {Outcome} {Warmup} {StatusCode} {InputTokens} {OutputTokens} {TotalTokens} {CachedTokens}",
            auditId, result, warmup, statusCode, Count(usage?["input_tokens"]), Count(usage?["output_tokens"]),
            Count(usage?["total_tokens"]), Count(details?["cached_tokens"]));
    }

    private void Finish()
    {
        if (Interlocked.Exchange(ref finished, 1) != 0) return;
        var aborted = outcome == null;
        requestBody.FinishRequest(aborted);
        responseBody.FinishResponse(outcome == "rejected" ? 0 : null, forwarded: !aborted, cancelled: aborted, head: false);
        if (aborted) LogUsage("aborted", null);
    }

    public ValueTask DisposeAsync()
    {
        Finish();
        return ValueTask.CompletedTask;
    }
}
