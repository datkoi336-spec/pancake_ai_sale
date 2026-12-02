"""
Import toàn bộ mã sản phẩm, tin nhắn tự động và ảnh từ data/quick_replies.csv vào database.
"""
import asyncio
import csv
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

NON_PRODUCT_SHORTCUTS = {
    "", "diachi", "camket", "sansang", "xaokhach1", "xaokhack2",
    "camon", "xindiachisdt", "free_vanchuyenn", "kk", "ngaynhan",
    "giamgia10,000kip",
}


def extract_price(text: str) -> float:
    m = re.search(r'(\d{1,3}(?:[.,]\d{3})+)\s*(?:ກີບ|₭|kip)?', text)
    if m:
        num = re.sub(r'[.,]', '', m.group(1))
        try:
            return float(num)
        except ValueError:
            pass
    return 0.0


def extract_title(messages: list[str], code: str) -> str:
    for msg in messages:
        for line in msg.splitlines():
            clean = line.strip()
            if not clean or "FULL_NAME" in clean or len(clean) < 5:
                continue
            return clean[:180]
    return f"Sản phẩm {code}"


async def main():
    from sqlalchemy import select
    from app.database import AsyncSessionLocal, init_db
    from app.models.product import Product

    await init_db()
    csv_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "quick_replies.csv")

    grouped: dict[str, list[dict]] = {}
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            sc = (row.get("shortcut") or "").strip()
            if sc.lower() in NON_PRODUCT_SHORTCUTS:
                continue
            key = sc.upper()
            grouped.setdefault(key, []).append(row)

    created, updated = 0, 0
    async with AsyncSessionLocal() as db:
        for code, rows in grouped.items():
            steps = []
            all_photos = []
            all_texts = []
            for r in rows:
                msg = (r.get("message") or "").strip()
                photos = [u.strip() for u in (r.get("photos") or "").split() if u.strip().startswith("http")]
                all_photos.extend(photos)
                if msg:
                    all_texts.append(msg)
                if msg or photos:
                    steps.append({"text": msg, "photos": photos})

            if not steps:
                continue

            full_desc = "\n\n".join(all_texts)
            price = extract_price(full_desc)
            name = extract_title(all_texts, code)
            template_json = json.dumps(steps, ensure_ascii=False)

            stmt = select(Product).where(Product.code == code)
            existing = (await db.execute(stmt)).scalar_one_or_none()
            if existing:
                existing.name = name
                existing.price = price
                existing.description = full_desc
                existing.auto_reply_template = template_json
                existing.image_url = " ".join(all_photos)
                existing.is_active = True
                updated += 1
            else:
                db.add(Product(
                    code=code,
                    name=name,
                    price=price,
                    description=full_desc,
                    auto_reply_template=template_json,
                    image_url=" ".join(all_photos),
                    is_active=True,
                ))
                created += 1

        await db.commit()

    print(f"✅ Import hoàn tất: {created} mã mới, {updated} mã cập nhật (tổng {len(grouped)} mã sản phẩm)")


if __name__ == "__main__":
    asyncio.run(main())
