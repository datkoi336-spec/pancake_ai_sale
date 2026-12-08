"""
Product Service - Quản lý sản phẩm, đồng bộ từ Pancake POS
"""
import csv
import io
import json
import logging
import re
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, delete
from sqlalchemy.orm import selectinload
from app.models.product import Product, ProductVariant

logger = logging.getLogger(__name__)

NON_PRODUCT_SHORTCUTS = {
    "", "diachi", "camket", "sansang", "xaokhach1", "xaokhack2",
    "camon", "xindiachisdt", "free_vanchuyenn", "kk", "ngaynhan",
    "giamgia10,000kip",
}


def _extract_price(text: str) -> float:
    m = re.search(r'(\d{1,3}(?:[.,]\d{3})+)\s*(?:ກີບ|₭|kip)?', text or "")
    if m:
        num = re.sub(r'[.,]', '', m.group(1))
        try:
            return float(num)
        except ValueError:
            pass
    return 0.0


def _extract_title(messages: list[str], code: str) -> str:
    for msg in messages:
        for line in msg.splitlines():
            clean = line.strip()
            if not clean or "FULL_NAME" in clean or len(clean) < 5:
                continue
            return clean[:180]
    return f"Sản phẩm {code}"


class ProductService:

    async def search_products(
        self,
        db: AsyncSession,
        query: str = "",
        limit: int = 20,
    ) -> list[Product]:
        """Tìm kiếm sản phẩm theo tên"""
        stmt = (
            select(Product)
            .options(selectinload(Product.variants))
            .where(Product.is_active == True)
        )
        if query:
            stmt = stmt.where(Product.name.ilike(f"%{query}%"))
        stmt = stmt.limit(limit)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    async def get_all_products(self, db: AsyncSession) -> list[Product]:
        stmt = (
            select(Product)
            .options(selectinload(Product.variants))
            .where(Product.is_active == True)
            .order_by(Product.name)
        )
        result = await db.execute(stmt)
        return list(result.scalars().all())

    async def get_product_by_id(self, db: AsyncSession, product_id: int) -> Optional[Product]:
        stmt = (
            select(Product)
            .options(selectinload(Product.variants))
            .where(Product.id == product_id)
        )
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_product_by_code(self, db: AsyncSession, code: str) -> Optional[Product]:
        """Tìm sản phẩm theo mã (VD: V150, DMT21, DMT-01)"""
        if not code:
            return None
        norm = code.strip().lstrip("/").rstrip("/").upper()
        norm_no_dash = norm.replace("-", "")
        stmt = (
            select(Product)
            .options(selectinload(Product.variants))
            .where(
                Product.is_active == True,
                func.replace(func.upper(Product.code), "-", "") == norm_no_dash,
            )
        )
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    def extract_product_code(self, text: str = "", attachment_text: str = "") -> Optional[str]:
        """
        Trích xuất mã sản phẩm từ tin nhắn hoặc bài quảng cáo đính kèm.
        Hỗ trợ các dạng: /V150, V150/, DMT21/, DMT-01, V6, K70...
        """
        combined = f"{attachment_text or ''}\n{text or ''}"
        if not combined.strip():
            return None
        # Ưu tiên dạng có dấu / (VD: V150/..., /V150, DMT21/..., DMT-01/)
        slash_match = re.search(
            r'(?:^|\s)/([A-Za-z]{1,10}-?\d{1,6})(?![A-Za-z0-9])|(?<![A-Za-z0-9])([A-Za-z]{1,10}-?\d{1,6})/',
            combined,
        )
        if slash_match:
            return (slash_match.group(1) or slash_match.group(2)).upper()
        # Dạng mã chữ+số đứng riêng (hỗ trợ cả khi dính sát chữ Lào/emoji/dấu chấm như T46ກາງເກງ, cg352...)
        code_match = re.search(r'(?<![A-Za-z0-9])([A-Za-z]{1,6}-?\d{1,6})(?![A-Za-z0-9])', combined)
        if code_match:
            return code_match.group(1).upper()
        return None

    def extract_all_candidate_codes(self, text: str = "", attachment_text: str = "") -> list[str]:
        """Trích xuất tất cả các mã sản phẩm tiềm năng xuất hiện ở bất kỳ vị trí nào trong bài viết/tin nhắn."""
        combined = f"{attachment_text or ''}\n{text or ''}"
        if not combined.strip():
            return []
        candidates: list[str] = []
        seen: set[str] = set()

        for m in re.finditer(r'(?:^|\s)/([A-Za-z]{1,10}-?\d{1,6})(?![A-Za-z0-9])|(?<![A-Za-z0-9])([A-Za-z]{1,10}-?\d{1,6})/', combined):
            c = (m.group(1) or m.group(2)).upper()
            if c not in seen:
                seen.add(c)
                candidates.append(c)

        for m in re.finditer(r'(?<![A-Za-z0-9])([A-Za-z]{1,10}-?\d{1,6})(?![A-Za-z0-9])', combined):
            c = m.group(1).upper()
            if c not in seen:
                seen.add(c)
                candidates.append(c)

        return candidates

    async def find_product_in_text(
        self,
        db: AsyncSession,
        text: str = "",
        attachment_text: str = "",
    ) -> Optional[Product]:
        """Tìm sản phẩm khớp với bất kỳ mã nào xuất hiện trong nội dung quảng cáo hoặc tin nhắn."""
        for cand in self.extract_all_candidate_codes(text, attachment_text):
            prod = await self.get_product_by_code(db, cand)
            if prod:
                return prod

        combined = f"{attachment_text or ''}\n{text or ''}".strip()
        if not combined:
            return None

        # Fallback: quét toàn bộ mã đang bán trong DB xem mã nào xuất hiện trong bài viết (ưu tiên mã dài trước)
        rows = (
            await db.execute(
                select(Product.id, Product.code).where(
                    Product.is_active == True,
                    Product.code.is_not(None),
                    Product.code != "",
                )
            )
        ).all()
        rows_sorted = sorted(rows, key=lambda r: len(r[1] or ""), reverse=True)
        upper_combined = combined.upper()
        for pid, code in rows_sorted:
            c = (code or "").strip().upper()
            if len(c) < 2:
                continue
            if re.search(rf'(?<![A-Z0-9]){re.escape(c)}(?![A-Z0-9])', upper_combined):
                return await self.get_product_by_id(db, pid)
        return None

    async def create_product(self, db: AsyncSession, data: dict) -> Product:
        raw_code = (data.get("code") or "").strip().lstrip("/").rstrip("/").upper() or None
        product = Product(
            code=raw_code,
            name=data["name"],
            description=data.get("description", ""),
            auto_reply_template=data.get("auto_reply_template", ""),
            price=float(data.get("price", 0)),
            shipping_fee=float(data.get("shipping_fee", 0)),
            warranty_policy=data.get("warranty_policy", ""),
            return_policy=data.get("return_policy", ""),
            image_url=data.get("image_url", ""),
            is_active=data.get("is_active", True),
            tags=data.get("tags", ""),
        )
        db.add(product)

        # Thêm variants
        variants = data.get("variants", [])
        for v in variants:
            variant = ProductVariant(
                product=product,
                color=v.get("color"),
                size=v.get("size"),
                price=float(v.get("price", product.price)),
                stock_quantity=v.get("stock_quantity"),
            )
            db.add(variant)

        await db.commit()
        await db.refresh(product)
        return product

    async def update_product(self, db: AsyncSession, product_id: int, data: dict) -> Optional[Product]:
        product = await self.get_product_by_id(db, product_id)
        if not product:
            return None
        for field in ["code", "name", "description", "auto_reply_template", "price", "shipping_fee",
                      "warranty_policy", "return_policy", "image_url", "is_active", "tags"]:
            if field in data:
                val = data[field]
                if field == "code" and isinstance(val, str):
                    val = val.strip().lstrip("/").rstrip("/").upper() or None
                setattr(product, field, val)
        await db.commit()
        return product

    async def delete_product(self, db: AsyncSession, product_id: int) -> bool:
        """Xóa vĩnh viễn sản phẩm và các biến thể liên quan"""
        product = await self.get_product_by_id(db, product_id)
        if not product:
            return False
        await db.execute(delete(ProductVariant).where(ProductVariant.product_id == product_id))
        await db.execute(delete(Product).where(Product.id == product_id))
        await db.commit()
        return True

    async def delete_products_bulk(
        self,
        db: AsyncSession,
        product_ids: Optional[list[int]] = None,
        delete_all: bool = False,
    ) -> int:
        """Xóa nhiều sản phẩm theo danh sách ID hoặc xóa toàn bộ"""
        if delete_all:
            count_res = await db.execute(select(func.count(Product.id)))
            deleted_count = int(count_res.scalar() or 0)
            await db.execute(delete(ProductVariant))
            await db.execute(delete(Product))
            await db.commit()
            return deleted_count

        ids = [int(pid) for pid in (product_ids or []) if pid is not None]
        if not ids:
            return 0
        count_res = await db.execute(select(func.count(Product.id)).where(Product.id.in_(ids)))
        deleted_count = int(count_res.scalar() or 0)
        await db.execute(delete(ProductVariant).where(ProductVariant.product_id.in_(ids)))
        await db.execute(delete(Product).where(Product.id.in_(ids)))
        await db.commit()
        return deleted_count

    async def import_from_xlsx(
        self,
        db: AsyncSession,
        xlsx_bytes: bytes,
        replace_all: bool = False,
    ) -> dict:
        """
        Import mã sản phẩm từ file .xlsx xuất từ Pancake (sheet quick_replies hoặc sheet đầu tiên có dữ liệu).
        """
        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), read_only=True, data_only=True)
        ws = wb["quick_replies"] if "quick_replies" in wb.sheetnames else None
        if ws is None:
            for name in wb.sheetnames:
                candidate = wb[name]
                if candidate.max_row and candidate.max_row >= 2:
                    ws = candidate
                    break
        if ws is None:
            ws = wb.active

        rows_iter = ws.iter_rows(values_only=True)
        header_row = next(rows_iter, None)
        if not header_row:
            return {"created": 0, "updated": 0, "deleted_old": 0, "errors": ["File XLSX trống"]}

        headers = [str(h or "").strip().lower() for h in header_row]
        idx_map = {h: idx for idx, h in enumerate(headers) if h}

        shortcut_idx = idx_map.get("shortcut", idx_map.get("code"))
        message_idx = idx_map.get("message", idx_map.get("description"))
        photos_idx = next(
            (idx_map[k] for k in ("photos", "photo", "image_url", "images", "image", "ảnh", "hình ảnh", "link ảnh") if k in idx_map),
            None,
        )
        if shortcut_idx is None:
            return {
                "created": 0,
                "updated": 0,
                "deleted_old": 0,
                "errors": ["Không tìm thấy cột 'shortcut' (hoặc 'code') trong file XLSX"],
            }

        grouped: dict[str, list[tuple[str, str]]] = {}
        for row in rows_iter:
            sc_val = row[shortcut_idx] if shortcut_idx < len(row) else None
            sc = str(sc_val or "").strip()
            if sc.lower() in NON_PRODUCT_SHORTCUTS:
                continue
            msg_val = row[message_idx] if (message_idx is not None and message_idx < len(row)) else ""
            photos_val = row[photos_idx] if (photos_idx is not None and photos_idx < len(row)) else ""
            grouped.setdefault(sc.upper(), []).append(
                (str(msg_val or "").strip(), str(photos_val or "").strip())
            )

        if not grouped:
            return {
                "created": 0,
                "updated": 0,
                "deleted_old": 0,
                "errors": ["Không tìm thấy mã sản phẩm hợp lệ nào trong file XLSX"],
            }

        deleted_old = 0
        if replace_all:
            deleted_old = await self.delete_products_bulk(db, delete_all=True)

        created, updated = 0, 0
        errors: list[str] = []
        for code, items in grouped.items():
            try:
                steps = []
                all_photos = []
                all_texts = []
                for msg, photos_raw in items:
                    photos = re.findall(r'https?://[^\s,"\'\[\]]+', photos_raw)
                    all_photos.extend(photos)
                    if msg:
                        all_texts.append(msg)
                    if msg or photos:
                        steps.append({"text": msg, "photos": photos})

                if not steps:
                    continue

                full_desc = "\n\n".join(all_texts)
                price = _extract_price(full_desc)
                name = _extract_title(all_texts, code)
                template_json = json.dumps(steps, ensure_ascii=False)
                image_url = " ".join(all_photos)

                existing = None
                if not replace_all:
                    res = await db.execute(select(Product).where(Product.code == code))
                    existing = res.scalar_one_or_none()

                if existing:
                    existing.name = name
                    existing.price = price
                    existing.description = full_desc
                    existing.auto_reply_template = template_json
                    existing.image_url = image_url
                    existing.is_active = True
                    updated += 1
                else:
                    db.add(Product(
                        code=code,
                        name=name,
                        price=price,
                        description=full_desc,
                        auto_reply_template=template_json,
                        image_url=image_url,
                        is_active=True,
                    ))
                    created += 1
            except Exception as e:
                errors.append(f"Mã {code}: {e}")

        await db.commit()
        return {
            "created": created,
            "updated": updated,
            "total": created + updated,
            "deleted_old": deleted_old,
            "errors": errors,
        }

    async def import_from_csv(self, db: AsyncSession, csv_content: str) -> dict:
        """
        Nhập sản phẩm từ CSV
        Columns: name, price, description, color, size, shipping_fee, warranty, return_policy
        """
        reader = csv.DictReader(io.StringIO(csv_content))
        created = 0
        errors = []

        for i, row in enumerate(reader, 1):
            try:
                name = row.get("name", "").strip()
                if not name:
                    errors.append(f"Dòng {i}: Thiếu tên sản phẩm")
                    continue

                price_str = row.get("price", "0").strip().replace(",", "").replace(".", "")
                price = float(price_str) if price_str else 0

                product = Product(
                    name=name,
                    description=row.get("description", "").strip(),
                    price=price,
                    shipping_fee=float(row.get("shipping_fee", "0").strip() or 0),
                    warranty_policy=row.get("warranty", "").strip(),
                    return_policy=row.get("return_policy", "").strip(),
                    is_active=True,
                )
                db.add(product)

                color = row.get("color", "").strip()
                size = row.get("size", "").strip()
                if color or size:
                    variant = ProductVariant(
                        product=product,
                        color=color or None,
                        size=size or None,
                        price=price,
                    )
                    db.add(variant)

                created += 1
            except Exception as e:
                errors.append(f"Dòng {i}: {str(e)}")

        await db.commit()
        return {"created": created, "errors": errors}

    async def build_knowledge_base(self, db: AsyncSession) -> str:
        """Tạo knowledge base text cho AI"""
        products = await self.get_all_products(db)
        if not products:
            return ""
        return "\n\n".join(p.to_knowledge_text() for p in products)


product_service = ProductService()
