#!/usr/bin/env python3
"""公開境界をGitオブジェクト・作業ツリー・メタデータから検査する。

Python 3.11以上の標準ライブラリーだけを使う。検出値や入力由来の
パスを出力しない。終了値0は定義済み検査の通過、1は検出、2は検査不能。
自然言語や画像の意味を含む機密性の完全な判定は人による確認が必要。
"""

from __future__ import annotations

import os
import sys

# CLI自身と子のPythonが公開ソースの横へbytecodeを書かないようにします。
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import base64
import hashlib
import html
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import unicodedata
from urllib.parse import unquote, urlsplit


UUID = re.compile(
    r"(?i)(?<![a-f0-9])[a-f0-9]{8}(?:-[a-f0-9]{4}){3}"
    r"-[a-f0-9]{12}(?![a-f0-9])"
)
# Consume a whole candidate local part when the suffix is not an address.
# Otherwise the regex would try the same suffix at every character in long blobs.
EMAIL_LOCAL_PART = r"[\w.+%-]+"
EMAIL = re.compile(rf"({EMAIL_LOCAL_PART}@(?:[\w-]+\.)+[a-zA-Z]{{2,63}})|{EMAIL_LOCAL_PART}")
URL = re.compile(r"(?i)\b(?:https?|wss?|ftp)://([^\s<>\"'`{}\\]+)")
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
IPV6 = re.compile(r"(?<![\w:])(?:[a-fA-F0-9]{0,4}:){2,}"
                  r"[a-fA-F0-9:]{0,40}(?![\w:])")
CLOUD_HOST = re.compile(
    r"(?i)(?<![\w.-])(?:[a-z0-9-]+\.)+(?:onmicrosoft\.com|"
    r"azure-api\.net|azurewebsites\.net|azurecontainerapps\.io|"
    r"openai\.azure\.com|cognitiveservices\.azure\.com|"
    r"vault\.azure\.net|database\.windows\.net|"
    r"(?:blob|file|queue|table)\.core\.windows\.net)(?![\w.-])"
)
LOCAL_PATH = re.compile(r"(?:/(?:Users|home)/|(?i:[A-Z]:[\\/]Users[\\/]))"
                        r"[^\s/\\<>\"'`{}]+")
TOKEN = re.compile(
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|"
    r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,})|"
    r"sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{24,}|"
    r"xox[baprs]-[A-Za-z0-9-]{20,}|"
    r"-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----|"
    r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
)
ASSIGNMENT = re.compile(
    r"(?i)\b(?:subscription[_-]?id|tenant[_-]?id|object[_-]?id|"
    r"client[_-]?id|principal[_-]?id|application[_-]?id|"
    r"account[_-]?id|project[_-]?id|project[_-]?number|"
    r"billing[_-]?(?:account|id))\b[\"']?\s*[:=]\s*"
    r"[\"']([^\"'\n]{1,200})[\"']"
)
SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(?:password|client[_-]?secret|api[_-]?key|accountkey|"
    r"access[_-]?token|refresh[_-]?token|sas[_-]?token|"
    r"connection[_-]?string)\b[\"']?\s*[:=]\s*[\"']"
    r"([^\"'\n]{8,})[\"']"
)
UNQUOTED_CONFIG = re.compile(
    r"(?im)^\s*(?:-\s*)?(subscription[_-]?id|tenant[_-]?id|object[_-]?id|"
    r"client[_-]?id|principal[_-]?id|project[_-]?id|account[_-]?id|"
    r"password|client[_-]?secret|api[_-]?key|access[_-]?token)"
    r"\s*:\s*([a-zA-Z0-9][a-zA-Z0-9_.!+-]{2,})\s*(?:#.*)?$"
)
STANDARD_ENV_ASSIGNMENT = re.compile(
    r"(?im)^\s*(?:export\s+|\$env:)?(GOOGLE_CLOUD_PROJECT|GCLOUD_PROJECT|"
    r"AWS_ACCOUNT_ID|AZURE_SUBSCRIPTION_ID|AZURE_TENANT_ID|AZURE_CLIENT_ID|"
    r"AZURE_OBJECT_ID|AZURE_CLIENT_SECRET|AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|"
    r"OPENAI_API_KEY|GITHUB_TOKEN)\s*[:=]\s*"
    r"(?:\"([^\"\r\n]*)\"|'([^'\r\n]*)'|([a-zA-Z0-9][a-zA-Z0-9_.!+-]*))"
    r"\s*(?:#.*)?$"
)
BASE64 = re.compile(r"(?<![\w+/])[A-Za-z0-9+/]{24,}={0,2}(?![\w+/=])")
SENSITIVE_PATH = re.compile(
    r"(?i)^infra/main\.parameters\.json$|"
    r"(?:^|/)(?:\.env(?:\..+)?|\.local|\.azure|\.aws|\.state|secrets)(?:/|$)|"
    r"(?i:.*\.(?:pfx|p12|pem|key|token|local\.json))$"
)
DOCUMENTATION_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24",
    "2001:db8::/32", "127.0.0.0/8", "::1/128",
))
MAX_TEXT_BYTES = 8 * 1024 * 1024
GIT_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
RAW_TREE_CHANGE = re.compile(
    rb":([0-7]{6}) ([0-7]{6}) ([0-9a-f]{40}|[0-9a-f]{64}) "
    rb"([0-9a-f]{40}|[0-9a-f]{64}) ([ADMT])"
)
POLICY_PATH = "scripts/public-data-policy.json"
SCANNER_PATH = "scripts/check_public_data.py"
CHECKPOINT_REPOSITORY = "https://github.com/hrkd83/egakumi"
CHECKPOINT_REF = "refs/heads/main"
CHECKPOINT_PREFIX = "public-data-checkpoint-"
CHECKPOINT_TAG = re.compile(r"public-data-checkpoint-([0-9a-f]{40}|[0-9a-f]{64})-([0-9a-f]{64})")
CHECKPOINT_LOOKUP_SECONDS = 10
GENERATED_DEPENDENCY_ROOTS = {
    ".venv", "apps/portal/node_modules", "apps/portal/.next",
}
LOCAL_ONLY_TRACKED_ROOTS = {"docs/study"}
PRIVATE_RUNTIME_ROOTS = {".local", ".azure"}
PRIVATE_BOUNDARY_RULES = {
    "private-runtime-path-tracked", "private-runtime-root-symlink",
}


