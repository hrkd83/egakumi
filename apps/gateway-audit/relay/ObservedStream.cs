internal interface IStreamObservation
{
    void Accept(ReadOnlySpan<byte> value);
    void ReadEnded() { }
}

// The HTTP server owns both underlying streams. The observer only copies bytes read or written.
internal sealed class ObservedStream(
    Stream inner, IStreamObservation? onRead = null, IStreamObservation? onWrite = null,
    IStreamObservation? beforeWrite = null) : Stream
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
        beforeWrite?.Accept(bytes);
        inner.Write(bytes);
        onWrite?.Accept(bytes);
    }

    public override Task WriteAsync(byte[] buffer, int offset, int count, CancellationToken cancellationToken) =>
        WriteAsync(buffer.AsMemory(offset, count), cancellationToken).AsTask();

    public override async ValueTask WriteAsync(ReadOnlyMemory<byte> bytes, CancellationToken cancellationToken = default)
    {
        beforeWrite?.Accept(bytes.Span);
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
