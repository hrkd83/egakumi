using Microsoft.AspNetCore.Http.Features;
using Yarp.ReverseProxy.Forwarder;

internal sealed class ApimRequestTransformer : HttpTransformer
{
    internal const string ResponsesPath = "/models/openai/v1/responses";
    private static readonly ApimRequestTransformer Ordinary = new();
    private static readonly ApimRequestTransformer Responses = new() { IsResponsesSocket = true };
    internal bool IsResponsesSocket { get; private init; }

    internal static ApimRequestTransformer? Select(HttpContext context, bool responsesEnabled = false)
    {
        var request = context.Request;
        request.Headers.Remove("X-Core-Responses-Relay");
        request.Headers.Remove("X-Core-Responses-Checked");
        var path = request.PathBase.Add(request.Path).Value ?? "";
        if (IsInternal(path))
            return Reject(context, StatusCodes.Status404NotFound);

        var socket = context.WebSockets.IsWebSocketRequest;
        if (!socket && !request.Headers.ContainsKey("Upgrade") &&
            !request.Headers.ContainsKey("Sec-WebSocket-Key") && !HttpMethods.IsConnect(request.Method))
            return Ordinary;

        // Kestrel can already have removed dot segments or decoded escapes in Request.Path.
        var raw = context.Features.Get<IHttpRequestFeature>()?.RawTarget;
        if (request.PathBase.HasValue || raw != path + request.QueryString.Value ||
            path.Contains("//", StringComparison.Ordinal) || path.AsSpan().IndexOfAny('%', '\\', '.') >= 0)
            return Reject(context, StatusCodes.Status400BadRequest);

        // Existing Realtime and Voice Live upgrades retain their own paths, queries and headers.
        if (!request.Path.StartsWithSegments("/models/openai", StringComparison.OrdinalIgnoreCase))
            return Ordinary;

        if (!socket || raw != ResponsesPath || path != ResponsesPath || request.QueryString.HasValue ||
            request.Method != HttpMethods.Get || request.Protocol != HttpProtocol.Http11 ||
            request.ContentLength is > 0 || request.Headers.ContainsKey("Transfer-Encoding") ||
            !string.Equals(request.Headers.Upgrade, "websocket", StringComparison.OrdinalIgnoreCase))
            return Reject(context, StatusCodes.Status400BadRequest);

        // Codex treats 426 as an explicit switch to HTTP for the rest of the session.
        return responsesEnabled ? Responses : Reject(context, StatusCodes.Status426UpgradeRequired);
    }

    private static bool IsInternal(string path)
    {
        // Reserve the internal namespace for every method, including encoded separators and aliases.
        var root = path.AsSpan().TrimStart('/');
        if (root.StartsWith("internal/", StringComparison.OrdinalIgnoreCase) ||
            root.Equals("internal", StringComparison.OrdinalIgnoreCase))
            return true;
        if (!path.Contains('%') && !path.Contains('\\'))
            return false;
        // Kestrel can retain escaped slashes. Bound the work on nested escapes.
        for (var i = 0; path.Contains('%'); i++)
        {
            var decoded = Uri.UnescapeDataString(path);
            if (decoded == path)
                break;
            if (i == 3)
                return true;
            path = decoded;
        }
        return path.Split('/', '\\').Contains("internal", StringComparer.OrdinalIgnoreCase);
    }

    private static ApimRequestTransformer? Reject(HttpContext context, int status)
    {
        context.Response.StatusCode = status;
        context.Response.ContentLength = 0;
        return null;
    }

    public override async ValueTask TransformRequestAsync(HttpContext context, HttpRequestMessage request,
        string destinationPrefix, CancellationToken cancellationToken)
    {
        // Only the frame processor may open the internal socket. Never tunnel a raw client upgrade.
        if (IsResponsesSocket) throw new InvalidOperationException("Responses requires frame processing.");
        await base.TransformRequestAsync(context, request, destinationPrefix, cancellationToken);
        // The ACA ingress Host is for routing to this service. APIM gets the configured origin Host/SNI.
        request.Headers.Host = null;
    }
}
