using System.IO.Compression;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Http.Features;

await ForwardingTests.RunAsync();
await ResponsesSocketTests.RunAsync();

Check("only the exact Responses POST gets an operation and a recognized leading Codex product hint", () =>
{
    const string path = "/models/openai/v1/responses";
    var request = new DefaultHttpContext().Request;
    request.Method = HttpMethods.Post;
    request.Path = path;
    var feature = request.HttpContext.Features.Get<IHttpRequestFeature>()!;
    feature.RawTarget = path + "?q=synthetic-query";
    var operation = new RequestHints("responses-create", null);
    Equal(operation, RequestHints.From(request, false));
    foreach (var value in new[] { "other/1.0 codex_cli_rs/1.0", "codex_cli_rs-extra/1.0", "Codex Custom/1.0",
                 "codex_cli_rs/", "codex-tui", "codex_vscode/1, other/2" })
    {
        request.Headers.UserAgent = value;
        Equal(operation, RequestHints.From(request, false));
    }
    request.Headers.UserAgent = new[] { "codex_cli_rs/1", "codex-tui/2" };
    Equal(operation, RequestHints.From(request, false));
    foreach (var product in new[] { "codex_cli_rs", "codex-tui", "codex_vscode", "Codex Desktop" })
    {
        request.Headers.UserAgent = product + "/1.2.3 (synthetic-platform) other/1.0";
        Equal(new RequestHints("responses-create", true), RequestHints.From(request, false));
    }
    Equal(default(RequestHints), RequestHints.From(request, true));
    feature.RawTarget = "/models/openai/v1/%72esponses";
    Equal(default(RequestHints), RequestHints.From(request, false));
    feature.RawTarget = path;
    request.PathBase = "/prefix";
    Equal(default(RequestHints), RequestHints.From(request, false));
    request.PathBase = "";
    request.Method = HttpMethods.Get;
    Equal(default(RequestHints), RequestHints.From(request, false));
    request.Method = HttpMethods.Post;
    foreach (var other in new[] { path + "/", path + "/compact", path.ToUpperInvariant(), "/auth/connections" })
    {
        feature.RawTarget = other;
        request.Path = other;
        Equal(default(RequestHints), RequestHints.From(request, false));
    }
});

Check("streamed JSON redacts credentials and preserves business text", () =>
{
    const string signedUrl = "https://example.com/file?sv=2024-11-04&sp=r&" + "sig" + "=synthetic-sig";
    var value = $$"""{"prompt":"業務😊 bearer synthetic-token {{signedUrl}}","client\u005fsecret":{"anything":[1,"synthetic-secret"]},"example":"Bearer","next":"preserved","value":-1.25e-10,"flags":[true,false,null]}""";
    var output = Observe("json", value);
    using var json = JsonDocument.Parse(output);
    var root = json.RootElement;
    Equal("業務😊 bearer [REDACTED] [REDACTED]", root.GetProperty("prompt").GetString());
    Equal("[REDACTED]", root.GetProperty("client_secret").GetString());
    Equal("Bearer", root.GetProperty("example").GetString());
    Equal("preserved", root.GetProperty("next").GetString());
    Equal(-1.25E-10, root.GetProperty("value").GetDouble());
    Equal(false, root.GetProperty("flags")[1].GetBoolean());
});

Check("streamed SSE keeps event framing and redacts multline JSON", () =>
{
    var value = "event: message\r\ndata: {\"prompt\": \"業務\",\r\ndata: \"access_token\":\"synthetic-token\"}\r\n\r\ndata: [DONE]\n\n";
    var output = Observe("sse", value);
    Equal("event: message\r\ndata: {\"prompt\": \"業務\",\r\ndata: \"access_token\":\"[REDACTED]\"}\r\n\r\ndata: [DONE]\n\n", output);
    Equal("data: [custom event]\n\n", Observe("sse", "data: [custom event]\n\n"));
});

Check("text recognizes signed URLs, private keys, and quoted credentials", () =>
{
    const string privateKey = "-----BEGIN" + " PRIVATE KEY-----\nsynthetic-pem-value\n-----END" + " PRIVATE KEY-----";
    var output = Observe("text", $"x password=\"synthetic secret\" {privateKey} /upload?sv=2024-11-04&%73ig=synthetic-sas y");
    foreach (var credential in new[] { "synthetic secret", "synthetic-pem-value", "synthetic-sas" })
        Equal(false, output.Contains(credential, StringComparison.Ordinal));
    Equal(true, output.StartsWith("x password=\"[REDACTED]\"", StringComparison.Ordinal));
    Equal(true, output.EndsWith(" [REDACTED] y", StringComparison.Ordinal));
});

