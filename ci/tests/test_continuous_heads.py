"""Tests ci/continuous-heads against local upstream repositories and a local apt repository.

Needs git, gpg, python3-yaml and dpkg-dev. Run from the repository root:
  python3 -m unittest discover -s ci/tests
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def run(*args, **kwargs):
    return subprocess.run([str(a) for a in args], check=True, capture_output=True, text=True, **kwargs)


class ContinuousHeadsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # A scratch openocean-build: its git history gives the packaging revision
        self.root = self.tmp / "build"
        (self.root / "ci").mkdir(parents=True)
        for script in ("continuous-heads", "project-config", "verify-signature"):
            shutil.copy2(ROOT / "ci" / script, self.root / "ci" / script)
        shutil.copy2(ROOT / "defaults.yaml", self.root / "defaults.yaml")
        self.apt = self.tmp / "apt"

        gnupghome = self.tmp / "signer-gnupg"
        gnupghome.mkdir(mode=0o700)
        self.env = dict(os.environ, GNUPGHOME=str(gnupghome), GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.org",
                        GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@example.org")
        self.env.pop("GITHUB_STEP_SUMMARY", None)
        run("gpg", "--batch", "--passphrase", "", "--quick-gen-key", "maint@example.org", "ed25519", "sign", "never",
            env=self.env)
        out = run("gpg", "--batch", "--with-colons", "--list-secret-keys", env=self.env).stdout
        self.maint = re.search(r"^fpr:+([0-9A-F]+):", out, re.M).group(1)
        self.maint_key = run("gpg", "--batch", "--armor", "--export", self.maint, env=self.env).stdout

    def upstream(self, name, signed):
        repo = self.tmp / f"upstream-{name}"
        run("git", "init", "-q", "-b", "main", repo, env=self.env)
        (repo / "README").write_text(name)
        run("git", "-C", repo, "add", "README", env=self.env)
        run("git", "-C", repo, "commit", "-q", *(["-S" + self.maint] if signed else []), "-m", "one", env=self.env)
        return repo

    def project(self, name, upstream, enabled=True, push_dispatch=False, branch=None, version_base=None,
                build_depends=()):
        d = self.root / "projects" / name
        (d / "debian").mkdir(parents=True)
        (d / "keys").mkdir()
        (d / "project.yaml").write_text(textwrap.dedent(f"""\
            apt_url: file://{self.apt}
            upstream:
              git: file://{upstream}
            source: git
            continuous:
              enabled: {str(enabled).lower()}
              push_dispatch: {str(push_dispatch).lower()}
              branch: {branch or 'null'}
              version_base: {version_base or 'null'}
            build_depends:
              projects: [{", ".join(build_depends)}]
            """))
        (d / "maintainers.yaml").write_text(f"maintainers:\n  - name: Maint\n    gpg: [{self.maint}]\n")
        (d / "keys" / "maint.asc").write_text(self.maint_key)
        (d / "debian" / "changelog").write_text(
            f"{name} (1.0-1) trixie; urgency=medium\n\n  * Test.\n\n -- T <t@example.org>  Wed, 28 Oct 2026 00:00:00 +0000\n")

    def commit_build(self):
        run("git", "init", "-q", self.root, env=self.env)
        run("git", "-C", self.root, "add", ".", env=self.env)
        run("git", "-C", self.root, "commit", "-q", "-m", "projects", env=self.env)

    def publish(self, project, *versions):
        index = self.apt / "continuous/ubuntu-resolute/dists/resolute/main/binary-amd64/Packages"
        index.parent.mkdir(parents=True, exist_ok=True)
        with index.open("a") as f:
            for version in versions:
                # As dpkg writes it: a rebuild's Source names the version without +b<N>
                source = re.sub(r"\+b[0-9]+$", "", version)
                source = project if source == version else f"{project} ({source})"
                f.write(f"Package: lib{project}1\nSource: {source}\nVersion: {version}\n\n")

    def version(self, repo):
        sha = run("git", "-C", repo, "rev-parse", "--short=7", "HEAD", env=self.env).stdout.strip()
        return f"0+git1.g{sha}-0oos1"

    def heads(self, *args):
        result = subprocess.run([str(self.root / "ci" / "continuous-heads"), *args],
                                capture_output=True, text=True, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout), result.stderr

    def test_signed_head_is_built(self):
        repo = self.upstream("hello", signed=True)
        self.project("hello", repo)
        self.commit_build()
        sha = run("git", "-C", repo, "rev-parse", "HEAD", env=self.env).stdout.strip()
        builds, log = self.heads()
        self.assertEqual(builds, [{"project": "hello", "sha": sha, "version": f"0+git1.g{sha[:7]}-0oos1", "after": [], "changelog": ""}])
        self.assertIn("signed by Maint", log)

    def test_unsigned_head_is_skipped(self):
        self.project("hello", self.upstream("hello", signed=False))
        self.commit_build()
        builds, log = self.heads()
        self.assertEqual(builds, [])
        self.assertIn("hello: skipping main at", log)

    def test_published_head_is_skipped(self):
        repo = self.upstream("hello", signed=True)
        self.project("hello", repo)
        self.commit_build()
        sha = run("git", "-C", repo, "rev-parse", "--short=7", "HEAD", env=self.env).stdout.strip()
        index = self.apt / "continuous/ubuntu-resolute/dists/resolute/main/binary-amd64/Packages"
        index.parent.mkdir(parents=True)
        index.write_text(f"Package: libhello1\nSource: hello\nVersion: 0+git1.g{sha}-0oos1\n\n")
        builds, log = self.heads()
        self.assertEqual(builds, [])
        self.assertIn("already published", log)

    def test_named_branch_is_built_instead_of_the_default(self):
        repo = self.upstream("hello", signed=True)
        run("git", "-C", repo, "checkout", "-q", "-b", "feature", env=self.env)
        (repo / "README").write_text("feature")
        run("git", "-C", repo, "commit", "-q", "-a", "-S" + self.maint, "-m", "two", env=self.env)
        run("git", "-C", repo, "checkout", "-q", "main", env=self.env)
        self.project("hello", repo, branch="feature")
        self.commit_build()
        sha = run("git", "-C", repo, "rev-parse", "feature", env=self.env).stdout.strip()
        builds, log = self.heads()
        self.assertEqual(builds, [{"project": "hello", "sha": sha, "version": f"0+git2.g{sha[:7]}-0oos1", "after": [], "changelog": ""}])
        self.assertIn("hello: building feature at", log)

    def test_version_base_stands_in_for_a_missing_tag(self):
        repo = self.upstream("hello", signed=True)
        self.project("hello", repo, version_base="24.8.1")
        self.commit_build()
        sha = run("git", "-C", repo, "rev-parse", "HEAD", env=self.env).stdout.strip()
        self.assertEqual(self.heads()[0][0]["version"], f"24.8.1+git1.g{sha[:7]}-0oos1")

    def test_unverified_keeps_unsigned_and_published_heads(self):
        repo = self.upstream("hello", signed=False)
        self.project("hello", repo)
        self.commit_build()
        sha = run("git", "-C", repo, "rev-parse", "HEAD", env=self.env).stdout.strip()
        index = self.apt / "continuous/ubuntu-resolute/dists/resolute/main/binary-amd64/Packages"
        index.parent.mkdir(parents=True)
        index.write_text(f"Package: libhello1\nSource: hello\nVersion: 0+git1.g{sha[:7]}-0oos1\n\n"
                         f"Package: libhello1\nSource: hello (0+git1.g{sha[:7]}-0oos1)\nVersion: 0+git1.g{sha[:7]}-0oos1+b1\n\n")
        self.assertEqual(self.heads()[0], [])
        builds, log = self.heads("--unverified")
        # Above the published rebuild, so the install test upgrades from it rather than failing as older
        self.assertEqual(builds, [{"project": "hello", "sha": sha, "version": f"0+git1.g{sha[:7]}-0oos1+b2", "after": [], "changelog": ""}])
        self.assertIn("(unverified)", log)

    def test_only_enabled_projects_and_polled_ones_when_polling(self):
        self.project("off", self.upstream("off", signed=True), enabled=False)
        self.project("pushed", self.upstream("pushed", signed=True), push_dispatch=True)
        self.project("polled", self.upstream("polled", signed=True))
        self.commit_build()
        self.assertEqual([b["project"] for b in self.heads()[0]], ["polled", "pushed"])
        self.assertEqual([b["project"] for b in self.heads("--polled-only")[0]], ["polled"])
        self.assertEqual([b["project"] for b in self.heads("--project", "pushed")[0]], ["pushed"])

    def test_dependencies_are_built_first(self):
        # Alphabetically "app" would come first; it build-depends on "lib"
        self.project("app", self.upstream("app", signed=True), build_depends=["lib"])
        self.project("lib", self.upstream("lib", signed=True))
        self.commit_build()
        self.assertEqual([b["project"] for b in self.heads()[0]], ["lib", "app"])

    def test_published_dependents_are_rebuilt_after_a_new_dependency(self):
        # lib's head is new; app's and tool's are published, but were built against the old lib.
        # tool build-depends on lib only through app, so it is rebuilt too, after app.
        lib = self.upstream("lib", signed=True)
        app = self.upstream("app", signed=True)
        tool = self.upstream("tool", signed=True)
        self.project("lib", lib, push_dispatch=True)
        self.project("app", app, push_dispatch=True, build_depends=["lib"])
        self.project("tool", tool, build_depends=["app"])
        self.commit_build()
        self.publish("app", self.version(app))
        self.publish("tool", self.version(tool), self.version(tool) + "+b1")
        builds, log = self.heads("--project", "lib")
        lib_build = {"project": "lib", "version": self.version(lib)}
        app_build = {"project": "app", "version": self.version(app) + "+b1"}
        self.assertEqual([{k: b[k] for k in ("project", "version", "after")} for b in builds], [
            dict(lib_build, after=[]),
            dict(app_build, after=[lib_build]),
            # The next rebuild number after the published +b1
            {"project": "tool", "version": self.version(tool) + "+b2", "after": [lib_build, app_build]},
        ])
        self.assertEqual(builds[1]["changelog"], f"Rebuild against lib {self.version(lib)}.")
        self.assertIn("app: rebuilding main at", log)

    def test_an_unpublished_dependent_head_is_built_as_usual(self):
        lib = self.upstream("lib", signed=True)
        app = self.upstream("app", signed=True)
        self.project("lib", lib, push_dispatch=True)
        self.project("app", app, build_depends=["lib"])
        self.commit_build()
        builds = self.heads("--project", "lib")[0]
        self.assertEqual(builds[1], {"project": "app", "sha": builds[1]["sha"], "version": self.version(app),
                                     "after": [], "changelog": ""})

    def test_dependents_are_not_rebuilt_without_a_new_dependency(self):
        lib = self.upstream("lib", signed=True)
        app = self.upstream("app", signed=True)
        self.project("lib", lib)
        self.project("app", app, build_depends=["lib"])
        self.project("off", self.upstream("off", signed=True), enabled=False, build_depends=["lib"])
        self.commit_build()
        self.publish("lib", self.version(lib))
        self.publish("app", self.version(app))
        self.assertEqual(self.heads()[0], [])
        # A new lib rebuilds app, but not "off", which has no continuous builds
        (self.apt / "continuous/ubuntu-resolute/dists/resolute/main/binary-amd64/Packages").unlink()
        self.publish("app", self.version(app))
        self.assertEqual([b["project"] for b in self.heads()[0]], ["lib", "app"])

    def test_unverified_heads_rebuild_nothing(self):
        lib = self.upstream("lib", signed=True)
        self.project("lib", lib)
        self.project("app", self.upstream("app", signed=True), build_depends=["lib"])
        self.commit_build()
        self.assertEqual([b["project"] for b in self.heads("--project", "lib", "--unverified")[0]], ["lib"])

    def test_requested_project_must_be_enabled(self):
        self.project("off", self.upstream("off", signed=True), enabled=False)
        self.commit_build()
        result = subprocess.run([str(self.root / "ci" / "continuous-heads"), "--project", "off"],
                                capture_output=True, text=True, env=self.env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("doesn't have continuous.enabled", result.stderr)


if __name__ == "__main__":
    unittest.main()
