using System.IO.Pipelines;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Threading.Channels;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.DependencyInjection;
using Yarp.ReverseProxy.Forwarder;

internal static class ForwardingTests
{
    public static async Task RunAsync()
    {
        using var services = new ServiceCollection().AddLogging().AddHttpForwarder().BuildServiceProvider();
        var forwarder = services.GetRequiredService<IHttpForwarder>();
        foreach (var full in new[] { false, true })
        foreach (var sse in new[] { false, true })
        {
            // A synchronous wait on audit capacity must also time out.
            await Task.Run(() => ForwardAsync(forwarder, full, sse)).WaitAsync(TimeSpan.FromSeconds(10));
            Console.WriteLine($"{(sse ? "SSE" : "HTTP")} completes with {(full ? "a full audit queue" : "a stopped audit receiver")}");
        }
    }

    private static async Task ForwardAsync(IHttpForwarder forwarder, bool full, bool sse)
    {
        var audit = new StalledQueue(full);
        using var slots = new SemaphoreSlim(2);
        var id = Guid.NewGuid().ToString("N");
        var requestBytes = Encoding.UTF8.GetBytes("""{"input":["合成データ","合成データ"]}""");
        var context = new DefaultHttpContext();
        context.Request.Method = HttpMethods.Post;
        context.Request.Scheme = "https";
        context.Request.Host = new HostString("relay.example.com");
        context.Request.Path = "/models/openai/v1/responses";
        context.Request.QueryString = new QueryString("?q=synthetic-query");
        context.Request.Headers.UserAgent = sse ? "Codex Desktop/1.0 (synthetic-platform)" : "other/1.0";
        context.Request.ContentLength = requestBytes.Length;
        context.Request.ContentType = "application/json";
        var request = new BodyObservation(audit, slots, id, "request", null, context.Request.ContentType,
            "", requestBytes.Length, null, RequestHints.From(context.Request, false));
        var response = new BodyObservation(audit, slots, id, "response", null,
            () => (context.Response.ContentType, ""), () => (context.Response.StatusCode, null), null);

        var upstream = new Pipe();
        var downstream = new Pipe();
        using var input = new MemoryStream(requestBytes);
        await using var output = downstream.Writer.AsStream();
        await using var received = downstream.Reader.AsStream();
        await using var source = upstream.Writer.AsStream();
        context.Request.Body = new ObservedStream(input, onRead: request);
        context.Response.Body = new ObservedStream(output, onWrite: response);
        var handler = new SyntheticUpstream(upstream.Reader.AsStream(), sse);
        using var invoker = new HttpMessageInvoker(handler);
        var transformer = ApimRequestTransformer.Select(context)
            ?? throw new InvalidOperationException("Responses POST was rejected");
        var forward = forwarder.SendAsync(context, "https://apim.example.com", invoker,
            new ForwarderRequestConfig(), transformer);

        if (sse)
        {
            // Withhold the terminal event until the first delta has reached the caller.
            var delta = "event: response.output_text.delta\ndata: {\"delta\":\"sample\"}\n\n"u8.ToArray();
            await source.WriteAsync(delta);
            var first = new byte[delta.Length];
            await received.ReadExactlyAsync(first);
            Require(first.SequenceEqual(delta), "SSE delta changed");
        }
        var end = Encoding.UTF8.GetBytes(sse
            ? "event: response.completed\ndata: {\"type\":\"response.completed\"}\n\n"
            : """{"status":"completed"}""");
        await source.WriteAsync(end);
        await upstream.Writer.CompleteAsync();
        var error = await forward;
        request.FinishRequest(context.RequestAborted.IsCancellationRequested);
        response.FinishResponse(context.Response.ContentLength, error == ForwarderError.None,
            context.RequestAborted.IsCancellationRequested, false);
        await downstream.Writer.CompleteAsync();
        using var tail = new MemoryStream();
        await received.CopyToAsync(tail);
        Require(handler.RequestBody.SequenceEqual(requestBytes), "upstream did not receive the original request");
        Require(error == ForwarderError.None && context.Response.StatusCode == 200, "forwarding failed");
        Require(tail.ToArray().SequenceEqual(end), "missing or changed HTTP body or SSE terminal");
        Require(slots.CurrentCount == 2, "capture slot leaked");
        audit.Verify(full, sse);
    }

    private static void Require(bool value, string reason)
    {
        if (!value) throw new InvalidOperationException(reason);
    }

    private sealed class SyntheticUpstream(Stream body, bool sse) : HttpMessageHandler
    {
        public byte[] RequestBody { get; private set; } = [];

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
        {
            Require(request.RequestUri?.PathAndQuery == "/models/openai/v1/responses?q=synthetic-query",
                "Responses POST route changed");
            RequestBody = await request.Content!.ReadAsByteArrayAsync(token);
            var content = new StreamContent(body);
            content.Headers.ContentType = new MediaTypeHeaderValue(sse ? "text/event-stream" : "application/json");
            return new HttpResponseMessage { Content = content };
        }
    }

    // No consumer or acknowledgement. In the full case, the first request chunk occupies the only slot.
    private sealed class StalledQueue(bool full) : IAuditQueue
    {
        private readonly Channel<AuditRecord> queue = Channel.CreateBounded<AuditRecord>(full ? 1 : 16);
        private readonly List<string> losses = [];
        public bool TryEnqueue(AuditRecord record) => queue.Writer.TryWrite(record);
        public void ReportLoss(string reason, string? auditId, int recordCount = 1) => losses.Add(reason);

        public void Verify(bool saturated, bool codex)
        {
            var pending = new List<AuditRecord>();
            while (queue.Reader.TryRead(out var record)) pending.Add(record);
            foreach (var record in pending)
            {
                var packet = AuditPublisher.CreateMessage(record);
                using var json = JsonDocument.Parse(packet.EventBody.ToMemory());
                var root = json.RootElement;
                var terminal = record is { Direction: "request", Kind: "terminal" };
                Require(root.TryGetProperty("operationId", out var op) == terminal &&
                    (!terminal || op.GetString() == "responses-create"), "unexpected operation hint");
                Require(root.TryGetProperty("codexClient", out var hint) == (terminal && codex) &&
                    (!(terminal && codex) || hint.GetBoolean()), "unexpected Codex hint");
                var text = root.GetRawText();
                Require(!text.Contains("synthetic-query") && !text.Contains("synthetic-platform") &&
                    !text.Contains("Codex Desktop") && !text.Contains("other/1.0"), "request details in audit event");
            }
            if (saturated)
            {
                Require(pending is [{ Kind: "chunk", Direction: "request" }], "queue did not saturate on upload");
                Require(losses.Count(x => x == "capture_terminal_dropped") == 2 &&
                    losses.Contains("capture_queue_full"), "audit loss went unnoticed");
            }
            else
            {
                Require(losses.Count == 0, "unexpected loss before saturation");
                foreach (var direction in new[] { "request", "response" })
                    Require(pending.Single(x => x.Direction == direction && x.Kind == "terminal").Complete == true,
                        "incomplete pending audit copy");
            }
        }
    }
}
