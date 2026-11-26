import base64
import glob
import os
import threading
import time
import urllib.request
import cv2
import numpy as np

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
OWNER_IMG_PATH = os.path.join(BACKEND_DIR, "owner_face.jpg")
DATASET_DIR = os.path.abspath(os.path.join(BACKEND_DIR, "..", "photo dataste"))

FACE_XML = os.path.join(BACKEND_DIR, "haarcascade_frontalface_default.xml")
EYE_XML = os.path.join(BACKEND_DIR, "haarcascade_eye.xml")

MODELS_DIR = os.path.join(BACKEND_DIR, "models")
YUNET_PATH = os.path.join(MODELS_DIR, "face_detection_yunet_2023mar.onnx")
SFACE_PATH = os.path.join(MODELS_DIR, "face_recognition_sface_2021dec.onnx")

VALID_IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
OWNER_COSINE_THRESHOLD = 0.40

_STATE_LOCK = threading.Lock()


def get_working_cascade(filename, local_path):
    paths_to_try = []
    if hasattr(cv2, "data") and hasattr(cv2.data, "haarcascades") and cv2.data.haarcascades:
        paths_to_try.append(os.path.join(cv2.data.haarcascades, filename))
    paths_to_try.append(local_path)

    for p in paths_to_try:
        if p and os.path.exists(p):
            c = cv2.CascadeClassifier(p)
            if not c.empty():
                return c

    try:
        url = f"https://raw.githubusercontent.com/opencv/opencv/4.x/data/haarcascades/{filename}"
        urllib.request.urlretrieve(url, local_path)
        c = cv2.CascadeClassifier(local_path)
        if not c.empty():
            return c
    except Exception:
        pass
    return None


face_cascade = get_working_cascade("haarcascade_frontalface_default.xml", FACE_XML)
eye_cascade = get_working_cascade("haarcascade_eye.xml", EYE_XML)

_yunet_detector = None
_sface_recognizer = None

if os.path.exists(YUNET_PATH) and hasattr(cv2, "FaceDetectorYN"):
    try:
        _yunet_detector = cv2.FaceDetectorYN.create(YUNET_PATH, "", (320, 240), 0.65, 0.3, 5000)
    except Exception as e:
        print(f"[YUNET INIT WARN] {e}")

if os.path.exists(SFACE_PATH) and hasattr(cv2, "FaceRecognizerSF"):
    try:
        _sface_recognizer = cv2.FaceRecognizerSF.create(SFACE_PATH, "")
    except Exception as e:
        print(f"[SFACE INIT WARN] {e}")


_dataset_cache = {
    "signature": None,
    "entries": []  # list of {"name": str, "feature": np.ndarray, "crop": np.ndarray}
}

blink_state = {
    "blink_count": 0,
    "open_frames": 0,
    "closed_frames": 0,
    "in_blink": False
}

activity_state = {
    "prev_gray": None,
    "baseline_motion": 2.0,
    "unknown_streak": 0,
    "unknown_first_ts": None,
    "owner_streak": 0
}

REQUIRED_BLINKS = 3

spoof_state = {
    "prev_face_gray": None,
    "noblink_frames": 0,
    "last_blink_count": 0,
    "cue_streak": 0,
    "spoof_locked": False
}


def decode_base64_frame(image_base64):
    try:
        if "," in image_base64:
            image_base64 = image_base64.split(",")[1]
        img_bytes = base64.b64decode(image_base64)
        np_arr = np.frombuffer(img_bytes, np.uint8)
        return cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
    except Exception:
        return None


