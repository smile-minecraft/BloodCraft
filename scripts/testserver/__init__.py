"""Local vanilla Minecraft Java test server tooling (Python standard library only).

Modules:
  config    environment/flag resolution, path safety, server.properties rendering
  fetch     Mojang manifest lookup, sha1-verified server jar download
  identity  pid record identity (process start time + command line) checks
  lifecycle background start/stop/status, console pipe, readiness and logs
  cli       argparse front end used by mcserver.py
"""

__all__ = ["cli", "config", "fetch", "identity", "lifecycle"]
