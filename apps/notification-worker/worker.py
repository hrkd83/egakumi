"""One bounded, managed-identity execution of the Japanese monitoring job."""
import hashlib
import ipaddress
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

from firewall_ca_shared import AzureHttp, BlobState, STORAGE_AUDIENCE, authorization
from delivery import PROFILES, plan
import activity
import certificates
import platform_health


ARM = "https://management.azure.com"
API = ARM + "/"


class Client:
    def __init__(self, env):
        self.current = datetime.now(timezone.utc)
        self.http, self.tokens = AzureHttp(), {}
        self.subscription = str(UUID(env["NOTIFICATION_SUBSCRIPTION_ID"]))
        self.group = env["NOTIFICATION_RESOURCE_GROUP"]
        self.stem = env["NOTIFICATION_STEM"]
        self.profile = env["NOTIFICATION_PROFILE"]
        self.workspace = env["NOTIFICATION_WORKSPACE_ID"]
        self.targets = json.loads(env["NOTIFICATION_TARGETS"])
        self.identifier = str(UUID(env["AZURE_CLIENT_ID"]))
        self.identity = env["IDENTITY_ENDPOINT"]
        self.header = env["IDENTITY_HEADER"]
        self.enabled = env["NOTIFICATION_ENABLED"]
        endpoint = urlsplit(self.identity)
        if (self.enabled != "false" or self.profile not in PROFILES
                or endpoint.scheme != "http" or endpoint.query or endpoint.fragment or endpoint.username
                or endpoint.password or not endpoint.path or not self.header
                or (endpoint.hostname != "localhost" and not ipaddress.ip_address(endpoint.hostname).is_loopback)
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

    def token(self, audience):
        if audience not in (API, STORAGE_AUDIENCE):
            raise ValueError("Unexpected audience")
        if audience not in self.tokens:
            query = urlencode({"resource": audience, "client_id": self.identifier, "api-version": "2019-08-01"})
            code, _, raw = self.http.request("GET", self.identity + "?" + query,
                                            headers={"X-IDENTITY-HEADER": self.header}, timeout=6)
            if code != 200:
                raise RuntimeError("Identity unavailable")
            self.tokens[audience] = json.loads(raw)["access_token"]
        return self.tokens[audience]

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
            options = {"failures": errors} if module is platform_health else {}
            result = module.evaluate(client, state.setdefault(module.__name__, {}), client.current, **options)
            if module is certificates:
                result, daily = result
            events.extend(result)
        except Exception:
            errors.append(module.__name__)
            if module is certificates:
                daily = ("確認不能", "証明書の期限と更新状況を取得できません。監視ジョブとログ経路をご確認ください。")
    return events, daily, errors


def run(env):
    client = Client(env)
    store = BlobState(env["NOTIFICATION_STATE_URL"], token=lambda: client.token(STORAGE_AUDIENCE))
    # Rehearse with an ephemeral state. Never advance the production outbox or mark a message sent.
    store.read(missing_ok=True)
    signals, daily, failures = collect(client, {})
    plan({}, client.profile, client.current, signals, daily)
    if failures:
        raise RuntimeError("Notification rehearsal incomplete")


if __name__ == "__main__":
    try:
        run(os.environ)
    except Exception:
        print("notification-worker:failed", flush=True)
        raise SystemExit(1) from None
    print("notification-worker:healthy", flush=True)
