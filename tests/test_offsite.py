"""Copies of the backups on GitHub. GitHub is a stand-in here; the encryption is real."""

import hashlib
import json
from datetime import date

import httpx
import pytest

from app import offsite
from app.offsite import GitHub, GitHubError, copy_new, decrypt, encrypt, new_key, setup, status

TOKEN = "github_pat_" + "a1" * 20


class FakeGitHub:
    def __init__(self):
        self.private, self.empty, self.down, self.damage = True, False, False, False
        self.release = None
        self.assets: dict[int, dict] = {}
        self.files: dict[int, bytes] = {}
        self.storage_saw_token = None
        self.next_id = 1

    def names(self) -> list[str]:
        return sorted(a["name"] for a in self.assets.values())

    def add(self, name: str, content: bytes = b"old", state: str = "uploaded") -> dict:
        asset = {"id": self.next_id, "name": name, "size": len(content), "state": state,
                 "digest": "sha256:" + hashlib.sha256(content).hexdigest()}  # fmt: skip
        self.assets[self.next_id], self.files[self.next_id] = asset, content
        self.next_id += 1
        return asset

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("secret address")
        if request.url.host == "storage.example":
            self.storage_saw_token = "authorization" in request.headers
            return httpx.Response(200, content=self.files[int(request.url.path.strip("/"))])
        if request.headers["authorization"] != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"message": "Bad credentials"})
        assert request.url.path.startswith("/repos/me/backups")
        path = request.url.path.removeprefix("/repos/me/backups")
        match request.method, path.strip("/").split("/"):
            case "GET", [""]:
                return httpx.Response(200, json={"private": self.private})
            case "GET", ["releases", "tags", "backups"]:
                return httpx.Response(200, json=self.release) if self.release else httpx.Response(404, json={"message": "Not Found"})
            case "POST", ["releases"]:
                if self.empty:
                    return httpx.Response(422, json={"message": "Repository is empty."})
                self.release = {"id": 77, **json.loads(request.content)}
                return httpx.Response(201, json=self.release)
            case "GET", ["releases", "77", "assets"]:
                return httpx.Response(200, json=list(self.assets.values()))
            case "POST", ["releases", "77", "assets"]:
                assert request.url.host == "uploads.github.com"
                assert int(request.headers["content-length"]) == len(request.content)  # GitHub refuses anything else
                name = request.url.params["name"]
                if name in self.names():
                    return httpx.Response(422, json={"message": "Validation Failed"})
                return httpx.Response(201, json=self.add(name, request.content[:-1] if self.damage else request.content))
            case "GET", ["releases", "assets", number]:
                return httpx.Response(302, headers={"location": f"https://storage.example/{number}"})
            case "DELETE", ["releases", "assets", number]:
                del self.assets[int(number)]
                return httpx.Response(204)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")


@pytest.fixture
def fake():
    return FakeGitHub()


@pytest.fixture
def github(fake):
    return GitHub("me/backups", TOKEN, httpx.MockTransport(fake))


@pytest.fixture(scope="module")
def keys():
    return new_key()


def backups(folder, *days: int):
    for day in days:
        (folder / f"jobs-2026-12-{day:02}.dump").write_bytes(b"people and jobs %d" % day * 1000)


def copies(*days: int) -> list[str]:
    return [f"jobs-2026-12-{day:02}.dump.age" for day in days]


def test_only_the_secret_key_opens_a_copy(tmp_path, keys):
    public, secret = keys
    backups(tmp_path, 1)
    original, copy, opened = tmp_path / "jobs-2026-12-01.dump", tmp_path / "copy", tmp_path / "opened"
    encrypt(original, copy, public)
    assert b"people" not in copy.read_bytes()
    decrypt(copy, opened, secret)
    assert opened.read_bytes() == original.read_bytes()
    with pytest.raises(Exception, match="age"):
        decrypt(copy, tmp_path / "other", new_key()[1])
    copy.write_bytes(copy.read_bytes()[:-1] + b"x")
    with pytest.raises(Exception, match="age"):  # changed on the way
        decrypt(copy, tmp_path / "changed", secret)


def test_copies_daily_backups_once(tmp_path, fake, github, keys):
    backups(tmp_path, 1, 2)
    for other in ("jobs-2026-12-02-101500.dump", "jobs-2026-12-03.dump.part", "notes.txt"):
        (tmp_path / other).write_text("not a daily backup")
    assert copy_new(github, tmp_path, keys[0]) == copies(2, 1)  # the newest first
    assert fake.names() == copies(1, 2)
    assert all(content.startswith(b"age-encryption.org/v1") for content in fake.files.values())
    assert copy_new(github, tmp_path, keys[0]) == []


