from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class AsyncChatMessageRequest(BaseModel):
    client_message_id: UUID
    message_type: Literal["text", "sticker"]
    text: str = Field(default="", max_length=10000)
    sticker_id: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def validate_content(self):
        clean_text = self.text.strip()
        clean_sticker_id = self.sticker_id.strip()
        if self.message_type == "text":
            if not clean_text:
                raise ValueError("Text message must not be empty")
            if clean_sticker_id:
                raise ValueError("Text message cannot include sticker_id")
        else:
            if not clean_sticker_id:
                raise ValueError("Sticker message requires sticker_id")
            if clean_text:
                raise ValueError("Sticker message cannot include text")
        return self


class ChatContentPart(BaseModel):
    type: Literal["text", "sticker"]
    text: str = ""
    sticker_id: str = ""
    url: str = ""


class ChatSource(BaseModel):
    title: str
    url: str
    snippet: str = ""
    published_at: str | None = None


class ClearChatResponse(BaseModel):
    deleted_messages: int
    reset_conversations: int


class ChatHistoryMessageResponse(BaseModel):
    message_id: int
    stable_message_id: str = ""
    client_message_id: str = ""
    role: Literal["user", "assistant"]
    message_type: str
    content: str
    content_parts: list[ChatContentPart] = Field(default_factory=list)
    sources: list[ChatSource] = Field(default_factory=list)
    agent_turn_id: str = ""
    reply_group_id: str = ""
    sequence_in_group: int = 0
    in_reply_to_message_id: int | None = None
    conversation_channel: str | None = None
    producer: str = ""
    visibility: str = "main_chat"
    created_at: datetime


class ChatHistoryResponse(BaseModel):
    conversation_id: str
    items: list[ChatHistoryMessageResponse] = Field(default_factory=list)
    has_more: bool
    next_before_id: int | None = None
    next_after_id: int | None = None


class ChatDetailContentPart(BaseModel):
    type: Literal["text", "sticker", "image"]
    text: str = ""
    sticker_id: str = ""
    url: str = ""


class ChatMessageDetailResponse(BaseModel):
    message_id: str
    role: Literal["user", "assistant"]
    message_type: str
    content: str
    content_parts: list[ChatDetailContentPart] = Field(default_factory=list)
    sources: list[ChatSource] = Field(default_factory=list)
    conversation_channel: str | None = None
    producer: str = ""
    created_at: datetime


class ChatAcceptedTurnResponse(BaseModel):
    turn_id: str
    status: str


class ChatMessageAcceptedResponse(BaseModel):
    conversation_id: str
    message: ChatHistoryMessageResponse
    turn: ChatAcceptedTurnResponse
    replayed: bool = False


class ChatConfirmationResponse(BaseModel):
    confirmation_id: str
    status: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    effect_type: str
    created_at: datetime
    expires_at: datetime
    result_status: str | None = None
    result_error: str | None = None
    result_data: dict[str, Any] = Field(default_factory=dict)
