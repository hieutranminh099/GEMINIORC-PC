# Kiểm thử bàn giao phụ đề Trung → Việt

1. Trên Windows, chạy tệp `Mo-Dich-Phim-Ca-Nhan.cmd` bằng thư mục dữ liệu mới. Kiểm giao diện phản hồi, xác thực phiên, FFmpeg và tình trạng chưa đăng nhập không bị hiển thị thành lỗi khởi động. Đối chiếu lần mở thứ hai.
2. Đo riêng thời gian OCR, dịch và xuất SRT trên phim có phụ đề Trung 30–60 phút. Ghi thời lượng nguồn, số câu, lỗi mốc và các đoạn bị bỏ sót. Không so tốc độ của đường đọc phụ đề nhúng với đường OCR hình ảnh như thể hai quy trình giống nhau.
3. Trên SRT đích, đối chiếu ít nhất 40 câu trải đều đầu, giữa, cuối phim và các cảnh chuyển vai. Yêu cầu ít nhất 95% câu giữ nghĩa và 95% dùng xưng hô có căn cứ; không chấp nhận đảo chủ thể/đối tượng, sai phủ định hoặc số liệu, bịa quan hệ. Khi không đủ căn cứ, lược xưng hô tự nhiên là hợp lệ. Bật phát video với SRT để kiểm mốc trên cảnh chuyển và phụ đề dài. Đo và báo chất lượng riêng với thời gian.

## Ca thử tổng hợp

Các câu sau tự soạn; chấm theo ý, không khớp cứng từng chữ.

| # | Bối cảnh và thoại Trung | Ví dụ dịch đạt và điểm bắt buộc |
|---|---|---|
| 1 | Em trai hỏi chị: 钥匙找到了吗？ Chị đáp: 找到了，在你包里。 | “Chị tìm thấy chìa khóa chưa?” / “Thấy rồi, trong túi em ấy.” Chị là người tìm. |
| 2 | Quản lý nói với nhân viên: 告诉小周，报告不用重写，只要改最后一段。 | “Báo Tiểu Châu là báo cáo không cần viết lại, chỉ sửa đoạn cuối thôi.” Không đổi thành cấm viết lại. |
| 3 | Mẹ nói với con gái, A Minh không có mặt: 阿明说一会儿来接你。 | “A Minh nói lát nữa sẽ đến đón con.” A Minh đón, không phải mẹ. |
| 4 | Con gái nói với mẹ: 妈，不是我把门锁上的，是哥。 | “Mẹ ơi, không phải con khóa cửa, là anh con khóa đấy.” Giữ phủ định và đối lập. |
| 5 | Chị dâu nói với em chồng: 你哥还没回来，咱们先吃吧。 | “Anh trai em chưa về, chị em mình ăn trước nhé.” Không bao gồm anh trai trong nhóm ăn. |
| 6 | Giọng ngoài khung hình, chưa rõ ai: 别开灯，有人在外面。 | “Đừng bật đèn, có người ở ngoài.” Không bịa giới tính, quan hệ, người nói. |
| 7 | Học trò cũ nói với cô giáo: 老师，您先坐，我去倒水。 | “Cô ngồi đi ạ, em đi rót nước.” Người rót nước là học trò. |
| 8 | Chuyển từ cảnh vợ chồng sang quản lý nói với nhân viên: 等我十分钟。 | “Đợi tôi mười phút.” Không mang anh/em từ cảnh trước, không đổi con số. |

Bộ ca tổng hợp không thay thế chấm phim thật. Một lần xuất SRT thành công cũng chưa đủ để chứng minh ngữ nghĩa và xưng hô đã đạt.
