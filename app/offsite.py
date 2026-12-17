"""Copies the daily backups to a private GitHub repository, so that they outlive the server.

Every backup is encrypted with age before it leaves. The server keeps only the public key, which can't open anything:
`./dev backup github` shows the secret key once, and the owner keeps it. The files are attached to one release, because
Git itself would keep every old version forever.
"""

import getpass
import hashlib
import logging
import re
import subprocess
import sys
import tempfile
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from app.core.config import save_setting, settings

log = logging.getLogger("offsite")
BACKUPS = Path("/backups")
KEEP = 7  # copies on GitHub; the server itself keeps 14 days
TAG = "backups"
DAILY = re.compile(r"jobs-(\d{4}-\d\d-\d\d)\.dump")  # what backup.sh makes once a day; not the ones made by hand
COPY = re.compile(DAILY.pattern + r"\.age")


class GitHubError(Exception):
    pass


class GitHub:
    def __init__(self, repo: str, token: str, transport: httpx.BaseTransport | None = None):
        self.repo = repo
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        self._http = httpx.Client(headers=headers, timeout=60, transport=transport)

    def _call(self, method: str, path: str, host: str = "api", missing_ok: bool = False, **request: Any) -> Any:
        try:
            r = self._http.request(method, f"https://{host}.github.com/repos/{self.repo}{path}", **request)
            if r.status_code == 404 and missing_ok:
                return None
            if r.is_success:
                return r.json() if r.content else None
            answer = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise GitHubError(type(exc).__name__) from None
        raise GitHubError(f"{r.status_code} {answer.get('message') if isinstance(answer, dict) else ''}"[:200])

    def check(self) -> None:
        if self._call("GET", "").get("private") is not True:
            raise GitHubError("the repository is public; backups only go to a private one")

    def release(self) -> int:
        found = self._call("GET", f"/releases/tags/{TAG}", missing_ok=True)
        about = {
            "tag_name": TAG,
            "name": "Database backups",
            "body": "Encrypted. The server adds one a day and deletes old ones.",
        }
        return (found or self._call("POST", "/releases", json=about))["id"]

    def copies(self, release: int) -> dict[str, dict]:
        """The copies by name. Removes what an interrupted upload left behind, because it blocks the name."""
        ours = [a for a in self._call("GET", f"/releases/{release}/assets?per_page=100") if COPY.fullmatch(a["name"])]
        for asset in ours:
            if asset["state"] != "uploaded":
                self.delete(asset)
        return {a["name"]: a for a in ours if a["state"] == "uploaded"}

    def upload(self, release: int, file: Path) -> dict:
        with file.open("rb") as f:
            asset = self._call("POST", f"/releases/{release}/assets", host="uploads", params={"name": file.name}, content=f,
                               headers={"Content-Type": "application/octet-stream"})  # fmt: skip
        expected = f"sha256:{sha256(file)}"
        if asset["size"] != file.stat().st_size or (asset.get("digest") or expected) != expected:  # GitHub's own checksum
            self.delete(asset)
            raise GitHubError(f"{file.name} arrived damaged")
        return asset

    def download(self, asset: dict, to: Path) -> None:
        url = f"https://api.github.com/repos/{self.repo}/releases/assets/{asset['id']}"
        try:  # GitHub sends us on to its file storage; httpx doesn't take the token along
            with self._http.stream("GET", url, headers={"Accept": "application/octet-stream"}, follow_redirects=True) as r:
                r.raise_for_status()
                with to.open("wb") as f:
                    for chunk in r.iter_bytes():
                        f.write(chunk)
        except httpx.HTTPError as exc:  # its text may contain a signed address
            raise GitHubError(type(exc).__name__) from None

    def delete(self, asset: dict) -> None:
        self._call("DELETE", f"/releases/assets/{asset['id']}", missing_ok=True)


def sha256(file: Path) -> str:
    with file.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def new_key() -> tuple[str, str]:
    """A public key, which only encrypts, and the secret key that opens what it encrypted."""
    text = subprocess.run(["age-keygen"], capture_output=True, text=True, check=True).stdout
    return re.search(r"^# public key: (age1\w+)$", text, re.M)[1], re.search(r"^AGE-SECRET-KEY-\S+$", text, re.M)[0]


def encrypt(file: Path, to: Path, public_key: str) -> None:
    subprocess.run(["age", "--encrypt", "--recipient", public_key, "--output", to, file], check=True)


def decrypt(file: Path, to: Path, secret_key: str) -> None:
    subprocess.run(["age", "--decrypt", "--identity", "-", "--output", to, file], input=secret_key.encode(), check=True)


def send(github: GitHub, release: int, dump: Path, public_key: str) -> dict:
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / f"{dump.name}.age"
        encrypt(dump, file, public_key)
        return github.upload(release, file)


