using System.Diagnostics;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text;

internal sealed class BodyObservation : IStreamObservation
{
    private const int ChunkSize = 16 * 1024;
    private static readonly UTF8Encoding Utf8 = new(false, true);
    private readonly object sync = new();
    private readonly IAuditQueue queue;
    private readonly SemaphoreSlim bodySlots;
    private readonly string auditId;
    private readonly string direction;
    private readonly string? traceId;
    private readonly Func<(string? Type, string Encoding)> bodyType;
    private readonly Func<(int? Status, string? ApimId)> responseMetadata;
    private readonly long? requestLength;
    private readonly RequestHints requestHints;
    private BodySanitizer? sanitizer;
    private IncrementalHash? binaryHash;
    private Encoder? encoder;
    private byte[]? chunk;
    private string? exclusion;
    private string? mediaType;
    private int position;
    private long sequence;
    private long observed;
    private long captured;
    private long lastSentAt;
    private int dropped;
    private bool initialized;
    private bool active;
    private bool finished;
    private bool socketMessages;
    private bool messageOpen;

    public BodyObservation(IAuditQueue queue, SemaphoreSlim slots, string auditId, string direction,
        string? traceId, string? contentType, string contentEncoding, long? requestLength, string? bodyExcluded,
        RequestHints requestHints = default)
        : this(queue, slots, auditId, direction, traceId, () => (contentType, contentEncoding),
            () => (null, null), bodyExcluded)
    {
        this.requestLength = requestLength;
        this.requestHints = requestHints;
    }

    public BodyObservation(IAuditQueue queue, SemaphoreSlim slots, string auditId, string direction,
        string? traceId, Func<(string? Type, string Encoding)> bodyType,
        Func<(int? Status, string? ApimId)> responseMetadata, string? bodyExcluded)
    {
        this.queue = queue;
        bodySlots = slots;
        this.auditId = auditId;
        this.direction = direction;
        this.traceId = traceId;
        this.bodyType = bodyType;
        this.responseMetadata = responseMetadata;
        exclusion = bodyExcluded;
    }

    public void Accept(ReadOnlySpan<byte> value)
    {
        if (value.IsEmpty)
            return;
        lock (sync)
        {
            if (finished)
                return;
            observed += value.Length;
            try
            {
                Initialize();
                sanitizer?.Accept(value);
                binaryHash?.AppendData(value);
                if (mediaType == "sse" && position > 0 &&
                    (lastSentAt == 0 || Stopwatch.GetElapsedTime(lastSentAt) >= TimeSpan.FromSeconds(1)))
                    SendChunk();
            }
            catch (Exception)
            {
                StopCapturing();
            }
            if (requestLength == observed)
                Finish(true, "complete");
        }
    }

    public void ReadEnded()
    {
        lock (sync)
            Finish(requestLength is null || requestLength == observed, "request_body_incomplete");
    }

    // A single producer per direction holds the connection's audit lock for these calls.
    public void BeginSocketMessage()
    {
        var first = !socketMessages;
        socketMessages = true;
        messageOpen = true;
        Accept(first ? "["u8 : ","u8);
    }

    public string EndSocketMessage()
    {
        var type = sanitizer?.TakeEventType() ?? throw new FormatException("Incomplete audit event.");
        messageOpen = false;
        if (position > 0 && (lastSentAt == 0 || Stopwatch.GetElapsedTime(lastSentAt) >= TimeSpan.FromSeconds(1)))
            SendChunk();
        return type;
    }

    public string FinishSocketMessages(string turnStatus, bool partialHeader, bool parseFailure)
    {
        // Close the audit array at a message boundary even when the turn never ended.
        // Never flush an unfinished JSON value: it may contain part of a credential.
        var partial = messageOpen || partialHeader;
        if (socketMessages && !messageOpen)
            Accept("]"u8);
        var reason = turnStatus switch
        {
            _ when parseFailure || turnStatus == "unknown" => "websocket_capture_incomplete",
            "interrupted" => "websocket_disconnected",
            _ => partial ? "websocket_message_incomplete" : "complete"
        };
        return Finish(turnStatus == "ended" && !partial && !parseFailure, reason, turnStatus, partial, parseFailure);
    }

    public void FinishWithoutBody()
    {
        lock (sync)
            Finish(true, "no_body");
    }

    public void FinishRequest(bool cancelled)
    {
        lock (sync)
            Finish(requestLength == observed, cancelled ? "client_disconnected" : "request_body_incomplete");
    }

    public void FinishResponse(long? expectedBytes, bool forwarded, bool cancelled, bool head)
    {
        lock (sync)
        {
            var (status, _) = responseMetadata();
            if (forwarded && (head || status is 204 or 205 or 304 || expectedBytes == 0))
                exclusion ??= "no_body";
            // An early rejection can return a complete fixed-length response before finishing upload.
            var complete = (status == 101 && forwarded) || (!cancelled &&
                (exclusion == "no_body" || (expectedBytes.HasValue ? expectedBytes.Value == observed : forwarded)));
            Finish(complete, cancelled ? "client_disconnected" : "response_body_incomplete");
        }
    }