Check("business tokens and signatures survive JSON, SSE and text while credential values are redacted", () =>
{
    // Synthetic JWT shape assembled from independent segments. It cannot authenticate.
    var jwt = string.Join('.', "eyJ" + "hbGciOiJIUzI1NiJ9", "fixture", "fixture_signature");
    const string business = "token=page-2 signature=approved sig=document-seal secret=design-note";
    const string businessUrl = "https://example.com/document?code=approval&signature=verified&token=page-2";
    var longSignature = new string('a', 2500);
    var opaqueFixture = string.Concat("synthetic-", "opaque");
    var input = JsonSerializer.Serialize(new
    {
        token = "page-2",
        signature = longSignature,
        secret = "design-note",
        url = businessUrl,
        text = business,
        nested = new { token = jwt, signature = new { subject = "approved" } },
        access_token = opaqueFixture,
    });
    var output = Observe("json", input);
    using var json = JsonDocument.Parse(output);
    var root = json.RootElement;
    Equal("page-2", root.GetProperty("token").GetString());
    Equal(longSignature, root.GetProperty("signature").GetString());
    Equal("design-note", root.GetProperty("secret").GetString());
    Equal(businessUrl, root.GetProperty("url").GetString());
    Equal(business, root.GetProperty("text").GetString());
    Equal("approved", root.GetProperty("nested").GetProperty("signature").GetProperty("subject").GetString());
    Equal("[REDACTED]", root.GetProperty("nested").GetProperty("token").GetString());
    Equal("[REDACTED]", root.GetProperty("access_token").GetString());
    Equal("event: delta\ndata: " + output + "\n\ndata: [DONE]\n\n",
        Observe("sse", "event: delta\ndata: " + input + "\n\ndata: [DONE]\n\n"));
    Equal(business + " token=[REDACTED]", Observe("text", business + " token=" + jwt));
    Equal("[REDACTED]", Observe("text", "https://example.com/file?token=" + jwt));
    const string summaryUrl = "https://example.com/document?note=append%26access_token%3Dexample";
    Equal(summaryUrl, Observe("text", summaryUrl));
    var sas = "sv=2024-11-04&sp=r&" + "sig" + "=fixture";
    Equal("[REDACTED]", Observe("text", sas));

    var certificate = "-----BEGIN CERTIFICATE-----\nfixture-certificate\n-----END CERTIFICATE-----";
    Equal(certificate, Observe("text", certificate));

    const string offer = "v=0\r\na=ice-ufrag:fixture\r\na=ice-pwd:fixture-ice-password\r\n";
    const string auditedOffer = "v=0\r\na=ice-ufrag:fixture\r\na=ice-pwd:[REDACTED]\r\n";
    using var realtime = JsonDocument.Parse(Observe("json", JsonSerializer.Serialize(new { sdp = offer, voice = "example" })));
    Equal(auditedOffer, realtime.RootElement.GetProperty("sdp").GetString());
    Equal("example", realtime.RootElement.GetProperty("voice").GetString());
    Equal(auditedOffer, Observe("text", offer));

    var (queue, _) = Capture("application/json", input);
    using var archived = new MemoryStream();
    foreach (var record in queue.Records.Where(record => record.Kind == "chunk"))
    {
        using var packet = JsonDocument.Parse(AuditPublisher.CreateMessage(record).EventBody.ToMemory());
        using var gzip = new GZipStream(new MemoryStream(packet.RootElement.GetProperty("bodyGzipBase64").GetBytesFromBase64()),
            CompressionMode.Decompress);
        gzip.CopyTo(archived);
    }
    var eventHubBody = Encoding.UTF8.GetString(archived.ToArray());
    Equal(output, eventHubBody);
    Equal(false, eventHubBody.Contains(jwt, StringComparison.Ordinal) ||
        eventHubBody.Contains(opaqueFixture, StringComparison.Ordinal));
});

Check("malformed JSON and excluded binary are explicit terminal records", () =>
{
    var (json, _) = Capture("application/json", """{"value":1e}""");
    Equal(false, json.Records.Single().Complete);
    Equal("body_sanitization_incomplete", json.Records.Single().Reason);
    var (binary, _) = Capture("application/x-www-form-urlencoded", "synthetic-binary");
    Equal(false, binary.Records.Single().Complete);
    Equal("unsupported_media_type", binary.Records.Single().Reason);
    Equal(null, binary.Records.Single().Body);
    Equal(null, binary.Records.Single().BinarySha256);
});

