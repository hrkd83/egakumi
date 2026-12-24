"""One bounded, managed-identity execution of the Japanese monitoring job."""
import hashlib
import json
import os
import re
import socket
import ssl
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit
from uuid import UUID

sys.dont_write_bytecode = True

from firewall_ca_shared import BlobState, STORAGE_AUDIENCE, authorization
from delivery import enqueue, plan, publish, record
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
        if ((env.get("NOTIFICATION_MODE", "trial"), env["NOTIFICATION_ENABLED"]) not in
                (("trial", "false"), ("monitor", "true"))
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
        opts = dict(metricnames=metric, interval="PT1M", aggregation=aggregation,
                    timespan=start.isoformat() + "/" + end.isoformat())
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


def _queue(env, identity):
    url = env["NOTIFICATION_OUTBOX_URL"]
    probe = env["NOTIFICATION_MODE"] == "probe" or getattr(identity, "probe_only", False) is True
    container = "notification-probe" if probe else "notification-outbox"
    endpoint = urlsplit(url)
    if (not re.fullmatch(r"[a-z0-9]{3,24}\.blob\.core\.windows\.net", endpoint.netloc)
            or url != f"https://{endpoint.netloc}/{container}/queue.json"):
        raise ValueError("Unexpected handoff URL")
    return BlobState(url, token=lambda: identity.token(STORAGE_AUDIENCE))


def run(env):
    mode = env.get("NOTIFICATION_MODE", "trial")
    if mode in ("send", "probe"):
        if env["NOTIFICATION_ENABLED"] != "true":
            raise ValueError("Disabled delivery mode")
        if mode == "send":
            sender = mailer.Sender(env)
            mailer.drain(_queue(env, sender), sender)
        else:
            identity = mailer.Identity(env)
            enqueue(_queue(env, identity), identity.profile,
                    [record(int(identity.current.timestamp()), "probe")], single_probe=True)
            print("notification-worker:probe-queued", flush=True)
        return
    client = Client(env)
    url = env["NOTIFICATION_STATE_URL"]
    store = BlobState(url, token=lambda: client.token(STORAGE_AUDIENCE))
    if mode == "monitor":
        outbox = _queue(env, client)
        if url.removesuffix("/notifications/state.json") + "/notification-outbox/queue.json" != env["NOTIFICATION_OUTBOX_URL"]:
            raise ValueError("Unexpected observation store")
        publish(store, outbox, client, collect)
        return
    # The default rehearsal is read-only. It never touches the delivery queue.
    store.read(missing_ok=True)
    signals, daily, failures = collect(client, {})
    plan({}, client.profile, client.current, signals, daily)
    if failures:
        raise RuntimeError("Notification rehearsal incomplete")


if __name__ == "__main__":
    job = "notification-sender" if os.environ.get("NOTIFICATION_MODE") == "send" else "notification-worker"
    try:
        run(os.environ)
    except Exception:
        print(job + ":failed", flush=True)
        raise SystemExit(1) from None
    print(job + ":healthy", flush=True)
