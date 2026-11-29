#!/bin/bash
# 作者代码只在这里跑：容器里、非 root、根文件系统只读、没有任何密钥。
# /src 是检出的源码（只读），/work 是可写副本，/out 只放打出来的包与 CLI 的报告。
# 结论不由这里写：包的哈希、清单核对、result.json 都由外面的 verify.py 另起容器算。
set -euo pipefail
export HOME=/tmp/home npm_config_cache=/tmp/npm-cache npm_config_update_notifier=false \
       CARGO_HOME=/tmp/cargo CARGO_TERM_COLOR=never
mkdir -p "$HOME"
# 不带 .git：构建不需要提交历史。
tar -C /src --exclude=.git -cf - . | tar -C /work -xf -
cd /work
echo "tessoa-plugin $(tessoa-plugin --version | awk '{print $2}') · $(rustc --version) · node $(node --version)" >&2
tessoa-plugin package --json --out /out/package.zip > /out/package-report.json