def test_keeps_the_newest_seven(tmp_path, fake, github, keys):
    backups(tmp_path, *range(1, 10))
    copy_new(github, tmp_path, keys[0])
    assert fake.names() == copies(*range(3, 10))
    backups(tmp_path, 10)
    fake.add("something-else.zip")
    assert copy_new(github, tmp_path, keys[0]) == copies(10)
    assert fake.names() == [*copies(*range(4, 11)), "something-else.zip"]  # never touches other files


def test_old_backups_do_not_push_out_newer_copies(tmp_path, fake, github, keys):
    for name in copies(*range(10, 17)):
        fake.add(name)
    backups(tmp_path, 5)
    assert copy_new(github, tmp_path, keys[0]) == []
    assert fake.names() == copies(*range(10, 17))


def test_nothing_is_deleted_if_an_upload_fails(tmp_path, fake, github, keys):
    for name in copies(*range(1, 8)):
        fake.add(name)
    backups(tmp_path, 8)
    fake.damage = True
    with pytest.raises(GitHubError, match="damaged"):
        copy_new(github, tmp_path, keys[0])
    assert fake.names() == copies(*range(1, 8))


def test_an_interrupted_upload_is_repeated(tmp_path, fake, github, keys):
    fake.add(copies(1)[0], state="starter")
    backups(tmp_path, 1)
    assert copy_new(github, tmp_path, keys[0]) == copies(1)


def test_refuses_a_public_repository(tmp_path, fake, github, keys):
    backups(tmp_path, 1)
    fake.private = False
    with pytest.raises(GitHubError, match="public"):
        copy_new(github, tmp_path, keys[0])
    assert not fake.assets


def test_status(fake, github):
    today = date(2026, 12, 18)
    assert "only on this server" in status(None, today)
    assert status(github, today).startswith("PROBLEM: there is no backup")
    fake.add(copies(16)[0])
    assert status(github, today).startswith("PROBLEM: backups on GitHub are late")
    fake.add(copies(17)[0])  # today's is made during the day
    assert status(github, today) == "Backups on GitHub: 2, the newest from 2026-12-17"
    fake.down = True
    assert status(github, today) == "PROBLEM: can't reach the backups on GitHub (ConnectError)."


@pytest.fixture
def ask(monkeypatch, tmp_path, fake):
    """Runs the setup with typed answers. The key is pasted back the way it was shown."""
    saved: dict[str, str] = {}
    backups(tmp_path, 1, 2)
    monkeypatch.setattr(offsite, "BACKUPS", tmp_path)
    monkeypatch.setattr(offsite, "save_setting", saved.__setitem__)
    monkeypatch.setattr(offsite, "GitHub", lambda repo, token: GitHub(repo, token, httpx.MockTransport(fake)))

    def run(capsys, repo="https://github.com/me/backups", token=TOKEN, typos=0):
        pasted = iter(["wrong"] * typos)
        shown = []

        def secret(prompt):
            if "token" in prompt:
                return token
            shown.append(capsys.readouterr().out)
            return next(pasted, None) or next(w for w in shown[0].split() if w.startswith("AGE-SECRET-KEY-"))

        monkeypatch.setattr("builtins.input", lambda _: repo)
        monkeypatch.setattr("getpass.getpass", secret)
        setup()
        return saved

    run.saved = saved
    return run


def test_setup_proves_the_way_back(ask, fake, capsys):
    saved = ask(capsys, typos=1)
    assert saved["BACKUP_REPO"] == "me/backups" and saved["BACKUP_TOKEN"] == TOKEN
    assert saved["BACKUP_KEY"].startswith("age1") and "SECRET" not in str(saved)
    assert fake.names() == copies(2)
    assert fake.storage_saw_token is False
    assert "identical" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("change", "message"),
    [({"private": False}, "public"), ({"empty": True}, "Add a README"), ({"damage": True}, "damaged"), ({"down": True}, "ConnectError")],
)
def test_setup_saves_nothing_after_a_problem(ask, fake, capsys, change, message):
    vars(fake).update(change)
    with pytest.raises(SystemExit, match=message):
        ask(capsys)
    assert not ask.saved and not fake.assets


def test_setup_refuses_wide_tokens_and_foreign_backups(ask, fake, capsys):
    with pytest.raises(SystemExit, match="fine-grained"):
        ask(capsys, token="ghp_" + "a" * 36)
    fake.add(copies(1)[0])
    with pytest.raises(SystemExit, match="another key"):
        ask(capsys)
    assert not ask.saved and fake.names() == copies(1)


def test_setup_with_a_new_token_keeps_the_key(ask, fake, capsys, keys, monkeypatch):
    monkeypatch.setattr(offsite.settings(), "backup_repo", "me/backups")
    monkeypatch.setattr(offsite.settings(), "backup_key", keys[0])
    fake.add(copies(1)[0])
    assert ask(capsys)["BACKUP_KEY"] == keys[0]
    assert fake.names() == copies(1, 2)
