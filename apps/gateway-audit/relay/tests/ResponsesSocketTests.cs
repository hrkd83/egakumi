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
        await CheckIncompleteCopyAsync();
        await using var backend = LocalApp();
        backend.UseWebSockets();
        backend.Run(UpstreamAsync);
        await backend.StartAsync(deadline.Token);
        await ExerciseAsync(backend.Urls.Single(), enabled: true, full: false, deadline.Token);
        await ExerciseAsync(backend.Urls.Single(), enabled: false, full: false, deadline.Token);
        await ExerciseAsync(backend.Urls.Single(), enabled: true, full: true, deadline.Token);
        await backend.StopAsync(deadline.Token);
        Console.WriteLine("Responses WebSocket routing, disabled upgrade, HTTP/SSE, parallel turns, redaction, voice exclusion and loss handling");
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
        using var client = new HttpMessageInvoker(new SocketsHttpHandler { UseProxy = false, UseCookies = false });
        using var slots = new SemaphoreSlim(20);
        var endpoint = new RelayEndpoint(new RelaySettings(origin, "", "", "", enabled), client,
            new ForwarderRequestConfig { Version = HttpVersion.Version11, VersionPolicy = HttpVersionPolicy.RequestVersionExact },
            audit, slots);
        await using var relay = LocalApp();
        relay.UseWebSockets();
        var forwarder = relay.Services.GetRequiredService<IHttpForwarder>();
        relay.Run(context => endpoint.ForwardAsync(context, forwarder));
        await relay.StartAsync(token);
        var url = relay.Urls.Single().Replace("http://", "ws://");
        async Task<ClientWebSocket> Connect(string path)
        {
            var ws = new ClientWebSocket();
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

        if (enabled)
        {
            // Keep all five sockets open before any turn starts.
            var sockets = await Task.WhenAll(Enumerable.Range(0, 5).Select(_ => Connect(Public)));
            await Task.WhenAll(sockets.Select(async ws =>
            {
                using (ws)
                {
                    await Send(ws, Warm, token);
                    Require(await Receive(ws, token) == Done, "warmup reply");
                    await Send(ws, Next, token);
                    Require(await Receive(ws, token) == Delta, "delta mutated");
                    await Send(ws, Inject, token);
                    Require(await Receive(ws, token) == Error, "retryable error mutated");
                    await ws.CloseAsync(WebSocketCloseStatus.NormalClosure, "", token);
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
        await relay.StopAsync(token);
        Require(slots.CurrentCount == 20, "slot leaked");
        if (full)
        {
            Require(audit.Losses.Contains("capture_queue_full") && audit.Losses.Contains("capture_terminal_dropped"),
                "missing queue saturation alert");
            return;
        }
        Require(audit.Losses.IsEmpty, "unexpected audit loss " + string.Join(",", audit.Losses));
        var events = audit.Records.Where(r => r.ConnectionId is not null).GroupBy(r => r.ConnectionId).ToList();
        Require(events.Count == (enabled ? 5 : 0), "missing or unexpected connection");
        var posts = audit.Records.Where(r => r.OperationId == "responses-create").Select(r => r.AuditId).ToHashSet();
        Require(posts.Count == (enabled ? 0 : 2), "unexpected Responses POST count");
        Require(!audit.Records.Any(r => r.Kind == "chunk" && r.ConnectionId is null && !posts.Contains(r.AuditId)),
            "unrelated WS body captured");
        if (!enabled)
            Require(audit.Records.Single(r => r.StatusCode == 426) is { Complete: true, Reason: "websocket_handshake" },
                "missing rejected handshake audit");
        foreach (var connection in events)
        {
            Require(audit.Records.Any(r => r.AuditId == connection.Key && r.StatusCode == 101), "no handshake link");
            Require(connection.Select(r => r.AuditId).Distinct().Count() == 2, "turns merged");
            foreach (var seq in new[] { 0, 1 })
            {
                var turn = connection.Where(r => r.TurnSequence == seq).ToList();
                Require(turn.Select(r => r.AuditId).Distinct().Count() == 1, "turn split");
                foreach (var direction in new[] { "request", "response" })
                {
                    var records = turn.Where(r => r.Direction == direction).ToList();
                    Require(records.Last() is { Kind: "terminal", Complete: true } &&
                        records.Select(r => r.Sequence).SequenceEqual(Enumerable.Range(0, records.Count).Select(x => (long)x)),
                        "missing terminal or sequence gap");
                    var text = Encoding.UTF8.GetString(records.SelectMany(r => r.Body ?? []).ToArray());
                    Require(!text.Contains("synthetic-") && !text.Contains("dummy"), "credential retained");
                    using var body = JsonDocument.Parse(text);
                    var array = body.RootElement;
                    Require(array.GetArrayLength() == seq + 1, "message boundary lost");
                    if (seq == 1 && direction == "request")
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
            Require(await Receive(ws, token) == Next, "incremental input changed");
            await Send(ws, Delta, token);
            Require(await Receive(ws, token) == Inject, "injection changed");
            await Send(ws, Error, token);
        }
        else
            await Send(ws, "voice", token);
        await ws.CloseAsync(WebSocketCloseStatus.NormalClosure, "", token);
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

    private static async Task CheckIncompleteCopyAsync()
    {
        // A ping between two masked fragments must not become part of the text. Drop
        // the socket during the next message and check that the missing end is visible.
        static byte[] Frame(byte opcode, string text)
        {
            var bytes = Encoding.UTF8.GetBytes(text);
            byte[] mask = [1, 2, 3, 4];
            return [opcode, (byte)(128 + bytes.Length), .. mask,
                .. bytes.Select((b, i) => (byte)(b ^ mask[i % 4]))];
        }
        byte[] wire = [.. Frame(1, "{\"type\":\"response.cre"), .. Frame(137, "ping"),
            .. Frame(128, "ate\",\"input\":\"example\"}"), .. Frame(1, "{\"type\":\"response.inject\"")];
        using var input = new MemoryStream(wire);
        var queue = new Queue(false);
        using var slots = new SemaphoreSlim(2);
        var audit = new ResponsesSocketAudit(new Upgrade(input), queue, slots, "connection", null, () => null);
        var stream = await audit.UpgradeAsync();
        using var forwarded = new MemoryStream();
        var one = new byte[1];
        while (await stream.ReadAsync(one) != 0)
            forwarded.WriteByte(one[0]);
        audit.Finish();
        Require(forwarded.ToArray().SequenceEqual(wire), "wire bytes changed");
        Require(queue.Losses.Contains("websocket_disconnected") && slots.CurrentCount == 2, "incomplete capture");
        Require(queue.Records.Count(r => r is { Kind: "terminal", Complete: false }) == 2, "incomplete turn");
        var capture = Encoding.UTF8.GetString(queue.Records.SelectMany(r => r.Body ?? []).ToArray());
        Require(capture.Contains("response.create") && !capture.Contains("ping"), "control frame captured");
    }

    private sealed class Upgrade(Stream? input = null) : IHttpUpgradeFeature
    {
        public bool IsUpgradableRequest => true;
        public Task<Stream> UpgradeAsync() => Task.FromResult(input ?? throw new NotSupportedException());
    }

    private sealed class Queue(bool full) : IAuditQueue
    {
        public ConcurrentQueue<AuditRecord> Records { get; } = new();
        public ConcurrentQueue<string> Losses { get; } = new();

        public bool TryEnqueue(AuditRecord record)
        {
            if (full) return false;
            Records.Enqueue(record);
            return true;
        }

        public void ReportLoss(string reason, string? auditId, int recordCount = 1) => Losses.Enqueue(reason);
    }
}