def _detect_largest_face_yunet(bgr_img):
    if _yunet_detector is None or bgr_img is None:
        return None, None

    h, w = bgr_img.shape[:2]
    scale = min(1.0, 960.0 / float(max(h, w)))
    work = cv2.resize(bgr_img, (max(1, int(w * scale)), max(1, int(h * scale)))) if scale < 1.0 else bgr_img
    wh, ww = work.shape[:2]

    _yunet_detector.setInputSize((ww, wh))
    _, faces = _yunet_detector.detect(work)
    if faces is None or len(faces) == 0:
        return None, None

    faces = sorted(faces, key=lambda f: float(f[2]) * float(f[3]), reverse=True)
    best = faces[0]
    return work, best


def _extract_face_feature(bgr_img):
    """Returns (feature_vector_or_None, 128x128_crop_or_None, bbox_on_work_or_None, work_img)."""
    if bgr_img is None:
        return None, None, None, None

    work, face_row = _detect_largest_face_yunet(bgr_img)
    if face_row is not None:
        x, y, fw, fh = [int(v) for v in face_row[:4]]
        wh, ww = work.shape[:2]
        x1 = max(0, x)
        y1 = max(0, y)
        x2 = min(ww, x + fw)
        y2 = min(wh, y + fh)
        crop = work[y1:y2, x1:x2]
        if crop.size == 0:
            return None, None, None, work

        feat = None
        if _sface_recognizer is not None:
            try:
                aligned = _sface_recognizer.alignCrop(work, face_row)
                feat = _sface_recognizer.feature(aligned)
            except Exception:
                feat = None

        return feat, cv2.resize(crop, (128, 128)), (x1, y1, x2 - x1, y2 - y1), work

    # Fallback to Haar Cascade if YuNet didn't find a face
    if face_cascade is None or face_cascade.empty():
        return None, None, None, bgr_img

    gray = cv2.cvtColor(bgr_img, cv2.COLOR_BGR2GRAY)
    gray_eq = cv2.equalizeHist(gray)
    faces = face_cascade.detectMultiScale(gray_eq, scaleFactor=1.12, minNeighbors=5, minSize=(60, 60))
    if len(faces) == 0:
        return None, None, None, bgr_img

    faces = sorted(faces, key=lambda f: f[2] * f[3], reverse=True)
    fx, fy, fw, fh = [int(v) for v in faces[0]]
    crop = bgr_img[fy:fy + fh, fx:fx + fw]
    if crop.size == 0:
        return None, None, None, bgr_img

    return None, cv2.resize(crop, (128, 128)), (fx, fy, fw, fh), bgr_img


def _list_dataset_files():
    paths = []
    if os.path.isdir(DATASET_DIR):
        for root, _, files in os.walk(DATASET_DIR):
            for fname in sorted(files):
                if os.path.splitext(fname)[1].lower() in VALID_IMG_EXTS:
                    paths.append(os.path.join(root, fname))
    if not paths and os.path.exists(OWNER_IMG_PATH):
        paths.append(OWNER_IMG_PATH)
    return paths


def _ensure_dataset_loaded():
    files = _list_dataset_files()
    signature = tuple((p, os.path.getmtime(p)) for p in files if os.path.exists(p))

    if _dataset_cache["signature"] == signature:
        return _dataset_cache["entries"]

    entries = []
    for path in files:
        img = cv2.imread(path)
        if img is None:
            continue
        feat, crop, _, _ = _extract_face_feature(img)
        if crop is None:
            continue
        entries.append({
            "name": os.path.basename(path),
            "feature": feat,
            "crop": crop
        })

    _dataset_cache["signature"] = signature
    _dataset_cache["entries"] = entries
    print(f"[DATASET LOADED] {len(entries)} authorized face(s) ready from {DATASET_DIR}")
    return entries


def get_dataset_info():
    with _STATE_LOCK:
        entries = _ensure_dataset_loaded()
        return {
            "count": len(entries),
            "files": [e["name"] for e in entries],
            "sface_active": _sface_recognizer is not None
        }


