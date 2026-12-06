#!/usr/bin/env bash
# 照合済みの一時ローカルイメージだけを非公開ACRに登録する。
set -euo pipefail
set +x
umask 077
stage=verify-local-image
work=''
finish() {
    result=$?
    trap - EXIT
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
work=$(mktemp -d /var/tmp/egakumi-private-image-push.XXXXXXXX)
export DOCKER_CONFIG="$work/docker"
mkdir -p "$DOCKER_CONFIG"
export CORE_BUILD_REGISTRY='__REGISTRY__'
export CORE_BUILD_TENANT='__TENANT__'
image="$CORE_BUILD_REGISTRY/__IMAGE_REPOSITORY__:__BUILD_TAG__"
expected_id='__LOCAL_IMAGE_ID__'
verify_image() {
    [ "$(docker image inspect "$image" --format '{{.Id}}')" = "$expected_id" ]
}
verify_image
stage=registry-login
# この実行専用の割り当て済みIDを指定してトークンを取得し、標準ACR交換APIへ渡す。
# プロキシ・HTTPリダイレクト・例外本文の出力は使わず、tokenはstdinだけでDockerへ渡す。
cat > "$work/registry-login.py" <<'PY'
import json, os, sys
from urllib.parse import urlencode
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None
try:
    opener = build_opener(ProxyHandler({}), NoRedirect())
    url = '__IMDS_ORIGIN__/metadata/identity/oauth2/token?' + urlencode({
        'api-version': '2018-02-01', 'resource': 'https://management.azure.com/',
        'msi_res_id': '__WORKER_IDENTITY__'})
    with opener.open(Request(url, headers={'Metadata': 'true'}), timeout=20) as response:
        token = json.load(response)['access_token']
    registry = os.environ['CORE_BUILD_REGISTRY']
    form = urlencode({'grant_type': 'access_token', 'service': registry,
                      'tenant': os.environ['CORE_BUILD_TENANT'], 'access_token': token}).encode()
    request = Request('https://' + registry + '/oauth2/exchange', data=form,
                      headers={'Content-Type': 'application/x-www-form-urlencoded'})
    with opener.open(request, timeout=30) as response:
        refresh = json.load(response)['refresh_token']
    sys.stdout.write(refresh)
except Exception:
    raise SystemExit(1) from None
PY
# 新規のロール割当が反映されるまで最大5分だけ待つ。同じ完成イメージのpushだけを再試行。
pushed=false
for attempt in $(seq 1 30); do
    if python3 "$work/registry-login.py" | docker login "$CORE_BUILD_REGISTRY" \
        --username 00000000-0000-0000-0000-000000000000 --password-stdin >"$work/login.log" 2>&1; then
        stage=verify-local-image
        verify_image
        stage=image-push
        if docker push "$image" >"$work/push.log" 2>&1; then pushed=true; break; fi
    fi
    sleep 10
done
[ "$pushed" = true ]
stage=verify-local-image
verify_image
stage=image-digest
docker image inspect "$image" --format '{{json .RepoDigests}}' > "$work/digests.json"
python3 - "$work/digests.json" <<'PY'
import json, os, re, sys
prefix = os.environ['CORE_BUILD_REGISTRY'] + '/__IMAGE_REPOSITORY__@'
with open(sys.argv[1]) as source:
    matches = [value[len(prefix):] for value in json.load(source) if value.startswith(prefix)]
if len(matches) != 1 or not re.fullmatch(r'sha256:[0-9a-f]{64}', matches[0]):
    raise SystemExit(1)
print('__RESULT_MARKER__' + json.dumps({
    'status': 'built', 'imageDigest': matches[0], 'sourceSha256': '__SOURCE_SHA256__'}))
PY