    private void Initialize()
    {
        if (initialized || exclusion is not null)
            return;
        initialized = true;
        var (type, encoding) = bodyType();
        if (!MediaTypeHeaderValue.TryParse(type, out var media) || media.MediaType is not string mime)
        {
            exclusion = "unsupported_media_type";
            return;
        }
        var textFormat = TextFormat(mime, media.CharSet);
        mediaType = textFormat ?? BinaryFormat(mime);
        if (mediaType is null)
        {
            exclusion = "unsupported_media_type";
            return;
        }
        if (encoding.Length > 0 && !encoding.Equals("identity", StringComparison.OrdinalIgnoreCase))
        {
            exclusion = "unsupported_content_encoding";
            return;
        }
        if (!bodySlots.Wait(0))
        {
            exclusion = "capture_capacity_exhausted";
            return;
        }
        active = true;
        if (textFormat is null)
        {
            exclusion = "binary_body_excluded";
            binaryHash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
            return;
        }
        chunk = new byte[ChunkSize];
        encoder = Utf8.GetEncoder();
        sanitizer = new BodySanitizer(textFormat, WriteText, socketMessages);
    }

    private static string? TextFormat(string mime, string? charset)
    {
        if (charset is not null && !charset.Trim('"').Equals("utf-8", StringComparison.OrdinalIgnoreCase))
            return null;
        if (mime.Equals("application/json", StringComparison.OrdinalIgnoreCase) ||
            (mime.StartsWith("application/", StringComparison.OrdinalIgnoreCase) && mime.EndsWith("+json", StringComparison.OrdinalIgnoreCase)))
            return "json";
        if (mime.Equals("text/event-stream", StringComparison.OrdinalIgnoreCase))
            return "sse";
        return mime.Equals("text/plain", StringComparison.OrdinalIgnoreCase) ? "text" : null;
    }

    private static string? BinaryFormat(string mime) => mime.ToLowerInvariant() switch
    {
        "application/pdf" => "application/pdf",
        "application/octet-stream" => "application/octet-stream",
        _ when mime.StartsWith("image/", StringComparison.OrdinalIgnoreCase) => "image/*",
        _ when mime.StartsWith("audio/", StringComparison.OrdinalIgnoreCase) => "audio/*",
        _ => null,
    };

    private void WriteText(ReadOnlySpan<char> value)
    {
        while (!value.IsEmpty)
        {
            // Reserve room for a complete UTF-8 scalar and any characters buffered by the encoder.
            if (ChunkSize - position < 8)
                SendChunk();
            encoder!.Convert(value, chunk.AsSpan(position), false, out var used, out var written, out _);
            value = value[used..];
            position += written;
        }
    }

    private void SendChunk()
    {
        if (position == 0)
            return;
        var body = chunk!.AsSpan(0, position).ToArray();
        if (queue.TryEnqueue(new("chunk", auditId, direction, sequence++, DateTimeOffset.UtcNow,
                body, MediaType: mediaType)))
            captured += position;
        else
            dropped++;
        position = 0;
        lastSentAt = Stopwatch.GetTimestamp();
    }

    private void StopCapturing()
    {
        exclusion = "body_sanitization_incomplete";
        sanitizer = null;
        encoder = null;
        position = 0;
        ReleaseSlot();
    }

    private void ReleaseSlot()
    {
        chunk = null;
        binaryHash?.Dispose();
        binaryHash = null;
        if (active)
        {
            active = false;
            bodySlots.Release();
        }
    }

    private string Finish(bool complete, string incompleteReason, string? turnStatus = null,
        bool partial = false, bool parseFailure = false)
    {
        if (finished)
            return "unknown";
        finished = true;
        string? binarySha256 = null;
        try
        {
            // Finalize only text verified by the sanitizer. Incomplete input may end inside a credential.
            sanitizer?.Complete(complete || (turnStatus is not null && !messageOpen));
            if (complete && binaryHash is not null)
                binarySha256 = Convert.ToHexStringLower(binaryHash.GetHashAndReset());
            if (encoder is not null)
            {
                if (ChunkSize - position < 8)
                    SendChunk();
                encoder.Convert(ReadOnlySpan<char>.Empty, chunk.AsSpan(position), true,
                    out _, out var written, out _);
                position += written;
                SendChunk();
            }
        }
        catch (Exception)
        {
            StopCapturing();
        }
        finally
        {
            ReleaseSlot();
        }

        var (status, apimId) = responseMetadata();
        var reason = exclusion == "binary_body_excluded" && !complete ? incompleteReason :
            exclusion ?? (dropped > 0 ? "capture_queue_full" : complete ?
                observed == 0 ? "no_body" : "complete" : incompleteReason);
        var fullyCaptured = complete && dropped == 0 && exclusion is (null or "no_body" or "websocket_handshake");
        // These describe the local copy. Event Hubs delivery and Capture continuity
        // are checked independently; neither is known at enqueue time.
        var capture = turnStatus is null ? null :
            dropped > 0 || exclusion is not null || parseFailure ? "failed" :
            partial ? "partial" : socketMessages ? "captured" : "empty";
        if (dropped > 0)
            queue.ReportLoss("capture_queue_full", auditId, dropped);
        if (exclusion is "capture_capacity_exhausted" or "body_sanitization_incomplete" or "unsupported_content_encoding")
            queue.ReportLoss(exclusion, auditId);
        if (!queue.TryEnqueue(new("terminal", auditId, direction, sequence, DateTimeOffset.UtcNow,
                ObservedBytes: observed, CapturedBytes: captured, Complete: fullyCaptured, Reason: reason,
                StatusCode: status, MediaType: mediaType, AppGatewayTraceId: traceId, ApimRequestId: apimId,
                BinarySha256: binarySha256, OperationId: requestHints.OperationId, CodexClient: requestHints.CodexClient,
                TurnStatus: turnStatus, CaptureStatus: capture)))
        {
            queue.ReportLoss("capture_terminal_dropped", auditId);
            return "failed";
        }
        return capture ?? "unknown";
    }
}
