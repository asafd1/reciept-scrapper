from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Match(StrictModel):
    senders: list[str] = Field(default_factory=list)
    sender_names: list[str] = Field(default_factory=list)
    body_pattern: str | None = None
    subject_pattern: str | None = None

    @model_validator(mode="after")
    def validate_match(self):
        if not (self.senders or self.sender_names or self.body_pattern or self.subject_pattern):
            raise ValueError("A vendor needs at least one matching condition")
        for pattern in (self.body_pattern, self.subject_pattern):
            if pattern:
                re.compile(pattern)
        return self


class Step(StrictModel):
    action: Literal["extract", "template", "request", "navigate", "click", "download", "wait_for"]
    source: str = "body"
    pattern: str | None = None
    group: int = Field(default=1, ge=0)
    decode_base64: bool = False
    target: str = "url"
    value: str | None = None
    selector: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_step(self):
        if self.action == "extract":
            if not self.pattern:
                raise ValueError("extract requires pattern")
            compiled = re.compile(self.pattern)
            if self.group > compiled.groups:
                raise ValueError("extract group exceeds pattern capture groups")
        if self.action in {"template", "request", "navigate"} and not self.value:
            raise ValueError(f"{self.action} requires value")
        if self.action in {"click", "download", "wait_for"} and not self.selector:
            raise ValueError(f"{self.action} requires selector")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.target):
            raise ValueError("Invalid variable name")
        return self


class MetadataRules(StrictModel):
    source: Literal["pdf", "body"] = "pdf"
    issue_date_pattern: str | None = None
    issue_date_format: str = "%d/%m/%Y"
    document_number_pattern: str | None = None

    @model_validator(mode="after")
    def validate_patterns(self):
        for pattern in (self.issue_date_pattern, self.document_number_pattern):
            if pattern and re.compile(pattern).groups < 1:
                raise ValueError("Metadata patterns require a capture group")
        return self


class VendorFlow(StrictModel):
    match: Match
    allowed_hosts: list[str] = Field(default_factory=list)
    steps: list[Step] = Field(default_factory=list, max_length=50)
    timeout: int = Field(default=30, ge=1, le=120)

    @model_validator(mode="after")
    def validate_flow(self):
        if self.steps:
            if not self.allowed_hosts:
                raise ValueError("Scripted flows require allowed_hosts")
            if self.steps[-1].action not in {"request", "download"}:
                raise ValueError("Flow must end with request or download")
        return self


class Recipient(StrictModel):
    greeting_names: list[str] = Field(min_length=1)
    password_secret: str | None = None


class Vendor(VendorFlow):
    recipients: dict[str, Recipient] = Field(default_factory=dict)
    recipient_pattern: str | None = None

    @model_validator(mode="after")
    def validate_recipient_pattern(self):
        if self.recipient_pattern is not None and re.compile(self.recipient_pattern).groups != 1:
            raise ValueError("recipient_pattern requires exactly one capture group")
        return self

    version: Literal[1] = 1
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9.-]{0,99}$")
    name: str
    display_name: str | None = None  # Folder/filename name; may use flow variables.
    vendor_key: str | None = None  # Optional issuer key for shared invoice platforms.
    identity_domains: list[str] = Field(default_factory=list)
    document_type: Literal["bill", "invoice", "receipt", "other"] | None = None
    recurring_bill_days: int | None = Field(default=None, ge=1, le=366)
    metadata: MetadataRules = Field(default_factory=MetadataRules)
    variants: list[VendorFlow] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_identity_domains(self):
        for domain in self.identity_domains:
            if not re.fullmatch(r'(?i)(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}', domain):
                raise ValueError('Invalid identity domain')
        return self
