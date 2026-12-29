using System.Text.Json.Nodes;

// Match statelessResponses in core-api-target-validation before masking or omitting images.
// ResponseRequest checks the connection-local previous_response_id and service_tier.
internal static class ResponseTools
{
    public static void Validate(JsonObject request)
    {
        if (request["prompt"] is not null)
            throw new RelayRejection("persistent_state_not_allowed");

        bool hasLocalShell = ValidateDeclarations(request["tools"]);
        foreach (var item in Objects(request["input"]))
        {
            var type = TypeOf(item);
            if (type is "item_reference" or "code_interpreter_call" or "mcp_call" or "mcp_list_tools"
                or "mcp_approval_request" or "mcp_approval_response" ||
                (item["type"] is null && item["id"] is not null))
                throw new RelayRejection("forbidden_reference");
            if (type == "shell_call" && !IsLocal(item["environment"]))
                throw new RelayRejection("forbidden_tool");

            ValidateFile(item);
            foreach (var part in Objects(item["content"]))
                ValidateFile(part);
            if (type is "function_call_output" or "custom_tool_call_output")
                foreach (var part in Objects(item["output"]))
                    ValidateFile(part);

            // Always validate later declarations, even after a local shell has been found.
            if (type is "additional_tools" or "tool_search_output")
                hasLocalShell |= ValidateDeclarations(item["tools"]);
        }

        if (request["tool_choice"] is not JsonObject choice) return;
        if (TypeOf(choice) == "allowed_tools")
        {
            foreach (var selected in Objects(choice["tools"]))
                ValidateChoice(selected, hasLocalShell);
        }
        else
            ValidateChoice(choice, hasLocalShell);
    }

    private static void ValidateFile(JsonObject part)
    {
        if (part["file_id"] is not null &&
            TypeOf(part) is "input_file" or "input_image" or "input_audio" or "input_video")
            throw new RelayRejection("forbidden_reference");
    }

    private static bool ValidateDeclarations(JsonNode? declarations)
    {
        bool hasLocalShell = false;
        foreach (var tool in Objects(declarations))
        {
            if (TypeOf(tool) == "namespace")
            {
                // APIM checks one namespace level. Do not scan arbitrary schemas or extensions.
                foreach (var child in Objects(tool["tools"]))
                    hasLocalShell |= ValidateDeclaration(child);
            }
            else
                hasLocalShell |= ValidateDeclaration(tool);
        }
        return hasLocalShell;
    }

    private static bool ValidateDeclaration(JsonObject tool)
    {
        var type = CheckedToolType(tool);
        if (type == "image_generation" && tool["input_image_mask"] is JsonObject mask && mask["file_id"] is not null)
            throw new RelayRejection("forbidden_reference");
        if (type != "shell") return false;
        if (!IsLocal(tool["environment"])) throw new RelayRejection("forbidden_tool");
        return true;
    }

    private static void ValidateChoice(JsonObject tool, bool hasLocalShell)
    {
        if (CheckedToolType(tool) == "shell" &&
            (!hasLocalShell || (tool["environment"] is not null && !IsLocal(tool["environment"]))))
            throw new RelayRejection("forbidden_tool");
    }

    private static string? CheckedToolType(JsonObject tool)
    {
        var type = TypeOf(tool);
        if (type is "code_interpreter" or "file_search" or "mcp")
            throw new RelayRejection("forbidden_tool");
        return type;
    }

    private static bool IsLocal(JsonNode? node) => node is JsonObject environment && TypeOf(environment) == "local";

    private static string? TypeOf(JsonObject item) =>
        item["type"] is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    private static IEnumerable<JsonObject> Objects(JsonNode? node) =>
        node is JsonArray array ? array.OfType<JsonObject>() : [];
}
