"""One bounded, managed-identity execution of the Japanese monitoring job."""
import hashlib
import json
import os
import re
import socket
import ssl
import sys
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from urllib.parse import urlencode, urlsplit
from uuid import UUID

sys.dont_write_bytecode = True

from firewall_ca_shared import BlobState, SharedStateError, SharedStateSizeError, STORAGE_API, STORAGE_AUDIENCE, authorization
from delivery import health_signal, locked, plan, publish, validate_queue
import mailer
import activity
import certificates
import platform_health


ARM = "https://management.azure.com"
API = ARM + "/"


class Client(mailer.Identity):
    audiences = (API, STORAGE_AUDIENCE)

    def __init__(self, env):
        super().__init__(env)
        self.subscription = str(UUID(env["NOTIFICATION_SUBSCRIPTION_ID"]))
        self.group = env["NOTIFICATION_RESOURCE_GROUP"]
        self.stem = env["NOTIFICATION_STEM"]
        self.workspace = env["NOTIFICATION_WORKSPACE_ID"]
        self.targets = json.loads(env["NOTIFICATION_TARGETS"])
        if (env.get("NOTIFICATION_MODE") != "monitor" or env.get("NOTIFICATION_ENABLED") != "true"
                or not re.fullmatch(r"[a-z0-9-]{1,64}", self.stem)
                or not re.fullmatch(r"[a-zA-Z0-9_.-]+", self.group)):
            raise ValueError("Unexpected delivery configuration")
        for name, value in self.targets.items():
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, bool):
                    continue
                if not isinstance(item, str) or not re.fullmatch(r"[a-zA-Z0-9_.()/\-]*", item):
                    raise ValueError("Unexpected resource")
                if item.startswith("/") and not self.in_scope(item):
                    raise ValueError("Unexpected resource scope")
        if not self.in_scope(self.workspace):
            raise ValueError("Unexpected workspace")

    def in_scope(self, path):
        return (path.lower().startswith("/subscriptions/" + self.subscription + "/resourcegroups/")
                and re.fullmatch(r"/[a-zA-Z0-9_.()/\-]+", path) and ".." not in path and "//" not in path)

    def request(self, url, audience, body=None):
        if audience != API or not url.startswith(API):
            raise ValueError("Unexpected monitoring endpoint")
        headers = {**authorization(self.token(audience)), "Content-Type": "application/json"}
        code, _, raw = self.http.request("GET" if body is None else "POST", url, headers=headers,
                                         body=None if body is None else json.dumps(body).encode(),
                                         timeout=15, limit=4 * 1024 * 1024)
        if code != 200:
            raise RuntimeError("Request failed")
        return json.loads(raw) if raw else {}

    def arm(self, path, api_version, **params):
        if not self.in_scope(path):
            raise ValueError("Unexpected resource scope")
        result = self.request(ARM + path + "?" + urlencode({**params, "api-version": api_version}), API)
        if result.get("nextLink"):
            raise ValueError("Incomplete management result")
        return result

    def logs(self, kql):
        result = self.request(ARM + self.workspace + "/query?api-version=2017-10-01", API, {"query": kql})
        if result.get("error") or len(result["tables"]) != 1:
            raise ValueError("Incomplete observations")
        table = result["tables"][0]
        names = [column["name"] for column in table["columns"]]
        return [dict(zip(names, row, strict=True)) for row in table["rows"]]

    def series(self, resource_id, metric, minutes, aggregation="Average", dimension=None):
        # Use closed one-minute buckets. A partial/missing minute must stay unknown.
        end = self.current.replace(second=0, microsecond=0) - timedelta(minutes=1)
        start = end - timedelta(minutes=minutes)
        # The Metrics API expects UTC interval endpoints with a trailing Z.
        timespan = "/".join(t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for t in (start, end))
        opts = dict(metricnames=metric, interval="PT1M", aggregation=aggregation, timespan=timespan)
        if dimension:
            opts["$filter"] = dimension + " eq '*'"
        result = self.arm(resource_id + "/providers/Microsoft.Insights/metrics", "2023-10-01", **opts)
        series = {}
        for entry in result["value"]:
            for group in entry["timeseries"]:
                labels = {v["name"]["value"].lower(): v["value"] for v in group.get("metadatavalues", [])}
                label = labels[dimension.lower()] if dimension else "all"
                if label in series:
                    raise ValueError("Unexpected metric dimensions")
                samples = series[label] = [None] * minutes
                for row in group["data"]:
                    time = datetime.fromisoformat(row["timeStamp"].replace("Z", "+00:00"))
                    index = int((time - start).total_seconds() // 60)
                    if 0 <= index < minutes:
                        samples[index] = row.get(aggregation.lower())
        return series

    def metrics(self, resource_id, metric, minutes, aggregation="Average"):
        return self.series(resource_id, metric, minutes, aggregation).get("all", [None] * minutes)

    def serving_tls(self, expires, expected):
        if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected):
            return None
        context = ssl.create_default_context()
        for name in ("gatewayPublicHost", "portalPublicHost"):
            hostname = self.targets[name]
            if not re.fullmatch(r"[a-z0-9.-]+", hostname):
                raise ValueError("Unexpected TLS host")
            try:
                with socket.create_connection((hostname, 443), timeout=6) as raw:
                    with context.wrap_socket(raw, server_hostname=hostname) as peer:
                        if (ssl.cert_time_to_seconds(peer.getpeercert()["notAfter"]) != expires
                                or hashlib.sha256(peer.getpeercert(binary_form=True)).hexdigest() != expected):
                            return False
            except OSError:
                return False
        return True


