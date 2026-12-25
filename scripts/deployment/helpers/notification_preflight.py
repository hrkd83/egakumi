"""増分配備で稼働中のジョブを取り残したり配信先を変更したりしないための照合。"""
from . import cleanup, diagnostics


class NotificationConflict(ValueError):
    """配備先の識別情報をエラーメッセージに含めない。"""


def _require(valid, message):
    if not valid:
        raise NotificationConflict(message)


def _delivery_settings(existing, workspace):
    if existing is None:
        return
    # Container Apps は専用テーブル使用時も保存形式を null で返すことがある。
    # その場合は配備したログ2種が両方有効な場合だけ受け入れる。
    destination = existing.get("logAnalyticsDestinationType")
    categories = {"ContainerAppConsoleLogs", "ContainerAppSystemLogs"}
    enabled = [entry for entry in existing.get("logs", []) if entry["enabled"]]
    _require(existing.get("workspaceId", "").casefold() == workspace.casefold()
             and set(existing) <= {"workspaceId", "logAnalyticsDestinationType", "logs", "metrics"}
             and (destination == "Dedicated" or destination is None
                  and {entry.get("category") for entry in enabled} == categories)
             and not any(entry["enabled"] for entry in existing.get("metrics", []))
             and all(entry.get("category") in categories
                     and not entry.get("retentionPolicy", {}).get("enabled")
                     for entry in enabled),
             "Preserve the existing notification diagnostics before deploying")


def _job_values(job, name, triggers):
    """Azure が返すジョブから、判定に必要な平文の設定だけを読む。"""
    _require(isinstance(job, dict) and job.get("provisioningState") == "Succeeded",
             "Wait for the existing notification job to finish provisioning")
    configuration = job.get("configuration")
    _require(isinstance(configuration, dict) and configuration.get("triggerType") in triggers,
             "Unexpected notification job trigger")
    template = job.get("template")
    containers = template.get("containers") if isinstance(template, dict) else None
    _require(isinstance(containers, list) and len(containers) == 1 and isinstance(containers[0], dict)
             and containers[0].get("name") == name, "Unexpected notification container")
    entries = containers[0].get("env")
    _require(isinstance(entries, list) and all(isinstance(v, dict) and isinstance(v.get("name"), str)
             for v in entries), "Unexpected notification environment")
    values = {v["name"]: v.get("value") for v in entries}
    _require(len(values) == len(entries), "Duplicate notification job settings")
    return values


_JOBS = {
    "notify": ("notification-worker", "monitor"),
    "mail": ("notification-sender", "send"),
    "watch": ("notification-watch", "watch"),
}


def check_transition(phase, jobs, *, stem):
    """初回と増分配備の中断からの再開を許可する。キューの転用はしない。"""
    _require(phase in (None, "prepare", "link", "live"), "Unexpected notification phase")
    _require(not jobs or phase == "live" and jobs.keys() <= _JOBS.keys(),
             "Reconcile existing notification jobs first")
    storage = "st" + stem.replace("-", "") + "cert"
    blob = f"https://{storage}.blob.core.windows.net/"
    for name, job in jobs.items():
        container, mode = _JOBS[name]
        triggers = ("Schedule", "Manual") if name == "mail" else ("Schedule",)
        values = _job_values(job, container, triggers)
        _require(values.get("NOTIFICATION_MODE") == mode and values.get("NOTIFICATION_ENABLED") == "true"
                 and values.get("NOTIFICATION_PROBE_ONLY", "false") == "false"
                 and values.get("NOTIFICATION_OUTBOX_URL") == blob + "notification-outbox/queue.json",
                 "Unexpected delivery mode or queue")
        if name == "notify":
            _require(values.get("NOTIFICATION_STATE_URL") == blob + "notifications/state.json",
                     "Unexpected notification state location")


def deployed(phase, jobs, *, stem, digest=None):
    """中断状態と配備の完了を区別する。"""
    check_transition(phase, jobs, stem=stem)
    _require(phase == "live" and jobs.keys() == _JOBS.keys(), "Complete notification deployment first")
    for name, (container, _) in _JOBS.items():
        _job_values(jobs[name], container, ("Schedule",))
        if digest is not None:
            image = "acr" + stem.replace("-", "") + ".azurecr.io/notification-worker@" + digest
            _require(jobs[name]["template"]["containers"][0].get("image") == image,
                     "Check the notification image digest")


