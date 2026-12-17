from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]
VERSION = "0.1"
SITE_NAME = "Jobs for friends"  # a working title; the crawler doesn't send it to anyone


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    pg_host: str = "127.0.0.1"  # compose.yaml sets the hosts and ports inside Docker
    pg_port: int = 5543
    pg_password: str = ""
    pg_database: str = "jobs"
    meili_host: str = "127.0.0.1"
    meili_port: int = 7711
    meili_key: str = ""
    web_port: int = 8000
    crawler_contact: str = ""
    data_dir: Path = ROOT.parent / "job-aggregator-data"
    jobs_index: str = "jobs"

    # Above this many boards the crawler needs a contact address in its user agent (09 Q1).
    max_targets_without_contact: int = 100
    # The owner may decide to go without one. Site owners then can't reach anyone.
    allow_no_contact: bool = False

    # Feedback goes to this Slack channel. `./dev slack` asks for the token and saves it.
    slack_bot_token: str = ""
    slack_feedback_channel: str = ""  # the channel's ID, such as C0123456789

    # Visitors from the internet sign in with Telegram, or with one shared password (app/web/access.py). Without either,
    # the site is only on this machine.
    site_host: str = ""  # the address without https://
    telegram_client_id: str = ""  # from @BotFather; ./dev telegram asks for both
    telegram_client_secret: str = ""
    telegram_bot_token: str = ""  # for job alerts; ./dev alerts asks for it
    admin_telegram_id: str = ""  # who sees the Admin tab; ./dev admin asks which account it is
    site_password: str = ""
    session_secret: str = ""

    # Encrypted copies of the backups go to this private GitHub repository (app/offsite.py). ./dev backup github asks for it.
    backup_repo: str = ""
    backup_token: str = ""
    backup_key: str = ""  # the public half: it encrypts, but can't open anything

    @property
    def has_telegram(self) -> bool:
        return bool(self.site_host and self.telegram_client_id and self.telegram_client_secret)

    @property
    def has_alerts(self) -> bool:
        return bool(self.site_host and self.telegram_bot_token)

    @property
    def has_password(self) -> bool:
        return len(self.site_password) >= 12 and len(self.session_secret) >= 32

    @property
    def is_public(self) -> bool:
        return self.has_telegram or self.has_password

    @property
    def dsn(self) -> str:
        return f"postgresql://jobs:{self.pg_password}@{self.pg_host}:{self.pg_port}/{self.pg_database}"

    @property
    def meili_url(self) -> str:
        return f"http://{self.meili_host}:{self.meili_port}"

    @property
    def user_agent(self) -> str:
        contact = f" (+{self.crawler_contact})" if self.crawler_contact else ""
        return f"job-aggregator-dev/{VERSION}{contact}"


@lru_cache
def settings() -> Settings:
    return Settings()


def save_setting(name: str, value: str) -> None:
    """Changes one line of .env and leaves the rest alone."""
    path = ROOT / ".env"
    lines = [line for line in path.read_text().splitlines() if not line.startswith(f"{name}=")]
    path.write_text("\n".join([*lines, f"{name}={value}"]) + "\n")
