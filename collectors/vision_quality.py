"""Lightweight CPU-only face detection, avatar quality scoring, pHash, and quality OCR.

Designed for the 4 GB free RAM AIC Cloud VPS (**zero PyTorch**):

1. **Image & Avatar Quality** (Pillow + NumPy): checks resolution, brightness,
   flat/placeholder variance, and sharpness (edge variance) to reject blank,
   solid-color, ultra-tiny, or heavily blurred profile pictures.
2. **Face Detection** (OpenCV ``opencv-python-headless`` Haar cascade, optional):
   verifies whether an avatar/profile image contains a real human face, counts
   faces, and checks minimum face area ratio. Fails soft (``engine="unavailable"``)
   when ``cv2`` is not installed.
3. **Perceptual Avatar Match (`dHash-64`)** (Pillow + NumPy): computes a 64-bit
   difference hash and compares Hamming distance (default ``<= 10``) so
   cross-platform IG ↔ FB/LinkedIn avatar matches feed straight into
   ``collectors.identity_confidence.IdentitySignals(avatar_phash_match=True)``.
4. **High-Quality Multi-Pass OCR** (``rapidocr-onnxruntime`` preferred, else
   preprocessed ``tesseract-ocr`` with ``--psm 6`` + ``--psm 11`` sparse pass and
   TSV word-confidence scoring). Runs strictly via argv tuples — never ``shell=True``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Any, Literal

# --------------------------------------------------------------------------- #
# Data models
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ImageQualityReport:
    width: int
    height: int
    brightness: float
    sharpness: float
    std_dev: float
    is_placeholder: bool
    is_blurry: bool
    quality_score: int
    ok: bool


@dataclass(frozen=True, slots=True)
class FaceDetectionResult:
    face_count: int
    primary_box: tuple[int, int, int, int] | None
    face_area_ratio: float
    has_real_face: bool
    quality_ok: bool
    engine: Literal["cv2_yunet", "cv2_haar", "unavailable", "error"]


@dataclass(frozen=True, slots=True)
class OcrResult:
    text: str
    avg_confidence: float
    engine: Literal["rapidocr_onnx", "tesseract_enhanced", "tesseract_sparse", "none"]
    passes_used: tuple[str, ...] = ()

    @property
    def is_reliable(self) -> bool:
        return bool(self.text.strip()) and self.avg_confidence >= 45.0


# --------------------------------------------------------------------------- #
# Image quality & perceptual hash (dHash-64, zero cv2 required)
# --------------------------------------------------------------------------- #


def _load_pil_gray(image_path: str) -> Any | None:
    if not image_path or not os.path.isfile(image_path):
        return None
    try:
        from PIL import Image  # noqa: PLC0415

        with Image.open(image_path) as img:
            return img.convert("L").copy()
    except Exception:
        return None


def assess_image_quality(
    image_path: str,
    *,
    min_dim: int = 80,
    min_std: float = 12.0,
    min_sharpness: float = 18.0,
) -> ImageQualityReport | None:
    """Measure resolution, brightness, placeholder flatness, and edge sharpness."""
    gray = _load_pil_gray(image_path)
    if gray is None:
        return None
    try:
        import numpy as np  # noqa: PLC0415
    except ImportError:
        return None

    arr = np.asarray(gray, dtype=np.float32)
    h, w = arr.shape[:2]
    brightness = float(arr.mean())
    std_dev = float(arr.std())

    # Lightweight Laplacian approximation (works without OpenCV).
    if h >= 3 and w >= 3:
        lap = (
            -4.0 * arr[1:-1, 1:-1]
            + arr[:-2, 1:-1]
            + arr[2:, 1:-1]
            + arr[1:-1, :-2]
            + arr[1:-1, 2:]
        )
        sharpness = float(lap.var())
    else:
        sharpness = 0.0

    is_placeholder = std_dev < min_std or brightness < 8.0 or brightness > 250.0
    is_blurry = sharpness < min_sharpness
    res_ok = w >= min_dim and h >= min_dim

    score = 0
    if res_ok:
        score += 30
    if not is_placeholder:
        score += 35
    if not is_blurry:
        score += 25
    if 30.0 <= brightness <= 225.0:
        score += 10

    ok = res_ok and not is_placeholder and not is_blurry
    return ImageQualityReport(
        width=w,
        height=h,
        brightness=round(brightness, 2),
        sharpness=round(sharpness, 2),
        std_dev=round(std_dev, 2),
        is_placeholder=is_placeholder,
        is_blurry=is_blurry,
        quality_score=score,
        ok=ok,
    )


def dhash_64(image_path: str) -> str | None:
    """Compute a 64-bit difference hash (16 hex chars) for fast avatar matching."""
    gray = _load_pil_gray(image_path)
    if gray is None:
        return None
    try:
        from PIL import Image  # noqa: PLC0415

        small = gray.resize((9, 8), Image.Resampling.LANCZOS)
        pixels = list(small.getdata())
    except Exception:
        return None

    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return f"{bits:016x}"


def hamming_distance(hash_a: str, hash_b: str) -> int:
    """Bitwise Hamming distance between two 16-char hex perceptual hashes."""
    if not hash_a or not hash_b or len(hash_a) != len(hash_b):
        return 64
    return (int(hash_a, 16) ^ int(hash_b, 16)).bit_count()


def avatar_phash_matches(
    path_a: str,
    path_b: str,
    *,
    max_hamming: int = 10,
    reject_placeholders: bool = True,
) -> bool:
    """Return ``True`` when two non-placeholder avatars match visually."""
    if reject_placeholders:
        qa = assess_image_quality(path_a)
        qb = assess_image_quality(path_b)
        if qa is None or qb is None or qa.is_placeholder or qb.is_placeholder:
            return False
    ha = dhash_64(path_a)
    hb = dhash_64(path_b)
    if not ha or not hb:
        return False
    return hamming_distance(ha, hb) <= max_hamming


# --------------------------------------------------------------------------- #
# Face detection (optional OpenCV headless Haar cascade, zero PyTorch)
# --------------------------------------------------------------------------- #


def detect_faces(
    image_path: str,
    *,
    min_face_area_ratio: float = 0.03,
    min_neighbors: int = 5,
    score_threshold: float = 0.70,
) -> FaceDetectionResult:
    """Detect real human faces via OpenCV YuNet ONNX (v5+) or Haar cascade (v4)."""
    if not image_path or not os.path.isfile(image_path):
        return FaceDetectionResult(0, None, 0.0, False, False, "error")
    try:
        import cv2  # noqa: PLC0415
    except ImportError:
        return FaceDetectionResult(0, None, 0.0, False, False, "unavailable")

    try:
        # 1. Prefer OpenCV YuNet (FaceDetectorYN, ~230 KB ONNX, far higher accuracy than Haar).
        yunet_candidates = (
            os.environ.get("KALKI_YUNET_MODEL", ""),
            "/opt/kalki/geodata/face_detection_yunet_2023mar.onnx",
        )
        yunet_path = next((p for p in yunet_candidates if p and os.path.isfile(p)), "")
        if hasattr(cv2, "FaceDetectorYN") and yunet_path:
            color = cv2.imread(image_path)
            if color is None or color.size == 0:
                return FaceDetectionResult(0, None, 0.0, False, False, "error")
            h, w = color.shape[:2]
            det = cv2.FaceDetectorYN.create(yunet_path, "", (w, h), score_threshold=score_threshold)
            _, faces = det.detect(color)
            if faces is None or len(faces) == 0:
                return FaceDetectionResult(0, None, 0.0, False, False, "cv2_yunet")
            boxes = [(int(f[0]), int(f[1]), int(f[2]), int(f[3])) for f in faces]
            primary = max(boxes, key=lambda b: b[2] * b[3])
            area_ratio = (primary[2] * primary[3]) / float(w * h)
            quality = assess_image_quality(image_path)
            quality_ok = bool(quality.ok) if quality is not None else True
            return FaceDetectionResult(
                face_count=len(boxes),
                primary_box=primary,
                face_area_ratio=round(area_ratio, 4),
                has_real_face=area_ratio >= min_face_area_ratio,
                quality_ok=quality_ok and area_ratio >= min_face_area_ratio,
                engine="cv2_yunet",
            )

        # 2. Fallback to Haar Cascade on OpenCV 4.x.
        if not hasattr(cv2, "CascadeClassifier"):
            return FaceDetectionResult(0, None, 0.0, False, False, "unavailable")
        img = cv2.imread(image_path, cv2.IMREAD_GRAYSCALE)
        if img is None or img.size == 0:
            return FaceDetectionResult(0, None, 0.0, False, False, "error")
        h, w = img.shape[:2]
        cascade_candidates = (
            os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml"),
            "/opt/kalki/geodata/haarcascade_frontalface_default.xml",
            "/usr/share/opencv4/haarcascades/haarcascade_frontalface_default.xml",
        )
        cascade_path = next((p for p in cascade_candidates if os.path.isfile(p)), "")
        if not cascade_path:
            return FaceDetectionResult(0, None, 0.0, False, False, "unavailable")
        detector = cv2.CascadeClassifier(cascade_path)
        if detector.empty():
            return FaceDetectionResult(0, None, 0.0, False, False, "error")
        faces = detector.detectMultiScale(
            img,
            scaleFactor=1.1,
            minNeighbors=min_neighbors,
            minSize=(24, 24),
        )
        if len(faces) == 0:
            return FaceDetectionResult(0, None, 0.0, False, False, "cv2_haar")

        boxes = [(int(x), int(y), int(bw), int(bh)) for (x, y, bw, bh) in faces]
        primary = max(boxes, key=lambda b: b[2] * b[3])
        area_ratio = (primary[2] * primary[3]) / float(w * h)
        quality = assess_image_quality(image_path)
        quality_ok = bool(quality.ok) if quality is not None else True
        return FaceDetectionResult(
            face_count=len(boxes),
            primary_box=primary,
            face_area_ratio=round(area_ratio, 4),
            has_real_face=area_ratio >= min_face_area_ratio,
            quality_ok=quality_ok and area_ratio >= min_face_area_ratio,
            engine="cv2_haar",
        )
    except Exception:
        return FaceDetectionResult(0, None, 0.0, False, False, "error")


# --------------------------------------------------------------------------- #
# Quality OCR (RapidOCR ONNX preferred -> preprocessed Tesseract multi-pass)
# --------------------------------------------------------------------------- #


def preprocess_for_ocr(image_path: str, out_path: str, *, min_width: int = 1200) -> bool:
    """Upscale, normalize contrast, and sharpen a banner/cover image for cleaner OCR."""
    gray = _load_pil_gray(image_path)
    if gray is None:
        return False
    try:
        from PIL import Image, ImageFilter, ImageOps  # noqa: PLC0415

        w, h = gray.size
        if w > 0 and w < min_width:
            scale = min(3.0, min_width / float(w))
            gray = gray.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
        gray = ImageOps.autocontrast(gray, cutoff=1)
        gray = gray.filter(ImageFilter.UnsharpMask(radius=1.4, percent=140, threshold=3))
        gray.save(out_path, format="PNG")
        return True
    except Exception:
        return False


def parse_tesseract_tsv_confidence(tsv: str) -> tuple[str, float]:
    """Extract joined words and mean word confidence (0-100) from Tesseract TSV output."""
    words: list[str] = []
    confs: list[float] = []
    for line in tsv.splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) < 12:
            continue
        word = parts[11].strip()
        if not word:
            continue
        try:
            conf = float(parts[10])
        except ValueError:
            continue
        if conf >= 0:
            words.append(word)
            confs.append(conf)
    avg = (sum(confs) / len(confs)) if confs else 0.0
    return " ".join(words), round(avg, 2)


def _run_rapidocr(image_path: str) -> OcrResult | None:
    try:
        from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415
    except ImportError:
        return None
    try:
        engine = RapidOCR()
        result, _ = engine(image_path)
        if not result:
            return OcrResult(text="", avg_confidence=0.0, engine="rapidocr_onnx", passes_used=("rapidocr",))
        lines: list[str] = []
        confs: list[float] = []
        for entry in result:
            if len(entry) >= 3:
                txt = str(entry[1]).strip()
                score = float(entry[2]) * 100.0
                if txt:
                    lines.append(txt)
                    confs.append(score)
        avg = (sum(confs) / len(confs)) if confs else 0.0
        return OcrResult(
            text="\n".join(lines),
            avg_confidence=round(avg, 2),
            engine="rapidocr_onnx",
            passes_used=("rapidocr",),
        )
    except Exception:
        return None


def _run_tesseract_tsv(tesseract_bin: str, img_path: str, psm: str, timeout_s: float) -> tuple[str, float]:
    try:
        proc = subprocess.run(
            (tesseract_bin, img_path, "stdout", "--oem", "1", "--psm", psm, "tsv"),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0:
            return "", 0.0
        return parse_tesseract_tsv_confidence(proc.stdout)
    except (OSError, subprocess.SubprocessError):
        return "", 0.0


def extract_text_with_quality(image_path: str, *, timeout_s: float = 15.0) -> OcrResult:
    """Extract text with confidence scoring using the best available CPU OCR engine."""
    if not image_path or not os.path.isfile(image_path):
        return OcrResult(text="", avg_confidence=0.0, engine="none")

    rapid = _run_rapidocr(image_path)
    if rapid is not None and rapid.text.strip():
        return rapid

    tesseract_bin = shutil.which("tesseract")
    if not tesseract_bin:
        return OcrResult(text="", avg_confidence=0.0, engine="none")

    with tempfile.TemporaryDirectory(prefix="kalki_ocr_") as tmp:
        pre_path = os.path.join(tmp, "preprocessed.png")
        target = pre_path if preprocess_for_ocr(image_path, pre_path) else image_path

        block_text, block_conf = _run_tesseract_tsv(tesseract_bin, target, "6", timeout_s)
        sparse_text, sparse_conf = _run_tesseract_tsv(tesseract_bin, target, "11", timeout_s)

        if sparse_conf > block_conf and len(sparse_text) >= max(4, len(block_text) // 2):
            return OcrResult(
                text=sparse_text,
                avg_confidence=sparse_conf,
                engine="tesseract_sparse",
                passes_used=("preprocess", "psm6_tsv", "psm11_tsv"),
            )
        return OcrResult(
            text=block_text,
            avg_confidence=block_conf,
            engine="tesseract_enhanced",
            passes_used=("preprocess", "psm6_tsv", "psm11_tsv"),
        )
