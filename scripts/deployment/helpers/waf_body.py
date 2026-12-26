"""正式な操作経路で、WAFの本文検査と提供元の受付可否を分離する。"""
from __future__ import annotations

import copy
import json
import re

from .paths import REPOSITORY
from .portal_gateway import _writable_policy


INPUT_CONTRACTS = REPOSITORY / "apps/api-gateway/waf-input-contracts.json"
DISABLED_GATEWAY_PROFILES = frozenset(
    json.loads(INPUT_CONTRACTS.read_text(encoding="utf-8"))["disabledGatewayProfiles"]
)

AI_BODY_SETTINGS = {
    "mode": "Prevention",
    "maxRequestBodySizeInKb": 2000,
    "requestBodyInspectLimitInKB": 2000,
    "requestBodyEnforcement": False,
    "fileUploadEnforcement": False,
}


def ai_body_settings(settings, profile_name=None):
    """Keep Prevention and separate the per-route inspection choice from size enforcement."""
    return {**copy.deepcopy(settings), **AI_BODY_SETTINGS,
            "requestBodyCheck": profile_name not in DISABLED_GATEWAY_PROFILES}


def portal_document_profile(profile):
    """Raw MIME/body adjustments belong only to the one Portal upload path."""
    return (profile.get("name") == "p-document-upload" and profile.get("scope") == "portal"
            and profile.get("paths") == ["/api/tools/documents"])


def speech_content_type_paths(config):
    """公開するAzure SpeechのSSML/WAV契約から、専用ポリシーの完全パスを決める。"""
    from validation.waf_contracts import require_unique_body_paths
    apis = config.get('apiDefinitions', [])
    definitions = [api for api in apis if api.get('name') == 'azure-speech-v1']
    if len(definitions) > 1:
        raise ValueError('Gateway Speech API definition is duplicated')
    paths = []
    for api in definitions:
        prefix = api.get('path', '')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./-]*', prefix) or any(part in ('', '.', '..') for part in prefix.split('/')):
            raise ValueError('Gateway Speech WAF requires an exact API prefix')
        constraints = api.get('authorization', {}).get('operationConstraints', {})
        expected = {'tts': ('/synthesize', 'text', 'application/ssml+xml'),
                    'stt': ('/recognize', 'binary', 'audio/wav')}
        for operation in api.get('operations', []):
            if operation.get('name') not in expected:
                continue
            route, body_format, mime = expected[operation['name']]
            constraint = constraints.get(operation['name'], {})
            if (api.get('apiType', 'http') != 'http' or operation.get('method') != 'POST'
                    or operation.get('urlTemplate') != route or constraint.get('kind') != 'registeredOperation'
                    or constraint.get('bodyFormat') != body_format or constraint.get('contentTypes') != [mime]):
                raise ValueError('Gateway Speech WAF requires the canonical SSML/WAV POST contract')
            paths.append('/' + prefix + route)
    require_unique_body_paths(apis, paths)
    return sorted(paths)


