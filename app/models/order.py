"""
Models: Order - đơn hàng chốt bởi AI (nhân viên sẽ tạo thủ công trên Pancake POS)
"""
from datetime import datetime
from enum import Enum as PyEnum
from sqlalchemy import String, Integer, Float, Boolean, DateTime, Text, Enum, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base


class OrderStatus(str, PyEnum):
    PENDING_STAFF = "pending_staff"      # Chờ nhân viên lên đơn
    STAFF_PROCESSING = "staff_processing"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("conversations.id"), nullable=False, index=True
    )
    # Thông tin khách hàng
    customer_name: Mapped[str] = mapped_column(String(500), nullable=True)
    customer_phone: Mapped[str] = mapped_column(String(50), nullable=True)
    customer_address: Mapped[str] = mapped_column(Text, nullable=True)
    # Chi tiết đơn hàng (JSON text)
    product_code: Mapped[str] = mapped_column(String(100), nullable=True, index=True)
    items_json: Mapped[str] = mapped_column(Text, nullable=True)
    total_amount: Mapped[float] = mapped_column(Float, nullable=True)
    shipping_fee: Mapped[float] = mapped_column(Float, default=0)
    confirmed_price: Mapped[float] = mapped_column(Float, nullable=True)
    # Trạng thái
    status: Mapped[str] = mapped_column(
        Enum(OrderStatus), default=OrderStatus.PENDING_STAFF
    )
    telegram_notified: Mapped[bool] = mapped_column(Boolean, default=False)
    telegram_message_id: Mapped[str] = mapped_column(String(255), nullable=True)
    # Thời gian
    closed_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # Ghi chú AI
    ai_summary: Mapped[str] = mapped_column(Text, nullable=True)

    conversation: Mapped["Conversation"] = relationship("Conversation", back_populates="order")  # type: ignore
