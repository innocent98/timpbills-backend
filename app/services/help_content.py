"""Help centre content (UI gap 17): FAQ and support contacts.

The content lives in ``app/content/help.json`` so the wording changes with a
backend deploy, never an app release. It is validated strictly on load (a
bad file fails ``test_the_shipped_file_is_valid`` in CI, not users) and cached
for the life of the process.
"""

import hashlib
import json
from functools import lru_cache
from pathlib import Path

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

CONTENT_PATH = str(Path(__file__).resolve().parent.parent / "content" / "help.json")

_ID = r"^[a-z0-9][a-z0-9_-]{0,39}$"


class HelpContentInvalid(Exception):
    """The content file is missing, not JSON, or breaks the schema."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Contacts(_Strict):
    email: EmailStr | None = None
    # E.164, for tel: links; phone_display is the human form.
    phone: str | None = Field(default=None, pattern=r"^\+[1-9][0-9]{7,14}$")
    phone_display: str | None = Field(default=None, max_length=40)
    whatsapp_url: str | None = Field(default=None, pattern=r"^https://wa\.me/[0-9]{8,15}$")
    hours: str | None = Field(default=None, max_length=120)


class Category(_Strict):
    id: str = Field(pattern=_ID)
    title: str = Field(min_length=1, max_length=60)


class Faq(_Strict):
    id: str = Field(pattern=_ID)
    category: str
    question: str = Field(min_length=1, max_length=200)
    # Plain text; paragraphs separated by a blank line. No HTML or markdown.
    answer: str = Field(min_length=1, max_length=2000)

    @field_validator("question", "answer")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be blank")
        return v


class HelpContent(_Strict):
    version: str = Field(min_length=1, max_length=40)
    contacts: Contacts
    categories: list[Category]
    faqs: list[Faq]

    @model_validator(mode="after")
    def _consistent(self) -> "HelpContent":
        cat_ids = [c.id for c in self.categories]
        if len(set(cat_ids)) != len(cat_ids):
            raise ValueError("duplicate category id")
        faq_ids = [f.id for f in self.faqs]
        if len(set(faq_ids)) != len(faq_ids):
            raise ValueError("duplicate faq id")
        unknown = {f.category for f in self.faqs} - set(cat_ids)
        if unknown:
            raise ValueError(f"faq category not in categories: {sorted(unknown)}")
        return self


def load_help_content(path: str) -> HelpContent:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return HelpContent.model_validate(raw)
    except (OSError, ValueError, ValidationError) as exc:
        raise HelpContentInvalid(str(exc)) from exc


class Served(BaseModel):
    content: HelpContent
    etag: str


@lru_cache(maxsize=1)
def current_served() -> Served:
    content = load_help_content(CONTENT_PATH)
    body = content.model_dump_json().encode()
    return Served(content=content, etag='"' + hashlib.sha256(body).hexdigest()[:16] + '"')


def current() -> HelpContent:
    return current_served().content


current.cache_clear = current_served.cache_clear  # type: ignore[attr-defined]
