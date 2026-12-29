// BEGIN version
// 版はCodexが送る major.minor.patch の一値だけを使用します。
var query = context.Request.OriginalUrl.Query;
string[] versions;
if (context.Request.Method != "GET" || query.Count != 1 || query.Keys.First() != "client_version"
    || !query.TryGetValue("client_version", out versions) || versions.Length != 1) { return ""; }
var value = versions[0];
if (String.IsNullOrEmpty(value) || value.Length > 29) { return ""; }
return System.Text.RegularExpressions.Regex.IsMatch(value, @"\A(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}\z") ? value : "";
// END version

// BEGIN status
if (String.IsNullOrEmpty((string)context.Variables["codexClientVersion"])) { return 400; }
var response = context.Variables.GetValueOrDefault<IResponse>("codexModelsResponse");
if (response == null || response.StatusCode == 503 || response.StatusCode == 504) { return 503; }
// 内部キーの不一致を利用者の認証エラーに変換しません。
if (response.StatusCode != 200) { return 502; }
try {
    // 掲載内容とクライアント版の判定はBrokerが担当します。旧版向けの空配列も有効です。
    var catalog = response.Body.As<JObject>(preserveContent: true);
    var models = catalog["models"] as JArray;
    if (catalog.Count != 1 || models == null) { return 502; }
    foreach (var entry in models) {
        if (entry.Type != JTokenType.Object || entry["slug"]?.Type != JTokenType.String
            || String.IsNullOrWhiteSpace((string)entry["slug"])) { return 502; }
    }
    return 200;
} catch { return 502; }
// END status