def _verify_outbox(config, transport, *, required):
    """登録ジョブの削除後に回収が中断した場合も、運用開始へ進めない。"""
    service = cleanup._rg_id(config, "svc")
    stem = config["resourceStem"]
    identity = (cleanup._rg_id(config, "monitor") + "/providers/Microsoft.ManagedIdentity/"
                + "userAssignedIdentities/id-" + stem + "-notify-probe")
    base = (service + "/providers/Microsoft.Storage/storageAccounts/st" + stem.replace("-", "")
            + "cert/blobServices/default/containers/")
    trial = base + "notification-probe"
    normal = base + "notification-outbox"
    _require(cleanup._notification_read(transport, identity, "identity") is None
             and cleanup._notification_read(transport, trial, "storage") is None,
             "Finish removing the probe identity and container before live")
    container = cleanup._notification_read(transport, normal, "storage")
    _require((not required and container is None) or container and cleanup._same(container.get("id"), normal)
             and cleanup._same(container.get("type"), "Microsoft.Storage/storageAccounts/blobServices/containers")
             and container["properties"].get("publicAccess") == "None",
             "Confirm the private notification outbox before live")
    assignments = service + "/providers/Microsoft.Authorization/roleAssignments"
    for grant in cleanup._notification_collection(transport, assignments, "authorization"):
        scope = grant["properties"]["scope"]
        _require(isinstance(scope, str) and scope and not cleanup._same(scope, trial),
                 "Finish removing the probe assignments before live")


def verify(config, transport):
    phase = config.get("monitoring", {}).get("notificationSettings", {}).get("phase")
    stem = config["resourceStem"]
    svc = cleanup._rg_id(config, "svc") + "/providers/Microsoft.App/"
    monitor = cleanup._rg_id(config, "monitor")
    try:
        jobs = {}
        environment = svc + "managedEnvironments/cae-" + stem + "-mail"
        shared = svc + "managedEnvironments/cae-" + stem + "-certificate"
        for suffix in (*_JOBS, "probe"):
            path = svc + "jobs/job-" + stem + "-" + suffix
            item = cleanup._notification_read(transport, path, "containerApps")
            if item is not None:
                cleanup._app_resource_owner(config, path, environment if suffix in ("mail", "watch") else shared, item,
                                            code="notification-resource-mismatch")
                cleanup._verify_notification_job(config, path, item)
                jobs[suffix] = item["properties"]
        check_transition(phase, jobs, stem=stem)
        mail_environment = cleanup._notification_read(transport, environment, "containerApps")
        _require("mail" not in jobs and "watch" not in jobs or mail_environment is not None, "Confirm the delivery environment first")
        if mail_environment is not None:
            _require(phase == "live", "Keep the existing sender network")
            cleanup._portal_resource_owner(config, {
                "environmentId": environment, "subnetId": cleanup.subnet_resource_id(config, "mail"),
            }, "environment", mail_environment)
            name = environment + "/providers/Microsoft.Insights/diagnosticSettings/notification-sender"
            _delivery_settings(diagnostics._read_setting(transport, name, preserve_destination_type=True),
                               monitor + "/providers/Microsoft.OperationalInsights/workspaces/law-" + stem)
        if not phase:
            return
        if phase == "live":
            _verify_outbox(config, transport, required=bool(jobs))
        assets = cleanup._notification_mail(config, transport)
        linked = any("/communicationservices/" in path.casefold() for path in assets)
        if phase == "prepare":
            _require(not linked, "Do not reset a linked domain to preparation")
            return
        _require(linked or phase == "link", "Link the dedicated communication service first")
        domains = [path for path in assets if "/domains/" in path.casefold()
                   and "/senderusernames/" not in path.casefold()]
        _require(len(domains) == 1, "Expected one owned notification domain")
        domain = cleanup._notification_read(transport, domains[0], "communication")
        states = domain["properties"]["verificationStates"]
        _require(all(states[key]["status"] == "Verified" for key in ("Domain", "SPF", "DKIM", "DKIM2")),
                 "Complete all four DNS checks before continuing")
        return jobs, assets
    except (cleanup.CleanupError, diagnostics.DiagnosticPreservationError, KeyError, TypeError, AttributeError):
        raise NotificationConflict("Check ownership, DNS and the existing notification deployment") from None
