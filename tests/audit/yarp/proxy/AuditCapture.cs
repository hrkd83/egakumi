using System.IO.Compression;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Threading.Channels;

public sealed class AuditCollector : IAsyncDisposable
{
    private const int ProofLimit = 64;
    private const int BufferLimit = 1024;
    internal const int FragmentSize = 16 * 1024;

    private readonly bool enabled;
    private readonly int queueCapacity;
    private readonly Channel<Fragment> channel;
    private readonly CancellationTokenSource stopping = new();
    private readonly Task receiver;
    private readonly object proofLock = new();
    private readonly Dictionary<string, Dictionary<string, DirectionProof>> proofs = new();
    private readonly Queue<string> proofOrder = new();

    private int activeBuffers;
    private int peakActiveBuffers;
    private int peakQueueDepth;
    private int paused;
    private int receiverBusy;
    private long observedBytes;
    private long capturedBytes;
    private long compressedBytes;
    private long droppedBytes;
    private long queuedFragments;
    private long deliveredFragments;
    private long droppedFragments;
    private long captureStarted;
    private long captureCompleted;
    private long incompleteCaptures;
    private long skippedBodies;
    private long receivedTerminalCount;
    private long droppedTerminals;
    private long redactions;

    public AuditCollector(bool enabled, int queueCapacity = 256)
    {
        this.enabled = enabled;
        this.queueCapacity = queueCapacity;
        channel = Channel.CreateBounded<Fragment>(new BoundedChannelOptions(queueCapacity)
        {
            SingleReader = true,
            FullMode = BoundedChannelFullMode.Wait,
        });
        receiver = ReceiveAsync();
    }

    public AuditCapture? Begin(string requestId, string direction, string? contentType,
        string? contentEncoding = null, bool retainProof = false)
    {
        if (!enabled)
        {
            return null;
        }

        if (!Capturable(contentType, contentEncoding))
        {
            Interlocked.Increment(ref skippedBodies);
            return null;
        }

        Interlocked.Increment(ref captureStarted);
        if (retainProof)
        {
            RegisterProof(requestId, direction);
        }

        return new AuditCapture(this, requestId, direction, retainProof);
    }

    public void SetPaused(bool value) => Volatile.Write(ref paused, value ? 1 : 0);

    public object Snapshot() => new
    {
        observedBytes = Interlocked.Read(ref observedBytes),
        capturedBytes = Interlocked.Read(ref capturedBytes),
        compressedBytes = Interlocked.Read(ref compressedBytes),
        droppedBytes = Interlocked.Read(ref droppedBytes),
        queuedFragments = Interlocked.Read(ref queuedFragments),
        deliveredFragments = Interlocked.Read(ref deliveredFragments),
        droppedFragments = Interlocked.Read(ref droppedFragments),
        redactions = Interlocked.Read(ref redactions),
        captureStarted = Interlocked.Read(ref captureStarted),
        captureCompleted = Interlocked.Read(ref captureCompleted),
        incompleteCaptures = Interlocked.Read(ref incompleteCaptures),
        skippedBodies = Interlocked.Read(ref skippedBodies),
        queueDepth = channel.Reader.Count,
        peakQueueDepth = Volatile.Read(ref peakQueueDepth),
        paused = Volatile.Read(ref paused) != 0,
        receiverBusy = Volatile.Read(ref receiverBusy) != 0,
        activeBuffers = Volatile.Read(ref activeBuffers),
        peakActiveBuffers = Volatile.Read(ref peakActiveBuffers),
        queueCapacity,
        receivedTerminalCount = Interlocked.Read(ref receivedTerminalCount),
        droppedTerminals = Interlocked.Read(ref droppedTerminals),
        proofLimit = ProofLimit,
    };

    public object? Proof(string requestId)
    {
        lock (proofLock)
        {
            return proofs.TryGetValue(requestId, out var directions)
                ? new { requestId, directions = directions.ToDictionary(pair => pair.Key, pair => pair.Value.Snapshot()) }
                : null;
        }
    }

