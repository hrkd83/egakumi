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
  if (System.Text.Encoding.UTF8.GetByteCount(rawBody) > 1048576) { return tooLarge; }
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
  var targets = new List<JValue>();
  var source = profile == "chat" ? body["messages"] : body["input"];
  if (profile == "prompt") {
    if (body["prompt"]?.Type != JTokenType.String) { return invalid; }
    var mediaFields = new [] { "image", "images", "image_url", "input_image", "input_image_2", "input_images", "mask" };
    if (body.Properties().Any(field => mediaFields.Contains(field.Name) && field.Value.Type != JTokenType.Null)) { return unsupported; }
    targets.Add((JValue)body["prompt"]);
  } else {
    if (profile != "chat" && profile != "responses") { return "{\"status\":500}"; }
    if (profile == "responses" && body["instructions"]?.Type == JTokenType.String) { targets.Add((JValue)body["instructions"]); }
    if (profile == "responses" && source?.Type == JTokenType.String) {
      targets.Add((JValue)source);
    } else if (source is JArray) {
      var fields = new [] { "text", "content", "input", "output", "arguments", "instructions", "summary", "reasoning_content",
        "reasoning", "refusal", "stdout", "stderr", "command", "commands", "diff", "query", "queries" };
      var mediaTypes = new [] { "image_url", "input_image", "input_audio", "input_video", "input_file", "file", "computer_screenshot" };
      if (((JArray)source).Descendants().OfType<JObject>().Any(item => item["type"]?.Type == JTokenType.String
        && mediaTypes.Contains((string)item["type"]))) { return unsupported; }
      targets.AddRange(((JArray)source).Descendants().OfType<JValue>().Where(value => {
        var field = value.Parent as JProperty ?? value.Parent?.Parent as JProperty;
        return value.Type == JTokenType.String && field != null && fields.Contains(field.Name);
      }));
    } else if (profile == "chat" || (source != null && source.Type != JTokenType.Null)) {
      return invalid;
    }

    // ツール、出力スキーマの説明だけを扱い、名前、キー、enumなどの構造は保持します。
    foreach (var field in new [] { "tools", "functions", "text", "response_format" }) {
      var container = body[field] as JContainer;
      if (container == null) { continue; }
      if (container.Descendants().OfType<JObject>().Any(item => item["type"]?.Type == JTokenType.String
        && (string)item["type"] == "image_generation" && item["input_image_mask"]?.Type == JTokenType.Object)) { return unsupported; }
      targets.AddRange(container.Descendants().OfType<JProperty>()
        .Where(item => item.Name == "description" && item.Value.Type == JTokenType.String).Select(item => (JValue)item.Value));
    }
  }

  // UTF-16の上限はLanguageの文字要素上限より厳しい。長い値は重ねて分割し、境界をまたぐ検出を可能にします。
  var documents = new JArray();
  foreach (var value in targets) {
    var content = (string)value;
    if (String.IsNullOrWhiteSpace(content)) { continue; }
    var language = System.Text.RegularExpressions.Regex.IsMatch(content, @"[\u3040-\u30ff\u3400-\u9fff]") ? "ja" : "en";
    var start = 0;
    while (start < content.Length) {
      if (documents.Count == 250) { return tooLarge; }
      var end = Math.Min(start + 4800, content.Length);
      if (end < content.Length && Char.IsLowSurrogate(content[end])) { end--; }
      documents.Add(new JObject(new JProperty("id", documents.Count.ToString()), new JProperty("path", value.Path),
        new JProperty("start", start), new JProperty("language", language), new JProperty("text", content.Substring(start, end - start))));
      if (end == content.Length) { break; }
      start = end - 256;
      if (Char.IsLowSurrogate(content[start])) { start--; }
    }
  }
  return new JObject(new JProperty("status", 200),
    new JProperty("body", body.ToString(Newtonsoft.Json.Formatting.None)), new JProperty("documents", documents)).ToString(Newtonsoft.Json.Formatting.None);
} catch { return invalid; }
// END prepare

// BEGIN request
var prepared = JObject.Parse((string)context.Variables["gatewayPiiMaskPrepared"]);
var progress = JObject.Parse((string)context.Variables["gatewayPiiMaskProgress"]);
var batch = ((JArray)prepared["documents"]).Skip((int)progress["next"]).Take(5)
  .Select(item => new JObject(new JProperty("id", item["id"]), new JProperty("language", item["language"]), new JProperty("text", item["text"])));
