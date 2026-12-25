#!/usr/bin/env python3
"""Run the image smoke scripts on this host, without Docker.

The four scripts under `docker/` are what the two images execute at build time,
so they are the acceptance path for the containers. A script that only ever runs
inside a `docker build` is a script nobody has checked: the `consume_ready`
comparison that made both image builds fail is exactly that class of bug, and no
gate in this repository saw it because nothing ran the script on the host.

This harness runs all four against the artifacts `make package` produced:

    docker/smoke-cli.sh      <dist>/bloodcraft
    docker/smoke-wheel.py    the wheel installed in a throwaway venv
    docker/smoke-engine.py   <dist>/lib/libmcbot_engine.<ext>
    docker/smoke-render.sh   <dist>/bloodcraft [icd dir]

Each is reported separately, so a partial run never reads as a pass. The wheel
step installs into a scratch venv with `PYTHONPATH` and `$BLOODCRAFT_LIBRARY`
removed, which is the same isolation the image gives it, and it asserts that the
library it loaded came from inside the package rather than from the checkout.

What this does *not* prove: that an image builds, that the base image has the
packages the Dockerfile installs, or that the Vulkan device exists. It proves the
scripts themselves are correct, which is the part that broke.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import platform
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
DOCKER = ROOT / "docker"


def library_suffix() -> str:
    if sys.platform == "darwin":
        return ".dylib"
    if sys.platform.startswith("win"):
        return ".dll"
    return ".so"


# `make verify` exports PYTHONPATH (it points at sdk/python/src for the
# checkout's own tests). An image has no such variable, and leaving it in would
# let the checkout shadow the installed wheel, so the harness removes it: the
# scripts here must behave exactly as they do inside a container.
INHERITED_EXPORTS = ("PYTHONPATH", "BLOODCRAFT_LIBRARY")


def clean_environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in INHERITED_EXPORTS}


def run(label: str, command: list[str], env: dict[str, str] | None = None) -> bool:
    """Run one smoke script and print a single, stable result line."""
    merged = clean_environment()
    if env:
        merged.update(env)
    result = subprocess.run(command, capture_output=True, text=True, env=merged, timeout=300, check=False)
    output = (result.stdout + result.stderr).strip()
    if result.returncode == 0:
        last = output.splitlines()[-1] if output else ""
        print(f"image-smoke: ok   {label} - {last}")
        return True
    print(f"image-smoke: FAIL {label} (exit {result.returncode})", file=sys.stderr)
    for line in output.splitlines()[-12:]:
        print(f"    {line}", file=sys.stderr)
    return False


def install_wheel(wheel: pathlib.Path, venv: pathlib.Path) -> pathlib.Path | None:
    """Create a scratch venv and install the wheel into it with no index."""
    if not wheel.is_file():
        print(f"image-smoke: FAIL wheel - {wheel} is missing", file=sys.stderr)
        return None
    interpreter = shutil.which(sys.executable) or sys.executable
    created = subprocess.run(
        [interpreter, "-m", "venv", str(venv)], capture_output=True, text=True, check=False
    )
    if created.returncode != 0:
        print(f"image-smoke: FAIL wheel - cannot create a venv: {created.stderr.strip()}", file=sys.stderr)
        return None
    python = venv / "bin" / "python"
    if os.name == "nt":  # pragma: no cover - the repository is macOS/Linux only
        python = venv / "Scripts" / "python.exe"
    environment = clean_environment()
    installed = subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--quiet",
            "--no-index",
            "--no-deps",
            "--disable-pip-version-check",
            str(wheel),
        ],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )
    if installed.returncode != 0:
        print(f"image-smoke: FAIL wheel - pip refused: {installed.stderr.strip()[-400:]}", file=sys.stderr)
        return None
    return python


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dist", required=True, type=pathlib.Path, help="the artifacts directory")
    parser.add_argument(
        "--venv-root",
        type=pathlib.Path,
        default=ROOT / "build" / "image-smoke-venv",
        help="where the throwaway venv is created",
    )
    parser.add_argument(
        "--require-vulkan",
        action="store_true",
        help="fail when no Vulkan ICD is present (the render image sets this)",
    )
    args = parser.parse_args(argv)

    dist = args.dist.resolve()
    binary = dist / "bloodcraft"
    engine = dist / "lib" / ("libmcbot_engine" + library_suffix())
    wheels = sorted(dist.glob("*.whl"))

    print(f"image-smoke: host {platform.system()} {platform.machine()}, artifacts {dist}")

    if not report("artifacts", binary.is_file() and engine.is_file() and len(wheels) == 1):
        return 1

    failures = 0

    # 1. The CLI: --version, --self-check (a real channel round trip) and a PNG.
    if not (DOCKER / "smoke-cli.sh").is_file():
        print("image-smoke: FAIL cli - docker/smoke-cli.sh is missing", file=sys.stderr)
        failures += 1
    elif not run("cli", ["/bin/sh", str(DOCKER / "smoke-cli.sh"), str(binary)]):
        failures += 1

    # 2. The wheel: installed into a scratch venv, which is the image's shape.
    shutil.rmtree(args.venv_root, ignore_errors=True)
    args.venv_root.mkdir(parents=True, exist_ok=True)
    python = install_wheel(wheels[0], args.venv_root / "venv")
    if python is None:
        failures += 1
    elif not run("wheel", [str(python), str(DOCKER / "smoke-wheel.py")]):
        failures += 1

    # 3. The Blood engine library: three exports answered by compiled Blood.
    if not run("engine", [sys.executable, str(DOCKER / "smoke-engine.py"), "--engine", str(engine)]):
        failures += 1

    # 4. The render script's PNG claim, plus the Vulkan and plugin claims when present.
    plugin = dist / "plugins" / ("libbloodcraft_render" + library_suffix())
    render_cmd = ["/bin/sh", str(DOCKER / "smoke-render.sh"), str(binary)]
    if plugin.is_file():
        render_cmd.extend(["/usr/share/vulkan/icd.d", str(plugin)])
    environment = {"BLOODCRAFT_REQUIRE_VULKAN": "1"} if args.require_vulkan else None
    if not run("render", render_cmd, env=environment):
        failures += 1

    shutil.rmtree(args.venv_root, ignore_errors=True)
    if failures:
        print(f"image-smoke: {failures} script(s) failed", file=sys.stderr)
        return 1
    print("image-smoke: all four image smoke scripts pass on this host")
    return 0


def report(what: str, ok: bool) -> bool:
    if ok:
        print(f"image-smoke: ok   {what} present")
        return True
    print(f"image-smoke: FAIL {what} incomplete in dist/", file=sys.stderr)
    return False


if __name__ == "__main__":
    sys.exit(main())