class InspectionError(Exception):
    """値を出さずに検査不能を通知する。"""


class SafeParser(argparse.ArgumentParser):
    """不正なCLI引数をエラーログへ再掲しない。"""

    def error(self, _message: str) -> None:
        """引数の内容にかかわらず固定したエラーで止める。"""
        self.exit(2, "public-data-guard: ERROR invalid-arguments; operation refused\n")


def git(repository: Path, *args: str, input_data: bytes | None = None,
        verify_https: bool = False, timeout: int = 120) -> bytes:
    """固定した引数境界でGitを実行し、失敗時の生ログは外へ出さない。"""
    environment = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": os.devnull}
    if verify_https:
        environment.pop("GIT_SSL_NO_VERIFY", None)
        environment.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    try:
        result = subprocess.run(
            ["git", "-C", str(repository), *args], input=input_data,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
            check=False, env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise InspectionError("git-unavailable") from error
    if result.returncode:
        raise InspectionError("git-object-unavailable")
    return result.stdout


def rules_sha256(scanner: bytes, policy: bytes) -> str:
    # Git on Windows commonly checks out the same public source with CRLF.
    sources = (scanner, policy)
    digests = (hashlib.sha256(source.replace(b"\r\n", b"\n")).digest() for source in sources)
    return hashlib.sha256(b"".join(digests)).hexdigest()


def checkpoint_rules_sha256(policy: Path | bytes) -> str:
    policy_bytes = policy.read_bytes() if isinstance(policy, Path) else policy
    return rules_sha256(Path(__file__).read_bytes(), policy_bytes)


def checkpoint_name(commit: str, rules: str) -> str:
    return f"{CHECKPOINT_PREFIX}{commit}-{rules}"


def checkpoint_message(rules: str) -> bytes:
    return (json.dumps({
        "format": "egakumi-public-data-v1",
        "repository": CHECKPOINT_REPOSITORY,
        "ref": CHECKPOINT_REF,
        "rulesSha256": rules,
    }, separators=(",", ":")) + "\n").encode("ascii")


def official_refs(repository: Path, pattern: str) -> dict[str, str]:
    remote = CHECKPOINT_REPOSITORY + ".git"
    if git(repository, "ls-remote", "--get-url", remote,
           timeout=CHECKPOINT_LOOKUP_SECONDS).strip() != remote.encode("ascii"):
        raise InspectionError("checkpoint-official-url-rewritten")
    try:
        output = git(repository, "-c", f"http.{remote}.sslVerify=true", "-c",
                     f"http.{remote}.followRedirects=false", "-c", f"http.{remote}.extraHeader=",
                     "-c", "credential.helper=", "-c", "credential.interactive=never",
                     "ls-remote", "--refs", remote, pattern, verify_https=True,
                     timeout=CHECKPOINT_LOOKUP_SECONDS)
    except InspectionError as error:
        raise InspectionError("checkpoint-official-refs-unavailable") from error
    refs = {}
    for line in output.decode("ascii").splitlines():
        oid, separator, ref = line.partition("\t")
        if not separator or not GIT_OID.fullmatch(oid) or ref in refs:
            raise InspectionError("checkpoint-invalid-official-refs")
        refs[ref] = oid
    return refs


def official_main_oid(repository: Path) -> str:
    oid = official_refs(repository, CHECKPOINT_REF).get(CHECKPOINT_REF)
    if oid is None:
        raise InspectionError("checkpoint-official-main-unavailable")
    return oid


def official_checkpoint_refs(repository: Path, rules: str) -> dict[str, str]:
    prefix = "refs/tags/"
    # Send only the fixed public pattern. The local rules digest stays local.
    return {ref: oid for ref, oid in official_refs(repository, prefix + CHECKPOINT_PREFIX + "*").items()
            if (ref.startswith(prefix) and ref.endswith("-" + rules)
                and CHECKPOINT_TAG.fullmatch(ref[len(prefix):]))}


def checkpoint_commit(raw: bytes, name: str, rules: str) -> str | None:
    expected = CHECKPOINT_TAG.fullmatch(name)
    if expected is None or expected[2] != rules:
        return None
    commit = expected[1]
    header, separator, message = raw.partition(b"\n\n")
    fields = header.split(b"\n")
    if (separator and len(fields) == 4 and fields[:3] == [
            b"object " + commit.encode("ascii"), b"type commit", b"tag " + name.encode("ascii"),
    ] and fields[3].startswith(b"tagger ") and message == checkpoint_message(rules)):
        return commit
    return None


def git_objects(repository: Path, oids: list[str],
                object_type: str = "blob") -> dict[str, bytes]:
    """Read exact objects in one Git process and reject incomplete batch framing."""
    if (object_type not in {"blob", "commit", "tag", "tree"}
            or any(not isinstance(oid, str)
                   or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid)
                   for oid in oids)):
        raise InspectionError("invalid-git-object-request")
    requested = list(dict.fromkeys(oids))
    if not requested:
        return {}
    output = git(repository, "cat-file", "--batch",
                 input_data=("\n".join(requested) + "\n").encode("ascii"))
    result, position = {}, 0
    for oid in requested:
        end = output.find(b"\n", position, position + 256)
        if end < 0:
            raise InspectionError("invalid-git-object-batch")
        header = output[position:end]
        match = re.fullmatch(rb"([0-9a-f]{40}|[0-9a-f]{64}) ([a-z]+) (0|[1-9][0-9]*)", header)
        if (match is None or match[1] != oid.encode("ascii")
                or match[2] != object_type.encode("ascii")):
            raise InspectionError("invalid-git-object-batch")
        size = int(match[3])
        start, position = end + 1, end + 1 + size
        if position >= len(output) or output[position:position + 1] != b"\n":
            raise InspectionError("invalid-git-object-batch")
        value = output[start:position]
        digest = hashlib.new("sha1" if len(oid) == 40 else "sha256",
                             object_type.encode("ascii") + b" "
                             + str(size).encode("ascii") + b"\0" + value,
                             usedforsecurity=False).hexdigest()
        if digest != oid:
            raise InspectionError("invalid-git-object-batch")
        result[oid] = value
        position += 1
    if position != len(output):
        raise InspectionError("invalid-git-object-batch")
    return result