return new JObject(new JProperty("kind", "PiiEntityRecognition"),
  new JProperty("analysisInput", new JObject(new JProperty("documents", new JArray(batch)))),
  new JProperty("parameters", new JObject(new JProperty("loggingOptOut", true), new JProperty("modelVersion", "2026-05-01"),
    new JProperty("stringIndexType", "Utf16CodeUnit")))).ToString(Newtonsoft.Json.Formatting.None);
// END request

// BEGIN apply
var invalid = "{\"status\":502}";
var response = context.Variables.GetValueOrDefault<IResponse>("gatewayPiiMaskLanguageResponse");
var progress = JObject.Parse((string)context.Variables["gatewayPiiMaskProgress"]);
if (response == null || response.StatusCode == 408 || response.StatusCode == 429 || response.StatusCode == 504) {
  return new JObject(new JProperty("status", 503), new JProperty("next", (int)progress["next"])).ToString(Newtonsoft.Json.Formatting.None);
}
if (response.StatusCode == 413) { return "{\"status\":413}"; }
if (response.StatusCode != 200) { return invalid; }
try {
  var prepared = JObject.Parse((string)context.Variables["gatewayPiiMaskPrepared"]);
  var batch = ((JArray)prepared["documents"]).Skip((int)progress["next"]).Take(5).ToArray();
  var reply = response.Body.As<JObject>();
  var results = reply?["results"] as JObject;
  var documents = results?["documents"] as JArray;
  var errors = results?["errors"] as JArray;
  if ((string)reply?["kind"] != "PiiEntityRecognitionResults" || (string)results?["modelVersion"] != "2026-05-01"
    || documents == null || errors == null) { return invalid; }
  if (errors.Count != 0) { return "{\"status\":422}"; }
  if (documents.Count != batch.Length) { return invalid; }
  // 検出範囲はLanguageの応答に従い、本文に残すカテゴリだけをここで指定します。
  var preservedCategories = new [] {
    "Person", "Organization", "JPMyNumberCorporate",
    "Date", "Age", "City", "State", "GPE", "Location", "Airport",
    "URL", "SWIFTCode", "ABARoutingNumber", "SortCode"
  };
  var spans = (JArray)progress["spans"];
  foreach (var item in batch) {
    var matches = documents.OfType<JObject>().Where(document => (string)document["id"] == (string)item["id"]).ToArray();
    if (matches.Length != 1 || !(matches[0]["warnings"] is JArray) || !(matches[0]["entities"] is JArray)) { return invalid; }
    var warnings = (JArray)matches[0]["warnings"];
    if (warnings.Any(warning => (string)warning["code"] == "DocumentTruncated")) { return "{\"status\":413}"; }
    if (warnings.Count != 0) { return invalid; }
    var text = (string)item["text"];
    foreach (var entity in (JArray)matches[0]["entities"]) {
      if (entity["offset"]?.Type != JTokenType.Integer || entity["length"]?.Type != JTokenType.Integer) { return invalid; }
      var offset = (int)entity["offset"];
      var length = (int)entity["length"];
      if (offset < 0 || length < 1 || offset > text.Length - length) { return invalid; }
      // 新規・欠落のカテゴリもマスクし、保持対象との重複範囲はマスク側を適用します。
      var category = entity["category"];
      if (category?.Type == JTokenType.String && preservedCategories.Contains((string)category)) { continue; }
      var end = offset + length;
      if (Char.IsLowSurrogate(text[offset]) && offset > 0) { offset--; }
      if (end < text.Length && Char.IsLowSurrogate(text[end])) { end++; }
      spans.Add(new JObject(new JProperty("path", item["path"]), new JProperty("start", (int)item["start"] + offset),
        new JProperty("length", end - offset)));
    }
  }
  progress["next"] = (int)progress["next"] + batch.Length;
  return progress.ToString(Newtonsoft.Json.Formatting.None);
} catch { return invalid; }
// END apply

// BEGIN output
var prepared = JObject.Parse((string)context.Variables["gatewayPiiMaskPrepared"]);
var progress = JObject.Parse((string)context.Variables["gatewayPiiMaskProgress"]);
var rawBody = (string)prepared["body"];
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
