import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import venv
from dataclasses import dataclass
from pathlib import Path
from urllib import request
import zipfile

from .models import MODELS
from .codex_plugin import install_codex_plugin
from .advisor import POLICIES, preferences
from .routing import ROLES
from .goal_workflow import client_home, install_goal_workflow, select_goal_workflow
from .runtime_install import (
    install_binary,
    install_launchers,
    validate_launcher_ownership,
)


SERVER_NAME = "oh-my-laya"
MANAGED_START = "# >>> oh-my-laya >>>"
MANAGED_END = "# <<< oh-my-laya <<<"
MACOS_CODEX_EXECUTABLES = (
    Path("/Applications/Codex.app/Contents/Resources/codex"),
    Path("/Applications/ChatGPT.app/Contents/Resources/codex"),
    Path("~/Applications/Codex.app/Contents/Resources/codex"),
    Path("~/Applications/ChatGPT.app/Contents/Resources/codex"),
)


@dataclass(frozen=True)
class Client:
    key: str
    label: str
    executable: str | None


def resolve_executable(
    name: str,
    *,
    which=shutil.which,
    fallback_paths: tuple[Path, ...] | None = None,
) -> str | None:
    executable = which(name)
    if executable:
        return executable

    if fallback_paths is None:
        fallback_paths = (
            MACOS_CODEX_EXECUTABLES
            if name == "codex" and platform.system() == "Darwin"
            else ()
        )

    for candidate in fallback_paths:
        path = candidate.expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def detect_clients(which=shutil.which) -> list[Client]:
    return [
        Client("codex", "Codex", resolve_executable("codex", which=which)),
        Client("claude", "Claude Code", which("claude")),
        Client("dsh", "DeepSeek Harness", which("dsh")),
        Client("pi", "pi-agent", which("pi")),
    ]


def parse_targets(value: str, detected: set[str]) -> list[str]:
    requested = [item.strip().lower() for item in value.split(",") if item.strip()]
    if not requested:
        raise ValueError("no targets selected")
    if requested in (["all"], ["both"]):
        if not detected:
            raise ValueError("none of the supported clients were detected")
        return sorted(detected)

    aliases = {"deepseek": "dsh", "deepseek-harness": "dsh", "pi-agent": "pi"}
    normalized = [aliases.get(item, item) for item in requested]
    unknown = sorted(set(normalized) - {"codex", "claude", "dsh", "pi"})
    if unknown:
        raise ValueError(f"unknown targets: {', '.join(unknown)}")
    missing = sorted(set(normalized) - detected)
    if missing:
        raise ValueError(f"requested clients are not installed: {', '.join(missing)}")
    return list(dict.fromkeys(normalized))


def prompt_targets(clients: list[Client]) -> list[str]:
    detected = [client for client in clients if client.executable]
    if not detected:
        raise RuntimeError("No supported agent CLI was detected")

    print("Detected agent clients:")
    for index, client in enumerate(detected, start=1):
        print(f"  {index}) {client.label} ({client.executable})")
    print("  a) All detected clients")
    print("Select one, multiple (for example 1,3), or 'a' for all.")

    raw = input("Targets: ").strip().lower()
    if raw in {"a", "all", "both"}:
        return [client.key for client in detected]

    selected = []
    for item in raw.split(","):
        try:
            client = detected[int(item.strip()) - 1]
        except (ValueError, IndexError):
            raise ValueError(f"invalid selection: {raw}") from None
        if client.key not in selected:
            selected.append(client.key)
    if not selected:
        raise ValueError("no targets selected")
    return selected


def replace_managed_block(existing: str, block: str) -> str:
    pattern = re.compile(
        rf"(?:^|\n){re.escape(MANAGED_START)}.*?{re.escape(MANAGED_END)}(?:\n|$)",
        re.DOTALL,
    )
    cleaned = pattern.sub("\n", existing).rstrip()
    return f"{cleaned}\n\n{block.strip()}\n" if cleaned else f"{block.strip()}\n"


