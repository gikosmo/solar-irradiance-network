"""READ-ONLY access to the NAS (FTP / FTPS / SFTP).

Safety design — two independent locks:
  1. The NAS account itself is read-only.
  2. This module can only LIST folders and DOWNLOAD files. For FTP/FTPS every
     command sent to the server goes through an allow-list; anything that could
     change data (STOR, DELE, RNFR/RNTO, MKD, RMD, SITE, APPE, ...) raises an
     error *before* it is sent. For SFTP only listdir/stat/get are exposed.

Credentials are read from environment variables (GitHub encrypted secrets in
the workflow), never from files in the repo:
  FTP_HOST, FTP_USER, FTP_PASS, FTP_PROTOCOL (ftp|ftps|sftp), FTP_PORT, FTP_BASE_DIR,
  FTP_PASSIVE (1 = passive, default; 0 = active mode, as in the lab THERMI/seismic scripts)
"""
import ftplib
import os
import posixpath
import shutil
from pathlib import Path

SAFE_FTP_COMMANDS = {
    "USER", "PASS", "ACCT", "AUTH", "PBSZ", "PROT", "FEAT", "OPTS", "SYST", "NOOP",
    "TYPE", "PASV", "EPSV", "PORT", "EPRT", "PWD", "CWD", "CDUP",
    "LIST", "NLST", "MLSD", "MLST", "SIZE", "MDTM", "RETR", "REST", "ABOR", "QUIT", "CCC",
}


class ReadOnlyViolation(RuntimeError):
    pass


def _guard(cmd):
    verb = cmd.strip().split(" ", 1)[0].upper()
    if verb not in SAFE_FTP_COMMANDS:
        raise ReadOnlyViolation(f"Blocked FTP command '{verb}' — this tool is read-only.")


class _GuardedFTP(ftplib.FTP):
    def putcmd(self, line):
        _guard(line)
        super().putcmd(line)


class _GuardedFTPS(ftplib.FTP_TLS):
    def putcmd(self, line):
        _guard(line)
        super().putcmd(line)


class ReadOnlyRemote:
    """list_dir(path) -> [names]; download(remote_path, local_path) -> bool"""

    def __init__(self, protocol=None, timeout=60):
        self.host = os.environ.get("FTP_HOST")
        self.user = os.environ.get("FTP_USER")
        self.password = os.environ.get("FTP_PASS")
        self.protocol = (os.environ.get("FTP_PROTOCOL") or protocol or "ftps").lower()
        self.port = int(os.environ["FTP_PORT"]) if os.environ.get("FTP_PORT") else None
        self.base = os.environ.get("FTP_BASE_DIR", "") or ""
        self.passive = (os.environ.get("FTP_PASSIVE", "1").strip().lower() not in ("0", "false", "no", "off"))
        self.timeout = timeout
        if not (self.host and self.user and self.password):
            raise SystemExit("Missing FTP_HOST / FTP_USER / FTP_PASS environment variables (GitHub secrets).")
        self._conn = None
        self._sftp = None

    # ---- connection -------------------------------------------------------
    def __enter__(self):
        if self.protocol == "sftp":
            import paramiko
            t = paramiko.Transport((self.host, self.port or 22))
            t.banner_timeout = self.timeout
            t.connect(username=self.user, password=self.password)
            self._conn = t
            self._sftp = paramiko.SFTPClient.from_transport(t)
            self._sftp.get_channel().settimeout(self.timeout)
        elif self.protocol in ("ftp", "ftps"):
            cls = _GuardedFTPS if self.protocol == "ftps" else _GuardedFTP
            ftp = cls(timeout=self.timeout)
            ftp.connect(self.host, self.port or 21)
            if self.protocol == "ftps":
                ftp.auth()
                ftp.login(self.user, self.password)
                ftp.prot_p()  # encrypt the data channel too
            else:
                ftp.login(self.user, self.password)
            ftp.set_pasv(self.passive)
            self._conn = ftp
        else:
            raise SystemExit(f"Unknown FTP_PROTOCOL '{self.protocol}' (use ftp, ftps or sftp)")
        return self

    def __exit__(self, *exc):
        try:
            if self._sftp:
                self._sftp.close()
            if self._conn:
                self._conn.close() if self.protocol == "sftp" else self._conn.quit()
        except Exception:
            pass

    # ---- read-only operations --------------------------------------------
    def _path(self, *parts):
        return posixpath.join(self.base, *parts) if self.base else posixpath.join(*parts)

    def list_dir(self, folder):
        path = self._path(folder)
        if self.protocol == "sftp":
            try:
                return sorted(a.filename for a in self._sftp.listdir_attr(path))
            except FileNotFoundError:
                return []
        try:
            names = self._conn.nlst(path)
        except ftplib.error_perm as e:
            if str(e).startswith("550"):
                return []
            raise
        return sorted(posixpath.basename(n) for n in names)

    def size(self, folder, name):
        """File size on the NAS (read-only SIZE / stat); None if unknown."""
        remote = self._path(folder, name)
        try:
            if self.protocol == "sftp":
                return self._sftp.stat(remote).st_size
            self._conn.voidcmd("TYPE I")
            return self._conn.size(remote)
        except Exception:
            return None

    def download(self, folder, name, local_path):
        local_path = Path(local_path)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = local_path.with_suffix(local_path.suffix + ".part")
        remote = self._path(folder, name)
        try:
            if self.protocol == "sftp":
                self._sftp.get(remote, str(tmp))
            else:
                with open(tmp, "wb") as fh:
                    self._conn.retrbinary(f"RETR {remote}", fh.write)
            tmp.replace(local_path)
            return True
        except (ftplib.error_perm, FileNotFoundError, IOError) as e:
            tmp.unlink(missing_ok=True)
            print(f"  ! {remote}: {e}")
            return False


class LocalFolder:
    """Same interface, reading from a local copy (testing / self-hosted runs)."""

    def __init__(self, root):
        self.root = Path(root)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def list_dir(self, folder):
        p = self.root / folder
        return sorted(x.name for x in p.iterdir()) if p.exists() else []

    def size(self, folder, name):
        p = self.root / folder / name
        return p.stat().st_size if p.exists() else None

    def download(self, folder, name, local_path):
        local_path = Path(local_path)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.root / folder / name, local_path)
        return True