def git_commit_metadata(repository: Path, oids: list[str]) -> dict[str, str]:
    """Keep Git's metadata decoding while reading all requested commits together."""
    if any(not isinstance(oid, str)
           or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid) for oid in oids):
        raise InspectionError("invalid-commit-metadata")
    if not oids:
        return {}
    output = git(repository, "log", "--no-walk=unsorted", "--encoding=UTF-8",
                 "--no-notes", "--no-show-signature",
                 "--format=format:%H%x00%an%n%ae%n%cn%n%ce%n%B%x00", "--stdin",
                 input_data=("\n".join(oids) + "\n").encode("ascii"))
    records = output.split(b"\0")
    if len(records) != 2 * len(oids) + 1 or records[-1] != b"":
        raise InspectionError("invalid-commit-metadata")
    result = {}
    for index, oid in enumerate(oids):
        expected = (b"\n" if index else b"") + oid.encode("ascii")
        if records[2 * index] != expected:
            raise InspectionError("invalid-commit-metadata")
        result[oid] = records[2 * index + 1].decode("utf-8", "strict")
    return result


def git_tree_changes(repository: Path, oids: list[str]) -> set[tuple[str, str, str]]:
    """Read all additions and modifications relative to the real first parent."""
    if not oids:
        return set()
    if any(not GIT_OID.fullmatch(oid) for oid in oids):
        raise InspectionError("invalid-git-tree-changes")
    data = git(repository, "diff-tree", "--stdin", "--root", "--always", "-r", "-z",
               "--raw", "--no-abbrev", "--no-renames", "--no-relative",
               "--ignore-submodules=none", "--diff-merges=first-parent",
               input_data=("\n".join(oids) + "\n").encode("ascii"))
    if not data.endswith(b"\0"):
        raise InspectionError("invalid-git-tree-changes")
    records = iter(data.split(b"\0"))
    field = next(records)
    entries = set()
    for oid in oids:
        if field != oid.encode("ascii"):
            raise InspectionError("invalid-git-tree-changes")
        field = next(records, b"")
        while field.startswith(b":"):
            match = RAW_TREE_CHANGE.fullmatch(field)
            name = next(records, b"")
            if match is None or not name or len(match[3]) != len(oid) or len(match[4]) != len(oid):
                raise InspectionError("invalid-git-tree-changes")
            if match[5] != b"D":
                entries.add((os.fsdecode(name), match[4].decode("ascii"), match[2].decode("ascii")))
            field = next(records, b"")
    if field or next(records, None) is not None:
        raise InspectionError("invalid-git-tree-changes")
    return entries


def synthetic(value: str) -> bool:
    """実環境から独立した明示的プレースホルダーだけを認める。"""
    value = value.strip()
    if not value:
        return True
    if re.fullmatch(r"[0-9a-fA-F-]{36}", value):
        compact = value.replace("-", "").lower()
        return len(set(compact)) == 1
    return bool(
        re.fullmatch(r"<[^<>]+>|\$\{[^{}]+\}|\$\([^()]+\)|\{[^{}]+\}", value)
        or re.fullmatch(r"\$(?:env:)?[A-Za-z_][A-Za-z0-9_]*", value)
        or value in {"common", "organizations", "consumers", "123456789012",
                     "egakumi-example", "undefined", "null", "example",
                     "dummy", "test", "fake", "sample", "placeholder",
                     "redacted", "not-a-real", "your"}
    )