def dsh_block(command: Path, model_dir: Path, install_dir: Path) -> str:
    return f"""{MANAGED_START}
- insert:
    - id: mcp-oh-my-laya
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: oh-my-laya
        transport: stdio
        command: '{command}'
        args: []
        env:
          LAYA_MODEL_DIR: '{model_dir}'
        cwd: '{install_dir}'
        toolCallTimeoutMs: 120000
        failOnStartupError: false
{MANAGED_END}"""


def run(command: list[str], *, check=True, cwd=None, dry_run=False):
    print("+", " ".join(str(part) for part in command))
    if dry_run:
        return subprocess.CompletedProcess(command, 0, "", "")
    return subprocess.run(command, check=check, cwd=cwd, text=True)


def register_codex(executable: str, server: Path, model_dir: Path, dry_run: bool):
    install_codex_plugin(executable, server, model_dir, dry_run, run)


def register_advisor_skill(source_root: Path, dry_run: bool, skills_dir=None):
    source = source_root / "skills" / "laya-model-advisor" / "SKILL.md"
    content = source.read_bytes()
    destination = (skills_dir or Path.home() / ".agents" / "skills") / "laya-model-advisor"
    target = destination / "SKILL.md"
    marker = destination / ".oh-my-laya.sha256"
    if destination.is_symlink() or target.is_symlink() or marker.is_symlink():
        raise RuntimeError(f"Refusing to replace a symlinked skill: {destination}")
    if destination.exists():
        if not target.is_file() or not marker.is_file():
            raise RuntimeError(f"Unmanaged skill already exists: {destination}")
        if hashlib.sha256(target.read_bytes()).hexdigest() != marker.read_text().strip():
            raise RuntimeError(f"Skill has local changes; preserve or move it first: {target}")
    print(f"+ install advisor skill at {destination}")
    if not dry_run:
        destination.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        marker.write_text(hashlib.sha256(content).hexdigest() + "\n")


ALPHA_SQUAD_REPOSITORY = "https://github.com/leo1394/skill-alpha-squad-coding-craft.git"
ALPHA_SQUAD_ARCHIVE = "https://codeload.github.com/leo1394/skill-alpha-squad-coding-craft/zip/HEAD"
ALPHA_SQUAD_PATH = Path("skills") / "alpha-squad-coding-craft"
# Keep the archive fallback in sync with the submodule gitlink.
ALPHA_SQUAD_REVISION = "6885605cf2ef96e360988dd9ceb5ee5aa6172a8a"
ALPHA_MARKER = ".oh-my-laya.manifest.json"
MAX_ALPHA_ARCHIVE_BYTES = 20 * 1024 * 1024
MAX_ALPHA_EXTRACTED_BYTES = 100 * 1024 * 1024
MAX_ALPHA_FILES = 1000


def _alpha_manifest(source: Path, *, installed=False):
    skill = source / "SKILL.md"
    if not skill.is_file() or skill.is_symlink():
        raise RuntimeError(f"Downloaded alpha skill is missing a regular SKILL.md: {source}")
    files = {}
    directories = []
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source).as_posix()
        if path.is_symlink():
            raise RuntimeError(f"Downloaded alpha skill contains a symlink: {path}")
        if relative == ALPHA_MARKER:
            if installed:
                continue
            raise RuntimeError(f"Unexpected management marker in alpha source: {path}")
        if "__pycache__" in path.relative_to(source).parts or path.name == ".DS_Store" or path.suffix == ".pyc":
            continue
        if path.is_dir():
            directories.append(relative)
        elif path.is_file():
            files[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            raise RuntimeError(f"Downloaded alpha skill contains an unsupported path: {path}")
    return {"directories": directories, "files": files}


def _read_alpha_manifest(marker: Path):
    try:
        manifest = json.loads(marker.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict):
        return None
    files = manifest.get("files")
    directories = manifest.get("directories")
    if not isinstance(files, dict) or not isinstance(directories, list):
        return None
    if (not all(isinstance(path, str) and isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)
                for path, digest in files.items())
            or not all(isinstance(path, str) for path in directories)):
        return None
    for relative in [*files, *directories]:
        path = Path(relative)
        if (not path.parts or path.is_absolute() or ".." in path.parts
                or path.as_posix() != relative or path.parts[0] == ALPHA_MARKER):
            return None
    return manifest


