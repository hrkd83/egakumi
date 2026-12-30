# PowerShell 7 の組み込みコンパイラで、実際の XML から取り出した式を合成入力に適用する。
$ErrorActionPreference = 'Stop'
$directory = Split-Path -Parent $PSScriptRoot
$policy = Join-Path (Split-Path -Parent $directory) 'policies'
$source = Get-Content -Raw -Encoding utf8 -LiteralPath (Join-Path $directory 'handshake.xml')
$control = Get-Content -Raw -Encoding utf8 -LiteralPath (Join-Path $policy 'snippets/request/pii-relay/control.xml')
$pii = Get-Content -Raw -Encoding utf8 -LiteralPath (Join-Path $policy 'fragments/request/core-pii-masking/core-pii-masking.cs')
$auth = Get-Content -Raw -Encoding utf8 -LiteralPath (Join-Path $policy 'fragments/authentication/core-common-authentication/core-common-authentication.cs')
function Read-PolicySection([string]$content, [string]$name) {
    $block = ($content -split "// BEGIN $name")[1] -split "// END $name"
    if ($block.Count -ne 2) { throw "Missing section $name" }
    return ($block[0] -replace '(?m)^\s*//.*$', '')
}

$control = $control.Replace('__PII_RELAY_CONTROL_CSHARP__',
    [System.Security.SecurityElement]::Escape((Read-PolicySection $pii 'control')))
[xml]$xml = $source.Replace('__PII_CONTROL_XML__', $control).Replace('__PII_HOST__', 'pii.example.invalid')
$steps = $xml.policies.inbound
function Get-PolicyBody([string]$expression) {
    $text = $expression.Trim()
    if ($text.StartsWith('@{')) { return $text.Substring(2, $text.Length - 3) }
    if ($text.StartsWith('@(')) { return 'return ' + $text.Substring(1) + ';' }
    throw 'Invalid expression'
}

# 入口の共通認証、接続時の回数枠、外部資格情報除去、内部ヘッダー上書きを確認する。
if (!$steps.SelectSingleNode('./base') -or !$steps.SelectSingleNode('./include-fragment[@fragment-id="core-rate-limit"]') -or
    !$steps.SelectSingleNode('./include-fragment[@fragment-id="core-api-request-preparation"]')) { throw 'Missing common control' }
foreach ($name in 'Authorization','api-key','Cookie','X-Core-L7-Ingress','X-Core-Responses-Upgrade','X-PII-Masking') {
    if (!$steps.SelectSingleNode("./set-header[@name='$name' and @exists-action='delete']")) { throw "Credential $name" }
}
foreach ($name in 'Key','Caller','Expires','Mask') {
    if (!$steps.SelectSingleNode("./set-header[@name='X-Core-Pii-$name' and @exists-action='override']")) { throw "Header $name" }
}
$conditions = $steps.SelectNodes('./choose[1]/when')
$expressions = @{
    'VERIFY' = Get-PolicyBody $steps.SelectSingleNode('./set-variable[@name="gatewayResponsesRelayVerified"]').GetAttribute('value')
    'EXPIRES' = Get-PolicyBody $steps.SelectSingleNode('./set-header[@name="X-Core-Pii-Expires"]/value').InnerText
    'MASK' = Get-PolicyBody $steps.SelectSingleNode('./set-header[@name="X-Core-Pii-Mask"]/value').InnerText
    'CALLER' = Get-PolicyBody $steps.SelectSingleNode('./set-header[@name="X-Core-Pii-Caller"]/value').InnerText
    'CONTROL' = Get-PolicyBody $steps.SelectSingleNode('./set-variable[@name="gatewayPiiMaskStatus"]').GetAttribute('value')
    'DENY' = Get-PolicyBody $conditions[0].GetAttribute('condition').Replace('__ENTRA_ENABLED__', 'entra').Replace('__KEY_ENABLED__', 'key')
    'TARGET' = Get-PolicyBody $conditions[1].GetAttribute('condition')
    'TOKEN' = Get-PolicyBody $steps.SelectSingleNode('./choose[1]/otherwise/choose/when/choose/when').GetAttribute('condition')
    'BEARER' = (Read-PolicySection $auth 'bearer-request-validation').Replace('__ENTRA_OPEN_PRODUCT_ID__', 'core-entra-model-users')
}
$fixture = @'
using System;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;