def _legacy_crop_score(crop_a, crop_b):
    g1 = cv2.equalizeHist(cv2.cvtColor(crop_a, cv2.COLOR_BGR2GRAY))
    g2 = cv2.equalizeHist(cv2.cvtColor(crop_b, cv2.COLOR_BGR2GRAY))
    res = cv2.matchTemplate(g1, g2, cv2.TM_CCOEFF_NORMED)
    struct_score = float(res[0][0])

    hsv1 = cv2.cvtColor(crop_a, cv2.COLOR_BGR2HSV)
    hsv2 = cv2.cvtColor(crop_b, cv2.COLOR_BGR2HSV)
    hist1 = cv2.calcHist([hsv1], [0, 1], None, [30, 32], [0, 180, 0, 256])
    hist2 = cv2.calcHist([hsv2], [0, 1], None, [30, 32], [0, 180, 0, 256])
    cv2.normalize(hist1, hist1, 0, 1, cv2.NORM_MINMAX)
    cv2.normalize(hist2, hist2, 0, 1, cv2.NORM_MINMAX)
    hist_score = float(cv2.compareHist(hist1, hist2, cv2.HISTCMP_CORREL))
    return (struct_score * 0.70) + (max(0.0, hist_score) * 0.30)


def compare_with_dataset(feat, face_crop):
    entries = _ensure_dataset_loaded()
    if not entries:
        return False, 0.0, None

    best_cosine = -1.0
    best_legacy = 0.0
    best_name = None

    if feat is not None and _sface_recognizer is not None:
        for entry in entries:
            if entry["feature"] is None:
                continue
            sim = float(_sface_recognizer.match(feat, entry["feature"], cv2.FaceRecognizerSF_FR_COSINE))
            if sim > best_cosine:
                best_cosine = sim
                best_name = entry["name"]

        if best_name is not None:
            is_owner = best_cosine >= OWNER_COSINE_THRESHOLD
            conf_pct = round(max(0.0, min(100.0, (best_cosine / 0.75) * 100.0)), 1)
            return is_owner, conf_pct, best_name

    # Legacy fallback if SFace model wasn't available
    for entry in entries:
        score = _legacy_crop_score(face_crop, entry["crop"])
        if score > best_legacy:
            best_legacy = score
            best_name = entry["name"]

    is_owner = best_legacy >= 0.55
    return is_owner, round(max(0.0, best_legacy) * 100.0, 1), best_name


def detect_real_face_and_eyes(frame):
    if frame is None:
        return None, None, 0.0, False, None, None

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    if float(np.mean(gray)) < 18.0 or float(np.std(gray)) < 12.0:
        return None, None, 0.0, False, None, None

    feat, crop, bbox, work = _extract_face_feature(frame)
    if crop is None or bbox is None:
        return None, None, 0.0, False, None, None

    fx, fy, fw, fh = bbox
    work_gray = cv2.equalizeHist(cv2.cvtColor(work, cv2.COLOR_BGR2GRAY))
    upper_gray = work_gray[fy:fy + max(1, int(fh * 0.58)), fx:fx + fw]
    eyes_open = True

    if eye_cascade is not None and not eye_cascade.empty() and upper_gray.size > 0:
        eyes = eye_cascade.detectMultiScale(upper_gray, scaleFactor=1.08, minNeighbors=4, minSize=(14, 14))
        eyes_open = len(eyes) >= 1

    ear_val = 0.31 if eyes_open else 0.15
    return feat, crop, ear_val, (not eyes_open), bbox, work


def _reset_spoof_state():
    spoof_state["prev_face_gray"] = None
    spoof_state["noblink_frames"] = 0
    spoof_state["last_blink_count"] = 0
    spoof_state["cue_streak"] = 0
    spoof_state["spoof_locked"] = False


