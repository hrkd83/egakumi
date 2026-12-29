using System.Net.WebSockets;
using System.Text.Json;

// Ownership never crosses a downstream connection. There is no response lookup, pool or retry.
internal static class ResponsesSession
{
    public static async Task RunAsync(WebSocket client, WebSocket upstream, string subject,
        DateTimeOffset expiresAt, IResponseGuard guard, CancellationToken token, RelayLimits? limits = null)
    {
        limits ??= RelayLimits.Default;
        using var life = CancellationTokenSource.CreateLinkedTokenSource(token);
        using var activity = CancellationTokenSource.CreateLinkedTokenSource(life.Token);
        // Cancelling ReceiveAsync aborts a .NET WebSocket. Send the close frame first on idle/expiry.
        using var reads = new CancellationTokenSource();
        var status = WebSocketCloseStatus.InternalServerError;
        string? error = "relay_unavailable";
        Task<ReadOnlyMemory<byte>?>? input = null, output = null;
        try
        {
            var remaining = expiresAt - DateTimeOffset.UtcNow;
            if (string.IsNullOrWhiteSpace(subject) || remaining <= TimeSpan.Zero)
                throw new RelayRejection("authorization_expired");
            life.CancelAfter(remaining < TimeSpan.FromHours(1) ? remaining : TimeSpan.FromHours(1));
            activity.CancelAfter(limits.Idle);
            var ct = activity.Token;
            Continuation? last = null;
            input = SocketMessages.ReadAsync(client, limits, reads.Token);
            output = SocketMessages.ReadAsync(upstream, limits, reads.Token);
            while (true)
            {
                // An upstream disconnect or unsolicited event invalidates even an idle chain.
                if (await Task.WhenAny(output, input).WaitAsync(ct) == output)
                {
                    await output;
                    throw new RelayRejection("upstream_disconnected");
                }
                if (await input is not { } bytes) break;
                activity.CancelAfter(limits.Idle);
                var request = ResponseRequest.Parse(bytes);
                var target = ResponseRequest.Validate(request, last);
                await using var turn = await guard.AuthorizeAndMaskAsync(request, target.Warmup, ct);
                if (turn.Subject != subject || expiresAt <= DateTimeOffset.UtcNow)
                    throw new RelayRejection("authorization_expired");
                // A guard may mask input. It must never change the destination or graft on another chain.
                if (ResponseRequest.Validate(request, last) != target)
                    throw new RelayRejection("request_changed");
                ResponseTools.Validate(request);
                var settings = ResponseRequest.Settings(request);
                if (target.PreviousId != null && settings != last?.Settings)
                    throw new RelayRejection("previous_response_not_found");
                int images = ResponseImages.Prepare(request, target.PreviousId == null ? 0 : last!.Images);
                last = null;
                if (output.IsCompleted) throw new RelayRejection("upstream_disconnected");
                await SocketMessages.SendAsync(upstream, JsonSerializer.SerializeToUtf8Bytes(request), limits, ct);

                input = SocketMessages.ReadAsync(client, limits, reads.Token);
                var events = new ResponseEvents();
                while (!events.Finished)
                {
                    if (await Task.WhenAny(input, output).WaitAsync(ct) == input)
                    {
                        if (await input is not { } control)
                        {
                            status = WebSocketCloseStatus.NormalClosure;
                            error = null;
                            return;
                        }
                        var interrupt = events.Interrupt(ResponseRequest.Parse(control));
                        await SocketMessages.SendAsync(upstream, interrupt, limits, ct);
                        input = SocketMessages.ReadAsync(client, limits, reads.Token);
                        continue;
                    }
                    if (await output is not { } data) throw new RelayRejection("upstream_disconnected");
                    activity.CancelAfter(limits.Idle);
                    var message = ResponseRequest.Parse(data);
                    events.Accept(message);
                    await turn.ObserveAsync(message, ct);
                    await SocketMessages.SendAsync(client, data, limits, ct);
                    output = SocketMessages.ReadAsync(upstream, limits, reads.Token);
                }
                if (events.CompletedId is not { } id) break;
                last = new(id, settings, images);
            }
            status = WebSocketCloseStatus.NormalClosure;
            error = null;
        }
        catch (RelayRejection rejection)
        {
            status = WebSocketCloseStatus.PolicyViolation;
            error = rejection.Code;
        }
        catch (OperationCanceledException)
        {
            error = "connection_expired";
        }
        catch (Exception ex) when (ex is IOException or WebSocketException)
        {
            error = "connection_lost";
        }
        finally
        {
            // Never echo an exception, input, close reason or credential to the other peer.
            await Task.WhenAll(SocketMessages.FinishAsync(client, status, error),
                SocketMessages.FinishAsync(upstream, status));
            await reads.CancelAsync();
            foreach (var read in new[] { input, output })
                if (read != null) await ((Task)read).ConfigureAwait(ConfigureAwaitOptions.SuppressThrowing);
        }
    }
}
