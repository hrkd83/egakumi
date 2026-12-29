using System.IO.Pipelines;
using System.Net.WebSockets;
using System.Text;
using System.Text.Json;

internal static class SocketMessagesTests
{
    private static readonly RelayLimits Limits = RelayLimits.Default;
    private static readonly RelayLimits ShortTransfer = Limits with { Transfer = TimeSpan.FromMilliseconds(150) };

    public static async Task RunAsync()
    {
        await WithSocketsAsync(FragmentedTextAsync);
        await WithSocketsAsync(RejectBinaryAsync);
        await WithSocketsAsync(RejectOversizeAsync);
        await WithSocketsAsync(StalledReadAsync);
        await WithSocketsAsync(StalledWriteAsync);
        await WithSocketsAsync(CloseDuringMessageAsync);
        await WithSocketsAsync(DisconnectDuringMessageAsync);
        Console.WriteLine("WebSocket fragmentation, size, type, transfer deadlines and close handling");
    }

    private static async Task FragmentedTextAsync(WebSocket client, WebSocket relay, CancellationToken token)
    {
        var bytes = Encoding.UTF8.GetBytes(new string('a', 1024 * 1024) + "🙂終端");
        var limits = Limits with { MaxBytes = bytes.Length };
        var read = SocketMessages.ReadAsync(relay, limits, token);
        // The first frame exceeds 1 MiB and ends halfway through a four-byte UTF-8 character.
        const int cut = 1024 * 1024 + 2;
        await client.SendAsync(bytes.AsMemory(0, cut), WebSocketMessageType.Text, false, token);
        await client.SendAsync(bytes.AsMemory(cut), WebSocketMessageType.Text, false, token);
        await client.SendAsync(ReadOnlyMemory<byte>.Empty, WebSocketMessageType.Text, true, token);
        var result = await read;
        Require(result.HasValue && result.Value.Span.SequenceEqual(bytes), "fragmented text changed at the size limit");

        await SocketMessages.SendAsync(client, "next"u8.ToArray(), limits, token);
        var next = await SocketMessages.ReadAsync(relay, limits, token);
        Require(next.HasValue && next.Value.Span.SequenceEqual("next"u8), "messages were merged");
    }

    private static async Task RejectBinaryAsync(WebSocket client, WebSocket relay, CancellationToken token)
    {
        await client.SendAsync("{}"u8.ToArray().AsMemory(), WebSocketMessageType.Binary, true, token);
        await RejectedAsync(SocketMessages.ReadAsync(relay, Limits, token), "text_required");
        await SocketMessages.FinishAsync(relay, WebSocketCloseStatus.InvalidMessageType, "text_required");
        var error = await SocketMessages.ReadAsync(client, Limits, token);
        using var json = JsonDocument.Parse(error ?? throw new InvalidOperationException("missing error event"));
        var root = json.RootElement;
        Require(root.GetProperty("type").GetString() == "error" && root.GetProperty("status").GetInt32() == 400 &&
            root.GetProperty("error").GetProperty("code").GetString() == "text_required", "wrong error event");
        Require(await SocketMessages.ReadAsync(client, Limits, token) is null &&
            client.CloseStatus == WebSocketCloseStatus.InvalidMessageType, "missing error close");
    }

    private static async Task RejectOversizeAsync(WebSocket client, WebSocket relay, CancellationToken token)
    {
        var limits = Limits with { MaxBytes = 4 };
        await client.SendAsync("1234"u8.ToArray().AsMemory(), WebSocketMessageType.Text, false, token);
        await client.SendAsync("5"u8.ToArray().AsMemory(), WebSocketMessageType.Text, true, token);
        await RejectedAsync(SocketMessages.ReadAsync(relay, limits, token), "message_too_large");
        await RejectedAsync(SocketMessages.SendAsync(relay, "12345"u8.ToArray(), limits, token), "message_too_large");
        await SocketMessages.SendAsync(relay, "1234"u8.ToArray(), limits, token);
        var next = await SocketMessages.ReadAsync(client, limits, token);
        Require(next.HasValue && next.Value.Span.SequenceEqual("1234"u8), "oversized send leaked bytes");
    }

    private static async Task StalledReadAsync(WebSocket client, WebSocket relay, CancellationToken token)
    {
        await client.SendAsync("{"u8.ToArray().AsMemory(), WebSocketMessageType.Text, false, token);
        await TimedOutAsync(SocketMessages.ReadAsync(relay, ShortTransfer, token), token);
    }

