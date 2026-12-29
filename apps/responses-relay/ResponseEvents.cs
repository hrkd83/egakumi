using System.Text.Json;
using System.Text.Json.Nodes;
using static ResponseRequest;

// A Codex interrupt acknowledgement may arrive on either side of the terminal event.
internal sealed class ResponseEvents
{
    private string? activeId;
    private bool terminal, completed, interruptPending, interrupted;
    public bool Finished => terminal && !interruptPending;
    public string? CompletedId => Finished && completed && !interrupted ? activeId : null;

    public byte[] Interrupt(JsonObject request)
    {
        if (interruptPending || interrupted || terminal || Required(request, "type") == "response.create")
            throw new RelayRejection("response_in_progress");
        if (activeId == null || Required(request, "type") != "response.interrupt" ||
            Required(request, "response_id") != activeId || Required(request, "mode") != "discard_partial_items")
            throw new RelayRejection("invalid_interrupt");
        interruptPending = true;
        return JsonSerializer.SerializeToUtf8Bytes(new
        {
            type = "response.interrupt", response_id = activeId, mode = "discard_partial_items"
        });
    }

    public void Accept(JsonObject message)
    {
        var type = Required(message, "type");
        if (type is "response.interrupt.accepted" or "response.interrupt.failed")
        {
            if (!interruptPending || message["response_id"] != null && Required(message, "response_id") != activeId)
                throw new RelayRejection("invalid_interrupt");
            interruptPending = false;
            interrupted = type == "response.interrupt.accepted";
            return;
        }
        if (terminal) throw new RelayRejection("invalid_upstream_event");
        if (type is "response.created" or "response.completed")
        {
            if (message["response"] is not JsonObject response)
                throw new RelayRejection("invalid_upstream_event");
            var id = Required(response, "id");
            if (activeId != null && (activeId != id || type == "response.created"))
                throw new RelayRejection("invalid_upstream_event");
            activeId = id;
            if (type == "response.completed")
            {
                if (response["status"] != null && Required(response, "status") != "completed")
                    throw new RelayRejection("invalid_upstream_event");
                completed = terminal = true;
            }
        }
        else if (type is "error" or "response.failed" or "response.incomplete" or "response.cancelled")
        {
            terminal = true;
            if (type != "response.incomplete") interruptPending = false;
        }
    }
}
