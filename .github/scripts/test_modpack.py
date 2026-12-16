#!/usr/bin/env python3

"""Install a modpack onto a dedicated server with unsup and check that the server loads a world.

Usage:
    python test_modpack.py java-version <pack>
    python test_modpack.py run <pack> [--timeout SECONDS]

The pack is served from the local checkout of public/, so the files under test are the ones in
the working tree, not the ones deployed to modpacks.shakster.com.
"""

import argparse
import hashlib
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PUBLIC_DIR = REPO_ROOT / "public"
WORK_DIR = REPO_ROOT / ".server-test"

UNSUP_VERSION = "1.3.0"
UNSUP_MODRINTH_VERSIONS = "https://api.modrinth.com/v2/project/unsup/version"
FABRIC_INSTALLER_META = "https://meta.fabricmc.net/v2/versions/installer"
MOJANG_MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
NEOFORGE_MAVEN = "https://maven.neoforged.net/releases/net/neoforged/neoforge"
FORGE_MAVEN = "https://maven.minecraftforge.net/net/minecraftforge/forge"

USER_AGENT = "minecraft-modpacks-server-test"

HTTP_PORT = 8765
DONE_RE = re.compile(r'Done \([\d.,]+s\)! For help, type "help"')
UNSUP_ERROR_PATTERNS = ("Error while updating", "/ERROR]")


def open_url(url: str, timeout: int):
    # Modrinth rejects requests without a descriptive User-Agent.
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=timeout)


def fetch_json(url: str):
    with open_url(url, timeout=60) as resp:
        return json.load(resp)


def download(url: str, dest: Path) -> None:
    print(f"Downloading {url}", flush=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open_url(url, timeout=300) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out)


def read_pack(pack: str) -> dict:
    pack_toml = PUBLIC_DIR / "modpacks" / pack / "pack.toml"
    with open(pack_toml, "rb") as f:
        return tomllib.load(f)


def java_version(mc_version: str) -> int:
    manifest = fetch_json(MOJANG_MANIFEST)
    entry = next((v for v in manifest["versions"] if v["id"] == mc_version), None)
    if entry is None:
        sys.exit(f"Minecraft version {mc_version} not found in Mojang's version manifest")
    return fetch_json(entry["url"])["javaVersion"]["majorVersion"]


class PackRequestHandler(http.server.SimpleHTTPRequestHandler):
    # unsup reuses pooled connections; HTTP/1.0 closes them and requests fail with "received no bytes".
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(PUBLIC_DIR), **kwargs)

    def log_message(self, format, *args):
        pass


class PackServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


