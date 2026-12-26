"""Offline unit tests for collectors/vision_quality.py."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

from collectors.vision_quality import (
    assess_image_quality,
    avatar_phash_matches,
    detect_faces,
    dhash_64,
    hamming_distance,
    parse_tesseract_tsv_confidence,
    preprocess_for_ocr,
)


def _make_placeholder(path: Path) -> None:
    Image.new("RGB", (200, 200), color=(240, 240, 240)).save(path)


def _make_detailed_avatar(path: Path, shift: int = 0) -> None:
    img = Image.new("RGB", (240, 240), color=(25, 35, 55))
    draw = ImageDraw.Draw(img)
    draw.rectangle((40 + shift, 40, 200 + shift, 200), fill=(229, 184, 75))
    draw.ellipse((75 + shift, 65, 165 + shift, 155), fill=(20, 184, 166))
    draw.line((20, 20, 220, 220), fill=(255, 255, 255), width=6)
    img.save(path)


def test_assess_image_quality_rejects_placeholder_and_accepts_sharp_image(tmp_path: Path) -> None:
    blank = tmp_path / "blank.png"
    sharp = tmp_path / "sharp.png"
    _make_placeholder(blank)
    _make_detailed_avatar(sharp)

    q_blank = assess_image_quality(str(blank))
    assert q_blank is not None
    assert q_blank.is_placeholder is True
    assert q_blank.ok is False

    q_sharp = assess_image_quality(str(sharp))
    assert q_sharp is not None
    assert q_sharp.is_placeholder is False
    assert q_sharp.ok is True
    assert q_sharp.quality_score >= 70


def test_dhash_and_avatar_phash_matching(tmp_path: Path) -> None:
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    blank = tmp_path / "blank.png"
    _make_detailed_avatar(a, shift=0)
    _make_detailed_avatar(b, shift=1)
    _make_placeholder(blank)

    ha = dhash_64(str(a))
    hb = dhash_64(str(b))
    assert ha is not None and hb is not None and len(ha) == 16
    assert hamming_distance(ha, hb) <= 10
    assert avatar_phash_matches(str(a), str(b)) is True
    assert avatar_phash_matches(str(a), str(blank)) is False


def test_preprocess_for_ocr_upscales_small_banner(tmp_path: Path) -> None:
    src = tmp_path / "small_banner.png"
    dst = tmp_path / "out.png"
    Image.new("RGB", (400, 120), color=(255, 255, 255)).save(src)

    assert preprocess_for_ocr(str(src), str(dst), min_width=1200) is True
    with Image.open(dst) as out:
        assert out.size[0] >= 1200


def test_parse_tesseract_tsv_confidence() -> None:
    tsv = "\n".join(
        [
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
            "5\t1\t1\t1\t1\t1\t10\t10\t50\t20\t92\tWhatsApp",
            "5\t1\t1\t1\t1\t2\t70\t10\t50\t20\t88\t+91",
            "5\t1\t1\t1\t1\t3\t130\t10\t80\t20\t90\t9830145678",
        ]
    )
    text, conf = parse_tesseract_tsv_confidence(tsv)
    assert text == "WhatsApp +91 9830145678"
    assert conf == 90.0


def test_detect_faces_fails_soft_without_crashing(tmp_path: Path) -> None:
    img = tmp_path / "avatar.png"
    _make_detailed_avatar(img)
    res = detect_faces(str(img))
    assert res.engine in ("cv2_yunet", "cv2_haar", "unavailable", "error")