def _detect_photo_spoof(work_img, bbox, face_crop, blink_count, scene_mode):
    """Detects phone-screen / printed-photo presentation attacks framing the owner's face."""
    if work_img is None or bbox is None or face_crop is None:
        _reset_spoof_state()
        return False, []

    reasons = []
    cue_score = 0.0
    wh, ww = work_img.shape[:2]
    fx, fy, fw, fh = bbox
    face_area = max(1, fw * fh)
    fcx, fcy = fx + fw * 0.5, fy + fh * 0.5

    gray = cv2.cvtColor(work_img, cv2.COLOR_BGR2GRAY)
    blurred = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blurred, 55, 160)
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    has_rect_frame = False
    for cnt in contours:
        rx, ry, rw, rh = cv2.boundingRect(cnt)
        rect_area = rw * rh
        if rect_area < face_area * 1.18 or rect_area > (ww * wh * 0.85):
            continue
        if rw > ww * 0.92 or rh > wh * 0.92:
            continue
        if rx <= fcx <= (rx + rw) and ry <= fcy <= (ry + rh):
            peri = cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, 0.04 * peri, True)
            fill_ratio = cv2.contourArea(cnt) / float(max(1, rect_area))
            if 4 <= len(approx) <= 7 and fill_ratio >= 0.45:
                has_rect_frame = True
                break

    if has_rect_frame:
        cue_score += 0.50
        reasons.append("phone/photo rectangular frame")

    # Screen glare / backlit white hotspot check around the face
    pad_x = int(fw * 0.35)
    pad_y = int(fh * 0.35)
    x1, y1 = max(0, fx - pad_x), max(0, fy - pad_y)
    x2, y2 = min(ww, fx + fw + pad_x), min(wh, fy + fh + pad_y)
    roi_gray = gray[y1:y2, x1:x2]
    if roi_gray.size > 0 and float(np.mean(roi_gray > 246)) > 0.045:
        cue_score += 0.25
        reasons.append("screen backlight glare")

    # Static 2D frozen-face check
    cur_face = cv2.resize(cv2.cvtColor(face_crop, cv2.COLOR_BGR2GRAY), (64, 64))
    prev_face = spoof_state["prev_face_gray"]
    spoof_state["prev_face_gray"] = cur_face
    if prev_face is not None:
        face_delta = float(np.mean(cv2.absdiff(prev_face, cur_face)))
        if face_delta < 2.2 and blink_count == 0:
            cue_score += 0.25
            reasons.append("static 2D face")

    if cue_score >= 0.45:
        spoof_state["cue_streak"] += 1
    else:
        spoof_state["cue_streak"] = max(0, spoof_state["cue_streak"] - 1)

    if blink_count > spoof_state["last_blink_count"]:
        spoof_state["last_blink_count"] = blink_count
        spoof_state["noblink_frames"] = 0
    elif blink_count < REQUIRED_BLINKS:
        spoof_state["noblink_frames"] += 1

    is_spoof = (
        spoof_state["cue_streak"] >= 5
        or (scene_mode == "cockpit" and blink_count < REQUIRED_BLINKS and (
            spoof_state["noblink_frames"] >= 18
            or (spoof_state["noblink_frames"] >= 9 and cue_score >= 0.25)
        ))
    )

    if is_spoof:
        spoof_state["spoof_locked"] = True
        if blink_count < REQUIRED_BLINKS and scene_mode == "cockpit" and "incomplete blink liveness" not in reasons:
            reasons.append("incomplete blink liveness")

    return spoof_state["spoof_locked"], reasons


def _compute_motion_metrics(frame):
    small_gray = cv2.GaussianBlur(
        cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (160, 120)),
        (5, 5),
        0
    )
    prev = activity_state["prev_gray"]
    activity_state["prev_gray"] = small_gray

    if prev is None:
        return 0.0, False

    diff = cv2.absdiff(prev, small_gray)
    motion_pct = float(np.mean(diff > 26)) * 100.0
    baseline = activity_state["baseline_motion"]
    sudden_spike = (motion_pct >= 18.0 and motion_pct >= baseline * 2.2) or (motion_pct >= 30.0)
    activity_state["baseline_motion"] = (baseline * 0.85) + (min(motion_pct, 18.0) * 0.15)
    return round(motion_pct, 1), sudden_spike


