"""
Facebook Comment Auto-Reply Service:
- Đọc bình luận dưới bài viết & quảng cáo (qua Facebook Graph API hoặc Webhook Pancake).
- Nhận diện bình luận hỏi giá, hỏi sản phẩm, muốn mua.
- Tự động phản hồi bình luận bằng tiếng Lào & chủ động nhắn tin riêng (Private Reply) khi API/quyền Meta cho phép.
- Chống trả lời trùng (lưu comment_id vào bảng facebook_comments) & chống spam.
- Kiểm tra quyền API Facebook thực tế.
"""
from datetime import datetime, timedelta
import logging
from typing import Optional
import httpx
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.system_log import AppSetting, CommentRecord
from app.services.ai_engine import ai_engine
from app.services.product_service import product_service

logger = logging.getLogger(__name__)
settings = get_settings()

SETTING_COMMENTS_ENABLED = "auto_reply_comments_enabled"
SETTING_FB_PAGE_TOKEN = "facebook_page_access_token"
FB_GRAPH_BASE = "https://graph.facebook.com/v21.0"

SALES_COMMENT_KEYWORDS = (
    "ລາຄາ", "ເທົ່າໃດ", "ຈັກກີບ", "ສົນໃຈ", "ຊື້", "ສັ່ງ", "ມີບໍ່", "ສີ", "ໄຊ", "ສົ່ງບໍ່", "ib", "inbox",
    "giá", "bao nhiêu", "mua", "đặt", "tư vấn", "ship", "còn không", "mẫu",
    "ราคา", "เท่าไหร่", "สนใจ", "สั่ง", "ซื้อ", "มีไหม",
)


