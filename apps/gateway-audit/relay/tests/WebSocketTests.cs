using System.Collections.Concurrent;
using System.Net;
using System.Net.WebSockets;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Http.Features;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Yarp.ReverseProxy.Forwarder;

internal static class WebSocketTests
{
    private const string Responses = "/models/openai/v1/responses";
    private const string Internal = "/internal/responses-ws";
    private const string Guard = "/internal/responses-guard";
    private const string Realtime = "/models/openai-realtime/v1/ws?model=synthetic";
    private const string RelayToken = "synthetic-relay-proof";
    private static readonly string Bearer = SyntheticBearer();

    // No signature or real identity. The local APIM stand-in decides whether to accept the user.
    private static string SyntheticBearer()
    {
        static string Encode(object value) => Convert.ToBase64String(JsonSerializer.SerializeToUtf8Bytes(value))
            .TrimEnd('=').Replace('+', '-').Replace('/', '_');
        var header = Encode(new { alg = "none", typ = "JWT" });
        var payload = Encode(new { exp = DateTimeOffset.UtcNow.AddMinutes(5).ToUnixTimeSeconds() });
        return $"Bearer {header}.{payload}.synthetic";
    }

    private sealed class SyntheticUpgrade : IHttpWebSocketFeature
    {
        public bool IsWebSocketRequest => true;
        public Task<WebSocket> AcceptAsync(WebSocketAcceptContext context) => throw new NotSupportedException();
    }

    private static void CheckUpgrade()
    {
        var context = new DefaultHttpContext();
        context.Features.Set<IHttpWebSocketFeature>(new SyntheticUpgrade());
        var request = context.Request;
        request.Method = HttpMethods.Get;
        request.Path = Responses;
        request.Protocol = HttpProtocol.Http11;
        request.Headers.Upgrade = "websocket";
        var feature = context.Features.Get<IHttpRequestFeature>()!;
        feature.RawTarget = Responses;
        bool Accepted() => ApimRequestTransformer.Select(context, true) is { IsResponsesSocket: true };
        Require(Accepted(), "canonical handshake rejected");
        foreach (var target in new[] { "/models/openai/v1/%72esponses", "/models/other/../openai/v1/responses",
            "https://example.com" + Responses, Responses + "?" })
        {
            feature.RawTarget = target;
            Require(!Accepted() && context.Response.StatusCode == 400, "noncanonical upgrade target accepted");
        }
        feature.RawTarget = Responses;
        request.Method = HttpMethods.Post;
        Require(!Accepted(), "POST upgrade accepted");
        request.Method = HttpMethods.Get;
        request.ContentLength = 1;
        Require(!Accepted(), "upgrade with a body accepted");
        request.ContentLength = null;
        request.PathBase = "/prefix";
        Require(!Accepted(), "prefixed upgrade accepted");
    }