def enroll_owner_face(image_base64, auth_pin=""):
    frame = decode_base64_frame(image_base64)
    if frame is None:
        return {"ok": False, "code": "INVALID_FRAME", "message": "OPTICAL ERROR: Invalid video frame payload."}

    with _STATE_LOCK:
        feat, crop, _, _, _, _ = detect_real_face_and_eyes(frame)
        if crop is None:
            return {
                "ok": False,
                "code": "NO_FACE",
                "message": "OPTICAL SENSOR: No clear facial geometry detected. Align face with CAM-03."
            }

        entries = _ensure_dataset_loaded()
        if entries:
            is_owner, match_confidence, _ = compare_with_dataset(feat, crop)
            pin_authorized = str(auth_pin).strip() == "2026"

            if not is_owner and not pin_authorized:
                return {
                    "ok": False,
                    "code": "UNAUTHORIZED_OVERWRITE",
                    "match_confidence": match_confidence,
                    "message": f"SECURITY LOCK: Biometric overwrite denied ({match_confidence}% match). Verify Owner Face or enter Passcode first."
                }

        os.makedirs(DATASET_DIR, exist_ok=True)
        enrolled_path = os.path.join(DATASET_DIR, f"enrolled_owner_{int(time.time())}.jpg")
        cv2.imwrite(enrolled_path, frame)
        cv2.imwrite(OWNER_IMG_PATH, crop)
        _dataset_cache["signature"] = None
        _ensure_dataset_loaded()

    reset_liveness_session()
    return {
        "ok": True,
        "code": "ENROLLED",
        "owner_enrolled": True,
        "message": f"BIOMETRIC ID LOCKED: Owner photo added to authorized dataset. Blink {REQUIRED_BLINKS} times ({REQUIRED_BLINKS}/{REQUIRED_BLINKS}) to authenticate."
    }


def reset_liveness_session():
    with _STATE_LOCK:
        blink_state["blink_count"] = 0
        blink_state["open_frames"] = 0
        blink_state["closed_frames"] = 0
        blink_state["in_blink"] = False
        activity_state["unknown_streak"] = 0
        activity_state["unknown_first_ts"] = None
        activity_state["owner_streak"] = 0
        _reset_spoof_state()


