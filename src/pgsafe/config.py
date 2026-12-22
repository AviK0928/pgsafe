import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

"""Config file or env is unusable"""
class ConfigError(Exception):
    pass

def _check_env_name(value: str) -> str:
    if not  re.fullmatch(r"[A-Z_][A-Z0-9_]*", value):
        raise ValueError(
            "Must be the NAME of an Env_variable, in caps not secret itself"
        )
    return value

def _check_slug(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", value):
        raise ValueError("Use only lowercase letters, digits and '-' and '_'")
    return value

def _check_prefix(value: str) -> str:
    prefix = value.strip("/")
    if prefix and not re.fullmatch(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*", prefix):
        raise ValueError("Use only letters, digits, '-' and '_', separated by single '/'")
    return prefix


def _check_endpoint(value: str) -> str:
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname:
        raise ValueError("must be a full https:// URL")
    if url.username or url.password:
        raise ValueError("must not contain credentials")
    if url.path.strip("/") or url.query or url.fragment:
        raise ValueError("must not have a path; put the bucket name in 'bucket'")
    return value.rstrip("/")

EnvName = Annotated[str, AfterValidator(_check_env_name)]
Slug = Annotated[str, AfterValidator(_check_slug)]
NonEmptyStr = Annotated[str, Field(min_length=1)]

def _require_unique(names: Iterable[str]) -> None:
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise ValueError(f"Duplicate {name}")
        seen.add(name)

"""Shared settings: unknown keys are errors and instances are read only"""
class _Model(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
        hide_input_in_errors=True
    )

"""Sql query run against the restored DB"""
class CheckConfig(_Model):
    name: Slug
    sql: NonEmptyStr
    expect: Literal["non_empty", "equals"]
    value: StrictStr | StrictInt | None = None

    @model_validator(mode="after")
    def _value_matches_expect(self) -> Self:
        if self.expect == "equals" and self.value is None:
            raise ValueError("expect: equals need a value")
        if self.expect == "non_empty" and self.value is not None:
            raise ValueError("value only makes sense with expect: equals")
        return self

"""One DB to backup, name is part of storage key"""
class DatabaseConfig(_Model):
    name: Slug
    host: NonEmptyStr
    port: int = Field(default=5432, ge=1, le=65535)
    dbname: NonEmptyStr
    user: NonEmptyStr
    password_env: EnvName
    checks: tuple[CheckConfig, ...] = ()

    @field_validator("checks")
    @classmethod
    def _unique_checks(cls, checks: tuple[CheckConfig, ...]) -> tuple[CheckConfig, ...]:
        _require_unique(check.name for check in checks)
        return checks

"""Cloudflare R2"""
class R2Config(_Model):
    endpoint_url: Annotated[str, AfterValidator(_check_endpoint)]
    bucket: NonEmptyStr
    prefix: Annotated[str, AfterValidator(_check_prefix)] = ""
    access_key_env: EnvName
    secret_key_env: EnvName

"""Local directory for dev and tests only"""
class LocalConfig(_Model):
    path: Path

"""Location of backups, exactly one of R2 or local"""
class StoreConfig(_Model):
    r2: R2Config | None = None
    local: LocalConfig | None = None

    @model_validator(mode="after")
    def _exactly_one(self)->Self:
        if(self.r2 is None) == (self.local is None):
            raise ValueError("Set either R2 or local")
        return self

"""Throwaway postgres that backups are restored into"""
class VerifyConfig(_Model):
    enabled: bool
    url_env: EnvName | None = None

    @model_validator(mode="after")
    def _url_when_enabled(self)->Self:
        if self.enabled and self.url_env is None:
            raise ValueError("url_env required for verification")
        return self

"""Retention policy, at least one is always kept"""
class RetentionConfig(_Model):
    keep_last: int = Field(ge=1)
    keep_daily: int = Field(default=0, ge=0)
    keep_weekly: int = Field(default=0, ge=0)
    keep_monthly: int = Field(default=0, ge=0)

"""Age encryption: recipient encrypts, identity decrypts"""
class EncryptConfig(_Model):
    enabled: bool = False
    recipient_env: EnvName | None = None
    identity_env: EnvName | None = None

    @model_validator(mode="after")
    def _recipient_when_enabled(self)->Self:
        if self.enabled and self.recipient_env is None:
            raise ValueError("recipient_env required for encryption")
        return self

"""Failure webhook and success heartbeat"""
class NotifyConfig(_Model):
    webhook_url_env: EnvName | None = None
    heartbeat_url_env: EnvName | None = None

"""The entire config file"""
class Config(_Model):
    databases: tuple[DatabaseConfig, ...]
    storage: StoreConfig
    verify: VerifyConfig
    retention: RetentionConfig
    encryption: EncryptConfig = EncryptConfig()
    notify: NotifyConfig = NotifyConfig()

    @field_validator("databases")
    @classmethod
    def _check_databases(cls, databases: tuple[DatabaseConfig, ...]) -> tuple[DatabaseConfig, ...]:
        if not databases:
            raise ValueError("must have at least one database")
        _require_unique(database.name for database in databases)
        return databases

    @model_validator(mode="after")
    def _can_decrypt_to_verify(self)->Self:
        if self.verify.enabled and self.encryption.enabled and not self.encryption.identity_env:
            raise ValueError("Encryption.identity_env is required for verification of "
                             "encrypted DBs")
        return self


"""Read and validate YAML config file or raise ConfigError wherever issue occurs"""
def load_config(path: Path) -> Config:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as error:
        raise ConfigError(f"Cannot read {path}: {type(error).__name__}") from None
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        where = f" near line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ConfigError(f"{path} is not valid YAML{where}") from None

    try:
        return Config.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"Invalid config {path}:\n{_describe(error)}") from None

"""One line per problem: where it is and what is wrong"""
def _describe(error: ValidationError) -> str:
    lines = []
    for item in error.errors(include_url=False, include_context=False, include_input=False):
        location = ".".join(str(part) for part in item["loc"]) or "config"
        lines.append(f"  - {location}: {item['msg'].removeprefix('Value error, ')}")
    return "\n".join(lines)

"""Reads secrets from env"""
def resolve_secret(name: str, env:Mapping[str, str]=os.environ) -> SecretStr:
    value = env.get(name, "")
    if not value.strip():
        raise ConfigError(f"Secret '{name}' is not set or is empty")
    return SecretStr(value)