"""
Models: Conversation và Message
"""
from datetime import datetime
from enum import Enum as PyEnum
from sqlalchemy import (
    String, Integer, Boolean, DateTime, Text, Enum, ForeignKey, Index
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base


class ConversationStatus(str, PyEnum):
    AI_ACTIVE = "ai_active"           # AI đang xử lý
    STAFF_ACTIVE = "staff_active"     # Nhân viên đang xử lý
    AI_DISABLED = "ai_disabled"       # Nhân viên tắt AI thủ công
    CLOSED_ORDER = "closed_order"     # Đã chốt đơn, chờ nhân viên lên đơn
    ESCALATED = "escalated"           # Chuyển nhân viên do vấn đề phức tạp
    IDLE = "idle"                     # Không hoạt động


class MessageSender(str, PyEnum):
    CUSTOMER = "customer"
    AI = "ai"
    STAFF = "staff"
    SYSTEM = "system"


class Language(str, PyEnum):
    VIETNAMESE = "vi"
    LAO = "lo"
    UNKNOWN = "unknown"


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pancake_conversation_id: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    page_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    customer_fb_id: Mapped[str] = mapped_column(String(255), nullable=True)
    customer_name: Mapped[str] = mapped_column(String(500), nullable=True)
    customer_phone: Mapped[str] = mapped_column(String(50), nullable=True)
    customer_address: Mapped[str] = mapped_column(Text, nullable=True)
    detected_language: Mapped[str] = mapped_column(
        Enum(Language), default=Language.UNKNOWN
    )
    status: Mapped[str] = mapped_column(
        Enum(ConversationStatus), default=ConversationStatus.AI_ACTIVE
    )
    ai_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    first_customer_message_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    last_customer_message_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    last_staff_message_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    last_ai_message_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    last_followup_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    order_notified: Mapped[bool] = mapped_column(Boolean, default=False)
    telegram_message_id: Mapped[str] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    messages: Mapped[list["Message"]] = relationship(
        "Message", back_populates="conversation", order_by="Message.created_at"
    )
    order: Mapped["Order"] = relationship(  # type: ignore
        "Order", back_populates="conversation", uselist=False
    )

    __table_args__ = (
        Index("ix_conv_page_status", "page_id", "status"),
        Index("ix_conv_customer", "customer_fb_id"),
    )


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("conversations.id"), nullable=False, index=True
    )
    pancake_message_id: Mapped[str] = mapped_column(String(255), nullable=True, unique=True)
    sender: Mapped[str] = mapped_column(Enum(MessageSender), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    raw_payload: Mapped[str] = mapped_column(Text, nullable=True)  # JSON gốc từ Pancake
    processed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    conversation: Mapped["Conversation"] = relationship("Conversation", back_populates="messages")

    __table_args__ = (
        Index("ix_msg_conv_time", "conversation_id", "created_at"),
    )
