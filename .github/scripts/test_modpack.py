#!/usr/bin/env python3

"""Test modpacks by installing them with unsup.

Usage:
    python test_modpack.py matrix [--changed-since COMMIT]
    python test_modpack.py check-shaders
    python test_modpack.py server <pack> [--timeout SECONDS] [--soak SECONDS] [--max-lag-warnings N]
    python test_modpack.py install-client <pack> <game-dir>
    python test_modpack.py client-watchdog <game-dir> [--exit-grace SECONDS]
    python test_modpack.py check-client <game-dir>

`matrix` prints a JSON list of packs with their Minecraft version, loader and Java version, for a
GitHub Actions matrix. With --changed-since, it lists only the packs whose files changed since that
commit, or every pack if the test itself changed or the changes can't be worked out.

`check-shaders` checks that the shader pack selected in every pack's config/iris.properties, and the
shader packs that shaderpacks/*.txt hold settings for, are versions the pack installs.

`server` installs a pack onto a dedicated server and checks that it loads a world, generates
terrain, runs and shuts down cleanly.

`install-client` installs a pack's client files into a game directory, for mc-runtime-test to
launch. `client-watchdog` runs alongside the client and, once the test has passed, kills a game
that doesn't exit by itself, after saving a thread dump. `check-client` then decides from the game
log whether the client test passed. Both only work on Linux.

The pack is served from the local checkout of public/, so the files under test are the ones in
the working tree, not the ones deployed to modpacks.shakster.com.

Set the TEST_EXCLUDED_MODS environment variable to leave mods out of the server and client tests,
for example mods that need credentials to start. It takes packwiz names (mods/<name>.pw.toml),
separated by commas or whitespace, and applies to every pack that has them.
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
# Replies to "forceload add" for success and for chunks that were already forceloaded.
FORCELOAD_RE = re.compile(r"to be force loaded|already marked|No chunks were marked")
FORCELOAD_FROM, FORCELOAD_TO = -64, 63  # block coordinates: 8x8 chunks around the origin
FORCELOAD_REGIONS = ("r.-1.-1.mca", "r.-1.0.mca", "r.0.-1.mca", "r.0.0.mca")
SHUTDOWN_TIMEOUT = 120

# mc-runtime-test's test mod logs this once the player has loaded into the world and ticked.
CLIENT_PASSED_LINE = "Successfully finished."
# Written to the game directory when the watchdog had to kill a game that didn't exit.
CLIENT_KILLED_MARKER = ".client-test-killed"

# options.txt keys that mc-runtime-test appends for the client test.
CLIENT_TEST_OPTIONS = ("onboardAccessibility", "pauseOnLostFocus")

# Changing any of these reruns the test for every pack.
TEST_FILES = (".github/scripts/test_modpack.py", ".github/workflows/test-modpacks.yml")
EXCLUDED_MODS_ENV = "TEST_EXCLUDED_MODS"
# EuphoriaPatcher-<version>-<Complementary version>-<loader>.jar
EUPHORIA_JAR_RE = re.compile(r"EuphoriaPatcher-(?P<version>.+)-(?P<complementary>r[\d.]+)-\w+\.jar")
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


def write_unsup_ini(game_dir: Path, pack: str, env: str) -> None:
    original = (PUBLIC_DIR / "modpacks" / pack / "unsup.ini").read_text()
    source = f"http://127.0.0.1:{HTTP_PORT}/modpacks/{pack}/pack.toml"
    lines = [line for line in original.splitlines() if not re.match(r"\s*(source|behavior|force_env|no_gui)\s*=", line)]
    # Top-level keys must come before any [section] header.
    first_section = next((i for i, line in enumerate(lines) if line.strip().startswith("[")), len(lines))
    overrides = [f"source={source}", "behavior=auto", f"force_env={env}", "no_gui=true"]
    (game_dir / "unsup.ini").write_text("\n".join(lines[:first_section] + overrides + lines[first_section:]) + "\n")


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


def remove_excluded_mods(game_dir: Path, pack: str) -> None:
    """Delete the installed jars of the mods named in TEST_EXCLUDED_MODS."""
    for name in re.split(r"[,\s]+", os.environ.get(EXCLUDED_MODS_ENV, "")):
        if not name:
            continue
        metafile = PUBLIC_DIR / "modpacks" / pack / "mods" / f"{name}.pw.toml"
        if not metafile.is_file():
            print(f"Excluded mod {name} is not in {pack}", flush=True)
            continue
        with open(metafile, "rb") as f:
            jar = game_dir / "mods" / tomllib.load(f)["filename"]
        if jar.is_file():
            jar.unlink()
            print(f"Removed excluded mod {name} ({jar.name})", flush=True)
        else:
            print(f"Excluded mod {name} was not installed on this side", flush=True)


def install_pack(game_dir: Path, pack: str, env: str) -> None:
    """Install the pack's files for env ("server" or "client") into game_dir with unsup."""
    unsup_jar = download_unsup()
    write_unsup_ini(game_dir, pack, env)
    pack_server = start_pack_server()
    try:
        print(f"::group::unsup ({env})", flush=True)
        result = subprocess.run(["java", "-jar", str(unsup_jar), env], cwd=game_dir)
        print("::endgroup::", flush=True)
    finally:
        pack_server.shutdown()
    if result.returncode != 0:
        sys.exit(f"unsup exited with code {result.returncode}")
    # unsup logs update failures and carries on with exit code 0, so check its log as well.
    unsup_log = (game_dir / "unsup.log").read_text(errors="replace")
    errors = [line for line in unsup_log.splitlines() if any(p in line for p in UNSUP_ERROR_PATTERNS)]
    if errors:
        print("\n".join(errors))
        sys.exit("unsup reported errors while installing the pack")
    if not (game_dir / "mods").is_dir():
        sys.exit("unsup finished but no mods/ directory was created")
    remove_excluded_mods(game_dir, pack)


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