def _alpha_skill_state(destination: Path):
    marker = destination / ALPHA_MARKER
    if destination.is_symlink() or marker.is_symlink():
        return "protected", "destination or manifest is a symlink"
    if not destination.exists():
        return "absent", None
    if not destination.is_dir():
        return "protected", "destination is not a directory"
    if not marker.is_file():
        return "protected", "unmanaged skill already exists"
    manifest = _read_alpha_manifest(marker)
    if manifest is None or "SKILL.md" not in manifest["files"]:
        return "protected", "manifest is invalid or locally changed"
    try:
        actual = _alpha_manifest(destination, installed=True)
    except RuntimeError as error:
        return "protected", str(error)
    return "managed", (manifest, actual)


def _write_alpha_skill(source: Path, destination: Path, manifest, previous=None):
    # Keep the upstream hashes as the baseline, including for edited/deleted files.
    # Never adopt a local edit as the next upgrade's replaceable version.
    baseline, actual = previous or ({"files": {}}, {"files": {}})
    for relative, digest in actual["files"].items():
        if relative not in manifest["files"] and digest == baseline["files"].get(relative):
            (destination / relative).unlink()
    for relative in sorted(baseline.get("directories", []), reverse=True):
        path = destination / relative
        if relative not in manifest["directories"] and path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    for relative in manifest["directories"]:
        (destination / relative).mkdir(parents=True, exist_ok=True)
    for relative, digest in manifest["files"].items():
        local = actual["files"].get(relative)
        if local == digest:
            continue
        if local != baseline["files"].get(relative):
            print(f"! preserve local alpha squad modification or deletion: {relative}")
            continue
        target = destination / relative
        if target.is_dir():
            raise RuntimeError(f"Local directory conflicts with alpha skill file: {relative}")
        shutil.copy2(source / relative, target)
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise RuntimeError(f"Alpha squad source changed during install: {relative}")
    (destination / ALPHA_MARKER).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )


def _safe_alpha_archive_extract(archive: Path, workspace: Path, *, revision=None):
    source = workspace / "source"
    source.mkdir(parents=True)
    files = 0
    extracted_bytes = 0
    found = False
    with zipfile.ZipFile(archive) as bundle:
        if revision and bundle.comment and bundle.comment != revision.encode("ascii"):
            raise RuntimeError("Alpha squad archive does not match the pinned revision")
        for info in bundle.infolist():
            path = Path(info.filename)
            if path.is_absolute() or ".." in path.parts:
                raise RuntimeError("Alpha squad archive contains an unsafe path")
            if stat.S_ISLNK(info.external_attr >> 16):
                raise RuntimeError("Alpha squad archive contains a symlink")
            parts = path.parts
            try:
                index = parts.index("skills")
            except ValueError:
                continue
            if parts[index:index + 2] != ("skills", "alpha-squad-coding-craft"):
                continue
            relative = Path(*parts[index + 2:])
            if not relative.parts:
                found = True
                continue
            target = source / relative
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                found = True
                continue
            files += 1
            extracted_bytes += info.file_size
            if files > MAX_ALPHA_FILES or extracted_bytes > MAX_ALPHA_EXTRACTED_BYTES:
                raise RuntimeError("Alpha squad archive exceeds extraction limits")
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(info) as origin, target.open("wb") as destination:
                shutil.copyfileobj(origin, destination)
            found = True
    if not found or not (source / "SKILL.md").is_file():
        raise RuntimeError("Alpha squad archive is missing the required skill subtree")
    return source


