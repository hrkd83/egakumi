using System.Text.Json.Nodes;

internal static class ResponseImages
{
    private const int Limit = 50;

    public static int Prepare(JsonObject request, int priorImages)
    {
        if (priorImages is < 0 or > Limit)
            throw new RelayRejection("image_limit_exceeded");
        if (request["input"] is not JsonArray input)
            return priorImages;

        // HTTP の core-api-target-validation と同じ範囲を数える。
        int total = priorImages;
        int toolImages = 0;
        int latestToolImages = 0;
        foreach (var item in input.OfType<JsonObject>())
        {
            var type = Text(item["type"]);
            if ((type == "message" || (type is null && Text(item["role"]) is not null))
                && item["content"] is JsonArray content)
            {
                total += content.Count(IsImage);
            }
            else if (ToolOutput(item) is JsonArray output)
            {
                int count = output.Count(IsImage);
                if (count == 0) continue;
                total += count;
                toolImages += count;
                latestToolImages = count;
            }
            else if (type == "computer_call_output" && item["output"] is JsonObject screen
                && Text(screen["type"]) == "computer_screenshot")
            {
                // 画面は常に保持し、これより前のツール画像を省略対象にする。
                total++;
                latestToolImages = 0;
            }
        }

        int excess = total - Limit;
        if (excess <= 0) return total;
        // 差分送信では既に送った画像を置換できない。拒否時は入力を変更しない。
        if (priorImages > 0 || excess > toolImages - latestToolImages)
            throw new RelayRejection("image_limit_exceeded");

        foreach (var item in input.OfType<JsonObject>())
        {
            if (ToolOutput(item) is not JsonArray output) continue;
            for (int i = 0; i < output.Count; i++)
            {
                if (!IsImage(output[i])) continue;
                output[i] = new JsonObject
                {
                    ["type"] = "input_text",
                    ["text"] = "[Earlier tool image omitted by the gateway.]"
                };
                if (--excess == 0) return Limit;
            }
        }
        throw new RelayRejection("image_limit_exceeded");
    }

    private static JsonArray? ToolOutput(JsonObject item) =>
        Text(item["type"]) is "function_call_output" or "custom_tool_call_output"
            ? item["output"] as JsonArray : null;

    private static bool IsImage(JsonNode? part) =>
        part is JsonObject obj && Text(obj["type"]) == "input_image";

    private static string? Text(JsonNode? node) =>
        node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