class ServerProcess:
    """A running server whose output is echoed and watched for specific lines."""

    def __init__(self, cmd: list[str], cwd: Path):
        self.proc = subprocess.Popen(
            cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            errors="replace",
        )
        self.done = threading.Event()
        self.forceloaded = threading.Event()
        self.stopping = threading.Event()
        self.lag_warnings = 0
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.reader.start()

    def _pump(self) -> None:
        for line in self.proc.stdout:
            sys.stdout.write(line)
            if DONE_RE.search(line):
                self.done.set()
            elif FORCELOAD_RE.search(line):
                self.forceloaded.set()
            elif "Can't keep up!" in line:
                self.lag_warnings += 1
            elif "Stopping server" in line:
                self.stopping.set()
        sys.stdout.flush()

    def send(self, command: str) -> None:
        print(f"> {command}", flush=True)
        self.proc.stdin.write(command + "\n")
        self.proc.stdin.flush()

    def alive(self) -> bool:
        return self.proc.poll() is None

    def wait_for(self, event: threading.Event, timeout: float) -> bool:
        """Wait for an event while the server is running. Returns False on timeout or server exit."""
        deadline = time.monotonic() + timeout
        while not event.is_set() and self.alive() and time.monotonic() < deadline:
            event.wait(1)
        return event.is_set()

    def kill(self) -> None:
        if self.alive():
            self.proc.kill()
            self.proc.wait()
        self.reader.join(timeout=10)


def print_crash_reports(server_dir: Path) -> bool:
    crash_dir = server_dir / "crash-reports"
    reports = sorted(crash_dir.glob("*.txt")) if crash_dir.is_dir() else []
    for report in reports:
        print(f"::group::{report.name}\n{report.read_text(errors='replace')}\n::endgroup::")
    return bool(reports)


def missing_region_files(server_dir: Path) -> list[str]:
    # The forceloaded area covers chunks -4..3 on both axes, which spans these four region files.
    # Where the overworld's region folder lives differs between versions, so search the whole world folder.
    found = {path.name for path in (server_dir / "world").rglob("r.*.mca")}
    return [name for name in FORCELOAD_REGIONS if name not in found]


def run_server(server_dir: Path, launch_args: list[str], args) -> None:
    (server_dir / "eula.txt").write_text("eula=true\n")
    props = server_dir / "server.properties"
    if not props.exists():
        props.write_text("online-mode=false\nserver-port=25565\nsync-chunk-writes=false\n")

    cmd = ["java", "-Xms2G", "-Xmx8G", *launch_args, "nogui"]
    print(f"Starting server: {' '.join(cmd)}", flush=True)
    server = ServerProcess(cmd, server_dir)
    try:
        check_server(server, server_dir, args)
    finally:
        server.kill()


