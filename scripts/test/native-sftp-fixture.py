"""Read-only loopback SFTP fixture using the existing Paramiko dependency.

Only the owned upload tree is visible. Seeding occurs locally in the test
runner, not through remote file writes or OS account changes.
"""
import argparse
import errno
import os
from pathlib import Path, PurePosixPath
import socket
import threading
import time
import paramiko


class Auth(paramiko.ServerInterface):
    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if (username, password) == ("gdc", "devlab123") else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


class ReadOnly(paramiko.SFTPServerInterface):
    def __init__(self, server, *, root):
        super().__init__(server)
        self.root = Path(root).resolve(strict=True)

    def path(self, value):
        parts = PurePosixPath(value).parts
        if ".." in parts:
            raise PermissionError(errno.EACCES, "fixture path refused")
        path = self.root.joinpath(*(part for part in parts if part not in ("/", ".")))
        if not path.resolve().is_relative_to(self.root):
            raise PermissionError(errno.EACCES, "fixture path refused")
        return path

    def list_folder(self, path):
        try:
            return [paramiko.SFTPAttributes.from_stat(p.stat(), p.name) for p in self.path(path).iterdir() if not p.is_symlink()]
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def stat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(self.path(path).stat())
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    lstat = stat

    def open(self, path, flags, attr):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND | os.O_EXCL):
            return paramiko.SFTP_PERMISSION_DENIED
        try:
            file = self.path(path).open("rb")
            handle = paramiko.SFTPHandle(flags)
            handle.readfile = file
            return handle
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)


def serve(listener, root):
    key = paramiko.RSAKey.generate(2048)
    def connection(sock):
        transport = paramiko.Transport(sock)
        try:
            transport.add_server_key(key)
            transport.set_subsystem_handler("sftp", paramiko.SFTPServer, ReadOnly, root=root)
            transport.start_server(server=Auth())
            while transport.is_active():
                time.sleep(0.05)
        except (OSError, EOFError, paramiko.SSHException):
            pass
        finally:
            transport.close()
    while True:
        sock, _ = listener.accept()
        threading.Thread(target=connection, args=(sock,), daemon=True).start()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--port", type=int, default=22222)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077 or not (root / "upload").is_dir():
        raise SystemExit("Private owned fixture root required")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", args.port))
        listener.listen(16)
        serve(listener, root)


if __name__ == "__main__":
    main()
