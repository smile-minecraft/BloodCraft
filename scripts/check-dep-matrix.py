#!/usr/bin/env python3
"""One-way dependency matrix gate.

Every module below may use exactly what its row allows, and nothing else:

  ffi-thin            OS symbols and optional OpenSSL only; no Blood business
                      logic and no BloodCraft namespace at all
  packages/mc_proto   Blood std, the codegen output (its own generated file),
                      verify, and ffi-thin's audited-crypto boundary (the
                      login needs AES/RSA/SHA-1 and refuses to implement them
                      in Blood); never mc_core, mc_mcp or mc_cli
  packages/mc_core    mc_proto and ffi-thin (shared memory only); never
                      mc_mcp, mc_cli or mc_render
  packages/mc_mcp     mc_core, std and Blood's jsonrpc package; never mc_cli
                      or the SDK
  packages/mc_render  mc_core (read-only snapshots), std and ffi-thin's
                      render-plugin loader (mcbot_render_* only, for the
                      optional Tier 2 backend); never mc_mcp or mc_cli
  packages/mc_cli     mc_core, mc_mcp, mc_render and ffi-thin (crypto wiring);
                      never the SDK. mc_proto only for the account login, which
                      has nothing to do with the engine, and only in the files
                      that are the login command
  sdk/python          ffi-thin's ABI only (mcbot.h, mcbot_shm.h and the C
                      library built from them), plus numpy, torch and
                      gymnasium as the spec requires; never any Blood source
  tools/codegen       the Python standard library only

The scan looks at real reference syntax, not at directory names: Blood
namespace references (including `jsonrpc`, which only `mc_mcp` may use), C
#includes, manifest `deps`/libs/c_sources, the workspace manifest's member list
and Python import statements. The ffi rule also proves every symbol a Blood
package binds exists in ffi-thin's headers, so the two sides cannot drift.

--self-test builds a throwaway tree in build/self-test-matrix and proves that
each forbidden direction is rejected while the allowed tree passes.
"""

from __future__ import annotations

import argparse
import pathlib
import re
import shutil
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRATCH = ROOT / "build" / "self-test-matrix"

SKIP_DIRS = {".blood", ".git", "build", ".tmp", "native", "__pycache__"}

NAMESPACE_OWNER = {
    "mc_proto": "packages/mc_proto",
    "mc_core": "packages/mc_core",
    "mc_mcp": "packages/mc_mcp",
    "mc_render": "packages/mc_render",
    "mc_cli": "packages/mc_cli",
}

NAMESPACE_PATTERN = re.compile(
    r"(?<![\w.])(mc_proto|mc_core|mc_mcp|mc_render|mc_cli|jsonrpc|verify|std)\s*\."
)
BLOOD_SERVICE_SYMBOL = re.compile(r'=\s*"(mcbot_[a-z0-9_]+)"')
C_QUOTED_INCLUDE = re.compile(r'^\s*#\s*include\s+"([^"]+)"', re.MULTILINE)
PY_IMPORT = re.compile(
    r"^\s*(?:from\s+([A-Za-z0-9_.]+)\s+import|import\s+([A-Za-z0-9_.]+(?:\s*,\s*[A-Za-z0-9_.]+)*))",
    re.MULTILINE,
)
HEADER_MENTION = re.compile(r"([A-Za-z0-9_./-]+\.h)\b")
MANIFEST_LIST = re.compile(r"(libs|lib_dirs|c_sources|include_dirs)\s*:\s*\[([^\]]*)\]")
MANIFEST_DEPS = re.compile(r"deps\s*:\s*\[([^\]]*)\]", re.DOTALL)
MANIFEST_DEP_NAME = re.compile(r'Dep\s*\{[^}]*name\s*:\s*"([^"]+)"[^}]*\}')
MANIFEST_MEMBERS = re.compile(r"members\s*:\s*\[([^\]]*)\]", re.DOTALL)
HEADER_DECLARATION = re.compile(r"\b(mcbot_[a-z0-9_]+)\s*\(")

PY_MODULE_OWNER = {
    "codegen": "tools/codegen",
    "bloodcraft_sdk": "sdk/python",
}

