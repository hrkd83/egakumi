// APIMが照合した操作IDに対応する制約を、後続の検査と監査へ渡します。
// 設定がない場合は空文字を返し、呼出し元で監査と500応答を行います。
try {
    var controls = JObject.Parse((string)context.Variables["gatewayControlSettings"]);
    var operations = controls["operationConstraints"] as JObject;
    var operation = operations == null ? null : operations[context.Operation.Id] as JObject;
    return operation == null ? "" : operation.ToString(Newtonsoft.Json.Formatting.None);
} catch { return ""; }
