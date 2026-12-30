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
work=$(mktemp -d /var/tmp/egakumi-private-image.XXXXXXXX)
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
data = base64.b64decode((folder / 'source.b64').read_bytes().strip(), validate=True)
if hashlib.sha256(data).hexdigest() != '__SOURCE_SHA256__':
    raise SystemExit(1)
with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
    required = set(__REQUIRED_SOURCE_NAMES__)
    members = archive.getmembers()
    if len(members) != len(required) or {member.name for member in members} != required:
        raise SystemExit(1)
    for item in members:
        if not item.isfile() or not 0 < item.size <= 512 * 1024:
            raise SystemExit(1)
        relative = pathlib.PurePosixPath(item.name)
        if relative.is_absolute() or '..' in relative.parts or relative.as_posix() != item.name:
            raise SystemExit(1)
        target = folder / 'source' / relative
        target.parent.mkdir(exist_ok=True, mode=0o700)
        target.write_bytes(archive.extractfile(item).read())
PY
# Ubuntuの署名付きパッケージを利用。既存Dockerの設定・資格情報は変更しない。
stage=docker-install
packages=()
if ! command -v docker >/dev/null 2>&1; then
    packages+=(docker.io)
fi
if [ '__IMAGE_REPOSITORY__' = pii-relay ] && ! docker buildx version >/dev/null 2>&1; then
    packages+=(docker-buildx)
fi
if (( ${#packages[@]} )); then
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 update >"$work/install.log" 2>&1
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -y --no-install-recommends "${packages[@]}" >>"$work/install.log" 2>&1
fi
systemctl start docker >"$work/docker-start.log" 2>&1
docker info >"$work/docker-info.log" 2>&1
stage=image-build
# hostネットワークで既存のVM→Firewall経路を使う。Dockerのiptables設定は変更しない。
export DOCKER_BUILDKIT=0
options=()
if [ '__IMAGE_REPOSITORY__' = pii-relay ]; then
    # VM の標準 CA バンドルを依存取得時だけマウントし、context・レイヤーに含めない。
    export DOCKER_BUILDKIT=1
    test -s /etc/ssl/certs/ca-certificates.crt
    options+=(--secret id=build_ca,src=/etc/ssl/certs/ca-certificates.crt)
fi
docker build --pull --platform linux/amd64 --network host "${options[@]}" --tag "$image" "$work/source" >"$work/build.log" 2>&1
stage=image-startup-check
__STARTUP_CHECK__
stage=image-id
image_id=$(docker image inspect "$image" --format '{{.Id}}')
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]]
printf '__RESULT_MARKER__{"status":"local-image","imageId":"%s","sourceSha256":"__SOURCE_SHA256__"}\n' "$image_id"
