using System.Buffers;
using System.Net.WebSockets;
using System.Text.Json;

internal sealed record RelayLimits(int MaxBytes, TimeSpan Idle, TimeSpan Transfer)
{
    // Local acceptance limits only. Size the deployed service against its memory and concurrency budget.
    public static readonly RelayLimits Default = new(32 * 1024 * 1024, TimeSpan.FromMinutes(5), TimeSpan.FromSeconds(30));
}

internal static class SocketMessages
{
    public static async Task<ReadOnlyMemory<byte>?> ReadAsync(WebSocket socket, RelayLimits limits, CancellationToken token)
    {
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(token);
        var message = new ArrayBufferWriter<byte>();
        bool started = false;
        while (true)
        {
            // Allow an empty final fragment at exactly the limit. Never allocate based on a frame header.
            int space = Math.Min(limits.MaxBytes - message.WrittenCount + 1, 16 * 1024);
            var part = await socket.ReceiveAsync(message.GetMemory(space)[..space], deadline.Token);
            if (part.MessageType == WebSocketMessageType.Close) return null;
            if (part.MessageType != WebSocketMessageType.Text)
                throw new RelayRejection("text_required");
            if (part.Count > limits.MaxBytes - message.WrittenCount)
                throw new RelayRejection("message_too_large");
            message.Advance(part.Count);
            if (part.EndOfMessage) return message.WrittenMemory;
            if (!started)
            {
                deadline.CancelAfter(limits.Transfer);
                started = true;
            }
        }
    }

    public static async Task SendAsync(WebSocket socket, ReadOnlyMemory<byte> bytes, RelayLimits limits, CancellationToken token)
    {
        if (bytes.Length > limits.MaxBytes) throw new RelayRejection("message_too_large");
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(token);
        deadline.CancelAfter(limits.Transfer);
        await socket.SendAsync(bytes, WebSocketMessageType.Text, true, deadline.Token);
    }

    public static async Task FinishAsync(WebSocket socket, WebSocketCloseStatus status, string? code = null)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(2));
        try
        {
            if (code != null && socket.State == WebSocketState.Open)
            {
                var bytes = JsonSerializer.SerializeToUtf8Bytes(new
                {
                    type = "error", status = status == WebSocketCloseStatus.InternalServerError ? 502 : RelayRejection.StatusFor(code),
                    error = new { code, message = "Responses WebSocket request could not be completed." }
                });
                await socket.SendAsync(bytes, WebSocketMessageType.Text, true, deadline.Token);
            }
            if (socket.State is WebSocketState.Open or WebSocketState.CloseReceived)
                await socket.CloseOutputAsync(status, null, deadline.Token);
        }
        catch (Exception e) when (e is WebSocketException or OperationCanceledException or IOException)
        {
            socket.Abort();
        }
    }
}
