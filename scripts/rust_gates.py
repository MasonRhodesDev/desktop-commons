#!/usr/bin/env python3
"""Vigil-style gates for the Rust crates named in GATED.

fence       unsafe fence, workspace lint levels, crate-root attributes, the
            clippy bans and the rules vigil's tests/gates/gate.py holds its
            workspace to; counts unsafe and lint-allow sites per file against
            a baseline that only shrinks
canary      clippy must reject crates/panic-exit/examples/lint_canary.rs for
            every lint and every banned path
advisories  each cargo-deny advisory ignore carries a dated expiry
pin         a consumer outside this repository takes the gated crates by git,
            pinned to the full 40-character commit SHA, and runs them
"""

import argparse
import collections
import datetime
import functools
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib

BASELINE = "scripts/rust-gates-baseline.tsv"
GATED = ("crates/vigil-log", "crates/panic-exit")
WORKFLOW = ".github/workflows/rust.yml"
WORKFLOW_GATED = re.compile(r"^\s*GATED:(.*)$", re.M)
COUNTED = ("unsafe", "lint-allow")
UNSAFE_WORD = re.compile(rb"\bunsafe\b")
LINT_LEVEL = re.compile(rb"\b(?:allow|expect|warn)\s*\(")
CFG = re.compile(rb"\bcfg(?:_attr)?\s*!?\s*\(")
CFG_CLIPPY = re.compile(rb"\bclippy\b(?!\s*::)")
INCLUDE = re.compile(rb"\binclude\s*!|::\s*include\b|\binclude\s+as\b")
PATH_ATTRIBUTE = re.compile(rb"#\s*!?\s*\[\s*path\b")
CFG_ATTR = re.compile(rb"\bcfg_attr\s*\(")
PATH_KEY = re.compile(rb"\bpath\s*=")
LINT_CONFIG_NAMES = {".clippy.toml", "rust-toolchain", "rust-toolchain.toml"}
ROOT_LINES = {"forbid": "#![forbid(unsafe_code)]", "deny": "#![deny(unsafe_code)]"}
PANIC_HOOK = ["panic_exit", ":", ":", "exit_on_panic", "(", ")", ";"]
FORBIDDEN_LINTS = {"rust": ["unsafe_op_in_unsafe_fn"]}
REQUIRED_LINTS = {
    "rust": ["unsafe_code", "unsafe_op_in_unsafe_fn"],
    "clippy": [
        "undocumented_unsafe_blocks",
        "multiple_unsafe_ops_per_block",
        "disallowed_macros",
        "disallowed_methods",
        "disallowed_types",
    ],
}
CLIPPY_BANS = {
    "disallowed-macros": ["std::eprintln", "std::eprint", "std::println", "std::print", "std::dbg"],
    "disallowed-methods": ["std::panic::set_hook", "std::panic::take_hook", "std::io::stderr", "std::io::stdout"],
    "disallowed-types": ["std::io::Stderr", "std::io::StderrLock", "std::io::Stdout", "std::io::StdoutLock"],
}
BAN_MESSAGE = re.compile(r"use of a disallowed (macro|method|type) `([^`]+)`")
BAN_KINDS = {"macro": "disallowed-macros", "method": "disallowed-methods", "type": "disallowed-types"}
CANARY = "crates/panic-exit/examples/lint_canary.rs"
CANARY_CMD = ["cargo", "clippy", "--quiet", "-p", "panic-exit", "--example", "lint_canary",
              "--features", "lint-canary", "--message-format=json"]
CANARY_CODES = [
    "unsafe_code",
    "E0133",
    "clippy::undocumented_unsafe_blocks",
    "clippy::multiple_unsafe_ops_per_block",
    "clippy::disallowed_macros",
    "clippy::disallowed_methods",
    "clippy::disallowed_types",
]
ADVISORY_ID = re.compile(r"RUSTSEC-\d{4}-\d{4}")
ADVISORY_REASON = re.compile(r"expires (\d{4}-\d{2}-\d{2}): \S")
HORIZON_DAYS = 183
FULL_SHA = re.compile(r"[0-9a-f]{40}")
REPOSITORY = "https://github.com/MasonRhodesDev/desktop-commons"
PINNED = ("vigil-log", "panic-exit")