    private static bool Capturable(string? contentType, string? contentEncoding)
    {
        // The fixtures use identity-encoded UTF-8 JSON, SSE and text. Other bodies are counted only.
        if ((!string.IsNullOrEmpty(contentEncoding) &&
                !contentEncoding.Equals("identity", StringComparison.OrdinalIgnoreCase)) ||
            !MediaTypeHeaderValue.TryParse(contentType, out var media) || media.MediaType is not string type ||
            (media.CharSet is string charset && !charset.Trim('"').Equals("utf-8", StringComparison.OrdinalIgnoreCase)))
        {
            return false;
        }

        return type.Equals("text/plain", StringComparison.OrdinalIgnoreCase) ||
            type.Equals("text/event-stream", StringComparison.OrdinalIgnoreCase) ||
            type.Equals("application/json", StringComparison.OrdinalIgnoreCase) ||
            (type.StartsWith("application/", StringComparison.OrdinalIgnoreCase) &&
             type.EndsWith("+json", StringComparison.OrdinalIgnoreCase));
    }

    internal bool ReserveBuffer()
    {
        int count;
        do
        {
            count = Volatile.Read(ref activeBuffers);
            if (count == BufferLimit)
            {
                return false;
            }
        }
        while (Interlocked.CompareExchange(ref activeBuffers, count + 1, count) != count);
        SetPeak(ref peakActiveBuffers, count + 1);
        return true;
    }

    internal void ReleaseBuffer() => Interlocked.Decrement(ref activeBuffers);

    internal void Observe(int count) => Interlocked.Add(ref observedBytes, count);

    internal void Drop(int count, bool fragment = true)
    {
        Interlocked.Add(ref droppedBytes, count);
        if (fragment)
        {
            Interlocked.Increment(ref droppedFragments);
        }
    }

    internal void Send(Fragment fragment)
    {
        if (channel.Writer.TryWrite(fragment))
        {
            if (fragment.Bytes is not null)
            {
                Interlocked.Increment(ref queuedFragments);
            }
            SetPeak(ref peakQueueDepth, channel.Reader.Count);
        }
        else if (fragment.Bytes is byte[] bytes)
        {
            Drop(bytes.Length);
        }
        else
        {
            Interlocked.Increment(ref droppedTerminals);
        }
    }

    internal void Finish(bool complete, int replaced)
    {
        Interlocked.Add(ref redactions, replaced);
        if (complete)
        {
            Interlocked.Increment(ref captureCompleted);
        }
        else
        {
            Interlocked.Increment(ref incompleteCaptures);
        }
    }

    private static void SetPeak(ref int peak, int value)
    {
        int current;
        do
        {
            current = Volatile.Read(ref peak);
            if (current >= value)
            {
                return;
            }
        }
        while (Interlocked.CompareExchange(ref peak, value, current) != current);
    }

    private void RegisterProof(string requestId, string direction)
    {
        lock (proofLock)
        {
            if (!proofs.TryGetValue(requestId, out var directions))
            {
                if (proofOrder.Count == ProofLimit)
                {
                    string expired = proofOrder.Dequeue();
                    foreach (var proof in proofs[expired].Values)
                    {
                        proof.Dispose();
                    }
                    proofs.Remove(expired);
                }

                directions = new();
                proofs.Add(requestId, directions);
                proofOrder.Enqueue(requestId);
            }
            if (!directions.ContainsKey(direction))
            {
                directions.Add(direction, new());
            }
        }
    }

    private async Task ReceiveAsync()
    {
        var cancellation = stopping.Token;
        try
        {
            while (await channel.Reader.WaitToReadAsync(cancellation))
            {
                if (Volatile.Read(ref paused) != 0)
                {
                    await Task.Delay(10, cancellation);
                    continue;
                }

                Volatile.Write(ref receiverBusy, 1);
                try
                {
                    if (channel.Reader.TryRead(out var fragment))
                    {
                        Receive(fragment);
                    }
                }
                finally
                {
                    Volatile.Write(ref receiverBusy, 0);
                }
            }
        }
        catch (OperationCanceledException) when (cancellation.IsCancellationRequested)
        {
        }
    }

