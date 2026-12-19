#!/usr/bin/env python3
"""社区插件构建的机器检查。在构建镜像里跑，不联网，不执行作者的任何代码。

  verify.py pre  --repo OWNER/NAME --commit SHA [--base SHA]   读 /src，写 /out/pre.json（有 --base 时另写 /out/diff.patch）
  verify.py post --repo OWNER/NAME --commit SHA   读 /src、/meta/pre.json、/pkg/package.zip，写 /out/result.json 与 /out/<id>-<版本>.zip

/pkg 是构建容器写过的目录，里面除了 package.zip 什么都不信；/meta 构建容器碰不到。

两步都只输出 JSON：ok=false 时带 code 与中文 message，是退给作者看的原因；
ok=true 的 result.json 是交回社区的构建结论（包的 sha256、大小、清单里的 id / 版本 / 权限）。
规则改动同步改 builder/README.md 的「机器检查」。
"""
import argparse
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

API_HOSTS = {
    "tessoa:plugin@0.2.0": "0.33.0",
    "tessoa:plugin@0.2.1": "0.33.1",
    "tessoa:plugin@0.2.2": "0.33.2",
    "tessoa:plugin@0.2.3": "0.34.0",
}
MIN_COMMUNITY_HOST = "0.33.0"  # 客户端从这一版起认社区清单
MAX_SOURCE_BYTES = 50 * 1024 * 1024
MAX_PACKAGE_BYTES = 10 * 1024 * 1024
MAX_ENTRY_SHOWN = 1536 * 1024  # 审核页显示的入口文件上限
MAX_PATCH_BYTES = 1536 * 1024  # 交回的源码差异上限，超了截断（社区据此改为完整审核）
LOCK_FILES = ("package-lock.json", "Cargo.lock", "yarn.lock", "pnpm-lock.yaml")  # 不计入改动比例
# 模板随仓库带的官方 SDK 套件：不算进「全部源码行数」（否则作者把自己的代码整个重写也过不了一半）；
# 但 sdk/ 里的改动照样算改动，改了或升级 SDK 会推向完整审核
VENDORED_PREFIXES = ("sdk/",)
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


def pre(repo, commit, base=None):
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
    if plugin["api"] not in API_HOSTS:
        raise Reject("api_unsupported", f"api「{plugin['api']}」不在支持范围内（{'、'.join(sorted(API_HOSTS))}）")
    declared = plugin.get("min-host")
    if declared is not None and (not isinstance(declared, str) or not VERSION_RE.match(declared)):
        raise Reject("min_host_format", f"min-host「{declared}」应为三段数字，如 0.33.0")
    # 审核结论用于社区清单。新接口不能把用户引向缺少相应宿主能力的版本。
    min_host = max(MIN_COMMUNITY_HOST, API_HOSTS[plugin["api"]], declared or MIN_COMMUNITY_HOST, key=version_key)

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
    diff = source_diff(base, m) if base and base != commit else None
    return {
        "diff": diff,
        "id": pid, "name": plugin["name"], "version": version, "api": plugin["api"],
        "kind": kind, "entry": entry_file,
        "min_host_declared": declared, "min_host": min_host,
        "permissions": {k: v for k, v in sorted(perms.items()) if k != "net"},
        "net": perms.get("net", []),
        "licenses": found, "source_bytes": total, "source_files": len(tracked),
    }


def is_lock(path):
    return path.rsplit("/", 1)[-1] in LOCK_FILES


def manifest_digest(m):
    plugin, entry, perms = m.get("plugin") or {}, m.get("entry") or {}, dict(m.get("permissions") or {})
    net = sorted(perms.pop("net", []) or [])
    return {"id": plugin.get("id"), "name": plugin.get("name"), "api": plugin.get("api"), "entry_kind": entry.get("kind"),
            "permissions": {k: sorted(v) if isinstance(v, list) else v for k, v in sorted(perms.items())}, "net": net}