Check("known binary metadata hashes only complete content without retaining bytes", () =>
{
    const string content = "synthetic-binary";
    var bytes = Encoding.UTF8.GetBytes(content);
    var expected = Convert.ToHexStringLower(SHA256.HashData(bytes));
    foreach (var (mime, format) in new[] { ("image/png", "image/*"), ("audio/wav", "audio/*"),
                 ("application/pdf", "application/pdf"), ("application/octet-stream", "application/octet-stream") })
    {
        var (queue, _) = Capture(mime, content);
        var terminal = queue.Records.Single();
        Equal("binary_body_excluded", terminal.Reason);
        Equal(format, terminal.MediaType);
        Equal(bytes.LongLength, terminal.ObservedBytes);
        Equal(0L, terminal.CapturedBytes);
        Equal(expected, terminal.BinarySha256);
        Equal(null, terminal.Body);
        using var json = JsonDocument.Parse(AuditPublisher.CreateMessage(terminal).EventBody.ToMemory());
        Equal(expected, json.RootElement.GetProperty("binarySha256").GetString());
        Equal(false, json.RootElement.TryGetProperty("bodyGzipBase64", out _));
    }

    var incomplete = new TestQueue(null);
    using var slots = new SemaphoreSlim(1);
    var response = new BodyObservation(incomplete, slots, Guid.NewGuid().ToString("N"), "response", null,
        () => ("application/pdf", ""), () => (200, null), null);
    response.Accept(bytes.AsSpan(0, 4));
    response.Accept(bytes.AsSpan(4));
    response.FinishResponse(bytes.LongLength + 1, false, false, false);
    Equal(null, incomplete.Records.Single().BinarySha256);
    Equal("response_body_incomplete", incomplete.Records.Single().Reason);
});

Check("credential challenge preserves status and excludes session secrets in JSON and SSE", () =>
{
    static string SyntheticHex() => Guid.NewGuid().ToString("N") + Guid.NewGuid().ToString("N");
    var session = "cs2." + SyntheticHex() + "." + SyntheticHex();
    var login = "https://example.com/auth/connections/browser/launch#" + "launch" + "=" + SyntheticHex();
    var credentials = new Dictionary<string, string>
    {
        ["provisionalConnectionSession"] = session,
        ["candidateSession"] = session,
        ["connectionSession"] = session,
        ["pollSecret"] = SyntheticHex(),
        ["loginUrl"] = login,
        ["callbackTicket"] = SyntheticHex(),
        ["launchSecret"] = SyntheticHex(),
        ["X-Core-Call-Ticket"] = SyntheticHex(),
    };
    var value = JsonSerializer.Serialize(new { status = 409, authentication = credentials });
    var text = Observe("json", value);
    using var json = JsonDocument.Parse(text);
    Equal(409, json.RootElement.GetProperty("status").GetInt32());
    foreach (var field in credentials.Keys)
        Equal("[REDACTED]", json.RootElement.GetProperty("authentication").GetProperty(field).GetString());
    var sse = Observe("sse", $"data: {value}\n\n");
    foreach (var credential in credentials.Values)
        Equal(false, text.Contains(credential, StringComparison.Ordinal) || sse.Contains(credential, StringComparison.Ordinal));
    Equal("start session=[REDACTED] [REDACTED] end", Observe("text", $"start session={session} {login} end"));
});

Check("credential flow paths capture only request and response metadata", () =>
{
    foreach (var path in new[] { "/auth/connections", "/auth/connections/", "/auth/connections/browser/login",
                 "/AUTH/CONNECTIONS%2fstatus", "/auth%2fconnections/status" })
        Equal("credential_flow", AuditBodyPolicy.Exclusion(path, false));
    Equal(null, AuditBodyPolicy.Exclusion("/auth/connections-info", false));
    Equal(null, AuditBodyPolicy.Exclusion("/models/chat", false));
    var queue = new TestQueue(null);
    using var slots = new SemaphoreSlim(1);
    var bytes = """{"pollSecret":"synthetic-body"}"""u8.ToArray();
    var observation = new BodyObservation(queue, slots, Guid.NewGuid().ToString("N"), "request", null,
        "application/json", "", bytes.Length, AuditBodyPolicy.Exclusion("/auth/connections/status", false));
    observation.Accept(bytes);
    var terminal = queue.Records.Single();
    Equal("terminal", terminal.Kind);
    Equal("credential_flow", terminal.Reason);
    Equal(bytes.LongLength, terminal.ObservedBytes);
    Equal(null, terminal.Body);
});

Check("body queue saturation preserves piece sequence and kept payload", () =>
{
    var (queue, _) = Capture("text/plain", new string(' ', 32 * 1024) + "tail", rejectSequence: 0);
    Equal("chunk", queue.Records[0].Kind);
    Equal(1L, queue.Records[0].Sequence);
    Equal("terminal", queue.Records[^1].Kind);
    Equal(3L, queue.Records[^1].Sequence);
    Equal(false, queue.Records[^1].Complete);
    Equal("capture_queue_full", queue.Records[^1].Reason);
    Equal("capture_queue_full", queue.Losses.Single());
    Equal(true, queue.Records[1].Body!.AsSpan().EndsWith("tail"u8));
    Equal(32 * 1024L + 4, queue.Records[^1].ObservedBytes);
    Equal(true, queue.Records[^1].CapturedBytes < queue.Records[^1].ObservedBytes);
});

