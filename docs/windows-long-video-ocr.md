# Video dài · OCR trên máy + Gemini

Mở `Mo-Dich-Phim-Ca-Nhan.cmd`, chọn **Video dài · OCR trên máy + Gemini** trong phần **Dịch bằng** và nhập model cùng khóa Gemini cho phiên. Chọn một phim tiếng Trung rồi bấm **Đưa phim vào để thử OCR**. Dùng **Xem phim** để tìm cảnh có chữ, nhập mốc giây hoặc lấy mốc đang xem. Chỉnh bốn cạnh vùng phụ đề theo tỉ lệ khung hình và bấm **Thử OCR**. Khi ảnh cắt và chữ nhận dạng phù hợp, bấm **Bắt đầu quét**.

Thẻ phim hiển thị tiến độ quét và số câu đã dịch. **Tạm dừng** lưu tiến độ, **Tiếp tục** đọc từ checkpoint và **Tải phụ đề SRT** xuất hiện khi đã dịch hết. Các câu OCR ngắn hoặc có bằng chứng không chắc chắn có thể xem cùng mốc thời gian trong **Câu OCR cần rà soát**. Bảng tên, cặp xưng hô và ghi chú cảnh dùng định dạng hiện có trong **Tùy chọn**.

## Xử lý

- FFmpeg giải mã tuần tự và cắt một vùng ảnh. Mốc PTS lấy từ nguồn và quy đổi từ time base micro giây. Chế độ này kiểm tra mọi khung nguồn, tái sử dụng khi điểm ảnh giống hệt, bỏ qua vùng chỉ có một màu và dừng khi FFmpeg báo lỗi đọc. RapidOCR chạy trên CPU. Chuỗi chỉ khác một chữ vẫn tạo câu riêng. Mỗi vùng trống được xác nhận đóng câu tại mốc tương ứng.
- Bản dịch sớm chỉ nhận các câu đã đóng, giữ hai câu chờ để có ngữ cảnh bên phải. Một tác vụ dịch xử lý một mốc cố định của timeline. OCR chờ tác vụ đó tại ngưỡng chuyển giao tiếp theo. Video và ảnh giữ trên máy. Gemini nhận văn bản, ID và ngữ cảnh liên quan.
- Mỗi yêu cầu có tối đa 10 câu, giới hạn cục bộ 16.000 byte UTF-8 cho phần ước lượng đầu vào gồm hướng dẫn và schema, cùng giới hạn đầu ra 8.192 token của cấu hình Gemini hiện hành. Gửi tối đa một yêu cầu đồng thời, cách nhau ít nhất một giây. Thử tối đa ba lượt cho một nhóm, với giới hạn chờ 60 giây mỗi lần. Mã 429 và lỗi tạm thời tuân theo thời gian chờ của máy chủ nếu có. Timeline lưu kết quả hợp lệ trước khi gửi lại ID còn thiếu.
- Checkpoint ghi nguyên tử, giữ ID và bản dịch đã có. Khi dừng giữa đoạn, mốc tiếp tục trỏ về đầu câu còn mở. Nhánh này dùng tài nguyên nền và cơ chế ưu tiên công việc tương tác có sẵn.

## Đo đối chiếu

Hai checkout dùng cùng máy Cloud Linux, cùng clip dọc tổng hợp VFR 3,2 giây, cùng vùng chữ và RapidOCR CPU một luồng. Clip có câu 130 ms, hai dòng, cặp khác một chữ, câu lặp sau khoảng trống và câu tới cuối clip. Dung sai xác định trước là 40 ms cho mỗi đầu mốc. Mỗi cột là một lượt, làm tròn đến hai hoặc ba chữ số.

| Chỉ số | main `dcec1a7` | Video dài |
|---|---:|---:|
| Thời gian quét, chưa nạp mô hình | 1,690 s | 2,098 s |
| Chờ FFmpeg giải mã, cắt và chuyển ảnh qua pipe | 0,088 s | 0,154 s |
| Thời gian trong RapidOCR | 1,526 s | 1,862 s |
| Khung vùng chữ được kiểm tra | 13 | 256 |
| Lượt chạy RapidOCR | 5 | 5 |
| Ghi timeline trong luồng ứng dụng | 0,003 s | 0,007 s |
| Có bản dịch đầu tiên, Gemini giả lập 100 ms/lượt | 1,840 s | 1,884 s |
| Đến khi xuất SRT, Gemini giả lập | 1,855 s | 2,917 s |
| Yêu cầu Gemini giả lập | 1 | 2 |
| Câu đúng / thiếu / thừa / sai nội dung | 5 / 1 / 0 / 0 | 6 / 0 / 0 / 0 |
| Sai số tuyệt đối trung bình đầu/cuối | 124 / 138 ms | 0 / 0 ms |
| Câu vượt dung sai | 5 | 0 |

Lượt đo này quét chậm hơn khoảng 24%, chưa đạt mục tiêu giảm 20%. Bản mới kiểm tra 256 khung và nhận dạng được câu sát cuối mà main bỏ sót. Một lượt Gemini bổ sung chịu giới hạn nhịp một giây. Thời gian chờ FFmpeg gộp giải mã, cắt và chuyển ảnh vì ba bước chạy trong một tiến trình. Chi phí kiểm tra mọi khung có thể tăng với nền chuyển động làm thay đổi nhiều điểm ảnh trong vùng chữ.

Timeline 75 phút mô phỏng 600 câu đã chạy qua API cá nhân tới xuất SRT, gồm 429, phản hồi thiếu ID, dừng khi đang gửi, tiếp tục và giữ bản sửa tay. Lượt thử mất khoảng 1,2 giây, có checkpoint dịch đầu tiên trong khoảng 0,04 giây, 122 lượt gọi giả lập và tối đa một yêu cầu đang chạy. Nhịp gửi được rút ngắn trong ca tải. Ca riêng đo nhịp gửi và kiểm tra từng giới hạn đầu vào. Clip thật tổng hợp cũng tiếp tục đúng tại mốc chuyển câu 1.100 ms.

## Chạy lại

Từ thư mục repo có các phụ thuộc Windows đã cài, FFmpeg/ffprobe trong PATH và phông chữ Trung Quốc, chạy:

```text
python scripts/evaluate_long_ocr.py --baseline <thu-muc-main> --font <tep-phong-chu>
python -m pytest -q -s tests/test_long_video_ocr.py tests/test_video_jobs.py tests/test_early_ocr_preview.py tests/test_overlapping_ocr_drafts.py
python scripts/run_personal_video.py --check --data-dir <thu-muc-thu-rieng>
```

Đã kiểm tra entry point Python của launcher và API tải phim, xem thử OCR, quét, dịch giả lập và tải SRT trên Linux. Các bước CMD, Windows DPAPI và hiệu năng trên laptop Windows cần xác nhận trên máy Windows. Chất lượng dịch thực tế với thoại lược chủ ngữ, đổi người nói và xưng hô cần đánh giá bằng Gemini thật trên đoạn đối chiếu được phép. Chưa dùng phim cá nhân hay hạn mức Gemini thật, và chưa đo ngoại tuyến trên video 75 phút thực.
