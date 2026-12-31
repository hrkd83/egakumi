using System.Net;
using Microsoft.AspNetCore.Http.Features;
using Microsoft.Extensions.Logging.Console;
using Yarp.ReverseProxy.Forwarder;

const string ingressProofHeader = "X-Core-L7-Ingress";
var settings = RelaySettings.FromEnvironment();
var builder = WebApplication.CreateBuilder(args);
builder.WebHost.ConfigureKestrel(server =>
{
    server.ListenAnyIP(8080);
    // The existing WAF and APIM body rules govern API request limits.
    server.Limits.MaxRequestBodySize = null;
    server.AddServerHeader = false;
});
builder.Logging.ClearProviders();
builder.Logging.AddJsonConsole();
builder.Logging.AddFilter((category, level) => category == "GatewayAudit" && level >= LogLevel.Information);
builder.Services.Configure<ConsoleLoggerOptions>(options => options.QueueFullMode = ConsoleLoggerQueueFullMode.DropWrite);
builder.Services.AddHttpForwarder();
builder.Services.AddSingleton(settings);
builder.Services.AddSingleton<AuditPublisher>();
builder.Services.AddSingleton<IAuditQueue>(services => services.GetRequiredService<AuditPublisher>());
builder.Services.AddHostedService(services => services.GetRequiredService<AuditPublisher>());
var app = builder.Build();
var audit = app.Services.GetRequiredService<IAuditQueue>();
var bodySlots = new SemaphoreSlim(4096);

using var client = new HttpMessageInvoker(new SocketsHttpHandler
{
    UseProxy = false,
    AllowAutoRedirect = false,
    AutomaticDecompression = DecompressionMethods.None,
    UseCookies = false,
    ActivityHeadersPropagator = null,
    ConnectTimeout = TimeSpan.FromSeconds(10),
});
// This is an inactivity interval. There is no total request duration at this relay.
var requestConfig = new ForwarderRequestConfig
{
    Version = HttpVersion.Version11,
    VersionPolicy = HttpVersionPolicy.RequestVersionExact,
    ActivityTimeout = TimeSpan.FromSeconds(300),
};

app.UseWebSockets();
app.MapGet("/__egakumi_audit_health", (HttpContext context) =>
    context.Request.Headers.ContainsKey(ingressProofHeader) ? Results.NotFound() : Results.Ok());
app.MapGet("/__egakumi_audit_downstream_health", async (HttpContext context) =>
{
    // App Gateway stamps this header on public API requests. Downstream health is a private smoke check.
    if (context.Request.Headers.ContainsKey(ingressProofHeader))
        return Results.NotFound();
    using var deadline = CancellationTokenSource.CreateLinkedTokenSource(context.RequestAborted);
    deadline.CancelAfter(TimeSpan.FromSeconds(2));
    using var request = new HttpRequestMessage(HttpMethod.Get,
        settings.ApimOrigin + "/status-0123456789abcdef");
    try
    {
        using var response = await client.SendAsync(request, deadline.Token);
        return response.StatusCode == HttpStatusCode.OK ? Results.Ok() : Results.StatusCode(503);
    }
    catch (Exception error) when (error is HttpRequestException or OperationCanceledException)
    {
        return Results.StatusCode(503);
    }
});
var relay = new RelayEndpoint(settings, client, requestConfig, audit, bodySlots,
    app.Services.GetRequiredService<ILoggerFactory>().CreateLogger("GatewayAudit"), app.Lifetime.ApplicationStopping);
app.Map("/{**path}", relay.ForwardAsync);

await app.RunAsync();

