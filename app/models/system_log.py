"""
Models: SystemLog - nhật ký hệ thống
"""
from datetime import datetime
from enum import Enum as PyEnum
from sqlalchemy import String, Integer, DateTime, Text, Enum
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class LogLevel(str, PyEnum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class SystemLog(Base):
    __tablename__ = "system_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    level: Mapped[str] = mapped_column(Enum(LogLevel), default=LogLevel.INFO)
    component: Mapped[str] = mapped_column(String(255), nullable=True)  # ai_engine, pancake_inbox, etc.
    conversation_id: Mapped[str] = mapped_column(String(255), nullable=True, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[str] = mapped_column(Text, nullable=True)  # JSON
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class AppSetting(Base):
    """Lưu cấu hình động từ Dashboard (bật/tắt chat lại khách cũ, câu chat, ...)"""
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class FollowupRecord(Base):
    """Theo dõi từng mốc Follow-up (30m / 2h / 4h) & hàng đợi ngoài giờ hoạt động"""
    __tablename__ = "followup_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    pancake_conversation_id: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    customer_name: Mapped[str] = mapped_column(String(255), nullable=True)
    stage: Mapped[str] = mapped_column(String(20), nullable=False, index=True)  # "30m" | "2h" | "4h"
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued", index=True)  # queued | sent | cancelled | failed
    message_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    scheduled_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class CommentRecord(Base):
    """Lưu bình luận Facebook đã xử lý để chống trả lời trùng & hiển thị lịch sử"""
    __tablename__ = "facebook_comments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    comment_id: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    post_id: Mapped[str] = mapped_column(String(255), nullable=True, index=True)
    page_id: Mapped[str] = mapped_column(String(100), nullable=True)
    commenter_id: Mapped[str] = mapped_column(String(255), nullable=True)
    commenter_name: Mapped[str] = mapped_column(String(255), nullable=True)
    comment_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    reply_text: Mapped[str] = mapped_column(Text, nullable=True)
    private_reply_sent: Mapped[int] = mapped_column(Integer, default=0)  # 1 = sent DM
    status: Mapped[str] = mapped_column(String(30), default="replied")  # replied | skipped | failed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
