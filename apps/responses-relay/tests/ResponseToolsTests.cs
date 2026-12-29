using System.Text.Json;
using System.Text.Json.Nodes;

internal static class ResponseToolsTests
{
    private const string Reference = "forbidden_reference";
    private const string Tool = "forbidden_tool";

    public static void Run()
    {
        Check(new { input = "synthetic", service_tier = "provider-extension" });
        Check(new { prompt = new { id = "synthetic" } }, "persistent_state_not_allowed");
        Check(new { prompt = (object?)null, input = new[] { new { type = "message", id = "synthetic" } } });
        Check(new { input = new[] { new { id = "synthetic" } } }, Reference);
        Check(new { input = new[] { new { type = (string?)null, id = false } } }, Reference);
        foreach (var type in new[] { "item_reference", "code_interpreter_call", "mcp_call", "mcp_list_tools",
                     "mcp_approval_request", "mcp_approval_response" })
            Check(new { input = new[] { new { type } } }, Reference);

        foreach (var type in new[] { "input_file", "input_image", "input_audio", "input_video" })
        {
            var file = new { type, file_id = "synthetic" };
            Check(new { input = new[] { file } }, Reference);
            Check(new { input = new[] { new { type = "message", content = new[] { file } } } }, Reference);
            foreach (var output in new[] { "function_call_output", "custom_tool_call_output" })
                Check(new { input = new[] { new { type = output, output = new[] { file } } } }, Reference);
            Check(new { input = new[] { new { type, file_id = (string?)null } } });
        }
        foreach (var file_id in new object[] { "", false, 0, new { }, Array.Empty<string>() })
            Check(new { input = new[] { new { type = "input_file", file_id } } }, Reference);

        foreach (var type in new[] { "code_interpreter", "file_search", "mcp" })
        {
            var shared = new { type };
            Declarations(shared, Tool);
            Check(new { tool_choice = shared }, Tool);
            Check(new { tool_choice = Allowed(shared) }, Tool);
        }
        Declarations(new { type = "image_generation", input_image_mask = new { file_id = "synthetic" } }, Reference);
        Declarations(new { type = "image_generation", input_image_mask = new { file_id = (string?)null,
            image_url = "https://example.invalid/mask.png" } });
        Declarations(new { type = "web_search" });
        Declarations(new { type = "function", parameters = new { type = "object", tools = new[] { new { type = "mcp" } } } });

        var local = new { type = "local" };
        var remote = new { type = "container_reference" };
        var shell = new { type = "shell" };
        var localShell = new { type = "shell", environment = local };
        var remoteShell = new { type = "shell", environment = remote };
        Declarations(localShell);
        Declarations(shell, Tool);
        Declarations(remoteShell, Tool);
        Check(new { input = new[] { new { type = "shell_call", environment = local } } });
        Check(new { input = new[] { new { type = "shell_call", environment = remote } } }, Tool);
        Check(new { input = new[] { new { type = "shell_call" } } }, Tool);
        Check(new { tool_choice = shell }, Tool);
        Check(new { tool_choice = Allowed(shell) }, Tool);
        Check(new { tools = new[] { localShell }, tool_choice = shell });
        Check(new { tools = new[] { localShell }, tool_choice = Allowed(remoteShell) }, Tool);
        Check(new { tools = new object[] { localShell, remoteShell } }, Tool);
        foreach (var type in new[] { "additional_tools", "tool_search_output" })
        {
            Check(new { input = new[] { new { type, tools = new[] { Namespace(localShell) } } }, tool_choice = Allowed(shell) });
            Check(new { tools = new[] { localShell }, input = new[] { new { type, tools = new[] { remoteShell } } } }, Tool);
        }

        // APIM leaves malformed/unknown provider types, citations and business data untouched.
        Check(new { tools = new { type = "file_search" }, tool_choice = new[] { new { type = "mcp" } } });
        Check(new { tools = new object[] { new { type = new[] { "mcp" } }, Namespace(Namespace(new { type = "mcp" })) } });
        Check(new { input = new object[]
        {
            new { type = "function_call_output", output = new { type = "input_file", file_id = "synthetic" } },
            new { type = "message", content = new[] { new { type = "file_citation", file_id = "synthetic" } } },
            new { type = "synthetic_extension", metadata = new { type = "code_interpreter_call" } }
        } });
    }

    private static object Namespace(object tool) => new { type = "namespace", tools = new[] { tool } };
    private static object Allowed(object tool) => new { type = "allowed_tools", tools = new object[] { new { type = "function" }, tool } };

    private static void Declarations(object tool, string? expected = null)
    {
        foreach (var declaration in new[] { tool, Namespace(tool) })
        {
            var tools = new[] { declaration };
            Check(new { tools }, expected);
            foreach (var type in new[] { "tool_search_output", "additional_tools" })
                Check(new { input = new[] { new { type, tools } } }, expected);
        }
    }

    private static void Check(object fields, string? expected = null)
    {
        var request = JsonSerializer.SerializeToNode(fields)!.AsObject();
        var original = request.DeepClone();
        string? code = null;
        try { ResponseTools.Validate(request); }
        catch (RelayRejection error) { code = error.Code; }
        if (code != expected || !JsonNode.DeepEquals(request, original))
            throw new InvalidOperationException($"Unexpected shared-resource decision for synthetic case {original}.");
    }
}
