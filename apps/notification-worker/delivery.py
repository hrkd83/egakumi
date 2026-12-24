"""Format only allow-listed messages and persist independent incident and delivery records."""
from datetime import timedelta, timezone
from uuid import uuid4

JST = timezone(timedelta(hours=9))
LEVELS = {"緊急": 4, "重大": 3, "警告": 2, "お知らせ": 1, "復旧": 0}
PROFILES = {"prod": "本番", "stg": "検証", "dev": "開発"}


def signal(key, title, detail, action, severity, *, event=False):
    return dict(key=key, title=title, detail=detail, action=action, severity=severity, event=event)


def _queue(state, subject, body):
    if len(subject) > 160 or len(body) > 4000 or any(ch in subject for ch in "\r\n"):
        raise ValueError("Invalid mail format")
    state.setdefault("outbox", []).append({
        "notificationId": str(uuid4()), "subject": subject, "body": body,
    })


def plan(state, profile, current, signals, daily=None):
    """A missing observation never confirms recovery. An event has no recovery lifecycle."""
    env = PROFILES[profile]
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
        subject = f"【{label}】【{env}】{item['title']}"
        body = [item["detail"], item["action"]]
        if previous and not item.get("event"):
            body.append(f"検知から {(stamp - previous['start']) // 60} 分")
        body.append(local.strftime("確認時刻　%Y年%m月%d日 %H時%M分（日本時間）"))
        _queue(state, subject, "\n".join(filter(None, body)))
    if daily and (local.hour, local.minute) >= (9, 30) and state.get("daily") != date:
        status, body = daily
        _queue(state, f"【証明書日報・{status}】【{env}】{local.month}月{local.day}日の有効期限と更新状況", body)
        state["daily"] = date


def dispatch(store, client, collect):
    """Save before submission, keep the same operation ID across transport failures."""
    from firewall_ca_shared import SharedStateConflict
    if store.read(missing_ok=True) is None:
        try:
            store.initialize({"schema": 1})
        except SharedStateConflict:
            pass
    with store.lease() as lease:
        snapshot = lease.read()
        state = snapshot.document
        if state.get("schema") != 1:
            raise ValueError("Unknown delivery state")
        def drain(current):
            while state.get("outbox"):
                lease.verify_held()
                client.send(state["outbox"][0])
                state["outbox"].pop(0)
                current = lease.replace(current, state)
            return current
        snapshot = drain(snapshot)
        signals, daily, failures = collect(client, state)
        plan(state, client.profile, client.current, signals, daily)
        snapshot = lease.replace(snapshot, state)
        drain(snapshot)
        if failures:
            raise RuntimeError("Incomplete observations")
