using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;

internal sealed class RelayRejection(string code) : Exception(code)
{
    public string Code { get; } = code;
    public int Status => StatusFor(Code);

    public static int StatusFor(string code) => code switch
    {
        "authorization_expired" => 401,
        "request_forbidden" or "forbidden_reference" or "forbidden_tool" => 403,
        "rate_limit_exceeded" => 429,
        "guard_unavailable" => 503,
        "upstream_disconnected" or "invalid_upstream_event" => 502,
        _ => 400
    };
}

// These contracts deliberately have no default implementation. The host must verify the
// handshake and supply a per-connection guard. A rejected turn must never reach Foundry.
internal interface IResponseGuard
{
    ValueTask<IProtectedTurn> AuthorizeAndMaskAsync(JsonObject request, bool warmup, CancellationToken token);
}

internal interface IProtectedTurn : IAsyncDisposable
{
    string Subject { get; }
    // Called before forwarding each upstream event, including usage and errors.
    // DisposeAsync must release outstanding reservations on every exit path.
    ValueTask ObserveAsync(JsonObject message, CancellationToken token);
}

internal sealed record Continuation(string Id, string Settings, int Images);
internal sealed record RequestTarget(string Model, string? Tier, string? PreviousId, bool Warmup);

internal static class ResponseRequest
{
    private static readonly JsonDocumentOptions Options = new() { AllowDuplicateProperties = false };

    public static JsonObject Parse(ReadOnlyMemory<byte> bytes)
    {
        try
        {
            return JsonNode.Parse(bytes.Span, documentOptions: Options) as JsonObject
                ?? throw new RelayRejection("invalid_event");
        }
        catch (JsonException)
        {
            throw new RelayRejection("invalid_event");
        }
    }

    public static string Required(JsonObject obj, string key)
    {
        if (obj[key] is not JsonValue value || !value.TryGetValue<string>(out var text)
            || string.IsNullOrWhiteSpace(text) || text.Length > 512)
            throw new RelayRejection("invalid_event");
        return text;
    }

    public static RequestTarget Validate(JsonObject request, Continuation? last)
    {
        if (Required(request, "type") != "response.create" || request["stream_id"] != null)
            throw new RelayRejection("unsupported_event");
        var model = Required(request, "model");
        var tier = request["service_tier"] == null ? null : Required(request, "service_tier");
        var previous = request["previous_response_id"] == null ? null : Required(request, "previous_response_id");
        if (previous != null && previous != last?.Id)
            throw new RelayRejection("previous_response_not_found");
        if (request["conversation"] != null || request["prompt"] != null ||
            request["background"] != null && request["background"]!.GetValueKind() != JsonValueKind.False)
            throw new RelayRejection("persistent_state_not_allowed");
        if (request.ContainsKey("generate") &&
            request["generate"]?.GetValueKind() is not (JsonValueKind.True or JsonValueKind.False))
            throw new RelayRejection("invalid_event");

        request["store"] = false;
        request.Remove("stream");
        request.Remove("background");
        return new(model, tier, previous, request["generate"]?.GetValueKind() == JsonValueKind.False);
    }

    // Compare only the effective settings after masking. Retain no tools, instructions or input.
    public static string Settings(JsonObject request)
    {
        var settings = JsonSerializer.SerializeToUtf8Bytes(new
        {
            model = request["model"], tier = request["service_tier"], tools = request["tools"],
            choice = request["tool_choice"], instructions = request["instructions"], reasoning = request["reasoning"],
            parallel = request["parallel_tool_calls"], text = request["text"]
        });
        return Convert.ToHexString(SHA256.HashData(settings));
    }
}
