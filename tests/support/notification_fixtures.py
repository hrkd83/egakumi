"""通知メールの表示と Azure ポータルへのリンクを検査するための合成データ。"""
import json
from uuid import UUID


def mail_environment():
    """送信ジョブの製品名、環境名、リンク先だけを返す。"""
    base = "/subscriptions/" + str(UUID(int=1)) + "/resourceGroups/"
    network = base + "rg-qa-sample-nw/providers/Microsoft.Network/"
    service = base + "rg-qa-sample-svc/providers/"
    monitor = base + "rg-qa-sample-monitor/providers/"
    storage = monitor + "Microsoft.Storage/storageAccounts/"
    resources = {
        "gateway": network + "applicationGateways/agw-qa-sample",
        "firewall": network + "azureFirewalls/afw-qa-sample",
        "apim": service + "Microsoft.ApiManagement/service/apim-qa-sample-abc123",
        "appi": monitor + "Microsoft.Insights/components/appi-qa-sample",
        "workspace": monitor + "Microsoft.OperationalInsights/workspaces/law-qa-sample",
        "auditPlatform": storage + "stqasampleplatform",
        "auditDocument": storage + "stqasampledocument",
        "auditFoundry": [storage + "stqasampleeast", storage + "stqasamplewest"],
        "certificateEnvironment": service + "Microsoft.App/managedEnvironments/cae-qa-sample-certificate",
        "certificateJobName": "caj-qa-sample-tls",
        "monitorJob": service + "Microsoft.App/jobs/job-qa-sample-notify",
        "senderJob": service + "Microsoft.App/jobs/job-qa-sample-mail",
        "watchJob": service + "Microsoft.App/jobs/job-qa-sample-watch",
        "firewallEnvironment": service + "Microsoft.App/managedEnvironments/cae-qa-sample-firewall-ca",
        "firewallJobs": ["caj-qa-sample-ca-" + kind for kind in ("scheduler", "issuer", "applier")],
        "payloadEventHub": monitor + "Microsoft.EventHub/namespaces/ehns-qa-sample-audit",
        "payloadAppName": "ca-qa-sample-audit",
        "payloadIndexJobName": "caj-qa-sample-audit-index",
    }
    return {
        "NOTIFICATION_PRODUCT_NAME": "sample",
        "NOTIFICATION_ENVIRONMENT_NAME": "qa",
        "NOTIFICATION_PORTAL_RESOURCES": json.dumps(resources),
    }