def _download_alpha_squad_skill(workspace: Path, *, revision=None):
    workspace.mkdir(parents=True, exist_ok=True)
    git = shutil.which("git") if revision is None else None
    if git:
        checkout = workspace / "checkout"
        try:
            subprocess.run(
                [git, "clone", "--depth", "1", ALPHA_SQUAD_REPOSITORY, str(checkout)],
                check=True,
                text=True,
                capture_output=True,
            )
        except subprocess.CalledProcessError as error:
            detail = error.stderr.strip() or str(error)
            raise RuntimeError(f"Unable to clone latest alpha squad skill: {detail}") from error
        source = checkout / ALPHA_SQUAD_PATH
        ancestors = (checkout, checkout / "skills", source)
        if any(path.is_symlink() for path in ancestors):
            raise RuntimeError("Latest alpha squad repository contains a symlinked skill path")
        if not source.is_dir():
            raise RuntimeError("Latest alpha squad repository is missing the required skill subtree")
        return source

    archive = workspace / "alpha-squad.zip"
    try:
        url = ALPHA_SQUAD_ARCHIVE if revision is None else ALPHA_SQUAD_ARCHIVE.replace("/HEAD", f"/{revision}")
        with request.urlopen(url, timeout=30) as response, archive.open("wb") as output:
            while chunk := response.read(64 * 1024):
                if output.tell() + len(chunk) > MAX_ALPHA_ARCHIVE_BYTES:
                    raise RuntimeError("Alpha squad archive exceeds download limit")
                output.write(chunk)
    except OSError as error:
        raise RuntimeError(f"Unable to download latest alpha squad skill: {error}") from error
    try:
        return _safe_alpha_archive_extract(archive, workspace, revision=revision)
    except zipfile.BadZipFile as error:
        raise RuntimeError("Downloaded alpha squad archive is invalid") from error


def _sync_alpha_checkout(git, root, checkout):
    # Never follow a moving branch or the user's configured SSH remote.
    command = [git, "-c", "protocol.allow=never", "-c", "protocol.https.allow=always"]
    entry = subprocess.check_output(
        [*command, "ls-files", "--stage", "--", ALPHA_SQUAD_PATH.as_posix()],
        cwd=root, text=True,
    ).split()
    if entry[:3] != ["160000", ALPHA_SQUAD_REVISION, "0"]:
        raise RuntimeError("Squad gitlink and pinned archive revision disagree; check the source version")
    if not (checkout / ".git").exists():
        if checkout.exists() and (not checkout.is_dir() or any(checkout.iterdir())):
            raise RuntimeError(f"Unmanaged alpha squad checkout; preserve it before installing: {checkout}")
        subprocess.run(
            [*command, "-c", f"submodule.{ALPHA_SQUAD_PATH.as_posix()}.url={ALPHA_SQUAD_REPOSITORY}",
             "submodule", "update", "--init", "--checkout", "--", ALPHA_SQUAD_PATH.as_posix()],
            cwd=root, check=True,
        )
    head = subprocess.check_output([*command, "rev-parse", "HEAD"], cwd=checkout, text=True).strip()
    status = [*command, "status", "--porcelain", "--untracked-files=normal"]
    if subprocess.check_output(status, cwd=checkout):
        raise RuntimeError(f"Local alpha squad changes; preserving checkout: {checkout}")
    if head == ALPHA_SQUAD_REVISION:
        return
    if subprocess.run([*command, "cat-file", "-e", ALPHA_SQUAD_REVISION + "^{commit}"],
                      cwd=checkout, stderr=subprocess.DEVNULL).returncode:
        subprocess.run([*command, "fetch", "--no-tags", "--no-recurse-submodules",
                        ALPHA_SQUAD_REPOSITORY, ALPHA_SQUAD_REVISION], cwd=checkout, check=True)
    if subprocess.run([*command, "merge-base", "--is-ancestor", head, ALPHA_SQUAD_REVISION],
                      cwd=checkout).returncode:
        raise RuntimeError(f"Refusing to downgrade or replace divergent alpha squad checkout: {checkout}")
    subprocess.run([*command, "checkout", "--detach", "--no-overwrite-ignore", ALPHA_SQUAD_REVISION],
                   cwd=checkout, check=True)
    if subprocess.check_output(status, cwd=checkout):
        raise RuntimeError(f"Local changes detected while updating alpha squad: {checkout}")