    public static async Task RunAsync()
    {
        CheckUpgrade();
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(30));
        var token = deadline.Token;
        var backend = new SyntheticApim(token);
        await using var apim = CreateServer();
        apim.Run(backend.HandleAsync);
        await apim.StartAsync(token);
        var origin = apim.Urls.Single();
        using var invoker = new HttpMessageInvoker(new SocketsHttpHandler { UseProxy = false, AllowAutoRedirect = false });
        using var slots = new SemaphoreSlim(32);
        var audit = new TestQueue(null);
        foreach (var enabled in new[] { false, true })
        {
            await using var relay = CreateServer();
            var gateway = new ResponsesGateway(new Uri(origin), invoker, _ => ValueTask.FromResult(RelayToken),
                audit, slots, relay.Logger);
            var forwarder = relay.Services.GetRequiredService<IHttpForwarder>();
            var config = new ForwarderRequestConfig
            {
                Version = HttpVersion.Version11, VersionPolicy = HttpVersionPolicy.RequestVersionExact
            };
            relay.Run(async context =>
            {
                var transformer = enabled ? ApimRequestTransformer.Select(context, true) : ApimRequestTransformer.Select(context);
                if (transformer is null) return;
                var auditId = Guid.NewGuid().ToString("N");
                context.Request.Headers["X-Gateway-Audit-Id"] = auditId;
                if (transformer.IsResponsesSocket)
                    await gateway.HandleAsync(context, auditId, Guid.NewGuid().ToString("D"));
                else await forwarder.SendAsync(context, origin, invoker, config, transformer);
            });
            await relay.StartAsync(token);
            var address = relay.Urls.Single();
            using var client = new HttpClient(new SocketsHttpHandler { UseProxy = false }) { BaseAddress = new Uri(address) };
            foreach (var path in new[] { Guard, Internal })
            {
                using var direct = await client.PostAsync(path, null, token);
                Require(direct.StatusCode == HttpStatusCode.NotFound, "internal POST accepted");
            }
            foreach (var path in new[] { Guard, Internal, Internal.ToUpperInvariant() + "/", "/internal%252fresponses-ws" })
                await RejectAsync(client, path, 404, token);
            foreach (var path in new[] { Responses + "?model=test", Responses + "/", Responses.ToUpperInvariant(),
                         Responses + "/compact", "/models//openai/v1/responses" })
                await RejectAsync(client, path, 400, token);
            if (!enabled)
                await RejectAsync(client, Responses, 426, token);
            else
            {
                await RejectAsync(client, Responses, 401, token, r => r.Headers.Remove("Authorization"));
                await RejectAsync(client, Responses, 403, token, r => r.Headers.Remove("X-Core-L7-Ingress"));
                await RejectAsync(client, Responses, 426, token, r => r.Headers.Add("X-PII-Masking", "false"));
                await RejectAsync(client, Responses, 426, token, r => r.Headers.Add("api-key", "synthetic"));
            }
            Require(backend.Calls.IsEmpty, "rejected upgrade reached APIM");

            await RealtimeAsync(address, token);
            Require(backend.Calls.TryDequeue(out var voice) && voice.Path == Realtime &&
                voice.Headers.GetValueOrDefault("X-Core-Call-Ticket") == "synthetic-ticket", "Realtime route changed");
            if (enabled)
            {
                var host = new Uri(origin).Authority;
                foreach (var status in new[] { 401, 426 })
                {
                    backend.HandshakeStatus = status;
                    await RejectAsync(client, Responses, status, token);
                    backend.Expect(host, Internal);
                }
                backend.HandshakeStatus = 101;
                await ThreeTurnsAsync(address, backend, host, token);
                foreach (var input in new[] { "denied", "throttled", "unavailable", "unchecked" })
                    await DeniedTurnAsync(address, backend, host, input, token);
            }
            await relay.StopAsync(token);
        }
        await apim.StopAsync(token);
        Require(backend.Calls.IsEmpty && backend.Frames.IsEmpty, "extra APIM request or unauthorized upstream frame");
        Require(slots.CurrentCount == 32 && audit.Losses.Count == 0, "capture failed or leaked a slot");
        var requests = audit.Records.Where(r => r is { Kind: "terminal", Direction: "request" }).ToArray();
        var replies = audit.Records.Where(r => r is { Kind: "terminal", Direction: "response" }).ToArray();
        Require(requests.All(r => r.OperationId == "responses-create" && r.Complete == true) &&
            requests.Select(r => r.AuditId).SequenceEqual(replies.Select(r => r.AuditId)) &&
            replies.Select(r => r.StatusCode).SequenceEqual(new int?[] { 200, 200, 200, 403, 429, 503, 503 }) &&
            replies.Take(3).All(r => r.Complete == true && Guid.TryParse(r.ApimRequestId, out _)),
            "per-turn audit records are missing or mismatched");
        Console.WriteLine("Responses WebSocket handshake, per-turn APIM masking, continuation, rejection and Realtime");
    }

    private static WebApplication CreateServer()
    {
        var builder = WebApplication.CreateSlimBuilder();
        builder.Logging.ClearProviders();
        builder.WebHost.ConfigureKestrel(options => options.Listen(IPAddress.Loopback, 0));
        builder.Services.AddHttpForwarder();
        var app = builder.Build();
        app.UseWebSockets();
        return app;
    }

    private static async Task RejectAsync(HttpClient client, string path, int status, CancellationToken token,
        Action<HttpRequestMessage>? adjust = null)
    {
        using var request = new HttpRequestMessage(HttpMethod.Get, path);
        request.Headers.Add("Connection", "Upgrade");
        request.Headers.Add("Upgrade", "websocket");
        request.Headers.Add("Sec-WebSocket-Version", "13");
        request.Headers.Add("Sec-WebSocket-Key", Convert.ToBase64String(new byte[16]));
        request.Headers.Add("Authorization", Bearer);
        request.Headers.Add("X-Core-L7-Ingress", "synthetic-proof");
        adjust?.Invoke(request);
        using var response = await client.SendAsync(request, token);
        Require((int)response.StatusCode == status, $"expected {status} for {path}, got {(int)response.StatusCode}");
    }

    private static async Task RealtimeAsync(string address, CancellationToken token)
    {
        using var socket = new ClientWebSocket();
        socket.Options.Proxy = null;
        socket.Options.SetRequestHeader("X-Core-Call-Ticket", "synthetic-ticket");
        await socket.ConnectAsync(new UriBuilder(address + Realtime) { Scheme = "ws" }.Uri, token);
        var message = "synthetic"u8.ToArray();
        await socket.SendAsync(message.AsMemory(), WebSocketMessageType.Text, true, token);
        var echo = new byte[256];
        var received = await socket.ReceiveAsync(echo.AsMemory(), token);
        Require(received.EndOfMessage && echo.AsSpan(0, received.Count).SequenceEqual(message), "echo changed");
        await socket.CloseAsync(WebSocketCloseStatus.NormalClosure, "", token);
    }

    private static ClientWebSocket NewClient()
    {
        var socket = new ClientWebSocket();
        socket.Options.Proxy = null;
        socket.Options.SetRequestHeader("Authorization", Bearer);
        socket.Options.SetRequestHeader("X-Core-L7-Ingress", "synthetic-proof");
        socket.Options.SetRequestHeader("X-Core-Responses-Relay", "untrusted");
        socket.Options.SetRequestHeader("X-Core-Responses-Checked", "1");
        socket.Options.SetRequestHeader("X-Core-Call-Ticket", "synthetic-ticket");
        socket.Options.SetRequestHeader("x-CORE-caller-ID", "synthetic-caller");
        socket.Options.SetRequestHeader("X-Core-Subscription-Id", "synthetic-subscription");
        socket.Options.SetRequestHeader("X-Gateway-Audit-Id", "untrusted");
        socket.Options.SetRequestHeader("X-Original-URL", "/synthetic");
        socket.Options.SetRequestHeader("X-Forwarded-Host", "synthetic.example.com");
        return socket;
    }

    private static async Task ThreeTurnsAsync(string address, SyntheticApim backend, string host, CancellationToken token)
    {
        using var socket = NewClient();
        await socket.ConnectAsync(new UriBuilder(address + Responses) { Scheme = "ws" }.Uri, token);
        backend.Expect(host, Internal);
        for (int i = 1; i <= 3; i++)
        {
            var input = $"synthetic-{i}";
            var previous = i == 1 ? null : $"turn-{i - 1}";
            var request = new JsonObject
            {
                ["type"] = "response.create", ["model"] = "synthetic", ["input"] = input, ["store"] = true
            };
            if (previous != null) request["previous_response_id"] = previous;
            await SendAsync(socket, request, token);
            var response = await ReceiveAsync(socket, token);
            Require(response["type"]?.ToString() == "response.completed" &&
                response["response"]?["id"]?.ToString() == $"turn-{i}", "wrong downstream response");
            backend.Expect(host, Guard, input);
            Require(backend.Frames.TryDequeue(out var frame) && frame["type"]?.ToString() == "response.create" &&
                frame["model"]?.ToString() == "synthetic" && frame["store"]?.GetValue<bool>() == false &&
                frame["input"]?.ToString() == $"masked-{input}" &&
                frame["previous_response_id"]?.ToString() == previous, "masking or continuation changed");
        }
        await socket.CloseAsync(WebSocketCloseStatus.NormalClosure, "", token);
    }

    private static async Task DeniedTurnAsync(string address, SyntheticApim backend, string host, string input,
        CancellationToken token)
    {
        using var socket = NewClient();
        await socket.ConnectAsync(new UriBuilder(address + Responses) { Scheme = "ws" }.Uri, token);
        backend.Expect(host, Internal);
        await SendAsync(socket, new { type = "response.create", model = "synthetic", input }, token);
        var error = await ReceiveAsync(socket, token);
        var expected = input switch
        {
            "denied" => "request_forbidden", "throttled" => "rate_limit_exceeded", _ => "guard_unavailable"
        };
        Require(error["type"]?.ToString() == "error" && error["error"]?["code"]?.ToString() == expected &&
            await SocketMessages.ReadAsync(socket, RelayLimits.Default, token) is null, "guard failure did not close");
        backend.Expect(host, Guard, input);
        Require(backend.Frames.IsEmpty, "guard failure reached the upstream socket");
    }

    private static Task SendAsync(WebSocket socket, object value, CancellationToken token) =>
        SocketMessages.SendAsync(socket, JsonSerializer.SerializeToUtf8Bytes(value), RelayLimits.Default, token);

    private static async Task<JsonObject> ReceiveAsync(WebSocket socket, CancellationToken token) =>
        ResponseRequest.Parse(await SocketMessages.ReadAsync(socket, RelayLimits.Default, token)
            ?? throw new InvalidOperationException("unexpected end of WebSocket"));

    private sealed record Call(string Path, string Method, string? Host, Dictionary<string, string> Headers, JsonObject? Body);

    private sealed class SyntheticApim(CancellationToken token)
    {
        public int HandshakeStatus { get; set; } = 101;
        public ConcurrentQueue<Call> Calls { get; } = new();
        public ConcurrentQueue<JsonObject> Frames { get; } = new();
        private readonly HashSet<Guid> auditIds = [];

        public void Expect(string host, string path, string? input = null)
        {
            if (!Calls.TryDequeue(out var call)) throw new InvalidOperationException("missing APIM request");
            Require(call.Host == host && call.Path == path && call.Method == (path == Guard ? "POST" : "GET"),
                "wrong APIM destination");
            var headers = call.Headers;
            Require(headers.GetValueOrDefault("X-Core-L7-Ingress") == "synthetic-proof" &&
                headers.GetValueOrDefault("Authorization") == Bearer &&
                headers.GetValueOrDefault("X-Core-Responses-Relay") == RelayToken &&
                Guid.TryParse(headers.GetValueOrDefault("X-Gateway-Audit-Id"), out var id) &&
                id != Guid.Empty && auditIds.Add(id), "missing or reused APIM credentials or audit identifier");
            Require(!headers.ContainsKey("X-Core-Caller-Id") && !headers.ContainsKey("X-Core-Subscription-Id") &&
                !headers.ContainsKey("X-Core-Call-Ticket") && !headers.ContainsKey("X-Original-URL") &&
                !headers.ContainsKey("X-Forwarded-Host") && !headers.ContainsKey("X-Core-Responses-Checked"),
                "untrusted routing or identity headers forwarded");
            if (path == Guard)
                Require(headers.GetValueOrDefault("X-PII-Masking") == "true" &&
                    call.Body is not null && call.Body["input"]?.ToString() == input &&
                    call.Body["store"]?.GetValue<bool>() == false &&
                    !call.Body.ContainsKey("previous_response_id"), "invalid guard request");
        }

        public async Task HandleAsync(HttpContext context)
        {
            var request = context.Request;
            var path = request.Path + request.QueryString;
            var body = path == Guard ? (await JsonNode.ParseAsync(request.Body, cancellationToken: token))!.AsObject() : null;
            Calls.Enqueue(new Call(path, request.Method, request.Host.Value,
                request.Headers.ToDictionary(p => p.Key, p => p.Value.ToString(), StringComparer.OrdinalIgnoreCase), body));
            context.Response.Headers["apim-request-id"] = Guid.NewGuid().ToString("D");
            if (body != null)
            {
                var input = body["input"]!.ToString();
                context.Response.StatusCode = input switch
                {
                    "denied" => 403, "throttled" => 429, "unavailable" => 503, _ => 200
                };
                if (context.Response.StatusCode != 200) return;
                if (input != "unchecked") context.Response.Headers["X-Core-Responses-Checked"] = "1";
                var masked = body.DeepClone().AsObject();
                masked["input"] = $"masked-{input}";
                var payload = JsonSerializer.SerializeToUtf8Bytes(masked);
                context.Response.ContentType = "application/json";
                context.Response.ContentLength = payload.Length;
                await context.Response.Body.WriteAsync(payload, token);
                return;
            }
            if (path is not (Internal or Realtime) || !context.WebSockets.IsWebSocketRequest)
            {
                context.Response.StatusCode = 400;
                return;
            }
            if (path == Internal && HandshakeStatus != 101)
            {
                context.Response.StatusCode = HandshakeStatus;
                return;
            }

            using var socket = await context.WebSockets.AcceptWebSocketAsync();
            var turn = 0;
            while (await SocketMessages.ReadAsync(socket, RelayLimits.Default, token) is { } bytes)
            {
                if (path == Realtime)
                {
                    await SocketMessages.SendAsync(socket, bytes, RelayLimits.Default, token);
                    break;
                }
                Frames.Enqueue(ResponseRequest.Parse(bytes));
                await SendAsync(socket, new
                {
                    type = "response.completed",
                    response = new { id = $"turn-{++turn}", status = "completed", usage = new { total_tokens = 4 } }
                }, token);
            }
            await SocketMessages.FinishAsync(socket, WebSocketCloseStatus.NormalClosure);
        }
    }

    private static void Require(bool value, string reason)
    {
        if (!value) throw new InvalidOperationException(reason);
    }
}
