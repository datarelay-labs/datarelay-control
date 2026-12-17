"""Shared private APT configuration for build and installer planning.

Neither function installs a package. Callers select download-only or simulation.
"""
import os
import re
import shutil
import subprocess

KEYRING = "/usr/share/keyrings/ubuntu-archive-keyring.gpg"


def prepare(root, snapshot=None, *, local=None, installed_status=None):
    """Private APT state for either snapshot collection or local-only planning.

    Installed status is read as a snapshot, never edited in place.
    Local repository trust is established by the caller's bundle verification.
    """
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(root)):
        raise ValueError("APT workspace must have a simple absolute path")
    for name in ("etc/parts", "etc/sources", "etc/preferences", "etc/auth",
                 "etc/trusted", "lists/partial", "archives/partial", "state", "log"):
        (root / name).mkdir(parents=True)
    if (snapshot is None) == (local is None):
        raise ValueError("select exactly one snapshot or local repository")
    if installed_status is None:
        (root / "state/status").touch()
    else:
        shutil.copyfile(installed_status, root / "state/status")
    (root / "state/extended_states").touch()
    if local is None:
        if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", snapshot):
            raise ValueError("invalid snapshot identifier")
        # Use the exact official snapshot URI, never a mutable archive fallback.
        uri = f"https://snapshot.ubuntu.com/ubuntu/{snapshot}/"
        source = "".join(
            f"deb [arch=amd64 signed-by={KEYRING}] {uri} {suite} main universe\n"
            for suite in ("noble", "noble-updates", "noble-security")
        )
    else:
        if not local.is_absolute() or not (local / "Packages").is_file():
            raise ValueError("local repository index missing")
        source = f"deb [trusted=yes] {local.as_uri()} ./\n"
    (root / "etc/sources.list").write_text(source)
    values = {
        "Dir::Etc::main": "/dev/null", "Dir::Etc::parts": root / "etc/parts",
        "Dir::Etc::sourcelist": root / "etc/sources.list",
        "Dir::Etc::sourceparts": root / "etc/sources",
        "Dir::Etc::preferences": "/dev/null",
        "Dir::Etc::preferencesparts": root / "etc/preferences",
        "Dir::Etc::netrc": "/dev/null", "Dir::Etc::netrcparts": root / "etc/auth",
        "Dir::Etc::trusted": "/dev/null", "Dir::Etc::trustedparts": root / "etc/trusted",
        "Dir::Log": root / "log",
        "Dir::State": root / "state", "Dir::State::status": root / "state/status",
        "Dir::State::extended_states": root / "state/extended_states",
        "Dir::State::lists": root / "lists", "Dir::Cache": root / "archives",
        "Dir::Cache::archives": root / "archives",
        "APT::Architecture": "amd64", "APT::Install-Recommends": "false",
        "APT::Install-Suggests": "false",
        # Retry transient transport failures only against the same authenticated
        # immutable snapshot. Local-only planning remains non-retrying.
        "Acquire::Retries": "3" if snapshot is not None else "0",
        "Acquire::Languages": "none", "APT::Update::Error-Mode": "any",
        "APT::Get::AllowUnauthenticated": "false",
        "Acquire::AllowInsecureRepositories": "false",
        "Acquire::AllowDowngradeToInsecureRepositories": "false",
    }
    config = root / "apt.conf"
    config.write_text("".join(f'{k} "{v}";\n' for k, v in values.items())
                      + 'APT::Architectures { "amd64"; };\n')
    return {**os.environ, "APT_CONFIG": str(config), "LC_ALL": "C"}


def apt(env, *args, capture=False):
    # Deliberately no package application interface. The eventual installer
    # must use a separately reviewed effectful transaction.
    if args != ("update",):
        prefixes = (("-s", "--no-install-recommends", "install"),
                    ("-y", "--download-only", "--no-install-recommends", "install"))
        if not any(args[:len(prefix)] == prefix and args[len(prefix):]
                   and all(re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", package)
                           for package in args[len(prefix):])
                   for prefix in prefixes):
            raise ValueError("only metadata, download-only and simulation operations are supported")
    return subprocess.run(["apt-get", *args], env=env, check=True, text=True,
                          capture_output=capture, timeout=1800)