def _local_alpha_squad_skill(source_root: Path):
    checkout = source_root / ALPHA_SQUAD_PATH
    source = checkout / ALPHA_SQUAD_PATH
    if any(path.is_symlink() for path in (source_root / "skills", checkout, checkout / "skills", source)):
        raise RuntimeError("Alpha squad source path must not be symlinked")
    git = shutil.which("git")
    if (source_root / ".git").exists() and (checkout / ".git").exists() and not git:
        raise RuntimeError("Git is required to verify the existing alpha squad checkout")
    if git and (source_root / ".git").exists():
        _sync_alpha_checkout(git, source_root, checkout)
        if any(path.is_symlink() for path in (checkout, checkout / "skills", source)):
            raise RuntimeError("Alpha squad source path must not be symlinked")
        _alpha_manifest(source)
        return source
    archive_pin = checkout / ".oh-my-laya.revision"
    if archive_pin.is_symlink():
        raise RuntimeError(f"Symlinked alpha squad revision marker: {archive_pin}")
    if (source / "SKILL.md").is_file():
        if archive_pin.exists() and archive_pin.read_text().strip() != ALPHA_SQUAD_REVISION:
            raise RuntimeError(f"Stale alpha squad archive; preserve it and unpack a fresh source tree: {checkout}")
        _alpha_manifest(source)
        return source
    if checkout.exists() and (not checkout.is_dir() or any(checkout.iterdir())):
        raise RuntimeError(f"Incomplete alpha squad checkout; preserve and repair it before installing: {checkout}")
    # Source archives omit submodules. Download the same immutable revision.
    with tempfile.TemporaryDirectory(prefix="oh-my-laya-alpha-") as temporary:
        downloaded = _download_alpha_squad_skill(Path(temporary), revision=ALPHA_SQUAD_REVISION)
        _alpha_manifest(downloaded)
        source.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(downloaded, source)
        archive_pin.write_text(ALPHA_SQUAD_REVISION + "\n")
    _alpha_manifest(source)
    return source


def _install_alpha_skill_atomically(
    source: Path,
    destination: Path,
    manifest,
    expected_state,
    expected_manifest,
):
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".alpha-squad-staging-", dir=destination.parent))
    backup = None
    try:
        if expected_state == "managed":
            shutil.copytree(destination, staging, dirs_exist_ok=True, symlinks=True)
            if _alpha_skill_state(staging) != (expected_state, expected_manifest):
                raise RuntimeError(f"Alpha squad skill changed during download: {destination}")
        _write_alpha_skill(source, staging, manifest, expected_manifest)
        current_state, current_manifest = _alpha_skill_state(destination)
        if (current_state != expected_state
                or (expected_state == "managed"
                    and current_manifest != expected_manifest)):
            raise RuntimeError(
                f"Alpha squad skill changed during download; refusing to replace: {destination}"
            )
        if expected_state == "managed":
            backup = Path(tempfile.mkdtemp(prefix=".alpha-squad-backup-", dir=destination.parent))
            backup.rmdir()
            os.replace(destination, backup)
        os.replace(staging, destination)
    except OSError as error:
        if backup is not None and backup.exists() and not destination.exists():
            try:
                os.replace(backup, destination)
            except OSError as rollback_error:
                raise RuntimeError(
                    f"Alpha squad install failed and rollback failed; backup retained at {backup}: "
                    f"{rollback_error}"
                ) from error
        raise
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    if backup is not None and backup.exists():
        if _alpha_skill_state(backup) == (expected_state, expected_manifest):
            try:
                shutil.rmtree(backup)
            except OSError as error:
                print(f"! keep alpha squad backup at {backup}: {error}")
        else:
            print(f"! concurrent edit detected; original alpha squad kept at {backup}")


def _sync_codex_roles(source: Path, agents: Path):
    # Track ownership separately from the bundled templates. An existing role
    # does not become managed merely because it matches a shipped template.
    templates = source / "assets" / "codex-agents"
    if not templates.is_dir():
        return
    marker = agents / ".oh-my-laya.roles.json"
    if agents.is_symlink() or marker.is_symlink() or (agents.exists() and not agents.is_dir()):
        print(f"! preserve unsafe Codex role location: {agents}")
        return
    owned = {}
    if marker.exists():
        previous = _read_alpha_manifest(marker) if marker.is_file() else None
        if previous is None:
            print(f"! preserve Codex roles with invalid management marker: {marker}")
            return
        owned = previous["files"]
    agents.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".laya-roles-", dir=agents) as temporary:
        for role in ROLES:
            name = role + ".toml"
            template, target = templates / name, agents / name
            if not template.is_file() or template.is_symlink():
                continue
            if target.is_symlink() or (target.exists() and not target.is_file()):
                print(f"! preserve non-regular Codex role: {target}")
                continue
            data = template.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            staged = Path(temporary) / name
            staged.write_bytes(data)
            if name in owned:
                if not target.exists() or hashlib.sha256(target.read_bytes()).hexdigest() != owned[name]:
                    print(f"! preserve locally changed or removed Codex role: {target}")
                    continue
                if owned[name] == digest:
                    continue
                os.replace(staged, target)
            else:
                try:
                    os.link(staged, target)
                except FileExistsError:
                    print(f"! preserve existing unmanaged Codex role: {target}")
                    continue
            owned[name] = digest
            print(f"+ sync Codex role: {target}")
        if owned:
            staged = Path(temporary) / marker.name
            staged.write_text(json.dumps({"directories": [], "files": owned}, indent=2, sort_keys=True) + "\n")
            os.replace(staged, marker)


