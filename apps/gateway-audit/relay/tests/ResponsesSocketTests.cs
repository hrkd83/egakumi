using System.Collections.Concurrent;
using System.Net;
using System.Net.WebSockets;
using System.Text;
using System.Text.Json;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Http.Features;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Yarp.ReverseProxy.Forwarder;

internal static class ResponsesSocketTests
{
    private const string Public = RequestHints.ResponsesPath;
    private const string Voice = "/models/openai-realtime/v1/ws";
    private const string Marker = ApimRequestTransformer.UpgradeMarker;
    private const string Warm = """{"type":"response.create","generate":false,"instructions":"Bearer synthetic-warm"}""";
    private const string Cut = """{"type":"response.create","input":"Bearer synthetic-cut"}""";
    private const string Delta = """{"type":"response.output_text.delta","delta":"Bearer synthetic-answer"}""";
    private const string Done = """{"response":{"type":"response","id":"example"},"type":"response.completed"}""";
    private const string Inject = """{"type":"response.inject","input":[{"type":"function_call_output","output":"example"}]}""";
    private const string Error = """{"type":"error","error":{"code":"previous_response_not_found"}}""";
    private const string Post = """{"input":"example","store":false}""";
    private const string Sse = "event: response.completed\ndata: " + Done + "\n\n";
    private static readonly string Next = JsonSerializer.Serialize(new
    {
        type = "response.create", previous_response_id = "example",
        input = new string('x', 70000), password = "dummy",
    });

