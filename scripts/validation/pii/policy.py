"""使い捨て APIM にだけ配備する、PII 検証操作のポリシーを生成する。"""

from pathlib import Path
import json
import re
import sys
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

from deployment.helpers.apim_audit import render_audit_policy


REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "apps/credential-broker"))
from credential_broker import pii_rules


FRAGMENT = REPO / "apps/api-gateway/policies/fragments/request/core-pii-masking/core-pii-masking.xml"
PROFILES = {"responses": "responses", "chat": "chat", "image": "prompt"}
CONSUMPTION_POLICY_BYTES = 16 * 1024
C_SHARP_LITERALS = re.compile(r'''@"(?:""|[^"])*"|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|/\*.*?\*/''', re.DOTALL)
XML_ATTRIBUTE_ESCAPES = {"'": "&apos;", "\n": "&#10;", "\t": "&#9;", "\r": "&#13;"}

# The verification group contains a disposable APIM and Language account, without the production Broker or Cosmos.
# Adapt this group's real Language reply to the Broker wire contract to exercise the production policy's receipt checks.
LANGUAGE_AUDIENCE = "https://cognitiveservices.azure.com"
VERIFY_REQUEST = """@{
  var input = JObject.Parse((string)context.Variables["gatewayPiiMaskSpanRequest"]);
  return new JObject(new JProperty("kind", "PiiEntityRecognition"),
    new JProperty("analysisInput", new JObject(new JProperty("documents", input["documents"]))),
    new JProperty("parameters", JObject.Parse(__PARAMETERS__))).ToString(Newtonsoft.Json.Formatting.None);
}"""
VERIFY_REPLY = """@{
  var response = context.Variables.GetValueOrDefault<IResponse>("gatewayPiiMaskSpanResponse");
  var body = response.Body.As<JObject>(preserveContent: true);
  var result = body["results"];
  if ((string)body["kind"] != "PiiEntityRecognitionResults" || (string)result?["modelVersion"] != __MODEL__
    || !(result["documents"] is JArray) || !(result["errors"] is JArray) || ((JArray)result["errors"]).Count != 0) { return ""; }
  var keep = new [] { __KEEP__ };
  var numericTypes = new [] { __NUMERIC_TYPES__ };
  var rows = new JArray();
  foreach (var doc in (JArray)result["documents"]) {
    if (!(doc["warnings"] is JArray) || ((JArray)doc["warnings"]).Count != 0 || !(doc["entities"] is JArray)) { return ""; }
    rows.Add(new JObject(new JProperty("id", doc["id"]), new JProperty("spans", new JArray(
      ((JArray)doc["entities"]).Where(e => !keep.Contains((string)e["category"])
        && !((string)e["category"] == "Numeric" && e["type"]?.Type == JTokenType.String
          && numericTypes.Contains((string)e["type"])))
        .Select(e => new JObject(new JProperty("offset", e["offset"]), new JProperty("length", e["length"])))))));
  }
  return new JObject(new JProperty("schemaVersion", 1), new JProperty("documents", rows)).ToString(Newtonsoft.Json.Formatting.None);
}"""
MASK_RESULT = """<set-variable name="piiValidationResult" value="@{
  var status = (int)context.Variables[&quot;gatewayPiiMaskStatus&quot;];
  var response = context.Variables.GetValueOrDefault&lt;IResponse&gt;(&quot;gatewayPiiMaskSpanResponse&quot;);
  var result = new JObject(new JProperty(&quot;maskingStatus&quot;, status),
    new JProperty(&quot;documents&quot;, response != null &amp;&amp; response.StatusCode == 200\n      ? response.Body.As&lt;JObject&gt;(preserveContent: true)[&quot;results&quot;]?[&quot;documents&quot;] : new JArray()));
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


def _language_url(language_name: str) -> str:
    if re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}[a-z0-9]", language_name) is None:
        raise ValueError("Invalid temporary Azure Language account name")
    return f"https://{language_name}.cognitiveservices.azure.com/language/:analyze-text?api-version={pii_rules.API_VERSION}"


def _operation_policy(inbound: str, *, setup: str = "") -> str:
    policy = f"""<policies>