def register_alpha_squad_skill(
    dry_run: bool,
    codex_skills_dir=None,
    agents_skills_dir=None,
    *,
    source_root=None,
    role_directory=None,
    prepared_source=None,
):
    codex_home = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser()
    codex_skills = (
        Path(codex_skills_dir) if codex_skills_dir else codex_home / "skills"
    )
    agents_skills = (
        Path(agents_skills_dir)
        if agents_skills_dir else Path.home() / ".agents" / "skills"
    )
    candidates = list(dict.fromkeys([
        codex_skills / "alpha-squad-coding-craft",
        agents_skills / "alpha-squad-coding-craft",
    ]))
    states = [
        (destination, *_alpha_skill_state(destination))
        for destination in candidates
    ]
    existing = [item for item in states if item[1] != "absent"]
    if len(existing) > 1:
        locations = ", ".join(str(item[0]) for item in existing)
        print(f"! skip alpha squad skill: duplicate existing locations: {locations}")
        return False
    destination, state, detail = existing[0] if existing else (candidates[0], "absent", None)
    if state == "protected":
        print(f"! skip alpha squad skill at {destination}: {detail}")
        return False
    action = "update" if state == "managed" else "install"
    print(f"+ {action} alpha squad skill at {destination}")
    if dry_run:
        return True
    source = prepared_source or _local_alpha_squad_skill(
        Path(source_root) if source_root else Path(__file__).resolve().parents[2]
    )
    print(f"+ use local alpha squad skill at {source}")
    manifest = _alpha_manifest(source)
    _install_alpha_skill_atomically(
        source, destination, manifest, state, detail
    )
    if role_directory is not None:
        _sync_codex_roles(source, role_directory)
    return True


def register_claude(executable: str, server: Path, model_dir: Path, dry_run: bool):
    run(
        [executable, "mcp", "remove", SERVER_NAME, "--scope", "user"],
        check=False,
        dry_run=dry_run,
    )
    run(
        [
            executable,
            "mcp",
            "add",
            SERVER_NAME,
            "--scope",
            "user",
            "--env",
            f"LAYA_MODEL_DIR={model_dir}",
            "--",
            str(server),
        ],
        dry_run=dry_run,
    )


def register_client_skills(source_root, dry_run, client, *, prepared_source=None):
    options = {"source_root": source_root}
    if prepared_source is not None:
        options["prepared_source"] = prepared_source
    if client == "codex":
        register_advisor_skill(source_root, dry_run)
        return register_alpha_squad_skill(
            dry_run, role_directory=client_home(client) / "agents", **options,
        )
    root = client_home(client) / "skills"
    register_advisor_skill(source_root, dry_run, root)
    return register_alpha_squad_skill(dry_run, root, root, **options)


def configure_goal(client, dry_run):
    if client == "codex":
        return install_goal_workflow(dry_run=dry_run)
    return install_goal_workflow(dry_run=dry_run, client=client)


def register_dsh(server: Path, model_dir: Path, install_dir: Path, dry_run: bool):
    dsh_home = Path(os.environ.get("DSH_HOME", "~/.dsh")).expanduser()
    patch_file = dsh_home / "cordis.patch.yml"
    block = dsh_block(server, model_dir, install_dir)
    existing = patch_file.read_text() if patch_file.exists() else ""
    updated = replace_managed_block(existing, block)
    print(f"+ update {patch_file}")
    if not dry_run:
        patch_file.parent.mkdir(parents=True, exist_ok=True)
        patch_file.write_text(updated)


