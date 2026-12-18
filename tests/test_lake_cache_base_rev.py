"""lake-cache-get.sh with an explicit base revision (LAKE_CACHE_BASE_REV).

The properties that matter:

* with a base revision set, the base cache is first asked for exactly that revision (`--rev`),
  and a hit stops there without walking ancestors;
* a miss for the base revision, in Lake's `--rev` wording, falls back to the bounded walk;
* without it, or with a value that is not a full SHA, only the walk runs;
* the log says which path supplied the cache;
* outputs fetched from a revision whose lakefile differs from the checkout's are reported, and
  with LAKE_CACHE_CONFIG_MISMATCH=fail the script stops before the build; when the comparison
  cannot be made the build goes ahead.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tauceti_tools.project import parse
from tauceti_tools.scaffold import initial_configuration
from tauceti_tools.templates import materialize

BASE = "0123456789abcdef0123456789abcdef01234567"

# A stand-in `lake`: records its argv; `--rev=<sha>` hits only for $FAKE_PUBLISHED, and the walk
# hits only when FAKE_WALK=hit, after logging a lookup for each revision in $FAKE_WALK_REVS.
FAKE_LAKE = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_LAKE_ARGV"
case "${*: -1}" in
  --rev=*)
    rev="${*: -1}"; rev="${rev#--rev=}"
    [ "$rev" = "${FAKE_PUBLISHED:-}" ] && exit 0
    echo "error: one/Project: outputs not found for revision $rev"; exit 1 ;;
  --max-revs=*)
    for rev in ${FAKE_WALK_REVS:-}; do echo "info: one/Project: downloading build outputs for revision $rev"; done
    [ "${FAKE_WALK:-}" = hit ] && exit 0
    echo "error: one/Project: no outputs found in 1000 revisions from HEAD"; exit 1 ;;
esac
exit 2
"""


class CacheGetFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        config = parse(initial_configuration("one/Project", "human").encode())
        materialize(config, self.root / "scripts")
        (self.root / "pr/.lake/cache").mkdir(parents=True)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "lake").write_text(FAKE_LAKE)
        (bin_dir / "lake").chmod(0o755)
        (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n")
        (bin_dir / "sleep").chmod(0o755)
        self.env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", RUNNER_TEMP=str(self.root),
                        FAKE_LAKE_ARGV=str(self.root / "argv"), GITHUB_ENV=str(self.root / "env"),
                        LAKE_CACHE_MAX_REVS="1000")
        self.env.pop("LAKE_CACHE_BASE_REV", None)

    def tearDown(self):
        self._tmp.cleanup()

    def run_script(self, **env):
        return subprocess.run(["bash", str(self.root / "scripts/lake-cache-get.sh"), "pr"], cwd=self.root,
                              env=dict(self.env, **env), capture_output=True, text=True)

    def github_env(self):
        return (self.root / "env").read_text() if (self.root / "env").exists() else ""

    def run_get(self, **env):
        result = self.run_script(**env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout, (self.root / "argv").read_text().splitlines(), self.github_env()


class BaseRevisionLookup(CacheGetFixture):
    def test_base_revision_hit_skips_the_walk(self):
        out, argv, github_env = self.run_get(LAKE_CACHE_BASE_REV=BASE, FAKE_PUBLISHED=BASE)
        self.assertEqual(argv, [f"cache get --service tauceti-public --repo one/Project --rev={BASE}"])
        self.assertIn(f"fetched the outputs of base revision {BASE}", out)
        self.assertIn("incremental build enabled", out)
        self.assertNotIn("LAKE_ARTIFACT_CACHE=false", github_env)

    def test_base_revision_miss_falls_back_to_the_walk(self):
        out, argv, github_env = self.run_get(LAKE_CACHE_BASE_REV=BASE, FAKE_WALK="hit")
        self.assertEqual(argv, [f"cache get --service tauceti-public --repo one/Project --rev={BASE}",
                                "cache get --service tauceti-public --repo one/Project --max-revs=1000"])
        self.assertIn(f"no outputs for base revision {BASE}; walking up to 1000 revisions", out)
        self.assertIn("fetched outputs found by walking", out)
        self.assertNotIn("retrying", out)
        self.assertNotIn("LAKE_ARTIFACT_CACHE=false", github_env)
        self.assertTrue((self.root / "cache-get-1.log").exists())
        self.assertTrue((self.root / "cache-get-2.log").exists())

    def test_both_miss_discards_the_cache(self):
        out, argv, github_env = self.run_get(LAKE_CACHE_BASE_REV=BASE)
        self.assertEqual(len(argv), 2)
        self.assertIn("LAKE_ARTIFACT_CACHE=false", github_env)
        self.assertFalse((self.root / "pr/.lake/cache").exists())

    def test_unset_or_invalid_base_revision_only_walks(self):
        for value in (None, "main", BASE[:12]):
            with self.subTest(value=value):
                (self.root / "argv").unlink(missing_ok=True)
                env = {"FAKE_WALK": "hit"}
                if value is not None:
                    env["LAKE_CACHE_BASE_REV"] = value
                out, argv, _ = self.run_get(**env)
                self.assertEqual(argv, ["cache get --service tauceti-public --repo one/Project --max-revs=1000"])
                if value is not None:
                    self.assertIn("::warning::ignoring LAKE_CACHE_BASE_REV", out)

    def test_without_a_git_checkout_the_configuration_is_not_compared(self):
        out, _, github_env = self.run_get(LAKE_CACHE_BASE_REV=BASE, FAKE_PUBLISHED=BASE,
                                          LAKE_CACHE_CONFIG_MISMATCH="fail")
        self.assertIn(f"could not read the Lake configuration of fetched revision {BASE}", out)
        self.assertIn("incremental build enabled", out)
        self.assertNotIn("LAKE_CACHE_CONFIG_MISMATCH_REV", github_env)

    def test_an_unknown_mode_is_refused(self):
        result = self.run_script(FAKE_WALK="hit", LAKE_CACHE_CONFIG_MISMATCH="skip")
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::LAKE_CACHE_CONFIG_MISMATCH must be 'build' or 'fail'", result.stdout)
        self.assertFalse((self.root / "argv").exists())


class ConfigurationMismatch(CacheGetFixture):
    """The checkout is a Git repository: `old` has one lakefile, `new` and `head` another."""

    def setUp(self):
        super().setUp()
        self.pr = self.root / "pr"
        self.git("init", "-q")
        self.old = self.commit({"lakefile.toml": 'name = "Project"\n', "Project.lean": "def a := 1\n"})
        self.new = self.commit({"lakefile.toml": 'name = "Project"\n[leanOptions]\nweak.linter.style.longLine = false\n'})
        self.head = self.commit({"Project.lean": "def a := 2\n"})

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
             "-C", str(self.pr), *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            (self.pr / name).write_text(text)
        self.git("add", "--", *files)
        self.git("commit", "-q", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def walk(self, found, **env):
        # Lake asks about HEAD and each ancestor in turn, and stops at the first with outputs.
        return self.run_script(FAKE_WALK="hit", FAKE_WALK_REVS=f"{self.head} {found}", **env)

    def test_outputs_built_under_another_lakefile_are_reported(self):
        result = self.walk(self.old, LAKE_CACHE_BASE_REV=self.new)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"::warning::Lake cache: the fetched outputs are for revision {self.old}, whose Lake "
                      "configuration differs from the checkout (lakefile.toml); expect the build to recompile "
                      "from scratch", result.stdout)
        self.assertIn("incremental build enabled", result.stdout)
        self.assertEqual(self.github_env(), "")
        self.assertTrue((self.pr / ".lake/cache").exists())

    def test_fail_mode_stops_before_the_build_and_records_the_revision(self):
        result = self.walk(self.old, LAKE_CACHE_BASE_REV=self.new, LAKE_CACHE_CONFIG_MISMATCH="fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"::error::Lake cache: the newest published outputs are for revision {self.old}", result.stdout)
        self.assertIn("(lakefile.toml)", result.stdout)
        self.assertNotIn("incremental build enabled", result.stdout)
        self.assertEqual(self.github_env(), f"LAKE_CACHE_CONFIG_MISMATCH_REV={self.old}\n")

    def test_fail_mode_builds_when_the_lakefile_is_unchanged(self):
        for env in ({"FAKE_WALK": "hit", "FAKE_WALK_REVS": f"{self.head} {self.new}"},
                    {"LAKE_CACHE_BASE_REV": self.new, "FAKE_PUBLISHED": self.new}):
            with self.subTest(env=env):
                result = self.run_script(LAKE_CACHE_CONFIG_MISMATCH="fail", **env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("differs from the checkout", result.stdout)
                self.assertIn("incremental build enabled", result.stdout)
                self.assertEqual(self.github_env(), "")

    def test_the_checkout_is_compared_as_it_stands_not_as_committed(self):
        # The harness may have replaced the candidate's lakefile; Lake reads the file on disk.
        (self.pr / "lakefile.toml").write_text('name = "Project"\n')
        result = self.walk(self.old, LAKE_CACHE_CONFIG_MISMATCH="fail")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        (self.pr / "lakefile.lean").write_text("import Lake\n")
        result = self.walk(self.old, LAKE_CACHE_CONFIG_MISMATCH="fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("(lakefile.lean)", result.stdout)

    def test_a_base_revision_hit_under_another_lakefile_is_a_mismatch_too(self):
        result = self.run_script(LAKE_CACHE_BASE_REV=self.old, FAKE_PUBLISHED=self.old,
                                 LAKE_CACHE_CONFIG_MISMATCH="fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.github_env(), f"LAKE_CACHE_CONFIG_MISMATCH_REV={self.old}\n")

    def test_fail_mode_builds_when_the_comparison_cannot_be_made(self):
        # A revision the checkout does not hold, and a walk whose log names no revision.
        for revs, message in ((f"{self.head} {BASE}", f"could not read the Lake configuration of fetched revision {BASE}"),
                              ("", "the fetched revision is not known")):
            with self.subTest(revs=revs):
                result = self.run_script(FAKE_WALK="hit", FAKE_WALK_REVS=revs, LAKE_CACHE_CONFIG_MISMATCH="fail")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(message, result.stdout)
                self.assertIn("incremental build enabled", result.stdout)
                self.assertEqual(self.github_env(), "")

    def test_a_dependency_bump_alone_is_not_a_mismatch(self):
        (self.pr / "lake-manifest.json").write_text("{}\n")
        (self.pr / "lean-toolchain").write_text("leanprover/lean4:v4.37.0\n")
        result = self.walk(self.new, LAKE_CACHE_CONFIG_MISMATCH="fail")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("differs from the checkout", result.stdout)


if __name__ == "__main__":
    unittest.main()