<inbound>
{setup}<base />
{inbound}
</inbound>
<backend><base /></backend>
<outbound><base /></outbound>
<on-error><base /></on-error>
</policies>"""
    ET.fromstring(policy)
    return policy


def _masking_fragment(language_target: str, *, source_comments: str) -> ET.Element:
    root = ET.fromstring(render_audit_policy(FRAGMENT.read_text(encoding="utf-8"), source_comments=source_comments))
    requests = root.findall(".//send-request")
    if len(requests) != 1 or requests[0].get("response-variable-name") != "gatewayPiiMaskSpanResponse":
        raise ValueError("PII validation requires a single span service request")
    send = requests[0]
    send.find("set-url").text = language_target
    send.remove(send.find("./set-header[@name='X-Core-Broker-Key']"))
    parameters = json.dumps(pii_rules.PARAMETERS, ensure_ascii=False, separators=(",", ":"))
    send.find("set-body").text = VERIFY_REQUEST.replace("__PARAMETERS__", json.dumps(parameters, ensure_ascii=False))
    ET.SubElement(send, "authentication-managed-identity", {"resource": LANGUAGE_AUDIENCE})
    reply = root.find(".//set-variable[@name='gatewayPiiMaskSpanReply']")
    if reply is None:
        raise ValueError("Invalid PII verification adapter")
    expression = VERIFY_REPLY.replace("__MODEL__", json.dumps(pii_rules.MODEL_VERSION))
    expression = expression.replace("__KEEP__", ", ".join(map(json.dumps, sorted(pii_rules.PRESERVED_CATEGORIES))))
    numeric_types = ", ".join(map(json.dumps, pii_rules.NUMERIC_TYPES))
    reply.set("value", expression.replace("__NUMERIC_TYPES__", numeric_types))
    return root


def _compact_expression(expression: str) -> str:
    if not expression.lstrip().startswith(("@{", "@(")):
        return expression

    # リテラル内を変更せず、トークン間の空白を詰めて各スコープの容量内に収める。
    def compact_tokens(tokens: str) -> str:
        return re.sub(r"\s*(==|!=|&&|\|\||=>|\?\?|[()\[\]{},;])\s*", r"\1", re.sub(r"\s+", " ", tokens))

    parts = []
    position = 0
    for literal in C_SHARP_LITERALS.finditer(expression):
        parts.append(compact_tokens(expression[position:literal.start()]))
        parts.append(literal.group())
        position = literal.end()
    parts.append(compact_tokens(expression[position:]))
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
        '<set-variable name="gatewayDecision" value="{&quot;allowed&quot;:true,&quot;callerId&quot;:&quot;subscription:synthetic&quot;}" />\n'
    )


def _within_policy_limit(policy: str) -> str:
    if len(policy.encode("utf-8")) > CONSUMPTION_POLICY_BYTES:
        raise ValueError("PII validation policy exceeds the APIM Consumption byte limit")
    return policy


def _prepare_nodes(fragment):
    control, header, enabled = list(fragment)
    vocabulary, prepare, status, lookup = list(enabled.find("when"))
    if vocabulary.get("name") != "gatewayPiiVocabulary" or prepare.get("id") != "core-pii-masking-prepare" or lookup.tag != "choose":
        raise ValueError("PII validation requires the production extraction and lookup stages")
    return control, header, enabled.find("when").get("condition"), vocabulary, prepare, status, lookup


def masking_api_policy() -> str:
    """Share extraction at API scope, within the Consumption policy size limit for each scope."""
    source = render_audit_policy(FRAGMENT.read_text(encoding="utf-8"), source_comments="omit")
    _, _, _, _, prepare, _, _ = _prepare_nodes(ET.fromstring(source))
    # Both bypass requests and direct Language probes skip body extraction.
    choice = ET.Element("choose")
    permitted = ET.SubElement(choice, "when", {"condition": '@(context.Variables.GetValueOrDefault<int>("gatewayPiiMaskStatus", 204) == 200)'})
    permitted.append(prepare)
    return _within_policy_limit(_operation_policy(_compact_policy_xml(choice)))


def masking_policy(language_name: str, *, operation_id: str = "responses") -> str:
    """Exercise production request/response handling with the dedicated Language test adapter."""
    setup = _masking_setup(operation_id)
    fragment = _masking_fragment(_language_url(language_name), source_comments="omit")
    control, header, enabled, vocabulary, _, status, lookup = _prepare_nodes(fragment)
    choice = ET.Element("choose")
    run = ET.SubElement(choice, "when", {"condition": enabled})
    run.extend((status, lookup))
    setup += _compact_policy_xml(control) + _compact_policy_xml(header) + _compact_policy_xml(vocabulary)
    return _within_policy_limit(_operation_policy(_compact_policy_xml(choice) + MASK_RESULT, setup=setup))


def probe_policy(language_name: str) -> str:
    """現行 API で明示したカテゴリだけの応答を切り分ける。"""
    url = _language_url(language_name)
    audience = LANGUAGE_AUDIENCE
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
