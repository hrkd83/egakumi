"""Managed identity authentication and bounded, sender-only ACS Email delivery."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import ipaddress
from itertools import zip_longest
import json
from math import ceil
import re
import time
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from firewall_ca_shared import AzureHttp, SharedStateError, STORAGE_AUDIENCE, authorization
import delivery
import mail_template


ACS_AUDIENCE = "https://communication.azure.com/"
VERSION = "?api-version=2025-09-01"
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
HOST = rf"{LABEL}(?:\.{LABEL})+"
EMAIL = rf"[A-Za-z0-9_+%-]+(?:\.[A-Za-z0-9_+%-]+)*@{HOST}"


class StatusUnavailable(RuntimeError):
    """No terminal status was returned for this operation. Do not submit it again."""


class RateLimited(RuntimeError):
    """An explicit ACS 429 rejects the current HTTP request."""

    def __init__(self, headers):
        super().__init__("ACS rate limit reached")
        stamp = ceil(time.time())
        value = headers.get("retry-after", "").strip()
        if re.fullmatch(r"[0-9]{1,8}", value):
            self.until = stamp + max(1, int(value))
            return
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo and stamp < date.timestamp() < 2**33 - 1:
                self.until = ceil(date.timestamp())
                return
        except (ValueError, TypeError, OSError, OverflowError):
            pass
        self.until = stamp + 60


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
        if env.get("NOTIFICATION_PROBE_ONLY", "false") != "false":
            raise ValueError("Invalid delivery mode")
        host = env["NOTIFICATION_ACS_HOST"]
        domain = env["NOTIFICATION_DOMAIN"]
        username = env.get("NOTIFICATION_SENDER_USERNAME", "DoNotReply")
        recipients = json.loads(env["NOTIFICATION_RECIPIENTS"])
        if (env.get("NOTIFICATION_MODE") not in ("send", "watch") or env.get("NOTIFICATION_ENABLED") != "true"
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
        self.template = mail_template.Template(env)
        self.addresses = [{"address": address} for address in recipients]

    def _headers(self):
        return {**authorization(self.token(ACS_AUDIENCE)), "Content-Type": "application/json"}

    def _status_url(self, message):
        return self.endpoint + "/emails/operations/" + message["notificationId"] + VERSION

    def submit(self, message):
        payload = {"senderAddress": self.sender,
                   "recipients": {"to": self.addresses[:1], "bcc": self.addresses[1:]},
                   "content": self.template.content(message),
                   "attachments": [self.template.logo],
                   "userEngagementTrackingDisabled": True}
        headers = {**self._headers(), "Operation-Id": message["notificationId"]}
        status, response, _ = self.http.request("POST", self.endpoint + "/emails:send" + VERSION,
                                                body=json.dumps(payload, ensure_ascii=False).encode(),
                                                headers=headers, timeout=12, limit=16384)
        if status != 202:
            print(f"notification-sender:submit-http-{status:d}", flush=True)
            if status == 429:
                raise RateLimited(response)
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
            if status == 429:
                raise RateLimited(response)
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


def _pending(messages):
    # Interleave both operations without changing the order of unsent alerts.
    pending = [m for m in messages if m["state"] == "submitted"]
    fresh = [m for m in messages if m["state"] == "new"]
    return [m for pair in zip_longest(pending, fresh) for m in pair if m is not None]


def _poll(sender, message, delay, deadline, more, resumed):
    for _ in range(1 if more and resumed else 6):
        if time.monotonic() + delay >= deadline or (more and delay > 10):
            break
        if delay:
            time.sleep(delay)
        result, delay = sender.check(message)
        if result not in ("NotStarted", "Running"):
            return result
    return None


def drain(store, sender, *, budget=150):
    """Record intent under lease before POST. An uncertain outcome is only ever polled."""
    deadline = time.monotonic() + budget
    with delivery.queue(store, sender.profile) as (lease, snapshot):
        data = dict(snapshot.document)
        queue = data["messages"] = list(data["messages"])
        for key in delivery.RETRY_KEYS:
            if data.get(key, 0) <= time.time():
                data.pop(key, None)
        messages = _pending(queue)
        for index, message in enumerate(messages):
            if time.monotonic() >= deadline:
                break
            more = index + 1 < len(messages)
            resumed = message["state"] == "submitted"
            delay = 0
            if not resumed:
                if "submitAfter" in data:
                    continue
                sender.token(ACS_AUDIENCE)
                message["state"] = "submitted"
                snapshot = lease.replace(snapshot, data)
                lease.verify_held()
                try:
                    delay = sender.submit(message)
                except RateLimited as exc:
                    # Only a rejected POST can safely return to the unsent queue.
                    message["state"] = "new"
                    data["submitAfter"] = exc.until
                    snapshot = lease.replace(snapshot, data)
                    continue
                except (RuntimeError, SharedStateError, TimeoutError, ValueError):
                    if not more:
                        raise
                    continue
            if "pollAfter" in data:
                continue
            try:
                result = _poll(sender, message, delay, deadline, more, resumed)
            except RateLimited as exc:
                data["pollAfter"] = exc.until
                snapshot = lease.replace(snapshot, data)
                continue
            except (RuntimeError, SharedStateError, TimeoutError, ValueError, KeyError):
                result = None
            if result == "Succeeded":
                queue.remove(message)
            elif result in ("Failed", "Canceled"):
                message["state"] = "failed"
            else:
                # Rotate inconclusive checks so the next run reaches other operations.
                queue.remove(message)
                queue.append(message)
                continue
            snapshot = lease.replace(snapshot, data)
            if result == "Succeeded":
                print("notification-sender:succeeded", flush=True)
        if data != snapshot.document:
            lease.replace(snapshot, data)
    if queue:
        raise RuntimeError("Some deliveries are unconfirmed")
