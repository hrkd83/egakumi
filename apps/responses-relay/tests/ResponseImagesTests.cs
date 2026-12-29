using System.Text.Json.Nodes;

internal static class ResponseImagesTests
{
    public static void Run()
    {
        // 49・50 枚は変更なし。51・117 枚では古い画像だけを順に 1・67 枚置換する。
        Check(Replay(42), 0, 49, Replay(42));
        Check(Replay(43), 0, 50, Replay(43));
        Check(Replay(44), 0, 50, Replay(44, omitFirst: 1));
        Check(Replay(42, second: 71), 0, 50, Replay(42, second: 71, omitFirst: 2, omitSecond: 65));

        // 画面が最新のときは直前のツール画像も省略できる。画面自体は常に保持する。
        Check(Replay(49, screenshot: true), 0, 50,
            Replay(49, screenshot: true, omitFirst: 2, omitSecond: 3));
        Reject(Request(Message(50), Screenshot(), Tool("last", 1)));
        Reject(Request(Message(51)));
        Reject(Replay(49)); // テキストのみの結果が続いても最新の画像 2 枚を保護する。

        var count = ResponseImages.Prepare(Request(Message(49)), 0);
        count = Check(Request(Tool("delta", 1)), count, 50, Request(Tool("delta", 1)));
        Check(new JsonObject { ["input"] = "continue" }, count, 50, new JsonObject { ["input"] = "continue" });
        Reject(Request(Tool("next", 1)), count);
        Reject(Request(Tool("old", 2), Tool("last", 1)), 48);
        Reject(Request(Screenshot()), 50);
    }

    private static int Check(JsonObject request, int prior, int expectedCount, JsonObject expected)
    {
        int actual = ResponseImages.Prepare(request, prior);
        if (actual != expectedCount || !JsonNode.DeepEquals(request, expected))
            throw new InvalidOperationException($"Unexpected image count or input for prior={prior}, expected={expectedCount}, actual={actual}.");
        return actual;
    }

    private static void Reject(JsonObject request, int prior = 0)
    {
        var original = request.DeepClone();
        try
        {
            ResponseImages.Prepare(request, prior);
        }
        catch (RelayRejection error) when (error.Code == "image_limit_exceeded")
        {
            if (!JsonNode.DeepEquals(request, original))
                throw new InvalidOperationException("Rejected image input was changed.");
            return;
        }
        throw new InvalidOperationException("Expected image_limit_exceeded.");
    }

    private static JsonObject Replay(int attachments, int second = 3, bool screenshot = false,
        int omitFirst = 0, int omitSecond = 0) => Request(
            new JsonObject { ["role"] = "user", ["content"] = Images("user", attachments) },
            Tool("first", 2, omitFirst),
            Tool("second", second, omitSecond, "custom_tool_call_output"),
            screenshot ? Screenshot() : Tool("last", 2),
            Tool("status", 0));

    private static JsonObject Request(params JsonObject[] items) => new() { ["input"] = new JsonArray(items) };

    private static JsonObject Message(int count) => new()
    {
        ["type"] = "message", ["role"] = "user", ["content"] = Images("user", count)
    };

    private static JsonObject Tool(string id, int count, int omit = 0, string type = "function_call_output")
    {
        var output = Images(id, count, omit);
        output.Insert(0, new JsonObject { ["type"] = "input_text", ["text"] = "synthetic observation" });
        return new JsonObject { ["type"] = type, ["call_id"] = id, ["output"] = output };
    }

    private static JsonObject Screenshot() => new()
    {
        ["type"] = "computer_call_output", ["call_id"] = "screen",
        ["output"] = new JsonObject { ["type"] = "computer_screenshot", ["image_url"] = "https://example.invalid/screen.png" }
    };

    private static JsonArray Images(string label, int count, int omit = 0)
    {
        var images = new JsonArray();
        for (int i = 0; i < count; i++)
        {
            images.Add(i < omit
                ? new JsonObject { ["type"] = "input_text", ["text"] = "[Earlier tool image omitted by the gateway.]" }
                : new JsonObject { ["type"] = "input_image", ["image_url"] = $"https://example.invalid/{label}-{i}.png" });
        }
        return images;
    }
}