class Findings:
    def __init__(self):
        self.counts = collections.Counter()
        self.details = collections.defaultdict(list)

    def add(self, path, rule, detail, weight=1):
        self.counts[path, rule] += weight
        self.details[path, rule].append(detail)


class Unlexable(Exception):
    pass


def die(message):
    sys.exit(f"gate: {message}")


def load_toml(path):
    with open(path, "rb") as f:
        return tomllib.load(f)


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def neutral_run(argv):
    with tempfile.TemporaryDirectory() as neutral:
        result = subprocess.run(argv, cwd=neutral, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        die(f"{' '.join(argv[:2])}: {result.stderr.strip()}")
    return result.stdout


def listed_files():
    result = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                            capture_output=True, text=True, check=False)
    if result.returncode != 0:
        die(f"git ls-files: {result.stderr.strip()}")
    return [p for p in result.stdout.split("\0")[:-1] if os.path.lexists(p)]


@functools.cache
def metadata():
    manifest = os.path.join(os.getcwd(), "Cargo.toml")
    return json.loads(neutral_run(["cargo", "metadata", "--locked", "--format-version", "1", "--manifest-path", manifest]))


def in_gated(path):
    return any(path.startswith(crate + "/") for crate in GATED)


def governs_gated(directory):
    return any(
        directory == "" or crate == directory or crate.startswith(directory + "/") or directory.startswith(crate + "/")
        for crate in GATED
    )


def balanced(text, start, open_char, close_char):
    depth, i = 0, start
    while i < len(text):
        if text[i] == open_char:
            depth += 1
        elif text[i] == close_char:
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
        i += 1
    return text[start:]


def groups(pattern, text):
    for match in pattern.finditer(text):
        yield balanced(text, match.end() - 1, ord("("), ord(")"))


def ident_char(c):
    return c.isalnum() or c == "_"


def string_end(text, i):
    while i < len(text):
        if text[i] == "\\":
            i += 2
        elif text[i] == '"':
            return i + 1
        else:
            i += 1
    raise Unlexable("unterminated string")


def raw_string_end(text, i):
    hashes = 0
    while i < len(text) and text[i] == "#":
        hashes, i = hashes + 1, i + 1
    if i >= len(text) or text[i] != '"':
        raise Unlexable("malformed raw string")
    end = text.find('"' + "#" * hashes, i + 1)
    if end < 0:
        raise Unlexable("unterminated raw string")
    return end + 1 + hashes


def char_end(text, i):
    if text[i] == "\\":
        end = text.find("'", i + 2)
    else:
        end = i + 1 if i + 1 < len(text) and text[i + 1] == "'" else -1
    if end < 0:
        raise Unlexable("unterminated character literal")
    return end + 1


def lex(text):
    tokens, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
        elif text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif text.startswith("/*", i):
            depth, i = 1, i + 2
            while depth:
                if i >= n:
                    raise Unlexable("unterminated block comment")
                if text.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif text.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        elif c == '"':
            i = string_end(text, i + 1)
        elif c == "'":
            if i + 1 < n and (text[i + 1] == "\\" or (i + 2 < n and text[i + 2] == "'")):
                i = char_end(text, i + 1)
            else:
                i += 1
                if text.startswith("r#", i):
                    i += 2
                while i < n and ident_char(text[i]):
                    i += 1
        elif c.isdigit():
            while i < n and ident_char(text[i]):
                i += 1
            if text.startswith(".", i) and i + 1 < n and text[i + 1].isdigit():
                i += 1
                while i < n and ident_char(text[i]):
                    i += 1
        elif ident_char(c):
            j = i
            while j < n and ident_char(text[j]):
                j += 1
            word, after = text[i:j], text[j : j + 1]
            if word == "r" and after == "#" and j + 1 < n and ident_char(text[j + 1]):
                k = j + 1
                while k < n and ident_char(text[k]):
                    k += 1
                tokens.append(text[j + 1 : k])
                i = k
            elif word in ("r", "br", "cr") and after in ('"', "#"):
                i = raw_string_end(text, j)
            elif word in ("b", "c") and after == '"':
                i = string_end(text, j + 1)
            elif word == "b" and after == "'":
                i = char_end(text, j + 1)
            else:
                tokens.append(word)
                i = j
        else:
            tokens.append(c)
            i += 1
    return tokens