internal sealed class RelayEndpoint(RelaySettings settings, HttpMessageInvoker client,
    ForwarderRequestConfig requestConfig, IAuditQueue audit, SemaphoreSlim bodySlots, ILogger logger,
    CancellationToken hostStopping)
{
    private const string auditIdHeader = "X-Gateway-Audit-Id";
    private readonly ApimRequestTransformer apimTransformer = new();
    private readonly ApimRequestTransformer responsesTransformer = new(responsesWebSocket: true);

    public async Task ForwardAsync(HttpContext context, IHttpForwarder forwarder)
    {
        var auditId = Guid.NewGuid().ToString("N");
        var traceId = CorrelationId(context.Request.Headers, "x-appgw-trace-id");
        context.Request.Headers[auditIdHeader] = auditId;
        context.Response.OnStarting(() =>
        {
            context.Response.Headers.Remove(auditIdHeader);
            return Task.CompletedTask;
        });

        var requestBody = context.Request.Body;
        var responseBody = context.Response.Body;
        var webSocket = context.WebSockets.IsWebSocketRequest;
        var bodyExclusion = AuditBodyPolicy.Exclusion(context.Request.Path, webSocket);
        var hasRequestBody = context.Features.Get<IHttpRequestBodyDetectionFeature>()?.CanHaveBody == true;
        var error = ForwarderError.Request;
        int? ResponseStatus() => error == ForwarderError.None || context.Response.HasStarted || context.Response.StatusCode != 200
            ? context.Response.StatusCode : null;
        var request = new BodyObservation(audit, bodySlots, auditId, "request", traceId,
            context.Request.ContentType, context.Request.Headers.ContentEncoding.ToString(),
            context.Request.ContentLength,
            bodyExcluded: bodyExclusion ?? (hasRequestBody ? null : "no_body"),
            requestHints: RequestHints.From(context.Request, webSocket));
        var response = new BodyObservation(audit, bodySlots, auditId, "response", traceId,
            () => (context.Response.ContentType, context.Response.Headers.ContentEncoding.ToString()),
            () => (ResponseStatus(), CorrelationId(context.Response.Headers, "apim-request-id")),
            bodyExclusion);
        var upgrade = context.Features.Get<IHttpUpgradeFeature>();
        ResponsesSocketAudit? socket = null;
        try
        {
            if (context.Request.Path.StartsWithSegments(ApimRequestTransformer.ResponsesSocketPath))
            {
                context.Response.StatusCode = StatusCodes.Status404NotFound;
                return;
            }
            if (webSocket && ApimRequestTransformer.IsResponsesUpgrade(context.Request, upgrade))
            {
                if (!settings.ResponsesWebSocketEnabled)
                {
                    // Keep a disabled upgrade off the ordinary APIM route. Codex retries over HTTP/SSE.
                    request.FinishWithoutBody();
                    context.Response.StatusCode = StatusCodes.Status426UpgradeRequired;
                    context.Response.ContentLength = 0;
                    error = ForwarderError.None;
                    return;
                }
                socket = new ResponsesSocketAudit(upgrade!, audit, bodySlots, auditId, traceId,
                    () => CorrelationId(context.Response.Headers, "apim-request-id"));
                context.Features.Set<IHttpUpgradeFeature>(socket);
            }
            if (webSocket || !hasRequestBody)
                request.FinishWithoutBody();
            else
                context.Request.Body = new ObservedStream(requestBody, onRead: request);

            if (!webSocket)
                context.Response.Body = new ObservedStream(responseBody, onWrite: response);

            // Preserve the App Gateway ingress proof for the existing APIM policy. The relay never records it.
            error = await forwarder.SendAsync(context, settings.ApimOrigin, client, requestConfig,
                socket is null ? apimTransformer : responsesTransformer);
        }
        finally
        {
            if (socket is not null)
                context.Features.Set(upgrade);
            var end = socket?.Finish();
            var cancelled = context.RequestAborted.IsCancellationRequested;
            request.FinishRequest(cancelled);
            response.FinishResponse(context.Response.ContentLength, error == ForwarderError.None, cancelled,
                HttpMethods.IsHead(context.Request.Method));
            context.Request.Body = requestBody;
            context.Response.Body = responseBody;
            if (socket?.InterruptedAuditId is { } interrupted)
                logger.LogInformation("responses_ws_interrupted {AppGatewayTraceId} {ConnectionId} {AuditId} " +
                    "{RequestCapture} {ResponseCapture}", traceId, auditId, interrupted,
                    socket.RequestCapture, socket.ResponseCapture);
            if (end is { } close)
                logger.LogInformation("responses_ws_end {AppGatewayTraceId} {ConnectionId} {FirstCloseFrom} " +
                    "{CloseCode} {ForwarderError} {RequestAborted} {HostStopping}",
                    traceId, auditId, close.From, close.Code, error, cancelled, hostStopping.IsCancellationRequested);
        }
    }

    private static string? CorrelationId(IHeaderDictionary headers, string name)
    {
        if (!headers.TryGetValue(name, out var value) || value.Count != 1 || value[0]?.Length > 64)
            return null;
        return Guid.TryParse(value[0], out var id) && id != Guid.Empty ? id.ToString("D") : null;
    }
}

internal sealed class ApimRequestTransformer(bool responsesWebSocket = false) : HttpTransformer
{
    public const string ResponsesSocketPath = "/internal/responses-ws";
    internal const string UpgradeMarker = "X-Core-Responses-Upgrade";

    public static bool IsResponsesUpgrade(HttpRequest request, IHttpUpgradeFeature? upgrade)
    {
        // Require the public path before AND after Kestrel's decoding and normalization.
        const string path = RequestHints.ResponsesPath;
        var raw = request.HttpContext.Features.Get<IHttpRequestFeature>()?.RawTarget;
        return request.Method == HttpMethods.Get && HttpProtocol.IsHttp11(request.Protocol) &&
            upgrade?.IsUpgradableRequest == true && !request.PathBase.HasValue && request.Path.Value == path &&
            (raw == path || raw?.StartsWith(path + "?", StringComparison.Ordinal) == true) &&
            string.Equals(request.Headers.Upgrade, "websocket", StringComparison.OrdinalIgnoreCase);
    }

