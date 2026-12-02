"""
Models: Product và ProductVariant
"""
from datetime import datetime
from sqlalchemy import String, Integer, Float, Boolean, DateTime, Text, ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base


class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pancake_product_id: Mapped[str] = mapped_column(String(255), nullable=True, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=True, index=True)  # Mã sản phẩm (VD: V150, DMT65)
    name: Mapped[str] = mapped_column(String(1000), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=True)
    auto_reply_template: Mapped[str] = mapped_column(Text, nullable=True)  # Tin nhắn tự động theo mã SP
    price: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    original_price: Mapped[float] = mapped_column(Float, nullable=True)
    shipping_fee: Mapped[float] = mapped_column(Float, default=0)
    warranty_policy: Mapped[str] = mapped_column(Text, nullable=True)
    return_policy: Mapped[str] = mapped_column(Text, nullable=True)
    image_url: Mapped[str] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    stock_quantity: Mapped[int] = mapped_column(Integer, nullable=True)
    tags: Mapped[str] = mapped_column(Text, nullable=True)  # JSON list of tags
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    variants: Mapped[list["ProductVariant"]] = relationship(
        "ProductVariant", back_populates="product"
    )

    __table_args__ = (
        Index("ix_product_name", "name"),
        Index("ix_product_active", "is_active"),
    )

    def to_knowledge_text(self) -> str:
        """Chuyển thành văn bản để đưa vào prompt AI"""
        title = f"[{self.code}] {self.name}" if self.code else self.name
        lines = [f"Sản phẩm: {title}"]
        lines.append(f"Giá: {self.price:,.0f} VNĐ")
        if self.description:
            lines.append(f"Mô tả: {self.description}")
        if self.shipping_fee:
            lines.append(f"Phí vận chuyển: {self.shipping_fee:,.0f} VNĐ")
        if self.warranty_policy:
            lines.append(f"Bảo hành: {self.warranty_policy}")
        if self.return_policy:
            lines.append(f"Đổi trả: {self.return_policy}")
        if self.variants:
            colors = set(v.color for v in self.variants if v.color)
            sizes = set(v.size for v in self.variants if v.size)
            if colors:
                lines.append(f"Màu sắc: {', '.join(colors)}")
            if sizes:
                lines.append(f"Kích thước: {', '.join(sizes)}")
        if self.stock_quantity is not None:
            status = "Còn hàng" if self.stock_quantity > 0 else "Hết hàng"
            lines.append(f"Tình trạng: {status}")
        return "\n".join(lines)


class ProductVariant(Base):
    __tablename__ = "product_variants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("products.id"), nullable=False, index=True
    )
    pancake_variant_id: Mapped[str] = mapped_column(String(255), nullable=True)
    color: Mapped[str] = mapped_column(String(255), nullable=True)
    size: Mapped[str] = mapped_column(String(255), nullable=True)
    sku: Mapped[str] = mapped_column(String(255), nullable=True)
    price: Mapped[float] = mapped_column(Float, nullable=True)
    stock_quantity: Mapped[int] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    product: Mapped["Product"] = relationship("Product", back_populates="variants")
