"""
Models: StaffControl - quản lý quyền nhân viên theo conversation
"""
from datetime import datetime
from sqlalchemy import String, Integer, Boolean, DateTime, Text
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class StaffControl(Base):
    __tablename__ = "staff_controls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pancake_conversation_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True, unique=True)
    # Nhân viên có đang xử lý không
    staff_active: Mapped[bool] = mapped_column(Boolean, default=False)
    # Nhân viên đã tắt AI thủ công
    ai_manually_disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # Thời điểm nhân viên gửi tin nhắn gần nhất
    last_staff_action_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    # Tên nhân viên đang xử lý
    staff_name: Mapped[str] = mapped_column(String(500), nullable=True)
    # Ghi chú
    note: Mapped[str] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
