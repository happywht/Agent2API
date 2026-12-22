"""Trusted orchestration. Never run candidate code in a job with write access."""
import json
import os
import re
import subprocess
import sys

REPOS = {"agent": ("aimod-cc/Agent2API", "aimodcc/agent2api"),
         "gateway": ("QuantumNous/new-api", "calciumion/new-api")}
FORK = "happywht/Agent2API"
FILE = "scripts/compose.relay.yaml"
STABLE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
RISK = re.compile(r"billing|quota|price|pricing|auth|permission|casbin|database|migration|schema|sql|channel|routing|router|retry|distribut|middleware|model/|relay/|payment|security", re.I)
PROTECTED = [".github", ".githooks", "scripts/windows-codearts-callback*",
             "scripts/relay-dashboard", "scripts/relay-update", FILE]


def cmd(*args, stdin=None):
    return subprocess.run(args, input=stdin, encoding="utf-8", stdout=subprocess.PIPE, check=True).stdout.strip()


def git(*args, **kw):
    return cmd("git", "-c", "core.hooksPath=/dev/null", *args, **kw)


def api(path, data=None, method="POST"):
    args = ["gh", "api", "repos/" + path]
    if data is not None:
        args.extend(["--method", method, "--input", "-"])
    return json.loads(cmd(*args, stdin=None if data is None else json.dumps(data)))


def note(message):
    print(message, flush=True)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            print(message, file=f)


def output(**values):
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            for k, v in values.items():
                print(f"{k}={v}", file=f)


def triple(tag):
    return tuple(map(int, STABLE.fullmatch(tag).groups()))


def choose(current, releases):
    baseline = triple(current.split("-")[0])
    choices = [x["tag_name"] for x in releases if not x["draft"] and not x["prerelease"]
               and STABLE.fullmatch(x["tag_name"])]
    if not choices:
        return None
    tag = max(choices, key=triple)
    target = triple(tag)
    if target < baseline or (target == baseline and "-" not in current):
        return None
    return tag


def policy(current, target, product, comparison=None):
    if "-" in current or triple(current)[:2] != triple(target)[:2]:
        return "manual", "跨版本线或首次转正式版"
    if product == "gateway":
        if not comparison or comparison.get("status") != "ahead" or not comparison.get("files") or len(comparison["files"]) >= 300:
            return "manual", "差异不完整或版本历史分叉"
        if any(RISK.search(f.get(key, "")) for f in comparison["files"] for key in ("filename", "previous_filename")):
            return "manual", "涉及计费、数据、权限或路由相关路径"
    return "auto", "同版本线补丁"


def digest(image, tag):
    info = cmd("docker", "buildx", "imagetools", "inspect", image + ":" + tag)
    match = re.search(r"^Digest:\s+(sha256:[a-f0-9]{64})\s*$", info, re.M)
    if not match:
        raise ValueError("Missing registry digest")
    return match[1]