def start_pack_server() -> PackServer:
    server = PackServer(("127.0.0.1", HTTP_PORT), PackRequestHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def write_unsup_ini(server_dir: Path, pack: str) -> None:
    original = (PUBLIC_DIR / "modpacks" / pack / "unsup.ini").read_text()
    source = f"http://127.0.0.1:{HTTP_PORT}/modpacks/{pack}/pack.toml"
    lines = [line for line in original.splitlines() if not re.match(r"\s*(source|behavior|force_env|no_gui)\s*=", line)]
    # Top-level keys must come before any [section] header.
    first_section = next((i for i, line in enumerate(lines) if line.strip().startswith("[")), len(lines))
    overrides = [f"source={source}", "behavior=auto", "force_env=server", "no_gui=true"]
    (server_dir / "unsup.ini").write_text("\n".join(lines[:first_section] + overrides + lines[first_section:]) + "\n")


def download_unsup() -> Path:
    """Download the pinned unsup release from Modrinth and check its SHA-512 hash."""
    unsup_jar = WORK_DIR / f"unsup-{UNSUP_VERSION}.jar"
    version = next((v for v in fetch_json(UNSUP_MODRINTH_VERSIONS) if v["version_number"] == UNSUP_VERSION), None)
    if version is None:
        sys.exit(f"unsup {UNSUP_VERSION} not found on Modrinth")
    file = next(f for f in version["files"] if f["primary"])
    expected = file["hashes"]["sha512"]
    if not unsup_jar.exists() or hashlib.sha512(unsup_jar.read_bytes()).hexdigest() != expected:
        download(file["url"], unsup_jar)
        if hashlib.sha512(unsup_jar.read_bytes()).hexdigest() != expected:
            unsup_jar.unlink()
            sys.exit(f"SHA-512 of {file['filename']} does not match Modrinth's")
    return unsup_jar


def run_unsup(server_dir: Path) -> None:
    unsup_jar = download_unsup()
    print("::group::unsup", flush=True)
    result = subprocess.run(["java", "-jar", str(unsup_jar), "server"], cwd=server_dir)
    print("::endgroup::", flush=True)
    if result.returncode != 0:
        sys.exit(f"unsup exited with code {result.returncode}")
    # unsup logs update failures and carries on with exit code 0, so check its log as well.
    unsup_log = (server_dir / "unsup.log").read_text(errors="replace")
    errors = [line for line in unsup_log.splitlines() if any(p in line for p in UNSUP_ERROR_PATTERNS)]
    if errors:
        print("\n".join(errors))
        sys.exit("unsup reported errors while installing the pack")
    if not (server_dir / "mods").is_dir():
        sys.exit("unsup finished but no mods/ directory was created")


def install_fabric(server_dir: Path, mc: str, loader: str) -> list[str]:
    installer = next(i["version"] for i in fetch_json(FABRIC_INSTALLER_META) if i["stable"])
    jar = server_dir / "fabric-server-launch.jar"
    download(f"https://meta.fabricmc.net/v2/versions/loader/{mc}/{loader}/{installer}/server/jar", jar)
    return [jar.name]


def run_installer(server_dir: Path, url: str, name: str) -> None:
    installer = server_dir / "installer.jar"
    download(url, installer)
    print(f"::group::{name} installer", flush=True)
    result = subprocess.run(["java", "-jar", installer.name, "--installServer"], cwd=server_dir)
    print("::endgroup::", flush=True)
    if result.returncode != 0:
        sys.exit(f"{name} installer exited with code {result.returncode}")
    installer.unlink()
    (server_dir / "installer.jar.log").unlink(missing_ok=True)


def args_file_launch(server_dir: Path, libraries_path: str) -> list[str] | None:
    """Launch args for installers that write a JVM args file (NeoForge, Forge 1.17+)."""
    args_file = f"{libraries_path}/{'win_args.txt' if os.name == 'nt' else 'unix_args.txt'}"
    return [f"@{args_file}"] if (server_dir / args_file).is_file() else None


def install_neoforge(server_dir: Path, version: str) -> list[str]:
    run_installer(server_dir, f"{NEOFORGE_MAVEN}/{version}/neoforge-{version}-installer.jar", "NeoForge")
    launch = args_file_launch(server_dir, f"libraries/net/neoforged/neoforge/{version}")
    if launch is None:
        sys.exit("NeoForge installer did not write a JVM args file")
    return launch


def install_forge(server_dir: Path, mc: str, forge: str) -> list[str]:
    version = f"{mc}-{forge}"
    run_installer(server_dir, f"{FORGE_MAVEN}/{version}/forge-{version}-installer.jar", "Forge")
    launch = args_file_launch(server_dir, f"libraries/net/minecraftforge/forge/{version}")
    if launch is not None:
        return launch
    # Forge 1.16 and older write a runnable server jar instead of an args file.
    for pattern in (f"forge-{version}-shim.jar", f"forge-{version}.jar", f"forge-{version}-universal.jar", f"forge-{version}*.jar"):
        jars = sorted(server_dir.glob(pattern))
        if jars:
            return ["-jar", jars[0].name]
    sys.exit("Could not find how to launch the server the Forge installer set up")


def run_server(server_dir: Path, launch_args: list[str], timeout: int) -> None:
    (server_dir / "eula.txt").write_text("eula=true\n")
    props = server_dir / "server.properties"
    if not props.exists():
        props.write_text("online-mode=false\nserver-port=25565\nsync-chunk-writes=false\n")

    cmd = ["java", "-Xms2G", "-Xmx8G", *launch_args, "nogui"]
    print(f"Starting server: {' '.join(cmd)}", flush=True)
    proc = subprocess.Popen(
        cmd, cwd=server_dir, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        errors="replace",
    )

    done = threading.Event()

    def pump() -> None:
        for line in proc.stdout:
            sys.stdout.write(line)
            if DONE_RE.search(line) and not done.is_set():
                done.set()
                proc.stdin.write("stop\n")
                proc.stdin.flush()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()

    deadline = time.monotonic() + timeout
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(1)

    if proc.poll() is None:
        if done.is_set():
            print("Server loaded but did not stop within the timeout; killing it", flush=True)
        proc.kill()
        proc.wait()
    reader.join(timeout=10)

    if not done.is_set():
        crash_dir = server_dir / "crash-reports"
        for report in sorted(crash_dir.glob("*.txt")) if crash_dir.is_dir() else []:
            print(f"::group::{report.name}\n{report.read_text(errors='replace')}\n::endgroup::")
        reason = "timed out" if time.monotonic() >= deadline else f"exited with code {proc.returncode}"
        sys.exit(f"Server never finished loading the world ({reason})")
    print("Server loaded the world and shut down", flush=True)


def cmd_java_version(args) -> None:
    print(java_version(read_pack(args.pack)["versions"]["minecraft"]))


def cmd_run(args) -> None:
    versions = read_pack(args.pack)["versions"]
    mc = versions["minecraft"]
    server_dir = WORK_DIR / args.pack
    if server_dir.exists():
        shutil.rmtree(server_dir)
    server_dir.mkdir(parents=True)

    print(f"==> Testing {args.pack} (Minecraft {mc}, {', '.join(f'{k} {v}' for k, v in versions.items() if k != 'minecraft')})")

    if "fabric" in versions:
        launch_args = ["-jar", *install_fabric(server_dir, mc, versions["fabric"])]
    elif "neoforge" in versions:
        launch_args = install_neoforge(server_dir, versions["neoforge"])
    elif "forge" in versions:
        launch_args = install_forge(server_dir, mc, versions["forge"])
    else:
        sys.exit(f"Unsupported loader in pack.toml [versions]: {sorted(versions)}")

    write_unsup_ini(server_dir, args.pack)
    pack_server = start_pack_server()
    try:
        run_unsup(server_dir)
    finally:
        pack_server.shutdown()

    run_server(server_dir, launch_args, args.timeout)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(required=True)

    p = sub.add_parser("java-version", help="print the Java major version the pack's Minecraft version needs")
    p.add_argument("pack")
    p.set_defaults(func=cmd_java_version)

    p = sub.add_parser("run", help="install the pack on a server and check it loads a world")
    p.add_argument("pack")
    p.add_argument("--timeout", type=int, default=900, help="seconds to wait for the world to load")
    p.set_defaults(func=cmd_run)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
