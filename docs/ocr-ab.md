# A/B OCR phụ đề dính hình

Chạy trên Linux hoặc máy POSIX riêng có ít nhất hai CPU khả dụng, FFmpeg có bộ lọc `drawtext`, ffprobe và phông chữ Trung giản thể. Dùng môi trường Python của repo hoặc venv riêng với các phiên bản OCR trong `windows-server/requirements.txt`. Bộ đo gọi trực tiếp pipeline OCR video và RapidOCR cục bộ, không cần khởi động server hay cấu hình dịch.

```sh
python scripts/evaluate_ocr_ab.py --font "$(fc-match -f '%{file}' 'Noto Sans CJK SC')" \
  --repeats 4 --checkpoint-dir ./ocr-ab-runs --output ./ocr-ab.json
python -m pytest -q tests/test_ocr_ab.py tests/test_motion_ocr_profile.py \
  tests/test_ocr_burned_in_rows.py tests/test_video_media.py
```

Video FFV1 dài 8 giây ở 25 fps, có bảy câu Trung ngắn, nền chuyển động, ba điểm cắt, khoảng trống, một câu kéo qua điểm cắt, hai câu liền nhau ở điểm cắt và một câu lặp lại ở thời điểm khác. Cùng một bảng mốc theo frame được dùng để ghi chữ vào pixel và làm ground truth. Video được sinh một lần rồi dùng chung cho mọi lượt. Báo cáo lưu SHA-256 của video và file phông, phiên bản FFmpeg và các gói OCR. Test tái lập so byte hai video sinh riêng trong cùng môi trường. Nếu thiếu công cụ hoặc phông Trung, pytest báo bỏ qua test sinh video.

Mỗi cặp A/B chạy tuần tự với thứ tự 1–2 rồi 2–1 luân phiên. Mỗi lượt khởi tạo model mới trong một tiến trình riêng. Hai cấu hình dùng cùng ROI mặc định, lấy mẫu mỗi 250 ms và chỉ khác `GEMINI_OCR_TWO_THREADS=0/1`, tương ứng 1/2 luồng intra-op của ONNX Runtime. Thời gian thực tính từ lúc gọi pipeline đến khi có cue cuối, gồm nạp model, probe và giải mã. CPU là tổng giây user + system của worker và các tiến trình FFmpeg/ffprobe đã thu hồi. CPU phần trăm dùng một lõi làm mốc 100%. Báo cáo lưu từng lượt và trung vị cho các chỉ số hiệu năng.

- **Recall câu** là số cue chuẩn được ghép chia cho tổng số cue chuẩn. Ghép một-một tối đa khi khoảng thời gian giao nhau và chữ giống nhau sau chuẩn hóa NFKC và bỏ khoảng trắng. Ưu tiên phần giao dài hơn, rồi tổng sai số biên thấp hơn khi xét ứng viên cho từng cue. Giữ nguyên khác biệt về chữ và dấu câu.
- **Cue trùng** là cue dư cùng chữ có giao thời gian với một cue chuẩn đã ghép. Những cue dư khác được đếm riêng. Câu lặp ở hai thời điểm khác nhau có thể được ghép với hai cue chuẩn.
- **Sai mốc** là cue đã ghép có ít nhất một biên sai hơn 250 ms. Báo cáo có sai số có dấu từng biên, MAE đầu/cuối, và số cue bỏ sót. MAE là `null` nếu không ghép được cue nào.

Chạy trên máy rảnh và giữ nguyên file phông, các phiên bản gói và FFmpeg khi so kết quả qua nhiều lần. Số đo phản ánh bộ video tổng hợp và máy thực hiện phép đo.

`--checkpoint-dir` phải là thư mục mới. Mỗi lượt OCR hoàn tất được ghi riêng trước khi chạy lượt tiếp theo, nên vẫn có dữ liệu chẩn đoán nếu lần đo bị ngắt. Dùng báo cáo đầy đủ với `python scripts/gate_ocr_ab.py ./ocr-ab.json` để quyết định; không dùng các checkpoint thiếu cặp để bật cấu hình mới.
