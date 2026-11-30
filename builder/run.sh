#!/bin/bash
# 社区插件构建的总调度：本机模拟与 GitHub Actions 跑同一个脚本。
#
#   builder/run.sh --repo OWNER/NAME --commit SHA --out DIR [--base 上一个通过版本的提交] [--source GIT地址] [--image 镜像]
#
# 这一层是可信的：取源码、核对提交、起容器、汇总结论。作者的代码只在「构建」那个容器里跑
# （非 root、根只读、限内存/进程/时长、不挂任何密钥）；前后两道检查（verify.py）另起容器、
# 不联网、源码只读。所以作者的构建脚本改不了 result.json，也碰不到 Actions 的令牌。
#
# 结果都在 --out：result.json（结论，ok=false 时 code/message 是退给作者的原因）、
# <id>-<版本>.zip（ok=true 时）、build.log（构建输出，截断到 2 MB）。
# 退出码：0 = 得出了结论（不管通过与否）；非 0 = 构建设施本身出错，结论不可信，应重试。
#
# 本机走代理：设 BUILD_PROXY=http://127.0.0.1:10808，容器改用宿主网络并带上代理。
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="" commit="" out="" source="" image="" base=""
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) repo="$2"; shift 2 ;;
    --commit) commit="$2"; shift 2 ;;
    --base) base="$2"; shift 2 ;;
    --out) out="$2"; shift 2 ;;
    --source) source="$2"; shift 2 ;;
    --image) image="$2"; shift 2 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done
[[ "$repo" =~ ^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$ ]] || { echo "--repo 应为 OWNER/NAME：$repo" >&2; exit 2; }
[[ "$commit" =~ ^[0-9a-f]{40}$ ]] || { echo "--commit 应为 40 位小写十六进制：$commit" >&2; exit 2; }
[ -n "$out" ] || { echo "缺 --out" >&2; exit 2; }
[ -z "$base" ] || [[ "$base" =~ ^[0-9a-f]{40}$ ]] || { echo "--base 应为 40 位小写十六进制：$base" >&2; exit 2; }
source="${source:-https://github.com/$repo.git}"
BUILD_TIMEOUT="${BUILD_TIMEOUT:-900}"

mkdir -p "$out"
out="$(cd "$out" && pwd)"
[ -z "$(find "$out" -mindepth 1 -maxdepth 1)" ] || { echo "--out 要是空目录：$out" >&2; exit 2; }
tmp="$(mktemp -d)"
cleanup() { docker rm -f "cb-build-$$" >/dev/null 2>&1 || true; chmod -R u+w "$tmp" 2>/dev/null || true; rm -rf "$tmp"; }
trap cleanup EXIT

net=(); proxy=()
if [ -n "${BUILD_PROXY:-}" ]; then
  net=(--network host)
  proxy=(-e "http_proxy=$BUILD_PROXY" -e "https_proxy=$BUILD_PROXY" -e "HTTP_PROXY=$BUILD_PROXY" -e "HTTPS_PROXY=$BUILD_PROXY")
fi

