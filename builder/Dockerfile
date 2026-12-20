# 社区插件构建镜像：作者代码的打包与我们的检查都在它里面跑，本机模拟与 GitHub Actions 用同一份。
# 版本与 sha256 跟插件模板 scripts/cli.lock 一致（tessoa-plugin 0.2.4、Node 22、rustup 1.29.1）。
# 不写 `# syntax=` 指令：BuildKit 拉前端镜像不吃代理。
FROM node:22-bookworm

ARG CLI_VERSION=0.2.4
ARG CLI_SHA256=e9253ad8bb76c54309ae5dee73705d191f0ff0492ce6af4859fcf7554e67c7c6
# GitHub 托管节点访问正式下载站会收到 403。仅镜像公开发行的原始 ZIP，校验值取自正式清单。
ARG CLI_URL=https://github.com/Tessoa/community-builds/releases/download/tessoa-plugin-${CLI_VERSION}/tessoa-plugin-${CLI_VERSION}-x86_64-unknown-linux-gnu.zip
ARG RUSTUP_VERSION=1.29.1
ARG RUSTUP_SHA256=dda7234360b7f578ca8b0ddcb80145646fa61a67c1720a5abc7051b35c9fcb71

ENV RUSTUP_HOME=/usr/local/rustup \
    PATH=/usr/local/cargo/bin:/usr/local/bin:$PATH

RUN set -eu; \
    curl -fsSL -o /tmp/rustup-init "https://static.rust-lang.org/rustup/archive/${RUSTUP_VERSION}/x86_64-unknown-linux-gnu/rustup-init"; \
    echo "${RUSTUP_SHA256}  /tmp/rustup-init" | sha256sum -c -; \
    chmod +x /tmp/rustup-init; \
    CARGO_HOME=/usr/local/cargo /tmp/rustup-init -y --no-modify-path --profile minimal \
      --default-toolchain stable --target wasm32-wasip2; \
    rm /tmp/rustup-init

RUN set -eu; \
    curl -fsSL -o /tmp/cli.zip "${CLI_URL}"; \
    echo "${CLI_SHA256}  /tmp/cli.zip" | sha256sum -c -; \
    python3 -c "import zipfile; zipfile.ZipFile('/tmp/cli.zip').extract('tessoa-plugin', '/usr/local/bin')"; \
    chmod 755 /usr/local/bin/tessoa-plugin; \
    rm /tmp/cli.zip; \
    test "$(tessoa-plugin --version)" = "tessoa-plugin ${CLI_VERSION}"; \
    tessoa-plugin --version; rustc --version; node --version; python3 --version

COPY inner.sh verify.py /builder/
RUN chmod -R a+rX /builder
