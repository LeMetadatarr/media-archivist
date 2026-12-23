"""The settings that the ``ia configure`` command of ``internetarchive`` saves."""
from __future__ import annotations

import configparser
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

_COOKIES = ("logged-in-user", "logged-in-sig")


@dataclass(frozen=True)
class IAConfig:
    host: str = "archive.org"
    secure: bool = True
    user_agent_suffix: str = ""
    access: str = field(default="", repr=False)
    secret: str = field(default="", repr=False)
    cookies: Dict[str, str] = field(default_factory=dict, repr=False)

    @property
    def base_url(self) -> str:
        return f"{'https' if self.secure else 'http'}://{self.host}"


def config_file() -> Optional[Path]:
    """The first of the places that ``ia`` looks in that holds a file."""
    home = Path.home()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not xdg.is_absolute():
        xdg = home / ".config"
    places = [Path(os.environ["IA_CONFIG_FILE"])] if os.environ.get("IA_CONFIG_FILE") else []
    places += [xdg / "internetarchive" / "ia.ini", home / ".config" / "ia.ini", home / ".ia"]
    return next((place for place in places if place.is_file()), None)


def _secret(value: str) -> str:
    """A value that can go in a header. The error never quotes it: an error of
    the HTTP library would."""
    value = value.strip()
    if not (value.isascii() and value.isprintable()):
        raise ValueError("an archive.org key or cookie holds a character that a header cannot carry")
    return value


def load_config() -> IAConfig:
    """The config file, with ``IA_ACCESS_KEY_ID`` and ``IA_SECRET_ACCESS_KEY``
    in place of its keys when they are set."""
    parser = configparser.RawConfigParser()
    path = config_file()
    try:
        if path:
            parser.read(path)
        secure = parser.getboolean("general", "secure", fallback=True)
    except (configparser.Error, ValueError):
        # the parser quotes the bad line, which can hold a key
        raise ValueError(f"cannot read the archive.org settings in {path}") from None

    def get(section: str, key: str) -> str:
        return parser.get(section, key, fallback=None) or ""

    access, secret = get("s3", "access"), get("s3", "secret")
    env = os.environ.get("IA_ACCESS_KEY_ID"), os.environ.get("IA_SECRET_ACCESS_KEY")
    if any(env):
        if not all(env):
            raise ValueError("set both IA_ACCESS_KEY_ID and IA_SECRET_ACCESS_KEY, or neither")
        access, secret = env
    host = get("general", "host") or "archive.org"
    if "archive.org" not in host:
        host += ".archive.org"
    cookies = {name: _secret(get("cookies", name).split(";")[0])
               for name in _COOKIES if get("cookies", name)}
    return IAConfig(host=host, secure=secure,
                    user_agent_suffix=get("general", "user_agent_suffix"),
                    access=_secret(access), secret=_secret(secret), cookies=cookies)