def group_end(tokens, start):
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = []
    for i in range(start, len(tokens)):
        if tokens[i] in pairs:
            stack.append(pairs[tokens[i]])
        elif stack and tokens[i] == stack[-1]:
            stack.pop()
            if not stack:
                return i
    return len(tokens) - 1


def attributes(tokens):
    for i, token in enumerate(tokens):
        if token != "#":
            continue
        j = i + 2 if tokens[i + 1 : i + 2] == ["!"] else i + 1
        if tokens[j : j + 1] == ["["]:
            yield tokens[j : group_end(tokens, j) + 1]


def macro_groups(tokens):
    for i, token in enumerate(tokens):
        if tokens[i + 1 : i + 2] != ["!"] or not ident_char(token[0]):
            continue
        start = i + 3 if token == "macro_rules" else i + 2
        if tokens[start : start + 1] and tokens[start] in ("(", "[", "{"):
            yield token, tokens[start : group_end(tokens, start) + 1]


def weakens(token, lint_groups):
    return "unsafe" in token or token in ("clippy", "warnings") or token in lint_groups


def weakening_levels(attribute, lint_groups):
    count = 0
    for k, token in enumerate(attribute):
        if token in ("allow", "expect", "warn") and attribute[k + 1 : k + 2] == ["("]:
            group = attribute[k + 1 : group_end(attribute, k + 1) + 1]
            count += any(weakens(t, lint_groups) for t in group)
    return count


def raw_lint_allows(raw, lint_groups):
    names = re.compile(rb"\w+")
    return sum(1 for g in groups(LINT_LEVEL, raw) if any(weakens(w.decode(), lint_groups) for w in names.findall(g)))


def lint_allows(text, lint_groups=frozenset()):
    try:
        tokens = lex(text)
    except Unlexable:
        return raw_lint_allows(text.encode(), lint_groups)
    return sum(weakening_levels(a, lint_groups) for a in attributes(tokens))


def unsafe_words(text):
    return len(UNSAFE_WORD.findall(text.encode()))


def measure(found, path, raw, tokens, lint_groups):
    if n := len(UNSAFE_WORD.findall(raw)):
        found.add(path, "unsafe", f"{path}: {n} unsafe", weight=n)
    if tokens is None:
        allows = raw_lint_allows(raw, lint_groups)
    else:
        allows = sum(weakening_levels(a, lint_groups) for a in attributes(tokens))
    if allows:
        found.add(path, "lint-allow", f"{path}: {allows} allow, expect or warn naming unsafe, clippy, warnings or a group holding a denied lint", weight=allows)