fail() { # code message：设施没出错、但不进入下一步的结论
  python3 - "$out/result.json" "$repo" "$commit" "$1" "$2" <<'PY'
import json, sys
from datetime import datetime, timezone
path, repo, commit, code, message = sys.argv[1:]
doc = {"schema": 1, "stage": "fetch" if code.startswith("fetch") else "build", "repo": repo, "commit": commit,
       "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
       "ok": False, "code": code, "message": message}
json.dump(doc, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
PY
  echo "结论：不通过（$1）$2"
  exit 0
}

# ---- 1. 取源码：只取这一个提交，不带凭据、不取子模块
mkdir -p "$tmp/src" "$tmp/work" "$tmp/meta" "$tmp/pkg"
git -C "$tmp/src" init -q
if ! git -C "$tmp/src" -c protocol.file.allow=always fetch -q --depth 1 --no-tags --no-recurse-submodules "$source" "$commit" 2>"$tmp/fetch.err"; then
  sed 's/^/  /' "$tmp/fetch.err" >&2
  fail fetch_failed "取不到 $repo 的提交 $commit：仓库是否公开、提交是否已推送到 GitHub"
fi
git -C "$tmp/src" -c advice.detachedHead=false checkout -q FETCH_HEAD
[ "$(git -C "$tmp/src" rev-parse HEAD)" = "$commit" ] || fail fetch_mismatch "取到的提交与要构建的 $commit 不一致"
# 上一个通过版本的提交（只审改动用）：取不到不算失败，verify 记下原因，社区改为完整审核
if [ -n "$base" ] && [ "$base" != "$commit" ]; then
  git -C "$tmp/src" -c protocol.file.allow=always fetch -q --depth 1 --no-tags --no-recurse-submodules "$source" "$base" 2>/dev/null || true
fi
chmod -R a+rX "$tmp/src"

# ---- 2. 镜像
if [ -z "$image" ]; then
  image="tessoa-community-builder:local"
  build_args=()
  [ -n "${BUILD_PROXY:-}" ] && build_args=(--network host --build-arg "http_proxy=$BUILD_PROXY" --build-arg "https_proxy=$BUILD_PROXY")
  # 输出落文件，失败时打印末尾（-q 会把出错原因一起吞掉）
  docker build --progress=plain "${build_args[@]}" -t "$image" "$here" >"$tmp/image.log" 2>&1 \
    || { echo "构建镜像失败：" >&2; tail -40 "$tmp/image.log" >&2; exit 1; }
fi

check() { # pre|post：不联网、源码只读。pre 写 $tmp/meta（含 diff.patch）；post 读 meta 与构建产物（只读），写 $out
  local mounts=(-v "$tmp/src:/src:ro") extra=()
  [ "$1" = pre ] && [ -n "$base" ] && extra=(--base "$base")
  if [ "$1" = pre ]; then mounts+=(-v "$tmp/meta:/out"); else mounts+=(-v "$tmp/meta:/meta:ro" -v "$tmp/pkg:/pkg:ro" -v "$out:/out"); fi
  docker run --rm --network none --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges \
    --user "$(id -u):$(id -g)" --memory 512m --pids-limit 64 "${mounts[@]}" "$image" \
    python3 /builder/verify.py "$1" --repo "$repo" --commit "$commit" "${extra[@]}"
}

# ---- 3. 前置检查（清单、id、许可证、不收编好的文件）
check pre >/dev/null
if [ "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["ok"])' "$tmp/meta/pre.json")" != True ]; then
  cp "$tmp/meta/pre.json" "$out/result.json"
  python3 -c 'import json,sys;d=json.load(open(sys.argv[1]));print("结论：不通过（%s）%s" % (d["code"], d["message"]))' "$out/result.json"
  exit 0
fi

# ---- 4. 构建：作者的代码只在这里跑
# 容器以当前用户身份跑，产物属主就是自己，清理不用提权。日志先完整落到临时目录再截断，
# 免得管道截断时 docker 客户端被 SIGPIPE 杀掉、容器却还在跑。
set +e
timeout --kill-after=10 "$BUILD_TIMEOUT" docker run --name "cb-build-$$" --rm "${net[@]}" "${proxy[@]}" \
  --read-only --tmpfs /tmp:exec,size=4g --cap-drop ALL --security-opt no-new-privileges \
  --user "$(id -u):$(id -g)" --memory 4g --cpus 2 --pids-limit 1024 \
  -v "$tmp/src:/src:ro" -v "$tmp/work:/work" -v "$tmp/pkg:/out" "$image" \
  bash /builder/inner.sh > "$tmp/build.log" 2>&1
status=$?
set -e
head -c 2000000 "$tmp/build.log" > "$out/build.log"
if [ "$status" != 0 ] || [ ! -f "$tmp/pkg/package.zip" ]; then
  if [ "$status" = 124 ] || [ "$status" = 137 ]; then
    fail build_timeout "构建超过 $((BUILD_TIMEOUT / 60)) 分钟，已终止"
  fi
  fail build_failed "构建失败，详见构建日志的末尾"
fi

# ---- 5. 打包后检查，写结论
check post >/dev/null
python3 - "$out/result.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
if d["ok"]:
    p = d["package"]
    print(f"结论：构建通过 {d['id']} {d['version']} → {p['file']} {p['size']} 字节 sha256 {p['sha256']}")
else:
    print(f"结论：不通过（{d['code']}）{d['message']}")
PY
