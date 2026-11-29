using System.Diagnostics;
using System.Net;
using Microsoft.AspNetCore.Http.Features;
using Yarp.ReverseProxy.Forwarder;

const string proofHeader = "X-Probe-Capture-Proof";
const string idHeader = "X-Probe-Request-Id";
var listenUrl = ProbeOrigin("PROBE_LISTEN_URL", "http://127.0.0.1:18080", "0.0.0.0");
var backendUrl = ProbeOrigin("PROBE_BACKEND_URL", "http://127.0.0.1:18081", "audit-probe-backend");
var enabledValue = Environment.GetEnvironmentVariable("PROBE_AUDIT_ENABLED") ?? "true";
if (!bool.TryParse(enabledValue, out var auditEnabled))
{
    throw new ArgumentException("PROBE_AUDIT_ENABLED must be true or false.");
}

var queueCapacity = PositiveInteger("PROBE_QUEUE_CAPACITY", 256);
var activitySeconds = PositiveInteger("PROBE_ACTIVITY_SECONDS", 300);
var builder = WebApplication.CreateBuilder(args);
builder.WebHost.UseUrls(listenUrl);
builder.Logging.ClearProviders();
builder.Services.AddHttpForwarder();
builder.Services.AddSingleton(_ => new AuditCollector(auditEnabled, queueCapacity));
var app = builder.Build();
var audit = app.Services.GetRequiredService<AuditCollector>();

using var client = new HttpMessageInvoker(new SocketsHttpHandler
{
    UseProxy = false,
    AllowAutoRedirect = false,
    AutomaticDecompression = DecompressionMethods.None,
    UseCookies = false,
    ActivityHeadersPropagator = null,
    ConnectTimeout = TimeSpan.FromSeconds(5),
});

var requestConfig = new ForwarderRequestConfig
{
    Version = HttpVersion.Version11,
    VersionPolicy = HttpVersionPolicy.RequestVersionExact,
    ActivityTimeout = TimeSpan.FromSeconds(activitySeconds),
};

var transport = new ProbeTransportMetrics();
app.MapGet("/probe/metrics", () =>
{
    using var process = Process.GetCurrentProcess();
    return Results.Json(new
    {
        capture = audit.Snapshot(),
        transport = transport.Snapshot(),
        runtime = new
        {
            cpuSeconds = process.TotalProcessorTime.TotalSeconds,
            memoryBytes = process.WorkingSet64,
            peakWorkingSetBytes = process.PeakWorkingSet64,
        },
    });
});

app.MapPost("/probe/control", (HttpRequest request) =>
{
    if (!bool.TryParse(request.Query["available"], out var available))
    {
        return Results.BadRequest();
    }

    audit.SetPaused(!available);
    return Results.NoContent();
});

app.MapGet("/probe/proof/{requestId:guid}", (Guid requestId) =>
{
    var proof = audit.Proof(requestId.ToString("N"));
    return proof is null ? Results.NotFound() : Results.Json(proof);
});

app.Map("/synthetic/{**path}", async (HttpContext context, IHttpForwarder forwarder) =>
{
    var retainProof = bool.TryParse(context.Request.Headers[proofHeader], out var requested) && requested;
    context.Request.Headers.Remove(proofHeader);
    context.Request.Headers.Remove(idHeader);
    var requestId = auditEnabled ? Guid.NewGuid().ToString("N") : null;
    if (retainProof && requestId is not null)
    {
        context.Response.OnStarting(() =>
        {
            context.Response.Headers[idHeader] = requestId;
            return Task.CompletedTask;
        });
    }

    var requestBody = context.Request.Body;
    var responseBody = context.Response.Body;
    var requestLength = context.Request.ContentLength;
    BodyObservation? requestObservation = null;
    BodyObservation? responseObservation = null;
    transport.Start();
    var forwardingCompleted = false;
    try
    {
        if (requestId is not null)
        {
            if (context.Features.Get<IHttpRequestBodyDetectionFeature>()?.CanHaveBody == true)
            {
                var contentType = context.Request.ContentType;
                var contentEncoding = context.Request.Headers.ContentEncoding.ToString();
                requestObservation = new BodyObservation(
                    () => audit.Begin(requestId, "request", contentType, contentEncoding, retainProof),
                    transport, requestLength);
                context.Request.Body = new ObservedStream(requestBody, onRead: requestObservation);
            }

            // YARP copies response headers before the first successful write.
            responseObservation = new BodyObservation(
                () => audit.Begin(requestId, "response", context.Response.ContentType,
                    context.Response.Headers.ContentEncoding.ToString(), retainProof),
                transport);
            context.Response.Body = new ObservedStream(responseBody, onWrite: responseObservation);
        }

        forwardingCompleted = await forwarder.SendAsync(
            context, backendUrl, client, requestConfig, HttpTransformer.Default) == ForwarderError.None;
    }
    finally
    {
        var cancelled = context.RequestAborted.IsCancellationRequested;
        requestObservation?.FinishRequest();
        responseObservation?.FinishResponse(context.Response.ContentLength, forwardingCompleted && !cancelled);
        if (requestObservation is not null)
        {
            context.Request.Body = requestBody;
        }
        if (responseObservation is not null)
        {
            context.Response.Body = responseBody;
        }
        transport.Finish(forwardingCompleted, cancelled);
    }
});

await app.RunAsync();

static string ProbeOrigin(string key, string fallback, string allowedHostname)
{
    var value = Environment.GetEnvironmentVariable(key) ?? fallback;
    if (!Uri.TryCreate(value, UriKind.Absolute, out var address)
        || address.Scheme is not ("http" or "https")
        || (!address.IsLoopback && address.Host != allowedHostname)
        || address.AbsolutePath != "/"
        || address.UserInfo.Length != 0
        || address.Query.Length != 0
        || address.Fragment.Length != 0)
    {
        throw new ArgumentException($"{key} must point to an allowed test origin.");
    }

    return address.GetLeftPart(UriPartial.Authority);
}

static int PositiveInteger(string key, int fallback)
{
    var value = Environment.GetEnvironmentVariable(key);
    if (value is null)
    {
        return fallback;
    }

    return int.TryParse(value, out var parsed) && parsed > 0
        ? parsed
        : throw new ArgumentException($"{key} must be a positive integer.");
}

internal sealed class ProbeTransportMetrics
{
    private long inFlight;
    private long completed;
    private long forwardingFailures;
    private long cancelled;
    private long observerFailures;

    public void Start() => Interlocked.Increment(ref inFlight);

    public void Finish(bool forwarded, bool aborted)
    {
        if (aborted)
        {
            Interlocked.Increment(ref cancelled);
        }
        else if (forwarded)
        {
            Interlocked.Increment(ref completed);
        }
        else
        {
            Interlocked.Increment(ref forwardingFailures);
        }
        Interlocked.Decrement(ref inFlight);
    }

    public void ObserverFailed() => Interlocked.Increment(ref observerFailures);

    public object Snapshot() => new
    {
        inFlight = Interlocked.Read(ref inFlight),
        completed = Interlocked.Read(ref completed),
        forwardingFailures = Interlocked.Read(ref forwardingFailures),
        cancelled = Interlocked.Read(ref cancelled),
        observerFailures = Interlocked.Read(ref observerFailures),
    };
}