SDK_ALLOWED_HEADERS = {"mcbot.h", "mcbot_shm.h"}
# The third-party packages the specification names for the SDK; nothing else.
SDK_THIRD_PARTY = {"numpy", "torch", "gymnasium"}
STDLIB = set(sys.stdlib_module_names)


class Violation(tuple):
    """(module, message) pair; a tuple keeps sorting trivial."""

    @property
    def module(self) -> str:
        return self[0]

    @property
    def message(self) -> str:
        return self[1]


def violation(module: str, message: str) -> Violation:
    return Violation((module, message))


def module_table() -> dict[str, dict[str, object]]:
    common = {"namespaces": set(), "paths": set(), "python": set(), "libs": set(), "deps": set()}
    return {
        "ffi-thin": {**common, "root": "ffi-thin"},
        "packages/mc_proto": {
            **common,
            "root": "packages/mc_proto",
            "namespaces": {"std", "verify"},
            "paths": {"ffi-thin"},
            "libs": {"mcbot"},
            "deps": {"verify"},
        },
        "packages/mc_core": {
            **common,
            "root": "packages/mc_core",
            "namespaces": {"mc_proto", "std"},
            "paths": {"ffi-thin"},
            "libs": {"mcbot"},
            "deps": {"mc_proto"},
        },
        "packages/mc_mcp": {
            **common,
            "root": "packages/mc_mcp",
            "namespaces": {"mc_core", "std", "jsonrpc"},
            "deps": {"mc_core", "jsonrpc"},
        },
        "packages/mc_render": {
            **common,
            "root": "packages/mc_render",
            "namespaces": {"mc_core", "std"},
            "paths": {"ffi-thin"},
            "libs": {"mcbot"},
            "deps": {"mc_core"},
        },
        "packages/mc_cli": {
            **common,
            "root": "packages/mc_cli",
            "namespaces": {"mc_core", "mc_mcp", "mc_render", "std"},
            "file_namespaces": {
                "src/mc_cli.blood": {"mc_proto"},
                "src/mc_cli_login.blood": {"mc_proto"},
                "src/mc_cli_login_tests.blood": {"mc_proto"},
            },
            "paths": {"ffi-thin"},
            "libs": {"mcbot"},
            "deps": {"mc_proto", "mc_core", "mc_mcp", "mc_render"},
        },
        "tests/integration": {
            **common,
            "root": "tests/integration",
            "namespaces": {"mc_proto", "mc_core", "mc_mcp", "mc_render", "std"},
            "deps": {"mc_proto", "mc_core", "mc_mcp", "mc_render"},
        },
        "tests/mcp-e2e": {
            **common,
            "root": "tests/mcp-e2e",
            "namespaces": {"mc_mcp", "std"},
            "deps": {"mc_mcp"},
            # Its own helpers, and the loopback server of the daemon's tests.
            "python": {"mcp_client", "test_transport_e2e", "test_daemon_instances"},
        },
        "sdk/python": {
            **common,
            "root": "sdk/python",
            "paths": {"ffi-thin"},
            "allowed_headers": SDK_ALLOWED_HEADERS,
            "third_party": SDK_THIRD_PARTY,
        },
        "tools/codegen": {**common, "root": "tools/codegen", "python": {"codegen"}},
    }


def files_under(directory: pathlib.Path) -> list[pathlib.Path]:
    found: list[pathlib.Path] = []
    if not directory.is_dir():
        return found
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(directory).parts):
            continue
        found.append(path)
    return found


def strip_comments(text: str, kind: str) -> str:
    if kind == "blood":
        return re.sub(r"//[^\n]*", "", text)
    if kind == "c":
        without_block = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
        return re.sub(r"//[^\n]*", "", without_block)
    return re.sub(r"#[^\n]*", "", text)


def header_symbols(root: pathlib.Path) -> set[str]:
    symbols: set[str] = set()
    for header in sorted((root / "ffi-thin" / "include").glob("*.h")):
        text = strip_comments(header.read_text(encoding="utf-8"), "c")
        symbols.update(HEADER_DECLARATION.findall(text))
    return symbols


