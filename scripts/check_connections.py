"""Script tiện ích: Kiểm tra kết nối tất cả API"""
import asyncio
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import get_settings

async def main():
    settings = get_settings()
    print("\n" + "="*60)
    print("  KIỂM TRA CẤU HÌNH PANCAKE AI SALE")
    print("="*60)
    
    missing = settings.get_missing_configs()
    if missing:
        print(f"\n⚠️  THIẾU CẤU HÌNH: {', '.join(missing)}")
        print("→ Vui lòng cập nhật file .env\n")
    
    # Test Pancake
    print("\n📱 Kiểm tra Pancake API...")
    from app.services.pancake_inbox import pancake_inbox
    result = await pancake_inbox.test_connection()
    print(f"   {result['message']}")
    
    # Test OpenAI
    print("\n🤖 Kiểm tra OpenAI API...")
    from app.services.ai_engine import ai_engine
    result = await ai_engine.test_connection()
    print(f"   {result['message']}")
    
    # Test Telegram
    print("\n📲 Kiểm tra Telegram Bot...")
    from app.services.telegram_service import telegram_service
    result = await telegram_service.test_connection()
    print(f"   {result['message']}")
    
    # Test Pancake POS
    print("\n🏪 Kiểm tra Pancake POS API...")
    from app.services.pancake_pos import pancake_pos
    result = await pancake_pos.test_connection()
    print(f"   {result['message']}")
    
    print("\n" + "="*60 + "\n")
    
    await pancake_inbox.close()
    await telegram_service.close()
    await pancake_pos.close()

if __name__ == "__main__":
    asyncio.run(main())