def scan_rust(found, path, raw):
    if any(CFG_CLIPPY.search(g) for g in groups(CFG, raw)):
        found.add(path, "cfg-clippy", f"{path}: a cfg on clippy hides code from the lints")
    if INCLUDE.search(raw):
        found.add(path, "include-macro", f"{path}: include! pulls in code from outside the module tree")
    if PATH_ATTRIBUTE.search(raw) or any(PATH_KEY.search(g) for g in groups(CFG_ATTR, raw)):
        found.add(path, "path-attribute", f"{path}: #[path] loads a module from an arbitrary file")
    try:
        tokens = lex(raw.decode("utf-8"))
    except (UnicodeDecodeError, Unlexable) as e:
        found.add(path, "unlexable", f"{path}: the gate cannot lex this file ({e})")
        return None
    for i, token in enumerate(tokens):
        if token == "clippy" and tokens[i + 1 : i + 3] != [":", ":"]:
            found.add(path, "cfg-clippy", f"{path}: clippy used as a cfg name")
        if token == "include":
            found.add(path, "include-macro", f"{path}: include names the include! macro")
    for attribute in attributes(tokens):
        if any(t == "path" and attribute[k + 1 : k + 2] == ["="] for k, t in enumerate(attribute)):
            found.add(path, "path-attribute", f"{path}: #[path] loads a module from an arbitrary file")
        if "$" in attribute:
            found.add(path, "macro-attribute", f"{path}: an attribute built from a macro argument hides its lint level")
    for name, group in macro_groups(tokens):
        if "unsafe" in group:
            found.add(path, "unsafe-in-macro", f"{path}: unsafe inside {name}! covers every expansion with one count")
    return tokens


def lint_level(setting):
    return setting.get("level") if isinstance(setting, dict) else setting


def lint_groups(help_text, denied):
    held, reading, parsed = set(), False, 0
    for line in help_text.splitlines():
        if line.startswith("Lint groups provided by rustc"):
            reading = True
        elif reading and line.strip() and not line.startswith(" "):
            break
        elif reading and line.strip():
            name, _, members = line.strip().partition(" ")
            parsed += 1
            if {m.strip().replace("-", "_") for m in members.split(",")} & denied:
                held.add(name.replace("-", "_"))
    if not reading or not parsed:
        die("rustc -W help lists no lint groups this gate can read")
    return held


def check_workspace(found, lints):
    for tool, table in lints.items():
        for name, setting in table.items():
            if lint_level(setting) not in ("deny", "forbid"):
                found.add("Cargo.toml", "workspace-lints", f"Cargo.toml: [workspace.lints.{tool}] {name} is {lint_level(setting)}; only deny or forbid")
    for tool, names in REQUIRED_LINTS.items():
        for name in names:
            if lint_level(lints.get(tool, {}).get(name)) not in ("deny", "forbid"):
                found.add("Cargo.toml", "workspace-lints", f"Cargo.toml: [workspace.lints.{tool}] {name} must be deny or forbid")
    for tool, names in FORBIDDEN_LINTS.items():
        for name in names:
            if lint_level(lints.get(tool, {}).get(name)) != "forbid":
                found.add("Cargo.toml", "workspace-lints", f"Cargo.toml: [workspace.lints.{tool}] {name} must be forbid, since deny yields to an allow")


def check_clippy_toml(found, crate):
    path = f"{crate}/clippy.toml"
    try:
        config = load_toml(path)
    except (OSError, tomllib.TOMLDecodeError) as e:
        found.add(path, "clippy-bans", f"{path}: {e}")
        return
    for key, paths in CLIPPY_BANS.items():
        have = {entry.get("path") if isinstance(entry, dict) else entry for entry in config.get(key, [])}
        for missing in sorted(set(paths) - have):
            found.add(path, "clippy-bans", f"{path}: {key} no longer bans {missing}")


def check_manifest(found, crate, manifest):
    path = f"{crate}/Cargo.toml"
    if manifest.get("lints") != {"workspace": True}:
        found.add(path, "crate-lints", f"{path}: [lints] must be exactly workspace = true")
    if "build" in manifest.get("package", {}):
        found.add(path, "build-script", f"{path}: package.build is not allowed")


def check_ci_list(found, workflow_text, names):
    match = WORKFLOW_GATED.search(workflow_text)
    listed = sorted(re.findall(r"-p\s+(\S+)", match.group(1))) if match else []
    if listed != sorted(names):
        found.add(WORKFLOW, "gated-list", f"{WORKFLOW}: GATED builds {listed}, but the fence holds {sorted(names)}")


