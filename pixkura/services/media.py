"""OpenCV fast-path image decoding, tensor preprocessing, and MP4 Ugoira encoding."""
import logging
import os
import shutil
import tempfile

import numpy as np
from PIL import Image

try:
    import cv2 as _cv2  # Fast C++ decode — releases GIL, enables true thread parallelism
    import cv2.utils.logging as _cvlog
    _cvlog.setLogLevel(_cvlog.LOG_LEVEL_SILENT)
    _CV2_AVAILABLE = True
except Exception:
    _cv2 = None
    _CV2_AVAILABLE = False

def convert_frames_to_mp4(pil_frames, durations, mp4_filepath):
    """
    Converts a list of PIL Images and frame durations (in ms) into an MP4 video using OpenCV.
    Handles odd dimensions by padding/resizing to even numbers and preserves variable frame timing.
    Writes to an ASCII temp file first to support Unicode paths on Windows.
    """
    if not _CV2_AVAILABLE or _cv2 is None or not pil_frames:
        return False

    try:
        w, h = pil_frames[0].size
        if w <= 0 or h <= 0:
            return False
        w_even = w + (w % 2)
        h_even = h + (h % 2)

        clean_delays = [max(10, int(d) if d else 100) for d in (durations or [100] * len(pil_frames))]
        if len(clean_delays) < len(pil_frames):
            clean_delays.extend([100] * (len(pil_frames) - len(clean_delays)))

        min_delay = min(clean_delays) if clean_delays else 100
        max_delay = max(clean_delays) if clean_delays else 100

        if max_delay - min_delay <= 5:
            avg_delay = sum(clean_delays) / len(clean_delays)
            fps = min(60.0, max(1.0, 1000.0 / avg_delay))
            frame_repeats = [1] * len(pil_frames)
        else:
            fps = min(60.0, max(10.0, round(1000.0 / min_delay)))
            frame_interval_ms = 1000.0 / fps
            frame_repeats = []
            acc_ms = 0.0
            for d in clean_delays[:len(pil_frames)]:
                acc_ms += d
                rep = max(1, int(round(acc_ms / frame_interval_ms)))
                acc_ms -= rep * frame_interval_ms
                frame_repeats.append(min(rep, 300))

        os.makedirs(os.path.dirname(os.path.abspath(mp4_filepath)), exist_ok=True)
        tmp_mp4 = None
        fd, tmp_mp4 = tempfile.mkstemp(suffix=".mp4")
        os.close(fd)

        writer = None
        for fourcc_str in ('mp4v', 'avc1'):
            try:
                fourcc = _cv2.VideoWriter_fourcc(*fourcc_str)
                vw = _cv2.VideoWriter(tmp_mp4, fourcc, float(fps), (w_even, h_even))
                if vw is not None and vw.isOpened():
                    writer = vw
                    break
            except Exception:
                continue

        if writer is None:
            if os.path.exists(tmp_mp4):
                try:
                    os.remove(tmp_mp4)
                except OSError:
                    pass
            return False

        try:
            for img, rep in zip(pil_frames, frame_repeats):
                if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in getattr(img, 'info', {})):
                    canvas = Image.new('RGB', img.size, (255, 255, 255))
                    rgba = img.convert('RGBA')
                    canvas.paste(rgba, mask=rgba.split()[3])
                    img_rgb = canvas
                else:
                    img_rgb = img.convert('RGB')

                if img_rgb.size != (w_even, h_even):
                    img_rgb = img_rgb.resize((w_even, h_even), Image.Resampling.BILINEAR)

                bgr = np.asarray(img_rgb, dtype=np.uint8)[:, :, ::-1].copy()
                for _ in range(rep):
                    writer.write(bgr)
        finally:
            writer.release()

        if os.path.exists(tmp_mp4) and os.path.getsize(tmp_mp4) > 0:
            if os.path.exists(mp4_filepath):
                try:
                    os.remove(mp4_filepath)
                except OSError:
                    pass
            shutil.move(tmp_mp4, mp4_filepath)
            return True
        else:
            if os.path.exists(tmp_mp4):
                try:
                    os.remove(tmp_mp4)
                except OSError:
                    pass
            return False
    except Exception as e:
        logging.error(f"Error converting Ugoira frames to MP4: {e}")
        _tmp = locals().get("tmp_mp4")
        if _tmp and os.path.exists(_tmp):
            try:
                os.remove(_tmp)
            except OSError:
                pass
        return False


