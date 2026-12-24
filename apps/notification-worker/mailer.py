"""Managed identity authentication and bounded, sender-only ACS Email delivery."""
from datetime import datetime, timezone
import ipaddress
import json
import re
import time
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from firewall_ca_shared import AzureHttp, SharedStateError, STORAGE_AUDIENCE, authorization
import delivery


ACS_AUDIENCE = "https://communication.azure.com/"
VERSION = "?api-version=2023-03-31"
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
HOST = rf"{LABEL}(?:\.{LABEL})+"
EMAIL = rf"[A-Za-z0-9_+%-]+(?:\.[A-Za-z0-9_+%-]+)*@{HOST}"


class StatusUnavailable(RuntimeError):
    """No terminal status was returned for this operation. Do not submit it again."""


class Identity:
    audiences = (STORAGE_AUDIENCE,)

    def __init__(self, env):
        self.current = datetime.now(timezone.utc)
        self.http, self.tokens = AzureHttp(), {}
        self.profile = env["NOTIFICATION_PROFILE"]
        self.identifier = str(UUID(env["AZURE_CLIENT_ID"]))
        self.identity = env["IDENTITY_ENDPOINT"]
        self.header = env["IDENTITY_HEADER"]
        endpoint = urlsplit(self.identity)
        if (self.profile not in delivery.PROFILES or endpoint.scheme != "http" or endpoint.query
                or endpoint.fragment or endpoint.username is not None or endpoint.password is not None
                or not endpoint.path or not self.header
                or (endpoint.hostname != "localhost" and not ipaddress.ip_address(endpoint.hostname).is_loopback)):
            raise ValueError("Unexpected job identity")

    def token(self, audience):
        if audience not in self.audiences:
            raise ValueError("Unexpected audience")
        if audience not in self.tokens:
            query = urlencode({"resource": audience, "client_id": self.identifier, "api-version": "2019-08-01"})
            code, _, raw = self.http.request("GET", self.identity + "?" + query,
                                            headers={"X-IDENTITY-HEADER": self.header}, timeout=6)
            if code != 200:
                raise RuntimeError("Identity unavailable")
            self.tokens[audience] = json.loads(raw)["access_token"]
        return self.tokens[audience]


class Sender(Identity):
    audiences = (STORAGE_AUDIENCE, ACS_AUDIENCE)

    def __init__(self, env):
        super().__init__(env)
        if env.get("NOTIFICATION_PROBE_ONLY") not in ("true", "false"):
            raise ValueError("Invalid delivery mode")
        self.probe_only = env.get("NOTIFICATION_PROBE_ONLY") == "true"
        host = env["NOTIFICATION_ACS_HOST"]
        domain = env["NOTIFICATION_DOMAIN"]
        username = env.get("NOTIFICATION_SENDER_USERNAME", "DoNotReply")
        recipients = json.loads(env["NOTIFICATION_RECIPIENTS"])
        if (env.get("NOTIFICATION_MODE") != "send" or env.get("NOTIFICATION_ENABLED") != "true"
                or not re.fullmatch(rf"{LABEL}(?:\.{LABEL})?\.communication\.azure\.com", host)
                or len(domain) > 253 or not re.fullmatch(rf"alerts\.{HOST}", domain)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", username)
                or not isinstance(recipients, list) or not 1 <= len(recipients) <= 50
                or any(not isinstance(v, str) or len(v) > 254 or not re.fullmatch(EMAIL, v, re.ASCII | re.I)
                       for v in recipients)
                or len({v.casefold() for v in recipients}) != len(recipients)):
            raise ValueError("Invalid delivery configuration")
        self.endpoint = "https://" + host
        self.sender = username + "@" + domain
        self.addresses = [{"address": address} for address in recipients]

    def _headers(self):
        return {**authorization(self.token(ACS_AUDIENCE)), "Content-Type": "application/json"}

    def _status_url(self, message):
        return self.endpoint + "/emails/operations/" + message["notificationId"] + VERSION

    def submit(self, message):
        mail = delivery.render(message, self.profile)
        payload = {"senderAddress": self.sender,
                   "recipients": {"to": self.addresses[:1], "bcc": self.addresses[1:]},
                   "content": {"subject": mail["subject"], "plainText": mail["body"]},
                   "userEngagementTrackingDisabled": True}
        headers = {**self._headers(), "Operation-Id": message["notificationId"]}
        status, response, _ = self.http.request("POST", self.endpoint + "/emails:send" + VERSION,
                                                body=json.dumps(payload, ensure_ascii=False).encode(),
                                                headers=headers, timeout=12, limit=16384)
        if status != 202:
            print(f"notification-sender:submit-http-{status:d}", flush=True)
            raise RuntimeError("Submission not confirmed")
        # Never follow a redirect or use a service-provided URL for a bearer-authenticated request.
        if response.get("operation-location", self._status_url(message)) != self._status_url(message):
            raise RuntimeError("Unexpected status location")
        print("notification-sender:accepted", flush=True)
        return _delay(response)

    def check(self, message):
        delivery.render(message, self.profile)
        status, response, raw = self.http.request("GET", self._status_url(message),
                                                  headers=self._headers(), timeout=12, limit=16384)
        if status != 200:
            print(f"notification-sender:poll-http-{status:d}", flush=True)
            raise StatusUnavailable("Delivery status unavailable")
        result = json.loads(raw)
        if result.get("id") != message["notificationId"]:
            raise RuntimeError("Unexpected operation")
        return result["status"], _delay(response)


