#!/usr/bin/env bash
# New Ubuntu 24.04 CVM only. Installs tools; never reads keys or invokes a model.
set -euo pipefail
umask 077
CODE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE=/data/PatchLoop
HARNESS_REV=726c5461e2ef52d83cf1ea2107870a8bb3328d57
PACKAGE_INDEX=https://mirrors.cloud.tencent.com/pypi/simple
[[ "$(uname -m)" == x86_64 ]] || { echo 'x86_64 required'; exit 2; }
[[ -r /etc/os-release ]] || exit 2
source /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]] || { echo 'Ubuntu 24.04 required'; exit 2; }
sudo apt-get update
sudo apt-get install -y ca-certificates curl git python3-venv docker.io tmux
sudo systemctl enable --now docker
[[ -z "$(sudo docker ps -q)" ]] || { echo 'Containers are running; stop bootstrap'; exit 2; }
sudo python3 - <<'PY'
import json
from pathlib import Path
path = Path('/etc/docker/daemon.json')
data = json.loads(path.read_text()) if path.exists() else {}
if path.exists() and not path.with_suffix('.json.patchloop-backup').exists():
    path.with_suffix('.json.patchloop-backup').write_bytes(path.read_bytes())
mirrors = data.setdefault('registry-mirrors', [])
mirror = 'https://mirror.ccs.tencentyun.com'
if mirror not in mirrors:
    mirrors.append(mirror)
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(json.dumps(data, indent=2) + '\n')
PY
sudo systemctl restart docker
sudo mkdir -p "$BASE"
sudo chown "$(id -u):$(id -g)" "$BASE"
sudo usermod -aG docker "$(id -un)"
python3 -m venv "$BASE/bootstrap-venv"
"$BASE/bootstrap-venv/bin/pip" install --index-url "$PACKAGE_INDEX" 'uv==0.12.5'
UV="$BASE/bootstrap-venv/bin/uv"
cd "$CODE_ROOT"
if [[ ! -x .venv/bin/python ]]; then
    "$UV" venv --python python3 .venv
fi
# Preserve versions and hashes from uv.lock while resolving wheel URLs via Tencent's mirror.
"$UV" export --frozen --extra dev --no-emit-project --no-header \
    --output-file "$BASE/patchloop-requirements.txt" > /dev/null
"$UV" pip sync --python "$CODE_ROOT/.venv/bin/python" --default-index "$PACKAGE_INDEX" \
    "$BASE/patchloop-requirements.txt"
"$UV" pip install --python "$CODE_ROOT/.venv/bin/python" --default-index "$PACKAGE_INDEX" \
    --no-deps -e "$CODE_ROOT"
if [[ ! -d "$BASE/SWE-bench/.git" ]]; then
    git clone --depth 1 --branch v4.1.0 https://github.com/SWE-bench/SWE-bench.git "$BASE/SWE-bench"
fi
[[ -z "$(git -C "$BASE/SWE-bench" status --porcelain)" ]] || {
    echo 'Harness checkout has local modifications; stop without overwriting'; exit 2;
}
git -C "$BASE/SWE-bench" checkout --detach "$HARNESS_REV"
"$UV" venv --python python3 "$BASE/harness-venv"
"$UV" pip sync --python "$BASE/harness-venv/bin/python" --default-index "$PACKAGE_INDEX" \
    "$CODE_ROOT/benchmarks/swebench/harness-requirements.lock"
"$UV" pip install --python "$BASE/harness-venv/bin/python" --default-index "$PACKAGE_INDEX" \
    --no-deps -e "$BASE/SWE-bench"
"$UV" pip install --python "$CODE_ROOT/.venv/bin/python" --default-index "$PACKAGE_INDEX" \
    --no-deps 'pyarrow==19.0.1'
"$UV" pip freeze --python "$BASE/harness-venv/bin/python" > "$BASE/harness-installed.txt"
mkdir -p "$BASE/agent-test-tools/wheels"
"$BASE/bootstrap-venv/bin/pip" download --index-url "$PACKAGE_INDEX" \
    --require-hashes --only-binary=:all: --python-version 39 \
    --dest "$BASE/agent-test-tools/wheels" \
    --requirement "$CODE_ROOT/benchmarks/swebench/agent-test-requirements.lock"
echo 'Bootstrap done. Reconnect SSH to activate the docker group, then run preflight.'
echo 'Do not start paid runs until environment-check passes and model/budget are confirmed.'