def managed_ai_paths(config):
    """Return published Gateway paths with managed AI body policies.

    This helper uses raw API contracts and has no configuration-loader dependency.
    Authentication, administration, custom and unexpanded routes never receive the
    standard AI exception merely because they share an API prefix.
    """
    # Import lazily: the public contract renderer has no configuration-loader
    # dependency. Resolve deployment URLs from selected canonical operations,
    # so adding a model does not require another WAF selector/model allowlist.
    from validation.waf_contracts import model_operation_waf_path, require_source_routes
    manifest = require_source_routes(config.get("apiDefinitions", []))
    standard = {path for profile in manifest["profiles"] if profile["scope"] == "gateway"
                and profile["name"] not in ("g-document-status", "g-realtime-ticket")
                for path in profile["paths"]}
    selected = set(speech_content_type_paths(config))
    for api in config.get("apiDefinitions", []):
        prefix = api.get("path", "")
        if (not isinstance(prefix, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]*", prefix)
                or any(part in ("", ".", "..") for part in prefix.split("/"))):
            continue
        mcp_path = api.get("mcp", {}).get("path")
        if isinstance(mcp_path, str):
            mcp_path = "/" + mcp_path.strip("/") + "/mcp"
            if mcp_path in standard:
                selected.add(mcp_path)
        constraints = api.get("authorization", {}).get("operationConstraints", {})
        for operation in api.get("operations", []):
            route = operation.get("urlTemplate", "")
            constraint = constraints.get(operation.get("name"), {})
            path = "/" + prefix + route
            model_waf_path = model_operation_waf_path(api, operation, constraint)
            if model_waf_path in standard:
                selected.add(model_waf_path)
            candidates = [path]
            if model_waf_path:
                candidates = []
            elif "{deployment}" in path:
                candidates = [path.replace("{deployment}", model) for model in constraint.get("allowedModels", [])
                              if isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", model)]
            selected.update(value for value in candidates
                            if re.fullmatch(r"/[A-Za-z0-9_./-]+", value) and value in standard)
            if operation.get("method") != "POST":
                continue
            if (api.get("name") == "document-analysis-v1" and prefix == "tools/documents/v1"
                    and operation.get("name") == "analyze_document" and route == "/analyze"
                    and constraint.get("kind") == "documentAnalysis" and constraint.get("bodyFormat") == "binary"):
                selected.add(path)
    return selected


CONTENT_TYPE_RULE_ID = "920420"
RAW_CONTROLS = REPOSITORY / "apps/api-gateway/waf-raw-body-controls.json"
JSON_CONTROLS = REPOSITORY / "apps/api-gateway/waf-json-content-controls.json"


def speech_content_policy(source):
    """SpeechのSSML/WAVは本文検査を外し、非本文の管理規則を維持する。"""
    desired = _content_type_policy(source, 'Gateway Speech')
    properties = desired['properties']
    settings = properties['policySettings']
    if settings.get('mode') != 'Prevention' or settings.get('requestBodyCheck') is not True:
        raise ValueError('Speech WAF requires a Prevention baseline with body inspection')
    rule_set = next(item for item in properties['managedRules']['managedRuleSets']
                    if item.get('ruleSetType') == 'OWASP' and item.get('ruleSetVersion') == '3.2')
    for group in rule_set.get('ruleGroupOverrides', []):
        if group.get('ruleGroupName') == 'REQUEST-930-APPLICATION-ATTACK-LFI':
            if not group.get('rules') or any(rule.get('ruleId') in ('930100', '930110')
                                             and rule.get('state') == 'Disabled' for rule in group['rules']):
                raise ValueError('Speech WAF must retain traversal rules 930100 and 930110')
    properties['policySettings'] = ai_body_settings(settings, 'g-speech')
    return desired


def _content_type_policy(source, label):
    """Replace only the case-sensitive managed MIME allowlist check."""
    desired = _writable_policy(source)
    properties = desired.get('properties', {})
    if properties.get('policySettings', {}).get('state') != 'Enabled':
        raise ValueError(label + ' requires the existing enabled WAF policy')
    selected = [item for item in properties.get('managedRules', {}).get('managedRuleSets', [])
                if item.get('ruleSetType') == 'OWASP' and item.get('ruleSetVersion') == '3.2']
    if len(selected) != 1:
        raise ValueError(label + ' requires the existing OWASP 3.2 rule set')
    groups = selected[0].setdefault('ruleGroupOverrides', [])
    matching = [group for group in groups if group.get('ruleGroupName') == 'REQUEST-920-PROTOCOL-ENFORCEMENT']
    if len(matching) > 1:
        raise ValueError(label + ' protocol enforcement overrides are duplicated')
    if matching:
        group = matching[0]
        # グループ全体の無効化を引き継ぐと920470等も失われるため、明示的な規則一覧を必要とします。
        if not isinstance(group.get('rules'), list) or not group['rules']:
            raise ValueError(label + ' requires individual protocol enforcement rules')
    else:
        group = {'ruleGroupName': 'REQUEST-920-PROTOCOL-ENFORCEMENT', 'rules': []}
        groups.append(group)
    rules = group['rules']
    if any(rule.get('ruleId') == '920470' and rule.get('state') == 'Disabled' for rule in rules):
        raise ValueError(label + ' must retain Content-Type syntax inspection (920470)')
    matching = [rule for rule in rules if rule.get('ruleId') == CONTENT_TYPE_RULE_ID]
    if len(matching) > 1:
        raise ValueError(label + ' content type override is duplicated')
    if matching:
        matching[0]['state'] = 'Disabled'
    else:
        rules.append({'ruleId': CONTENT_TYPE_RULE_ID, 'state': 'Disabled'})
    return desired


def _ai_content_type_spec(profile):
    """Select a MIME contract only for its canonical published path subset."""
    controls = json.loads(JSON_CONTROLS.read_text(encoding='utf-8'))
    paths = profile.get('paths')
    if isinstance(paths, list) and paths:
        matches = [item for item in controls['profiles']
                   if profile.get('name') == item['name'] and profile.get('scope') == item['scope']
                   and set(paths) <= set(item['paths'])]
        if len(matches) == 1:
            return controls, matches[0]
    return None


def ai_content_type_profile(profile):
    """Identify an owned JSON-capable policy without widening its path scope."""
    return _ai_content_type_spec(profile) is not None


def ai_content_type_policy(source, profile):
    """Apply the header Block independently of the target body inspection setting.

    Shared image/speech policies retain their JSON and multipart MIME union.
    An absent/empty header is left to the existing protocol/application rules,
    so bodyless MCP GET/DELETE requests do not acquire a MIME requirement.
    The Block does not rewrite headers or exempt more body data from inspection.
    """
    selected = _ai_content_type_spec(profile)
    if selected is None:
        raise ValueError('AI content type requires a canonical JSON-capable profile')
    controls, contract = selected
    formats = [item for item in controls['formats'] if item['name'] == contract['format']]
    if len(formats) != 1:
        raise ValueError('AI content type requires one canonical MIME format')
    desired = _content_type_policy(source, 'AI content type')
    properties = desired['properties']
    settings = properties.get('policySettings', {})
    if settings.get('mode') != 'Prevention' or settings.get('requestBodyCheck') is not True:
        raise ValueError('AI content type requires Prevention mode and body inspection')
    spec = controls['rule']
    custom = properties.setdefault('customRules', [])
    if any(rule.get('name') == spec['name'] for rule in custom):
        raise ValueError('AI content type custom rule name is already owned')
    used = {rule.get('priority') for rule in custom}
    priority = next((value for value in range(1, 101) if value not in used), None)
    if priority is None:
        raise ValueError('AI content type has insufficient custom rule priorities')
    variable = {'variableName': spec['variableName'], 'selector': spec['selector']}
    custom.append({'name': spec['name'], 'priority': priority, 'ruleType': 'MatchRule',
        'state': 'Enabled', 'action': 'Block', 'matchConditions': [{
            'matchVariables': [copy.deepcopy(variable)],
            'operator': 'Regex', 'negationConditon': False, 'matchValues': [spec['presentPattern']],
            'transforms': spec['transforms']}, {
            'matchVariables': [copy.deepcopy(variable)],
            'operator': 'Regex', 'negationConditon': True, 'matchValues': [formats[0]['pattern']],
            'transforms': spec['transforms']}]})
    return desired


def raw_body_policy(source):
    """Allow opaque body bytes while retaining traversal checks outside the body.

    XML/raw body field exclusions are unsupported. Only 930110 is adjusted;
    930100 and every other managed rule remain enabled. These controls cover
    literal and common percent-encoded traversal, not every CRS normalization.
    """
    desired = _content_type_policy(source, 'Document upload')
    properties = desired['properties']
    settings = properties.get('policySettings', {})
    if settings.get('mode') != 'Prevention' or settings.get('requestBodyCheck') is not True:
        raise ValueError('Raw data WAF requires Prevention mode and body inspection')
    properties['policySettings'] = ai_body_settings(settings)
    rule_set = next(item for item in properties['managedRules']['managedRuleSets'] if item.get('ruleSetType') == 'OWASP')
    groups = rule_set.setdefault('ruleGroupOverrides', [])
    selected = [group for group in groups if group.get('ruleGroupName') == 'REQUEST-930-APPLICATION-ATTACK-LFI']
    if len(selected) > 1 or (selected and not selected[0].get('rules')):
        raise ValueError('Raw data WAF requires individual LFI rule overrides')
    if selected:
        group = selected[0]
    else:
        group = {'ruleGroupName': 'REQUEST-930-APPLICATION-ATTACK-LFI', 'rules': []}
        groups.append(group)
    if any(rule.get('ruleId') == '930100' and rule.get('state') == 'Disabled' for rule in group['rules']):
        raise ValueError('Raw data WAF must retain encoded traversal rule 930100')
    matching = [rule for rule in group['rules'] if rule.get('ruleId') == '930110']
    if len(matching) > 1:
        raise ValueError('Raw data WAF traversal override is duplicated')
    if matching:
        matching[0]['state'] = 'Disabled'
    else:
        group['rules'].append({'ruleId': '930110', 'state': 'Disabled'})
    controls = json.loads(RAW_CONTROLS.read_text(encoding='utf-8'))
    custom = properties.setdefault('customRules', [])
    specs = list(controls['rules'])
    names = {item['name'] for item in specs}
    if any(item.get('name') in names for item in custom):
        raise ValueError('Raw data WAF custom rule name is already owned')
    used = {item.get('priority') for item in custom}
    available = [value for value in range(1, 101) if value not in used]
    if len(available) < len(specs):
        raise ValueError('Raw data WAF has insufficient custom rule priorities')
    for spec, priority in zip(specs, available):
        conditions = [{
            'matchVariables': [{'variableName': spec['variableName']}], 'operator': 'Regex',
            'negationConditon': False, 'matchValues': [spec.get('pattern', controls['pattern'])],
            'transforms': spec.get('transforms', controls['transforms'])}]
        custom.append({'name': spec['name'], 'priority': priority, 'ruleType': 'MatchRule',
            'state': 'Enabled', 'action': 'Block', 'matchConditions': conditions})
    return desired
