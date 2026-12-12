"""Offline policy tests, with real git merges and a local bare remote."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import sync

def release(tag):
    return dict(tag_name=tag, prerelease=False, draft=False)


class Policy(unittest.TestCase):
    def test_versions(self):
        self.assertIsNone(sync.choose("v1.0.0-rc.52", [release("v1.0.0-rc.53"), release("v0.9.9")]))
        self.assertEqual(sync.choose("3.6.8", [release("v3.6.9"), release("v3.6.10"),
                         release("v3.6.11-beta.1"), dict(release("v3.6.12"), prerelease=True)]), "v3.6.10")
        self.assertEqual(sync.policy("3.6.8", "v3.7.0", "agent")[0], "manual")
        self.assertEqual(sync.policy("v1.0.0-rc.52", "v1.0.0", "gateway")[0], "manual")
        for filename, expected in [("docs/use.md", "auto"), ("service/billing.go", "manual"),
                                   ("model/users.go", "manual"), ("middleware/check.go", "manual")]:
            diff = dict(status="ahead", files=[dict(filename=filename)])
            self.assertEqual(sync.policy("v1.0.0", "v1.0.1", "gateway", diff)[0], expected)

    def test_decision(self):
        pr = dict(head=dict(sha="candidate", repo=dict(full_name=sync.FORK)), base=dict(sha="base", ref="main"),
                  state="open", draft=False, labels=[])
        for result, mode, merge in [("success","manual",False), ("failure","auto",False), ("success","auto",True)]:
            with patch.dict(os.environ, CANDIDATE="candidate", BASE="base", NUMBER="12", GITHUB_RUN_ID="1",
                            MODE=mode, RESULT=result), patch.object(sync, "api", side_effect=[pr, {}, {"merged":True,"sha":"ok"}]) as api:
                sync.finish()
                self.assertEqual(api.call_count, 3 if merge else 2)
        with patch.dict(os.environ, CANDIDATE="changed", BASE="base", NUMBER="12"), patch.object(sync,"api",return_value=pr) as api:
            with self.assertRaises(RuntimeError):
                sync.finish()
            self.assertEqual(api.call_count,1)

    def test_merge(self):
        original = Path.cwd()
        git = sync.git
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, GITHUB_OUTPUT="", GITHUB_STEP_SUMMARY="", GIT_CONFIG_COUNT="0",
                GIT_AUTHOR_NAME="Test", GIT_COMMITTER_NAME="Test", GIT_AUTHOR_EMAIL="test@example.org",
                GIT_COMMITTER_EMAIL="test@example.org"):
            try:
                os.chdir(folder)
                git("init", "-q", "--bare", "origin.git")
                git("init", "-q", "-b", "main", "repo")
                os.chdir("repo")
                git("remote","add","origin","../origin.git")
                git("config","core.autocrlf","false")
                p = Path("package.json")
                p.write_text('{"version":"3.6.8"}')
                git("add",".")
                git("commit","-qm","baseline")
                git("switch","-qc","upstream")
                p.write_text('{"version":"3.6.9"}')
                git("commit","-qam","upstream")
                git("tag","v3.6.9")
                git("switch","-q","main")
                Path("scripts").mkdir()
                Path(sync.FILE).write_text("image: aimodcc/agent2api:3.6.8@sha256:" + "a"*64 + "\n")
                custom = Path("scripts/windows-codearts-callback.mjs")
                custom.write_text("preserved")
                git("add",".")
                git("commit","-qm","fork")
                base = git("rev-parse","HEAD")
                def local(*args, **kw):
                    return git(*[str(Path.cwd()) if a.startswith("https://github.com/") else a for a in args], **kw)
                def fake(path, data=None):
                    if "releases?" in path: return [release("v3.6.9")]
                    if "commits/main" in path: return {"sha":base}
                    if "pulls?" in path: return []
                    if path.endswith("/pulls"):
                        sha = git("--git-dir=../origin.git","rev-parse",data["head"])
                        return dict(number=1,html_url="local",head=dict(sha=sha,repo=dict(full_name=sync.FORK)))
                    raise AssertionError(path)
                with patch.object(sync,"git",local), patch.object(sync,"api",fake), patch.object(sync,"digest",return_value="sha256:"+"b"*64):
                    sync.plan("agent",True)
                    head = git("rev-parse","origin/relay-sync/agent-v3.6.9-"+base[:10])
                    self.assertEqual(git("show",head+":"+str(custom.as_posix())),"preserved")
                    self.assertIn("3.6.9@",git("show",head+":"+sync.FILE))
                    git("merge-base","--is-ancestor","v3.6.9",head)
                    git("read-tree",base)
                    git("switch","-q","upstream")
                    Path("scripts").mkdir(exist_ok=True)
                    custom.write_text("conflicting")
                    p.write_text('{"version":"3.6.10"}')
                    git("add",".")
                    git("commit","-qm","conflict")
                    git("tag","v3.6.10")
                    git("switch","-q","main")
                    with patch.object(sync,"choose",return_value="v3.6.10"):
                        with self.assertRaises(sync.subprocess.CalledProcessError):
                            sync.plan("agent",True)
                    self.assertEqual(git("rev-parse","HEAD"),base)
            finally:
                os.chdir(original)

if __name__ == "__main__":
    unittest.main()