def check_config_files(found, files):
    for path in files:
        parts = path.split("/")
        if ".cargo" in parts[:-1]:
            holder = "/".join(parts[: parts.index(".cargo")])
        elif parts[-1] in LINT_CONFIG_NAMES:
            holder = "/".join(parts[:-1])
        else:
            continue
        if governs_gated(holder):
            found.add(path, "lint-config-file", f"{path}: it can change the lints or toolchain a gated crate is built with")


def check_targets(found, meta, files, here):
    packages = {p["id"]: p for p in meta["packages"]}

    def crate_of(package):
        return os.path.relpath(os.path.dirname(package["manifest_path"]), here)

    gated = {pid for pid, p in packages.items() if p["source"] is None and crate_of(p) in GATED}
    for crate in sorted(set(GATED) - {crate_of(packages[pid]) for pid in gated}):
        found.add(crate, "gated-crates", f"{crate}: named in GATED but not a package cargo metadata reports")
    members = set(meta["workspace_members"])
    roots, bins = [], []
    for pid in sorted(gated):
        package = packages[pid]
        crate = crate_of(package)
        if pid not in members:
            found.add(f"{crate}/Cargo.toml", "gated-crates", f"{crate}: not a workspace member")
        for target in package["targets"]:
            source = os.path.relpath(target["src_path"], here)
            kinds = set(target["kind"])
            if "custom-build" in kinds:
                found.add(source, "build-script", f"{source}: build scripts generate code the fence cannot see")
                continue
            if "proc-macro" in kinds:
                found.add(source, "proc-macro", f"{source}: proc macros generate code the fence cannot see")
            if not source.startswith(crate + "/") or source not in files:
                found.add(source, "target-outside-crate", f"{source}: every target must be a listed file inside {crate}")
                continue
            roots.append(source)
            if "bin" in kinds:
                bins.append(source)
    nodes = {n["id"]: n for n in (meta.get("resolve") or {}).get("nodes", [])}
    if not nodes:
        found.add("Cargo.toml", "path-dependency", "Cargo.toml: cargo metadata gave no resolve graph to follow")
    seen, todo = set(), sorted(gated)
    while todo:
        pid = todo.pop()
        if pid in seen:
            continue
        seen.add(pid)
        for dep in nodes.get(pid, {}).get("deps", []):
            other = packages[dep["pkg"]]
            if other["source"] is not None:
                continue
            if dep["pkg"] not in gated:
                manifest = os.path.relpath(other["manifest_path"], here)
                found.add(manifest, "path-dependency", f"{manifest}: a gated crate takes it by path, so it is code the fence never reads")
            todo.append(dep["pkg"])
    return roots, bins


def subtree(root):
    if os.path.basename(root) in ("lib.rs", "main.rs", "mod.rs"):
        return os.path.dirname(root) + "/"
    return root[: -len(".rs")] + "/"


def check_roots(found, roots, first_lines, tokens, unsafe):
    for root in roots:
        if root not in tokens:
            continue
        tree = subtree(root)
        fenced = unsafe[root] > 0 or any(unsafe[p] > 0 for p in unsafe if p.startswith(tree))
        allowed = {"forbid", "deny"} if fenced else {"forbid"}
        level = tokens[root][3] if len(tokens[root]) > 3 else None
        parsed = tokens[root][:8] == ["#", "!", "[", level, "(", "unsafe_code", ")", "]"]
        if not (parsed and level in allowed and first_lines.get(root) == ROOT_LINES[level]):
            want = " or ".join(ROOT_LINES[a] for a in sorted(allowed, reverse=True))
            found.add(root, "root-attribute", f"{root}: line 1 must be {want}")


