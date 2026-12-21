"""Synthetic history storage and policy tests. No Azure services required."""

import json
import unittest
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import Mock, patch
from uuid import UUID

from history_store import HistoryStore, MAX_BLOB_BYTES, MAX_POLICY_BYTES, verify_policy


CREATED = datetime(2025, 1, 1, tzinfo=UTC)
UNTIL = CREATED + timedelta(days=21)
NAME = "synthetic/items/one.json"
STORAGE = (f"/subscriptions/{UUID(int=0)}/resourceGroups/example"
           "/providers/Microsoft.Storage/storageAccounts/example")
CONTAINER = "example-history"
POLICY = f"{STORAGE}/blobServices/default/containers/{CONTAINER}/immutabilityPolicies/default"


class HistoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.container = Mock()
        self.store = HistoryStore(self.container, 21, FileExistsError)
        self.blob = self.container.get_blob_client.return_value
        self.stream = self.blob.download_blob.return_value
        self.stream.properties.creation_time = CREATED
        self.stream.properties.blob_type = "BlockBlob"
        self.stream.size = 3
        self.stream.readall.return_value = b"abc"

    def test_create_and_replay_read_back_exact_bytes(self):
        self.blob.upload_blob.side_effect = [None, FileExistsError()]
        for _ in range(2):
            self.store.put(NAME, b"abc", UNTIL)
        self.container.get_blob_client.assert_called_with(NAME)
        self.blob.upload_blob.assert_called_with(b"abc", blob_type="BlockBlob", overwrite=False)
        self.blob.download_blob.assert_called_with(offset=0, length=MAX_BLOB_BYTES + 1, max_concurrency=1)
        self.assertEqual(self.stream.readall.call_count, 2)

    def test_conflict_and_short_retention_even_on_replay(self):
        for error in (None, FileExistsError()):
            self.blob.upload_blob.side_effect = error
            with self.assertRaisesRegex(ValueError, "content mismatch"):
                self.store.put(NAME, b"xyz", UNTIL)
            with self.assertRaisesRegex(ValueError, "protection"):
                self.store.put(NAME, b"abc", UNTIL + timedelta(microseconds=1))
        self.blob.upload_blob.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            self.store.put(NAME, b"abc", UNTIL)

    def test_invalid_input_prevents_upload(self):
        for name in ("../one", "a/./b", "a//b", "/other", "a?b", "a%2Fb", ""):
            with self.assertRaises(ValueError):
                self.store.put(name, b"abc", UNTIL)
        for timestamp in (None, UNTIL.replace(tzinfo=None), UNTIL.astimezone(timezone(timedelta(hours=1)))):
            with self.assertRaises(ValueError):
                self.store.put(NAME, b"abc", timestamp)
            self.stream.properties.creation_time = timestamp
            with self.assertRaises(ValueError):
                self.store.get(NAME, UNTIL)
        with patch("history_store.MAX_BLOB_BYTES", 2), self.assertRaises(ValueError):
            self.store.put(NAME, b"abc", UNTIL)
        self.blob.upload_blob.assert_not_called()

    def test_reject_other_blob_types_and_invalid_download_sizes(self):
        self.stream.properties.blob_type = "AppendBlob"
        with self.assertRaises(ValueError):
            self.store.get(NAME, UNTIL)
        self.stream.properties.blob_type = "BlockBlob"
        self.stream.size = MAX_BLOB_BYTES + 1
        with self.assertRaises(ValueError):
            self.store.get(NAME, UNTIL)
        self.stream.readall.assert_not_called()
        self.stream.size = 4
        with self.assertRaises(ValueError):
            self.store.get(NAME, UNTIL)
        self.stream.size = 3
        with patch("history_store.MAX_BLOB_BYTES", 3):
            self.assertEqual(self.store.get(NAME, UNTIL), b"abc")


class HistoryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.credential = Mock()
        self.credential.get_token.return_value.token = "synthetic"
        self.https = self.enterContext(patch("history_store.HTTPSConnection"))
        self.connection = self.https.return_value
        self.response = self.connection.getresponse.return_value.__enter__.return_value
        self.response.status = 200

    def policy(self, days=30, state="Locked", resource=POLICY):
        self.response.read.return_value = json.dumps({
            "id": resource, "properties": {"state": state, "immutabilityPeriodSinceCreationInDays": days}
        }).encode()

    def test_fixed_origin_and_matching_id_return_actual_days(self):
        self.policy(resource=POLICY.upper())
        self.assertEqual(verify_policy(self.credential, STORAGE, CONTAINER, 21), 30)
        self.credential.get_token.assert_called_once_with("https://management.azure.com/.default")
        self.https.assert_called_once_with("management.azure.com", timeout=10)
        self.connection.request.assert_called_once_with(
            "GET", POLICY + "?api-version=2023-05-01",
            headers={"Authorization": "Bearer synthetic", "Accept": "application/json"})
        self.response.read.assert_called_once_with(MAX_POLICY_BYTES + 1)
        self.connection.close.assert_called_once()

    def test_unlocked_requires_explicit_development_setting(self):
        self.policy(days=21, state="Unlocked")
        with self.assertRaises(ValueError):
            verify_policy(self.credential, STORAGE, CONTAINER, 21)
        self.assertEqual(verify_policy(self.credential, STORAGE, CONTAINER, 21, allow_unlocked=True), 21)

    def test_invalid_scope_rejected_before_authentication(self):
        for storage in ("https://example.invalid" + STORAGE, STORAGE + "/child", STORAGE + "?query",
                        STORAGE.replace("/example/", "/../"), STORAGE.replace("/example/", "/%2f/")):
            with self.assertRaises(ValueError):
                verify_policy(self.credential, storage, CONTAINER, 21)
        for container in ("a--b", "/example", "a?b", "a/b", "a" * 64):
            with self.assertRaises(ValueError):
                verify_policy(self.credential, STORAGE, container, 21)
        for days in (True, 0, 146001):
            with self.assertRaises(ValueError):
                verify_policy(self.credential, STORAGE, CONTAINER, days)
        self.credential.get_token.assert_not_called()
        self.https.assert_not_called()

    def test_redirect_and_errors_never_followed(self):
        for status in (302, 307, 404):
            self.response.status = status
            with self.assertRaises(ValueError):
                verify_policy(self.credential, STORAGE, CONTAINER, 21)
        self.assertEqual(self.connection.request.call_count, 3)
        self.response.read.assert_not_called()

    def test_malformed_wrong_or_inadequate_policy(self):
        for body in (b"invalid", b"[]", b"{}"):
            self.response.read.return_value = body
            with self.assertRaises(ValueError):
                verify_policy(self.credential, STORAGE, CONTAINER, 21)
        self.policy()
        self.response.read.return_value = self.response.read.return_value.ljust(MAX_POLICY_BYTES + 1)
        with self.assertRaises(ValueError):
            verify_policy(self.credential, STORAGE, CONTAINER, 21)
        for kwargs in ({"state": "Deleted"}, {"resource": POLICY + "/child"},
                       {"days": 0}, {"days": True}, {"days": "30"}, {"days": 20}, {"days": 146001}):
            self.policy(**kwargs)
            with self.assertRaises(ValueError):
                verify_policy(self.credential, STORAGE, CONTAINER, 21, allow_unlocked=True)


if __name__ == "__main__":
    unittest.main()