def register_pi(
    executable: str,
    source_root: Path,
    install_dir: Path,
    server: Path,
    model_dir: Path,
    dry_run: bool,
):
    source = source_root / "integrations" / "pi"
    destination = install_dir / "pi-package"
    print(f"+ copy {source} -> {destination}")
    if not dry_run:
        if destination.exists():
            shutil.rmtree(destination)
        shutil.copytree(source, destination)
        config = json.dumps(
            {"command": str(server), "args": [], "modelDir": str(model_dir)},
            indent=2,
        ) + "\n"
        (destination / "laya.config.json").write_text(config)

    run([executable, "remove", str(destination)], check=False, dry_run=dry_run)
    run([executable, "install", str(destination)], dry_run=dry_run)


def ensure_platform():
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise RuntimeError("Oh My Laya requires an Apple Silicon Mac")
    if sys.version_info < (3, 11):
        raise RuntimeError("Python 3.11 or newer is required")


def install_launcher(install_dir: Path, model: str, dry_run: bool, bin_dir=None):
    bin_dir = bin_dir or Path.home() / ".local" / "bin"
    target = bin_dir / "laya"
    marker = "# Managed by oh-my-laya: snake launcher v1\n"
    if target.is_symlink() or (target.exists() and (
            not target.is_file() or not target.read_text().startswith("#!/bin/sh\n" + marker))):
        raise RuntimeError(f"Refusing to overwrite an existing laya command: {target}")
    snake = shlex.quote(str(install_dir / "venv" / "bin" / "laya-snake"))
    model_dir = shlex.quote(str(install_dir / "models" / model))
    content = ("#!/bin/sh\n" + marker + 'case "${1:-}" in\n'
               '  --snake) shift\n'
               f'    exec {snake} --model {model_dir} "$@" ;;\n'
               '  ""|-h|--help) echo "Usage: laya --snake [demo options]" ;;\n'
               '  *) echo "Usage: laya --snake [demo options]" >&2; exit 2 ;;\n'
               'esac\n')
    print(f"+ {'would install' if dry_run else 'install'} laya --snake at {target}")
    if dry_run:
        return
    bin_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=bin_dir, prefix=".laya-", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content.encode())
    try:
        temporary.chmod(0o755)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    if str(bin_dir) not in os.environ.get("PATH", "").split(os.pathsep):
        print(f"! Add the command directory to PATH: export PATH={shlex.quote(str(bin_dir))}:\"$PATH\"")
    elif shutil.which("laya") != str(target):
        print(f"! Another laya command takes precedence in PATH; use {target} or adjust PATH.")


def _create_venv(runtime: Path):
    venv.EnvBuilder(with_pip=True).create(runtime)
    return runtime / "bin" / "python"


def _install_python_runtime(source_root: Path, install_dir: Path, model: str):
    model_dir = install_dir / "models" / model
    runtimes = install_dir / "runtimes"
    runtimes.mkdir(parents=True, exist_ok=True)
    runtime = Path(tempfile.mkdtemp(prefix="python-", dir=runtimes))
    python = runtime / "bin" / "python"
    try:
        # Create the venv at its immutable final location. Moving a venv after
        # pip installation invalidates the absolute shebangs in console scripts.
        python = _create_venv(runtime)
        run([str(python), "-m", "pip", "install", "--upgrade", str(source_root)])
        run([str(python), "-c", "import laya_tell_me.worker"])
        run(
            [
                str(python),
                "-m",
                "laya_tell_me.download",
                "--model",
                model,
                "--destination",
                str(model_dir),
            ]
        )
        snake = python.parent / "laya-snake"
        if not snake.is_file() or not os.access(snake, os.X_OK):
            raise RuntimeError(f"Python runtime is missing the laya-snake entry point: {snake}")
        return python, model_dir
    except BaseException:
        shutil.rmtree(runtime, ignore_errors=True)
        raise