def check_mains(found, bins, tokens):
    for root in bins:
        body = tokens.get(root, [])
        starts = [body.index("{", i) + 1 for i in range(len(body) - 1) if body[i : i + 2] == ["fn", "main"] and "{" in body[i:]]
        if not starts or any(body[s : s + len(PANIC_HOOK)] != PANIC_HOOK for s in starts):
            found.add(root, "panic-hook", f"{root}: every fn main begins with panic_exit::exit_on_panic();")


def gate_fence(found, _args):
    files = listed_files()
    if not files:
        die("git lists no files; run the gates from a checkout")
    lints = load_toml("Cargo.toml")["workspace"].get("lints", {})
    check_workspace(found, lints)
    check_config_files(found, files)
    names = []
    for crate in GATED:
        if not os.path.exists(f"{crate}/Cargo.toml"):
            found.add(crate, "gated-crates", f"{crate}: named in GATED but has no Cargo.toml")
            continue
        manifest = load_toml(f"{crate}/Cargo.toml")
        names.append(manifest.get("package", {}).get("name"))
        check_manifest(found, crate, manifest)
        check_clippy_toml(found, crate)
    try:
        workflow = read_bytes(WORKFLOW).decode()
    except OSError:
        workflow = ""
    check_ci_list(found, workflow, names)
    denied = {name for name, setting in lints.get("rust", {}).items() if lint_level(setting) in ("deny", "forbid")}
    held = lint_groups(neutral_run(["rustc", "-W", "help"]), denied)
    tokens, unsafe, first_lines = {}, collections.Counter(), {}
    for path in files:
        if not in_gated(path):
            continue
        if os.path.islink(path):
            found.add(path, "symlink", f"{path}: a symlink can point the build outside the fence")
            continue
        if os.path.basename(path) == "build.rs":
            found.add(path, "build-script", f"{path}: build scripts generate code the fence cannot see")
        raw = read_bytes(path)
        lexed = scan_rust(found, path, raw) if path.endswith(".rs") else None
        if lexed is not None:
            tokens[path] = lexed
            first_lines[path] = raw.split(b"\n", 1)[0].decode("utf-8").rstrip("\r")
        measure(found, path, raw, lexed, held)
        unsafe[path] = len(UNSAFE_WORD.findall(raw))
    roots, bins = check_targets(found, metadata(), set(files), os.getcwd())
    check_roots(found, roots, first_lines, tokens, unsafe)
    check_mains(found, bins, tokens)
    print(f"fence: {', '.join(GATED)}")


def canary_rejections(stdout):
    codes, bans = set(), set()
    for line in stdout.splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        diagnostic = message.get("message") or {}
        code = (diagnostic.get("code") or {}).get("code")
        if message.get("reason") == "compiler-message" and diagnostic.get("level") == "error" and code:
            codes.add(code)
            if ban := BAN_MESSAGE.search(diagnostic.get("message") or ""):
                bans.add((BAN_KINDS[ban.group(1)], ban.group(2)))
    return codes, bans


def canary_problems(returncode, codes, bans):
    problems = []
    if returncode == 0:
        problems.append("the canary built cleanly, so the lint configuration no longer rejects it")
    problems += [f"clippy no longer rejects the canary's {code}" for code in CANARY_CODES if code not in codes]
    problems += [f"clippy no longer rejects the canary's use of {path} ({key})"
                 for key, paths in CLIPPY_BANS.items() for path in paths if (key, path) not in bans]
    return problems


def gate_canary(found, _args):
    result = subprocess.run(CANARY_CMD, capture_output=True, text=True)
    codes, bans = canary_rejections(result.stdout)
    for problem in canary_problems(result.returncode, codes, bans):
        found.add(CANARY, "canary", f"{problem}: {result.stderr.strip()[-400:]}")