def _cv2_bgr_to_tensor(img, target_size=448, target_dtype=np.float32, nchw=False, preprocess_mode="wd"):
    """Converts an already-decoded 3-channel uint8 BGR image into an AI tagger input tensor."""
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return None

    if preprocess_mode == "pixai":
        rgb = _cv2.cvtColor(img, _cv2.COLOR_BGR2RGB)
        resized = _cv2.resize(rgb, (target_size, target_size), interpolation=_cv2.INTER_LINEAR)
        arr = (resized.astype(np.float32) * (1.0 / 127.5) - 1.0).astype(target_dtype)
        arr = np.transpose(arr, (2, 0, 1))
        return np.expand_dims(arr, axis=0)

    if preprocess_mode == "camie":
        rgb = _cv2.cvtColor(img, _cv2.COLOR_BGR2RGB)
        scale = target_size / max(h, w)
        nw = max(1, int(w * scale))
        nh = max(1, int(h * scale))
        interp = _cv2.INTER_AREA if scale < 1.0 else _cv2.INTER_CUBIC
        resized = _cv2.resize(rgb, (nw, nh), interpolation=interp)
        padded = np.empty((target_size, target_size, 3), dtype=np.uint8)
        padded[:, :] = (124, 116, 104)
        px = (target_size - nw) // 2
        py = (target_size - nh) // 2
        padded[py:py+nh, px:px+nw] = resized
        mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
        std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
        arr = ((padded.astype(np.float32) / 255.0 - mean) / std).astype(target_dtype)
        arr = np.transpose(arr, (2, 0, 1))
        return np.expand_dims(arr, axis=0)

    scale = target_size / max(h, w)
    nw = max(1, int(w * scale))
    nh = max(1, int(h * scale))
    resized = _cv2.resize(img, (nw, nh), interpolation=_cv2.INTER_LINEAR)
    padded = np.full((target_size, target_size, 3), 255, dtype=target_dtype)
    px = (target_size - nw) // 2
    py = (target_size - nh) // 2
    padded[py:py+nh, px:px+nw] = resized.astype(target_dtype)

    if nchw:
        padded = np.transpose(padded, (2, 0, 1))
    return np.expand_dims(padded, axis=0)


def _decode_bgr_cv2(path):
    """Decodes an image file via OpenCV with RGBA white-background compositing and grayscale handling."""
    if not _CV2_AVAILABLE or _cv2 is None:
        return None
    raw = np.fromfile(path, dtype=np.uint8)
    img = _cv2.imdecode(raw, _cv2.IMREAD_UNCHANGED)
    if img is None:
        return None

    if img.ndim == 2:
        img = _cv2.cvtColor(img, _cv2.COLOR_GRAY2BGR)
    elif img.ndim == 3 and img.shape[2] == 4:
        if img.dtype == np.uint16:
            img = (img / 256).astype(np.uint8)
        b_ch, g_ch, r_ch, a_ch = _cv2.split(img)
        alpha = a_ch.astype(np.float32) / 255.0
        inv_alpha = 1.0 - alpha
        b = (b_ch.astype(np.float32) * alpha + 255.0 * inv_alpha).astype(np.uint8)
        g = (g_ch.astype(np.float32) * alpha + 255.0 * inv_alpha).astype(np.uint8)
        r = (r_ch.astype(np.float32) * alpha + 255.0 * inv_alpha).astype(np.uint8)
        img = _cv2.merge((b, g, r))
    elif img.ndim == 3 and img.shape[2] > 3:
        img = img[:, :, :3]

    if img.dtype == np.uint16:
        img = (img / 256).astype(np.uint8)
    return img


def decode_image_cv2_for_wd14(path, target_size=448, target_dtype=np.float32, nchw=False, preprocess_mode="wd"):
    """
    Fast C++ OpenCV image decoder & preprocessor for AI Taggers (WD14 / WD v3, PixAI v0.9, Camie v2).
    Properly handles 4-channel RGBA/BGRA transparency (compositing onto a white background)
    and 2D grayscale images, matching WD14Tagger.preprocess_image.
    """
    img = _decode_bgr_cv2(path)
    if img is None:
        return None
    return _cv2_bgr_to_tensor(img, target_size=target_size, target_dtype=target_dtype, nchw=nchw, preprocess_mode=preprocess_mode)


def decode_image_cv2_multi(path, sub_specs):
    """
    Single-decode OpenCV fast-path for heterogeneous ensembles (e.g. All Best 3-in-1):
    Reads and decodes the image from disk ONCE, then produces each sub-model's exact input tensor.
    sub_specs: list of (model_key, target_size, target_dtype, nchw, preprocess_mode).
    Returns dict {model_key: tensor} or None.
    """
    img = _decode_bgr_cv2(path)
    if img is None:
        return None
    result = {}
    for model_key, t_size, t_dtype, is_nchw, p_mode in sub_specs:
        t = _cv2_bgr_to_tensor(img, target_size=t_size, target_dtype=t_dtype, nchw=is_nchw, preprocess_mode=p_mode)
        if t is None:
            return None
        result[model_key] = t
    return result
