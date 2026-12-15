"""
Face check engine switch (batch 51). Everything imports from this module; it hands the work to one engine:

  settings.FACE_ENGINE = "dlib"    -> face_recognition_dlib_service   (default)
                         "opencv"  -> face_recognition_opencv_service

If dlib cannot be loaded on a server (package missing / not built), the OpenCV engine is used and a warning is
logged, instead of the backend failing to start.

Threshold: the company setting face_match_threshold (default 35) is on the OpenCV SFace scale (its usual cut-off
is 36.3). dlib's usual cut-off is a distance of 0.6 = 40 on its scale, so with dlib the check uses the setting
+ FACE_DLIB_THRESHOLD_OFFSET (default 5, max 100). The response says which engine and threshold were used.
"""
import importlib
import logging

from django.conf import settings

logger = logging.getLogger(__name__)

ENGINES = {"dlib": "app.attendance.face_recognition_dlib_service",
           "opencv": "app.attendance.face_recognition_opencv_service"}


class FaceVerificationError(Exception):
    """Raised for every face check problem, whichever engine is used."""


_engine = None
_engine_name = None


def _load():
    global _engine, _engine_name
    if _engine is not None:
        return _engine
    wanted = str(getattr(settings, "FACE_ENGINE", "dlib") or "dlib").lower()
    if wanted not in ENGINES:
        logger.warning("FACE_ENGINE=%r is not known; using dlib.", wanted)
        wanted = "dlib"
    try:
        _engine = importlib.import_module(ENGINES[wanted])
        _engine_name = wanted
    except Exception:                      # noqa: BLE001 - dlib not installed / not built
        if wanted == "opencv":
            raise
        logger.warning("Face engine 'dlib' could not be loaded; using 'opencv'.", exc_info=True)
        _engine = importlib.import_module(ENGINES["opencv"])
        _engine_name = "opencv"
    return _engine


def engine_name():
    _load()
    return _engine_name


def _call(fn_name, *args, **kwargs):
    engine = _load()
    try:
        return getattr(engine, fn_name)(*args, **kwargs)
    except engine.FaceVerificationError as exc:
        raise FaceVerificationError(str(exc)) from exc


def validate_profile_photo(photo_file):
    return _call("validate_profile_photo", photo_file)


def verify_employee_face(employee, selfie_file):
    result = _call("verify_employee_face", employee, selfie_file)
    result["engine"] = _engine_name
    if _engine_name == "dlib":
        offset = float(getattr(settings, "FACE_DLIB_THRESHOLD_OFFSET", 5) or 0)
        percent = min(float(result.get("threshold_percent") or 0) + offset, 100.0)
        result["threshold_percent"] = percent
        result["threshold"] = percent / 100.0
        result["verified"] = float(result.get("similarity") or 0) >= result["threshold"]
    return result