class Guard:
    """信頼したポリシーを使って入力を静的に検査する。"""

    def __init__(self, repository: Path, policy: Path) -> None:
        self.repository = repository.resolve()
        try:
            self.policy_bytes = policy.read_bytes()
            self.policy = json.loads(self.policy_bytes.decode("utf-8"))
            if self.policy["version"] != 1:
                raise ValueError
            self.constants = set(self.policy["public_uuids"])
            self.hosts = set(self.policy["public_hosts"])
            self.emails = set(self.policy["public_emails"])
            self.authors = set(self.policy.get("public_author_names", []))
            self.exceptions = self.policy["literal_exceptions"]
            self.binary = self.policy["reviewed_binary_assets"]
            self.exception_keys: set[tuple[str, str, str]] = set()
            self.policy_values: set[tuple[str, str]] = set()
            for entry in self.exceptions:
                if not all(isinstance(entry[key], str) and entry[key]
                           for key in ("rule", "value", "reason")):
                    raise ValueError
                paths = entry.get("paths", [entry.get("path")])
                if not isinstance(paths, list) or not paths:
                    raise ValueError
                for path in paths:
                    if not isinstance(path, str) or not path:
                        raise ValueError
                    self.exception_keys.add((path, entry["rule"], entry["value"]))
                self.policy_values.add((entry["rule"], entry["value"]))
            self.binary_keys: set[tuple[str, str]] = set()
            for entry in self.binary:
                if not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]):
                    raise ValueError
                if not entry["path"] or not entry["reason"]:
                    raise ValueError
                self.binary_keys.add((entry["path"], entry["sha256"]))
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise InspectionError("policy-unavailable-or-invalid") from error
        self.findings: set[tuple[str, str, int]] = set()
        self.locations: dict[str, str] = {}
        self.checked: set[tuple[str, str, str]] = set()
        self.text_checked: set[tuple[str, str, int, bool, int]] = set()
        self.blobs: dict[str, bytes] = {}
        self.files = 0
        self.commits = 0
        self.private_terms: list[str] = []
        private_file = os.environ.get("EGAKUMI_PRIVATE_TERMS_FILE")
        if private_file:
            term_path = Path(private_file).resolve()
            if term_path.is_relative_to(self.repository):
                raise InspectionError("private-terms-must-stay-outside-checkout")
            try:
                self.private_terms = [line.casefold() for line in
                                      term_path.read_text("utf-8").splitlines()
                                      if line.strip() and not line.startswith("#")]
                if not self.private_terms:
                    raise ValueError
            except (OSError, UnicodeError, ValueError) as error:
                raise InspectionError("private-terms-unavailable") from error

    def record(self, path: str, rule: str, value: str,
               text: str = "", offset: int = 0) -> None:
        """例外は完全一致だけとし、出力用には値を保持しない。"""
        if rule not in PRIVATE_BOUNDARY_RULES:
            if (path, rule, value) in self.exception_keys:
                return
            if path == POLICY_PATH and (rule, value) in self.policy_values:
                return
        if path not in self.locations:
            self.locations[path] = f"item-{len(self.locations) + 1}"
        line = text.count("\n", 0, offset) + 1 if text else 0
        self.findings.add((rule, self.locations[path], line))

    @staticmethod
    def reserved_host(host: str) -> bool:
        """文書・合成例のために予約されたドメインだけを判定する。"""
        host = host.lower().rstrip(".")
        return (
            host in {"localhost", "example.com", "example.org", "example.net"}
            or host.endswith((".example.com", ".example.org", ".example.net",
                              ".invalid", ".localhost", ".test"))
        )

    def allowed_host(self, host: str) -> bool:
        """共通URLホストの承認を、個々のメールアドレスへ拡張しない。"""
        return host.lower().rstrip(".") in self.hosts or self.reserved_host(host)

    def scan_text(self, path: str, text: str, depth: int = 0,
                  approved_asset: bool = False,
                  normalization_depth: int = 0) -> None:
        """本文と代表的なエンコードを上限付きで検査する。"""
        identity = (path, hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest(), depth, approved_asset, normalization_depth)
        if identity in self.text_checked:
            return
        self.text_checked.add(identity)
        for carrier in re.finditer(r"(?i)data:[^\s\"'<>]{0,120};base64,[A-Za-z0-9+/=]+", text):
            if not approved_asset:
                value = carrier.group() if len(carrier.group()) <= 128 else ""
                self.record(path, "embedded-data-review-required", value)
        for term in self.private_terms:
            if term in text.casefold():
                self.record(path, "private-term", "", text)
        for match in UUID.finditer(text):
            value = match.group().lower()
            if value not in self.constants and not synthetic(value):
                self.record(path, "unknown-uuid", match.group(), text,
                            match.start())
        for match in EMAIL.finditer(text) if "@" in text else ():
            value = match[1]
            if value is None:
                continue
            # OData relationship-binding member names are protocol annotations,
            # not mailbox values. Keep the same text in JSON values and all
            # other address-shaped member names subject to email inspection.
            if (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*@odata\.bind", value)
                    and match.start() > 0 and text[match.start() - 1] == '"'
                    and re.match(r'"\s*:', text[match.end():])):
                continue
            if value not in self.emails and not self.reserved_host(value.split("@")[-1]):
                self.record(path, "nonpublic-email", value, text, match.start())
        for match in URL.finditer(text) if "://" in text else ():
            value = match.group()
            try:
                parsed = urlsplit(value.rstrip(".,;)"))
                host = parsed.hostname
                if parsed.username or parsed.password:
                    self.record(path, "url-credentials", value, text, match.start())
                if host:
                    host = host.encode("idna").decode("ascii")
                    if (not self.allowed_host(host) and not self.safe_ip(host)
                            and re.fullmatch(r"[a-zA-Z0-9.-]+", host)):
                        self.record(path, "nonpublic-host", host, text, match.start())
                    if host in {"login.microsoftonline.com", "sts.windows.net"}:
                        tenant = parsed.path.strip("/").split("/", 1)[0]
                        if (tenant and tenant not in {"common", "organizations", "consumers"}
                                and not tenant.startswith(("$", "<", "{"))
                                and not synthetic(tenant)):
                            self.record(path, "tenant-url", tenant, text, match.start())
                if re.search(r"(?i)[?&](?:sig|token|code|key)=[^&\s]{12,}", value):
                    self.record(path, "signed-url", value, text, match.start())
            except (ValueError, UnicodeError):
                self.record(path, "unparseable-url", value, text, match.start())
        for match in IPV4.finditer(text):
            value = match.group()
            try:
                ipaddress.ip_address(value)
            except ValueError:
                continue
            if not self.safe_ip(value):
                self.record(path, "nonpublic-ip", value, text, match.start())
        for match in IPV6.finditer(text):
            value = match.group()
            try:
                ipaddress.ip_address(value)
            except ValueError:
                continue
            if not self.safe_ip(value):
                self.record(path, "nonpublic-ip", value, text, match.start())
        for match in CLOUD_HOST.finditer(text):
            if not self.allowed_host(match.group()):
                self.record(path, "nonpublic-host", match.group(), text,
                            match.start())
        for pattern, rule in ((LOCAL_PATH, "local-user-path"),
                              (TOKEN, "credential-pattern")):
            for match in pattern.finditer(text):
                self.record(path, rule, match.group(), text, match.start())
        for pattern, rule in ((ASSIGNMENT, "environment-identifier"),
                              (SECRET_ASSIGNMENT, "credential-assignment")):
            for match in pattern.finditer(text):
                value = match.group(1)
                if (not synthetic(value) and value.lower() not in self.constants
                        and not UUID.fullmatch(value)):
                    self.record(path, rule, value, text, match.start())
        for match in STANDARD_ENV_ASSIGNMENT.finditer(text):
            value = next(group for group in match.groups()[1:] if group is not None)
            if (not synthetic(value) and value.lower() not in self.constants
                    and not UUID.fullmatch(value)):
                self.record(path, "environment-variable-literal", value, text,
                            match.start())
        for match in UNQUOTED_CONFIG.finditer(text):
            if Path(path).suffix.lower() in {
                ".py", ".ts", ".tsx", ".js", ".mjs", ".bicep",
                ".bicepparam", ".ps1", ".sh",
            }:
                continue
            value = match.group(2)
            if (value not in {"str", "string", "int", "bool", "dict", "list",
                              "None", "number", "object", "true", "false"}
                    and not synthetic(value)
                    and value.lower() not in self.constants):
                self.record(path, "unquoted-sensitive-setting", value, text,
                            match.start())
        normalized = unicodedata.normalize("NFKC", html.unescape(unquote(text)))
        normalized = re.sub(r"\\u([0-9a-fA-F]{4})",
                            lambda m: chr(int(m.group(1), 16)), normalized)
        if normalized != text:
            # Whole-document URL/HTML/Unicode normalization is separate from
            # decoding a Base64 container. A triple-encoded URL must not consume
            # the Base64 budget for unrelated public identifiers in the file.
            if normalization_depth >= 3:
                if not approved_asset:
                    self.record(path, "encoding-depth-review-required", "")
            else:
                self.scan_text(path, normalized, depth, approved_asset,
                               normalization_depth + 1)
        if depth >= 3:
            if BASE64.search(text) and not approved_asset:
                self.record(path, "encoding-depth-review-required", "")
            return
        for match in BASE64.finditer(text):
            value = match.group()
            if re.fullmatch(r"[0-9a-fA-F]{32,128}", value):
                continue
            if len(value) > MAX_TEXT_BYTES * 2:
                self.record(path, "encoded-data-review-required", "")
                continue
            try:
                decoded = base64.b64decode(value + "=" * (-len(value) % 4),
                                           validate=True)
                binary_marker = decoded.startswith((
                    b"\x89PNG", b"\xff\xd8", b"PK\x03\x04", b"RIFF", b"ID3",
                    b"%PDF", b"\x1f\x8b",
                ))
                if binary_marker:
                    if not approved_asset:
                        self.record(path, "embedded-binary-review-required", "")
                elif decoded:
                    if b"\x00" in decoded and decoded.count(b"\x00") >= len(decoded) // 4:
                        # BOMのないUTF-16も、表示可能なら文字列として調べる。
                        try:
                            byte_order = ("utf-16-be" if decoded[::2].count(0)
                                          > decoded[1::2].count(0) else "utf-16-le")
                            decoded_text = decoded.decode(byte_order)
                            if any(ord(c) < 32 and c not in "\r\n\t" for c in decoded_text):
                                raise UnicodeError
                        except UnicodeError:
                            if not approved_asset:
                                self.record(path, "encoded-binary-review-required", "")
                            continue
                    else:
                        decoded_text = decoded.decode("utf-8")
                    self.scan_text(path, decoded_text, depth + 1, approved_asset)
            except (ValueError, UnicodeError):
                context = text[max(0, match.start() - 80):match.start()]
                if re.search(r"(?i)(?:b64decode|frombase64string)\s*\(\s*b?[\"']$", context):
                    if not approved_asset:
                        self.record(path, "encoded-binary-review-required", "")
                continue

    @staticmethod
    def safe_ip(value: str) -> bool:
        """文書用・ループバック・未指定アドレスだけを共通で許可する。"""
        try:
            address = ipaddress.ip_address(value)
            return address.is_unspecified or any(
                address.version == network.version and address in network
                for network in DOCUMENTATION_NETWORKS
            )
        except ValueError:
            return False

    def binary_approved(self, path: str, data: bytes) -> bool:
        """既に内容を目視確認した配布素材との完全一致だけを認める。"""
        digest = hashlib.sha256(data).hexdigest()
        return (path, digest) in self.binary_keys

    def scan_blob(self, path: str, data: bytes, mode: str = "100644") -> None:
        """ファイル名・種別・本文を調べ、未知のバイナリーは拒否する。"""
        identity = (path, hashlib.sha256(data).hexdigest(), mode)
        if identity in self.checked:
            return
        self.checked.add(identity)
        self.files += 1
        self.scan_text("@path", path)
        if SENSITIVE_PATH.search(path) and not path.endswith(".example"):
            self.record(path, "sensitive-path", path)
        if mode not in {"100644", "100755"}:
            self.record(path, "unsupported-file-mode", "")
            return
        if len(data) > MAX_TEXT_BYTES:
            if not self.binary_approved(path, data):
                self.record(path, "oversize-review-required", "")
            return
        try:
            if data.startswith((b"\xff\xfe", b"\xfe\xff")):
                text = data.decode("utf-16")
            else:
                text = data.decode("utf-8-sig")
            if "\x00" in text:
                raise UnicodeError
        except UnicodeError:
            if not self.binary_approved(path, data):
                self.record(path, "binary-review-required", "")
            return
        self.scan_text(path, text, approved_asset=self.binary_approved(path, data))

    def index(self) -> None:
        """作業ファイルではなくステージされた実際のバイト列を調べる。"""
        records = git(self.repository, "ls-files", "--stage", "-z")
        entries = []
        for record in records.split(b"\0"):
            if not record:
                continue
            header, name = record.split(b"\t", 1)
            mode, oid, stage = header.split()
            if stage != b"0":
                raise InspectionError("unmerged-index")
            if self.reject_private_tracking(os.fsdecode(name)):
                continue
            if self.local_only_path(os.fsdecode(name)):
                self.record(os.fsdecode(name), "local-only-path-tracked", "")
            entries.append((os.fsdecode(name), oid.decode(), mode.decode()))
        self.prefetch_blobs([oid for _, oid, _ in entries])
        for name, oid, mode in entries:
            self.scan_blob(name, self.blob(oid), mode)
        self.current_metadata()

    def tracked(self) -> None:
        """追跡対象の現在の作業ファイルを調べる。"""
        for name in git(self.repository, "ls-files", "-z").split(b"\0"):
            if name:
                path = os.fsdecode(name)
                if self.reject_private_tracking(path):
                    continue
                if self.local_only_path(path):
                    self.record(path, "local-only-path-tracked", "")
                self.work_file(path)

    @staticmethod
    def private_runtime_path(path: str) -> bool:
        """実情報の保管を認めたチェックアウト直下の2領域だけを判定する。"""
        return any(path == root or path.startswith(root + "/")
                   for root in PRIVATE_RUNTIME_ROOTS)

    def reject_private_tracking(self, path: str) -> bool:
        """私有領域のGit混入は、内容を読まず許可リストにも関係なく拒否する。"""
        if not self.private_runtime_path(path):
            return False
        self.record(path, "private-runtime-path-tracked", path)
        return True

    @staticmethod
    def local_only_path(path: str) -> bool:
        """公開Gitツリーへ新たに含めないローカル専用ルートを判定する。"""
        return any(path == root or path.startswith(root + "/")
                   for root in LOCAL_ONLY_TRACKED_ROOTS)

    def check_local_only_tip(self, revision: str) -> None:
        """現在または明示送信する先端ツリーだけに追跡禁止を適用する。"""
        names = git(self.repository, "ls-tree", "-r", "-z", "--name-only", revision)
        for name in names.split(b"\0"):
            if name and self.local_only_path(os.fsdecode(name)):
                self.record(os.fsdecode(name), "local-only-path-tracked", "")

    def work_file(self, name: str) -> None:
        """リンクは追跡せず、読み取り不能も安全側で止める。"""
        path = self.repository / name
        if path.is_symlink():
            rule = ("private-runtime-root-symlink" if name in PRIVATE_RUNTIME_ROOTS
                    else "symlink-review-required")
            self.record(name, rule, name)
            return
        try:
            if path.exists():
                self.scan_blob(name, path.read_bytes())
        except OSError as error:
            raise InspectionError("worktree-unreadable") from error

    def worktree(self, strict: bool = False) -> None:
        """私有2領域は常に本文を読まず、追跡混入とルートのリンクは拒否する。"""
        def failed(_error: OSError) -> None:
            raise InspectionError("worktree-unreadable")

        for name in git(self.repository, "ls-files", "-z").split(b"\0"):
            if name:
                self.reject_private_tracking(os.fsdecode(name))
        for root, directories, files in os.walk(
                self.repository, followlinks=False, onerror=failed):
            if Path(root) == self.repository:
                directories[:] = [item for item in directories if item != ".git"]
                files = [item for item in files if item != ".git"]
            for item in directories[:]:
                path = Path(root) / item
                if path.is_symlink():
                    self.work_file(path.relative_to(self.repository).as_posix())
                    directories.remove(item)
                elif path.relative_to(self.repository).as_posix() in PRIVATE_RUNTIME_ROOTS:
                    directories.remove(item)
                elif (not strict and path.relative_to(self.repository).as_posix()
                      in GENERATED_DEPENDENCY_ROOTS | LOCAL_ONLY_TRACKED_ROOTS):
                    directories.remove(item)
            for item in files:
                self.work_file((Path(root) / item).relative_to(
                    self.repository).as_posix())

    def current_metadata(self) -> None:
        """現在のブランチと公開用著者・コミッター情報を検査する。"""
        self.scan_text("@refs", "\n".join(self.public_refs()))
        for kind in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
            identity = git(self.repository, "var", kind)
            self.scan_text("@identity", identity.decode("utf-8", "strict"))
            name = identity.decode("utf-8", "strict").split(" <", 1)[0]
            if name not in self.authors:
                self.record("@identity", "unapproved-author-name", "")

    def public_refs(self) -> list[str]:
        """通常の公開対象となるブランチ・追跡参照・タグ名を取得する。"""
        refs = git(self.repository, "for-each-ref", "--format=%(refname)",
                   "refs/heads/", "refs/remotes/", "refs/tags/")
        return refs.decode("utf-8", "strict").splitlines()

    def blob(self, oid: str) -> bytes:
        """同じGitオブジェクトは再読込せず、内容を外へ表示しない。"""
        if oid not in self.blobs:
            self.prefetch_blobs([oid])
        return self.blobs[oid]

    def prefetch_blobs(self, oids: list[str]) -> None:
        """Bound each batch while caching only object bytes in this process."""
        pending = list(dict.fromkeys(oid for oid in oids if oid not in self.blobs))
        for start in range(0, len(pending), 256):
            self.blobs.update(git_objects(self.repository, pending[start:start + 256]))

    def scan_tag(self, oid: str) -> str:
        """注釈付きタグのメッセージとtaggerを、参照外オブジェクトでも調べる。"""
        raw = git_objects(self.repository, [oid], "tag")[oid]
        header = raw.partition(b"\n")[0]
        if not re.fullmatch(rb"object (?:[0-9a-f]{40}|[0-9a-f]{64})", header):
            raise InspectionError("invalid-tag-object")
        tag = raw.decode("utf-8", "strict")
        self.scan_text("@tag", tag)
        for line in tag.splitlines():
            if line.startswith("tagger "):
                tagger_name = line[7:].split(" <", 1)[0]
                if tagger_name not in self.authors:
                    self.record("@tag", "unapproved-author-name", "")
        return header[7:].decode("ascii")

    def require_complete_history(self) -> None:
        version = re.match(rb"git version (\d+)\.(\d+)(?:\.|\s)",
                           git(self.repository, "--version"))
        if version is None or tuple(map(int, version.groups())) < (2, 37):
            raise InspectionError("history-requires-git-2.37-or-newer")
        if git(self.repository, "rev-parse", "--is-shallow-repository").strip() != b"false":
            raise InspectionError("incomplete-shallow-history")

    def inspect_tag_chain(self, oid: str, kind: bytes) -> str | None:
        for _ in range(16):
            if kind == b"commit":
                return oid
            if kind != b"tag":
                return None
            oid = self.scan_tag(oid)
            kind = git(self.repository, "cat-file", "-t", oid).strip()
        raise InspectionError("tag-nesting-review-required")

    def history_roots(self, revisions: list[str] | None = None) -> list[str]:
        """対象の参照名とタグを検査し、動く参照名をコミットIDに固定する。"""
        if revisions is not None:
            resolved = []
            for revision in dict.fromkeys(revisions):
                self.scan_text("@requested-refs", revision)
                oid = git(self.repository, "rev-parse", "--verify", "--end-of-options",
                          revision + "^{object}").strip().decode("ascii")
                commit = self.inspect_tag_chain(oid, git(self.repository, "cat-file", "-t", oid).strip())
                if commit is None:
                    raise InspectionError("unsupported-push-object")
                self.check_local_only_tip(commit)
                resolved.append(commit)
            return resolved
        head = git(self.repository, "rev-parse", "--verify", "HEAD^{commit}").strip().decode("ascii")
        self.check_local_only_tip(head)
        return [head, *self.public_ref_roots()]

    def public_ref_roots(self) -> list[str]:
        roots = []
        refs = git(self.repository, "for-each-ref", "--format=%(objectname)%00%(objecttype)%00%(refname)",
                   "refs/heads/", "refs/remotes/", "refs/tags/")
        for record in refs.splitlines():
            oid, kind, name = record.split(b"\0")
            self.scan_text("@refs", name.decode("utf-8", "strict"))
            root = self.inspect_tag_chain(oid.decode("ascii"), kind)
            if root is not None:
                roots.append(root)
        return roots

    def verified_checkpoint(self, rules: str, ancestor_of: str | None = None) -> str | None:
        if self.private_terms:
            return None
        prefix = "refs/tags/"
        try:
            refs = git(self.repository, "for-each-ref", "--sort=-taggerdate",
                       "--format=%(refname) %(objectname) %(objecttype)",
                       f"{prefix}{CHECKPOINT_PREFIX}*-{rules}")
            candidates = [(ref, oid) for ref, oid, kind in
                          (record.split() for record in refs.decode("utf-8").splitlines())
                          if kind == "tag" and ref.startswith(prefix)
                          and CHECKPOINT_TAG.fullmatch(ref[len(prefix):])]
            if not candidates:
                return None
            official = official_checkpoint_refs(self.repository, rules)
        except (InspectionError, OSError, ValueError):
            return None
        for ref, oid in candidates:
            if official.get(ref) != oid:
                continue
            try:
                raw = git_objects(self.repository, [oid], "tag")[oid]
                commit = checkpoint_commit(raw, ref[len(prefix):], rules)
                if commit is None:
                    continue
                if git(self.repository, "cat-file", "-t", commit).strip() != b"commit":
                    continue
                if ancestor_of is not None:
                    git(self.repository, "merge-base", "--is-ancestor", commit, ancestor_of)
                return commit
            except (InspectionError, UnicodeError):
                continue
        return None

    def pre_push_checkpoint(self) -> str | None:
        try:
            return self.verified_checkpoint(checkpoint_rules_sha256(self.policy_bytes))
        except (InspectionError, OSError, ValueError):
            return None

    def issue_checkpoint(self) -> str | None:
        self.require_complete_history()
        if git(self.repository, "symbolic-ref", "-q", "HEAD").strip() != CHECKPOINT_REF.encode("ascii"):
            raise InspectionError("checkpoint-requires-local-main")
        commit = official_main_oid(self.repository)
        if git(self.repository, "rev-parse", "--verify", "HEAD^{commit}").strip() != commit.encode("ascii"):
            raise InspectionError("checkpoint-local-main-does-not-match")

        # The running rules must match the rules committed on the official main.
        rules = checkpoint_rules_sha256(self.policy_bytes)
        official_rules = rules_sha256(
            git(self.repository, "show", f"{commit}:{SCANNER_PATH}"),
            git(self.repository, "show", f"{commit}:{POLICY_PATH}"),
        )
        if rules != official_rules:
            raise InspectionError("checkpoint-rules-do-not-match-main")
        self.current_metadata()
        self.check_local_only_tip(commit)
        checkpoint = self.verified_checkpoint(rules, ancestor_of=commit)
        self.inspect_history([commit], checkpoint)
        if self.findings:
            return None
        if official_main_oid(self.repository) != commit or checkpoint_rules_sha256(self.policy_bytes) != rules:
            raise InspectionError("checkpoint-input-changed-during-inspection")

        name = checkpoint_name(commit, rules)
        ref = f"refs/tags/{name}"
        matching = git(self.repository, "for-each-ref", "--format=%(refname) %(objectname)", ref)
        for line in matching.decode("ascii").splitlines():
            existing_ref, oid = line.split()
            if existing_ref == ref:
                raw = git_objects(self.repository, [oid], "tag")[oid]
                if checkpoint_commit(raw, name, rules) != commit:
                    raise InspectionError("checkpoint-existing-tag-could-not-be-verified")
                self.scan_tag(oid)
                return name if not self.findings else None

        tagger = git(self.repository, "var", "GIT_COMMITTER_IDENT").rstrip(b"\r\n")
        content = (f"object {commit}\ntype commit\ntag {name}\ntagger ".encode("ascii")
                   + tagger + b"\n\n" + checkpoint_message(rules))
        oid = git(self.repository, "mktag", input_data=content).strip().decode("ascii")
        self.scan_tag(oid)
        if self.findings:
            return None
        # Create the ref only after inspecting the tag object. Never replace a tag.
        git(self.repository, "update-ref", ref, oid, "")
        return name

    def inspect_history(self, roots: list[str], checkpoint: str | None = None) -> None:
        """Inspect selected commit ancestry outside any verified checkpoint."""
        if not roots:
            return
        all_roots = list(dict.fromkeys(roots))
        if any(not GIT_OID.fullmatch(oid) for oid in all_roots) or (
                checkpoint is not None and not GIT_OID.fullmatch(checkpoint)):
            raise InspectionError("invalid-git-history")
        if checkpoint is not None:
            all_roots.append(f"^{checkpoint}")
        revisions = "\n".join(all_roots) + "\n"
        commits = [commit.decode("ascii") for commit in
                   git(self.repository, "rev-list", "--stdin",
                       input_data=revisions.encode("ascii")).splitlines()]
        metadata = git_commit_metadata(self.repository, commits)
        entries = []
        # An unchanged path inherits its checked bytes and mode from the
        # first parent. For root commits the comparison starts at an empty tree.
        for path, blob, mode in sorted(git_tree_changes(self.repository, commits)):
            if self.reject_private_tracking(path):
                continue
            if mode == "160000":
                self.record(path, "unsupported-git-object", "")
                continue
            entries.append((path, blob, mode))
        self.prefetch_blobs([blob for _, blob, _ in entries])
        for path, blob, mode in entries:
            self.scan_blob(path, self.blob(blob), mode)
        for oid in commits:
            self.commits += 1
            metadata_text = metadata[oid]
            self.scan_text("@commit", metadata_text)
            fields = metadata_text.splitlines()
            if len(fields) < 4:
                raise InspectionError("invalid-commit-metadata")
            for name in (fields[0], fields[2]):
                if name not in self.authors:
                    self.record("@commit", "unapproved-author-name", "")

    def push_revisions(self, data: str) -> list[str]:
        """送信先の名前を検査し、Gitから渡された送信対象を取り出す。"""
        revisions = []
        for line in data.splitlines():
            fields = line.split()
            if len(fields) != 4:
                raise InspectionError("invalid-pre-push-input")
            local_ref, local_oid, remote_ref, remote_oid = fields
            if not all(GIT_OID.fullmatch(oid)
                       for oid in (local_oid, remote_oid)):
                raise InspectionError("invalid-pre-push-input")
            self.scan_text("@push-refs", local_ref + "\n" + remote_ref)
            if set(local_oid) != {"0"}:
                revisions.append(local_oid)
        return revisions