class CommentService:
    """Quản lý tự động trả lời bình luận Facebook & nhắn tin riêng."""

    async def get_settings(self, db: AsyncSession) -> dict:
        keys = [SETTING_COMMENTS_ENABLED, SETTING_FB_PAGE_TOKEN]
        rows = (await db.execute(select(AppSetting).where(AppSetting.key.in_(keys)))).scalars().all()
        kv = {r.key: r.value for r in rows}
        enabled = (kv.get(SETTING_COMMENTS_ENABLED, "false") or "").strip().lower() == "true"
        fb_token = (kv.get(SETTING_FB_PAGE_TOKEN) or settings.FACEBOOK_PAGE_ACCESS_TOKEN or "").strip()
        return {
            "enabled": enabled,
            "facebook_token_configured": bool(fb_token),
        }

    async def save_settings(self, db: AsyncSession, enabled: bool, facebook_token: Optional[str] = None) -> dict:
        updates = {SETTING_COMMENTS_ENABLED: "true" if enabled else "false"}
        if facebook_token is not None:
            updates[SETTING_FB_PAGE_TOKEN] = facebook_token.strip()
        for k, v in updates.items():
            existing = (await db.execute(select(AppSetting).where(AppSetting.key == k))).scalar_one_or_none()
            if existing:
                existing.value = v
                existing.updated_at = datetime.utcnow()
            else:
                db.add(AppSetting(key=k, value=v))
        await db.commit()
        return await self.get_settings(db)

    async def _get_fb_token(self, db: AsyncSession) -> str:
        row = (
            await db.execute(select(AppSetting).where(AppSetting.key == SETTING_FB_PAGE_TOKEN))
        ).scalar_one_or_none()
        tok = (row.value if row else "") or settings.FACEBOOK_PAGE_ACCESS_TOKEN or ""
        return tok.strip()

    def is_sales_comment(self, text: str) -> bool:
        clean = (text or "").strip()
        if len(clean) < 2:
            return False
        low = clean.lower()
        return any(kw in low for kw in SALES_COMMENT_KEYWORDS) or "?" in clean

    async def check_facebook_permissions(self, db: AsyncSession) -> dict:
        """Kiểm tra quyền API Facebook thực tế (pages_manage_engagement, pages_messaging, ...)."""
        fb_token = await self._get_fb_token(db)
        pages = settings.get_pancake_pages()
        page_id = pages[0][0] if pages else ""

        if not fb_token:
            return {
                "ok": False,
                "mode": "pancake_only" if pages else "not_configured",
                "permissions": [],
                "can_reply_comment": False,
                "can_private_reply": False,
                "message": (
                    "Chưa cấu hình FACEBOOK_PAGE_ACCESS_TOKEN (chỉ nhận bình luận qua Webhook Pancake nếu có)."
                ),
            }

        try:
            async with httpx.AsyncClient(timeout=10.0) as hc:
                perm_resp = await hc.get(
                    f"{FB_GRAPH_BASE}/me/permissions",
                    params={"access_token": fb_token},
                )
                perms = []
                if perm_resp.status_code == 200:
                    for p in perm_resp.json().get("data", []):
                        if p.get("status") == "granted":
                            perms.append(p.get("permission"))

                page_ok = False
                page_name = ""
                if page_id:
                    pg = await hc.get(
                        f"{FB_GRAPH_BASE}/{page_id}",
                        params={"fields": "id,name", "access_token": fb_token},
                    )
                    if pg.status_code == 200:
                        page_ok = True
                        page_name = pg.json().get("name", page_id)

                can_comment = "pages_manage_engagement" in perms or page_ok
                can_dm = "pages_messaging" in perms
                return {
                    "ok": page_ok or bool(perms),
                    "mode": "facebook_graph",
                    "page_name": page_name,
                    "permissions": perms,
                    "can_reply_comment": can_comment,
                    "can_private_reply": can_dm,
                    "message": (
                        f"Đã kết nối Meta Graph API ({page_name or 'Page'}). "
                        f"Quyền bình luận: {'Có' if can_comment else 'Thiếu pages_manage_engagement'} | "
                        f"Nhắn riêng: {'Có' if can_dm else 'Thiếu pages_messaging'}"
                    ),
                }
        except Exception as e:
            return {
                "ok": False,
                "mode": "error",
                "permissions": [],
                "can_reply_comment": False,
                "can_private_reply": False,
                "message": f"Lỗi kiểm tra Facebook API: {e}",
            }

    async def _generate_lao_comment_reply(self, db: AsyncSession, comment_text: str, post_text: str = "") -> str:
        matched = await product_service.find_product_in_text(db, comment_text, post_text)
        prod_info = ""
        if matched:
            price_str = f"{matched.price:,.0f} ກີບ" if matched.price else "ລາຄາພິເສດ"
            prod_info = f"Sản phẩm khớp: {matched.name} (Mã: {matched.code or 'N/A'}, Giá: {price_str})."

        if settings.is_openai_configured:
            try:
                prompt = (
                    f"Khách hàng bình luận trên bài viết Facebook: \"{comment_text}\"\n"
                    f"{prod_info}\n"
                    "Hãy viết 1 câu trả lời bình luận ngắn gọn, lịch sự bằng TIẾNG LÀO (tối đa 2 câu), "
                    "báo giá nếu biết sản phẩm và mời khách kiểm tra tin nhắn (Inbox) để đặt hàng."
                )
                reply, _ = await ai_engine._chat_with_fallback(
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=150,
                    temperature=0.4,
                )
                if reply:
                    return reply
            except Exception as e:
                logger.warning(f"AI generate comment reply fallback: {e}")

        if matched and matched.price:
            return (
                f"ສະບາຍດີເຈົ້າ ❤️ {matched.name} ລາຄາ {matched.price:,.0f} ກີບ (ສົ່ງຟຣີ). "
                "ນ້ອງທັກແຊັດສ່ວນຕົວໄປແລ້ວເດີ ກະລຸນາກວດເບິ່ງກ່ອງຂໍ້ຄວາມເດີ້ເຈົ້າ 🙏"
            )
        return "ສະບາຍດີເຈົ້າ ❤️ ສົນໃຈສິນຄ້າໂຕໃດສາມາດທັກແຊັດ (Inbox) ຫານ້ອງໄດ້ເລີຍເດີ ນ້ອງພ້ອມແນະນຳ ແລະ ແຈ້ງລາຄາໃຫ້ເຈົ້າ 🙏"

    async def handle_comment(
        self,
        db: AsyncSession,
        comment_id: str,
        page_id: str,
        post_id: str,
        commenter_id: str,
        commenter_name: str,
        comment_text: str,
        post_text: str = "",
    ) -> dict:
        """Xử lý 1 bình luận: chống trùng, nhận diện ý định mua/hỏi giá, trả lời + nhắn riêng."""
        if not comment_id or (commenter_id and commenter_id == page_id):
            return {"status": "skipped", "reason": "own_or_empty"}

        existing = (
            await db.execute(select(CommentRecord).where(CommentRecord.comment_id == comment_id))
        ).scalar_one_or_none()
        if existing:
            return {"status": "skipped", "reason": "duplicate_comment_id"}

        # Chống spam: không trả lời cùng 1 người trên cùng 1 bài trong vòng 30 phút
        if commenter_id and post_id:
            spam_cutoff = datetime.utcnow() - timedelta(minutes=30)
            recent = (
                await db.execute(
                    select(CommentRecord.id).where(
                        CommentRecord.commenter_id == commenter_id,
                        CommentRecord.post_id == post_id,
                        CommentRecord.status == "replied",
                        CommentRecord.created_at >= spam_cutoff,
                    ).limit(1)
                )
            ).scalar_one_or_none()
            if recent:
                return {"status": "skipped", "reason": "anti_spam"}

        if not self.is_sales_comment(comment_text):
            db.add(CommentRecord(
                comment_id=comment_id,
                post_id=post_id,
                page_id=page_id,
                commenter_id=commenter_id,
                commenter_name=commenter_name,
                comment_text=comment_text,
                status="skipped",
            ))
            await db.commit()
            return {"status": "skipped", "reason": "not_sales_intent"}

        reply_text = await self._generate_lao_comment_reply(db, comment_text, post_text)
        fb_token = await self._get_fb_token(db)
        replied_ok = False
        dm_ok = False

        if fb_token:
            async with httpx.AsyncClient(timeout=12.0) as hc:
                try:
                    r1 = await hc.post(
                        f"{FB_GRAPH_BASE}/{comment_id}/comments",
                        data={"message": reply_text, "access_token": fb_token},
                    )
                    replied_ok = r1.status_code == 200
                except Exception as e:
                    logger.warning(f"Facebook reply comment error: {e}")

                if replied_ok:
                    try:
                        dm_msg = (
                            f"ສະບາຍດີ {commenter_name or 'ລູກຄ້າ'} ເຈົ້າ ❤️ ນ້ອງເຫັນລູກຄ້າສົນໃຈສິນຄ້າໃນຄອມເມັ້ນ. "
                            "ລູກຄ້າສາມາດແຈ້ງຊື່/ລະຫັດສິນຄ້າ ພ້ອມເບີໂທ ແລະ ທີ່ຢູ່ ໃຫ້ນ້ອງຈັດສົ່ງໃຫ້ເລີຍເດີເຈົ້າ 🙏"
                        )
                        r2 = await hc.post(
                            f"{FB_GRAPH_BASE}/{comment_id}/private_replies",
                            data={"message": dm_msg, "access_token": fb_token},
                        )
                        dm_ok = r2.status_code == 200
                    except Exception:
                        pass

        rec = CommentRecord(
            comment_id=comment_id,
            post_id=post_id,
            page_id=page_id,
            commenter_id=commenter_id,
            commenter_name=commenter_name,
            comment_text=comment_text,
            reply_text=reply_text,
            private_reply_sent=1 if dm_ok else 0,
            status="replied" if replied_ok else "failed",
        )
        db.add(rec)
        await db.commit()
        return {
            "status": rec.status,
            "reply_text": reply_text,
            "private_reply_sent": dm_ok,
        }

    async def poll_and_reply_comments(self, db: AsyncSession) -> int:
        """Poll bình luận mới từ Facebook Graph API (nếu đã bật và có token)."""
        cfg = await self.get_settings(db)
        if not cfg["enabled"]:
            return 0
        fb_token = await self._get_fb_token(db)
        if not fb_token:
            return 0

        pages = settings.get_pancake_pages()
        if not pages:
            return 0
        page_id = pages[0][0]
        replied_count = 0

        try:
            async with httpx.AsyncClient(timeout=15.0) as hc:
                resp = await hc.get(
                    f"{FB_GRAPH_BASE}/{page_id}/feed",
                    params={
                        "fields": "id,message,comments.limit(10){id,message,from,created_time}",
                        "limit": 10,
                        "access_token": fb_token,
                    },
                )
                if resp.status_code != 200:
                    return 0
                posts = resp.json().get("data", [])
        except Exception as e:
            logger.debug(f"Poll Facebook comments error: {e}")
            return 0

        for post in posts:
            post_id = str(post.get("id") or "")
            post_msg = str(post.get("message") or "")
            comments = (post.get("comments") or {}).get("data", [])
            for cm in comments:
                cm_id = str(cm.get("id") or "")
                cm_from = cm.get("from") or {}
                res = await self.handle_comment(
                    db=db,
                    comment_id=cm_id,
                    page_id=page_id,
                    post_id=post_id,
                    commenter_id=str(cm_from.get("id") or ""),
                    commenter_name=str(cm_from.get("name") or ""),
                    comment_text=str(cm.get("message") or ""),
                    post_text=post_msg,
                )
                if res.get("status") == "replied":
                    replied_count += 1
        return replied_count

    async def get_history(self, db: AsyncSession, limit: int = 30) -> list[dict]:
        rows = (
            await db.execute(select(CommentRecord).order_by(CommentRecord.created_at.desc()).limit(limit))
        ).scalars().all()
        return [
            {
                "id": r.id,
                "comment_id": r.comment_id,
                "commenter_name": r.commenter_name or "Khách hàng",
                "comment_text": r.comment_text,
                "reply_text": r.reply_text or "",
                "private_reply_sent": bool(r.private_reply_sent),
                "status": r.status,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]


comment_service = CommentService()
