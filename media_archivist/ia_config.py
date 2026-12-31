"""The settings that the ``ia configure`` command of ``internetarchive`` saves."""
from __future__ import annotations

import configparser
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional, Tuple


@dataclass(frozen=True)
class IAConfig:
    host: str = "archive.org"
    user_agent_suffix: str = ""
    #: ``[logging]``: no level, no log
    log_level: str = ""
    log_file: str = "internetarchive.log"
    log_to_stdout: bool = False
    access: str = field(default="", repr=False)
    secret: str = field(default="", repr=False)
    #: name -> (value, domain, path)
    cookies: Dict[str, Tuple[str, str, str]] = field(default_factory=dict, repr=False)

    @property
    def base_url(self) -> str:
        # ``general.secure`` is not read: ``internetarchive`` takes the text
        # "False" as true, so ``ia`` always uses https
        return f"https://{self.host}"


def is_archive_org(host: str) -> bool:
    host = host.lstrip(".")
    return host == "archive.org" or host.endswith(".archive.org")


def config_file() -> Optional[Path]:
    """The first of the places that ``ia`` looks in that holds a file."""
    home = Path.home()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not xdg.is_absolute():
        xdg = home / ".config"
    places = [Path(os.environ["IA_CONFIG_FILE"])] if os.environ.get("IA_CONFIG_FILE") else []
    places += [xdg / "internetarchive" / "ia.ini", home / ".config" / "ia.ini", home / ".ia"]
    return next((place for place in places if place.is_file()), None)


def _secret(value: str, setting: str) -> str:
    """A value that can go in a header, which holds latin-1 only. The error
    names the setting and never quotes the value: an error of the HTTP library
    would."""
    value = value.strip()
    if value.isprintable():
        try:
            value.encode("latin-1")
            return value
        except UnicodeEncodeError:
            pass
    raise ValueError(f"{setting} holds a character that an HTTP header cannot carry")


def _cookie(name: str, raw: str, setting: str) -> Optional[Tuple[str, str, str]]:
    """``value; domain=...; path=...`` of one cookie, or ``None`` when it has no
    value or belongs to a site that is not archive.org."""
    value, *attributes = raw.split(";")
    given = dict(item.strip().split("=", 1) for item in attributes if "=" in item)
    domain = given.get("domain", ".archive.org")
    if not value.strip() or not is_archive_org(domain):
        return None
    _secret(name, setting)
    return _secret(value, setting), domain, given.get("path", "/")


def load_config() -> IAConfig:
    """The config file, with ``IA_ACCESS_KEY_ID`` and ``IA_SECRET_ACCESS_KEY``
    in place of its keys when they are set."""
    parser = configparser.RawConfigParser()
    path = config_file()
    try:
        if path:
            parser.read(path)
    except (configparser.Error, ValueError):
        # the parser quotes the bad line, which can hold a key
        raise ValueError(f"cannot read the archive.org settings in {path}") from None

    def get(section: str, key: str) -> str:
        return parser.get(section, key, fallback=None) or ""

    access, secret = get("s3", "access"), get("s3", "secret")
    access_from, secret_from = f"[s3] access in {path}", f"[s3] secret in {path}"
    env = os.environ.get("IA_ACCESS_KEY_ID"), os.environ.get("IA_SECRET_ACCESS_KEY")
    if any(env):
        if not all(env):
            raise ValueError("set both IA_ACCESS_KEY_ID and IA_SECRET_ACCESS_KEY, or neither")
        access, secret = env
        access_from, secret_from = "IA_ACCESS_KEY_ID", "IA_SECRET_ACCESS_KEY"
    host = get("general", "host") or "archive.org"
    if "archive.org" not in host:
        host += ".archive.org"
    cookies = {}
    for name, raw in (parser.items("cookies") if parser.has_section("cookies") else []):
        cookie = _cookie(name, raw or "", f"[cookies] {name} in {path}")
        if cookie:
            cookies[name] = cookie
    return IAConfig(host=host,
                    user_agent_suffix=get("general", "user_agent_suffix"),
                    log_level=get("logging", "level"),
                    log_file=get("logging", "file") or "internetarchive.log",
                    # ``ia`` takes any text as true, "false" included
                    log_to_stdout=bool(get("logging", "log_to_stdout")),
                    access=_secret(access, access_from),
                    secret=_secret(secret, secret_from), cookies=cookies)
