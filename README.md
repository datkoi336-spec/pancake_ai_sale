# ════════════════════════════════════════════════════════════════════════
# README - PANCAKE AI SALE
# Hệ thống AI Tư vấn & Chốt Khách Tự động
# ════════════════════════════════════════════════════════════════════════

# 🥞 Pancake AI Sale

Hệ thống **AI Sale tự động** kết nối **Pancake Inbox**, tư vấn bán hàng bằng **tiếng Việt và tiếng Lào**, chốt khách và thông báo nhân viên qua **Telegram**.

> ⚠️ **Hệ thống chỉ thu thập thông tin và thông báo nhân viên. Nhân viên sẽ tự lên đơn trên Pancake POS.**

---

## 📋 Tính năng chính

| Tính năng | Mô tả |
|-----------|-------|
| 🤖 AI Sale | GPT-4o-mini tư vấn tự nhiên, không máy móc |
| 🌐 Đa ngôn ngữ | Tự nhận diện tiếng Việt và tiếng Lào |
| 👨‍💼 Ưu tiên nhân viên | AI dừng ngay khi nhân viên vào xử lý |
| 📲 Telegram | Thông báo chốt đơn vào nhóm nhân viên |
| 📊 Dashboard | Giao diện quản lý trực quan |
| 🔄 Polling/Webhook | Hỗ trợ cả 2 phương thức kết nối |

---

## 🏗️ Kiến trúc

```
pancake_ai_sale/
├── app/
│   ├── main.py              # FastAPI app entry point
│   ├── config.py            # Cấu hình từ .env
│   ├── database.py          # SQLAlchemy async
│   ├── models/
│   │   ├── conversation.py  # Hội thoại & tin nhắn
│   │   ├── product.py       # Sản phẩm & biến thể
│   │   ├── order.py         # Đơn hàng (AI chốt)
│   │   ├── staff.py         # Kiểm soát nhân viên
│   │   └── system_log.py    # Nhật ký hệ thống
│   ├── services/
│   │   ├── pancake_inbox.py    # Pancake Pages API
│   │   ├── pancake_pos.py      # Pancake POS API
│   │   ├── ai_engine.py        # AI Sale (GPT)
│   │   ├── telegram_service.py # Telegram Bot
│   │   ├── conversation_service.py  # Điều phối luồng
│   │   ├── staff_control.py    # Logic ưu tiên NV
│   │   └── product_service.py  # Quản lý sản phẩm
│   ├── api/
│   │   ├── webhook.py       # Nhận webhook Pancake
│   │   └── dashboard_api.py # REST API dashboard
│   ├── workers/
│   │   └── polling_worker.py  # Polling Pancake API
│   └── dashboard/
│       └── index.html       # Giao diện quản lý
├── tests/
│   └── test_ai_sale.py      # 16 nhóm test
├── scripts/
│   ├── check_connections.py # Kiểm tra kết nối API
│   └── seed_products.py     # Nhập sản phẩm mẫu
├── .env.example             # Mẫu cấu hình
├── requirements.txt         # Dependencies
├── run.bat                  # Khởi động Windows
└── run_tests.bat            # Chạy kiểm thử
```

---

## 🚀 Cài đặt trên Windows

### Bước 1: Cài Python 3.12+

1. Tải từ https://www.python.org/downloads/
2. ⚠️ **Tích vào "Add Python to PATH"** khi cài đặt
3. Kiểm tra: mở Command Prompt → gõ `python --version`

### Bước 2: Tải source code

```
Giải nén vào thư mục, ví dụ: C:\pancake_ai_sale\
```

### Bước 3: Cấu hình

```batch
cd C:\pancake_ai_sale
copy .env.example .env
notepad .env
```

Điền các giá trị bắt buộc (xem mục API Keys bên dưới).

### Bước 4: Khởi động

Double-click vào **`run.bat`** hoặc mở Command Prompt:

```batch
cd C:\pancake_ai_sale
run.bat
```

Lần đầu chạy sẽ tự động:
- Tạo môi trường ảo Python (venv)
- Cài đặt tất cả thư viện
- Khởi động server

### Bước 5: Mở Dashboard

Truy cập: **http://localhost:8000/dashboard**
- Username: `admin`
- Password: (giá trị `DASHBOARD_PASSWORD` trong .env)

---

## 🔑 Lấy API Keys

### 📱 Pancake Page Access Token

1. Đăng nhập https://pages.fm
2. Chọn trang muốn kết nối
3. Vào **Cài đặt** → **Công cụ** → **Public API access token**
4. Copy token → dán vào `PANCAKE_PAGE_ACCESS_TOKEN` trong .env
5. Lấy Page ID từ URL hoặc từ payload webhook → `PANCAKE_PAGE_ID`

### 🏪 Pancake POS API Key (để đồng bộ sản phẩm)

1. Đăng nhập https://pos.pages.fm
2. Vào **Cấu hình** → **Nâng cao** → **Kết nối bên thứ 3** → **Webhook/API** → tab **API Key**
3. Click **+ Thêm mới**
4. Copy API Key → `PANCAKE_POS_API_KEY`
5. Lấy Shop ID từ URL → `PANCAKE_POS_SHOP_ID`