Check("wire packet uses signed-off schema fields and standalone gzip", () =>
{
    var (queue, _) = Capture("application/json", "{}");
    var message = AuditPublisher.CreateMessage(queue.Records[0]);
    using var json = JsonDocument.Parse(message.EventBody.ToMemory());
    var root = json.RootElement;
    Equal(1, root.GetProperty("schemaVersion").GetInt32());
    Equal("chunk", root.GetProperty("kind").GetString());
    Equal(0, root.GetProperty("sequence").GetInt32());
    Equal(true, root.TryGetProperty("observedAt", out _));
    Equal(false, root.TryGetProperty("body", out _));
    using var gzip = new GZipStream(new MemoryStream(root.GetProperty("bodyGzipBase64").GetBytesFromBase64()),
        CompressionMode.Decompress);
    using var reader = new StreamReader(gzip);
    Equal("{}", reader.ReadToEnd());
    Equal(0, message.Properties.Count);
    var terminal = queue.Records[^1] with { Direction = "response", AppGatewayTraceId = Guid.NewGuid().ToString("D") };
    var response = AuditPublisher.CreateMessage(terminal);
    Equal(terminal.AuditId, response.Properties["egakumiAuditId"]);
    Equal(terminal.AppGatewayTraceId, response.Properties["egakumiResponseTrace"]);
});

Check("fixed APIM Host preserves App Gateway proof and forwarding headers", () =>
{
    var context = new DefaultHttpContext();
    context.Request.Host = new HostString("relay.example.com");
    context.Request.Headers["X-Core-L7-Ingress"] = "synthetic-proof";
    context.Request.Headers["X-Forwarded-For"] = "192.0.2.10";
    context.Request.Headers.Authorization = "Bearer synthetic-token";
    context.Request.Headers[ApimRequestTransformer.UpgradeMarker] = "forged";
    foreach (var field in new[] { "Key", "Caller", "Mask", "Expires" })
        context.Request.Headers["X-Core-Pii-" + field] = "forged";
    using var message = new HttpRequestMessage(HttpMethod.Post, "https://apim.example.com/test");
    new ApimRequestTransformer().TransformRequestAsync(context, message, "https://apim.example.com", CancellationToken.None)
        .AsTask().GetAwaiter().GetResult();
    Equal(null, message.Headers.Host);
    Equal(false, message.Headers.Contains(ApimRequestTransformer.UpgradeMarker));
    foreach (var field in new[] { "Key", "Caller", "Mask", "Expires" })
        Equal(false, message.Headers.Contains("X-Core-Pii-" + field));
    Equal("apim.example.com", message.RequestUri!.Host);
    Equal("synthetic-proof", message.Headers.GetValues("X-Core-L7-Ingress").Single());
    Equal("192.0.2.10", message.Headers.GetValues("X-Forwarded-For").Single());
    Equal("Bearer synthetic-token", message.Headers.Authorization!.ToString());
});

static string Observe(string type, string value)
{
    var text = new StringBuilder();
    var filter = new BodySanitizer(type, part => text.Append(part));
    var bytes = Encoding.UTF8.GetBytes(value);
    for (var i = 0; i < bytes.Length; i++)
        filter.Accept(bytes.AsSpan(i, 1));
    filter.Complete(true);
    return text.ToString();
}

static (TestQueue Queue, BodyObservation Observation) Capture(string type, string content, long? rejectSequence = null)
{
    var queue = new TestQueue(rejectSequence);
    var bytes = Encoding.UTF8.GetBytes(content);
    var observation = new BodyObservation(queue, new SemaphoreSlim(2), "11111111111111111111111111111111",
        "request", null, type, "", bytes.Length, null);
    observation.Accept(bytes);
    observation.FinishRequest(false);
    return (queue, observation);
}

static void Check(string name, Action test)
{
    test();
    Console.WriteLine(name);
}

static void Equal<T>(T expected, T actual)
{
    if (!EqualityComparer<T>.Default.Equals(expected, actual))
        throw new InvalidOperationException($"Expected {expected}. Actual {actual}.");
}

internal sealed class TestQueue(long? rejectSequence) : IAuditQueue
{
    public List<AuditRecord> Records { get; } = [];
    public List<string> Losses { get; } = [];

    public bool TryEnqueue(AuditRecord record)
    {
        if (record.Sequence == rejectSequence)
            return false;
        Records.Add(record);
        return true;
    }

    public void ReportLoss(string reason, string? auditId, int recordCount = 1) => Losses.Add(reason);
}
