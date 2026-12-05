"""証明書Jobの公開ソースを一時Linux VMで構築する。"""
from __future__ import annotations

from pathlib import Path
import re

from . import credential_image, image_build
from .paths import REPOSITORY
from .private_permissions import check_private_permissions

MARKER = 'CORE_CERTIFICATE_IMAGE_RESULT='
IMAGE_REPOSITORY = 'certificate-jobs'
REGISTRY_API = '2025-11-01'


def _sources(root):
    root = Path(root).resolve()
    sources = [root / 'apps/certificate-jobs' / name
               for name in ('Dockerfile', 'job.py', 'certificate-job.ps1', 'staging-ca.crt')]
    return sources + [root / 'infra/guest/certificate.ps1',
                      root / 'apps/certificate-jobs/plugins/EgakumiAzureDns.ps1']


def source_bundle(root=REPOSITORY):
    return image_build.source_bundle(_sources(root))


ensure_private_registry = image_build.ensure_private_registry


def targets(config, state):
    return image_build.build_targets(config, state, output='certificateBootstrap', repository=IMAGE_REPOSITORY)


def render_build_script(config, target, data, source_hash, build_tag, root=REPOSITORY):
    check = Path(root).resolve() / 'apps/certificate-jobs/deploy/check-image.sh'
    if not check.is_file() or check.resolve() != check:
        raise ValueError('Certificate image check is not an approved regular file')
    return image_build.render_private_build_script(
        root, config, target, data, source_hash, build_tag, repository=IMAGE_REPOSITORY, marker=MARKER,
        names=[path.name for path in _sources(root)], startup_check=check.read_text(encoding='utf-8'))


def parse_build_result(view, source_hash):
    if view.get('executionState') == 'Succeeded' and type(view.get('exitCode')) is not int:
        raise ValueError('Certificate image build did not return a valid exit code')
    return image_build.parse_build_result(view, source_hash, marker=MARKER, label='Certificate')


def build_or_reuse(config, outputs, transport, save_json, workspace, *, repository=REPOSITORY, **timing):
    state = {'outputs': outputs}
    data, source_hash = source_bundle(repository)
    path = workspace.checked(workspace.state / 'certificate-image-build.json')
    if path.exists():
        check_private_permissions(path)
    prior = image_build.read_build_receipt(path)
    return credential_image.build_image(
        config, state, transport, data=data, source_hash=source_hash, prior_receipt=prior,
        record=lambda result: save_json(path, result), registry_api=REGISTRY_API, **timing,
        pipeline=(targets, lambda c, t, d, h, b: render_build_script(c, t, d, h, b, repository),
                  parse_build_result, ensure_private_registry, '証明書Job', MARKER), repository=repository)