def advisory_problems(config, today):
    ignores = config.get("advisories", {}).get("ignore", [])
    if not isinstance(ignores, list):
        return ["advisories.ignore must be a list"]
    problems = []
    for entry in ignores:
        if not isinstance(entry, dict) or set(entry) != {"id", "reason"}:
            problems.append(f"{entry!r} must be a table with exactly id and reason")
            continue
        name, reason = entry["id"], entry["reason"]
        dated = isinstance(reason, str) and ADVISORY_REASON.match(reason)
        if not (isinstance(name, str) and ADVISORY_ID.fullmatch(name)) or not dated:
            problems.append(f"{name}: an ignore needs an advisory id and reason = \"expires YYYY-MM-DD: why\"")
            continue
        try:
            expires = datetime.date.fromisoformat(dated.group(1))
        except ValueError:
            problems.append(f"{name}: {dated.group(1)} is not a date")
            continue
        left = (expires - today).days
        if left < 0:
            problems.append(f"{name}: expired on {expires}; fix the dependency or re-justify it with a new date")
        elif left > HORIZON_DAYS:
            problems.append(f"{name}: expiry {expires} is more than {HORIZON_DAYS} days out")
    return problems


def gate_advisories(found, _args):
    today = datetime.date.fromisoformat(os.environ.get("GATE_TODAY") or datetime.datetime.now(datetime.UTC).date().isoformat())
    try:
        config = load_toml("deny.toml")
    except (OSError, tomllib.TOMLDecodeError) as e:
        found.add("deny.toml", "advisory-ignore", f"deny.toml: {e}")
        return
    for problem in advisory_problems(config, today):
        found.add("deny.toml", "advisory-ignore", f"deny.toml: {problem}")


def pin_problems(lock_text, url, names=PINNED):
    """What is wrong with how Cargo.lock pins each named crate from url.

    Cargo writes the rev a manifest asked for into the source's ?rev= query and
    the resolved commit after #, so a short or symbolic rev shows up in the
    query even though the fragment is always the full SHA. cargo-deny checks
    neither."""
    packages = load_lock(lock_text)
    problems = []
    for name in names:
        found = [p for p in packages if p.get("name") == name]
        if len(found) != 1:
            problems.append(f"{name}: {len(found)} entries in Cargo.lock, want 1")
            continue
        source = found[0].get("source", "")
        match = re.fullmatch(r"git\+(.+)\?rev=([^#]+)#([0-9a-f]+)", source)
        if not match:
            problems.append(f"{name}: source {source!r} is not git pinned with rev")
            continue
        where, rev, commit = match.groups()
        if where != url:
            problems.append(f"{name}: comes from {where}, not {url}")
        if not FULL_SHA.fullmatch(rev):
            problems.append(f"{name}: rev = {rev!r} is not a full 40-character commit SHA")
        elif rev != commit:
            problems.append(f"{name}: rev {rev} resolved to {commit}")
    return problems


def load_lock(lock_text):
    return tomllib.loads(lock_text).get("package", [])


CONSUMER_MAIN = """#![forbid(unsafe_code)]

fn main() {
    panic_exit::exit_on_panic();
    vigil_log::say!("pinned");
    if std::env::args_os().nth(1).is_some() {
        panic!("asked to");
    }
}
"""