    private void Receive(Fragment fragment)
    {
        if (fragment.Bytes is byte[] bytes)
        {
            // Compress on the simulated sink side of the queue, away from the forwarding thread.
            using var compressed = new MemoryStream();
            using (var gzip = new GZipStream(compressed, CompressionLevel.Fastest, leaveOpen: true))
            {
                gzip.Write(bytes);
            }
            Interlocked.Add(ref compressedBytes, compressed.Length);
            Interlocked.Add(ref capturedBytes, bytes.Length);
            Interlocked.Increment(ref deliveredFragments);

            if (fragment.KeepProof)
            {
                // Exercise actual reconstruction from the same compressed bytes the sink received.
                compressed.Position = 0;
                using var gzip = new GZipStream(compressed, CompressionMode.Decompress);
                lock (proofLock)
                {
                    FindProof(fragment)?.Append(fragment.Sequence, gzip);
                }
            }
            return;
        }

        Interlocked.Increment(ref receivedTerminalCount);
        if (fragment.KeepProof)
        {
            lock (proofLock)
            {
                FindProof(fragment)?.Finish(fragment.Sequence, fragment.Completed, fragment.Redactions);
            }
        }
    }

    private DirectionProof? FindProof(Fragment fragment) =>
        proofs.TryGetValue(fragment.RequestId, out var directions) &&
        directions.TryGetValue(fragment.Direction, out var proof) ? proof : null;

    public async ValueTask DisposeAsync()
    {
        channel.Writer.TryComplete();
        await stopping.CancelAsync();
        await receiver;
        stopping.Dispose();
        lock (proofLock)
        {
            foreach (var proof in proofs.Values.SelectMany(direction => direction.Values))
            {
                proof.Dispose();
            }
            proofs.Clear();
        }
    }

    internal sealed record Fragment(string RequestId, string Direction, long Sequence, bool KeepProof,
        byte[]? Bytes, bool Completed = false, int Redactions = 0);

    private sealed class DirectionProof : IDisposable
    {
        private readonly IncrementalHash hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        private long nextSequence;
        private long missingFragments;
        private long receivedFragments;
        private long bytes;
        private bool receivedEndMarker;
        private bool complete;
        private string? sha256;
        private int redactions;

        public void Append(long sequence, Stream contents)
        {
            CheckSequence(sequence);
            receivedFragments++;
            Span<byte> buffer = stackalloc byte[4096];
            int count;
            while ((count = contents.Read(buffer)) > 0)
            {
                hash.AppendData(buffer[..count]);
                bytes += count;
            }
        }

        public void Finish(long sequence, bool completed, int replacements)
        {
            CheckSequence(sequence);
            receivedEndMarker = true;
            complete = completed && missingFragments == 0;
            sha256 = Convert.ToHexStringLower(hash.GetHashAndReset());
            redactions = replacements;
        }

        private void CheckSequence(long sequence)
        {
            missingFragments += Math.Abs(sequence - nextSequence);
            nextSequence = sequence + 1;
        }

        public object Snapshot() => new { sha256, bytes, receivedFragments, missingFragments, receivedEndMarker, complete, redactions };

        public void Dispose() => hash.Dispose();
    }
}

public sealed class AuditCapture
{
    private static ReadOnlySpan<byte> StartMarker => "[[EGAKUMI-PROBE-SECRET]]"u8;
    private static ReadOnlySpan<byte> EndMarker => "[[/EGAKUMI-PROBE-SECRET]]"u8;
    private static ReadOnlySpan<byte> BearerMarker => "Bearer "u8;
    private static readonly int[] StartFallback = BuildFallback(StartMarker);
    private static readonly int[] EndFallback = BuildFallback(EndMarker);
    private static readonly int[] BearerFallback = BuildFallback(BearerMarker);

    private readonly AuditCollector collector;
    private readonly string requestId;
    private readonly string direction;
    private readonly bool keepProof;
    private byte[]? buffer;
    private int used;
    private int match;
    private int redactions;
    private long sequence;
    private bool insideMarker;
    private bool matchingBearer;
    private bool insideBearer;
    private bool bearerValueStarted;
    private bool ended;
    private bool refusedBuffer;

    internal AuditCapture(AuditCollector collector, string requestId, string direction, bool keepProof)
    {
        this.collector = collector;
        this.requestId = requestId;
        this.direction = direction;
        this.keepProof = keepProof;
    }