def check_server(server: ServerProcess, server_dir: Path, args) -> None:
    def fail(message: str) -> None:
        print_crash_reports(server_dir)
        if not server.alive():
            message += f" (server exited with code {server.proc.returncode})"
        sys.exit(message)

    if not server.wait_for(server.done, args.timeout):
        fail("Server never finished loading the world")
    print("==> World loaded", flush=True)

    server.send(f"forceload add {FORCELOAD_FROM} {FORCELOAD_FROM} {FORCELOAD_TO} {FORCELOAD_TO}")
    if not server.wait_for(server.forceloaded, 300):
        fail("Server did not confirm the forceload command")

    print(f"==> Letting the server run for {args.soak}s", flush=True)
    lag_before = server.lag_warnings
    deadline = time.monotonic() + args.soak
    while server.alive() and time.monotonic() < deadline:
        if print_crash_reports(server_dir):
            fail("Server wrote a crash report while running")
        time.sleep(1)
    if not server.alive():
        fail("Server stopped by itself while running")
    lag = server.lag_warnings - lag_before
    if lag > args.max_lag_warnings:
        fail(f"Server fell behind {lag} times while running (limit {args.max_lag_warnings})")

    server.send("stop")
    if not server.wait_for(server.stopping, 60):
        fail("Server did not start shutting down after stop")
    try:
        server.proc.wait(timeout=SHUTDOWN_TIMEOUT)
    except subprocess.TimeoutExpired:
        fail(f"Server did not exit within {SHUTDOWN_TIMEOUT}s of stopping")
    server.reader.join(timeout=10)
    if server.proc.returncode != 0:
        fail("Server did not shut down cleanly")
    if print_crash_reports(server_dir):
        fail("Server wrote a crash report")

    missing = missing_region_files(server_dir)
    if missing:
        fail(f"Forceloaded terrain was not saved; missing region files: {', '.join(missing)}")
    print(f"==> Server loaded the world, generated terrain, ran for {args.soak}s and shut down cleanly", flush=True)


def pack_loader(versions: dict) -> str:
    for loader in ("fabric", "neoforge", "forge"):
        if loader in versions:
            return loader
    sys.exit(f"Unsupported loader in pack.toml [versions]: {sorted(versions)}")


def headlessmc_build(loader: str, mc: str, version: str) -> str:
    """The build name HeadlessMC uses for a loader version in `version install <loader> <mc> <build>`.

    Fabric and Forge builds are the loader version. NeoForge builds drop the Minecraft version from
    the start (21.1.236 on 1.21.1 is build 236), following HeadlessMC's NeoForgeVersionService.
    """
    if loader != "neoforge":
        return version
    if version.startswith(mc):
        return version[len(mc) + 1:]
    if ("1." + version).startswith(mc):
        return version[len(mc) - 1:]
    return version