def install_runtime(
    source_root: Path,
    install_dir: Path,
    model: str,
    dry_run: bool,
    workbench_binary: Path | None = None,
):
    model_dir = install_dir / "models" / model
    stdio = install_dir / "bin" / "oh-my-laya-mcp"
    print(f"+ create immutable Python runtime under {install_dir / 'runtimes'}")
    print(
        f"+ {'validate local' if workbench_binary else 'download trusted'} "
        "Laya Workbench binary"
    )
    if dry_run:
        return stdio, model_dir
    binary = install_binary(install_dir, workbench_binary)
    python = None
    try:
        python, model_dir = _install_python_runtime(source_root, install_dir, model)
        command, stdio = install_launchers(
            install_dir, binary, python, model_dir
        )
    except BaseException:
        shutil.rmtree(binary.parent, ignore_errors=True)
        if python is not None:
            shutil.rmtree(python.parent.parent, ignore_errors=True)
        raise
    print(f"+ install laya command at {command}")
    print(f"+ install MCP stdio launcher at {stdio}")
    return stdio, model_dir


def build_parser():
    parser = argparse.ArgumentParser(
        description="Install Oh My Laya and register it with local agent clients"
    )
    parser.add_argument("--source-root", type=Path)
    parser.add_argument(
        "--targets",
        help="comma-separated: codex,claude,dsh,pi; use all/both for every detected client",
    )
    parser.add_argument("--model", choices=sorted(MODELS), default="multilingual")
    parser.add_argument(
        "--install-dir",
        type=Path,
        default=Path("~/.local/share/oh-my-laya").expanduser(),
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--workbench-binary",
        type=Path,
        help="use an explicit locally built laya binary instead of a pinned release artifact",
    )
    parser.add_argument(
        "--goal-workflow", choices=("yes", "no"),
        help="opt in/out of /goal rules for every selected client; otherwise ask per client",
    )
    parser.add_argument(
        "--advice-policy", choices=POLICIES,
        help="Codex recommendations: always ask, conditional ask, or auto accept",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    ensure_platform()

    source_root = (args.source_root or Path.cwd()).expanduser().resolve()
    if not (source_root / "pyproject.toml").is_file():
        raise RuntimeError(f"Not a project root: {source_root}")

    clients = detect_clients()
    detected = {client.key for client in clients if client.executable}
    targets = (
        parse_targets(args.targets, detected)
        if args.targets
        else prompt_targets(clients)
    )

    install_dir = args.install_dir.expanduser().resolve()
    validate_launcher_ownership(install_dir)
    if args.advice_policy and "codex" not in targets:
        raise ValueError("--advice-policy requires the codex target")
    goal_targets = set()
    needs_squad = False
    for target in targets:
        if select_goal_workflow(args.goal_workflow, args.dry_run, client=target):
            goal_targets.add(target)
            configure_goal(target, True)
        # Validate ownership before downloading or changing client registrations.
        if register_client_skills(source_root, True, target):
            needs_squad = True
    # Fail on a stale/dirty source before replacing the runtime or registering clients.
    prepared_source = _local_alpha_squad_skill(source_root) if needs_squad and not args.dry_run else None
    server, model_dir = install_runtime(
        source_root, install_dir, args.model, args.dry_run,
        args.workbench_binary,
    )
    by_key = {client.key: client for client in clients}

    for target in targets:
        executable = by_key[target].executable
        print(f"+ {'would register' if args.dry_run else 'register'} Oh My Laya ({SERVER_NAME}) with {target}")
        if target == "codex":
            register_codex(executable, server, model_dir, args.dry_run)
            if args.advice_policy:
                print(f"+ set model advice policy: {args.advice_policy}")
                if not args.dry_run:
                    preferences(args.advice_policy)
        elif target == "claude":
            register_claude(executable, server, model_dir, args.dry_run)
        elif target == "dsh":
            register_dsh(server, model_dir, install_dir, args.dry_run)
        elif target == "pi":
            register_pi(
                executable,
                source_root,
                install_dir,
                server,
                model_dir,
                args.dry_run,
            )
        register_client_skills(source_root, args.dry_run, target, prepared_source=prepared_source)
        if target in goal_targets:
            configure_goal(target, args.dry_run)

    print()
    print(f"Installed model: {args.model}")
    print(f"Registered clients: {', '.join(targets)}")
    print("Restart active agent sessions so they refresh their tool lists.")


if __name__ == "__main__":
    main()
