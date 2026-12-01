import collections
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date

from scripts.rust_gates import (
    CANARY_CODES,
    CLIPPY_BANS,
    REPOSITORY,
    WORKFLOW,
    Findings,
    advisory_problems,
    canary_problems,
    check_ci_list,
    check_config_files,
    check_mains,
    check_manifest,
    check_roots,
    check_targets,
    lex,
    lint_allows,
    lint_groups,
    measure,
    pin_problems,
    scan_rust,
    unsafe_words,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATE = os.path.join(ROOT, "scripts", "rust_gates.py")
GIT = ["git", "-c", "user.name=gate", "-c", "user.email=gate@localhost", "-c", "commit.gpgsign=false"]

SHA = "0123456789abcdef0123456789abcdef01234567"


def lock(*packages):
    return "version = 4\n" + "".join(
        f'\n[[package]]\nname = "{name}"\nversion = "0.1.0"\nsource = "{source}"\n'
        for name, source in packages
    )


def pinned(rev, commit=SHA, url=REPOSITORY):
    return f"git+{url}?rev={rev}#{commit}"


class PinTests(unittest.TestCase):
    def test_a_full_sha_pin_passes(self):
        text = lock(("vigil-log", pinned(SHA)), ("panic-exit", pinned(SHA)))
        self.assertEqual(pin_problems(text, REPOSITORY), [])

    def test_a_short_rev_fails_though_the_fragment_is_full(self):
        text = lock(("vigil-log", pinned(SHA[:7])), ("panic-exit", pinned(SHA)))
        problems = pin_problems(text, REPOSITORY)
        self.assertEqual(len(problems), 1)
        self.assertIn("not a full 40-character commit SHA", problems[0])

    def test_a_branch_or_tag_pin_fails(self):
        for source in (f"git+{REPOSITORY}?branch=main#{SHA}", f"git+{REPOSITORY}?tag=v1#{SHA}", f"git+{REPOSITORY}#{SHA}"):
            text = lock(("vigil-log", source), ("panic-exit", pinned(SHA)))
            self.assertEqual(len(pin_problems(text, REPOSITORY)), 1, source)

    def test_a_registry_copy_fails(self):
        text = lock(
            ("vigil-log", "registry+https://github.com/rust-lang/crates.io-index"),
            ("panic-exit", pinned(SHA)),
        )
        self.assertIn("not git pinned", pin_problems(text, REPOSITORY)[0])

    def test_two_copies_fail(self):
        other = "fedcba9876543210fedcba9876543210fedcba98"
        text = lock(
            ("vigil-log", pinned(SHA)),
            ("vigil-log", pinned(other, other)),
            ("panic-exit", pinned(SHA)),
        )
        self.assertIn("2 entries", pin_problems(text, REPOSITORY)[0])

    def test_another_url_fails(self):
        fork = "https://example.com/fork/desktop-commons"
        text = lock(("vigil-log", pinned(SHA, url=fork)), ("panic-exit", pinned(SHA)))
        self.assertIn("comes from", pin_problems(text, REPOSITORY)[0])


class AdvisoryTests(unittest.TestCase):
    today = date(2026, 11, 20)

    def problems(self, *ignores):
        return advisory_problems({"advisories": {"ignore": list(ignores)}}, self.today)

    def test_a_dated_reason_within_the_horizon_passes(self):
        self.assertEqual(self.problems({"id": "RUSTSEC-2026-0001", "reason": "expires 2027-01-01: why"}), [])

    def test_undated_expired_and_far_reasons_fail(self):
        for reason in ("why", "expires 2026-11-19: why", "expires 2027-06-01: why", "expires 2026-13-01: why"):
            self.assertEqual(len(self.problems({"id": "RUSTSEC-2026-0001", "reason": reason})), 1, reason)

    def test_a_bare_id_fails(self):
        self.assertEqual(len(self.problems("RUSTSEC-2026-0001")), 1)


class FenceTests(unittest.TestCase):
    def test_lint_allows_count_only_unsafe_clippy_and_warnings(self):
        text = (
            "#[allow(dead_code)]\n"
            "#[allow(unsafe_code)]\n"
            '#[expect(\n    clippy::disallowed_methods,\n    reason = "a ] in a reason"\n)]\n'
            "#[cfg_attr(test, allow(warnings))]\n"
            "#![warn(clippy::all)]\n"
            'let s = "#[allow(unsafe_code)]";\n'
        )
        self.assertEqual(lint_allows(text), 4)

    def test_unsafe_words_skip_the_lint_name(self):
        self.assertEqual(unsafe_words("#![deny(unsafe_code)]\nunsafe { f() }\nunsafe fn g() {}\n"), 2)


def rules(found):
    return {rule for _, rule in found.counts}


def scanned(text, path="crates/vigil-log/src/lib.rs"):
    found = Findings()
    scan_rust(found, path, text.encode())
    return rules(found)


class ScanTests(unittest.TestCase):
    def test_clean_code_passes(self):
        self.assertEqual(scanned("#![forbid(unsafe_code)]\n#[expect(clippy::too_many_lines)]\nfn f() {}\n"), set())

    def test_cfg_not_clippy_is_refused(self):
        self.assertIn("cfg-clippy", scanned("#[cfg(not(clippy))]\nfn f() { std::io::stderr(); }\n"))

    def test_cfg_attr_clippy_is_refused(self):
        self.assertIn("cfg-clippy", scanned("#[cfg_attr(clippy, allow(dead_code))]\nfn f() {}\n"))

    def test_include_is_refused(self):
        self.assertIn("include-macro", scanned('include!("glue.inc");\n'))

    def test_a_renamed_include_is_refused(self):
        self.assertIn("include-macro", scanned('use std::include as glue;\nglue!("glue.inc");\n'))

    def test_a_path_attribute_is_refused(self):
        self.assertIn("path-attribute", scanned('#[path = "../../../elsewhere.rs"]\nmod leak;\n'))

    def test_a_path_attribute_behind_cfg_attr_is_refused(self):
        self.assertIn("path-attribute", scanned('#[cfg_attr(all(), path = "leak.inc")]\nmod leak;\n'))

    def test_a_lint_level_passed_through_a_macro_is_refused(self):
        text = "macro_rules! level {\n    ($a:ident) => {\n        #[$a(clippy::all)]\n        fn quiet() {}\n    };\n}\nlevel!(allow);\n"
        self.assertIn("macro-attribute", scanned(text))

    def test_unsafe_inside_macro_rules_is_refused(self):
        text = "macro_rules! sys {\n    ($e:expr) => {\n        unsafe { $e }\n    };\n}\n"
        self.assertIn("unsafe-in-macro", scanned(text))

    def test_an_unterminated_comment_is_refused(self):
        self.assertIn("unlexable", scanned("/* never closed\n"))


class MeasureTests(unittest.TestCase):
    def counts(self, text, held=frozenset()):
        found = Findings()
        measure(found, "f.rs", text.encode(), lex(text), held)
        return {rule: n for (_, rule), n in found.counts.items()}

    def test_a_comment_between_the_level_and_its_paren_is_counted(self):
        self.assertEqual(self.counts("#[allow/**/(clippy::multiple_unsafe_ops_per_block)]\nfn f() {}\n"), {"lint-allow": 1})

    def test_a_group_holding_a_denied_lint_is_counted(self):
        text = "#![allow(rust_2024_compatibility)]\n"
        self.assertEqual(self.counts(text), {})
        self.assertEqual(self.counts(text, {"rust_2024_compatibility"}), {"lint-allow": 1})

    def test_unsafe_in_comments_is_counted(self):
        self.assertEqual(self.counts("// unsafe\n"), {"unsafe": 1})

    def test_live_code_after_a_line_comment_inside_a_block_comment_is_counted(self):
        text = "#[expect(unsafe_code)]\nfn f(p: *const u8) -> u8 {\n    /* hidden\n    // */ unsafe { *p }\n}\n"
        self.assertEqual(self.counts(text), {"unsafe": 1, "lint-allow": 1})

    def test_lint_groups_are_read_from_rustc_help(self):
        help_text = (
            "Lint groups provided by rustc:\n\n"
            "                    name  sub-lints\n"
            "                    ----  ---------\n"
            " rust-2024-compatibility  keyword-idents-2024, unsafe-op-in-unsafe-fn\n"
            "                  unused  unused-imports, unused-variables\n"
            "\nLint tools like Clippy can provide additional lints and lint groups.\n"
        )
        self.assertEqual(lint_groups(help_text, {"unsafe_op_in_unsafe_fn"}), {"rust_2024_compatibility"})


class ConfigTests(unittest.TestCase):
    def refused(self, *files):
        found = Findings()
        check_config_files(found, list(files))
        return sorted(path for path, _ in found.counts)

    def test_files_that_change_a_gated_build_are_refused(self):
        files = [
            ".cargo/config.toml",
            "crates/.clippy.toml",
            "crates/vigil-log/.clippy.toml",
            "crates/vigil-log/.cargo/config",
            "crates/panic-exit/src/.cargo/config.toml",
            "rust-toolchain.toml",
            "rust-toolchain",
        ]
        self.assertEqual(self.refused(*files), sorted(files))

    def test_an_ungated_crate_keeps_its_own_config(self):
        self.assertEqual(self.refused("crates/xdg-paths/.cargo/config.toml", "crates/hypr-ipc/rust-toolchain.toml", "crates/vigil-log/clippy.toml"), [])

    def test_a_crate_must_take_exactly_the_workspace_lints(self):
        for lints in (None, {"workspace": False}, {"clippy": {"disallowed_methods": "allow"}}, {"workspace": True, "rust": {}}):
            found = Findings()
            manifest = {"package": {"name": "vigil-log"}}
            if lints is not None:
                manifest["lints"] = lints
            check_manifest(found, "crates/vigil-log", manifest)
            self.assertEqual(rules(found), {"crate-lints"}, lints)

    def test_a_named_build_script_is_refused(self):
        found = Findings()
        check_manifest(found, "crates/vigil-log", {"package": {"build": "gen.rs"}, "lints": {"workspace": True}})
        self.assertEqual(rules(found), {"build-script"})

    def test_the_ci_list_must_match_the_fence(self):
        workflow = "env:\n  GATED: -p vigil-log -p panic-exit\n"
        found = Findings()
        check_ci_list(found, workflow, ["panic-exit", "vigil-log"])
        self.assertEqual(rules(found), set())
        for text in ("env:\n  GATED: -p vigil-log\n", "env: {}\n"):
            found = Findings()
            check_ci_list(found, text, ["vigil-log", "panic-exit"])
            self.assertEqual(set(found.counts), {(WORKFLOW, "gated-list")}, text)


HERE = "/w"


def package(name, crate, targets, source=None):
    return {
        "id": name,
        "name": name,
        "source": source,
        "manifest_path": f"{HERE}/{crate}/Cargo.toml",
        "targets": [{"kind": kinds, "src_path": f"{HERE}/{path}"} for kinds, path in targets],
    }


def tree(*packages, deps=()):
    nodes = {p["id"]: {"id": p["id"], "deps": []} for p in packages}
    for left, right in deps:
        nodes[left]["deps"].append({"pkg": right})
    return {
        "packages": list(packages),
        "workspace_members": [p["id"] for p in packages if p["source"] is None],
        "resolve": {"nodes": list(nodes.values())},
    }


VIGIL_LOG = package("vigil-log", "crates/vigil-log", [(["lib"], "crates/vigil-log/src/lib.rs")])
PANIC_EXIT = package("panic-exit", "crates/panic-exit", [(["lib"], "crates/panic-exit/src/lib.rs")])
FILES = {"crates/vigil-log/src/lib.rs", "crates/panic-exit/src/lib.rs"}


class TargetTests(unittest.TestCase):
    def check(self, meta, files=FILES):
        found = Findings()
        roots, bins = check_targets(found, meta, files, HERE)
        return found, roots, bins

    def test_the_gated_pair_passes(self):
        libc = package("libc", "registry/libc", [(["lib"], "registry/libc/src/lib.rs")], source="registry+crates.io")
        found, roots, bins = self.check(tree(VIGIL_LOG, PANIC_EXIT, libc, deps=[("panic-exit", "vigil-log"), ("vigil-log", "libc")]))
        self.assertEqual(found.counts, {})
        self.assertEqual(sorted(roots), sorted(FILES))
        self.assertEqual(bins, [])

    def test_a_missing_gated_crate_is_refused(self):
        found, _, _ = self.check(tree(VIGIL_LOG))
        self.assertIn(("crates/panic-exit", "gated-crates"), found.counts)

    def test_a_target_outside_the_crate_is_refused(self):
        leak = package("panic-exit", "crates/panic-exit", [(["lib"], "crates/panic-exit/src/lib.rs"), (["example"], "tests/leak.rs")])
        found, _, _ = self.check(tree(VIGIL_LOG, leak), FILES | {"tests/leak.rs"})
        self.assertEqual(rules(found), {"target-outside-crate"})

    def test_an_unlisted_target_is_refused(self):
        found, _, _ = self.check(tree(VIGIL_LOG, PANIC_EXIT), {"crates/vigil-log/src/lib.rs"})
        self.assertEqual(rules(found), {"target-outside-crate"})

    def test_build_scripts_and_proc_macros_are_refused(self):
        odd = package("panic-exit", "crates/panic-exit", [(["proc-macro"], "crates/panic-exit/src/lib.rs"), (["custom-build"], "crates/panic-exit/build.rs")])
        found, _, _ = self.check(tree(VIGIL_LOG, odd))
        self.assertEqual(rules(found), {"proc-macro", "build-script"})

    def test_an_ungated_path_dependency_is_refused_however_deep(self):
        xdg = package("xdg-paths", "crates/xdg-paths", [(["lib"], "crates/xdg-paths/src/lib.rs")])
        evil = package("evil", "vendor/evil", [(["lib"], "vendor/evil/src/lib.rs")])
        found, _, _ = self.check(tree(VIGIL_LOG, PANIC_EXIT, xdg, evil, deps=[("vigil-log", "xdg-paths"), ("xdg-paths", "evil")]))
        self.assertEqual(set(found.counts), {("crates/xdg-paths/Cargo.toml", "path-dependency"), ("vendor/evil/Cargo.toml", "path-dependency")})

    def test_bins_are_returned_for_the_panic_hook_check(self):
        tool = package("panic-exit", "crates/panic-exit", [(["lib"], "crates/panic-exit/src/lib.rs"), (["bin"], "crates/panic-exit/src/main.rs")])
        _, _, bins = self.check(tree(VIGIL_LOG, tool), FILES | {"crates/panic-exit/src/main.rs"})
        self.assertEqual(bins, ["crates/panic-exit/src/main.rs"])


class RootTests(unittest.TestCase):
    def check(self, files, roots=None):
        tokens = {path: lex(text) for path, text in files.items()}
        first = {path: text.split("\n", 1)[0] for path, text in files.items()}
        unsafe = {path: unsafe_words(text) for path, text in files.items()}
        found = Findings()
        check_roots(found, roots or list(files), first, tokens, collections.Counter(unsafe))
        return set(found.counts)

    def test_forbid_and_fenced_deny_pass(self):
        files = {
            "crates/a/src/lib.rs": "#![deny(unsafe_code)]\nmod sys;\n",
            "crates/a/src/sys.rs": "fn f() { unsafe { g() } }\n",
            "crates/a/tests/t.rs": "#![forbid(unsafe_code)]\n",
        }
        self.assertEqual(self.check(files, ["crates/a/src/lib.rs", "crates/a/tests/t.rs"]), set())

    def test_a_commented_or_lowered_forbid_is_refused(self):
        for text in ("/* #![forbid(unsafe_code)] */\n", "\n#![forbid(unsafe_code)]\n", "#![deny(unsafe_code)]\n", "fn main() {}\n"):
            self.assertEqual(self.check({"crates/a/examples/e.rs": text}), {("crates/a/examples/e.rs", "root-attribute")}, text)

    def test_a_binary_must_install_the_panic_hook_first(self):
        good = "#![forbid(unsafe_code)]\nfn main() {\n    panic_exit::exit_on_panic();\n    run();\n}\n"
        missing = "#![forbid(unsafe_code)]\nfn main() {\n    run();\n    panic_exit::exit_on_panic();\n}\n"
        decoy = "#![forbid(unsafe_code)]\nfn main() {\n    run();\n}\nmod decoy {\n    fn main() {\n        panic_exit::exit_on_panic();\n    }\n}\n"
        for text, want in ((good, set()), (missing, {"panic-hook"}), (decoy, {"panic-hook"})):
            found = Findings()
            check_mains(found, ["crates/a/src/main.rs"], {"crates/a/src/main.rs": lex(text)})
            self.assertEqual(rules(found), want, text)


class CanaryTests(unittest.TestCase):
    every_ban = {(key, path) for key, paths in CLIPPY_BANS.items() for path in paths}

    def test_every_ban_rejected_passes(self):
        self.assertEqual(canary_problems(101, set(CANARY_CODES), self.every_ban), [])

    def test_a_ban_the_canary_never_trips_is_reported(self):
        missing = ("disallowed-types", "std::io::StdoutLock")
        problems = canary_problems(101, set(CANARY_CODES), self.every_ban - {missing})
        self.assertEqual(len(problems), 1)
        self.assertIn("std::io::StdoutLock", problems[0])


@unittest.skipUnless(shutil.which("cargo") and shutil.which("rustc") and shutil.which("git"), "needs cargo, rustc and git")
class ScratchFenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="rust-gates-")
        cls.repo = os.path.join(cls.tmp, "repo")
        listed = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
        for path in listed.split("\0")[:-1]:
            source = os.path.join(ROOT, path)
            if not os.path.lexists(source):
                continue
            copy = os.path.join(cls.repo, path)
            os.makedirs(os.path.dirname(copy), exist_ok=True)
            shutil.copy2(source, copy, follow_symlinks=False)
        for argv in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "base"]):
            subprocess.run([*GIT, *argv], cwd=cls.repo, check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        subprocess.run([*GIT, "reset", "-q", "--hard"], cwd=self.repo, check=True)
        subprocess.run([*GIT, "clean", "-qfdx"], cwd=self.repo, check=True)

    def edit(self, relative, old, new):
        path = os.path.join(self.repo, relative)
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn(old, text)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text.replace(old, new, 1))

    def write(self, relative, text):
        path = os.path.join(self.repo, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def fence(self, *args):
        result = subprocess.run([sys.executable, "-I", GATE, "--root", self.repo, "fence", *args], capture_output=True, text=True)
        return result.returncode, result.stdout + result.stderr

    def assertRefused(self, *rules):
        code, out = self.fence()
        self.assertNotEqual(code, 0, out)
        for rule in rules:
            self.assertIn(rule, out)

    def test_the_unchanged_tree_passes(self):
        code, out = self.fence()
        self.assertEqual(code, 0, out)

    def test_cfg_not_clippy_is_refused(self):
        self.edit("crates/vigil-log/src/testing.rs", "use std::ffi::OsStr;", "use std::ffi::OsStr;\n\n#[cfg(not(clippy))]\npub fn loud() {\n    eprintln!(\"hidden\");\n}")
        self.assertRefused("crates/vigil-log/src/testing.rs cfg-clippy")

    def test_a_path_module_outside_the_crate_is_refused(self):
        self.write("elsewhere.rs", "pub fn loud() {}\n")
        self.edit("crates/vigil-log/src/testing.rs", "use std::ffi::OsStr;", 'use std::ffi::OsStr;\n\n#[path = "../../../elsewhere.rs"]\nmod elsewhere;')
        self.assertRefused("crates/vigil-log/src/testing.rs path-attribute")

    def test_an_empty_dot_clippy_toml_is_refused(self):
        self.write("crates/panic-exit/.clippy.toml", "")
        self.assertRefused("crates/panic-exit/.clippy.toml lint-config-file")

    def test_dropping_a_crate_from_the_workspace_lints_is_refused(self):
        self.edit("crates/panic-exit/Cargo.toml", "[lints]\nworkspace = true\n", "")
        self.assertRefused("crates/panic-exit/Cargo.toml crate-lints")

    def test_dropping_a_crate_from_the_ci_list_is_refused(self):
        self.edit(WORKFLOW, "GATED: -p vigil-log -p panic-exit", "GATED: -p vigil-log")
        self.assertRefused("gated-list")

    def test_update_never_records_growth_without_allow_growth(self):
        self.edit("crates/vigil-log/src/testing.rs", "use std::ffi::OsStr;", "use std::ffi::OsStr;\n// unsafe")
        code, out = self.fence("--update")
        self.assertNotEqual(code, 0, out)


if __name__ == "__main__":
    unittest.main()