def _delay(headers):
    value = headers.get("retry-after", "3")
    if not re.fullmatch(r"[0-9]{1,8}", value):
        raise ValueError("Invalid polling delay")
    return max(1, int(value))


def drain(store, sender):
    """Record intent under lease before POST. An uncertain outcome is only ever polled."""
    deadline = time.monotonic() + 150
    failed = False
    with delivery.queue(store, sender.profile) as (lease, snapshot):
        data = snapshot.document
        if ((sender.probe_only and (not data["receipt"] or len(data["messages"]) > 1
                                    or data["messages"] and data["receipt"] != data["messages"][0]["notificationId"]))
                or any((item["kind"] == "probe") != sender.probe_only for item in data["messages"])):
            raise ValueError("Unexpected message for this delivery mode")
        messages = list(data["messages"])
        for index, message in enumerate(messages):
            more = index + 1 < len(messages)
            if message["state"] == "failed" or time.monotonic() >= deadline:
                failed = True
                continue
            resumed = message["state"] == "submitted"
            delay = 0
            if message["state"] == "new":
                sender.token(ACS_AUDIENCE)
                message["state"] = "submitted"
                snapshot = lease.replace(snapshot, data)
                lease.verify_held()
                try:
                    delay = sender.submit(message)
                except (RuntimeError, SharedStateError, TimeoutError, ValueError):
                    # The POST may already have reached ACS. Keep its committed
                    # operation ID for the next poll and handle unrelated mail.
                    if not more:
                        raise
                    failed = True
                    continue
            for _ in range(6):
                if time.monotonic() + delay >= deadline:
                    failed = True
                    break
                if delay:
                    time.sleep(delay)
                try:
                    result, delay = sender.check(message)
                except (RuntimeError, SharedStateError, TimeoutError, ValueError, KeyError):
                    # A lost request can remain unknown to ACS. Keep the intent for
                    # subsequent checks without blocking the next incident.
                    failed = True
                    break
                if result in ("NotStarted", "Running"):
                    # Let other notifications proceed. A long-running operation
                    # must not consume the polling budget on every invocation.
                    if more and resumed:
                        failed = True
                        break
                    continue
                if result == "Succeeded":
                    data["messages"].remove(message)
                elif result in ("Failed", "Canceled"):
                    message["state"] = "failed"
                    failed = True
                else:
                    # Keep unknown outcomes for status checks, never a second POST.
                    failed = True
                    break
                snapshot = lease.replace(snapshot, data)
                if result == "Succeeded":
                    print("notification-sender:succeeded", flush=True)
                break
            else:
                failed = True
    if failed:
        raise RuntimeError("Some deliveries are unconfirmed")