def copy_new(github: GitHub, folder: Path, public_key: str) -> list[str]:
    """Brings GitHub up to date: the newest KEEP backups. Old copies go only after the new ones have arrived."""
    github.check()  # every time, in case someone makes the repository public
    release = github.release()
    there = github.copies(release)
    here = {f"{f.name}.age": f for f in folder.iterdir() if DAILY.fullmatch(f.name)}
    keep = sorted({*there, *here}, reverse=True)[:KEEP]  # the names sort by date
    sent = [name for name in keep if name not in there]
    for name in sent:
        send(github, release, here[name], public_key)
        log.info("%s copied to GitHub", name)
    for name in there.keys() - set(keep):
        github.delete(there[name])
    return sent


def status(github: GitHub | None, today: date) -> str:
    if not github:
        return "Backups are only on this server. To copy them to GitHub: ./dev backup github"
    try:
        there = github.copies(github.release())
    except GitHubError as exc:
        return f"PROBLEM: can't reach the backups on GitHub ({exc})."
    if not there:
        return "PROBLEM: there is no backup on GitHub yet. See ./dev logs offsite"
    newest = COPY.fullmatch(max(there))[1]
    late = date.fromisoformat(newest) < today - timedelta(days=1)
    return f"{'PROBLEM: backups on GitHub are late' if late else 'Backups on GitHub'}: {len(there)}, the newest from {newest}"


def connect() -> GitHub | None:
    s = settings()
    return GitHub(s.backup_repo, s.backup_token) if s.backup_repo and s.backup_token and s.backup_key else None


def setup() -> None:
    """Asks for the repository and the token, makes a key, and proves with one backup that the way back works."""
    dumps = sorted(f for f in BACKUPS.iterdir() if DAILY.fullmatch(f.name))
    if not dumps:
        sys.exit("There is no daily backup yet. Run ./dev up and try again in a minute.")
    repo = input("The private repository (such as yourname/jobs-backups): ").strip()
    repo = repo.removeprefix("https://github.com/").removesuffix("/").removesuffix(".git")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo, re.ASCII):
        sys.exit("That isn't a repository name. Nothing was saved.")
    token = getpass.getpass("The access token (starts with github_pat_; it stays invisible): ").strip()
    if not re.fullmatch(r"github_pat_\w+", token, re.ASCII):
        sys.exit("That isn't a fine-grained token. Other kinds open all your repositories. Nothing was saved.")
    github, public_key = GitHub(repo, token), settings().backup_key
    try:
        github.check()
        release = github.release()
        if public_key and repo == settings().backup_repo:
            print("The encryption key stays the same.")
            copy_new(github, BACKUPS, public_key)
        else:
            if github.copies(release):
                sys.exit("This repository already has backups that another key opens. Please make a new one. Nothing was saved.")
            public_key = first_copy(github, release, dumps[-1])
    except GitHubError as exc:
        hints = {
            "401": "GitHub doesn't accept this token.",
            "403": "The token needs the permission Contents: Read and write.",
            "404": "Is the name right, and was this repository selected for the token?",
            "422": "Is the repository empty? Add a README to it.",
        }
        sys.exit(f"GitHub said: {exc}. {hints.get(str(exc)[:3], '')} Nothing was saved.")
    for name, value in (("BACKUP_REPO", repo), ("BACKUP_TOKEN", token), ("BACKUP_KEY", public_key)):
        save_setting(name, value)
    print(f"Connected. The newest {KEEP} daily backups will be at https://github.com/{repo}/releases")


def first_copy(github: GitHub, release: int, dump: Path) -> str:
    public_key, secret_key = new_key()
    print(f"\nThis key opens your backups:\n\n  {secret_key}\n")
    print("Save it in your password manager now. It isn't kept on this server and can't be shown again.")
    print("Without it, nobody can open the copies on GitHub.\n")
    while getpass.getpass("Paste it back from your password manager (it stays invisible): ").strip() != secret_key:
        print("That isn't the same key. Please try again, or press Ctrl+C to stop.")
    print(f"Copying {dump.name} to GitHub and back...")
    asset = send(github, release, dump, public_key)
    try:
        with tempfile.TemporaryDirectory() as folder:
            copy, opened = Path(folder) / "copy", Path(folder) / "opened"
            github.download(asset, copy)
            decrypt(copy, opened, secret_key)
            if sha256(opened) != sha256(dump):
                raise GitHubError("the copy came back different")
    except BaseException:  # leave nothing behind that a second try would stumble over
        github.delete(asset)
        raise
    print("It came back from GitHub, your key opened it, and it's identical to the original.")
    return public_key


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    match sys.argv[1:]:
        case ["setup"]:
            try:
                setup()
            except (KeyboardInterrupt, EOFError):
                sys.exit("\nStopped. Nothing was saved.")
        case ["status"]:
            print(status(connect(), datetime.now(UTC).date()))
        case _:
            github = connect()
            if not github:
                log.warning("backups stay on this server: GitHub isn't connected yet (./dev backup github)")
            while True:
                try:
                    if github:
                        copy_new(github, BACKUPS, settings().backup_key)
                except Exception as exc:
                    log.error("BACKUP NOT COPIED TO GITHUB, trying again in an hour: %s", exc)
                time.sleep(3600)


if __name__ == "__main__":
    main()
