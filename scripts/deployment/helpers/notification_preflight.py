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
    _require(existing.get("workspaceId", "").casefold() == workspace.casefold()
             and set(existing) <= {"workspaceId", "logAnalyticsDestinationType", "logs", "metrics"}
             and existing.get("logAnalyticsDestinationType") == "Dedicated"
             and not any(entry["enabled"] for entry in existing.get("metrics", []))
             and all(entry.get("category") in {"ContainerAppConsoleLogs", "ContainerAppSystemLogs"}
                     and not entry.get("retentionPolicy", {}).get("enabled")
                     for entry in existing.get("logs", []) if entry["enabled"]),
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


def check_transition(phase, jobs, *, stem):
    """増分配備では指定から外した既存ジョブは停止されない。"""
    _require(phase in (None, "prepare", "link", "job", "probe", "standby", "live"),
             "Unexpected notification phase")
    storage = "st" + stem.replace("-", "") + "cert"
    blob = f"https://{storage}.blob.core.windows.net/"
    trial_url = blob + "notification-probe/queue.json"
    normal_url = blob + "notification-outbox/queue.json"
    if "notify" in jobs:
        _require(phase in ("job", "live"), "Reconcile the existing monitoring schedule first")
        values = _job_values(jobs["notify"], "notification-worker", ("Schedule",))
        _require(values.get("NOTIFICATION_STATE_URL") == blob + "notifications/state.json",
                 "Unexpected notification state location")
        if phase == "job":
            # 旧版の読取試行では MODE がなく、ENABLED=false のみを設定していた。
            _require(values.get("NOTIFICATION_MODE", "trial") == "trial"
                     and values.get("NOTIFICATION_ENABLED") == "false"
                     and "NOTIFICATION_OUTBOX_URL" not in values, "Stop active monitoring before a trial")
        else:
            _require(values.get("NOTIFICATION_MODE") == "monitor"
                     and values.get("NOTIFICATION_ENABLED") == "true"
                     and values.get("NOTIFICATION_OUTBOX_URL") == normal_url,
                     "Unexpected active notification monitor")
    if "probe" in jobs:
        _require(phase in ("probe", "standby"), "Clean up the existing probe before changing phases")
        values = _job_values(jobs["probe"], "notification-probe", ("Manual",))
        _require(values.get("NOTIFICATION_MODE") == "probe" and values.get("NOTIFICATION_ENABLED") == "true"
                 and values.get("NOTIFICATION_OUTBOX_URL") == trial_url, "Unexpected probe registration")
    if "mail" not in jobs:
        _require(phase not in ("standby", "live"), "Complete the probe and switch to standby before live")
        return
    _require(phase in ("probe", "standby", "live"), "Keep the existing sender network")
    mail = jobs["mail"]
    values = _job_values(mail, "notification-sender", ("Manual", "Schedule") if phase == "live" else ("Manual",))
    _require(values.get("NOTIFICATION_MODE") == "send" and values.get("NOTIFICATION_ENABLED") == "true",
             "Unexpected notification sender mode")
    trial = values.get("NOTIFICATION_PROBE_ONLY")
    _require(trial in ("true", "false")
             and values.get("NOTIFICATION_OUTBOX_URL") == (trial_url if trial == "true" else normal_url),
             "Check the sender's outbox and delivery mode")
    if phase == "probe":
        _require(trial == "true", "Do not redirect the regular sender to a probe")
    elif phase == "standby":
        _require(trial == "false" or "probe" in jobs, "Confirm the probe registration before standby")
    else:
        _require(trial == "false", "Switch the mail job to the regular queue before live")


def deployed(phase, jobs, *, stem, digest=None):
    """個別配備の完了を照合する。移行前の状態を配備済みと扱わない。"""
    check_transition(phase, jobs, stem=stem)
    expected = {"probe": {"mail", "probe"}, "standby": {"mail"},
                "live": {"notify", "mail"}, "job": {"notify"}}[phase]
    _require(expected <= set(jobs), "Complete the notification deployment separately")
    if "mail" in expected:
        values = _job_values(jobs["mail"], "notification-sender",
                             ("Schedule",) if phase == "live" else ("Manual",))
        _require(values["NOTIFICATION_PROBE_ONLY"] == ("true" if phase == "probe" else "false"),
                 "Complete the notification queue transition")
    if digest is not None:
        image = "acr" + stem.replace("-", "") + ".azurecr.io/notification-worker@" + digest
        for name in expected:
            _require(jobs[name]["template"]["containers"][0].get("image") == image,
                     "Check the notification image digest")


def _verify_probe_target(config, transport):
    """回収対象の印を上書きする前に、既存の試験資源がこの環境のものかを確認する。"""
    stem = config["resourceStem"]
    identity_kind = "Microsoft.ManagedIdentity/userAssignedIdentities"
    identity = cleanup._rg_id(config, "monitor") + f"/providers/{identity_kind}/id-{stem}-notify-probe"
    producer = cleanup._notification_read(transport, identity, "identity")
    if producer is not None:
        cleanup._notification_properties(config, identity, identity_kind, config["location"], producer)
    storage = (cleanup._rg_id(config, "svc") + "/providers/Microsoft.Storage/storageAccounts/st"
               + stem.replace("-", "") + "cert")
    trial = storage + "/blobServices/default/containers/notification-probe"
    container = cleanup._notification_read(transport, trial, "storage")
    if container is None:
        return
    account = cleanup._notification_read(transport, storage, "storage")
    cleanup._notification_properties(config, storage, "Microsoft.Storage/storageAccounts",
                                     config["location"], account, module="svc")
    props = container["properties"]
    _require(producer is not None and cleanup._same(container.get("id"), trial)
             and cleanup._same(container.get("type"), "Microsoft.Storage/storageAccounts/blobServices/containers")
             and props.get("metadata") == {"purpose": "notification-probe"} and props.get("publicAccess") == "None"
             and not props.get("hasImmutabilityPolicy") and not props.get("hasLegalHold"),
             "Do not overwrite an unverified probe container")
    return trial, producer["properties"].get("principalId")


def verify_probe_access(config, transport, assets):
    """登録用ID、試験コンテナーと割当2件を読み戻す。ジョブの配備結果は deployed で照合する。"""
    target = _verify_probe_target(config, transport)
    _require(target and target[1], "Missing probe identity or container")
    container, principal = target
    grants, _ = cleanup._notification_iam(config, transport, assets, probe_scope=container, probe_principal=principal)
    senders = [g["principalId"] for g in grants.values() if cleanup._same(g["scope"], assets[0])]
    trial = [g["principalId"] for g in grants.values() if cleanup._same(g["scope"], container)]
    _require(len(senders) == 1 and not cleanup._same(senders[0], principal)
             and len(trial) == 2 and all(any(cleanup._same(p, value) for value in trial)
                                         for p in (principal, senders[0])),
             "Confirm both probe grants and the dedicated sender")


def _verify_outbox(config, transport):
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
    _require(container and cleanup._same(container.get("id"), normal)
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
        for suffix in ("notify", "mail", "probe"):
            path = svc + "jobs/job-" + stem + "-" + suffix
            item = cleanup._notification_read(transport, path, "containerApps")
            if item is not None:
                cleanup._app_resource_owner(config, path, environment if suffix == "mail" else shared, item,
                                            code="notification-resource-mismatch")
                cleanup._verify_notification_job(config, path, item)
                jobs[suffix] = item["properties"]
        check_transition(phase, jobs, stem=stem)
        mail_environment = cleanup._notification_read(transport, environment, "containerApps")
        _require("mail" not in jobs or mail_environment is not None, "Confirm the delivery environment first")
        if mail_environment is not None:
            _require(phase in ("probe", "standby", "live"), "Keep the existing sender network")
            cleanup._portal_resource_owner(config, {
                "environmentId": environment, "subnetId": cleanup.subnet_resource_id(config, "mail"),
            }, "environment", mail_environment)
            name = environment + "/providers/Microsoft.Insights/diagnosticSettings/notification-sender"
            _delivery_settings(diagnostics._read_setting(transport, name),
                               monitor + "/providers/Microsoft.OperationalInsights/workspaces/law-" + stem)
        if not phase:
            return
        if phase == "probe":
            _verify_probe_target(config, transport)
        if phase == "live":
            _verify_outbox(config, transport)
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