def process_liveness_frame(image_base64, scene_mode="standby", audio_spike=False, is_tampered=False):
    try:
        frame = decode_base64_frame(image_base64)
        if frame is None:
            return {
                "ok": True,
                "face_detected": False,
                "is_owner": False,
                "owner_enrolled": False,
                "ear": 0.0,
                "blink_count": 0,
                "liveness_passed": False,
                "activity_code": "MONITORING",
                "activity_label": "Invalid frame",
                "should_alert": False,
                "status_text": "OPTICAL SENSOR CALIBRATING..."
            }

        with _STATE_LOCK:
            motion_pct, sudden_spike = _compute_motion_metrics(frame)
            entries = _ensure_dataset_loaded()
            owner_exists = len(entries) > 0

            if is_tampered:
                activity_state["unknown_streak"] += 1
                return {
                    "ok": True,
                    "face_detected": False,
                    "is_owner": False,
                    "owner_enrolled": owner_exists,
                    "dataset_count": len(entries),
                    "ear": 0.0,
                    "blink_count": blink_state["blink_count"],
                    "liveness_passed": False,
                    "motion_pct": motion_pct,
                    "activity_code": "CAMERA_TAMPER",
                    "activity_label": "Someone covered or blocked the car camera lens with a hand or cloth!",
                    "should_alert": True,
                    "status_text": "CAMERA BLINDED — SOMEONE COVERED THE LENS!"
                }

            feat, crop, avg_ear, is_closed, bbox, work_img = detect_real_face_and_eyes(frame)

            if crop is None:
                blink_state["open_frames"] = 0
                blink_state["in_blink"] = False
                activity_state["unknown_streak"] = 0
                activity_state["unknown_first_ts"] = None
                activity_state["owner_streak"] = 0
                _reset_spoof_state()

                if (sudden_spike or (audio_spike and motion_pct >= 8.0)) and scene_mode != "cockpit":
                    return {
                        "ok": True,
                        "face_detected": False,
                        "is_owner": False,
                        "owner_enrolled": owner_exists,
                        "dataset_count": len(entries),
                        "ear": 0.0,
                        "blink_count": blink_state["blink_count"],
                        "liveness_passed": False,
                        "motion_pct": motion_pct,
                        "activity_code": "GLASS_BREAK",
                        "activity_label": "Someone is breaking the car glass! (Sudden violent impact/motion detected near vehicle)",
                        "should_alert": True,
                        "status_text": "ALERT: SOMEONE IS BREAKING A GLASS!"
                    }

                return {
                    "ok": True,
                    "face_detected": False,
                    "is_owner": False,
                    "owner_enrolled": owner_exists,
                    "dataset_count": len(entries),
                    "ear": 0.0,
                    "blink_count": blink_state["blink_count"],
                    "liveness_passed": False,
                    "motion_pct": motion_pct,
                    "activity_code": "MONITORING",
                    "activity_label": "Area clear — No person in front of camera.",
                    "should_alert": False,
                    "status_text": "NO FACE DETECTED — MONITORING ACTIVE"
                }

            if not owner_exists:
                return {
                    "ok": True,
                    "face_detected": True,
                    "is_owner": False,
                    "owner_enrolled": False,
                    "dataset_count": 0,
                    "ear": avg_ear,
                    "blink_count": 0,
                    "liveness_passed": False,
                    "motion_pct": motion_pct,
                    "activity_code": "NO_DATASET",
                    "activity_label": "Dataset is empty — Add owner photos to 'photo dataste' or click Enroll.",
                    "should_alert": False,
                    "status_text": "NO AUTHORIZED DATASET — ADD PHOTOS OR ENROLL"
                }

            is_owner, match_confidence, matched_name = compare_with_dataset(feat, crop)

            if is_owner:
                activity_state["unknown_streak"] = 0
                activity_state["unknown_first_ts"] = None
                activity_state["owner_streak"] += 1

                if not is_closed:
                    blink_state["open_frames"] += 1
                    if blink_state["in_blink"]:
                        blink_state["blink_count"] += 1
                        blink_state["in_blink"] = False
                    blink_state["closed_frames"] = 0
                else:
                    if blink_state["open_frames"] >= 2:
                        blink_state["closed_frames"] += 1
                        if blink_state["closed_frames"] >= 1:
                            blink_state["in_blink"] = True

                is_spoof, spoof_reasons = _detect_photo_spoof(
                    work_img, bbox, crop, blink_state["blink_count"], scene_mode
                )
                if is_spoof:
                    blink_state["blink_count"] = 0
                    reason_str = ", ".join(spoof_reasons) if spoof_reasons else "static image / failed 3-blink liveness"
                    return {
                        "ok": True,
                        "face_detected": True,
                        "is_owner": False,
                        "spoof_detected": True,
                        "owner_enrolled": True,
                        "dataset_count": len(entries),
                        "matched_file": matched_name,
                        "match_confidence": match_confidence,
                        "ear": avg_ear,
                        "blink_count": 0,
                        "liveness_passed": False,
                        "motion_pct": motion_pct,
                        "activity_code": "PHOTO_SPOOF",
                        "activity_label": f"PHOTO SPOOFING ATTACK! Someone is showing the owner's photo/phone image ({reason_str}) to unlock the car!",
                        "should_alert": True,
                        "status_text": "PHOTO SPOOF DETECTED! IMAGE/PHONE SCREEN REJECTED"
                    }

                liveness_passed = blink_state["blink_count"] >= REQUIRED_BLINKS

                if liveness_passed:
                    status_text = f"OWNER VERIFIED ({match_confidence}%) | LIVENESS: {REQUIRED_BLINKS}/{REQUIRED_BLINKS} — NO ALERT"
                else:
                    status_text = f"OWNER RECOGNIZED ({match_confidence}%) — NO ALERT | BLINK {blink_state['blink_count']}/{REQUIRED_BLINKS}"

                return {
                    "ok": True,
                    "face_detected": True,
                    "is_owner": True,
                    "spoof_detected": False,
                    "owner_enrolled": True,
                    "dataset_count": len(entries),
                    "matched_file": matched_name,
                    "match_confidence": match_confidence,
                    "ear": avg_ear,
                    "blink_count": blink_state["blink_count"],
                    "liveness_passed": liveness_passed,
                    "motion_pct": motion_pct,
                    "activity_code": "OWNER_AUTHORIZED",
                    "activity_label": f"Authorized owner recognized ({matched_name}, {match_confidence}% match) — Safe, no alert sent.",
                    "should_alert": False,
                    "status_text": status_text
                }

            # Unauthorized / Unknown person detected!
            _reset_spoof_state()
            activity_state["owner_streak"] = 0
            activity_state["unknown_streak"] += 1
            now = time.time()
            if activity_state["unknown_first_ts"] is None:
                activity_state["unknown_first_ts"] = now
            unknown_secs = now - activity_state["unknown_first_ts"]

            is_strike = sudden_spike or (audio_spike and motion_pct >= 7.0)
            if is_strike:
                activity_code = "GLASS_BREAK"
                activity_label = f"Someone (unauthorized person, {match_confidence}% match) is breaking the car glass! Sudden strike/impact detected."
                should_alert = True
            elif scene_mode == "cockpit":
                activity_code = "UNAUTHORIZED_DRIVER"
                activity_label = f"An unauthorized person ({match_confidence}% match) entered the cockpit and tried to access the car ignition!"
                should_alert = activity_state["unknown_streak"] >= 3
            elif unknown_secs >= 8.0:
                activity_code = "LOITERING"
                activity_label = f"An unknown person ({match_confidence}% match) has been loitering suspiciously near the car for {int(unknown_secs)} seconds!"
                should_alert = True
            elif motion_pct >= 10.0:
                activity_code = "SUSPICIOUS_MOVEMENT"
                activity_label = f"An unknown person ({match_confidence}% match) is moving suspiciously and peeking inside the car!"
                should_alert = activity_state["unknown_streak"] >= 3
            else:
                activity_code = "UNKNOWN_PERSON"
                activity_label = f"An unknown person ({match_confidence}% match, not in authorized dataset) approached the vehicle!"
                should_alert = activity_state["unknown_streak"] >= 4

            return {
                "ok": True,
                "face_detected": True,
                "is_owner": False,
                "owner_enrolled": True,
                "dataset_count": len(entries),
                "match_confidence": match_confidence,
                "ear": avg_ear,
                "blink_count": blink_state["blink_count"],
                "liveness_passed": False,
                "motion_pct": motion_pct,
                "unknown_seconds": round(unknown_secs, 1),
                "activity_code": activity_code,
                "activity_label": activity_label,
                "should_alert": should_alert,
                "status_text": f"INTRUDER ({match_confidence}%) — {activity_code.replace('_', ' ')}"
            }
    except Exception as e:
        print(f"[LIVENESS ERROR] {e}")
        return {
            "ok": True,
            "face_detected": False,
            "is_owner": False,
            "owner_enrolled": True,
            "ear": 0.0,
            "blink_count": 0,
            "liveness_passed": False,
            "activity_code": "MONITORING",
            "activity_label": "Optical sensor calibrating...",
            "should_alert": False,
            "status_text": "OPTICAL SENSOR CALIBRATING..."
        }
