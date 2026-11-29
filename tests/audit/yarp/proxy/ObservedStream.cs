// The HTTP server owns both underlying streams. The observer only copies bytes read or written.
internal sealed class ObservedStream(
    Stream inner, BodyObservation? onRead = null, BodyObservation? onWrite = null) : Stream
{
    public override bool CanRead => inner.CanRead;
    public override bool CanWrite => inner.CanWrite;
    public override bool CanSeek => inner.CanSeek;
    public override long Length => inner.Length;
    public override long Position { get => inner.Position; set => inner.Position = value; }

    public override int Read(byte[] buffer, int offset, int count) => Read(buffer.AsSpan(offset, count));

    public override int Read(Span<byte> buffer)
    {
        var count = inner.Read(buffer);
        ObserveRead(buffer, count);
        return count;
    }

    public override Task<int> ReadAsync(byte[] buffer, int offset, int count, CancellationToken cancellationToken) =>
        ReadAsync(buffer.AsMemory(offset, count), cancellationToken).AsTask();

    public override async ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
    {
        var count = await inner.ReadAsync(buffer, cancellationToken);
        ObserveRead(buffer.Span, count);
        return count;
    }

    public override void Write(byte[] buffer, int offset, int count) => Write(buffer.AsSpan(offset, count));

    public override void Write(ReadOnlySpan<byte> bytes)
    {
        inner.Write(bytes);
        onWrite?.Accept(bytes);
    }

    public override Task WriteAsync(byte[] buffer, int offset, int count, CancellationToken cancellationToken) =>
        WriteAsync(buffer.AsMemory(offset, count), cancellationToken).AsTask();

    public override async ValueTask WriteAsync(ReadOnlyMemory<byte> bytes, CancellationToken cancellationToken = default)
    {
        await inner.WriteAsync(bytes, cancellationToken);
        onWrite?.Accept(bytes.Span);
    }

    public override void Flush() => inner.Flush();
    public override Task FlushAsync(CancellationToken cancellationToken) => inner.FlushAsync(cancellationToken);
    public override long Seek(long offset, SeekOrigin origin) => inner.Seek(offset, origin);
    public override void SetLength(long value) => inner.SetLength(value);

    private void ObserveRead(ReadOnlySpan<byte> buffer, int count)
    {
        if (count > 0)
        {
            onRead?.Accept(buffer[..count]);
        }
        else if (!buffer.IsEmpty)
        {
            // YARP issues zero-width reads for readiness. Only an ordinary zero result is EOF.
            onRead?.ReadEnded();
        }
    }
}

internal sealed class BodyObservation(Func<AuditCapture?> begin, ProbeTransportMetrics transport, long? requestLength = null)
{
    private readonly object sync = new();
    private AuditCapture? capture;
    private bool initialized;
    private bool finished;
    private long observedBytes;

    public void Accept(ReadOnlySpan<byte> bytes)
    {
        if (bytes.IsEmpty)
        {
            return;
        }

        lock (sync)
        {
            if (finished)
            {
                return;
            }
            observedBytes += bytes.Length;
            try
            {
                BeginIfNeeded();
                capture?.Accept(bytes);
                if (requestLength == observedBytes)
                {
                    Finish(true);
                }
            }
            catch (Exception)
            {
                transport.ObserverFailed();
                Finish(false);
            }
        }
    }

    public void ReadEnded()
    {
        lock (sync)
        {
            FinishRequest(requestLength is null || requestLength == observedBytes);
        }
    }

    public void FinishRequest()
    {
        lock (sync)
        {
            FinishRequest(requestLength == observedBytes);
        }
    }

    public void FinishResponse(long? expectedBytes, bool forwarded)
    {
        lock (sync)
        {
            // YARP can return an upload error after successfully copying a fixed-length response.
            var complete = expectedBytes.HasValue ? observedBytes == expectedBytes.Value : forwarded;
            Finish(complete);
        }
    }

    private void BeginIfNeeded()
    {
        if (!initialized)
        {
            initialized = true;
            capture = begin();
        }
    }

    private void FinishRequest(bool complete)
    {
        if (finished)
        {
            return;
        }

        try
        {
            // An early rejection may arrive before the body is read. Record that partial observation too.
            if (!complete || observedBytes != 0)
            {
                BeginIfNeeded();
            }
        }
        catch (Exception)
        {
            transport.ObserverFailed();
            complete = false;
        }
        Finish(complete);
    }

    private void Finish(bool complete)
    {
        if (finished)
        {
            return;
        }
        finished = true;

        try
        {
            capture?.Complete(complete);
        }
        catch (Exception)
        {
            transport.ObserverFailed();
        }
    }
}