def collect(client, state):
    events, daily, errors = [], None, []
    for module in (certificates, platform_health, activity):
        try:
            options = {"failures": errors} if module in (platform_health, activity) else {}
            result = module.evaluate(client, state.setdefault(module.__name__, {}), client.current, **options)
            if module is certificates:
                result, daily = result
            events.extend(result)
        except Exception:
            errors.append(module.__name__)
            if module is certificates:
                daily = certificates.UNAVAILABLE
    return events, daily, errors


def _outbox(env, identity):
    url = env["NOTIFICATION_OUTBOX_URL"]
    endpoint = urlsplit(url)
    if (not re.fullmatch(r"[a-z0-9]{3,24}\.blob\.core\.windows\.net", endpoint.netloc)
            or url != f"https://{endpoint.netloc}/notification-outbox/queue.json"):
        raise ValueError("Unexpected handoff URL")
    base = url.removesuffix("/queue.json")
    status, headers, _ = identity.http.request(
        "GET", base + "?restype=container&comp=metadata", timeout=10,
        headers={**authorization(identity.token(STORAGE_AUDIENCE)),
                 "x-ms-date": formatdate(usegmt=True), "x-ms-version": STORAGE_API})
    mode = headers.get("x-ms-meta-delivery")
    if status != 200 or mode not in ("paused", "live"):
        raise ValueError("Unknown delivery state")

    def store(name):
        return BlobState(base + "/" + name + ".json", token=lambda: identity.token(STORAGE_AUDIENCE))

    return store, mode == "live"


def _heartbeat(store, name, stamp, failed):
    # Each job only writes its own timestamp. A late run cannot undo a newer result.
    with locked(store("beat-" + name), {}) as (lease, snapshot):
        if stamp >= snapshot.document.get("at", 0):
            lease.replace(snapshot, {"schema": 1, "at": stamp, "failed": failed})


def _health(store, name, current, state):
    stamp = int(current.timestamp())
    try:
        snapshot = store("beat-" + name).read(missing_ok=True)
    except (SharedStateError, TimeoutError, ValueError):
        # An unreadable heartbeat must not hide a second job's outage or recovery.
        return [health_signal(name, True)]
    if snapshot is None:
        # Allow the first scheduled run, but do not count an absent job as healthy.
        missing = state.setdefault("missing", {}).setdefault(name, stamp)
        if stamp - missing < 900:
            return []
        return [health_signal(name, True)]
    beat = snapshot.document
    if (not isinstance(beat, dict) or type(beat.get("schema")) is not int
            or beat["schema"] != 1 or type(beat.get("failed")) is not bool
            or type(beat.get("at")) is not int or not 0 < beat["at"] <= stamp + 300):
        return [health_signal(name, True)]
    state.get("missing", {}).pop(name, None)
    return [health_signal(name, beat["failed"] or stamp - beat["at"] >= 900)]


