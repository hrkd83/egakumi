using System.Net.WebSockets;
using System.Text;
using System.Text.Json.Nodes;

internal static class SessionTests
{
    private const string Create = """{"type":"response.create","model":"synthetic","input":"sample","store":true,"stream":true}""";

    public static async Task RunAsync()
    {
        await CheckAsync(ContinueAsync);
        await CheckAsync(async s =>
        {
            const string masked = """
                {"type":"response.create","model":"synthetic","instructions":"example",
                 "tools":[{"type":"function","name":"test","description":"example"}]}
                """;
            var request = JsonNode.Parse(masked)!.AsObject();
            foreach (string id in new[] { "first", "second" })
            {
                var received = await s.CreateAsync(request.ToJsonString());
                Require(received["instructions"]!.ToString() == "masked" &&
                    received["tools"]![0]!["description"]!.ToString() == "masked", "unprotected settings");
                await s.CompleteAsync(id);
                request["previous_response_id"] = id;
            }
            request["instructions"] = "different";
            await s.RejectAsync(request.ToJsonString());
        });
        foreach (var invalid in new[]
        {
            """{"type":"response.create","model":"synthetic","previous_response_id":"other-connection"}""",
            """{"type":"response.create","model":"synthetic","conversation":"saved"}""",
            """{"type":"response.create","model":"synthetic","prompt":{"id":"saved"}}""",
            """{"type":"response.create","model":"synthetic","background":true}""",
            """{"type":"response.create","model":"synthetic","stream_id":"parallel"}""",
            """{"type":"response.create","model":"synthetic","store":false,"store":true}""",
            """{"type":"response.create","model":"synthetic","input":[{"id":"a","id":"b"}]}""",
            """{"type":"response.create","model":"synthetic","generate":"false"}""",
            """{"type":"response.interrupt","response_id":"unknown"}""", "[1]", "{"
        })
            await CheckAsync(s => s.RejectAsync(invalid));

        foreach (var change in new[] { "model", "tools", "service_tier", "previous_response_id", "subject", "mask" })
        {
            await CheckAsync(async s =>
            {
                await s.CreateAsync(Create);
                await s.CompleteAsync("first");
                var follow = new JsonObject { ["type"] = "response.create", ["model"] = "synthetic",
                    ["previous_response_id"] = "first", ["input"] = "new" };
                if (change == "subject") s.Guard.Subject = "changed";
                else if (change == "mask") s.Guard.Fail = true;
                else if (change == "tools") follow[change] = new JsonArray();
                else follow[change] = "changed";
                await s.RejectAsync(follow.ToJsonString(), change == "subject" ? 401 : 400);
            });
        }

        foreach (var failed in new[]
        {
            """{"type":"error","status":400,"error":{"code":"previous_response_not_found"}}""",
            """{"type":"response.failed","response":{"id":"sample"}}""",
            """{"type":"response.incomplete","response":{"id":"sample"}}"""
        })
            await CheckAsync(async s =>
            {
                await s.CreateAsync(Create);
                await s.EventAsync(failed);
                await s.EndedAsync();
                Require(s.Guard.Disposed == 1, "failed turn did not release its reservation");
            });

        await CheckAsync(async s =>
        {
            await s.CreateAsync(Create);
            await s.RejectAsync(Create);
        });
        await CheckAsync(async s =>
        {
            await s.CreateAsync(Create);
            await s.EventAsync("""{"type":"response.created","response":{"id":"active"}}""");
            await s.RejectAsync("""{"type":"response.interrupt","response_id":"foreign","mode":"discard_partial_items"}""");
        });
        foreach (var terminalFirst in new[] { true, false })
            await CheckAsync(s => InterruptAsync(s, terminalFirst));

        await CheckAsync(async s =>
        {
            await s.CreateAsync(Create);
            await s.Upstream.CloseOutputAsync(WebSocketCloseStatus.NormalClosure, "synthetic", s.Token);
            var error = await s.ReadAsync(s.Client);
            Require(error["type"]!.ToString() == "error", "missing disconnect error");
            await s.Done;
            Require(s.Guard.Disposed == 1, "aborted turn leaked");
        });
        await CheckAsync(async s =>
        {
            await s.CreateAsync(Create);
            await s.Client.CloseOutputAsync(WebSocketCloseStatus.NormalClosure, null, s.Token);
            await s.EndedAsync();
            Require(s.Guard.Disposed == 1, "cancelled turn leaked");
        });
        await CheckAsync(async s =>
        {
            await s.EndedAsync();
            Require(s.Guard.Disposed == 0, "idle connection created a turn");
        }, TimeSpan.FromMilliseconds(100));

        Console.WriteLine("Responses warmup, three incremental generations, tool output, isolation, guard, failures and interrupts");
    }

    private static async Task ContinueAsync(Session s)
    {
        var warmup = await s.CreateAsync("""{"type":"response.create","model":"synthetic","generate":false,"input":[]}""");
        Require(!warmup["generate"]!.GetValue<bool>(), "warmup became a generation");
        await s.CompleteAsync("warm");
        var first = await s.CreateAsync("""{"type":"response.create","model":"synthetic","previous_response_id":"warm","input":[]}""");
        Require(first["input"]!.AsArray().Count == 0, "unexpected replay");
        await s.EventAsync("""{"type":"response.output_item.done","item":{"type":"function_call","call_id":"call_1"}}""");
        await s.CompleteAsync("one");
        const string result = """
            {"type":"response.create","model":"synthetic","previous_response_id":"one",
             "input":[{"type":"function_call_output","call_id":"call_1","output":"synthetic"}]}
            """;
        var second = await s.CreateAsync(result);
        Require(JsonNode.DeepEquals(second["input"], JsonNode.Parse(result)!["input"]), "tool result changed");
        await s.CompleteAsync("two");
        var third = await s.CreateAsync("""{"type":"response.create","model":"synthetic","previous_response_id":"two","input":"sample"}""");
        Require(third["input"]!.ToString() == "masked", "unprotected input reached upstream");
        await s.EventAsync("""{"type":"response.output_text.delta","delta":"ok"}""");
        await s.CompleteAsync("three");
        await s.RejectAsync(result);
        Require(s.Guard.Warmups.SequenceEqual(new[] { true, false, false, false }) &&
            s.Guard.Disposed == 4 && s.Guard.Usage == 4, "guard or accounting count changed");
    }

