using System.Net;
using System.Net.Http.Headers;
using System.Net.WebSockets;
using System.Text.Json;
using System.Text.Json.Nodes;
using Azure.Core;
using Azure.Identity;
using Microsoft.AspNetCore.WebUtilities;

// The relay has no direct route to Foundry or to the masking service.
// Both internal calls use the same APIM origin and the same unmodified user credential.
internal sealed class ResponsesGateway(Uri apimOrigin, HttpMessageInvoker client,
    Func<CancellationToken, ValueTask<string>> relayToken, IAuditQueue audit, SemaphoreSlim bodySlots,
    ILogger logger, int maxConnections = 4)
{
    private readonly SemaphoreSlim capacity = new(maxConnections, maxConnections);

    public static ResponsesGateway? FromEnvironment(RelaySettings settings, HttpMessageInvoker client,
        IAuditQueue audit, SemaphoreSlim bodySlots, ILogger logger)
    {
        if (Environment.GetEnvironmentVariable("RESPONSES_WEBSOCKETS_ENABLED") != "true") return null;
        if (!Guid.TryParse(Environment.GetEnvironmentVariable("RESPONSES_GATEWAY_APP_ID"), out var appId) ||
            appId == Guid.Empty) throw new InvalidOperationException("Invalid Responses gateway audience.");
        var identity = new ManagedIdentityCredential(ManagedIdentityId.FromUserAssignedClientId(settings.ManagedIdentityClientId));
        var scope = new TokenRequestContext([$"api://{appId:D}/.default"]);
        return new ResponsesGateway(new Uri(settings.ApimOrigin), client,
            async token => (await identity.GetTokenAsync(scope, token)).Token, audit, bodySlots, logger);
    }

    public async Task HandleAsync(HttpContext context, string auditId, string? traceId)
    {
        var headers = context.Request.Headers;
        if (headers.ContainsKey("api-key") || headers.ContainsKey("Ocp-Apim-Subscription-Key") ||
            headers.TryGetValue("X-PII-Masking", out var mask) && (mask.Count != 1 || mask[0] != "true"))
        {
            context.Response.StatusCode = 426;
            return;
        }
        if (!headers.TryGetValue("X-Core-L7-Ingress", out var proof) || proof.Count != 1 ||
            string.IsNullOrWhiteSpace(proof[0]))
        {
            context.Response.StatusCode = 403;
            return;
        }
        if (headers.Authorization.Count != 1 ||
            !AuthenticationHeaderValue.TryParse(headers.Authorization[0], out var auth) ||
            !auth.Scheme.Equals("Bearer", StringComparison.OrdinalIgnoreCase) ||
            !TryExpiry(auth.Parameter, out var expiry))
        {
            context.Response.StatusCode = 401;
            return;
        }
        if (!capacity.Wait(0))
        {
            context.Response.StatusCode = 426;
            return;
        }

        try
        {
            var binding = new ApimConnection(apimOrigin, auth, proof[0]!, traceId, client, relayToken);
            using var upstream = new ClientWebSocket();
            upstream.Options.CollectHttpResponseDetails = true;
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(context.RequestAborted);
            deadline.CancelAfter(TimeSpan.FromSeconds(15));
            try
            {
                await binding.ConnectAsync(upstream, auditId, deadline.Token);
            }
            catch (Exception)
            {
                // Forward client errors without copying private headers, body or token-provider diagnostics.
                int status = (int)upstream.HttpStatusCode;
                context.Response.StatusCode = status is 400 or 401 or 403 or 429 ? status : 426;
                return;
            }
            using var downstream = await context.WebSockets.AcceptWebSocketAsync();
            var guard = new TurnGuard(binding, audit, bodySlots, logger);
            await ResponsesSession.RunAsync(downstream, upstream, binding.Subject, expiry, guard, context.RequestAborted);
        }
        finally { capacity.Release(); }
    }

    // This only bounds the local lifetime. APIM validates signature, audience, identity, scope
    // and expiry before the upgrade and on every request. No user identity is read from this payload.
    private static bool TryExpiry(string? jwt, out DateTimeOffset expires)
    {
        expires = default;
        if (jwt?.Split('.') is not [_, var payload, _]) return false;
        try
        {
            using var doc = JsonDocument.Parse(WebEncoders.Base64UrlDecode(payload),
                new JsonDocumentOptions { AllowDuplicateProperties = false });
            if (doc.RootElement.ValueKind != JsonValueKind.Object || !doc.RootElement.TryGetProperty("exp", out var exp) ||
                exp.ValueKind != JsonValueKind.Number || !exp.TryGetInt64(out var seconds)) return false;
            expires = DateTimeOffset.FromUnixTimeSeconds(seconds);
            return expires > DateTimeOffset.UtcNow;
        }
        catch (Exception e) when (e is FormatException or JsonException or ArgumentException) { return false; }
    }

    private sealed class ApimConnection(Uri origin, AuthenticationHeaderValue auth, string ingress, string? traceId,
        HttpMessageInvoker transport, Func<CancellationToken, ValueTask<string>> getToken)
    {
        // The session only needs an opaque binding. The actual user and rate key are resolved by APIM.
        public string Subject { get; } = Guid.NewGuid().ToString("N");
        public string? TraceId => traceId;

        private async Task StampAsync(Action<string, string> set, string id, CancellationToken token)
        {
            var identity = await getToken(token);
            if (string.IsNullOrWhiteSpace(identity)) throw new RelayRejection("guard_unavailable");
            set("X-Core-Responses-Relay", identity);
            set("Authorization", auth.ToString());
            set("X-Core-L7-Ingress", ingress);
            set("X-Gateway-Audit-Id", id);
            if (traceId != null) set("X-AppGw-Trace-Id", traceId);
        }

        public async Task ConnectAsync(ClientWebSocket socket, string id, CancellationToken token)
        {
            var uri = new UriBuilder(origin) { Scheme = origin.Scheme == "https" ? "wss" : "ws",
                Path = "/internal/responses-ws" };
            await StampAsync(socket.Options.SetRequestHeader, id, token);
            await socket.ConnectAsync(uri.Uri, transport, token);
        }

        public async Task<JsonObject> CheckAsync(JsonObject request, ResponseTurnAudit turn, string id, CancellationToken token)
        {
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(token);
            deadline.CancelAfter(TimeSpan.FromSeconds(180));
            using var post = new HttpRequestMessage(HttpMethod.Post, new Uri(origin, "/internal/responses-guard"));
            await StampAsync(post.Headers.Add, id, deadline.Token);
            post.Headers.Add("X-PII-Masking", "true");
            post.Content = new ByteArrayContent(JsonSerializer.SerializeToUtf8Bytes(request));
            post.Content.Headers.ContentType = new("application/json");
            using var reply = await transport.SendAsync(post, deadline.Token);
            if (reply.StatusCode != HttpStatusCode.OK)
                throw new RelayRejection((int)reply.StatusCode switch
                {
                    400 or 413 or 415 or 422 => "invalid_request",
                    401 => "authorization_expired",
                    403 => "request_forbidden",
                    429 => "rate_limit_exceeded",
                    _ => "guard_unavailable"
                });
            if (reply.Content.Headers.ContentType?.MediaType != "application/json" ||
                !reply.Headers.TryGetValues("X-Core-Responses-Checked", out var ok) || !ok.SequenceEqual(["1"]) ||
                !reply.Headers.TryGetValues("apim-request-id", out var ids) ||
                ids.ToArray() is not [var apimId] || !Guid.TryParse(apimId, out var guid) || guid == Guid.Empty)
                throw new RelayRejection("guard_unavailable");

            await reply.Content.LoadIntoBufferAsync(RelayLimits.Default.MaxBytes, deadline.Token);
            var result = ResponseRequest.Parse(await reply.Content.ReadAsByteArrayAsync(deadline.Token));
            if (result.ContainsKey("previous_response_id") || result["store"]?.GetValueKind() != JsonValueKind.False ||
                !request.Select(p => p.Key).ToHashSet(StringComparer.Ordinal).SetEquals(result.Select(p => p.Key)))
                throw new RelayRejection("guard_unavailable");
            turn.Authorized(apimId);
            return result;
        }
    }

    private sealed class TurnGuard(ApimConnection connection, IAuditQueue queue, SemaphoreSlim slots,
        ILogger auditLogger) : IResponseGuard
    {
        public async ValueTask<IProtectedTurn> AuthorizeAndMaskAsync(JsonObject request, bool warmup, CancellationToken token)
        {
            var id = Guid.NewGuid().ToString("N");
            var turn = new ResponseTurnAudit(queue, slots, connection.Subject, connection.TraceId, id, warmup, auditLogger);
            try
            {
                turn.Request(request);
                ResponseTools.Validate(request);
                // ResponsesSession validated this ID against the last completion. The HTTP
                // guard must never accept a response reference, even for an authorized caller.
                var previous = request["previous_response_id"];
                request.Remove("previous_response_id");
                var masked = await connection.CheckAsync(request, turn, id, token);
                request.Clear();
                foreach (var key in masked.Select(entry => entry.Key).ToArray())
                {
                    var value = masked[key];
                    masked.Remove(key);
                    request.Add(key, value);
                }
                if (previous != null) request.Add("previous_response_id", previous);
                return turn;
            }
            catch (Exception error)
            {
                var rejection = error as RelayRejection ?? new RelayRejection("guard_unavailable");
                turn.Reject(rejection.Status);
                await turn.DisposeAsync();
                if (token.IsCancellationRequested) token.ThrowIfCancellationRequested();
                throw rejection;
            }
        }
    }
}