public static class ResponsesHandshakeChecks {
    class Name { public string Id; public DateTime? EndDate; }
    class Url {
        public string Path = "/internal/responses-ws", Scheme = "wss", Host = "pii.example.invalid", QueryString = "";
        public int Port = 443;
        public Dictionary<string,string[]> Query = new();
    }
    class ApiInfo { public string Id = "core-responses-ws"; public Url ServiceUrl = new(); }
    class Headers : Dictionary<string,string[]> {
        public string GetValueOrDefault(string name, string fallback) =>
            TryGetValue(name, out var values) ? String.Join(",", values) : fallback;
    }
    class RequestInfo { public Url Url = new(), OriginalUrl = new(); public Headers Headers = new(); public string Method = "GET"; }
    class Jwt { public DateTime? ExpirationTime; }
    class Context {
        public ApiInfo Api = new();
        public Name Operation = new() { Id = "onHandshake" }, Product = new() { Id = "core-responses-relay-users" }, Subscription;
        public RequestInfo Request = new();
        public Dictionary<string,object> Variables = new();
    }
    static bool Verified(Context context) { #VERIFY# }
    static bool Deny(Context context, bool entra, bool key) { #DENY# }
    static bool BadTarget(Context context) { #TARGET# }
    static bool TokenLimit(Context context) { #TOKEN# }
    static int Control(Context context) { #CONTROL# }
    static string Mask(Context context) { #MASK# }
    static string Caller(Context context) { #CALLER# }
    static string Expires(Context context) { #EXPIRES# }
    static string Bearer(Context context) { #BEARER# }
    static void Check(bool ok, string scenario) { if (!ok) throw new Exception(scenario); }

    public static void Run() {
        var c = new Context();
        var h = c.Request.Headers;
        const string marker = "X-Core-Responses-Upgrade";
        h["Authorization"] = new[]{"Bearer synthetic-example"};
        Check(!Verified(c) && Bearer(c) != "", "no proof");
        h[marker] = new[]{"1","1"};
        Check(!Verified(c), "duplicate proof");
        h[marker] = new[]{"1"};
        c.Request.Method = "POST";
        Check(!Verified(c), "wrong method");
        c.Request.Method = "GET";
        c.Request.OriginalUrl.QueryString = "?model=other";
        Check(!Verified(c), "query");
        c.Request.OriginalUrl.QueryString = "";
        Check(Verified(c) && !BadTarget(c), "canonical route");
        c.Api.ServiceUrl.Host = "other.example.invalid";
        Check(BadTarget(c), "wrong host");
        c.Api.ServiceUrl.Host = "pii.example.invalid";
        var v = c.Variables;
        v["gatewayResponsesRelayVerified"] = Verified(c);
        Check(Bearer(c) == "", "bearer validation entry");
        c.Product.Id = "core-entra-model-users";
        Check(Bearer(c) != "", "wrong product");
        c.Product.Id = "core-responses-relay-users";
        c.Api.Id = "unrelated";
        Check(Bearer(c) != "", "wrong API");
        c.Api.Id = "core-responses-ws";
        v["gatewayDecision"] = @"{""method"":""user"",""allowed"":true,""callerId"":""user:synthetic:actor""}";
        Check(!Deny(c,true,false) && Deny(c,false,true) && Caller(c)=="user:synthetic:actor", "user decision");
        v["gatewayUserLimits"] = @"{""tokensPerMinute"":null,""tokenQuota"":null}";
        Check(!TokenLimit(c), "no explicit token limits");
        v["gatewayUserLimits"] = @"{""tokensPerMinute"":123,""tokenQuota"":null}";
        Check(TokenLimit(c), "token limit");
        v["gatewayControlSettings"] = @"{""piiMaskingOperations"":{""onHandshake"":""responses""}}";
        v["gatewayPiiMaskStatus"] = Control(c);
        Check(Mask(c)=="true", "default mask");
        h["X-PII-Masking"] = new[]{"false"};
        v["gatewayPiiMaskStatus"] = Control(c);
        Check(Mask(c)=="false", "explicit opt out");
        h["X-PII-Masking"] = new[]{"false","true"};
        Check(Control(c)==400, "multiple mask headers");
        var now = DateTimeOffset.UtcNow;
        v["gatewayValidatedToken"] = new Jwt {ExpirationTime=now.AddMinutes(5).UtcDateTime};
        Check(Int64.Parse(Expires(c)) == now.ToUnixTimeSeconds()+300, "JWT lifetime");
        c.Subscription = new Name {Id="synthetic",EndDate=now.AddSeconds(120).UtcDateTime};
        v["gatewayDecision"] = @"{""method"":""subscriptionKey"",""allowed"":true,""callerId"":""subscription:synthetic""}";
        Check(Deny(c,true,true), "unrelated product key");
        c.Product = null;
        Check(Deny(c,true,true), "missing product");
        c.Product = new Name { Id = "released-apis" };
        Check(!Deny(c,false,true) && Deny(c,true,false) && Caller(c)=="subscription:synthetic", "key decision");
        Check(Int64.Parse(Expires(c)) == now.ToUnixTimeSeconds()+120, "subscription lifetime");
        c.Subscription.EndDate = null;
        var remaining = Int64.Parse(Expires(c))-now.ToUnixTimeSeconds();
        Check(remaining >= 3600 && remaining < 3605, "session lifetime");
    }
}
'@
foreach ($name in $expressions.Keys) {
    $fixture = $fixture.Replace("#$name#", $expressions[$name])
}
$refs = @(Get-ChildItem (Join-Path $PSHOME 'ref/*.dll') | ForEach-Object FullName) + @([Newtonsoft.Json.Linq.JObject].Assembly.Location)
Add-Type -TypeDefinition $fixture -ReferencedAssemblies $refs -CompilerOptions '/nowarn:1701,1702'
[ResponsesHandshakeChecks]::Run()
Write-Output 'Synthetic Responses handshake checks passed'