def _check_peers(store, actor, mode):
    # Separate receipts and leases keep a stuck regular send from blocking the watchdog.
    names = ("monitor", "send") if mode == "watch" else ("watch",)

    def observe(identity, state):
        return [item for name in names for item in _health(store, name, identity.current, state)], None, []

    queue = store(mode + "-health-queue")
    publish(store(mode + "-health-state"), queue, actor, observe)
    mailer.drain(queue, actor, budget=30 if mode == "send" else 150)


def _preflight_queues(store, mode, profile):
    # Do not initialize or mutate queues while the former path is still active.
    names = [mode + "-health-queue"]
    if mode == "send":
        names.append("queue")
    for name in names:
        snapshot = store(name).read(missing_ok=True)
        if snapshot is not None:
            validate_queue(snapshot.document, profile)
            if any(m["state"] == "failed" for m in snapshot.document["messages"]):
                raise RuntimeError("Unresolved delivery failure")


def _preflight_monitor(store, identity):
    # Work only on the local snapshot. No incident, daily report or receipt is
    # consumed before the deployment has verified the previous routes are off.
    snapshot = store.read(missing_ok=True)
    state = snapshot.document if snapshot is not None else {"schema": 1}
    if type(state.get("schema")) is not int or state["schema"] != 1:
        raise ValueError("Unexpected state schema")
    if "outbox" in state or "receipt" in state:
        if not state.get("receipt") or not state.get("outbox"):
            raise ValueError("Incomplete pending handoff")
        validate_queue({"schema": 1, "messages": state["outbox"], "receipt": state["receipt"]}, identity.profile)
        if any(m["state"] != "new" for m in state["outbox"]):
            raise ValueError("Unexpected pending delivery state")
    signals, daily, failures = collect(identity, state)
    plan(state, identity.profile, identity.current, signals, daily, structured=True)
    if failures:
        raise RuntimeError("Incomplete observations")
    validate_queue({"schema": 1, "messages": state.get("outbox", []), "receipt": None}, identity.profile)


def run(env):
    mode = env["NOTIFICATION_MODE"]
    actor = Client(env) if mode == "monitor" else mailer.Sender(env)
    store, live = _outbox(env, actor)
    stamp = int(actor.current.timestamp())
    try:
        if mode == "monitor":
            url = env["NOTIFICATION_STATE_URL"]
            if url.removesuffix("/notifications/state.json") + "/notification-outbox/queue.json" != env["NOTIFICATION_OUTBOX_URL"]:
                raise ValueError("Unexpected observation store")
            state = BlobState(url, token=lambda: actor.token(STORAGE_AUDIENCE))
            if live:
                publish(state, store("queue"), actor, collect)
            else:
                _preflight_monitor(state, actor)
        else:
            actor.token(mailer.ACS_AUDIENCE)
            if not live:
                _preflight_queues(store, mode, actor.profile)
            elif mode == "send":
                try:
                    mailer.drain(store("queue"), actor)
                finally:
                    _check_peers(store, actor, mode)
            else:
                _check_peers(store, actor, mode)
    except Exception:
        _heartbeat(store, mode, stamp, True)
        raise
    _heartbeat(store, mode, stamp, False)


if __name__ == "__main__":
    job = {"send": "notification-sender", "watch": "notification-watch"}.get(
        os.environ.get("NOTIFICATION_MODE"), "notification-worker")
    try:
        run(os.environ)
    except Exception as error:
        if isinstance(error, SharedStateSizeError):
            print(job + ":size-limit", flush=True)
        print(job + ":failed", flush=True)
        raise SystemExit(1) from None
    print(job + ":healthy", flush=True)