def source_diff(base, current_manifest):
    """与上一个通过版本的提交比：改动统计、plugin.toml 里关键字段的变化、源码差异（写 /out/diff.patch）。"""
    info = {"base": base}
    try:
        git("cat-file", "-e", base + "^{commit}")
    except subprocess.CalledProcessError:
        return {**info, "ok": False, "error": "取不到上一个通过版本的提交（可能被改写历史后清掉了）"}
    numstat = git("diff", "--numstat", "-z", "-M", base, "HEAD").decode("utf-8", "replace")
    files, ins, dels, counted = 0, 0, 0, 0
    parts = numstat.split("\0")
    i = 0
    while i < len(parts):
        rec = parts[i]
        if not rec:
            i += 1
            continue
        a, d, path = rec.split("\t", 2)
        if path == "":  # 改名：后面跟两个路径
            path = parts[i + 2] if i + 2 < len(parts) else ""
            i += 2
        i += 1
        files += 1
        if a == "-":  # 二进制
            continue
        ins += int(a); dels += int(d)
        if not is_lock(path):
            counted += int(a) + int(d)
    total = 0
    for p in git("ls-files", "-z").decode("utf-8", "replace").split("\0"):
        full = os.path.join(SRC, p)
        if not p or is_lock(p) or p.startswith(VENDORED_PREFIXES) or not os.path.isfile(full) or os.path.islink(full) or os.path.getsize(full) > 2 * 1024 * 1024:
            continue
        with open(full, "rb") as fh:
            data = fh.read()
        if b"\0" not in data[:8000]:
            total += data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1)
    patch = git("diff", "--no-color", "--no-ext-diff", "-M", base, "HEAD")
    truncated = len(patch) > MAX_PATCH_BYTES
    with open(os.path.join(OUT, "diff.patch"), "wb") as fh:
        fh.write(patch[:MAX_PATCH_BYTES])
    changes = []
    try:
        before = manifest_digest(tomllib.loads(git("show", base + ":plugin.toml").decode("utf-8")))
        after = manifest_digest(current_manifest)
        changes = [{"field": k, "before": before[k], "after": after[k]} for k in after if before.get(k) != after[k]]
    except (subprocess.CalledProcessError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        changes = [{"field": "plugin.toml", "before": "（读不出）", "after": "（当前）"}]
    return {**info, "ok": True, "files_changed": files, "insertions": ins, "deletions": dels,
            "changed_lines": counted, "total_lines": total, "ratio": round(counted / max(total, 1), 4),
            "patch_bytes": len(patch), "patch_truncated": truncated, "manifest_changes": changes}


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
    if os.path.isfile(os.path.join(META, "diff.patch")):
        shutil.copyfile(os.path.join(META, "diff.patch"), os.path.join(OUT, "diff.patch"))
    info.pop("ok", None)
    info["entry_shown"] = entry_shown
    return {
        **info,
        "package": {"file": filename, "sha256": sha, "size": size, "files": sorted(names)},
    }


def main():
    ap = argparse.ArgumentParser(usage=__doc__)
    ap.add_argument("stage", choices=("pre", "post"))
    ap.add_argument("--repo", required=True)
    ap.add_argument("--commit", required=True)
    ap.add_argument("--base")
    a = ap.parse_args()
    stage, repo, commit = a.stage, a.repo, a.commit
    out = os.path.join(OUT, "pre.json" if stage == "pre" else "result.json")
    base = {"schema": 1, "stage": stage, "repo": repo, "commit": commit,
            "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        body = pre(repo, commit, a.base) if stage == "pre" else post(repo, commit)
        doc = {**base, "ok": True, **body}
    except Reject as r:
        doc = {**base, "ok": False, "code": r.code, "message": r.message, **r.extra}
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print(json.dumps({"ok": doc["ok"], "code": doc.get("code")}))


if __name__ == "__main__":
    main()
