# Video dài · OCR trên máy + Gemini

Mở `Mo-Dich-Phim-Ca-Nhan.cmd`, chọn **Video dài · OCR trên máy + Gemini** trong phần **Dịch bằng** và nhập model cùng khóa Gemini cho phiên. Chọn một phim tiếng Trung rồi bấm **Đưa phim vào để thử OCR**. Dùng **Xem phim** để tìm cảnh có chữ, nhập mốc giây hoặc lấy mốc đang xem. Chỉnh bốn cạnh vùng phụ đề theo tỉ lệ khung hình và bấm **Thử OCR**. Khi ảnh cắt và chữ nhận dạng phù hợp, bấm **Bắt đầu quét**. Nếu ảnh thử trống, chỉnh vùng hoặc xác nhận rõ việc dùng vùng chưa đọc được chữ. Đổi vùng hoặc mốc cần thử lại.

Thẻ phim hiển thị tiến độ quét và số câu đã dịch. **Tạm dừng** lưu tiến độ, **Tiếp tục** đọc từ checkpoint và **Tải phụ đề SRT** xuất hiện khi đã dịch hết. Các câu OCR ngắn hoặc có bằng chứng không chắc chắn có thể xem cùng mốc thời gian trong **Câu OCR cần rà soát**. Bảng tên, cặp xưng hô và ghi chú cảnh dùng định dạng hiện có trong **Tùy chọn**.

## Xử lý

- FFmpeg giải mã tuần tự và cắt một vùng ảnh. Mốc PTS lấy từ nguồn và quy đổi từ time base micro giây. Chế độ này kiểm tra mọi khung nguồn, tái sử dụng khi điểm ảnh giống hệt, bỏ qua vùng chỉ có một màu và dừng khi FFmpeg báo lỗi đọc. RapidOCR chạy trên CPU. Chuỗi chỉ khác một chữ vẫn tạo câu riêng. Mỗi vùng trống được xác nhận đóng câu tại mốc tương ứng.
- Bản dịch sớm chỉ nhận các câu đã đóng, giữ hai câu chờ để có ngữ cảnh bên phải. Một tác vụ dịch xử lý một mốc cố định của timeline. OCR chờ tác vụ đó tại ngưỡng chuyển giao tiếp theo. Video và ảnh giữ trên máy. Gemini nhận văn bản, ID và ngữ cảnh liên quan.
- Mỗi yêu cầu có tối đa 10 câu, giới hạn cục bộ 16.000 byte UTF-8 cho phần ước lượng đầu vào gồm hướng dẫn và schema, cùng giới hạn đầu ra 8.192 token của cấu hình Gemini hiện hành. Gửi tối đa một yêu cầu đồng thời, cách nhau ít nhất một giây. Thử tối đa ba lượt cho một nhóm, với giới hạn chờ 60 giây mỗi lần. Mã 429 và lỗi tạm thời tuân theo thời gian chờ của máy chủ nếu có. Timeline lưu kết quả hợp lệ trước khi gửi lại ID còn thiếu.
- Checkpoint ghi nguyên tử, giữ ID và bản dịch đã có. Khi dừng giữa đoạn, mốc tiếp tục trỏ về đầu câu còn mở. Nhánh này dùng tài nguyên nền và cơ chế ưu tiên công việc tương tác có sẵn.

## Đo đối chiếu

Đo ba cặp trên cùng máy Linux, Python 3.12, RapidOCR CPU, cùng phông Noto Sans CJK và cùng clip dọc VFR tổng hợp 3,2 giây. Dung sai đặt trước là 40 ms cho mỗi mốc. Worker xác minh đường dẫn thực của module OCR trong checkout được chỉ định và in SHA. Bản main là `dcec1a7` và bản đo của PR là `6ea7e3c`. Bảng dùng trung vị của từng chỉ số. Độ trễ Gemini giả lập là 100 ms mỗi lượt.

| Chỉ số | main | PR |
|---|---:|---:|
| Quét OCR, chưa tính nạp model | 1,882 s | 1,770 s |
| Trong RapidOCR | 1,707 s | 1,510 s |
| Chờ FFmpeg và nhận ảnh ROI | 0,071 s | 0,182 s |
| Dữ liệu ảnh qua pipe | 1.937.754 byte | 38.158.848 byte |
| Khung được kiểm tra / lượt RapidOCR | 13 / 5 | 256 / 5 |
| Ghi timeline trong luồng ứng dụng | 4,47 ms | 4,30 ms |
| OCR chờ tác vụ dịch tại ngưỡng bàn giao hoặc cuối lượt quét | 0 | 0,002 ms |
| Có checkpoint dịch đầu tiên | 2,165 s | 1,857 s |
| Hoàn tất SRT | 2,178 s | 2,869 s |
| Yêu cầu Gemini giả lập | 1 | 2 |
| Câu đúng / thiếu / thừa / sai nội dung | 5 / 1 / 0 / 0 | 6 / 0 / 0 / 0 |
| Sai số tuyệt đối trung bình đầu / cuối | 124 / 138 ms | 0 / 0 ms |

PR quét nhanh hơn khoảng 6% và xuất SRT chậm hơn khoảng 32% trên clip này. Thời gian quét theo thứ tự ba lượt là 1,882 / 1,987 / 1,856 giây trên main và 1,770 / 1,912 / 1,702 giây trên PR. PR gửi hai yêu cầu cách nhau ít nhất một giây. Mục tiêu giảm 20% thời gian OCR còn chưa đạt. Ca 75 phút dùng timeline và Gemini mô phỏng để kiểm tra checkpoint, retry, hàng đợi và xuất SRT. Thời gian xử lý phim dài thật cần đo riêng.

## Chạy lại

Từ thư mục repo có các phụ thuộc Windows đã cài, FFmpeg/ffprobe trong PATH và phông chữ Trung Quốc, chạy:

```text
python scripts/evaluate_long_ocr.py --baseline <thu-muc-main> --font <tep-phong-chu>
python -m pytest -q -s tests/test_long_video_ocr.py tests/test_video_jobs.py tests/test_early_ocr_preview.py tests/test_overlapping_ocr_drafts.py
node tests/long_ocr_preview_ui.cjs
python scripts/run_personal_video.py --check --data-dir <thu-muc-thu-rieng>
```

Đã kiểm tra entry point Python của launcher và API tải phim, xem thử OCR, quét, dịch giả lập và tải SRT trên Linux. Các bước CMD, Windows DPAPI và hiệu năng trên laptop Windows cần xác nhận trên máy Windows. Chất lượng dịch thực tế với thoại lược chủ ngữ, đổi người nói và xưng hô cần đánh giá bằng Gemini thật trên đoạn đối chiếu được phép. Chưa dùng phim cá nhân hay hạn mức Gemini thật, và chưa đo ngoại tuyến trên video 75 phút thực.
