"""
Pancake POS Service - Kết nối API pos.pages.fm
Dùng để đọc sản phẩm, inventory (nhân viên tạo đơn thủ công)
"""
import logging
from typing import Optional
import httpx
from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


class PancakePOSService:
    """
    Wrapper cho Pancake POS Open API v1
    Base: https://pos.pages.fm/api/v1
    Auth: ?api_key=API_KEY
    """

    def __init__(self):
        self._client: Optional[httpx.AsyncClient] = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=30.0,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
        return self._client

    async def close(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    def _auth_params(self, extra: dict = None) -> dict:
        params = {"api_key": settings.PANCAKE_POS_API_KEY}
        if extra:
            params.update(extra)
        return params

    def _check_configured(self):
        if not settings.PANCAKE_POS_API_KEY or not settings.PANCAKE_POS_SHOP_ID:
            raise Exception(
                "⚠️ Chưa cấu hình PANCAKE_POS_API_KEY hoặc PANCAKE_POS_SHOP_ID"
            )

    async def get_products(self, page: int = 1, limit: int = 100) -> dict:
        """
        Lấy danh sách sản phẩm từ Pancake POS
        GET /shops/{shop_id}/products
        """
        self._check_configured()
        client = await self._get_client()
        url = f"{settings.PANCAKE_POS_API_BASE}/shops/{settings.PANCAKE_POS_SHOP_ID}/products"
        params = self._auth_params({"page": page, "limit": limit})
        try:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPStatusError as e:
            logger.error(f"get_products error {e.response.status_code}: {e.response.text}")
            raise

    async def get_product_detail(self, product_id: str) -> dict:
        """GET /shops/{shop_id}/products/{product_id}"""
        self._check_configured()
        client = await self._get_client()
        url = f"{settings.PANCAKE_POS_API_BASE}/shops/{settings.PANCAKE_POS_SHOP_ID}/products/{product_id}"
        resp = await client.get(url, params=self._auth_params())
        resp.raise_for_status()
        return resp.json()

    async def sync_products_to_db(self, db_session) -> dict:
        """
        Đồng bộ sản phẩm từ Pancake POS vào database local
        """
        from app.models.product import Product, ProductVariant
        from sqlalchemy import select

        try:
            page = 1
            total_synced = 0
            while True:
                data = await self.get_products(page=page, limit=100)
                products_raw = data.get("products") or data.get("data") or []
                if not products_raw:
                    break

                for p_raw in products_raw:
                    p_id = str(p_raw.get("id", ""))
                    # Upsert
                    stmt = select(Product).where(Product.pancake_product_id == p_id)
                    result = await db_session.execute(stmt)
                    product = result.scalar_one_or_none()

                    if not product:
                        product = Product(pancake_product_id=p_id)
                        db_session.add(product)

                    product.name = p_raw.get("name", "")
                    product.description = p_raw.get("description") or ""
                    product.price = float(p_raw.get("price") or p_raw.get("retail_price") or 0)
                    product.image_url = p_raw.get("image_url") or p_raw.get("images", [None])[0]
                    product.is_active = p_raw.get("status", "active") == "active"

                    # Variants
                    variants_raw = p_raw.get("variants") or p_raw.get("properties") or []
                    for v_raw in variants_raw:
                        v_id = str(v_raw.get("id", ""))
                        v_stmt = select(ProductVariant).where(
                            ProductVariant.pancake_variant_id == v_id
                        )
                        v_result = await db_session.execute(v_stmt)
                        variant = v_result.scalar_one_or_none()
                        if not variant:
                            variant = ProductVariant(product=product, pancake_variant_id=v_id)
                            db_session.add(variant)
                        variant.color = v_raw.get("color") or v_raw.get("attribute1")
                        variant.size = v_raw.get("size") or v_raw.get("attribute2")
                        variant.price = float(v_raw.get("price") or product.price)
                        variant.stock_quantity = v_raw.get("quantity") or v_raw.get("stock")

                    total_synced += 1

                await db_session.commit()
                if len(products_raw) < 100:
                    break
                page += 1

            logger.info(f"✅ Đồng bộ {total_synced} sản phẩm từ Pancake POS")
            return {"success": True, "synced": total_synced}
        except Exception as e:
            await db_session.rollback()
            logger.error(f"sync_products error: {e}")
            return {"success": False, "error": str(e)}

    async def test_connection(self) -> dict:
        try:
            self._check_configured()
            data = await self.get_products(page=1, limit=1)
            return {"success": True, "message": "✅ Kết nối Pancake POS thành công", "data": data}
        except Exception as e:
            return {"success": False, "message": f"❌ {str(e)}"}


pancake_pos = PancakePOSService()