    public static async Task RunAsync()
    {
        var context = new DefaultHttpContext();
        context.Request.Method = "GET";
        context.Request.Protocol = "HTTP/1.1";
        context.Request.Headers.Upgrade = "websocket";
        context.Request.Path = Public;
        foreach (var raw in new[] { Public + "/", Public.ToUpperInvariant(), "/models/openai/v1/%72esponses" })
        {
            context.Features.Get<IHttpRequestFeature>()!.RawTarget = raw;
            Require(!ApimRequestTransformer.IsResponsesUpgrade(context.Request, new Upgrade()), "ambiguous raw target");
        }

        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(30));
        await CheckCloseFramesAsync();
        await CheckInterruptedCopiesAsync();
        await using var backend = LocalApp();
        backend.UseWebSockets();
        backend.Run(UpstreamAsync);
        await backend.StartAsync(deadline.Token);
        await ExerciseAsync(backend.Urls.Single(), enabled: true, full: false, deadline.Token);
        await ExerciseAsync(backend.Urls.Single(), enabled: false, full: false, deadline.Token);
        await ExerciseAsync(backend.Urls.Single(), enabled: true, full: true, deadline.Token);
        await backend.StopAsync(deadline.Token);
        Console.WriteLine("Responses WebSocket routing, disabled upgrade, HTTP/SSE, parallel turns, redaction, voice exclusion, close diagnostics, graceful shutdown, interruption and audit loss");
    }

    private static WebApplication LocalApp()
    {
        var builder = WebApplication.CreateSlimBuilder();
        builder.Logging.ClearProviders();
        builder.WebHost.ConfigureKestrel(server => server.Listen(IPAddress.Loopback, 0));
        builder.Services.AddHttpForwarder();
        return builder.Build();
    }

    private static async Task ExerciseAsync(string origin, bool enabled, bool full, CancellationToken token)
    {
        var audit = new Queue(full);
        var log = new EndLog();
        var traceId = Guid.NewGuid().ToString("D");
        var cutTrace = Guid.NewGuid().ToString("D");
        using var client = new HttpMessageInvoker(new SocketsHttpHandler { UseProxy = false, UseCookies = false });
        using var slots = new SemaphoreSlim(20);
        await using var relay = LocalApp();
        var endpoint = new RelayEndpoint(new RelaySettings(origin, "", "", "", enabled), client,
            new ForwarderRequestConfig { Version = HttpVersion.Version11, VersionPolicy = HttpVersionPolicy.RequestVersionExact },
            audit, slots, log, relay.Lifetime.ApplicationStopping);
        relay.UseWebSockets();
        var forwarder = relay.Services.GetRequiredService<IHttpForwarder>();
        relay.Run(context => endpoint.ForwardAsync(context, forwarder));
        await relay.StartAsync(token);
        var url = relay.Urls.Single().Replace("http://", "ws://");
        async Task<ClientWebSocket> Connect(string path, string? trace = null)
        {
            var ws = new ClientWebSocket();
            ws.Options.SetRequestHeader("x-appgw-trace-id", trace ?? traceId);
            ws.Options.SetRequestHeader(Marker, "forged");
            foreach (var field in new[] { "Key", "Caller", "Mask", "Expires" })
                ws.Options.SetRequestHeader("X-Core-Pii-" + field, "forged");
            ws.Options.SetRequestHeader("X-Core-L7-Ingress", "synthetic-proof");
            ws.Options.DangerousDeflateOptions = new WebSocketDeflateOptions();
            await ws.ConnectAsync(new Uri(url + path + "?test=1"), token);
            return ws;
        }
        using (var http = new HttpClient(new SocketsHttpHandler { UseProxy = false }))
        {
            using var denied = await http.GetAsync(relay.Urls.Single() + ApimRequestTransformer.ResponsesSocketPath, token);
            Require(denied.StatusCode == HttpStatusCode.NotFound, "internal path published");
        }
        using (var voice = await Connect(Voice))
        {
            Require(await Receive(voice, token) == "voice", "voice route changed");
            await voice.CloseAsync(WebSocketCloseStatus.NormalClosure, "", token);
        }

        Task? draining = null;
        if (enabled)
        {
            // A normal Close between events can still interrupt a generation.
            using (var cut = await Connect(Public, cutTrace))
            {
                await Send(cut, Warm, token);
                Require(await Receive(cut, token) == Done, "warmup before disconnect changed");
                await Send(cut, Cut, token);
                Require(await Receive(cut, token) == Delta, "last delta before close mutated");
                await cut.CloseAsync(WebSocketCloseStatus.NormalClosure, "synthetic-cut-reason", token);
            }
            // Keep all five sockets open before any turn starts.
            var sockets = await Task.WhenAll(Enumerable.Range(0, 5).Select(_ => Connect(Public)));
            await Task.WhenAll(sockets.Select(async ws =>
            {
                await Send(ws, Warm, token);
                Require(await Receive(ws, token) == Done, "warmup reply");
                await Send(ws, Next, token);
                Require(await Receive(ws, token) == Delta, "delta mutated");
            }));
            if (!full)
            {
                // Stop the host mid-turn. Kestrel must keep upgraded connections
                // alive for both directions while the relay drains.
                draining = relay.StopAsync(token);
                await Task.WhenAny(draining, Task.Delay(150, token));
                Require(relay.Lifetime.ApplicationStopping.IsCancellationRequested && !draining.IsCompleted,
                    "relay stopped with live upgraded connections");
            }
            await Task.WhenAll(sockets.Select(async ws =>
            {
                using (ws)
                {
                    await Send(ws, Inject, token);
                    Require(await Receive(ws, token) == Error, "retryable error mutated");
                    await ws.CloseAsync(WebSocketCloseStatus.NormalClosure, "synthetic-client-reason", token);
                }
            }));
        }
        else
        {
            using var disabled = new ClientWebSocket();
            disabled.Options.CollectHttpResponseDetails = true;
            try
            {
                await disabled.ConnectAsync(new Uri(url + Public), token);
                throw new InvalidOperationException("disabled upgrade reached a WebSocket backend");
            }
            catch (WebSocketException)
            {
                Require(disabled.HttpStatusCode == HttpStatusCode.UpgradeRequired, "expected local HTTP 426");
            }

            using var http = new HttpClient(new SocketsHttpHandler { UseProxy = false });
            foreach (var sse in new[] { false, true })
            {
                var mime = sse ? "text/event-stream" : "application/json";
                using var post = new HttpRequestMessage(HttpMethod.Post, relay.Urls.Single() + Public)
                {
                    Content = new StringContent(Post, Encoding.UTF8, "application/json"),
                };
                post.Headers.Accept.ParseAdd(mime);
                using var reply = await http.SendAsync(post, token);
                Require(reply.StatusCode == HttpStatusCode.OK && reply.Content.Headers.ContentType?.MediaType == mime
                    && await reply.Content.ReadAsStringAsync(token) == (sse ? Sse : Done), "HTTP fallback changed");
            }
        }
        await (draining ?? relay.StopAsync(token));
        Require(slots.CurrentCount == 20, "slot leaked");
        var ends = log.Entries.Where(e => e.StartsWith("responses_ws_end ")).ToList();
        var interruptions = log.Entries.Where(e => e.StartsWith("responses_ws_interrupted ")).ToList();
        var expectedCuts = enabled ? 1 : 0;
        Require(ends.Count == (enabled ? 6 : 0) && interruptions.Count == expectedCuts &&
            ends.Count(e => e.StartsWith("responses_ws_end " + cutTrace + " ")) == expectedCuts,
            "missing or unrelated socket end/interruption log");
        Require(log.Entries.All(e => !e.Contains("synthetic")), "unsafe socket log");
        foreach (var entry in ends)
        {
            Require((entry.StartsWith("responses_ws_end " + traceId + " ") || entry.StartsWith("responses_ws_end " + cutTrace + " ")) &&
                (entry.Contains(" client 1000 ") || entry.Contains(" upstream 1000 ")), "uncorrelated socket end log");
        }
        if (full)
        {
            Require(audit.Losses.Contains("capture_queue_full") && audit.Losses.Contains("capture_terminal_dropped"),
                "missing queue saturation alert");
            Require(interruptions.Single().EndsWith(" failed failed") && !audit.Losses.Contains("websocket_disconnected"),
                "interruption obscured terminal loss");
            return;
        }
        Require(audit.Losses.IsEmpty, "unexpected audit loss " + string.Join(",", audit.Losses));
        foreach (var record in audit.Records.Where(r => r.ConnectionId is null || r.Kind != "terminal"))
        {
            using var packet = JsonDocument.Parse(AuditPublisher.CreateMessage(record).EventBody.ToMemory());
            Require(!packet.RootElement.TryGetProperty("turnStatus", out _) &&
                !packet.RootElement.TryGetProperty("captureStatus", out _), "turn state outside WS terminal");
        }
        var events = audit.Records.Where(r => r.ConnectionId is not null).GroupBy(r => r.ConnectionId).ToList();
        Require(events.Count == ends.Count, "missing or unexpected connection");
        var posts = audit.Records.Where(r => r.OperationId == "responses-create").Select(r => r.AuditId).ToHashSet();
        Require(posts.Count == (enabled ? 0 : 2), "unexpected Responses POST count");
        Require(!audit.Records.Any(r => r.Kind == "chunk" && r.ConnectionId is null && !posts.Contains(r.AuditId)),
            "unrelated WS body captured");
        if (!enabled)
            Require(audit.Records.Single(r => r.StatusCode == 426) is { Complete: true, Reason: "websocket_handshake" },
                "missing rejected handshake audit");
        foreach (var connection in events)
        {
            var end = ends.Single(e => e.Contains($" {connection.Key} "));
            Require(audit.Records.Any(r => r.AuditId == connection.Key && r.StatusCode == 101), "no handshake link");
            Require(connection.Select(r => r.AuditId).Distinct().Count() == 2, "turns merged");
            var interrupted = end.StartsWith("responses_ws_end " + cutTrace + " ");
            if (interrupted)
            {
                var id = connection.Where(r => r.TurnSequence == 1).Select(r => r.AuditId).Distinct().Single();
                Require(interruptions.Single() == $"responses_ws_interrupted {cutTrace} {connection.Key} {id} captured captured",
                    "missing interruption correlation");
            }
            else
                Require(end.EndsWith(" True"), "host shutdown missing from socket end log");
            foreach (var seq in new[] { 0, 1 })
            {
                var turn = connection.Where(r => r.TurnSequence == seq).ToList();
                Require(turn.Select(r => r.AuditId).Distinct().Count() == 1, "turn split");
                foreach (var direction in new[] { "request", "response" })
                {
                    var records = turn.Where(r => r.Direction == direction).ToList();
                    var cut = interrupted && seq == 1;
                    var terminal = records.Last();
                    Require(terminal is { Kind: "terminal", CaptureStatus: "captured" } &&
                        terminal.Complete == !cut && terminal.TurnStatus == (cut ? "interrupted" : "ended") &&
                        terminal.Reason == (cut ? "websocket_disconnected" : "complete") &&
                        records.Select(r => r.Sequence).SequenceEqual(Enumerable.Range(0, records.Count).Select(x => (long)x)),
                        "missing terminal or sequence gap");
                    var text = Encoding.UTF8.GetString(records.SelectMany(r => r.Body ?? []).ToArray());
                    Require(!text.Contains("synthetic-") && !text.Contains("dummy"), "credential retained");
                    using var body = JsonDocument.Parse(text);
                    var array = body.RootElement;
                    Require(array.GetArrayLength() == (cut ? 1 : seq + 1), "message boundary lost");
                    if (cut)
                        Require(text.Contains("[REDACTED]"), "interrupted event not sanitized");
                    else if (seq == 1 && direction == "request")
                        Require(array[0].GetProperty("previous_response_id").GetString() == "example" &&
                            array[0].GetProperty("input").GetString()?.Length == 70000 &&
                            array[1].GetProperty("type").GetString() == "response.inject", "lost delta input");
                }
            }
        }
    }

    private static async Task UpstreamAsync(HttpContext context)
    {
        var req = context.Request;
        var token = context.RequestAborted;
        var dedicated = req.Path == ApimRequestTransformer.ResponsesSocketPath;
        Require(req.Headers[Marker].ToString() == (dedicated ? "1" : ""), "marker");
        Require(!req.Headers.Keys.Any(k => k.StartsWith("X-Core-Pii-", StringComparison.OrdinalIgnoreCase)),
            "client PII decision forwarded");
        if (req.Method == HttpMethods.Post)
        {
            using var reader = new StreamReader(req.Body);
            Require(req.Path == Public && await reader.ReadToEndAsync(token) == Post, "Responses POST changed");
            var sse = req.Headers.Accept == "text/event-stream";
            context.Response.ContentType = sse ? "text/event-stream" : "application/json";
            await context.Response.WriteAsync(sse ? Sse : Done, token);
            return;
        }
        Require(dedicated || req.Path == Voice, "unexpected WebSocket route");
        Require(req.Headers["X-Core-L7-Ingress"] == "synthetic-proof" && req.QueryString.Value == "?test=1",
            "forwarding proof or query changed");
        Require(!dedicated || !req.Headers.ContainsKey("Sec-WebSocket-Extensions"), "extension offered");
        using var ws = await context.WebSockets.AcceptWebSocketAsync();
        if (dedicated)
        {
            Require(await Receive(ws, token) == Warm, "warmup changed");
            await Send(ws, Done, token);
            var next = await Receive(ws, token);
            Require(next == Next || next == Cut, "incremental input changed");
            await Send(ws, Delta, token);
            if (next == Next)
            {
                Require(await Receive(ws, token) == Inject, "injection changed");
                await Send(ws, Error, token);
            }
        }
        else
            await Send(ws, "voice", token);
        await ws.CloseAsync(WebSocketCloseStatus.NormalClosure, "synthetic-server-reason", token);
    }

    private static async Task Send(WebSocket ws, string text, CancellationToken token)
    {
        var bytes = Encoding.UTF8.GetBytes(text);
        var split = Math.Min(5, bytes.Length - 1);
        await ws.SendAsync(bytes.AsMemory(0, split), WebSocketMessageType.Text, false, token);
        await ws.SendAsync(bytes.AsMemory(split), WebSocketMessageType.Text, true, token);
    }

    private static async Task<string> Receive(WebSocket ws, CancellationToken token)
    {
        var buffer = new byte[80000];
        int total = 0;
        while (true)
        {
            var data = await ws.ReceiveAsync(buffer.AsMemory(total), token);
            Require(data.MessageType == WebSocketMessageType.Text, "non-text reply");
            total += data.Count;
            if (data.EndOfMessage) return Encoding.UTF8.GetString(buffer, 0, total);
        }
    }

    private static void Require(bool condition, string reason)
    {
        if (!condition) throw new InvalidOperationException(reason);
    }

    private static async Task CheckCloseFramesAsync()
    {
        using var slots = new SemaphoreSlim(2);
        var queue = new Queue(false);
        var rejected = new ResponsesSocketAudit(new Upgrade(), queue, slots, "connection", null, () => null);
        Require(rejected.Finish() is null, "reported an unsuccessful upgrade as a disconnect");

        async Task Check(byte[] client, byte[] upstream, string from, string code)
        {
            using var wire = new MemoryStream();
            wire.Write(client);
            wire.Position = 0;
            var audit = new ResponsesSocketAudit(new Upgrade(wire), queue, slots, "connection", null, () => null);
            var stream = await audit.UpgradeAsync();
            foreach (var value in client)
                Require(stream.ReadByte() == value, "client control frame changed");
            foreach (var value in upstream)
                stream.WriteByte(value);
            Require(wire.ToArray().SequenceEqual(client.Concat(upstream)), "server control frame changed");
            Require(audit.Finish() == (from, code), "unexpected first close direction or code");
        }

        // Client Close 1001: status bytes 03 e9 masked by 01 02, then a masked reason.
        await Check([0x88, 0x83, 1, 2, 3, 4, 0x02, 0xeb, 0x62], [0x88, 2, 3, 232], "client", "1001");
        await Check([], [0x89, 2, 3, 232, 0x88, 2, 3, 244], "upstream", "1012");
        await Check([], [0x88, 2, 0x10, 0x92], "upstream", "application");
        await Check([], [0x88, 2, 3, 238], "upstream", "other"); // 1006 cannot be sent on the wire.
        await Check([], [0x88, 0], "upstream", "unspecified");
        await Check([], [0x88, 1, 0], "upstream", "invalid");
        await Check([], [0x88, 3, 3, 232], "none", "unobserved"); // Truncated reason.
        Require(queue.Records.IsEmpty && queue.Losses.IsEmpty, "control data entered the audit copy");
        await Check([], [0x82, 0], "unknown", "unobserved"); // No resync after a binary frame.
        Require(queue.Losses.Contains("websocket_capture_incomplete"), "unobserved frames not reported");
    }

    private static async Task CheckInterruptedCopiesAsync()
    {
        static byte[] Frame(byte opcode, string text, bool masked = true)
        {
            var bytes = Encoding.UTF8.GetBytes(text);
            Require(bytes.Length <= 125, "test frame requires extended length");
            if (!masked)
                return [opcode, (byte)bytes.Length, .. bytes];
            byte[] mask = [1, 2, 3, 4];
            return [opcode, (byte)(128 + bytes.Length), .. mask,
                .. bytes.Select((b, i) => (byte)(b ^ mask[i % 4]))];
        }

        static async Task<Queue> Observe(byte[] client, byte[] upstream, string turn, string request, string response,
            bool dropChunks = false)
        {
            using var wire = new MemoryStream();
            wire.Write(client);
            wire.Position = 0;
            var queue = new Queue(false, dropChunks);
            using var slots = new SemaphoreSlim(2);
            var audit = new ResponsesSocketAudit(new Upgrade(wire), queue, slots, "connection", null, () => null);
            var stream = await audit.UpgradeAsync();
            foreach (var value in client)
                Require(stream.ReadByte() == value, "interrupted client bytes changed");
            foreach (var value in upstream)
                stream.WriteByte(value);
            Require(wire.ToArray().SequenceEqual(client.Concat(upstream)), "interrupted server bytes changed");
            var end = audit.Finish();
            Require(end == (turn == "unknown" ? "unknown" : "none", "unobserved"), "missing close-free disconnect");
            var id = queue.Records.Select(r => r.AuditId).Distinct().Single();
            Require(audit.InterruptedAuditId == (turn == "interrupted" ? id : null), "incorrect interrupted turn ID");
            Require(audit.RequestCapture == request && audit.ResponseCapture == response,
                "diagnostics disagree with capture status");
            Require(slots.CurrentCount == 2 && queue.Records.Count(r => r.Kind == "terminal") == 2,
                "missing terminal or capture slot leak");
            foreach (var (direction, status) in new[] { ("request", request), ("response", response) })
            {
                var records = queue.Records.Where(r => r.Direction == direction).ToList();
                var terminal = records.Last();
                Require(terminal.Kind == "terminal" && terminal.TurnStatus == turn && terminal.CaptureStatus == status,
                    $"unexpected {direction} terminal: {terminal.TurnStatus}/{terminal.CaptureStatus}, expected {turn}/{status}");
                using var packet = JsonDocument.Parse(AuditPublisher.CreateMessage(terminal).EventBody.ToMemory());
                Require(packet.RootElement.GetProperty("turnStatus").GetString() == turn &&
                    packet.RootElement.GetProperty("captureStatus").GetString() == status, "missing serialized status");
                if (turn == "interrupted")
                    Require(terminal.Complete == false &&
                        terminal.Reason == (dropChunks ? "capture_queue_full" : "websocket_disconnected"),
                        "interruption obscured the capture outcome");
                if (status is "partial" or "failed")
                    Require(terminal.Complete == false, "false completion on incomplete copy");
                if (turn == "ended")
                    Require(terminal.Complete == (status == "captured") &&
                        terminal.Reason == (status == "partial" ? "websocket_message_incomplete" : "complete"),
                        "crossing fragments changed the observed terminal event");
                var text = Encoding.UTF8.GetString(records.SelectMany(r => r.Body ?? []).ToArray());
                Require(!text.Contains("synthetic-") && !text.Contains("ping"), "credential or control frame copied");
                if (status == "empty")
                    Require(text.Length == 0, "empty direction acquired a body");
                if (status == "captured")
                {
                    using var body = JsonDocument.Parse(text);
                    Require(body.RootElement.GetArrayLength() == 1, "bad interrupted event array");
                }
            }
            if (!dropChunks && turn != "unknown")
                Require(queue.Losses.IsEmpty, "communication interruption mistaken for audit loss");
            return queue;
        }

        byte[] request = [.. Frame(1, "{\"type\":\"response.cre"), .. Frame(137, "ping"),
            .. Frame(128, "ate\",\"input\":\"example\"}")];
        byte[] unfinished = [.. request, .. Frame(1, "{\"type\":\"response.inject\",\"password\":\"synthetic-tail")];
        var delta = Frame(129, Delta, masked: false);
        await Observe([0x81], [], "interrupted", "partial", "empty"); // First header byte.
        await Observe(request, [], "interrupted", "captured", "empty");
        await Observe(request, [0x81], "interrupted", "captured", "partial"); // Header only.
        await Observe(request, [0x89, 3, 1], "interrupted", "captured", "empty"); // Ping payload truncated.
        await Observe(unfinished, [], "interrupted", "partial", "empty");
        await Observe(request, delta[..^2], "interrupted", "captured", "partial");
        await Observe(unfinished, Frame(129, Done, masked: false), "ended", "partial", "captured");
        var dropped = await Observe(request, delta, "interrupted", "failed", "failed", dropChunks: true);
        Require(dropped.Losses.Count == 2 && dropped.Losses.All(r => r == "capture_queue_full"),
            "queue loss missing or counted as interruption");
        var malformed = await Observe(Frame(129, "{invalid}"), [], "unknown", "failed", "empty");
        Require(malformed.Losses.Contains("websocket_capture_incomplete"), "parse failure not reported");
        var badReply = await Observe(request, Frame(129, "{invalid}", masked: false), "unknown", "captured", "failed");
        Require(badReply.Losses.Contains("websocket_capture_incomplete"), "server parse failure not reported");

        await CheckCrossingInjectionAsync(request, [.. Frame(1, Inject[..24]), .. Frame(128, Inject[24..])],
            Frame(129, Warm), Frame(129, Done, masked: false));
    }

    private static async Task CheckCrossingInjectionAsync(byte[] request, byte[] injection, byte[] next, byte[] done)
    {
        // The server can finish while an injection is still crossing the wire.
        // Complete the injection and send the next create in the same transport read.
        foreach (var split in new[] { 1, 12, injection.Length - 1 })
        {
            using var wire = new MemoryStream();
            using var slots = new SemaphoreSlim(2);
            var queue = new Queue(false);
            var audit = new ResponsesSocketAudit(new Upgrade(wire), queue, slots, "connection", null, () => null);
            var stream = await audit.UpgradeAsync();
            void SendClient(byte[] bytes)
            {
                var start = wire.Position;
                wire.Write(bytes);
                wire.Position = start;
                var copy = new byte[bytes.Length];
                stream.ReadExactly(copy);
                Require(copy.SequenceEqual(bytes), "crossing client frames changed");
            }
            SendClient([.. request, .. injection[..split]]);
            stream.Write(done);
            SendClient([.. injection[split..], .. next]);
            stream.Write(done);
            audit.Finish();
            Require(audit.InterruptedAuditId is null && queue.Losses.IsEmpty && slots.CurrentCount == 2,
                "crossing injection stopped subsequent audit");
            Require(queue.Records.Count(r => r.Kind == "terminal" && r.Complete == true &&
                r.TurnStatus == "ended" && r.CaptureStatus == "captured") == 4, "lost crossing turn or successor");
            Require(queue.Records.Select(r => r.AuditId).Distinct().Count() == 2, "crossing turns merged");
            foreach (var sequence in new[] { 0, 1 })
            {
                var bytes = queue.Records.Where(r => r.Direction == "request" && r.TurnSequence == sequence)
                    .SelectMany(r => r.Body ?? []).ToArray();
                using var json = JsonDocument.Parse(bytes);
                var events = json.RootElement;
                Require(events.GetArrayLength() == (sequence == 0 ? 2 : 1) &&
                    events[0].GetProperty("type").GetString() == "response.create", "crossing turn misattributed");
                if (sequence == 0)
                    Require(events[1].GetProperty("type").GetString() == "response.inject", "missing late injection");
                else
                    Require(events[0].GetProperty("generate").GetBoolean() == false, "wrong successor");
            }
        }
    }

    private sealed class EndLog : ILogger
    {
        public ConcurrentQueue<string> Entries { get; } = new();
        public bool IsEnabled(LogLevel logLevel) => true;
        public IDisposable? BeginScope<TState>(TState state) where TState : notnull => null;
        public void Log<TState>(LogLevel level, EventId id, TState state, Exception? error,
            Func<TState, Exception?, string> formatter) => Entries.Enqueue(formatter(state, error));
    }

    private sealed class Upgrade(Stream? input = null) : IHttpUpgradeFeature
    {
        public bool IsUpgradableRequest => true;
        public Task<Stream> UpgradeAsync() => Task.FromResult(input ?? throw new NotSupportedException());
    }

    private sealed class Queue(bool full, bool dropChunks = false) : IAuditQueue
    {
        public ConcurrentQueue<AuditRecord> Records { get; } = new();
        public ConcurrentQueue<string> Losses { get; } = new();

        public bool TryEnqueue(AuditRecord record)
        {
            if (full || (dropChunks && record.Kind == "chunk")) return false;
            Records.Enqueue(record);
            return true;
        }

        public void ReportLoss(string reason, string? auditId, int recordCount = 1) => Losses.Enqueue(reason);
    }
}
