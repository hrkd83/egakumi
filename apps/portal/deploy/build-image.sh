#!/usr/bin/env bash
# 専用の一時Linux VMで公開ソースからローカルイメージを作成して検査する。
# Entraアプリのsecretや人のAzureログイン情報は受け取らない。
set -euo pipefail
set +x
umask 077
stage=prepare
work=''
image=''
finish() {
    result=$?
    trap - EXIT
    if [ "$result" -ne 0 ] && [ -n "$image" ]; then docker image rm "$image" >/dev/null 2>&1 || true; fi
    if [ -n "$work" ]; then rm -rf -- "$work"; fi
    if [ "$result" -ne 0 ]; then
        printf 'CORE_PORTAL_IMAGE_RESULT={"status":"failed","stage":"%s"}\n' "$stage"
    fi
    exit "$result"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
[ "$EUID" = 0 ]
. /etc/os-release
[ "$ID" = ubuntu ] && [ "$VERSION_ID" = 24.04 ]
stage=build-lock
exec 9>/run/lock/egakumi-private-image.lock
flock -n 9
work=$(mktemp -d /var/tmp/egakumi-portal-image.XXXXXXXX)
export DOCKER_CONFIG="$work/docker"
mkdir -p "$DOCKER_CONFIG" "$work/source"
export CORE_BUILD_REGISTRY='__REGISTRY__'
image="$CORE_BUILD_REGISTRY/portal:__BUILD_TAG__"
stage=source
cat > "$work/source.b64" <<'CORE_SOURCE'
__SOURCE_BASE64__
CORE_SOURCE
python3 - "$work" <<'PY'
import base64, hashlib, io, pathlib, tarfile, sys
folder = pathlib.Path(sys.argv[1])
data = base64.b64decode((folder / 'source.b64').read_bytes().replace(b'\n', b''), validate=True)
if hashlib.sha256(data).hexdigest() != '__SOURCE_SHA256__':
    raise SystemExit(1)
top = {'Dockerfile', '.dockerignore', 'package.json', 'package-lock.json', 'next.config.ts',
       'tsconfig.json', 'proxy.ts'}
extra = {'scripts/migrate-auth.ts', 'scripts/auth-migrations.ts', 'scripts/auth-runtime-grants.ts',
         'scripts/prepare-model-catalog.ts',
         'scripts/prepare-realtime-worklet.ts', 'scripts/serve-portal.ts',
         'deploy/build-image.sh', 'styles/shadcn.LICENSE.md'}
extensions = {
    'app': {'.ts', '.tsx', '.css', '.json', '.ico', '.svg', '.png', '.jpg', '.jpeg', '.webp', '.avif'},
    'components': {'.ts', '.tsx', '.css'}, 'lib': {'.ts', '.tsx', '.json'}, 'styles': {'.css'},
    'public': {'.ico', '.svg', '.png', '.jpg', '.jpeg', '.webp', '.avif', '.gif', '.woff', '.woff2', '.wav'}, 'sql': {'.sql'},
}
seen, total = set(), 0
# Python標準のXZ読取を使い、追加のxzコマンドやパッケージには依存しない。
with tarfile.open(fileobj=io.BytesIO(data), mode='r:xz') as archive:
    for item in archive.getmembers():
        path = pathlib.PurePosixPath(item.name)
        total += item.size
        allowed = item.name in top or item.name in extra or (
            len(path.parts) > 1 and path.suffix.lower() in extensions.get(path.parts[0], set()))
        if (not item.isfile() or path.is_absolute() or '..' in path.parts or '\\' in item.name or ':' in item.name
                or item.name in seen or item.size > 5_000_000 or total > 20_000_000 or len(seen) >= 1000
                or any(part in ('node_modules', '.next', '.git', 'tests', 'secrets') or part.startswith('.env') for part in path.parts)
                or not allowed):
            raise SystemExit(1)
        seen.add(item.name)
        target = folder / 'source' / item.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(archive.extractfile(item).read())
PY
# Ubuntuの署名付きパッケージを利用。既存Dockerの設定・資格情報は変更しない。
stage=docker-install
if ! command -v docker >/dev/null 2>&1; then
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 update >"$work/install.log" 2>&1
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -y --no-install-recommends docker.io >>"$work/install.log" 2>&1
fi
systemctl start docker >"$work/docker-start.log" 2>&1
docker info >"$work/docker-info.log" 2>&1
stage=image-build
# hostネットワークで既存のVM→Firewall経路を使う。Dockerのiptables設定は変更しない。
DOCKER_BUILDKIT=0 docker build --pull --network host --tag "$image" "$work/source" >"$work/build.log" 2>&1
stage=image-content-check
# 配備時と同じ非rootユーザーで本体とSQL資材の読み取りを確認する。
# Azureの秘密情報は渡さず、ネットワークも切った状態で検査する。
docker run --rm --network none --entrypoint node "$image" --conditions=react-server --experimental-strip-types --input-type=module -e \
    'import fs from "node:fs"; if (process.getuid() === 0) throw Error("root runtime"); for (const file of ["server.js", "sql/001_initial.sql", "sql/011_api_authentication.sql", "sql/012_subscription_graph_flow.sql", "sql/013_subscription_operation.sql", "scripts/migrate-auth.ts", "scripts/auth-migrations.ts", "scripts/auth-runtime-grants.ts", "scripts/serve-portal.ts", "lib/realtime-relay.ts", "public/realtime-audio-worklet.js"]) fs.accessSync(file); await import("./scripts/serve-portal.ts");' \
    >"$work/startup-check.log" 2>&1
stage=image-id
image_id=$(docker image inspect "$image" --format '{{.Id}}')
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]]
printf 'CORE_PORTAL_IMAGE_RESULT={"status":"local-image","imageId":"%s","sourceSha256":"__SOURCE_SHA256__"}\n' "$image_id"
