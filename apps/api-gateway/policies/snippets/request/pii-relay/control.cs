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
// 共通認証・操作認可は親ポリシーで完了済み。falseでも対象操作は専用中継に渡します。
return values[0] == "true" ? 200 : 204;
// END control
