// BEGIN control
var settings = JObject.Parse((string)context.Variables["gatewayControlSettings"]);
var profile = (string)settings["piiMaskingOperations"]?[context.Operation.Id];
string[] values;
if (!context.Request.Headers.TryGetValue("X-PII-Masking", out values)) {
  return String.IsNullOrEmpty(profile) ? 204 : 200;
}
if (values.Length != 1 || (values[0] != "true" && values[0] != "false") || String.IsNullOrEmpty(profile)) {
  return 400;
}
// 共通認証・操作認可は親ポリシーで完了済み。falseでは本文を読まずマスキングを省略します。
return values[0] == "true" ? 200 : 204;
// END control

// BEGIN prepare
var invalid = "{\"status\":400}";
var tooLarge = "{\"status\":413}";
var unsupported = "{\"status\":415}";
try {
  var encoding = context.Request.Headers.GetValueOrDefault("Content-Encoding", "");
  if (!String.IsNullOrEmpty(encoding) && !String.Equals(encoding, "identity", StringComparison.OrdinalIgnoreCase)) { return unsupported; }
  if (!String.Equals(context.Request.Headers.GetValueOrDefault("Content-Type", "").Split(';')[0].Trim(),
    "application/json", StringComparison.OrdinalIgnoreCase)) { return unsupported; }
  var rawBody = context.Request.Body.As<string>(preserveContent: true);
  if (String.IsNullOrEmpty(rawBody)) { return invalid; }
  // 保存指定反映後の本文を対象に、PII処理固有のサイズ上限を適用します。
  if (System.Text.Encoding.UTF8.GetByteCount(rawBody) > 4194304) { return tooLarge; }
  // 日時形式を含め、JSONの文字列を型変換しません。
  var propertySuffix = new System.Text.RegularExpressions.Regex(@"\G\s*:",
    System.Text.RegularExpressions.RegexOptions.CultureInvariant, TimeSpan.FromSeconds(2));
  var quotedValues = new System.Text.RegularExpressions.Regex(
    @"""(?:\\[\s\S]|[^""\\])*""|'(?:\\[\s\S]|[^'\\])*'|/\*[\s\S]*?\*/|//[^\r\n]*",
    System.Text.RegularExpressions.RegexOptions.CultureInvariant, TimeSpan.FromSeconds(2));
  var protectedBody = quotedValues.Replace(rawBody, match => {
    if ((match.Value[0] != '"' && match.Value[0] != '\'') || propertySuffix.Match(rawBody, match.Index + match.Length).Success) { return match.Value; }
    return match.Value.Substring(0, 1) + "~" + match.Value.Substring(1);
  });
  var body = JObject.Parse(protectedBody);
  foreach (var value in body.Descendants().OfType<JValue>()) {
    if (value.Type == JTokenType.String) { value.Value = ((string)value).Substring(1); }
  }
  var settings = JObject.Parse((string)context.Variables["gatewayControlSettings"]);
  var profile = (string)settings["piiMaskingOperations"][context.Operation.Id];
  if (profile != "chat" && profile != "responses" && profile != "prompt") { return "{\"status\":500}"; }
  // 新しい本文形式を黙って転送しない。プロトコルの構造項目と検査するテキストを分ける。
  var vocabulary = JObject.Parse((string)context.Variables["gatewayPiiVocabulary"]);
  var common = vocabulary["common"].Values<string>().ToArray();
  var specific = vocabulary[profile].Values<string>().ToArray();
  if (body.Properties().Any(field => !common.Contains(field.Name) && !specific.Contains(field.Name))) { return unsupported; }
  var declaredTools = new List<JToken>();
  var schemas = new List<JToken>();
  var targets = new List<JValue>();
  var fixedPaths = new HashSet<string>();
  if (body["client_metadata"] != null && body["client_metadata"].Type != JTokenType.Null) {
    var clientMetadata = body["client_metadata"] as JObject;
    if (clientMetadata == null || clientMetadata.Properties().Any(prop => prop.Value.Type != JTokenType.String)) { return unsupported; }
    targets.AddRange(clientMetadata.Properties().Select(prop => (JValue)prop.Value));
  }
  foreach (var key in new [] { "prompt_cache_options", "access_programs" }) {
    if (body[key] == null || body[key].Type == JTokenType.Null) { continue; }
    var options = body[key] as JObject;
    var field = key == "prompt_cache_options" ? "ttl" : "cyber";
    if (options == null || options.Count != 1 || options[field]?.Type != JTokenType.String
      || !System.Text.RegularExpressions.Regex.IsMatch((string)options[field], @"\A[a-zA-Z0-9_-]{1,32}\z")) { return unsupported; }
  }
  if (body["request_country"] != null && body["request_country"].Type != JTokenType.Null
    && (body["request_country"].Type != JTokenType.String || !System.Text.RegularExpressions.Regex.IsMatch((string)body["request_country"], @"\A[A-Z]{2}\z"))) { return unsupported; }
  var source = profile == "chat" ? body["messages"] : body["input"];
  if (profile == "chat" && body["web_search_options"] != null && body["web_search_options"].Type != JTokenType.Null) {
    var search = body["web_search_options"] as JObject;
    if (search == null || search.Properties().Any(p => p.Name != "search_context_size" && p.Name != "user_location")) { return unsupported; }
    if (search["search_context_size"] != null && !new [] { "low", "medium", "high" }.Contains((string)search["search_context_size"])) { return unsupported; }
    if (search["user_location"] != null && search["user_location"].Type != JTokenType.Null) {
      var location = search["user_location"] as JObject;
      if (location == null || (string)location["type"] != "approximate"
          || location.Properties().Any(p => p.Name != "type" && p.Name != "approximate")) { return unsupported; }
      var approximate = location["approximate"] as JObject;
      if (approximate == null || approximate.Properties().Any(p => p.Value.Type != JTokenType.String
          || !new [] { "city", "country", "region", "timezone" }.Contains(p.Name))) { return unsupported; }
      targets.AddRange(approximate.Properties().Select(p => (JValue)p.Value));
    }
  }
  if (profile == "prompt") {
    if (body["prompt"]?.Type != JTokenType.String) { return invalid; }
    var mediaFields = new [] { "image", "images", "image_url", "input_image", "input_image_2", "input_images", "mask" };
    if (body.Properties().Any(field => mediaFields.Contains(field.Name) && field.Value.Type != JTokenType.Null)) { return unsupported; }
    targets.Add((JValue)body["prompt"]);
  } else {
    if (body["instructions"] != null && body["instructions"].Type != JTokenType.Null
      && body["instructions"].Type != JTokenType.String) { return unsupported; }
    if (profile == "chat" && body["prediction"]?.Type != null && body["prediction"].Type != JTokenType.Null) {
      if (!(body["prediction"] is JObject) || (string)body["prediction"]["type"] != "content"
        || body["prediction"]["content"]?.Type != JTokenType.String) { return unsupported; }
      targets.Add((JValue)body["prediction"]["content"]);
    }
    if (profile == "responses" && body["instructions"]?.Type == JTokenType.String) { targets.Add((JValue)body["instructions"]); }
    if (profile == "responses" && source?.Type == JTokenType.String) {
      targets.Add((JValue)source);
    } else if (source is JArray) {
      var textFields = vocabulary["textFields"].Values<string>().ToArray();
      var itemTypes = vocabulary["itemTypes"].Values<string>().ToArray();
      var partTypes = vocabulary["partTypes"].Values<string>().ToArray();
      var metadata = vocabulary["metadata"].Values<string>().ToArray();
      var structure = vocabulary["structure"].Values<string>().ToArray();
      foreach (var item in (JArray)source) {
        if (!(item is JObject)) { return unsupported; }
        var kind = item["type"];
        if (kind != null && (kind.Type != JTokenType.String || !itemTypes.Contains((string)kind))) { return unsupported; }
        if (kind == null && item["content"] == null && item["tool_calls"] == null && item["function_call"] == null
            && item["refusal"] == null) { return unsupported; }
        var returnedTools = (string)kind == "tool_search_output" || (string)kind == "additional_tools" ? item["tools"] as JArray : null;
        if (returnedTools != null) { declaredTools.AddRange(returnedTools.Children()); }
        var meta = item["internal_chat_message_metadata_passthrough"];
        if (meta != null && meta.Type != JTokenType.Null) {
          if (!(meta is JObject) || ((JObject)meta).Properties().Any(p => p.Name == "turn_id"
              ? p.Value.Type != JTokenType.String || !System.Text.RegularExpressions.Regex.IsMatch((string)p.Value, @"\A[A-Za-z0-9_.:-]{1,128}\z")
              : p.Name != "create_time" || (p.Value.Type != JTokenType.Integer && p.Value.Type != JTokenType.Float))) { return unsupported; }
        }
        foreach (var field in new [] { "author", "recipient" }) {
          if (item[field] != null && ((string)kind != "agent_message" || item[field].Type != JTokenType.String
            || !System.Text.RegularExpressions.Regex.IsMatch((string)item[field], @"\A[A-Za-z0-9_./:-]{1,256}\z"))) { return unsupported; }
        }
        var execution = item["execution"];
        if (execution != null && (execution.Type != JTokenType.String || ((string)kind != "tool_search_call" && (string)kind != "tool_search_output")
          || ((string)execution != "client" && (string)execution != "server"))) { return unsupported; }
        var arguments = (string)kind == "tool_search_call" ? item["arguments"] as JObject : null;
        if (arguments != null) { targets.AddRange(arguments.Descendants().OfType<JValue>().Where(v => v.Type == JTokenType.String)); }
        foreach (var prop in ((JObject)item).Descendants().OfType<JProperty>()) {
          var name = prop.Name;
          if (prop.Parent == item && (name == "author" || name == "recipient")) { continue; }
          if (new JToken[] { meta, arguments, returnedTools }.Any(root => root != null
            && (prop.Value == root || prop.Ancestors().Contains(root)))) { continue; }
          if (!textFields.Contains(name) && !metadata.Contains(name) && !structure.Contains(name)) { return unsupported; }
          if (name == "encrypted_content" && (prop.Parent != item || (string)kind != "reasoning")) { return unsupported; }
          var literal = prop.Value as JValue;
          var array = prop.Value as JArray;
          if (array != null && array.Children().Any(child => child is JArray)) { return unsupported; }
          var values = literal != null ? new [] { literal } : array != null ? array.OfType<JValue>().ToArray() : new JValue[0];
          foreach (var value in values) {
            if (value.Type != JTokenType.String) { continue; }
            if (name == "type" && prop.Parent != item && !partTypes.Contains((string)value)) { return unsupported; }
            if (textFields.Contains(name)) { targets.Add(value); }
            else if (!metadata.Contains(name) && name != "execution" && name != "channel" && name != "tool_name") { return unsupported; }
          }
        }
      }
    } else if (profile == "chat" || (source != null && source.Type != JTokenType.Null)) {
      return invalid;
    }

    foreach (var group in new [] { "tools", "functions" }) {
      if (body[group] == null || body[group].Type == JTokenType.Null) { continue; }
      if (!(body[group] is JArray)) { return unsupported; }
      declaredTools.AddRange(((JArray)body[group]).Children());
    }
    var knownTools = vocabulary["knownTools"].Values<string>().ToArray();
    var toolOptions = vocabulary["toolOptions"].Values<string>().ToArray();
    for (var index = 0; index < declaredTools.Count; index++) {
      var tool = declaredTools[index] as JObject;
      if (tool == null) { return unsupported; }
      var legacy = body["functions"] != null && tool.Parent == body["functions"];
      var name = legacy ? "function" : (string)tool["type"];
      if (!knownTools.Contains(name) || tool.Properties().Any(prop => !toolOptions.Contains(prop.Name))) { return unsupported; }
      if (tool["input_image_mask"] != null && tool["input_image_mask"].Type != JTokenType.Null) { return unsupported; }
      if (tool["tools"] != null) {
        if (name != "namespace" || !(tool["tools"] is JArray)) { return unsupported; }
        declaredTools.AddRange(((JArray)tool["tools"]).Children());
      }
      var signature = tool;
      if (tool["function"] != null) {
        signature = tool["function"] as JObject;
        if (name != "function" || signature == null
          || signature.Properties().Any(prop => !new [] { "name", "parameters", "description", "strict" }.Contains(prop.Name))) { return unsupported; }
      }
      if (signature["parameters"] != null) {
        if ((name != "function" && name != "tool_search") || !(signature["parameters"] is JObject)) { return unsupported; }
        schemas.Add(signature["parameters"]);
      }
      foreach (var declaration in tool == signature ? new [] { tool } : new [] { tool, signature }) {
        if (declaration["description"] == null) { continue; }
        if (declaration["description"].Type != JTokenType.String) { return unsupported; }
        targets.Add((JValue)declaration["description"]);
      }
      foreach (var option in tool.Properties()) {
        if (option.Name == "tools" || option.Name == "function" || (option.Name == "parameters" && signature == tool)) { continue; }
        if (option.Name == "input_image_mask" && option.Value.Type == JTokenType.Null) { continue; }
        var fields = option.Name == "user_location" ? new [] { "type", "city", "country", "region", "timezone" }
          : option.Name == "filters" ? new [] { "allowed_domains" }
          : option.Name == "format" ? new [] { "type", "syntax", "definition" }
          : option.Name == "environment" ? new [] { "type" } : new string[0];
        if (fields.Length == 0 && option.Value is JContainer) { return unsupported; }
        if (fields.Length != 0) {
          var obj = option.Value as JObject;
          if (obj == null || obj.Properties().Any(prop => !fields.Contains(prop.Name))) { return unsupported; }
          foreach (var value in obj.Descendants().OfType<JValue>()) {
            var field = value.Parent as JProperty ?? value.Parent?.Parent as JProperty;
            if (field == null || field.Parent != obj) { return unsupported; }
            if (value.Type == JTokenType.String && field.Name != "type" && field.Name != "syntax") { targets.Add(value); }
          }
        }
      }
    }
    foreach (var field in new [] { "text", "response_format" }) {
      if (body[field] == null || body[field].Type == JTokenType.Null) { continue; }
      var format = body[field] as JObject;
      if (format == null) { return unsupported; }
      if (field == "text") {
        if ((format["verbosity"] != null && !new [] { "low", "medium", "high" }.Contains((string)format["verbosity"]))
          || format.Properties().Any(prop => prop.Name != "format" && prop.Name != "verbosity")) { return unsupported; }
        if (format["format"] == null) { continue; }
        format = format["format"] as JObject;
      }
      if (format == null || !new [] { "text", "json_object", "json_schema" }.Contains((string)format["type"])) { return unsupported; }
      if (format["json_schema"] != null) {
        if (format.Properties().Any(prop => prop.Name != "json_schema" && prop.Name != "type")) { return unsupported; }
        format = format["json_schema"] as JObject;
      }
      if (format == null || format.Properties().Any(prop => !new [] { "type", "name", "schema", "description", "strict" }.Contains(prop.Name) || (prop.Name != "schema" && prop.Value is JContainer))) { return unsupported; }
      if (format["description"]?.Type == JTokenType.String) { targets.Add((JValue)format["description"]); }
      if (format["schema"] != null) {
        if (!(format["schema"] is JObject)) { return unsupported; }
        schemas.Add(format["schema"]);
      }
    }
    // スキーマの識別子は保持し、検査した制約値の置換で契約が変わる場合は拒否します。
    var maps = vocabulary["schemaMaps"].Values<string>().ToArray();
    var lists = vocabulary["schemaLists"].Values<string>().ToArray();
    var children = vocabulary["schemaChildren"].Values<string>().ToArray();
    for (var index = 0; index < schemas.Count; index++) {
      foreach (var field in ((JObject)schemas[index]).Properties()) {
        var key = field.Name;
        var content = field.Value;
        if ((maps.Contains(key) && content is JObject) || (lists.Contains(key) && content is JArray)) {
          var members = content is JObject ? ((JObject)content).Properties().Select(p => p.Value) : content.Children().AsEnumerable();
          foreach (var member in members) {
            if (member is JObject) { schemas.Add(member); }
            else if (member.Type != JTokenType.Boolean) { return unsupported; }
          }
          continue;
        }
        if (children.Contains(key) && content is JObject) {
          schemas.Add(content);
          continue;
        }
        if (key == "type" || key == "required" || key == "$ref" || key == "$dynamicRef") {
          if (content.Type != JTokenType.String && !(content is JArray && content.Children().All(t => t.Type == JTokenType.String))) { return unsupported; }
          continue;
        }
        var canMask = key == "description" || key == "title" || key == "$comment" || key == "examples";
        var values = content is JContainer ? ((JContainer)content).Descendants().OfType<JValue>() : new [] { (JValue)content };
        foreach (var value in values) {
          if (value.Type != JTokenType.String) { continue; }
          targets.Add(value);
          if (!canMask) { fixedPaths.Add(value.Path); }
        }
      }
    }
  }

  // UTF-16の上限はLanguageの文字要素上限より厳しい。長い値は重ねて分割し、境界をまたぐ検出を可能にします。
  var documents = new JArray();
  foreach (var value in targets) {
    var content = (string)value;
    if (String.IsNullOrWhiteSpace(content)) { continue; }
    var language = System.Text.RegularExpressions.Regex.IsMatch(content, @"[\u3040-\u30ff\u3400-\u9fff]") ? "ja" : "en";
    var path = value.Path;
    var fixedValue = fixedPaths.Contains(path);
    var start = 0;
    while (start < content.Length) {
      if (documents.Count == 4096) { return tooLarge; }
      var end = Math.Min(start + 4800, content.Length);
      if (end < content.Length && Char.IsLowSurrogate(content[end])) { end--; }
      var document = new JObject(new JProperty("id", documents.Count.ToString()), new JProperty("path", path),
        new JProperty("start", start), new JProperty("language", language), new JProperty("literal", "~" + content.Substring(start, end - start)));
      if (fixedValue) { document["fixed"] = true; }
      documents.Add(document);
      if (end == content.Length) { break; }
      start = end - 256;
      if (Char.IsLowSurrogate(content[start])) { start--; }
    }
  }
  return new JObject(new JProperty("status", 200),
    new JProperty("body", protectedBody), new JProperty("documents", documents)).ToString(Newtonsoft.Json.Formatting.None);
} catch { return invalid; }
// END prepare

// BEGIN request
var prepared = JObject.Parse((string)context.Variables["gatewayPiiMaskPrepared"]);
var decision = JObject.Parse((string)context.Variables["gatewayDecision"]);
var caller = (string)decision["callerId"];
if ((bool?)decision["allowed"] != true || String.IsNullOrEmpty(caller)) { return ""; }
var documents = ((JArray)prepared["documents"]).Select(item => new JObject(
  new JProperty("id", item["id"]), new JProperty("language", item["language"]), new JProperty("text", ((string)item["literal"]).Substring(1))));
return new JObject(new JProperty("schemaVersion", 1), new JProperty("callerId", caller),
  new JProperty("documents", new JArray(documents))).ToString(Newtonsoft.Json.Formatting.None);
// END request

// BEGIN apply
var invalid = "{\"status\":502}";
try {
  var reply = JObject.Parse((string)context.Variables["gatewayPiiMaskSpanReply"]);
  var rows = reply["documents"] as JArray;
  var documents = (JArray)JObject.Parse((string)context.Variables["gatewayPiiMaskPrepared"])["documents"];
  if (reply["schemaVersion"]?.Type != JTokenType.Integer || (int)reply["schemaVersion"] != 1
      || rows == null || rows.Count != documents.Count) { return invalid; }
  var seen = new bool[documents.Count];
  var spans = new JArray();
  foreach (var row in rows) {
    if (!(row is JObject) || row["id"]?.Type != JTokenType.String || !(row["spans"] is JArray)) { return invalid; }
    var id = (string)row["id"];
    int index;
    if (!Int32.TryParse(id, out index) || index < 0 || index >= documents.Count
        || id != (string)documents[index]["id"] || seen[index]) { return invalid; }
    seen[index] = true;
    var document = documents[index];
    var text = ((string)document["literal"]).Substring(1);
    foreach (var span in (JArray)row["spans"]) {
      if (!(span is JObject) || span["offset"]?.Type != JTokenType.Integer
          || span["length"]?.Type != JTokenType.Integer) { return invalid; }
      var offset = (int)span["offset"];
      var length = (int)span["length"];
      if (offset < 0 || length < 1 || offset > text.Length - length) { return invalid; }
      var end = offset + length;
      if ((offset > 0 && Char.IsLowSurrogate(text[offset])) || (end < text.Length && Char.IsLowSurrogate(text[end]))) { return invalid; }
      if ((bool?)document["fixed"] == true) { return "{\"status\":422}"; }
      spans.Add(new JObject(new JProperty("path", document["path"]),
        new JProperty("start", (int)document["start"] + offset), new JProperty("length", length)));
    }
  }
  return new JObject(new JProperty("status", 200), new JProperty("spans", spans)).ToString(Newtonsoft.Json.Formatting.None);
} catch { return invalid; }
// END apply

// BEGIN output
var prepared = JObject.Parse((string)context.Variables["gatewayPiiMaskPrepared"]);
var progress = JObject.Parse((string)context.Variables["gatewayPiiMaskProgress"]);
var body = JObject.Parse((string)prepared["body"]);
foreach (var value in body.Descendants().OfType<JValue>()) {
  if (value.Type == JTokenType.String) { value.Value = ((string)value).Substring(1); }
}
// APIMで利用できるDictionaryに、フィールドごとの置換結果を集約します。
var maskedValues = new Dictionary<string, char[]>();
foreach (var span in (JArray)progress["spans"]) {
  var path = (string)span["path"];
  char[] value;
  if (!maskedValues.TryGetValue(path, out value)) {
    value = ((string)body.SelectToken(path)).ToCharArray();
    maskedValues.Add(path, value);
  }
  var start = (int)span["start"];
  var end = start + (int)span["length"];
  for (var index = start; index < end; index++) { value[index] = '*'; }
}
foreach (var entry in maskedValues) {
  var target = (JValue)body.SelectToken(entry.Key);
  var masked = new String(entry.Value);
  // 関数の引数がJSON文字列の場合、検出範囲が構文を壊した要求を転送しません。
  if ((target.Parent as JProperty)?.Name == "arguments") {
    var original = ((string)target).TrimStart();
    if (original.StartsWith("{", StringComparison.Ordinal) || original.StartsWith("[", StringComparison.Ordinal)) {
      try { JToken.Parse(masked); } catch { return ""; }
    }
  }
  target.Value = masked;
}
return body.ToString(Newtonsoft.Json.Formatting.None);
// END output
