# Hướng Dẫn Hệ Thống Silent Auto Update — Pancake AI Sale

Hệ thống **Silent Auto Update** cho phép bạn phát hành bản cập nhật từ **Máy Chủ Chính** lên **GitHub**, và tất cả **Máy Khách Windows** sẽ tự động kiểm tra (mỗi 5 phút), xác minh chữ ký số, sao lưu, cập nhật im lặng và khởi động lại mà không cần nhân viên thao tác.

---

## 1. Kiến trúc & Thành phần

| File | Chức năng |
| :--- | :--- |
| `release.py` | Chạy trên máy chủ chính: chạy test, đóng gói `.zip`, tính SHA256, ký Ed25519, cập nhật `version.json`, đẩy lên GitHub và báo Telegram. |
| `updater.py` | Chạy ngầm độc lập trên máy khách mỗi 5 phút, tự tải, xác minh, sao lưu, cài đặt, khởi động lại và phục hồi nếu lỗi. |
| `updater_core.py` | Thư viện dùng chung: khóa tiến trình (`FileLock`), bảo vệ file cấu hình/DB, xác minh SHA256 + Ed25519, gửi Telegram, quản lý `MACHINE_ID`. |
| `rollback.py` | Khôi phục phiên bản trước từ thư mục `backups/` khi cập nhật lỗi hoặc mất điện giữa chừng. |
| `health_check.py` | Kiểm tra endpoint `http://127.0.0.1:8000/health` sau khi khởi động lại. |
| `version.json` | Manifest chứa số phiên bản hiện tại/mới nhất, `download_url`, `sha256`, `signature`, `changelog`. |
| `update_config.json` | Cấu hình riêng của từng máy khách (`machine_id`, `version_url`, `check_interval_seconds`, ...). Không bị ghi đè khi cập nhật. |
| `start_app.bat` / `stop_app.bat` | Khởi động và dừng ứng dụng chính an toàn, không hiện cửa sổ CMD. |
| `install_updater.bat` | Đăng ký `updater.py` tự chạy ngầm khi Windows khởi động (Task Scheduler) và chạy ngay lập tức. |
| `.github/workflows/release.yml` | GitHub Actions tự động test, đóng gói, ký và tạo GitHub Release khi push tag `v*.*.*`. |

---

## 2. Dữ liệu được bảo vệ tuyệt đối

Updater **KHÔNG BAO GIỜ** ghi đè hoặc xóa các đường dẫn sau:
- `.env`, `.env.*` (API Key, Pancake Token, Telegram Token, Secret Key)
- `license.key`
- `*.db`, `*.db-shm`, `*.db-wal`, `*.sqlite*` (dữ liệu đơn hàng, hội thoại)
- `data/` (hồ sơ trình duyệt, dữ liệu import, file khóa bận)
- `logs/` (nhật ký hoạt động)
- `venv/`, `backups/`, `updates/`, `dist/`
- `update_config.json`, `updater_state.json`, `machines_status.json`

---

## 3. Cài đặt trên Máy Chủ Chính (Master)

1. Đẩy mã nguồn `pancake_ai_sale` lên GitHub repository của bạn (ví dụ: `https://github.com/my-org/pancake_ai_sale`).
2. Đảm bảo file `license_keygen/private_key.pem` nằm cạnh thư mục `pancake_ai_sale/` (dùng để ký bản phát hành).
3. Nếu dùng **GitHub Actions** (`.github/workflows/release.yml`):
   - Vào GitHub Repo → **Settings → Secrets and variables → Actions → New repository secret**.
   - Tạo secret tên `RELEASE_PRIVATE_KEY_PEM` và dán toàn bộ nội dung file `license_keygen/private_key.pem`.
4. Sửa `update_config.json` (và `update_config.example.json`) với `github_owner` và `github_repo` thật của bạn:
   ```json
   {
     "github_owner": "YOUR_GITHUB_USER",
     "github_repo": "pancake_ai_sale",
     "version_url": "https://raw.githubusercontent.com/YOUR_GITHUB_USER/pancake_ai_sale/main/version.json"
   }
   ```

### Phát hành phiên bản mới bằng 1 lệnh duy nhất:
```bat
cd pancake_ai_sale
venv\Scripts\python.exe release.py --version 1.0.1 --changelog "Toi uu AI tra loi va sua loi" --publish
```
Hoặc tự động tăng số patch (`1.0.0` → `1.0.1`):
```bat
venv\Scripts\python.exe release.py --bump patch --changelog "Sua loi nho" --publish
```

---

## 4. Cài đặt trên các Máy Khách (Windows)

1. Copy/cài đặt thư mục `pancake_ai_sale` lên máy khách và chạy `run.bat` lần đầu để tạo `venv` và cấu hình `.env` + `license.key`.
2. Đảm bảo `update_config.json` có đúng `version_url` trỏ tới repo GitHub của bạn (có thể đặt `machine_name` dễ nhớ như `PC-QUAY-1`).
3. Nháy đúp (hoặc chạy với quyền Administrator) file:
   ```bat
   install_updater.bat
   ```
   Script sẽ tự động:
   - Tạo `MACHINE_ID` riêng cho máy khách trong `update_config.json`.
   - Đăng ký Task Scheduler `PancakeAISale_AutoUpdater` chạy ngầm bằng `pythonw.exe` mỗi khi Windows khởi động.
   - Khởi động `updater.py` ngay lập tức (không cần mở CMD thủ công).

---

## 5. Quản lý nhiều máy & Thông báo Telegram

- **Thông báo Telegram**: Tự động gửi về nhóm `TELEGRAM_STAFF_CHAT_ID` (lấy từ `.env`) khi:
  1. Máy chủ phát hành phiên bản mới.
  2. Máy khách bắt đầu cập nhật.
  3. Máy khách cập nhật thành công.
  4. Máy khách cập nhật thất bại.
  5. Máy khách tự động rollback.
  *(Mỗi thông báo đều kèm `MACHINE_ID`, phiên bản cũ, phiên bản mới và thời gian).*

- **Xem trạng thái các máy**:
  ```bat
  venv\Scripts\python.exe updater.py --fleet-status
  ```
- **Rollback thủ công** (nếu cần):
  ```bat
  venv\Scripts\python.exe rollback.py
  ```
- **Xem log cập nhật**:
  Mở file `logs/updater.log`.
