from musai.grading.activity_submission import _sniff_artifact_type


def test_sniffs_webp_when_moodle_omits_content_type():
    body = b"RIFF" + (16).to_bytes(4, "little") + b"WEBPVP8 " + b"payload"
    assert _sniff_artifact_type(body) == "image/webp"


def test_sniffs_common_supported_artifacts():
    assert _sniff_artifact_type(b"\xff\xd8\xff\xe0jpeg") == "image/jpeg"
    assert _sniff_artifact_type(b"\x89PNG\r\n\x1a\npng") == "image/png"
    assert _sniff_artifact_type(b"%PDF-1.7\npdf") == "application/pdf"


def test_unknown_bytes_remain_refused():
    assert _sniff_artifact_type(b"not a supported artifact") == ""