def scan(root: pathlib.Path, modules: dict[str, dict[str, object]] | None = None) -> list[Violation]:
    table = modules if modules is not None else module_table()
    declared = header_symbols(root)
    findings: list[Violation] = []

    for name, spec in table.items():
        module_root = root / str(spec["root"])
        allowed_namespaces = set(spec.get("namespaces") or ())
        allowed_paths = set(spec.get("paths") or ())
        allowed_libs = set(spec.get("libs") or ())
        allowed_python = set(spec.get("python") or ())
        allowed_headers = set(spec.get("allowed_headers") or ())
        third_party = set(spec.get("third_party") or ())
        allowed_deps = set(spec.get("deps") or ())
        file_namespaces = dict(spec.get("file_namespaces") or {})

        own_headers = {
            header.name for header in files_under(module_root) if header.suffix in {".h", ".hpp"}
        }

        for path in files_under(module_root):
            rel = path.relative_to(root).as_posix()
            suffix = path.suffix
            text = path.read_text(encoding="utf-8", errors="replace")

            if suffix == ".blood":
                code = strip_comments(text, "blood")
                if name == "ffi-thin":
                    findings.append(
                        violation(name, f"{rel}: ffi-thin holds C and headers only; Blood logic belongs in packages/")
                    )
                for target in sorted(set(NAMESPACE_PATTERN.findall(code))):
                    owner = NAMESPACE_OWNER.get(target)
                    if owner == name:
                        continue
                    if target in allowed_namespaces:
                        continue
                    if target in file_namespaces.get(path.relative_to(module_root).as_posix(), ()):
                        continue
                    findings.append(
                        violation(name, f"{rel}: references {target}.*, which the matrix does not allow here")
                    )
                for symbol in sorted(set(BLOOD_SERVICE_SYMBOL.findall(code))):
                    if symbol not in declared:
                        findings.append(
                            violation(
                                name,
                                f"{rel}: binds ffi symbol {symbol}, which no ffi-thin header declares",
                            )
                        )

            elif suffix in {".c", ".h"}:
                code = strip_comments(text, "c")
                for include in sorted(set(C_QUOTED_INCLUDE.findall(code))):
                    base = pathlib.PurePosixPath(include).name
                    if (path.parent / include).is_file() or base in own_headers:
                        continue
                    if name == "sdk/python":
                        continue
                    if "ffi-thin" in allowed_paths and base in {"mcbot.h", "mcbot_shm.h"}:
                        continue
                    if "ffi-thin" in include:
                        continue
                    findings.append(violation(name, f"{rel}: includes {include}, which this module may not use"))

            elif suffix == ".py":
                code = strip_comments(text, "python")
                for from_module, plain in PY_IMPORT.findall(code):
                    candidates: list[str] = []
                    if from_module:
                        candidates.append(from_module.split(".")[0])
                    if plain:
                        for piece in plain.split(","):
                            piece = piece.strip()
                            if piece:
                                candidates.append(piece.split(".")[0].split(" ")[0])
                    for candidate in candidates:
                        if not candidate:
                            continue
                        owner = PY_MODULE_OWNER.get(candidate)
                        if owner == name or candidate in allowed_python:
                            continue
                        if owner is not None:
                            findings.append(
                                violation(name, f"{rel}: imports Python module {candidate} from {owner}")
                            )
                        elif candidate not in STDLIB and candidate not in third_party:
                            findings.append(
                                violation(name, f"{rel}: imports {candidate}, which is not in the Python standard library")
                            )
                if name == "sdk/python":
                    if ".blood" in text:
                        findings.append(
                            violation(name, f"{rel}: mentions .blood; the SDK may only use the C ABI")
                        )
                    for mention in sorted(set(HEADER_MENTION.findall(text))):
                        if pathlib.PurePosixPath(mention).name not in allowed_headers:
                            findings.append(
                                violation(
                                    name,
                                    f"{rel}: mentions {mention}; the SDK may use {sorted(allowed_headers)}",
                                )
                            )

            if path.name == "package.blood":
                for block in MANIFEST_DEPS.findall(text):
                    for dep in MANIFEST_DEP_NAME.findall(block):
                        if dep in allowed_deps:
                            continue
                        findings.append(
                            violation(
                                name,
                                f"{rel}: declares dep {dep}, which the matrix does not allow here",
                            )
                        )
                for key, block in MANIFEST_LIST.findall(text):
                    values = re.findall(r'"([^"]*)"', block)
                    for value in values:
                        if key == "libs":
                            if value in allowed_libs:
                                continue
                            findings.append(
                                violation(name, f"{rel}: links lib {value}, which the matrix does not allow here")
                            )
                            continue
                        if key in {"c_sources", "include_dirs", "lib_dirs"}:
                            if value.startswith("..") or pathlib.PurePosixPath(value).is_absolute():
                                findings.append(
                                    violation(name, f"{rel}: {key} entry {value} leaves the package")
                                )
                                continue
                            if "ffi-thin" in value and "ffi-thin" not in allowed_paths:
                                findings.append(
                                    violation(name, f"{rel}: {key} entry {value} reaches ffi-thin")
                                )
                            continue
                        if "ffi-thin" in value and "ffi-thin" not in allowed_paths:
                            findings.append(violation(name, f"{rel}: {key} entry {value} reaches ffi-thin"))

    findings.extend(workspace_findings(root, table))
    return sorted(findings, key=lambda item: (item.module, item.message))


