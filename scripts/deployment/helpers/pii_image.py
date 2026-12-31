"""PII 専用中継の実行に必要な公開ファイルだけを一時ワーカーへ渡す。"""
from . import credential_image, image_build
from .current_foundation import _owned, _prefix
from .paths import REPOSITORY
from .private_permissions import check_private_permissions
from .registry_naming import registry_name

REPOSITORY_NAME = "pii-relay"
MARKER = "CORE_PII_IMAGE_RESULT="
FILES = ("Dockerfile", "requirements.txt", "pii_relay/__init__.py", "pii_relay/app.py",
         "pii_relay/masking.py", "pii_relay/pii_backend.py", "pii_relay/pii_language.py",
         "pii_relay/pii_reuse.py", "pii_relay/pii_rules.py", "pii_relay/requests.py",
         "pii_relay/runtime.py", "pii_relay/server.py", "pii_relay/session.py")


def bundle(root=REPOSITORY):
    source = root / "apps" / REPOSITORY_NAME
    return image_build.source_bundle([source / name for name in FILES], root=source)


def targets(config, state):
    return image_build.build_targets(config, state, output="registry", repository=REPOSITORY_NAME)


def registry_state(config, transport):
    name = registry_name(config["resourceStem"])
    identifier = _prefix(config, "svc") + "Microsoft.ContainerRegistry/registries/" + name
    registry = _owned(config, transport, identifier, credential_image.REGISTRY_API, "svc")
    image_build.ensure_private_registry(registry)
    state = {"outputs": {"registry": {"registryName": registry["name"]}}}
    image_build.registry_generation(registry, targets(config, state))
    return state


def render(config, target, data, source_hash, tag):
    check = ('docker run --rm --network none "$image" python -B -c '
             "'import os, pii_relay.app, pii_relay.pii_backend, pii_relay.server; assert os.getuid() != 0' "
             '>"$work/startup-check.log" 2>&1')
    return image_build.render_private_build_script(
        REPOSITORY, config, target, data, source_hash, tag, repository=REPOSITORY_NAME,
        marker=MARKER, names=FILES, startup_check=check)


def parse(view, source_hash):
    return image_build.parse_build_result(view, source_hash, marker=MARKER, label=REPOSITORY_NAME)


def build(config, transport, state, workspace, save_json):
    data, source_hash = bundle()
    path = workspace.checked(workspace.state / "pii-relay-build.json")
    if path.exists():
        check_private_permissions(path)
    return credential_image.build_image(
        config, state, transport, data=data, source_hash=source_hash,
        record=lambda result: save_json(path, result), prior_receipt=image_build.read_build_receipt(path),
        pipeline=(targets, render, parse, image_build.ensure_private_registry, REPOSITORY_NAME, MARKER))
