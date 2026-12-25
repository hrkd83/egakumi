"""Format only allow-listed messages and persist independent incident and delivery records."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from math import isfinite
from uuid import UUID, uuid4

from firewall_ca_shared import SharedStateConflict, _encode as encode_blob

JST = timezone(timedelta(hours=9))
LEVELS = {"緊急": 4, "重大": 3, "警告": 2, "お知らせ": 1, "復旧": 0}
PROFILES = {"prod", "stg", "dev"}
RETRY_KEYS = {"submitAfter", "pollAfter"}


def signal(key, title, detail, action, severity, *, event=False, kind=None, fields=None):
    return dict(key=key, title=title, detail=detail, action=action, severity=severity, event=event, kind=kind, fields=fields)


def _mail(env, label, title, body, detail, action, *, rows=(), notes=()):
    subject = f"【{label}】【{env}】{title}"
    if len(subject) > 160 or len(body) > 4000 or any(ch in subject for ch in "\r\n"):
        raise ValueError("Invalid mail format")
    return dict(subject=subject, body=body, label=label, title=title, detail=detail,
                action=action, rows=rows, notes=notes)


def _alert(env, local, label, elapsed, title, detail, action):
    body = [detail, action]
    if elapsed is not None:
        body.append(f"検知から {elapsed} 分")
    body.append(local.strftime("確認時刻　%Y年%m月%d日 %H時%M分（日本時間）"))
    return _mail(env, label, title, "\n".join(filter(None, body)), detail, action)


def _daily(env, local, report):
    detail = {"正常": "すべての対象証明書に有効期限の警告はありません。",
              "更新中": "証明書の更新作業が進んでいます。",
              "要確認": "有効期限または更新処理に確認が必要な項目があります。",
              "確認不能": "証明書の期限または更新状況を確認できませんでした。"}[report.status]
    return _mail(env, "証明書日報・" + report.status, f"{local.month}月{local.day}日の有効期限と更新状況",
                 report.body, detail, report.action, rows=report.rows, notes=report.notes)


def record(stamp, kind, fields=None, level=None, elapsed=None, repeat=None):
    return {"notificationId": str(uuid4()), "at": stamp, "kind": kind, "fields": fields,
            "level": level, "elapsed": elapsed, "repeat": repeat, "state": "new"}


def _identifier(value):
    if not isinstance(value, str) or str(UUID(value)) != value or UUID(value).version != 4:
        raise ValueError("Invalid delivery identifier")


def health_signal(name, failed):
    title = {"monitor": "監視判定", "send": "メール送信", "watch": "通知基盤の死活確認"}[name]
    if failed:
        description = (title + "ジョブに異常があります", "実行に失敗したか、15分間正常終了を確認できません。",
                       "ジョブの実行履歴と未送信の通知を確認してください。")
    else:
        description = (title + "ジョブが復旧しました", "ジョブが正常終了しました。",
                       "障害中に未着の通知がなかったか確認してください。")
    return signal("health-" + name, *description, "重大" if failed else "復旧", kind="health." + name, fields=[])


def render(message, env):
    """Accept only enum values, observed times and numeric measurements from the private handoff."""
    import activity
    import certificates
    import platform_health
    if (not isinstance(message, dict) or message.keys() != {
            "notificationId", "at", "kind", "fields", "level", "elapsed", "repeat", "state"}
            or message["state"] not in ("new", "submitted", "failed")
            or type(message["at"]) is not int or not 0 < message["at"] < 2**33
            or not isinstance(message["kind"], str)):
        raise ValueError("Invalid notification record")
    _identifier(message["notificationId"])
    local = datetime.fromtimestamp(message["at"], JST)
    kind, fields = message["kind"], message["fields"]
    level, elapsed, repeat = message["level"], message["elapsed"], message["repeat"]
    if kind == "daily":
        if level is not None or elapsed is not None or repeat is not None:
            raise ValueError("Unexpected report metadata")
        report = certificates.UNAVAILABLE if fields is None else certificates.replay(local, fields)[1]
        return _daily(env, local, report)
    if (level not in LEVELS or (elapsed is not None and (type(elapsed) is not int or not 0 <= elapsed <= 10_000_000))
            or (repeat is not None and (elapsed is None or level == "復旧" or repeat not in LEVELS
                                        or LEVELS[repeat] < LEVELS[level]))):
        raise ValueError("Invalid incident status")
    family, code = kind.split(".")
    if family == "health":
        if fields != [] or level not in ("重大", "復旧"):
            raise ValueError("Invalid job health")
        item = health_signal(code, level == "重大")
        content = item["title"], item["detail"], item["action"]
    elif family == "certificate":
        if code.startswith("expiry-"):
            entries, _ = certificates.replay(local, fields)
            item, = [i for i in entries if i["key"] == code]
            content = item["title"], item["detail"], item["action"]
        else:
            if not isinstance(fields, dict):
                raise ValueError("Invalid certificate fields")
            content = certificates.describe(code, level, fields)
    else:
        if (not isinstance(fields, list) or len(fields) > 3
                or any(type(n) not in (float, int) or not 0 <= n <= 2**53 or not isfinite(n) for n in fields)):
            raise ValueError("Invalid measurements")
        module = {"platform": platform_health, "activity": activity}[family]
        content = module.describe(code, level, fields)
    return _alert(env, local, "継続・" + repeat if repeat else level, elapsed, *content)


def plan(state, profile, current, signals, daily=None, *, structured=False):
    """A missing observation never confirms recovery. An event has no recovery lifecycle."""
    env = profile
    stamp = int(current.timestamp())
    local = current.astimezone(JST)
    date = local.date().isoformat()
    incidents = state.setdefault("incidents", {})
    seen = state["seen"] = {k: t for k, t in state.get("seen", {}).items() if t > stamp - 3 * 86400}
    merged = {}
    for item in signals:
        key = item["key"]
        if key not in merged or LEVELS[item["severity"]] > LEVELS[merged[key]["severity"]]:
            merged[key] = item
    for key, item in merged.items():
        level = item["severity"]
        previous = incidents.get(key)
        label = level
        if item.get("event"):
            if key in seen:
                continue
            seen[key] = stamp
        elif level == "復旧":
            if previous is None:
                continue
            del incidents[key]
        else:
            escalation = previous and LEVELS[level] > LEVELS[previous["level"]]
            if previous and not escalation:
                if stamp < previous["next"]:
                    continue
                label = "継続・" + previous["level"]
            incidents[key] = {"level": level if not previous or escalation else previous["level"],
                              "start": previous["start"] if previous else stamp,
                              "next": stamp + (86400 if previous and not escalation else 3600)}
        elapsed = (stamp - previous["start"]) // 60 if previous and not item.get("event") else None
        if structured:
            repeat = previous["level"] if label != level else None
            notice = record(stamp, item["kind"], item["fields"], level, elapsed, repeat)
        else:
            notice = _alert(env, local, label, elapsed, item["title"], item["detail"], item["action"])
        state.setdefault("outbox", []).append(notice)
    if daily and (local.hour, local.minute) >= (9, 30) and state.get("daily") != date:
        notice = record(stamp, "daily", daily.fields) if structured else _daily(env, local, daily)
        state.setdefault("outbox", []).append(notice)
        state["daily"] = date


@contextmanager
def locked(store, initial):
    if store.read(missing_ok=True) is None:
        try:
            store.initialize({"schema": 1, **initial})
        except SharedStateConflict:
            pass
    with store.lease() as lease:
        snapshot = lease.read()
        if (not isinstance(snapshot.document, dict) or type(snapshot.document.get("schema")) is not int
                or snapshot.document["schema"] != 1):
            raise ValueError("Unexpected state schema")
        yield lease, snapshot


def validate_queue(data, profile):
    """Validate the complete handoff before enabling delivery or submitting its first item."""
    if (not isinstance(data, dict) or set(data) - RETRY_KEYS != {"schema", "messages", "receipt"}
            or type(data["schema"]) is not int or data["schema"] != 1 or not isinstance(data["messages"], list)):
        raise ValueError("Invalid delivery queue")
    for key in RETRY_KEYS.intersection(data):
        if type(data[key]) is not int or not 0 < data[key] < 2**33:
            raise ValueError("Invalid retry time")
    if data["receipt"] is not None:
        _identifier(data["receipt"])
    seen = set()
    for message in data["messages"]:
        try:
            render(message, profile)
        except (KeyError, TypeError, IndexError, OverflowError) as exc:
            raise ValueError("Invalid queued record") from exc
        if message["notificationId"] in seen:
            raise ValueError("Duplicate notification")
        seen.add(message["notificationId"])


@contextmanager
def queue(store, profile):
    with locked(store, {"messages": [], "receipt": None}) as (lease, snapshot):
        validate_queue(snapshot.document, profile)
        yield lease, snapshot


def enqueue(store, profile, messages, receipt=None):
    if not messages:
        raise ValueError("Missing outgoing notifications")
    identifiers = set()
    for item in messages:
        render(item, profile)
        if (item["state"] != "new"
                or item["notificationId"] in identifiers):
            raise ValueError("Invalid outgoing message")
        identifiers.add(item["notificationId"])
    with queue(store, profile) as (lease, snapshot):
        data = snapshot.document
        if receipt is not None:
            _identifier(receipt)
            if receipt == data["receipt"]:
                return
            data["receipt"] = receipt
        if any(item["notificationId"] in identifiers for item in data["messages"]):
            raise ValueError("Unexpected notification already in queue")
        data["messages"].extend(messages)
        # The producer must leave space for every intent and both rate limits.
        # If the batch does not fit, publish() retains its original receipt and outbox.
        encode_blob({**data, **dict.fromkeys(RETRY_KEYS, 2**33 - 1),
                     "messages": [dict(m, state="submitted") for m in data["messages"]]})
        lease.replace(snapshot, data)


def publish(store, outbox, client, collect):
    """Persist the observation and batch together, then recover an interrupted handoff by receipt."""
    with locked(store, {}) as (lease, snapshot):
        state = snapshot.document

        def flush(current):
            if state.get("outbox"):
                lease.verify_held()
                enqueue(outbox, client.profile, state["outbox"], state["receipt"])
                del state["outbox"], state["receipt"]
                return lease.replace(current, state)
            return current

        snapshot = flush(snapshot)
        signals, daily, failures = collect(client, state)
        plan(state, client.profile, client.current, signals, daily, structured=True)
        if state.get("outbox"):
            state["receipt"] = str(uuid4())
        flush(lease.replace(snapshot, state))
        if failures:
            raise RuntimeError("Incomplete observations")