def main() -> int:
    """CLI入力を検査し、結果は値を含まない固定形式で出力する。"""
    parser = SafeParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=Path.cwd())
    parser.add_argument("--policy", type=Path,
                        default=Path(__file__).with_name("public-data-policy.json"))
    parser.add_argument("--staged", action="store_true")
    parser.add_argument("--tracked", action="store_true")
    parser.add_argument("--worktree", action="store_true")
    parser.add_argument("--worktree-strict", action="store_true")
    parser.add_argument("--all-history", action="store_true")
    parser.add_argument("--revisions", nargs="+")
    parser.add_argument("--commit-message", type=Path)
    parser.add_argument("--pre-push-refs", action="store_true")
    parser.add_argument("--use-checkpoints", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--issue-checkpoint", action="store_true",
                        help="audit official main and create a local checkpoint tag")
    args = parser.parse_args()
    ordinary_checks = (args.staged, args.tracked, args.worktree, args.worktree_strict,
                       args.all_history, args.revisions, args.commit_message, args.pre_push_refs)
    if (args.use_checkpoints and not (args.all_history and args.pre_push_refs)
            or args.issue_checkpoint and any(ordinary_checks)):
        parser.error("invalid inspection combination")
    try:
        guard = Guard(args.repository, args.policy)
        tag = None
        if args.issue_checkpoint:
            tag = guard.issue_checkpoint()
        else:
            inspect(guard, args)
        if guard.findings:
            for rule, location, line in sorted(guard.findings)[:100]:
                print(f"public-data-guard: BLOCK {rule} location={location} line={line}")
            print(f"public-data-guard: BLOCK findings={len(guard.findings)}; "
                  "values and paths withheld")
            return 1
        print(f"public-data-guard: PASS files={guard.files} commits={guard.commits}")
        if tag:
            print(f"public-data-guard: CHECKPOINT {tag}")
        return 0
    except (InspectionError, OSError, UnicodeError, ValueError) as error:
        code = str(error) if isinstance(error, InspectionError) else "inspection-failed"
        print(f"public-data-guard: ERROR {code}; operation refused")
        return 2


def inspect(guard: Guard, args: argparse.Namespace) -> None:
    if args.staged:
        guard.index()
    if args.worktree or args.worktree_strict:
        guard.worktree(strict=args.worktree_strict)
    if any((args.all_history, args.revisions, args.pre_push_refs)):
        guard.require_complete_history()
    public_roots = guard.history_roots() if args.all_history else []
    explicit_revisions = list(args.revisions or [])
    if args.pre_push_refs:
        explicit_revisions.extend(guard.push_revisions(sys.stdin.read()))
    explicit_roots = guard.history_roots(explicit_revisions) if explicit_revisions else []
    if explicit_roots and not public_roots:
        guard.public_ref_roots()
    checkpoint = guard.pre_push_checkpoint() if args.use_checkpoints else None
    guard.inspect_history(public_roots + explicit_roots, checkpoint)
    if args.commit_message:
        guard.scan_text("@pending-message", args.commit_message.read_text("utf-8"))
        guard.current_metadata()
    if args.tracked or not any((
            args.staged, args.worktree, args.worktree_strict,
            args.all_history, args.revisions, args.commit_message,
            args.pre_push_refs)):
        guard.tracked()


if __name__ == "__main__":
    sys.exit(main())
