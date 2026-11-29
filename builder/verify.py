#!/usr/bin/env python3
"""社区插件构建的机器检查。在构建镜像里跑，不联网，不执行作者的任何代码。

  verify.py pre  --repo OWNER/NAME --commit SHA   读 /src，写 /out/pre.json
  verify.py post --repo OWNER/NAME --commit SHA   读 /src、/meta/pre.json、/pkg/package.zip，写 /out/result.json 与 /out/<id>-<版本>.zip

/pkg 是构建容器写过的目录，里面除了 package.zip 什么都不信；/meta 构建容器碰不到。

两步都只输出 JSON：ok=false 时带 code 与中文 message，是退给作者看的原因；
ok=true 的 result.json 是交回社区的构建结论（包的 sha256、大小、清单里的 id / 版本 / 权限）。
规则改动同步改 builder/README.md 的「机器检查」。
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from datetime import datetime, timezone

SRC = "/src"
OUT = "/out"
META = "/meta"
PKG = "/pkg"

SUPPORTED_APIS = {"tessoa:plugin@0.2.0"}
MIN_COMMUNITY_HOST = "0.33.0"  # 客户端从这一版起认社区清单
MAX_SOURCE_BYTES = 50 * 1024 * 1024
MAX_PACKAGE_BYTES = 10 * 1024 * 1024
MAX_ENTRY_SHOWN = 1536 * 1024  # 审核页显示的入口文件上限
ID_RE = re.compile(r"^io\.github\.(?P<owner>[a-z0-9-]{1,39})\.(?P<name>[a-z0-9][a-z0-9_-]{0,63})$")
VERSION_RE = re.compile(r"^\d{1,9}\.\d{1,9}\.\d{1,9}(-[A-Za-z0-9.]+)?$")
LICENSE_FILES = ("LICENSE", "LICENSE.md", "LICENSE.txt", "LICENCE", "LICENCE.md", "COPYING", "COPYING.md")
LICENSE_DIRS = ("LICENSES",)  # REUSE 规范：LICENSES/MIT.txt 这类


class Reject(Exception):
    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


def git(*args):
    return subprocess.run(["git", "-c", "safe.directory=*", "-C", SRC, *args],
                          check=True, capture_output=True).stdout


def version_key(v):
    core = v.split("-", 1)[0]
    return tuple(int(x) for x in core.split("."))


def detect_license(text):
    t = " ".join(text.split())
    u = t.upper()
    if "GNU AFFERO GENERAL PUBLIC LICENSE" in u and "VERSION 3" in u:
        return "AGPL-3.0"
    if "GNU LESSER GENERAL PUBLIC LICENSE" in u and "VERSION 3" in u:
        return "LGPL-3.0"
    if "GNU GENERAL PUBLIC LICENSE" in u and "VERSION 3" in u:
        return "GPL-3.0"
    if "MOZILLA PUBLIC LICENSE" in u and ("VERSION 2.0" in u or "V. 2.0" in u):
        return "MPL-2.0"
    if "APACHE LICENSE" in u and "VERSION 2.0" in u:
        return "Apache-2.0"
    if "PERMISSION IS HEREBY GRANTED, FREE OF CHARGE, TO ANY PERSON OBTAINING A COPY" in u:
        return "MIT"
    if "REDISTRIBUTION AND USE IN SOURCE AND BINARY FORMS" in u:
        if "NEITHER THE NAME" in u or "MAY BE USED TO ENDORSE OR PROMOTE" in u:
            return "BSD-3-Clause"
        return "BSD-2-Clause"
    return None


def licenses():
    found, seen = [], []
    paths = [p for p in LICENSE_FILES if os.path.isfile(os.path.join(SRC, p))]
    for d in LICENSE_DIRS:
        full = os.path.join(SRC, d)
        if os.path.isdir(full):
            paths += [os.path.join(d, f) for f in sorted(os.listdir(full))
                      if os.path.isfile(os.path.join(full, f))]
    for p in paths:
        full = os.path.join(SRC, p)
        if os.path.islink(full) or os.path.getsize(full) > 256 * 1024:
            continue
        seen.append(p)
        with open(full, encoding="utf-8", errors="replace") as fh:
            spdx = detect_license(fh.read())
        if spdx and spdx not in found:
            found.append(spdx)
    return found, seen


def read_manifest(raw, where):
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise Reject("manifest_invalid", f"{where} 不是合法的 TOML：{e}")


def pre(repo, commit):
    head = git("rev-parse", "HEAD").decode().strip()
    if head != commit:
        raise Reject("commit_mismatch", f"检出的提交 {head} 不是要构建的 {commit}")
    if os.path.exists(os.path.join(SRC, ".gitmodules")):
        raise Reject("submodules", "仓库带 git 子模块：子模块里的代码不在本仓库，审核看不到，请把需要的代码直接放进仓库")

    tracked = [p for p in git("ls-files", "-z").decode("utf-8", "replace").split("\0") if p]
    total = 0
    for p in tracked:
        full = os.path.join(SRC, p)
        if os.path.isfile(full) and not os.path.islink(full):
            total += os.path.getsize(full)
    if total > MAX_SOURCE_BYTES:
        raise Reject("source_too_large", f"仓库文件共 {total // 1048576} MiB，超过 {MAX_SOURCE_BYTES // 1048576} MiB 上限")
    wasm = [p for p in tracked if p.lower().endswith(".wasm")]
    if wasm:
        raise Reject("prebuilt_wasm", "仓库里有编好的 .wasm 文件，社区一律从源码构建，请删掉后再提交：" + "、".join(wasm[:5]))

    path = os.path.join(SRC, "plugin.toml")
    if "plugin.toml" not in tracked or not os.path.lexists(path):
        raise Reject("manifest_missing", "仓库根目录没有 plugin.toml")
    if os.path.islink(path) or not os.path.isfile(path):
        raise Reject("manifest_invalid", "plugin.toml 要是普通文件，不能是符号链接")
    with open(path, "rb") as fh:
        m = read_manifest(fh.read(), "plugin.toml")
    plugin, entry = m.get("plugin") or {}, m.get("entry") or {}

    pid = plugin.get("id")
    owner, name = repo.split("/", 1)
    match = ID_RE.match(pid) if isinstance(pid, str) else None
    want = f"io.github.{owner.lower()}.<插件名>"
    if not match:
        raise Reject("id_format", f"插件 id「{pid}」不符合社区规则，应为 {want}（插件名用小写字母、数字、- 或 _）")
    if match.group("owner") != owner.lower():
        raise Reject("id_owner", f"插件 id「{pid}」里的 GitHub 用户名与仓库所有者 {owner} 不一致，应为 {want}")

    for key in ("name", "version", "api"):
        if not isinstance(plugin.get(key), str) or not plugin[key].strip():
            raise Reject("manifest_field", f"plugin.toml 的 [plugin] 缺少 {key}")
    version = plugin["version"]
    if not VERSION_RE.match(version):
        raise Reject("version_format", f"版本号「{version}」应为三段数字，如 1.0.0")
    if plugin["api"] not in SUPPORTED_APIS:
        raise Reject("api_unsupported", f"api「{plugin['api']}」不在支持范围内（{'、'.join(sorted(SUPPORTED_APIS))}）")
    declared = plugin.get("min-host")
    if declared is not None and (not isinstance(declared, str) or not VERSION_RE.match(declared)):
        raise Reject("min_host_format", f"min-host「{declared}」应为三段数字，如 0.33.0")
    min_host = MIN_COMMUNITY_HOST
    if declared and version_key(declared) > version_key(MIN_COMMUNITY_HOST):
        min_host = declared

    kind, entry_file = entry.get("kind"), entry.get("file")
    if kind not in ("js", "wasm") or not isinstance(entry_file, str) or not entry_file:
        raise Reject("entry_invalid", "plugin.toml 的 [entry] 要写 kind（js 或 wasm）与 file")
    if entry_file in tracked:
        raise Reject("prebuilt_entry", f"入口文件 {entry_file} 已提交进仓库，社区一律从源码构建，请删掉并加进 .gitignore")
    if kind == "js" and "package.json" not in tracked:
        raise Reject("project_missing", "js 插件的仓库根目录要有 package.json")
    if kind == "wasm" and "Cargo.toml" not in tracked:
        raise Reject("project_missing", "wasm 插件的仓库根目录要有 Cargo.toml")

    found, seen = licenses()
    if not found:
        detail = f"（看到 {'、'.join(seen)}，但认不出是哪种）" if seen else "（根目录没有 LICENSE 文件）"
        raise Reject("license", "仓库要带社区认可的开源许可证：MIT、Apache-2.0、BSD-2-Clause、BSD-3-Clause、"
                                "MPL-2.0、GPL-3.0、LGPL-3.0、AGPL-3.0" + detail)

    perms = m.get("permissions") or {}
    return {
        "id": pid, "name": plugin["name"], "version": version, "api": plugin["api"],
        "kind": kind, "entry": entry_file,
        "min_host_declared": declared, "min_host": min_host,
        "permissions": {k: v for k, v in sorted(perms.items()) if k != "net"},
        "net": perms.get("net", []),
        "licenses": found, "source_bytes": total, "source_files": len(tracked),
    }


def safe_member(n):
    return n and not n.startswith("/") and "\\" not in n and ":" not in n and ".." not in n.split("/")


def post(repo, commit):
    with open(os.path.join(META, "pre.json")) as fh:
        info = json.load(fh)
    if not info.get("ok"):
        raise Reject("internal", "前置检查没有通过却进了打包后检查")
    pkg = os.path.join(PKG, "package.zip")
    if os.path.islink(pkg) or not os.path.isfile(pkg):
        raise Reject("package_missing", "构建没有产出插件包")
    size = os.path.getsize(pkg)
    if size > MAX_PACKAGE_BYTES:
        raise Reject("package_too_large", f"插件包 {size // 1024} KiB，超过 {MAX_PACKAGE_BYTES // 1048576} MiB 上限")
    try:
        z = zipfile.ZipFile(pkg)
        names = z.namelist()
    except zipfile.BadZipFile:
        raise Reject("package_invalid", "产出的插件包不是合法的 zip")
    bad = [n for n in names if not safe_member(n)]
    if bad or len(names) != len(set(names)):
        raise Reject("package_invalid", "插件包里有不安全或重复的路径：" + "、".join(bad[:5]))
    if sum(i.file_size for i in z.infolist()) > 4 * MAX_PACKAGE_BYTES:
        raise Reject("package_too_large", "插件包解压后过大")
    with open(os.path.join(SRC, "plugin.toml"), "rb") as fh:
        source_manifest = fh.read()
    if "plugin.toml" not in names or z.read("plugin.toml") != source_manifest:
        raise Reject("package_manifest", "插件包里的 plugin.toml 与仓库里的不一致（构建过程改了清单）")
    if info["entry"] not in names:
        raise Reject("package_entry", f"插件包里没有入口文件 {info['entry']}")
    if info["kind"] == "js" and any(n.lower().endswith(".wasm") for n in names):
        raise Reject("package_unexpected", "js 插件的包里不应有 .wasm 文件")

    filename = f"{info['id']}-{info['version']}.zip"
    dest = os.path.join(OUT, filename)
    shutil.copyfile(pkg, dest)
    with open(dest, "rb") as fh:  # 哈希按交出去的那份算
        data = fh.read()
    sha = hashlib.sha256(data).hexdigest()
    if len(data) != size:
        raise Reject("internal", "插件包在核对过程中变了")
    # JS 插件把包里的入口文件另交一份（result 那个 artifact 里），审核页直接显示，看构建有没有塞进源码里没有的东西
    entry_shown = False
    if info["kind"] == "js":
        data_entry = z.read(info["entry"])
        if len(data_entry) <= MAX_ENTRY_SHOWN:
            with open(os.path.join(OUT, "entry.js"), "wb") as fh:
                fh.write(data_entry)
            entry_shown = True
    info.pop("ok", None)
    info["entry_shown"] = entry_shown
    return {
        **info,
        "package": {"file": filename, "sha256": sha, "size": size, "files": sorted(names)},
    }


def main():
    args = sys.argv[1:]
    if len(args) != 5 or args[0] not in ("pre", "post") or args[1] != "--repo" or args[3] != "--commit":
        sys.exit(__doc__)
    stage, repo, commit = args[0], args[2], args[4]
    out = os.path.join(OUT, "pre.json" if stage == "pre" else "result.json")
    base = {"schema": 1, "stage": stage, "repo": repo, "commit": commit,
            "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        body = pre(repo, commit) if stage == "pre" else post(repo, commit)
        doc = {**base, "ok": True, **body}
    except Reject as r:
        doc = {**base, "ok": False, "code": r.code, "message": r.message, **r.extra}
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print(json.dumps({"ok": doc["ok"], "code": doc.get("code")}))


if __name__ == "__main__":
    main()
