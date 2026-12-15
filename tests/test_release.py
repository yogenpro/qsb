import importlib.util
import json
import os
from pathlib import Path
import re
import runpy
import tempfile
import tomllib
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]


def _load_create_release():
    spec = importlib.util.spec_from_file_location("create_release", ROOT / "scripts/create-release.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _split_workflow_jobs(text: str) -> tuple[str, dict[str, str]]:
    header, _, rest = text.partition("\njobs:\n")
    jobs: dict[str, list[str]] = {}
    current = None
    for line in rest.splitlines():
        match = re.match(r"^  ([a-z][a-z0-9_-]*):\s*$", line)
        if match:
            current = match.group(1)
            jobs[current] = []
        elif current is not None:
            jobs[current].append(line)
    return header, {name: "\n".join(lines) for name, lines in jobs.items()}

class ReleaseTests(unittest.TestCase):
    def tags(self,ref,commit='a'*40,repo='yogenpro/qsb'):
        with tempfile.TemporaryDirectory() as temp:
            output=Path(temp)/'output'
            with patch.dict(os.environ,{'GITHUB_REF':ref,'GITHUB_SHA':commit,
                    'GITHUB_REPOSITORY':repo,'GITHUB_OUTPUT':str(output)},clear=False),patch('subprocess.run') as git:
                runpy.run_path(str(ROOT/'scripts/image-tags.py'),run_name='__main__')
            return output.read_text(),git
    def test_main_is_commit_addressable(self):
        tags,git=self.tags('refs/heads/main')
        self.assertIn(':sha-'+'a'*40,tags);self.assertIn(':main',tags)
        self.assertNotIn(':latest',tags);git.assert_not_called()
    def test_release_requires_version_and_main_ancestry(self):
        version=tomllib.loads((ROOT/'pyproject.toml').read_text())['project']['version']
        tags,git=self.tags('refs/tags/v'+version)
        self.assertIn(':v'+version,tags);self.assertIn(':latest',tags)
        git.assert_called_once_with(['git','merge-base','--is-ancestor','a'*40,'origin/main'],check=True)
        with self.assertRaises(SystemExit):self.tags('refs/tags/v999.0.0')
    def test_untrusted_refs_repositories_and_commits_cannot_publish(self):
        for ref,commit,repo in [('refs/pull/1/merge','a'*40,'yogenpro/qsb'),
                ('refs/heads/topic','a'*40,'yogenpro/qsb'),('refs/heads/main','bad','yogenpro/qsb'),
                ('refs/heads/main','a'*40,'someone/fork')]:
            with self.subTest(ref=ref,repo=repo),self.assertRaises(SystemExit):self.tags(ref,commit,repo)
    def test_workflow_actions_are_pinned_and_pr_has_no_publisher(self):
        body=(ROOT/'.github/workflows/image.yml').read_text()
        actions=re.findall(r'uses: (\S+)',body)
        self.assertTrue(actions)
        self.assertTrue(all(re.fullmatch(r'[\w-]+/[\w-]+@[a-f0-9]{40}',x) for x in actions))
        self.assertIn("github.event_name != 'pull_request'",body)
        self.assertNotIn('pull_request_target',body)
        self.assertIn('persist-credentials: false',body)
    def test_release_job_is_isolated_and_tag_gated(self):
        body=(ROOT/'.github/workflows/image.yml').read_text()
        header,jobs=_split_workflow_jobs(body)
        self.assertNotIn('contents: write',header)
        self.assertEqual(set(jobs),{'test','publish','release'})
        self.assertNotIn('contents: write',jobs['test'])
        self.assertNotIn('contents: write',jobs['publish'])
        self.assertIn('digest: ${{ steps.image.outputs.digest }}',jobs['publish'])
        release_job=jobs['release']
        self.assertIn('needs: publish',release_job)
        self.assertIn("github.repository == 'yogenpro/qsb' && startsWith(github.ref, 'refs/tags/v') && github.event_name == 'push'",release_job)
        self.assertIn('contents: write',release_job)
        self.assertNotIn('packages: write',release_job)
        self.assertNotIn('id-token: write',release_job)
        self.assertIn('persist-credentials: false',release_job)
        self.assertIn('python3 scripts/create-release.py',release_job)
    def test_image_has_only_generic_configuration(self):
        config=json.loads((ROOT/'config/example.json').read_text())
        self.assertEqual(config['s3_bucket'],'your-archive-bucket')
        self.assertEqual(config['s3_prefix'],'qsb/production/')
        dockerfile=(ROOT/'Dockerfile').read_text()
        self.assertIn('config/example.json /app/config/collector.json',dockerfile)
        base=json.loads((ROOT/'deploy/image-base.json').read_text())
        self.assertIn(base['digest'],dockerfile)


class CreateReleaseTests(unittest.TestCase):
    SHA = "a" * 40
    TAG_OBJ_SHA = "b" * 40
    DIGEST = "sha256:" + "c" * 64

    def setUp(self):
        self.mod = _load_create_release()

    def _base_env(self, **overrides):
        env = {
            "GITHUB_REPOSITORY": "yogenpro/qsb",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/tags/v0.3.3",
            "GITHUB_SHA": self.SHA,
            "IMAGE_DIGEST": self.DIGEST,
            "GITHUB_RUN_ID": "123456",
            "GITHUB_TOKEN": "test-token",
        }
        env.update(overrides)
        return env

    def _transport(self, routes):
        calls = []

        def fake(method, url, headers, data=None):
            self.assertTrue(url.startswith("https://api.github.com/"))
            self.assertEqual(headers.get("Authorization"), "Bearer test-token")
            path = url.removeprefix("https://api.github.com")
            payload = json.loads(data.decode("utf-8")) if data else None
            calls.append((method, path, payload))
            key = (method, path)
            if key not in routes:
                raise AssertionError(f"unexpected request: {key}")
            status, body = routes[key]
            raw = json.dumps(body).encode("utf-8") if body is not None else b""
            return status, raw

        return fake, calls

    def test_creates_release_for_annotated_tag_and_sets_latest(self):
        transport, calls = self._transport({
            ("GET", "/repos/yogenpro/qsb/git/ref/tags/v0.3.3"): (200, {"object": {"type": "tag", "sha": self.TAG_OBJ_SHA}}),
            ("GET", f"/repos/yogenpro/qsb/git/tags/{self.TAG_OBJ_SHA}"): (200, {"object": {"type": "commit", "sha": self.SHA}}),
            ("GET", "/repos/yogenpro/qsb/releases/tags/v0.3.3"): (404, {"message": "Not Found"}),
            ("GET", "/repos/yogenpro/qsb/releases/latest"): (200, {"tag_name": "v0.3.2"}),
            ("POST", "/repos/yogenpro/qsb/releases/generate-notes"): (200, {"name": "v0.3.3", "body": "## What's Changed\n* Fix"}),
            ("POST", "/repos/yogenpro/qsb/releases"): (201, {"html_url": "https://github.com/yogenpro/qsb/releases/tag/v0.3.3"}),
        })
        result = self.mod.ensure_release(self._base_env(), transport=transport)
        self.assertEqual(result["status"], "created")
        self.assertEqual(result["make_latest"], "true")
        post_payload = calls[-1][2]
        self.assertEqual(post_payload["tag_name"], "v0.3.3")
        self.assertFalse(post_payload["draft"])
        self.assertFalse(post_payload["prerelease"])
        self.assertEqual(post_payload["make_latest"], "true")
        self.assertIn(f"ghcr.io/yogenpro/qsb:v0.3.3@{self.DIGEST}", post_payload["body"])
        self.assertIn("https://github.com/yogenpro/qsb/actions/runs/123456", post_payload["body"])
        self.assertIn("## What's Changed", post_payload["body"])

    def test_older_tag_never_demotes_newer_latest_release(self):
        transport, calls = self._transport({
            ("GET", "/repos/yogenpro/qsb/git/ref/tags/v0.3.1"): (200, {"object": {"type": "commit", "sha": self.SHA}}),
            ("GET", "/repos/yogenpro/qsb/releases/tags/v0.3.1"): (404, {"message": "Not Found"}),
            ("GET", "/repos/yogenpro/qsb/releases/latest"): (200, {"tag_name": "v0.3.2"}),
            ("POST", "/repos/yogenpro/qsb/releases/generate-notes"): (200, {"name": "v0.3.1", "body": ""}),
            ("POST", "/repos/yogenpro/qsb/releases"): (201, {"html_url": "https://github.com/yogenpro/qsb/releases/tag/v0.3.1"}),
        })
        result = self.mod.ensure_release(self._base_env(GITHUB_REF="refs/tags/v0.3.1"), transport=transport)
        self.assertEqual(result["make_latest"], "false")
        self.assertEqual(calls[-1][2]["make_latest"], "false")

    def test_first_release_marks_latest_when_none_exist(self):
        transport, calls = self._transport({
            ("GET", "/repos/yogenpro/qsb/git/ref/tags/v0.1.0"): (200, {"object": {"type": "commit", "sha": self.SHA}}),
            ("GET", "/repos/yogenpro/qsb/releases/tags/v0.1.0"): (404, {"message": "Not Found"}),
            ("GET", "/repos/yogenpro/qsb/releases/latest"): (404, {"message": "Not Found"}),
            ("POST", "/repos/yogenpro/qsb/releases/generate-notes"): (200, {"name": "v0.1.0", "body": ""}),
            ("POST", "/repos/yogenpro/qsb/releases"): (201, {"html_url": "https://github.com/yogenpro/qsb/releases/tag/v0.1.0"}),
        })
        result = self.mod.ensure_release(self._base_env(GITHUB_REF="refs/tags/v0.1.0"), transport=transport)
        self.assertEqual(result["make_latest"], "true")
        self.assertEqual(calls[-1][2]["make_latest"], "true")

    def test_existing_release_is_left_untouched(self):
        transport, calls = self._transport({
            ("GET", "/repos/yogenpro/qsb/git/ref/tags/v0.3.3"): (200, {"object": {"type": "commit", "sha": self.SHA}}),
            ("GET", "/repos/yogenpro/qsb/releases/tags/v0.3.3"): (200, {"html_url": "https://github.com/yogenpro/qsb/releases/tag/v0.3.3"}),
        })
        result = self.mod.ensure_release(self._base_env(), transport=transport)
        self.assertEqual(result["status"], "exists")
        self.assertEqual(len(calls), 2)

    def test_rejects_untrusted_context_or_mismatched_tag_sha(self):
        bad_envs = [
            self._base_env(GITHUB_REPOSITORY="someone/fork"),
            self._base_env(GITHUB_EVENT_NAME="pull_request"),
            self._base_env(GITHUB_REF="refs/heads/main"),
            self._base_env(GITHUB_REF="refs/tags/v0.3.3-rc1"),
            self._base_env(IMAGE_DIGEST="sha256:short"),
            self._base_env(GITHUB_TOKEN=""),
        ]
        for env in bad_envs:
            with self.subTest(env=env), self.assertRaises(self.mod.ReleaseError):
                self.mod.ensure_release(env, transport=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call API")))

        transport, _ = self._transport({
            ("GET", "/repos/yogenpro/qsb/git/ref/tags/v0.3.3"): (200, {"object": {"type": "commit", "sha": "d" * 40}}),
        })
        with self.assertRaises(self.mod.ReleaseError):
            self.mod.ensure_release(self._base_env(), transport=transport)

if __name__=='__main__':unittest.main()