    public override async ValueTask TransformRequestAsync(HttpContext context, HttpRequestMessage request,
        string destinationPrefix, CancellationToken cancellationToken)
    {
        await base.TransformRequestAsync(context, request, destinationPrefix, cancellationToken);
        // The ACA ingress Host is for routing to this service. APIM gets the configured origin Host/SNI.
        // Preserve the forwarding headers already set by App Gateway and the ACA ingress.
        request.Headers.Host = null;
        // Only APIM may construct the identity and masking decision sent to the PII service.
        request.Headers.Remove("X-Core-Pii-Key");
        request.Headers.Remove("X-Core-Pii-Caller");
        request.Headers.Remove("X-Core-Pii-Mask");
        request.Headers.Remove("X-Core-Pii-Expires");
        request.Headers.Remove(UpgradeMarker);
        if (responsesWebSocket)
        {
            request.RequestUri = new Uri(destinationPrefix + ResponsesSocketPath + context.Request.QueryString.ToUriComponent());
            request.Headers.Add(UpgradeMarker, "1");
            // The audit copy observes RFC 6455 text messages without negotiated extensions.
            request.Headers.Remove("Sec-WebSocket-Extensions");
        }
    }
}

// Untrusted hints for storage format selection only. Neither field establishes identity or access.
internal readonly record struct RequestHints(string? OperationId, bool? CodexClient)
{
    internal const string ResponsesPath = "/models/openai/v1/responses";

    public static RequestHints From(HttpRequest request, bool webSocket)
    {
        if (webSocket || request.Method != HttpMethods.Post || request.PathBase.HasValue ||
            request.Path.Value != ResponsesPath)
            return default;
        // Kestrel may have decoded or normalized a different path into the canonical path.
        var raw = request.HttpContext.Features.Get<IHttpRequestFeature>()?.RawTarget;
        if (!string.IsNullOrEmpty(raw) && raw != ResponsesPath &&
            !raw.StartsWith(ResponsesPath + "?", StringComparison.Ordinal))
            return default;

        var agents = request.Headers.UserAgent;
        var codex = agents.Count == 1 && agents[0] is string value && IsCodexProduct(value);
        return new("responses-create", codex ? true : null);
    }

    private static bool IsCodexProduct(string value)
    {
        // Codex sends the originator/version first, followed by platform and terminal details.
        var slash = value.IndexOf('/');
        return slash > 0 && slash + 1 < value.Length && char.IsAsciiDigit(value[slash + 1]) &&
            !value.Contains(',') &&
            value.AsSpan(0, slash) is "codex_cli_rs" or "codex-tui" or "codex_vscode" or "Codex Desktop";
    }
}

internal static class AuditBodyPolicy
{
    private static readonly PathString CredentialPrefix = new("/auth/connections");

    public static string? Exclusion(PathString path, bool webSocket)
    {
        if (webSocket)
            return "websocket_handshake";
        if (path.StartsWithSegments(CredentialPrefix, StringComparison.OrdinalIgnoreCase) ||
            (path.Value is { } value && value.Contains('%') &&
             new PathString(Uri.UnescapeDataString(value)).StartsWithSegments(CredentialPrefix, StringComparison.OrdinalIgnoreCase)))
            return "credential_flow";
        return null;
    }
}

internal sealed record RelaySettings(string ApimOrigin, string EventHubNamespace, string EventHubName,
    string ManagedIdentityClientId, bool ResponsesWebSocketEnabled = false)
{
    public static RelaySettings FromEnvironment()
    {
        var apim = DnsName("APIM_GATEWAY_HOST");
        var hub = DnsName("AUDIT_EVENT_HUB_NAMESPACE");
        var name = Environment.GetEnvironmentVariable("AUDIT_EVENT_HUB_NAME");
        var identity = Environment.GetEnvironmentVariable("AUDIT_AZURE_CLIENT_ID");
        if (name is null || name.Length is < 1 or > 50 ||
            name.Any(c => !char.IsAsciiLetterOrDigit(c) && c is not ('-' or '_' or '.')))
            throw new InvalidOperationException("AUDIT_EVENT_HUB_NAME is missing or invalid.");
        if (!Guid.TryParse(identity, out var clientId) || clientId == Guid.Empty)
            throw new InvalidOperationException("AUDIT_AZURE_CLIENT_ID is missing or invalid.");
        var enabled = Environment.GetEnvironmentVariable("RESPONSES_WEBSOCKET_ENABLED");
        return new($"https://{apim}", hub, name, clientId.ToString("D"),
            string.Equals(enabled, "true", StringComparison.OrdinalIgnoreCase));
    }

    private static string DnsName(string key)
    {
        var value = Environment.GetEnvironmentVariable(key);
        if (value is null || value.Length > 253 || !value.Contains('.') || value.EndsWith('.') ||
            Uri.CheckHostName(value) != UriHostNameType.Dns ||
            value.Any(c => !char.IsAsciiLetterOrDigit(c) && c is not ('-' or '.')))
            throw new InvalidOperationException($"{key} must be a DNS hostname.");
        return value;
    }
}
