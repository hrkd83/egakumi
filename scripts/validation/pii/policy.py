"""使い捨て APIM にだけ配備する、PII 検証操作のポリシーを生成する。"""

from pathlib import Path
import re
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

from deployment.helpers.apim_audit import render_audit_policy


FRAGMENT = (
    Path(__file__).resolve().parents[3]
    / "apps/api-gateway/policies/fragments/request/core-pii-masking/core-pii-masking.xml"
)
CURRENT_API_VERSION = "2025-11-01"
PROFILES = {"responses": "responses", "responses-later": "responses", "chat": "chat", "image": "prompt"}
CONSUMPTION_POLICY_BYTES = 16 * 1024
C_SHARP_LITERALS = re.compile(r'''@"(?:""|[^"])*"|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|/\*.*?\*/''', re.DOTALL)
XML_ATTRIBUTE_ESCAPES = {"'": "&apos;", "\n": "&#10;", "\t": "&#9;", "\r": "&#13;"}

CAPTURE_DOCUMENTS = """<set-variable name="piiValidationDocuments" value="@{
  var captured = (string)context.Variables[&quot;piiValidationDocuments&quot;];
  var response = context.Variables.GetValueOrDefault&lt;IResponse&gt;(&quot;gatewayPiiMaskLanguageResponse&quot;);
  if (response == null || response.StatusCode != 200) { return captured; }
  try {
    var reply = response.Body.As&lt;JObject&gt;(preserveContent: true);
    var documents = (reply?[&quot;results&quot;] as JObject)?[&quot;documents&quot;] as JArray;
    if (documents == null) { return captured; }
    var combined = JArray.Parse(captured);
    foreach (var document in documents) { combined.Add(document.DeepClone()); }
    return combined.ToString(Newtonsoft.Json.Formatting.None);
  } catch { return captured; }
}" />
"""

MASK_RESULT = """<set-variable name="piiValidationResult" value="@{
  var status = (int)context.Variables[&quot;gatewayPiiMaskStatus&quot;];
  var response = context.Variables.GetValueOrDefault&lt;IResponse&gt;(&quot;gatewayPiiMaskLanguageResponse&quot;);
  var result = new JObject(new JProperty(&quot;maskingStatus&quot;, status),
    new JProperty(&quot;documents&quot;, JArray.Parse((string)context.Variables[&quot;piiValidationDocuments&quot;])));
  if (response != null) { result[&quot;providerStatus&quot;] = response.StatusCode; }
  if (status &lt; 400) { result[&quot;body&quot;] = context.Request.Body.As&lt;string&gt;(preserveContent: true); }
  return result.ToString(Newtonsoft.Json.Formatting.None);
}" />
<return-response>
  <set-status code="@{ var status = (int)context.Variables[&quot;gatewayPiiMaskStatus&quot;]; return status &gt;= 400 ? status : 200; }"
              reason="PII validation" />
  <set-header name="Content-Type" exists-action="override"><value>application/json</value></set-header>
  <set-header name="Cache-Control" exists-action="override"><value>no-store</value></set-header>
  <set-body>@((string)context.Variables["piiValidationResult"])</set-body>
</return-response>"""


def _language_url(language_name: str, api_version: str) -> str:
    if re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}[a-z0-9]", language_name) is None:
        raise ValueError("Invalid temporary Azure Language account name")
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:-preview)?", api_version) is None:
        raise ValueError("Invalid Azure Language API version")
    return f"https://{language_name}.cognitiveservices.azure.com/language/:analyze-text?api-version={api_version}"


def _operation_policy(inbound: str) -> str:
    policy = f"""<policies>
<inbound>
<base />
{inbound}
</inbound>
<backend><base /></backend>
<outbound><base /></outbound>
<on-error><base /></on-error>
</policies>"""
    ET.fromstring(policy)
    return policy


def _masking_fragment(language_target: str, *, source_comments: str) -> str:
    fragment = render_audit_policy(FRAGMENT.read_text(encoding="utf-8"), source_comments=source_comments).strip()
    language_marker = "__PII_MASKING_LANGUAGE_URL__"
    apply_marker = '<set-variable id="core-pii-masking-apply"'
    if (not fragment.startswith("<fragment>") or not fragment.endswith("</fragment>")
            or fragment.count(language_marker) != 1 or fragment.count(apply_marker) != 1):
        raise ValueError("Production PII fragment does not match the validation insertion points")
    fragment = fragment.replace(language_marker, escape(language_target))
    fragment = fragment.replace(apply_marker, CAPTURE_DOCUMENTS + apply_marker)
    # XML を再直列化せず、属性内の C# の改行とコメントを本体のまま保持する。
    ET.fromstring(fragment)
    return fragment


def masking_fragment(language_name: str, api_version: str, *, source_comments: str = "full") -> str:
    """本体の式に、検証用の Language 応答の採取処理だけを挿入する。"""
    return _masking_fragment(_language_url(language_name, api_version), source_comments=source_comments)


