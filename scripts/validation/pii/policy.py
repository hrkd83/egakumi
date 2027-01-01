"""使い捨て APIM から検証用 Language にだけ接続するポリシーを生成する。"""

from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET
from xml.sax.saxutils import quoteattr


REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "apps/pii-relay"))
from pii_relay import pii_rules


LANGUAGE_AUDIENCE = "https://cognitiveservices.azure.com"


def _language_url(language_name: str) -> str:
    if re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}[a-z0-9]", language_name) is None:
        raise ValueError("Invalid temporary Azure Language account name")
    return f"https://{language_name}.cognitiveservices.azure.com/language/:analyze-text?api-version={pii_rules.API_VERSION}"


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


def probe_policy(language_name: str) -> str:
    """推論時の検出条件とカテゴリ単独の確認に共通の入口。置換はローカルで行う。"""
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
