from app.video_ocr import _read_subtitle_boxes


def test_fragments_straddling_fixed_y_bucket_stay_left_to_right():
    # Exact detector geometry from OCR on the synthetic Chinese dialogue clip.
    right = (141, 198, 429, "刚洗完。门口等我。", .988)
    left = (143, 197, 287, "不用，", .999)
    assert _read_subtitle_boxes([right, left]).text == "不用， 刚洗完。门口等我。"
    assert _read_subtitle_boxes([left, right]).text == "不用， 刚洗完。门口等我。"


def test_two_subtitle_rows_remain_top_to_bottom():
    boxes = [(144, 194, 9, "别走。", .95), (102, 153, 220, "等一下。", .94)]
    assert _read_subtitle_boxes(boxes).text == "等一下。 别走。"


def test_empty_ocr_has_no_observation():
    assert _read_subtitle_boxes([]).text == ""