def _compact_expression(expression: str) -> str:
    if not expression.lstrip().startswith(("@{", "@(")):
        return expression

    # 文字列・文字リテラルの値と式のトークンを維持し、区切り記号に隣接する空白だけを詰める。
    parts = []
    position = 0
    for literal in C_SHARP_LITERALS.finditer(expression):
        parts.append(re.sub(r"\s*([()\[\]{},;])\s*", r"\1", expression[position:literal.start()]))
        parts.append(literal.group())
        position = literal.end()
    parts.append(re.sub(r"\s*([()\[\]{},;])\s*", r"\1", expression[position:]))
    return "".join(parts)


def _compact_policy_xml(node: ET.Element) -> str:
    # 属性を単引用符で囲むと、C# の文字列を囲む二重引用符を展開せずに保持できる。
    attributes = "".join(
        f" {name}='{escape(_compact_expression(value), XML_ATTRIBUTE_ESCAPES)}'"
        for name, value in node.attrib.items()
    )
    # APIM の式解析が C# の一文字リテラルに含まれる二重引用符を誤解しない形を保つ。
    attributes = attributes.replace('&apos;"&apos;', '&apos;&quot;&apos;')
    content = escape(_compact_expression((node.text or "").strip()))
    if len(node):
        content += "".join(
            "\n" + _compact_policy_xml(child) + escape((child.tail or "").strip())
            for child in node
        ) + "\n"
    if not content:
        return f"<{node.tag}{attributes}/>"
    return f"<{node.tag}{attributes}>{content}</{node.tag}>"


def _masking_setup(operation_id: str) -> str:
    if operation_id not in PROFILES:
        raise ValueError("Unknown PII validation operation")
    control = (f'{{&quot;piiMaskingOperations&quot;:'
               f'{{&quot;{operation_id}&quot;:&quot;{PROFILES[operation_id]}&quot;}}}}')
    return (
        f'<set-variable name="gatewayControlSettings" value="{control}" />\n'
        '<set-variable name="piiValidationDocuments" value="[]" />\n'
    )


def _within_policy_limit(policy: str) -> str:
    if len(policy.encode("utf-8")) > CONSUMPTION_POLICY_BYTES:
        raise ValueError("PII validation policy exceeds the APIM Consumption byte limit")
    return policy


def masking_policy(
    language_name: str, *, api_version: str = CURRENT_API_VERSION, operation_id: str = "responses"
) -> str:
    """本体の式を実行し、ダウンストリーム転送の直前に検証結果を返す。"""
    setup = _masking_setup(operation_id)
    fragment = masking_fragment(language_name, api_version, source_comments="omit")
    body = fragment[len("<fragment>"):-len("</fragment>")]
    policy = _operation_policy(setup + body + MASK_RESULT)
    return _within_policy_limit(_compact_policy_xml(ET.fromstring(policy)))


def probe_policy(language_name: str, api_version: str) -> str:
    """指定 API 版の実際の Text PII 応答を同じマネージド ID 経由で確認する。"""
    url = _language_url(language_name, api_version)
    fragment = ET.fromstring(FRAGMENT.read_text(encoding="utf-8"))
    identity = fragment.find(".//send-request/authentication-managed-identity")
    audience = identity.get("resource") if identity is not None else None
    if not audience:
        raise ValueError("Production PII fragment has no managed identity audience")
    return _operation_policy(f"""<set-variable name="piiProbeRequest" value="@{{
  try {{
    var raw = context.Request.Body.As&lt;string&gt;(preserveContent: true);
    var body = JObject.Parse(raw);
    if ((string)body[&quot;kind&quot;] == &quot;PiiEntityRecognition&quot;) {{ return raw; }}
  }} catch {{ }}
  return &quot;&quot;;
}}" />
<choose>
  <when condition="@(String.IsNullOrEmpty((string)context.Variables[&quot;piiProbeRequest&quot;]))">
    <return-response><set-status code="400" reason="Invalid PII validation request" /></return-response>
  </when>
</choose>
<send-request mode="new" response-variable-name="piiProbeResponse" timeout="20" ignore-error="true">
  <set-url>{url}</set-url>
  <set-method>POST</set-method>
  <set-header name="Content-Type" exists-action="override"><value>application/json</value></set-header>
  <set-body>@((string)context.Variables["piiProbeRequest"])</set-body>
  <authentication-managed-identity resource={quoteattr(audience)} />
</send-request>
<set-variable name="piiProbeStatus" value="@(context.Variables.GetValueOrDefault&lt;IResponse&gt;(&quot;piiProbeResponse&quot;)?.StatusCode ?? 503)" />
<set-variable name="piiProbeBody" value="@{{
  var response = context.Variables.GetValueOrDefault&lt;IResponse&gt;(&quot;piiProbeResponse&quot;);
  return response == null ? &quot;&quot; : response.Body.As&lt;string&gt;();
}}" />
<return-response>
  <set-status code="@((int)context.Variables[&quot;piiProbeStatus&quot;])" reason="Language PII validation" />
  <set-header name="Content-Type" exists-action="override"><value>application/json</value></set-header>
  <set-header name="Cache-Control" exists-action="override"><value>no-store</value></set-header>
  <set-body>@((string)context.Variables["piiProbeBody"])</set-body>
</return-response>""")