### 🤖 OpenAI API Key

1. Đăng ký/đăng nhập https://platform.openai.com
2. Vào **API Keys** → **Create new secret key**
3. Copy key → `OPENAI_API_KEY`
4. ⚠️ Cần có số dư trong tài khoản OpenAI

### 📲 Telegram Bot Token

1. Tìm **@BotFather** trên Telegram
2. Gõ `/newbot`
3. Đặt tên và username cho bot
4. Copy token → `TELEGRAM_BOT_TOKEN`

### 📲 Telegram Group Chat ID

1. Thêm bot vào nhóm nhân viên
2. Thêm **@userinfobot** vào nhóm
3. Gõ `/start@userinfobot`
4. Copy Chat ID (số âm) → `TELEGRAM_STAFF_CHAT_ID`

---

## 🔌 Cấu hình Webhook (khi có server public)

### Dùng ngrok để test local

```batch
:: Tải ngrok tại https://ngrok.com
ngrok http 8000
```

Lấy URL `https://xxxx.ngrok.io` → dán vào Pancake:

**pages.fm** → Cài đặt → Webhook → URL = `https://xxxx.ngrok.io/webhook/pancake`

Và cập nhật `.env`:
```
USE_WEBHOOK=True
PANCAKE_WEBHOOK_SECRET=your_secret_here
```

---

## 🧪 Chạy kiểm thử

```batch
run_tests.bat
```

Hoặc thủ công:
```batch
venv\Scripts\activate
python -m pytest tests/ -v
```

---

## 🛍️ Nhập sản phẩm

### Từ Pancake POS (tự động)

Dashboard → Sản phẩm → "Đồng bộ từ Pancake POS"

### Nhập CSV thủ công

Tạo file CSV với các cột:
```
name,price,description,color,size,shipping_fee,warranty,return_policy
Áo thun,150000,Mô tả áo,Đen,M,30000,30 ngày,7 ngày
```

Dashboard → Sản phẩm → "Import CSV"

### Nhập sản phẩm mẫu (để test)

```batch
venv\Scripts\activate
python scripts\seed_products.py
```

---

## ⚙️ Kiểm tra kết nối API

```batch
venv\Scripts\activate
python scripts\check_connections.py
```

---

## 🔄 Logic ưu tiên nhân viên

```
Khách nhắn tin
     ↓
Kiểm tra: Nhân viên có đang xử lý?
     ├── Có → AI DỪNG hoàn toàn
     └── Không → Kiểm tra timeout (120s)
          ├── Chưa hết timeout → AI DỪNG
          └── Hết timeout → AI trả lời
               ↓
          Trước khi gửi: Kiểm tra lại lần cuối
               ├── Nhân viên vừa vào → AI HỦY
               └── Vẫn OK → Gửi tin nhắn
```

---

## 🌐 Hỗ trợ tiếng Lào

AI tự nhận diện:
- **Unicode Lào** (ກ, ຂ, ຄ...): độ chính xác 100%
- **Romanized Lào** (sabaidee, khob chai, ao...): nhận diện qua từ điển

---

## 📊 Dashboard

Truy cập http://localhost:8000/dashboard

| Tính năng | Mô tả |
|-----------|-------|
| Tổng quan | Stats thời gian thực, trạng thái dịch vụ |
| Hội thoại | Danh sách, bật/tắt AI từng cuộc, chuyển NV |
| Đơn hàng | Đơn AI chốt, nhân viên lên đơn thủ công |
| Sản phẩm | CRUD, import CSV, đồng bộ POS |
| Nhật ký | Lỗi và hoạt động hệ thống |

---

## ❓ Câu hỏi thường gặp

**Q: Hệ thống tự tạo đơn hàng không?**  
A: **Không.** AI chỉ thu thập thông tin và thông báo Telegram. Nhân viên tự lên đơn trên Pancake POS.

**Q: AI có tự giảm giá không?**  
A: **Không.** System prompt nghiêm cấm điều này.

**Q: Làm sao chạy 24/7 trên Windows?**  
A: Dùng Task Scheduler hoặc NSSM để chạy run.bat như Windows Service.

**Q: Hỗ trợ nhiều Fanpage?**  
A: Phiên bản hiện tại hỗ trợ 1 Fanpage. Tính năng đa trang sẽ có trong v2.0.

---

## 🔒 Bảo mật

- Không hardcode API Key - dùng file .env
- Thêm `.env` vào `.gitignore`
- Đổi `DASHBOARD_PASSWORD` và `SECRET_KEY` trước khi production
- Dùng HTTPS khi deploy lên server thật
- Đặt `PANCAKE_WEBHOOK_SECRET` để xác minh webhook

---

## 📞 Hỗ trợ

Nếu gặp lỗi, kiểm tra:
1. File `logs/pancake_ai_sale.log`
2. Dashboard → Nhật ký
3. Chạy `python scripts/check_connections.py`
