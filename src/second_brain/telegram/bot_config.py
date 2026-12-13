import os
import re
from dataclasses import dataclass

MAX_TELEGRAM_ID = (1 << 52) - 1
BOT_CREDENTIAL = re.compile(r"([0-9]{1,16}):[A-Za-z0-9_-]{20,128}")


@dataclass(frozen=True)
class BotConfig:
    bot_id: int
    username: str
    owner_user_id: int

    def __post_init__(self) -> None:
        if not (0 < self.bot_id <= MAX_TELEGRAM_ID and 0 < self.owner_user_id <= MAX_TELEGRAM_ID):
            raise ValueError("Invalid Telegram bot or owner identifier")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", self.username):
            raise ValueError("Invalid Telegram bot username")

    @classmethod
    def from_env(cls) -> "BotConfig | None":
        bot_id = os.environ.get("SECOND_BRAIN_PERSONAL_BOT_ID", "")
        username = os.environ.get("SECOND_BRAIN_PERSONAL_BOT_USERNAME", "")
        owner_id = os.environ.get("SECOND_BRAIN_PERSONAL_BOT_OWNER_ID", "")
        if not (bot_id or username or owner_id):
            return None
        if not re.fullmatch(r"[0-9]{1,16}", bot_id) or not re.fullmatch(r"[0-9]{1,16}", owner_id):
            raise ValueError("Set both numeric identifiers for the Telegram personal bot")
        return cls(int(bot_id), username, int(owner_id))


def matches_bot_credential(config: BotConfig, credential: str) -> bool:
    match = BOT_CREDENTIAL.fullmatch(credential)
    return match is not None and int(match[1]) == config.bot_id