    private static async Task StalledWriteAsync(WebSocket client, WebSocket relay, CancellationToken token)
    {
        // No peer reads from the bounded pipe. The send must stop at the transfer deadline.
        await TimedOutAsync(SocketMessages.SendAsync(relay, new byte[128 * 1024], ShortTransfer, token), token);
    }

    private static async Task CloseDuringMessageAsync(WebSocket client, WebSocket relay, CancellationToken token)
    {
        await client.SendAsync("{"u8.ToArray().AsMemory(), WebSocketMessageType.Text, false, token);
        await client.CloseOutputAsync(WebSocketCloseStatus.NormalClosure, null, token);
        Require(await SocketMessages.ReadAsync(relay, Limits, token) is null, "partial message returned on close");
        await SocketMessages.FinishAsync(relay, WebSocketCloseStatus.NormalClosure);
        Require(await SocketMessages.ReadAsync(client, Limits, token) is null &&
            client.CloseStatus == WebSocketCloseStatus.NormalClosure, "close handshake failed");
    }

    private static async Task DisconnectDuringMessageAsync(WebSocket client, WebSocket relay, CancellationToken token)
    {
        await client.SendAsync("{"u8.ToArray().AsMemory(), WebSocketMessageType.Text, false, token);
        var read = SocketMessages.ReadAsync(relay, Limits, token);
        client.Abort();
        try { await read; }
        catch (WebSocketException error) when (error.WebSocketErrorCode == WebSocketError.ConnectionClosedPrematurely)
        {
            return;
        }
        throw new InvalidOperationException("abrupt disconnect treated as a message or clean close");
    }

    private static async Task RejectedAsync(Task operation, string code)
    {
        try { await operation; }
        catch (RelayRejection error) when (error.Code == code) { return; }
        throw new InvalidOperationException($"Expected {code}.");
    }

    private static async Task TimedOutAsync(Task operation, CancellationToken outer)
    {
        try { await operation; }
        catch (OperationCanceledException) when (!outer.IsCancellationRequested) { return; }
        throw new InvalidOperationException("transfer deadline ignored");
    }

    internal static (WebSocket Client, WebSocket Server) Pair()
    {
        var options = new PipeOptions(pauseWriterThreshold: 64 * 1024, resumeWriterThreshold: 32 * 1024);
        var requests = new Pipe(options);
        var responses = new Pipe(options);
        var client = WebSocket.CreateFromStream(new DuplexStream(responses.Reader, requests.Writer),
            false, null, Timeout.InfiniteTimeSpan);
        var server = WebSocket.CreateFromStream(new DuplexStream(requests.Reader, responses.Writer),
            true, null, Timeout.InfiniteTimeSpan);
        return (client, server);
    }

    private static async Task WithSocketsAsync(Func<WebSocket, WebSocket, CancellationToken, Task> check)
    {
        var pair = Pair();
        using var client = pair.Client;
        using var relay = pair.Server;
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        await check(client, relay, deadline.Token).WaitAsync(deadline.Token);
    }

    private static void Require(bool value, string reason)
    {
        if (!value) throw new InvalidOperationException(reason);
    }

    // Use actual WebSocket framing and backpressure without opening network sockets.
    private sealed class DuplexStream(PipeReader input, PipeWriter output) : Stream
    {
        private readonly Stream reader = input.AsStream();
        private readonly Stream writer = output.AsStream();
        public override bool CanRead => true;
        public override bool CanWrite => true;
        public override bool CanSeek => false;
        public override long Length => throw new NotSupportedException();
        public override long Position { get => throw new NotSupportedException(); set => throw new NotSupportedException(); }
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Flush() => writer.Flush();
        public override int Read(byte[] buffer, int offset, int count) => reader.Read(buffer, offset, count);
        public override void Write(byte[] buffer, int offset, int count) => writer.Write(buffer, offset, count);
        public override ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken token = default) =>
            reader.ReadAsync(buffer, token);
        public override ValueTask WriteAsync(ReadOnlyMemory<byte> buffer, CancellationToken token = default) =>
            writer.WriteAsync(buffer, token);
        protected override void Dispose(bool disposing)
        {
            if (disposing) { reader.Dispose(); writer.Dispose(); }
            base.Dispose(disposing);
        }
    }
}
