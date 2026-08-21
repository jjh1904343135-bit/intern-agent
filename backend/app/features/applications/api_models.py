from pydantic import BaseModel, Field


class CreateApplicationRequest(BaseModel):
    cover_letter: str | None = Field(default=None, max_length=2000)


class UpdateApplicationNotesRequest(BaseModel):
    """Manual follow-up notes kept with an application record."""
    platform: str | None = Field(default=None, max_length=120)
    submitted_date: str | None = Field(default=None, max_length=32)
    contact_name: str | None = Field(default=None, max_length=120)
    contact_channel: str | None = Field(default=None, max_length=200)
    feedback: str | None = Field(default=None, max_length=1000)
    next_followup_at: str | None = Field(default=None, max_length=64)
