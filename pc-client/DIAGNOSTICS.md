# Chẩn đoán lỗi kết nối desktop

Bản Windows v2.0.7 trên GitHub mặc định tắt log chẩn đoán và cho phép tự cập nhật khi mở app.
Để kiểm tra lỗi, có thể bật `FAKEREMOTE_DIAGNOSTICS=1` trước khi mở ứng dụng hoặc đóng gói
bản chẩn đoán riêng theo hướng dẫn trong `fakeRemote.spec`.

Ứng dụng tự nối lại khi kênh điều khiển lỗi hoặc iPhone xuất hiện lại qua USB.
Sau hai lần liên tiếp không thấy đúng máy, ứng dụng đóng phiên cũ và chờ máy đã chọn.
Khi iPhone trở lại, ứng dụng tự cập nhật mã USB và khôi phục lựa chọn kể cả sau lần quét trống.

1. Chạy bản `fakeRemote` chẩn đoán và kết nối đúng iPhone qua USB như bình thường.
2. Đổi server HMA/ExpressVPN để tái hiện lỗi.
3. Nếu bị đứng, chờ khoảng 10 giây để app tự nối lại. Nếu vẫn lỗi, đánh dấu trước khi quét lại.
4. Mở bánh răng → **Chẩn đoán kết nối** → **Xuất log chẩn đoán (.zip)**.
   Có thể đánh dấu lúc vừa đổi VPN hoặc bị đứng bằng hai nút trong tab này.
5. Gửi ZIP kèm thời điểm xảy ra lỗi và mô tả: đứng hình, mất điều khiển hay cả hai.

Khi đã bật, log được ghi ngay từ khi khởi động, kể cả khi không mở tab chẩn đoán.
Vị trí mặc định: `%LOCALAPPDATA%\fakeRemote\logs`; nếu không ghi được sẽ thử thư mục tạm.
Mỗi dòng JSON có thời gian UTC, thời gian đã chạy, mã run/session, thread, sự kiện và trạng thái.
File tự xoay vòng khoảng 5 MB/file, có giới hạn lưu giữ; không cần để log chạy nhiều ngày.

Log bao gồm USB/usbmux, mở/đóng socket, phiên H.264/VNC, input, tiến độ nhận dữ liệu,
fallback/watchdog, lý do bỏ qua reconnect, HTTP status/timeout, thay đổi VPN, upload/download,
trạng thái giao diện mỗi 5 giây và traceback khi gặp lỗi. Không ghi nội dung phím, clipboard,
ảnh/video hoặc UDID đầy đủ; địa chỉ IP công cộng dùng mã băm để nhận biết khi thay đổi.
0 FPS trên màn hình tĩnh được ghi như một trạng thái, không tự kết luận mất kết nối.

Bản đóng gói có `diagnostic-build.txt` sẽ bỏ qua cập nhật tự động khi khởi động để không
bị thay thế trong lúc thu thập log. Nút kiểm tra cập nhật thủ công vẫn hoạt động.

Thiết lập tùy chọn trước khi mở ứng dụng:

- `FAKEREMOTE_DIAGNOSTICS=0`: tắt ghi log chi tiết.
- `FAKEREMOTE_LOG_DIR`: đặt thư mục log khác.
- `fakeRemote.exe --diagnostic-self-test`: kiểm tra khởi tạo Qt/client/log, không kết nối thiết bị.