    public void Accept(ReadOnlySpan<byte> value)
    {
        if (ended || value.IsEmpty)
        {
            return;
        }

        collector.Observe(value.Length);
        if (buffer is null)
        {
            // A direction with a missing initial fragment can't safely resume parsing synthetic markers.
            if (refusedBuffer)
            {
                collector.Drop(value.Length, fragment: false);
                return;
            }
            if (!collector.ReserveBuffer())
            {
                refusedBuffer = true;
                sequence++;
                collector.Drop(value.Length);
                return;
            }
            buffer = new byte[AuditCollector.FragmentSize];
        }

        while (!value.IsEmpty)
        {
            if (!insideMarker && !insideBearer && match == 0)
            {
                int start = value.IndexOfAny((byte)'[', (byte)'B');
                if (start < 0)
                {
                    Append(value);
                    return;
                }
                Append(value[..start]);
                value = value[start..];
            }

            AcceptByte(value[0]);
            value = value[1..];
        }
    }

    public void Complete(bool completed)
    {
        if (ended)
        {
            return;
        }
        ended = true;

        // An unterminated marker still withholds the marked synthetic value.
        if (!insideMarker && !insideBearer && match > 0)
        {
            Append((matchingBearer ? BearerMarker : StartMarker)[..match]);
        }
        Flush();
        if (buffer is not null)
        {
            buffer = null;
            collector.ReleaseBuffer();
        }
        bool fullyObserved = completed && !refusedBuffer;
        collector.Finish(fullyObserved, redactions);
        collector.Send(new(requestId, direction, sequence, keepProof, null, fullyObserved, redactions));
    }

    private void AcceptByte(byte next)
    {
        // Preserve non-secret UTF-8 byte-for-byte as prefixes and values span reads.
        if (insideBearer)
        {
            if (!bearerValueStarted && (next == ' ' || next == '\t'))
            {
                return;
            }
            if (!" \t\r\n\"'<>]},"u8.Contains(next))
            {
                bearerValueStarted = true;
                return;
            }
            insideBearer = false;
        }

        if (!insideMarker && match == 0)
        {
            matchingBearer = next == BearerMarker[0];
        }
        var marker = insideMarker ? EndMarker : matchingBearer ? BearerMarker : StartMarker;
        var fallback = insideMarker ? EndFallback : matchingBearer ? BearerFallback : StartFallback;
        while (match > 0 && next != marker[match])
        {
            int remaining = fallback[match - 1];
            if (!insideMarker)
            {
                Append(marker[..(match - remaining)]);
            }
            match = remaining;
        }

        if (!insideMarker && match == 0)
        {
            matchingBearer = next == BearerMarker[0];
            marker = matchingBearer ? BearerMarker : StartMarker;
        }

        if (marker[match] != next)
        {
            if (!insideMarker)
            {
                Span<byte> single = stackalloc byte[1] { next };
                Append(single);
            }
            return;
        }

        if (++match == marker.Length)
        {
            match = 0;
            if (insideMarker)
            {
                insideMarker = false;
                return;
            }
            if (matchingBearer)
            {
                Append(BearerMarker);
                matchingBearer = false;
                insideBearer = true;
                bearerValueStarted = false;
            }
            else
            {
                insideMarker = true;
            }
            Append("[REDACTED]"u8);
            redactions++;
        }
    }

    private static int[] BuildFallback(ReadOnlySpan<byte> marker)
    {
        var fallback = new int[marker.Length];
        for (int index = 1, length = 0; index < marker.Length; index++)
        {
            while (length > 0 && marker[index] != marker[length])
            {
                length = fallback[length - 1];
            }
            if (marker[index] == marker[length])
            {
                length++;
            }
            fallback[index] = length;
        }
        return fallback;
    }

    private void Append(ReadOnlySpan<byte> value)
    {
        while (!value.IsEmpty)
        {
            int count = Math.Min(value.Length, AuditCollector.FragmentSize - used);
            value[..count].CopyTo(buffer.AsSpan(used));
            used += count;
            value = value[count..];
            if (used == AuditCollector.FragmentSize)
            {
                Flush();
            }
        }
    }

    private void Flush()
    {
        if (used > 0)
        {
            collector.Send(new(requestId, direction, sequence++, keepProof, buffer.AsSpan(0, used).ToArray()));
            used = 0;
        }
    }
}
