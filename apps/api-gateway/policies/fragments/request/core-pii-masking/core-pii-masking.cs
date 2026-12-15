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
  // 既知の本文だけを抽出する。ほかの項目は接続先へそのまま渡す。
  var vocabulary = JObject.Parse((string)context.Variables["gatewayPiiVocabulary"]);
  var textFields = vocabulary["textFields"].Values<string>().ToArray();
  var structure = vocabulary["structure"].Values<string>().ToArray();
  var declaredTools = new List<JObject>();
  var schemas = new List<JObject>();
  var targets = new List<JValue>();
  var fixedPaths = new HashSet<string>();

  var clientInfo = body["client_metadata"] as JObject;
  if (clientInfo != null) {
    targets.AddRange(clientInfo.Properties().Select(prop => prop.Value).OfType<JValue>().Where(v => v.Type == JTokenType.String));
  }

  if (profile == "prompt") {
    if (body["prompt"]?.Type == JTokenType.String) { targets.Add((JValue)body["prompt"]); }
  } else {
    if (profile == "chat") {
      var search = body["web_search_options"] as JObject;
      var location = (search?["user_location"] as JObject)?["approximate"] as JObject;
      if (location != null) {
        targets.AddRange(new [] { "city", "country", "region", "timezone" }
          .Select(field => location[field]).OfType<JValue>().Where(v => v.Type == JTokenType.String));
      }
      var prediction = body["prediction"] as JObject;
      if (prediction?["content"]?.Type == JTokenType.String) { targets.Add((JValue)prediction["content"]); }
    } else if (body["instructions"]?.Type == JTokenType.String) {
      targets.Add((JValue)body["instructions"]);
    }

    var source = profile == "chat" ? body["messages"] : body["input"];
    if (profile == "responses" && source?.Type == JTokenType.String) {
      targets.Add((JValue)source);
    } else if (source is JArray) {
      foreach (var item in ((JArray)source).OfType<JObject>()) {
        var kind = item["type"]?.Type == JTokenType.String ? (string)item["type"] : null;
        if ((kind == "tool_search_output" || kind == "additional_tools") && item["tools"] is JArray) {
          declaredTools.AddRange(((JArray)item["tools"]).OfType<JObject>());
        }
        var searchArguments = kind == "tool_search_call" ? item["arguments"] as JObject : null;
        if (searchArguments != null) {
          targets.AddRange(searchArguments.Descendants().OfType<JValue>().Where(v => v.Type == JTokenType.String));
        }
        foreach (var prop in item.Descendants().OfType<JProperty>()) {
          // 未知の枝や暗号化されたデータを、既知の名前があるだけで書き換えない。
          if (!textFields.Contains(prop.Name) || prop.Ancestors().TakeWhile(parent => parent != item)
            .OfType<JProperty>().Any(parent => !textFields.Contains(parent.Name) && !structure.Contains(parent.Name))) { continue; }
          if (searchArguments != null && (prop.Value == searchArguments || prop.Ancestors().Contains(searchArguments))) { continue; }
          if (prop.Value is JValue && prop.Value.Type == JTokenType.String) {
            targets.Add((JValue)prop.Value);
          } else if (prop.Value is JArray) {
            targets.AddRange(((JArray)prop.Value).OfType<JValue>().Where(v => v.Type == JTokenType.String));
          }
        }
      }
    }

    foreach (var field in new [] { "tools", "functions" }) {
      if (body[field] is JArray) { declaredTools.AddRange(((JArray)body[field]).OfType<JObject>()); }
    }
    for (var index = 0; index < declaredTools.Count; index++) {
      var tool = declaredTools[index];
      if (tool["tools"] is JArray) { declaredTools.AddRange(((JArray)tool["tools"]).OfType<JObject>()); }
      var signature = tool["function"] as JObject;
      var parameters = (signature ?? tool)["parameters"] as JObject;
      if (parameters != null) { schemas.Add(parameters); }

      var location = tool["user_location"] as JObject;
      var domains = (tool["filters"] as JObject)?["allowed_domains"] as JArray;
      var definition = (tool["format"] as JObject)?["definition"];
      targets.AddRange(new [] { tool["description"], signature?["description"], definition,
        location?["city"], location?["country"], location?["region"], location?["timezone"] }
        .OfType<JValue>().Where(v => v.Type == JTokenType.String));
      if (domains != null) {
        targets.AddRange(domains.OfType<JValue>().Where(v => v.Type == JTokenType.String));
      }
    }
    var text = body["text"] as JObject;
    var formatSettings = new [] { text?["format"] as JObject, body["response_format"] as JObject };
    foreach (var formatSetting in formatSettings) {
      if (formatSetting == null) { continue; }
      var format = (formatSetting["json_schema"] as JObject) ?? formatSetting;
      if (format["description"]?.Type == JTokenType.String) { targets.Add((JValue)format["description"]); }
      if (format["schema"] is JObject) { schemas.Add((JObject)format["schema"]); }
    }

    // 制約値をマスクすると出力の契約が変わるため、説明や用例と区別する。
    var maps = vocabulary["schemaMaps"].Values<string>().ToArray();
    var lists = vocabulary["schemaLists"].Values<string>().ToArray();
    var subSchemas = vocabulary["schemaChildren"].Values<string>().ToArray();
    for (var index = 0; index < schemas.Count; index++) {
      foreach (var field in schemas[index].Properties()) {
        var key = field.Name;
        var content = field.Value;
        if (maps.Contains(key) && content is JObject) {
          schemas.AddRange(((JObject)content).Properties().Select(prop => prop.Value).OfType<JObject>());
          continue;
        }
        if (lists.Contains(key) && content is JArray) {
          schemas.AddRange(((JArray)content).OfType<JObject>());
          continue;
        }
        if (subSchemas.Contains(key) && content is JObject) {
          schemas.Add((JObject)content);
          continue;
        }
        if (key == "type" || key == "required" || key == "$ref" || key == "$dynamicRef") { continue; }
        var descriptive = key == "description" || key == "title" || key == "$comment" || key == "examples";
        var values = content is JContainer ? ((JContainer)content).Descendants().OfType<JValue>() : new [] { (JValue)content };
        foreach (var value in values) {
          if (value.Type != JTokenType.String) { continue; }
          targets.Add(value);
          if (!descriptive) { fixedPaths.Add(value.Path); }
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
