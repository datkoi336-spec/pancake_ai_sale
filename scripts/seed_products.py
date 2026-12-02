"""Script nhập sản phẩm mẫu để test AI"""
import asyncio
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

async def main():
    from app.database import AsyncSessionLocal, init_db
    from app.services.product_service import ProductService
    
    await init_db()
    
    sample_products = [
        {
            "name": "Áo thun cotton unisex",
            "price": 150000,
            "shipping_fee": 30000,
            "description": "Áo thun cotton 100% thoáng mát, phù hợp mặc hàng ngày",
            "warranty_policy": "Bảo hành 30 ngày lỗi nhà sản xuất",
            "return_policy": "Đổi trả trong 7 ngày nếu lỗi vải hoặc đường may",
            "variants": [
                {"color": "Đen", "size": "S"}, {"color": "Đen", "size": "M"},
                {"color": "Đen", "size": "L"}, {"color": "Đen", "size": "XL"},
                {"color": "Trắng", "size": "S"}, {"color": "Trắng", "size": "M"},
                {"color": "Trắng", "size": "L"}, {"color": "Trắng", "size": "XL"},
                {"color": "Xanh navy", "size": "S"}, {"color": "Xanh navy", "size": "M"},
                {"color": "Xanh navy", "size": "L"}, {"color": "Xanh navy", "size": "XL"},
            ],
        },
        {
            "name": "Quần jeans slim fit nam",
            "price": 350000,
            "shipping_fee": 30000,
            "description": "Quần jeans co giãn 4 chiều, dáng slim fit hiện đại",
            "warranty_policy": "Bảo hành 60 ngày",
            "return_policy": "Đổi size miễn phí trong 3 ngày",
            "variants": [
                {"color": "Xanh đậm", "size": "28"}, {"color": "Xanh đậm", "size": "29"},
                {"color": "Xanh đậm", "size": "30"}, {"color": "Xanh đậm", "size": "31"},
                {"color": "Xanh đậm", "size": "32"}, {"color": "Xanh đậm", "size": "33"},
                {"color": "Đen", "size": "28"}, {"color": "Đen", "size": "29"},
                {"color": "Đen", "size": "30"}, {"color": "Đen", "size": "31"},
            ],
        },
        {
            "name": "Váy maxi hoa nhí",
            "price": 280000,
            "shipping_fee": 25000,
            "description": "Váy maxi vải voan, họa tiết hoa nhí duyên dáng, phù hợp đi biển và dạo phố",
            "warranty_policy": "Không bảo hành",
            "return_policy": "Chỉ đổi hàng bị lỗi từ nhà sản xuất trong 24h",
            "variants": [
                {"color": "Hồng", "size": "S"}, {"color": "Hồng", "size": "M"}, {"color": "Hồng", "size": "L"},
                {"color": "Vàng", "size": "S"}, {"color": "Vàng", "size": "M"}, {"color": "Vàng", "size": "L"},
                {"color": "Xanh lá", "size": "S"}, {"color": "Xanh lá", "size": "M"},
            ],
        },
    ]
    
    ps = ProductService()
    async with AsyncSessionLocal() as db:
        for p_data in sample_products:
            # Thêm giá cho từng variant
            for v in p_data["variants"]:
                v["price"] = p_data["price"]
            product = await ps.create_product(db, p_data)
            print(f"✅ Đã thêm: {product.name} ({len(p_data['variants'])} biến thể)")
    
    print(f"\n✅ Đã import {len(sample_products)} sản phẩm mẫu!")

if __name__ == "__main__":
    asyncio.run(main())
