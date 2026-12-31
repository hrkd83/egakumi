using System.Buffers.Binary;
using Microsoft.AspNetCore.Http.Features;

// Only YARP performs the handshake, proxying and close. Observe the HTTP/1.1 upgrade
// stream after success, leaving bytes, frame boundaries, control frames and errors intact.
internal sealed class ResponsesSocketAudit(
    IHttpUpgradeFeature original, IAuditQueue audit, SemaphoreSlim slots,
    string connectionId, string? traceId, Func<string?> apimRequestId) : IHttpUpgradeFeature
{
    private readonly object sync = new();
    private long turnSequence;
    private string? auditId;
    private BodyObservation? request;
    private BodyObservation? response;
    private bool upgraded;
    private FrameReader? client;
    private FrameReader? upstream;
    private bool terminalSeen;
    private (string From, string Code)? firstClose;
    private bool stopped;

    public bool IsUpgradableRequest => original.IsUpgradableRequest;
    public string? InterruptedAuditId { get; private set; }
    public string? RequestCapture { get; private set; }
    public string? ResponseCapture { get; private set; }

    public async Task<Stream> UpgradeAsync()
    {
        var stream = await original.UpgradeAsync();
        upgraded = true;
        // Observe server events before delivering them. The client can send the next
        // response.create immediately upon receiving response.completed.
        client = new FrameReader(this, fromClient: true);
        upstream = new FrameReader(this, fromClient: false);
        return new ObservedStream(stream, onRead: client, beforeWrite: upstream);
    }

    public (string From, string Code)? Finish()
    {
        lock (sync)
        {
            if (!upgraded)
                return null;
            if (auditId is not null)
            {
                if (!terminalSeen)
                    InterruptedAuditId = auditId;
                CloseTurn(terminalSeen ? "ended" : "interrupted");
            }
            var end = firstClose ?? (stopped ? "unknown" : "none", "unobserved");
            stopped = true;
            return end;
        }
    }

    private void EnsureTurn()
    {
        if (auditId is null)
        {
            auditId = Guid.NewGuid().ToString("N");
            var queue = new TurnQueue(audit, connectionId, turnSequence++);
            request = new BodyObservation(queue, slots, auditId, "request", traceId,
                "application/json", "", null, null, new RequestHints("responses-ws", null));
            response = new BodyObservation(queue, slots, auditId, "response", traceId,
                () => ("application/json", ""), () => (StatusCodes.Status101SwitchingProtocols, apimRequestId()), null);
        }
    }

    private BodyObservation BeginMessage(bool fromClient)
    {
        EnsureTurn();
        var body = fromClient ? request! : response!;
        body.BeginSocketMessage();
        return body;
    }

    private void EndMessage(BodyObservation body, bool fromClient)
    {
        var type = body.EndSocketMessage();
        // One active generation per connection. Injections and interrupts belong to that turn.
        if (!fromClient && type is "response.completed" or "response.failed" or "response.incomplete" or
            "response.cancelled" or "response.canceled" or "error")
            terminalSeen = true;
        // An injection can still be arriving when the upstream generation ends.
        // Keep its observation alive until that message ends or the socket closes.
        if (terminalSeen && (fromClient || !client!.MessageInProgress))
            CloseTurn("ended");
    }

    private void CloseTurn(string status, FrameReader? failure = null)
    {
        RequestCapture = request?.FinishSocketMessages(status, client!.PartialDataHeader, failure == client);
        ResponseCapture = response?.FinishSocketMessages(status, upstream!.PartialDataHeader, failure == upstream);
        request = response = null;
        auditId = null;
        terminalSeen = false;
    }

    private void CaptureFailed(FrameReader reader)
    {
        audit.ReportLoss("websocket_capture_incomplete", auditId ?? connectionId);
        CloseTurn(terminalSeen ? "ended" : "unknown", reader);
    }

    private sealed class TurnQueue(IAuditQueue inner, string connectionId, long turn) : IAuditQueue
    {
        public bool TryEnqueue(AuditRecord record) =>
            inner.TryEnqueue(record with { ConnectionId = connectionId, TurnSequence = turn });

        public void ReportLoss(string reason, string? auditId, int recordCount = 1) =>
            inner.ReportLoss(reason, auditId, recordCount);
    }

    // RFC 6455 framing for the audit copy only. Read headers across arbitrary transport
    // reads, decode masked bytes into bounded scratch space, and stream JSON directly to
    // the existing sanitizer. No allocation based on a peer-declared payload length.
    private sealed class FrameReader(ResponsesSocketAudit owner, bool fromClient) : IStreamObservation
    {
        private readonly byte[] header = new byte[14];
        private int used;
        private int needed = 2;
        private ulong remaining;
        private int maskOffset;
        private bool control;
        private bool close;
        private int statusBytes;
        private int status;
        private BodyObservation? message;

        public bool PartialDataHeader => used > 0 && used < needed && (header[0] & 8) == 0;
        public bool MessageInProgress => message is not null || PartialDataHeader;

        public void Accept(ReadOnlySpan<byte> value)
        {
            lock (owner.sync)
            {
                if (owner.stopped)
                    return;
                try
                {
                    ReadFrames(value);
                }
                catch (FormatException)
                {
                    // Resynchronizing inside a frame could capture binary or credential data.
                    owner.stopped = true;
                    owner.CaptureFailed(this);
                }
            }
        }

        private void ReadFrames(ReadOnlySpan<byte> bytes)
        {
            while (!bytes.IsEmpty)
            {
                if (used < needed)
                {
                    var count = Math.Min(bytes.Length, needed - used);
                    bytes[..count].CopyTo(header.AsSpan(used));
                    bytes = bytes[count..];
                    used += count;
                    if (used == count && (header[0] & 15) == 1)
                        owner.EnsureTurn();
                    if (used < needed)
                        return;
                    if (needed == 2)
                    {
                        needed += (header[1] & 127) switch { 126 => 2, 127 => 8, _ => 0 };
                        if (fromClient)
                            needed += 4;
                        if (used < needed)
                            continue;
                    }
                    StartFrame();
                }

                var length = (int)Math.Min(remaining, (ulong)bytes.Length);
                if (!control)
                    CopyPayload(bytes[..length]);
                else if (close)
                    ReadCloseStatus(bytes[..length]);
                bytes = bytes[length..];
                remaining -= (ulong)length;
                if (remaining != 0)
                    return;
                if (close)
                    owner.firstClose ??= (fromClient ? "client" : "upstream", ClassifyClose());
                if (!control && (header[0] & 128) != 0)
                {
                    owner.EndMessage(message!, fromClient);
                    message = null;
                }
                used = 0;
                needed = 2;
            }
        }

        private void StartFrame()
        {
            var opcode = header[0] & 15;
            var final = (header[0] & 128) != 0;
            if ((header[0] & 112) != 0 || ((header[1] & 128) != 0) != fromClient)
                throw new FormatException();
            remaining = (header[1] & 127) switch
            {
                126 => BinaryPrimitives.ReadUInt16BigEndian(header.AsSpan(2)),
                127 => BinaryPrimitives.ReadUInt64BigEndian(header.AsSpan(2)),
                var shortLength => (ulong)shortLength,
            };
            maskOffset = 0;
            control = opcode is 8 or 9 or 10;
            close = opcode == 8;
            if (control)
            {
                if (!final || remaining > 125)
                    throw new FormatException();
                statusBytes = status = 0;
                return;
            }
            if (opcode == 1 && message is null)
                message = owner.BeginMessage(fromClient);
            else if (opcode != 0 || message is null)
                throw new FormatException();
        }

        // Only decode the two-byte status, even across split reads. Never copy a
        // close reason or publish an application-defined value in diagnostics.
        private void ReadCloseStatus(ReadOnlySpan<byte> bytes)
        {
            for (var i = 0; i < bytes.Length && statusBytes < 2; i++, statusBytes++)
            {
                var value = bytes[i];
                if (fromClient)
                    value ^= header[needed - 4 + statusBytes];
                status = (status << 8) | value;
            }
        }

        private string ClassifyClose() => statusBytes switch
        {
            0 => "unspecified",
            1 => "invalid",
            _ => status switch
            {
                >= 1000 and <= 1003 or >= 1007 and <= 1014 => status.ToString(System.Globalization.CultureInfo.InvariantCulture),
                >= 3000 and <= 4999 => "application",
                _ => "other",
            }
        };

        private void CopyPayload(ReadOnlySpan<byte> bytes)
        {
            if (!fromClient)
            {
                message!.Accept(bytes);
                return;
            }
            Span<byte> plain = stackalloc byte[1024];
            while (!bytes.IsEmpty)
            {
                var count = Math.Min(bytes.Length, plain.Length);
                for (var i = 0; i < count; i++)
                    plain[i] = (byte)(bytes[i] ^ header[needed - 4 + ((maskOffset + i) & 3)]);
                maskOffset = (maskOffset + count) & 3;
                message!.Accept(plain[..count]);
                bytes = bytes[count..];
            }
        }
    }
}
