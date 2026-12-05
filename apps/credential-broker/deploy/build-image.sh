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
        printf '__RESULT_MARKER__{"status":"failed","stage":"%s"}\n' "$stage"
    fi
    exit "$result"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
[ "$EUID" = 0 ]
. /etc/os-release
[ "$ID" = ubuntu ] && [ "$VERSION_ID" = 24.04 ]
exec 9>/run/lock/egakumi-private-image.lock
flock -n 9
work=$(mktemp -d /var/tmp/egakumi-__IMAGE_REPOSITORY__-image.XXXXXXXX)
export DOCKER_CONFIG="$work/docker"
mkdir -p "$DOCKER_CONFIG" "$work/source"
export CORE_BUILD_REGISTRY='__REGISTRY__'
image="$CORE_BUILD_REGISTRY/__IMAGE_REPOSITORY__:__BUILD_TAG__"
stage=source
cat > "$work/source.b64" <<'CORE_SOURCE'
__SOURCE_BASE64__
CORE_SOURCE
python3 - "$work" <<'PY'
import base64, hashlib, io, pathlib, tarfile, sys
folder = pathlib.Path(sys.argv[1])
data = base64.b64decode((folder / 'source.b64').read_bytes(), validate=False)
if hashlib.sha256(data).hexdigest() != '__SOURCE_SHA256__':
    raise SystemExit(1)
with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
    for item in archive.getmembers():
        path = pathlib.PurePosixPath(item.name)
        if (not item.isfile() or path.is_absolute() or '..' in path.parts
                or not (item.name in ('Dockerfile', 'requirements.txt')
                        or (len(path.parts) == 2 and path.parts[0] in __SOURCE_SUBDIRECTORIES__))):
            raise SystemExit(1)
        target = folder / 'source' / item.name
        target.parent.mkdir(exist_ok=True)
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
stage=image-startup-check
# 配備時と同じ非rootユーザーで必要なモジュールを読み込む。
# Azureの秘密情報は渡さず、ネットワークも切った状態で検査する。
docker run --rm --network none --entrypoint python "$image" -c \
    '__STARTUP_CHECK__' \
    >"$work/startup-check.log" 2>&1
stage=image-id
image_id=$(docker image inspect "$image" --format '{{.Id}}')
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]]
printf '__RESULT_MARKER__{"status":"local-image","imageId":"%s","sourceSha256":"__SOURCE_SHA256__"}\n' "$image_id"