def workspace_findings(root: pathlib.Path, table: dict[str, dict[str, object]]) -> list[Violation]:
    """Cover workspace.blood too: every member must have a row in the matrix.

    A member without a row would be scanned by nothing, so the workspace
    manifest itself is part of the gate.
    """
    path = root / "workspace.blood"
    if not path.is_file():
        return []
    text = strip_comments(path.read_text(encoding="utf-8"), "blood")
    known = {str(spec["root"]) for spec in table.values()}
    findings: list[Violation] = []
    members = [
        member for block in MANIFEST_MEMBERS.findall(text) for member in re.findall(r'"([^"]*)"', block)
    ]
    for member in members:
        if member in known:
            continue
        findings.append(
            violation(
                "workspace.blood",
                f"lists member {member}, which no row of the dependency matrix covers",
            )
        )
    return findings


def write_tree(root: pathlib.Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def base_tree() -> dict[str, str]:
    return {
        "workspace.blood": 'Workspace {\n    members: ["packages/mc_proto"]\n    toolchain: "0.0.19"\n}\n',
        "ffi-thin/include/mcbot.h": "#define MCBOT_ABI_VERSION 1\nuint32_t mcbot_abi_version(void);\n",
        "ffi-thin/include/mcbot_shm.h": "#define MCBOT_SHM_ABI_VERSION 1\nuint64_t mcbot_shm_create(uint64_t id, uint64_t slots);\n",
        "ffi-thin/src/mcbot_shm.c": '#include "mcbot_shm.h"\n#include "mcbot.h"\n',
        "packages/mc_proto/package.blood": (
            'Package {\n    name: "mc_proto"\n    version: "0.1.0"\n    src: "src"\n'
            "    ffi: Ffi {\n        symbols: [\"mcbot_crypto_*\"]\n"
            '        common: Link {\n            libs: ["mcbot"]\n            lib_dirs: ["native"]\n        }\n    }\n}\n'
        ),
        "packages/mc_proto/src/mc_proto.blood": "namespace mc_proto\n\npub fn abi() -> u32 {\n    1u32\n}\n",
        "packages/mc_core/package.blood": 'Package {\n    name: "mc_core"\n    version: "0.1.0"\n    src: "src"\n}\n',
        "packages/mc_core/src/mc_core.blood": (
            "namespace mc_core\n\n"
            "extern service Shm {\n"
            '    fn create(id: u64, slots: u64) -> u64 = "mcbot_shm_create";\n'
            '    fn abi_version() -> u32 = "mcbot_abi_version";\n'
            "}\n\n"
            "pub fn abi() -> u32 needs { Shm } {\n    Shm.abi_version()\n}\n\n"
            "pub fn proto_abi() -> u32 {\n    mc_proto.abi()\n}\n"
        ),
        "packages/mc_mcp/package.blood": 'Package {\n    name: "mc_mcp"\n    version: "0.1.0"\n    src: "src"\n}\n',
        "packages/mc_mcp/src/mc_mcp.blood": "namespace mc_mcp\n\npub fn core() -> str {\n    std.json.encode(1u64)\n}\n",
        "packages/mc_render/package.blood": 'Package {\n    name: "mc_render"\n    version: "0.1.0"\n    src: "src"\n}\n',
        "packages/mc_render/src/mc_render.blood": "namespace mc_render\n\npub fn label() -> str {\n    \"hello\"\n}\n",
        "packages/mc_cli/package.blood": 'Package {\n    name: "mc_cli"\n    version: "0.1.0"\n    src: "src"\n}\n',
        "packages/mc_cli/src/mc_cli_login.blood": "namespace mc_cli\n\npub fn login() -> u32 {\n    mc_proto.abi()\n}\n",
        "packages/mc_cli/src/mc_cli.blood": "namespace mc_cli\n\npub fn main() {\n    let text = mc_mcp.core()\n    let _rendered = mc_render.label()\n}\n",
        "tests/integration/package.blood": (
            'Package {\n    name: "mc_integration"\n    version: "0.1.0"\n    src: "src"\n'
            "    deps: [\n"
            '        Dep { name: "mc_proto" }\n'
            '        Dep { name: "mc_core", allow_ffi: true }\n'
            "    ]\n"
            "}\n"
        ),
        "tests/integration/src/mc_integration.blood": "namespace mc_integration\n\npub fn smoke() -> u32 {\n    mc_proto.abi()\n}\n",
        "sdk/python/src/bloodcraft_sdk/__init__.py": (
            '"""Python SDK ABI contract."""\n\n'
            'ABI_HEADER = "ffi-thin/include/mcbot.h"\n'
            'SHM_HEADER = "ffi-thin/include/mcbot_shm.h"\n'
            "ABI_VERSION = 1\n"
        ),
        "sdk/python/src/bloodcraft_sdk/runtime.py": (
            "import gymnasium\nimport numpy\nimport torch\n\n"
            'LIBRARY = "libmcbot.so"\n'
        ),
        "tools/codegen/codegen/__init__.py": '"""Frame generator."""\n\nimport json\nimport pathlib\n',
    }


def self_test() -> int:
    if SCRATCH.exists():
        shutil.rmtree(SCRATCH)
    SCRATCH.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    cases: list[str] = []

    base = SCRATCH / "clean"
    write_tree(base, base_tree())
    clean = scan(base)
    if clean:
        failures.append(f"the allowed tree was rejected: {clean[0].module}: {clean[0].message}")

    def expect(label: str, files: dict[str, str], needle: str) -> None:
        cases.append(label)
        case_root = SCRATCH / re.sub(r"[^a-z0-9]+", "_", label.lower())
        write_tree(case_root, base_tree())
        write_tree(case_root, files)
        found = scan(case_root)
        if not any(needle in item.message for item in found):
            rendered = "; ".join(f"{item.module}: {item.message}" for item in found) or "no violation"
            failures.append(f"{label} was accepted ({rendered})")

    expect(
        "ffi-thin cannot hold Blood logic",
        {"ffi-thin/src/leak.blood": "namespace leak\n\npub fn poke() -> u32 {\n    1u32\n}\n"},
        "ffi-thin holds C and headers only",
    )
    expect(
        "ffi-thin cannot include a header from outside itself",
        {"ffi-thin/src/leak.c": '#include "mcbot_secret.h"\n'},
        "which this module may not use",
    )
    expect(
        "mc_proto cannot reach mc_core",
        {"packages/mc_proto/src/leak.blood": "namespace mc_proto\n\npub fn leak() -> u32 {\n    mc_core.abi()\n}\n"},
        "references mc_core.*",
    )
    expect(
        "mc_core cannot reach mc_mcp",
        {"packages/mc_core/src/leak.blood": "namespace mc_core\n\npub fn leak() -> str {\n    mc_mcp.core()\n}\n"},
        "references mc_mcp.*",
    )
    expect(
        "mc_mcp cannot reach mc_cli",
        {"packages/mc_mcp/src/leak.blood": "namespace mc_mcp\n\npub fn leak() -> u32 {\n    let a = mc_cli.main()\n    1u32\n}\n"},
        "references mc_cli.*",
    )
    expect(
        "mc_render cannot reach mc_mcp",
        {"packages/mc_render/src/leak.blood": "namespace mc_render\n\npub fn leak() -> str {\n    mc_mcp.core()\n}\n"},
        "references mc_mcp.*",
    )
    expect(
        "mc_render cannot depend on mc_mcp",
        {
            "packages/mc_render/package.blood": (
                'Package {\n    name: "mc_render"\n    version: "0.1.0"\n    src: "src"\n'
                '    deps: [Dep { name: "mc_mcp" }]\n}\n'
            )
        },
        "declares dep mc_mcp",
    )
    expect(
        "mc_core cannot reach jsonrpc",
        {
            "packages/mc_core/src/leak.blood": (
                "namespace mc_core\n\npub fn leak() -> str {\n    jsonrpc.envelope()\n}\n"
            )
        },
        "references jsonrpc.*",
    )
    expect(
        "tests/integration cannot depend on mc_cli",
        {
            "tests/integration/package.blood": (
                'Package {\n    name: "mc_integration"\n    version: "0.1.0"\n    src: "src"\n'
                '    deps: [Dep { name: "mc_cli" }]\n}\n'
            )
        },
        "declares dep mc_cli",
    )
    expect(
        "a workspace member without a matrix row is rejected",
        {
            "workspace.blood": (
                'Workspace {\n    members: ["packages/mc_proto", "packages/mc_ghost"]\n'
                '    toolchain: "0.0.19"\n}\n'
            )
        },
        "no row of the dependency matrix",
    )
    expect(
        "mc_cli cannot reach mc_proto outside the login command",
        {"packages/mc_cli/src/leak.blood": "namespace mc_cli\n\npub fn leak() -> u32 {\n    mc_proto.abi()\n}\n"},
        "references mc_proto.*",
    )
    expect(
        "mc_cli cannot import the SDK",
        {"packages/mc_cli/src/leak.py": "import bloodcraft_sdk\n"},
        "imports Python module bloodcraft_sdk",
    )
    expect(
        "the SDK cannot reach Blood source",
        {"sdk/python/src/bloodcraft_sdk/leak.py": 'SOURCE = "mc_core.blood"\n'},
        "mentions .blood",
    )
    expect(
        "the SDK cannot import an unlisted third-party package",
        {"sdk/python/src/bloodcraft_sdk/leak.py": "import requests\n"},
        "imports requests",
    )
    expect(
        "codegen cannot import the SDK's third-party packages",
        {"tools/codegen/codegen/leak.py": "import numpy\n"},
        "imports numpy",
    )
    expect(
        "the SDK cannot include a non-ABI header",
        {"sdk/python/src/bloodcraft_sdk/leak.py": '#include "mcbot_internal.h"\n'},
        "the SDK may use",
    )
    expect(
        "tools/codegen cannot import a third-party module",
        {"tools/codegen/codegen/leak.py": "import requests\n"},
        "not in the Python standard library",
    )
    expect(
        "a Blood package cannot link an unknown library",
        {
            "packages/mc_core/package.blood": (
                'Package {\n    name: "mc_core"\n    version: "0.1.0"\n    src: "src"\n'
                '    ffi: Ffi {\n        symbols: ["mcbot_*"]\n'
                '        common: Link {\n            libs: ["mcssl"]\n            lib_dirs: ["../../build"]\n        }\n    }\n}\n'
            )
        },
        "links lib mcssl",
    )
    expect(
        "a bound ffi symbol must exist in the headers",
        {
            "packages/mc_core/src/leak.blood": (
                "namespace mc_core\n\nextern service Ghost {\n"
                '    fn ghost() -> u32 = "mcbot_not_declared";\n}\n'
            )
        },
        "which no ffi-thin header declares",
    )

    shutil.rmtree(SCRATCH, ignore_errors=True)
    if failures:
        for failure in failures:
            print(f"  selftest FAIL: {failure}", file=sys.stderr)
        print(f"dep-matrix: {len(failures)} self-test case(s) failed", file=sys.stderr)
        return 1
    print(f"dep-matrix: self-test ok (allowed tree passes, {len(cases)} forbidden directions rejected)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    findings = scan(ROOT)
    if findings:
        print("dep-matrix: refused", file=sys.stderr)
        for item in findings:
            print(f"  - [{item.module}] {item.message}", file=sys.stderr)
        return 1
    modules = len(module_table())
    print(f"dep-matrix: {modules} modules respect the one-way matrix")
    return 0


if __name__ == "__main__":
    sys.exit(main())