def gate_pin(found, args):
    rev = args.rev or subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    url = args.url or f"file://{os.getcwd()}"
    deps = "".join(f'{name} = {{ git = "{url}", rev = "{rev}" }}\n' for name in PINNED)
    env = dict(os.environ, CARGO_NET_GIT_FETCH_WITH_CLI="true")
    with tempfile.TemporaryDirectory(prefix="pin-consumer-") as consumer:
        os.mkdir(f"{consumer}/src")
        with open(f"{consumer}/Cargo.toml", "w", encoding="utf-8") as f:
            f.write(f'[package]\nname = "pin-consumer"\nversion = "0.0.0"\nedition = "2024"\npublish = false\n\n[workspace]\n\n[dependencies]\n{deps}')
        with open(f"{consumer}/src/main.rs", "w", encoding="utf-8") as f:
            f.write(CONSUMER_MAIN)
        build = subprocess.run(["cargo", "build", "--quiet", "--message-format=json"], cwd=consumer, env=env, capture_output=True, text=True)
        if build.returncode != 0:
            found.add("pin", "pin", f"a consumer pinned to {rev} did not build: {build.stderr.strip()[-800:]}")
            return
        with open(f"{consumer}/Cargo.lock", encoding="utf-8") as f:
            for problem in pin_problems(f.read(), url):
                found.add("pin", "pin", f"pin: {problem}")
        binary = next(m["executable"] for m in map(json.loads, build.stdout.splitlines())
                      if m.get("reason") == "compiler-artifact" and m.get("executable"))
        calm = subprocess.run([binary], capture_output=True, text=True, timeout=30)
        if (calm.returncode, calm.stderr) != (0, "pinned\n"):
            found.add("pin", "pin", f"pin: the consumer exited {calm.returncode} with {calm.stderr!r}, want 0 and 'pinned'")
        hurt = subprocess.run([binary, "panic"], capture_output=True, text=True, timeout=30)
        if hurt.returncode != 101 or not re.fullmatch(r"pinned\npanic at src/main\.rs:\d+; exiting\n", hurt.stderr):
            found.add("pin", "pin", f"pin: the panicking consumer exited {hurt.returncode} with {hurt.stderr!r}, want 101 and its place")
    print(f"pin: vigil-log and panic-exit from {url} at rev {rev}")


def parse_baseline(text):
    entries = {}
    for line in text.splitlines():
        gate, path, rule, count = line.split("\t")
        entries[gate, path, rule] = int(count)
    return entries


GATES = {"fence": gate_fence, "advisories": gate_advisories, "canary": gate_canary, "pin": gate_pin}


def judge(gate, found, baseline, args):
    allowed = {key[1:]: count for key, count in baseline.items() if key[0] == gate and key[2] in COUNTED}
    failures = 0
    for key in sorted(set(found.counts) | set(allowed)):
        have, limit = found.counts[key], allowed.get(key, 0)
        if have == limit:
            continue
        counted = key[1] in COUNTED
        if args.update and counted and (have < limit or args.allow_growth):
            baseline[gate, *key] = have
            continue
        failures += 1
        if have > limit:
            print("\n".join(found.details[key]))
            if counted:
                print(f"FAIL {gate}: {key[0]} {key[1]}: {have} found, the baseline allows {limit}")
            else:
                print(f"FAIL {gate}: {key[0]} {key[1]}: never allowed")
        else:
            print(f"FAIL {gate}: {key[0]} {key[1]}: the baseline allows {limit} but only {have} remain; lower it with --update")
    if not failures:
        print(f"ok   {gate}")
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("gates", nargs="+", choices=[*GATES, "all"])
    parser.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), help="checkout to judge; a base-branch copy of this script judges a pull request this way")
    parser.add_argument("--update", action="store_true", help="lower the baseline to what is found now")
    parser.add_argument("--allow-growth", action="store_true", help="with --update, also record growth, which the pull request must justify")
    parser.add_argument("--url", help="pin: the git URL the consumer takes the crates from (default: this checkout as file://)")
    parser.add_argument("--rev", help="pin: the commit the consumer pins (default: HEAD)")
    args = parser.parse_args()
    os.chdir(args.root)
    baseline = parse_baseline(open(BASELINE, encoding="utf-8").read()) if os.path.exists(BASELINE) else {}
    failures = 0
    for gate in GATES if "all" in args.gates else args.gates:
        found = Findings()
        GATES[gate](found, args)
        failures += judge(gate, found, baseline, args)
    if args.update and not failures:
        rows = sorted((*key, count) for key, count in baseline.items() if count)
        with open(BASELINE, "w", encoding="utf-8") as f:
            f.writelines("\t".join(map(str, row)) + "\n" for row in rows)
        print(f"wrote {BASELINE}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