def plan(product, publish):
    upstream, image = REPOS[product]
    base = git("rev-parse", "HEAD")
    output(sha=base, base=base)
    compose = git("show", base + ":" + FILE) + "\n"
    pat = re.compile(re.escape(image) + r":(v?\d+\.\d+\.\d+(?:-rc\.\d+)?)@sha256:[a-f0-9]{64}")
    current, = pat.findall(compose)
    releases = api(upstream + "/releases?per_page=100")
    latest = next((r["tag_name"] for r in releases if not r["draft"] and
                   re.fullmatch(r"v?\d+\.\d+\.\d+[.\w-]*", r["tag_name"])), "—")
    tag = choose(current, releases)
    note(f"### {product} · {current} · 上游最近发布 {latest}")
    if not tag:
        note("没有更高的正式版本。跳过预发布和降级。")
        return
    compare = None
    if product == "gateway" and "-" not in current:
        compare = api(f"{upstream}/compare/{current}...{tag}")
    mode, reason = policy(current, tag, product, compare)
    release = next((r for r in releases if r["tag_name"] == tag), {})
    body = release.get("body") or ""
    if product == "gateway" and re.search(r"计费|价格|额度|数据库|迁移|权限|鉴权|路由|渠道|billing|migration|permission|routing|quota|pricing|authentication", body, re.I):
        mode, reason = "manual", "发布说明涉及关键功能"
    image_tag = tag.removeprefix("v") if product == "agent" else tag
    pin = digest(image, image_tag)
    link = f"https://github.com/{upstream}/releases/tag/{tag}"
    details = (f"[{product} {current} → {tag}]({link}) · {mode} · {reason}\n\n"
               f"镜像 `{image}:{image_tag}@{pin}`" +
               f"\n\n[查看上游变更](https://github.com/{upstream}/compare/v{current.removeprefix('v')}...{tag})"
               "\n\n仅更新 Fork 源码与开发配置，不部署服务器。")
    lines = [re.sub(r"[^\w\s.,，。:：、（）()/-]", "", s.strip())[:150] for s in body.splitlines() if s.strip()]
    if lines:
        details += "\n\n上游说明节选\n\n" + "\n".join("> " + x for x in lines[:6])
    note(details)
    if not publish:
        return
    if api(FORK + "/commits/main")["sha"] != base:
        raise RuntimeError("Main moved; retry from the new base")
    ref = f"relay-sync/{product}-{tag}-{base[:10]}"
    tree = base
    parents = ["-p", base]
    if product == "agent":
        git("fetch", "--no-tags", "https://github.com/" + upstream + ".git", "refs/tags/" + tag)
        remote = git("rev-parse", "FETCH_HEAD^{commit}")
        if json.loads(git("show", remote + ":package.json"))["version"] != image_tag:
            raise ValueError("Tag/package mismatch")
        try:
            tree = git("merge-tree", "--write-tree", base, remote).splitlines()[0]
        except subprocess.CalledProcessError:
            note("合并冲突，保留 main，需人工处理。")
            raise
        changed = git("diff", "--name-only", base, tree, "--", *PROTECTED)
        if changed:
            note("上游改动涉及受保护文件，需要人工审查。\n\n" + "\n".join("- `" + path + "`" for path in changed.splitlines()))
            note(f"对比：https://github.com/{upstream}/compare/{current}...{tag}")
            raise RuntimeError("Protected files require manual review")
        parents += ["-p", remote]
    updated = pat.sub(image + ":" + image_tag + "@" + pin, compose)
    git("read-tree", tree)
    blob = git("hash-object", "-w", "--stdin", stdin=updated)
    git("update-index", "--add", "--cacheinfo", "100644," + blob + "," + FILE)
    tree = git("write-tree")
    title = f"Sync {product} {tag} ({mode})"
    existing = git("ls-remote", "--heads", "origin", "refs/heads/" + ref)
    if existing:
        sha = existing.split()[0]
        git("fetch", "--no-tags", "origin", "refs/heads/" + ref)
        if git("rev-parse", sha + "^{tree}") != tree or git("show", "-s", "--format=%P", sha).split() != parents[1::2]:
            raise RuntimeError("Existing candidate has been edited; manual review required")
    else:
        git("config", "user.name", "github-actions[bot]")
        git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
        sha = git("commit-tree", tree, *parents, "-m", title)
        git("push", "--no-follow-tags", "origin", sha + ":refs/heads/" + ref)
    prs = api(FORK + "/pulls?state=all&base=main&head=happywht:" + ref)
    if prs and prs[0]["state"] != "open":
        note("此版本的 PR 已关闭，尊重人工决定。")
        return
    pr = prs[0] if prs else api(FORK + "/pulls", dict(title=title, head=ref, base="main", body=details))
    if pr["head"]["sha"] != sha or pr["head"]["repo"]["full_name"] != FORK:
        raise RuntimeError("Candidate changed")
    note(pr["html_url"])
    output(sha=sha, pr=int(pr["number"]), mode=mode)


def finish():
    sha, base, number = (os.environ[k] for k in ("CANDIDATE", "BASE", "NUMBER"))
    pr = api(f"{FORK}/pulls/{int(number)}")
    if (pr["head"]["sha"] != sha or pr["base"]["sha"] != base or pr["base"]["ref"] != "main"
            or pr["state"] != "open" or pr["head"]["repo"]["full_name"] != FORK):
        raise RuntimeError("Candidate or main moved; refusing to merge")
    passed = os.environ["RESULT"] == "success"
    api(f"{FORK}/statuses/{sha}", dict(state="success" if passed else "failure",
        context="relay-guard", target_url=f"https://github.com/{FORK}/actions/runs/{os.environ['GITHUB_RUN_ID']}"))
    if passed and os.environ["MODE"] == "auto" and not pr["draft"] and not pr["labels"]:
        result = api(f"{FORK}/pulls/{number}/merge", dict(sha=sha, merge_method="merge"), "PUT")
        if not result.get("merged"):
            raise RuntimeError("Merge refused")
        note("已合并补丁 " + result["sha"])
    else:
        note("保留 PR，等待人工处理。")


if __name__ == "__main__":
    if sys.argv[1] == "finish":
        finish()
    else:
        plan(sys.argv[1], "--publish" in sys.argv and os.environ.get("GITHUB_REPOSITORY") == FORK
             and os.environ.get("GITHUB_REF") == "refs/heads/main")