    private static async Task InterruptAsync(Session s, bool terminalFirst)
    {
        await s.CreateAsync(Create);
        await s.EventAsync("""{"type":"response.created","response":{"id":"active"}}""");
        const string interrupt = """{"type":"response.interrupt","response_id":"active","mode":"discard_partial_items"}""";
        await s.SendAsync(s.Client, interrupt);
        Require(JsonNode.DeepEquals(await s.ReadAsync(s.Upstream), JsonNode.Parse(interrupt)), "interrupt lost");
        const string ack = """{"type":"response.interrupt.accepted","response_id":"active"}""";
        const string terminal = """{"type":"response.incomplete","response":{"id":"active","incomplete_details":{"reason":"interrupted"}}}""";
        await s.EventAsync(terminalFirst ? terminal : ack);
        await s.EventAsync(terminalFirst ? ack : terminal);
        await s.EndedAsync();
    }

    private static async Task CheckAsync(Func<Session, Task> exercise, TimeSpan? idle = null)
    {
        var down = SocketMessagesTests.Pair();
        var up = SocketMessagesTests.Pair();
        using var client = down.Client;
        using var inbound = down.Server;
        using var outbound = up.Client;
        using var upstream = up.Server;
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var guard = new SyntheticGuard();
        var limits = RelayLimits.Default with { Idle = idle ?? TimeSpan.FromSeconds(4) };
        var done = ResponsesSession.RunAsync(inbound, outbound, guard.Subject,
            DateTimeOffset.UtcNow.AddMinutes(1), guard, deadline.Token, limits);
        await exercise(new Session(client, upstream, guard, done, deadline.Token)).WaitAsync(deadline.Token);
        await done.WaitAsync(deadline.Token);
    }

    private sealed record Session(WebSocket Client, WebSocket Upstream, SyntheticGuard Guard, Task Done, CancellationToken Token)
    {
        public Task SendAsync(WebSocket socket, string message) =>
            SocketMessages.SendAsync(socket, Encoding.UTF8.GetBytes(message), RelayLimits.Default, Token);

        public async Task<JsonObject> ReadAsync(WebSocket socket) =>
            ResponseRequest.Parse(await SocketMessages.ReadAsync(socket, RelayLimits.Default, Token)
                ?? throw new InvalidOperationException("early close"));

        public async Task<JsonObject> CreateAsync(string body)
        {
            await SendAsync(Client, body);
            var forwarded = await ReadAsync(Upstream);
            Require(!forwarded["store"]!.GetValue<bool>() && !forwarded.ContainsKey("stream"), "persistence or transport mismatch");
            Require(JsonNode.DeepEquals(forwarded["previous_response_id"], JsonNode.Parse(body)!["previous_response_id"]), "wrong prior response");
            return forwarded;
        }

        public async Task EventAsync(string body)
        {
            await SendAsync(Upstream, body);
            var original = Encoding.UTF8.GetBytes(body);
            var received = await SocketMessages.ReadAsync(Client, RelayLimits.Default, Token);
            Require(received != null && received.Value.Span.SequenceEqual(original), "event bytes or order changed");
        }

        public Task CompleteAsync(string id) => EventAsync(
            $$$"""{"type":"response.completed","response":{"id":"{{{id}}}","usage":{"total_tokens":4},"status":"completed"}}""");

        public async Task RejectAsync(string request, int expectedStatus = 400)
        {
            await SendAsync(Client, request);
            var message = await ReadAsync(Client);
            Require(message["type"]!.ToString() == "error" && message["status"]!.GetValue<int>() == expectedStatus,
                $"expected status {expectedStatus}");
            await EndedAsync();
        }

        public async Task EndedAsync()
        {
            await Done;
            Require(await SocketMessages.ReadAsync(Upstream, RelayLimits.Default, Token) == null, "unexpected resend or rejected input forwarded");
        }
    }

    private sealed class SyntheticGuard : IResponseGuard, IProtectedTurn
    {
        public string Subject { get; set; } = "synthetic-subject";
        public bool Fail;
        public int Usage, Disposed;
        public List<bool> Warmups { get; } = [];

        public ValueTask<IProtectedTurn> AuthorizeAndMaskAsync(JsonObject request, bool warmup, CancellationToken token)
        {
            Warmups.Add(warmup);
            if (Fail) throw new RelayRejection("mask_unavailable");
            if (request["input"]?.ToString() == "sample") request["input"] = "masked";
            if (request["instructions"]?.ToString() == "example") request["instructions"] = "masked";
            if (request["tools"] is JsonArray tools && tools.Count > 0)
                tools[0]!["description"] = "masked";
            return ValueTask.FromResult<IProtectedTurn>(this);
        }

        public ValueTask ObserveAsync(JsonObject message, CancellationToken token)
        {
            if (message["response"]?["usage"] != null) Usage++;
            return ValueTask.CompletedTask;
        }

        public ValueTask DisposeAsync()
        {
            Disposed++;
            return ValueTask.CompletedTask;
        }
    }

    private static void Require(bool value, string reason)
    {
        if (!value) throw new InvalidOperationException(reason);
    }
}
