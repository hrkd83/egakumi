using System.Text;
using System.Text.Json.Nodes;
using Microsoft.Extensions.Logging;

internal static class ResponseTurnAuditTests
{
    private const string Subject = "synthetic-caller";
    private static JsonObject Parse(string text) => JsonNode.Parse(text)!.AsObject();

    public static async Task RunAsync()
    {
        using var slots = new SemaphoreSlim(1, 1);
        var queue = new TestQueue(null);
        var log = new UsageLog();
        var trace = Guid.NewGuid().ToString("D");
        var apim = Guid.NewGuid().ToString("D");
        var audit = Guid.NewGuid().ToString("N");
        var turn = new ResponseTurnAudit(queue, slots, Subject, trace, audit, false, log);
        var request = Parse("""{"input":"synthetic-text","metadata":{"access_token":"<SYNTHETIC_ACCESS_TOKEN>"}}""");
        turn.Request(request);
        Require(turn.Subject == Subject && request["metadata"]!["access_token"]!.ToString() == "<SYNTHETIC_ACCESS_TOKEN>",
            "audit changed the request or identity");
        request["input"] = "masked";
        turn.Authorized(apim);
        await turn.ObserveAsync(Parse("""
            {"type":"response.created","response":{"id":"synthetic-response","usage":{"total_tokens":500}}}
            """), default);
        await turn.ObserveAsync(Parse("""
            {"type":"response.output_text.delta","delta":"synthetic-text","client_secret":"<SYNTHETIC_SECRET>"}
            """), default);
        await turn.ObserveAsync(Parse("""
            {"type":"response.completed","response":{"id":"synthetic-response","usage":{
               "input_tokens":17,"output_tokens":4,"total_tokens":21,"input_tokens_details":{"cached_tokens":8}}}}
            """), default);
        Require(log.Entries.Count == 1, "terminal usage was delayed until disposal");
        await turn.DisposeAsync();
        await turn.DisposeAsync();
        Require(slots.CurrentCount == 1 && queue.Losses.Count == 0, "capture capacity was not released");
        Require(queue.Records.All(record => record.AuditId == audit), "turn correlation lost");
        var terminals = queue.Records.Where(row => row.Kind == "terminal").ToList();
        Require(terminals.Count == 2 && terminals.All(row => row.Complete == true && row.AppGatewayTraceId == trace)
            && terminals[0] is { Direction: "request", MediaType: "json", OperationId: "responses-create" }
            && terminals[1] is { Direction: "response", MediaType: "sse", StatusCode: 200 }
            && terminals[1].ApimRequestId == apim, "terminal metadata changed");
        var original = Parse(Body(queue, "request"));
        Require(original["input"]!.ToString() == "synthetic-text" &&
            original["metadata"]!["access_token"]!.ToString() == "[REDACTED]", "wrong request audit copy");
        var events = Body(queue, "response").Split("\n\n", StringSplitOptions.RemoveEmptyEntries);
        Require(events.Length == 3 && events.All(e => e.StartsWith("data: ", StringComparison.Ordinal))
            && Parse(events[1][6..])["client_secret"]!.ToString() == "[REDACTED]", "invalid SSE audit copy");
        var usage = log.Entries.Single();
        Require(usage["Outcome"] is "completed" && usage["Warmup"] is false && usage["AuditId"] as string == audit
            && usage["InputTokens"] is 17L && usage["OutputTokens"] is 4L && usage["TotalTokens"] is 21L
            && usage["CachedTokens"] is 8L, "usage was not recorded as terminal numeric values");

        foreach (var outcome in new[] { "rejected", "aborted", "error", "failed", "cancelled", "incomplete" })
        {
            var records = new TestQueue(null);
            var logger = new UsageLog();
            var other = new ResponseTurnAudit(records, slots, Subject, null, Guid.NewGuid().ToString("N"), true, logger);
            other.Request(Parse("""{"generate":false,"input":[]}"""));
            if (outcome == "rejected")
                other.Reject(429);
            else
            {
                other.Authorized(apim);
                var kind = outcome switch { "error" => "error", "aborted" => "response.created", _ => "response." + outcome };
                var message = Parse("""
                    {"response":{"usage":{"input_tokens":"synthetic-private","output_tokens":-1,"total_tokens":0}}}
                    """);
                message["type"] = kind;
                await other.ObserveAsync(message, default);
                if (outcome == "incomplete")
                    await other.ObserveAsync(Parse("""{"type":"response.interrupt.accepted","response_id":"synthetic-response"}"""), default);
            }
            await other.DisposeAsync();
            await other.DisposeAsync();
            var end = records.Records.Single(row => row.Kind == "terminal" && row.Direction == "response");
            var final = logger.Entries.Single();
            Require(end.StatusCode == (outcome == "rejected" ? 429 : 200) && end.Complete == (outcome != "aborted")
                && slots.CurrentCount == 1, "wrong terminal status");
            Require(final["Outcome"] as string == outcome && final["Warmup"] is true &&
                final["InputTokens"] == null && final["OutputTokens"] == null && final["CachedTokens"] == null &&
                (outcome is "aborted" or "rejected" ? final["TotalTokens"] == null : final["TotalTokens"] is 0L),
                "missing, invalid or zero usage was misreported");
            if (outcome == "incomplete")
                Require(Body(records, "response").Contains("response.interrupt.accepted"), "trailing acknowledgement lost");
        }

        var saturated = new TestQueue(0);
        var lastLog = new UsageLog();
        await using (var lost = new ResponseTurnAudit(saturated, slots, Subject, null, Guid.NewGuid().ToString("N"), false, lastLog))
        {
            lost.Request(Parse("""{"input":"synthetic-text"}"""));
            lost.Authorized(apim);
            await lost.ObserveAsync(Parse("""{"type":"response.completed"}"""), default);
        }
        Require(saturated.Losses.Count(reason => reason == "capture_queue_full") == 2 && lastLog.Entries.Count == 1,
            "audit loss not reported independently from usage");
        Console.WriteLine("Responses turn audit, redaction, structured usage, interruption and capture loss");
    }

    private static string Body(TestQueue queue, string direction) => Encoding.UTF8.GetString(
        queue.Records.Where(row => row.Direction == direction && row.Kind == "chunk").SelectMany(row => row.Body!).ToArray());

    private static void Require(bool condition, string reason)
    {
        if (!condition) throw new InvalidOperationException(reason);
    }

    private sealed class UsageLog : ILogger
    {
        public List<Dictionary<string, object?>> Entries { get; } = [];
        public IDisposable? BeginScope<TState>(TState state) where TState : notnull => null;
        public bool IsEnabled(LogLevel level) => true;
        public void Log<TState>(LogLevel level, EventId id, TState state, Exception? exception,
            Func<TState, Exception?, string> formatter)
        {
            var fields = ((IEnumerable<KeyValuePair<string, object?>>)state!).ToDictionary(pair => pair.Key, pair => pair.Value);
            Require(level == LogLevel.Information && exception == null && !formatter(state, exception).Contains("synthetic-")
                && !fields.Values.OfType<string>().Any(value => value.Contains("synthetic-")), "private data in usage log");
            Entries.Add(fields);
        }
    }
}