def changed_packs(packs: list[str], since: str) -> list[str]:
    """The packs with files changed between `since` and HEAD. All packs if that can't be worked out."""
    if not since or set(since) == {"0"}:  # manual run, or a push that created the branch
        print("No base commit; testing every pack", file=sys.stderr)
        return packs
    result = subprocess.run(
        ["git", "diff", "--name-only", since, "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"Could not diff against {since}; testing every pack\n{result.stderr}", file=sys.stderr)
        return packs
    changed = result.stdout.splitlines()
    if any(path in TEST_FILES for path in changed):
        print("The test itself changed; testing every pack", file=sys.stderr)
        return packs
    return [pack for pack in packs if any(path.startswith(f"public/modpacks/{pack}/") for path in changed)]


def cmd_matrix(args) -> None:
    packs = sorted(p.parent.name for p in (PUBLIC_DIR / "modpacks").glob("*/pack.toml"))
    if args.changed_since is not None:
        packs = changed_packs(packs, args.changed_since)
    matrix = []
    for pack in packs:
        versions = read_pack(pack)["versions"]
        mc = versions["minecraft"]
        loader = pack_loader(versions)
        matrix.append({
            "pack": pack,
            "minecraft": mc,
            "loader": loader,
            "loader_version": versions[loader],
            "headlessmc_build": headlessmc_build(loader, mc, versions[loader]),
            "java": java_version(mc),
        })
    print(json.dumps(matrix))


def metafile_filenames(directory: Path) -> list[str]:
    """The names of the files that a directory's packwiz metafiles install."""
    return [tomllib.loads(p.read_text(encoding="utf-8"))["filename"] for p in sorted(directory.glob("*.pw.toml"))]


def available_shader_packs(pack_dir: Path) -> set[str]:
    """The shader packs in the game's shaderpacks folder once the pack is installed and launched."""
    shader_dir = pack_dir / "shaderpacks"
    available = set(metafile_filenames(shader_dir))
    available.update(p.name for p in shader_dir.glob("*") if p.is_dir() or p.suffix == ".zip")
    # The Euphoria Patches mod writes a patched copy of the one Complementary version it supports.
    for jar in metafile_filenames(pack_dir / "mods"):
        if match := EUPHORIA_JAR_RE.fullmatch(jar):
            for style in ("Reimagined", "Unbound"):
                base = f"Complementary{style}_{match['complementary']}"
                if f"{base}.zip" in available:
                    available.add(f"{base} + EuphoriaPatches_{match['version']}")
    return available


def shader_errors(pack_dir: Path) -> list[str]:
    available = available_shader_packs(pack_dir)
    errors = []
    iris = pack_dir / "config" / "iris.properties"
    if iris.is_file():
        match = re.search(r"(?m)^shaderPack=(.*)$", iris.read_text(encoding="utf-8"))
        selected = match[1].strip() if match else ""
        if selected and selected not in available:
            errors.append(f'config/iris.properties selects "{selected}", which the pack doesn\'t install')
    # Iris keeps a shader pack's settings in "<shader pack name>.txt".
    for settings in sorted((pack_dir / "shaderpacks").glob("*.txt")):
        if settings.stem not in available:
            errors.append(f'shaderpacks/{settings.name} is for "{settings.stem}", which the pack doesn\'t install')
    if errors:
        errors.append(f"Available shader packs: {', '.join(sorted(available)) or 'none'}")
    return errors


def cmd_check_shaders(args) -> None:
    failed = False
    for pack_toml in sorted((PUBLIC_DIR / "modpacks").glob("*/pack.toml")):
        errors = shader_errors(pack_toml.parent)
        failed = failed or bool(errors)
        print(f"{pack_toml.parent.name}: {'FAILED' if errors else 'OK'}")
        for error in errors:
            print(f"  {error}")
    if failed:
        sys.exit("Some shader pack settings don't match the installed shader pack versions")


def cmd_install_client(args) -> None:
    game_dir = Path(args.game_dir).resolve()
    game_dir.mkdir(parents=True, exist_ok=True)
    install_pack(game_dir, args.pack, "client")

    # Shader packs on a software renderer take a very long time to compile, if they work at all.
    iris = game_dir / "config" / "iris.properties"
    if iris.is_file():
        text = re.sub(r"(?m)^enableShaders=.*$", "enableShaders=false", iris.read_text())
        iris.write_text(text if "enableShaders=" in text else text.rstrip("\n") + "\nenableShaders=false\n")
        print("Disabled shaders in config/iris.properties", flush=True)

    # mc-runtime-test appends these keys to options.txt. NeoForge's early loading screen fails on
    # "Duplicate key" if the pack's options.txt already has them, so remove the pack's copies.
    # The file must also end with a newline so the first appended line isn't joined to the last.
    options = game_dir / "options.txt"
    if options.is_file():
        lines = [
            line for line in options.read_text().splitlines()
            if not line.startswith(tuple(f"{key}:" for key in CLIENT_TEST_OPTIONS))
        ]
        options.write_text("\n".join(lines) + "\n")


def client_passed(game_dir: Path) -> bool:
    log = game_dir / "logs" / "latest.log"
    return log.is_file() and CLIENT_PASSED_LINE in log.read_text(errors="replace")


def game_pids(game_dir: Path) -> list[int]:
    """PIDs of the game's Java process: run in game_dir or passed it as --gameDir, unlike HeadlessMC."""
    pids = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit() or int(proc.name) == os.getpid():
            continue
        try:
            cmdline = (proc / "cmdline").read_bytes().split(b"\0")
            if not cmdline or not cmdline[0].endswith(b"java"):
                continue
            if Path(os.readlink(proc / "cwd")) == game_dir or os.fsencode(game_dir) in cmdline:
                pids.append(int(proc.name))
        except OSError:
            continue
    return pids


def cmd_client_watchdog(args) -> None:
    game_dir = Path(args.game_dir).resolve()
    while not client_passed(game_dir):
        time.sleep(5)
    print(f"Client test passed; giving the game {args.exit_grace}s to exit", flush=True)
    deadline = time.monotonic() + args.exit_grace
    while game_pids(game_dir) and time.monotonic() < deadline:
        time.sleep(5)
    pids = game_pids(game_dir)
    if not pids:
        return
    jcmd = Path(os.environ.get("JAVA_HOME", ""), "bin", "jcmd")
    with open(game_dir / "logs" / "thread-dump.txt", "w") as out:
        for pid in pids:
            try:
                subprocess.run(
                    [str(jcmd) if jcmd.is_file() else "jcmd", str(pid), "Thread.print"],
                    stdout=out, stderr=out, timeout=60,
                )
            except (OSError, subprocess.TimeoutExpired) as e:
                out.write(f"Could not dump threads of {pid}: {e}\n")
    for pid in pids:
        os.kill(pid, 9)
    (game_dir / CLIENT_KILLED_MARKER).touch()
    print("Game didn't exit; killed it and saved a thread dump to logs/thread-dump.txt", flush=True)


def cmd_check_client(args) -> None:
    game_dir = Path(args.game_dir).resolve()
    if not client_passed(game_dir):
        print_crash_reports(game_dir)
        sys.exit(f'The client never logged "{CLIENT_PASSED_LINE}", so it didn\'t load into a world')
    if (game_dir / CLIENT_KILLED_MARKER).exists():
        print(
            "::warning::The client loaded a world but didn't exit afterwards, so it was killed. "
            "logs/thread-dump.txt in the uploaded logs shows which threads kept it running."
        )
    print("Client loaded into a world", flush=True)


def cmd_server(args) -> None:
    versions = read_pack(args.pack)["versions"]
    mc = versions["minecraft"]
    server_dir = WORK_DIR / args.pack
    if server_dir.exists():
        shutil.rmtree(server_dir)
    server_dir.mkdir(parents=True)

    print(f"==> Testing {args.pack} server (Minecraft {mc}, {', '.join(f'{k} {v}' for k, v in versions.items() if k != 'minecraft')})")

    loader = pack_loader(versions)
    if loader == "fabric":
        launch_args = ["-jar", *install_fabric(server_dir, mc, versions["fabric"])]
    elif loader == "neoforge":
        launch_args = install_neoforge(server_dir, versions["neoforge"])
    else:
        launch_args = install_forge(server_dir, mc, versions["forge"])

    install_pack(server_dir, args.pack, "server")
    run_server(server_dir, launch_args, args)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(required=True)

    p = sub.add_parser("matrix", help="print the packs as a JSON list for a GitHub Actions matrix")
    p.add_argument("--changed-since", metavar="COMMIT", help="only list packs with files changed since COMMIT")
    p.set_defaults(func=cmd_matrix)

    p = sub.add_parser("check-shaders", help="check that shader settings match the installed shader packs")
    p.set_defaults(func=cmd_check_shaders)

    p = sub.add_parser("install-client", help="install the pack's client files into a game directory")
    p.add_argument("pack")
    p.add_argument("game_dir")
    p.set_defaults(func=cmd_install_client)

    p = sub.add_parser("client-watchdog", help="kill a client that doesn't exit after passing the test")
    p.add_argument("game_dir")
    p.add_argument("--exit-grace", type=int, default=120, help="seconds the game gets to exit after passing")
    p.set_defaults(func=cmd_client_watchdog)

    p = sub.add_parser("check-client", help="fail unless the client test passed")
    p.add_argument("game_dir")
    p.set_defaults(func=cmd_check_client)

    p = sub.add_parser("server", help="install the pack on a server and check it loads a world")
    p.add_argument("pack")
    p.add_argument("--timeout", type=int, default=900, help="seconds to wait for the world to load")
    p.add_argument("--soak", type=int, default=60, help="seconds to keep the server running after it loads")
    p.add_argument(
        "--max-lag-warnings", type=int, default=3,
        help="most \"Can't keep up!\" warnings allowed while running (the server logs at most one every 15s)",
    )
    p.set_defaults(func=cmd_server)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
