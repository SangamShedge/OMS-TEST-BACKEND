# face/dlib_engine.py   dlib engine (batch 68: moved from face_recognition_dlib_service.py)


"""
FACE RECOGNITION ENGINE: DLIB

This file uses:
    - face_recognition
    - dlib

To activate this implementation:
    settings.FACE_ENGINE = "dlib" (see face/service.py)

The public interface is intentionally compatible with the
OpenCV SFace implementation.

Functions:
    - validate_profile_photo(photo_file)
    - verify_employee_face(employee, selfie_file)

Both functions accept uploaded raw image files.
"""

import logging
from functools import lru_cache

import cv2
import face_recognition
import numpy as np

from django.core.exceptions import ObjectDoesNotExist


logger = logging.getLogger(__name__)


# =========================================================
# CONFIGURATION
# =========================================================

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_DIMENSION = 1280

# dlib face encoding configuration.
FACE_DETECTION_MODEL = "hog"
FACE_ENCODING_MODEL = "small"

# One jitter keeps processing reasonably fast.
FACE_ENCODING_JITTERS = 1


# =========================================================
# EXCEPTIONS
# =========================================================

class FaceVerificationError(Exception):
    """Safe, user-facing face verification error."""


# =========================================================
# IMAGE READING
# =========================================================

def _read_uploaded_image(uploaded_file):
    """
    Read a raw uploaded image and convert it into RGB format.

    Supports the same uploaded-file flow as the OpenCV
    implementation.
    """

    if not uploaded_file:
        raise FaceVerificationError("A selfie image is required.")

    if getattr(uploaded_file, "size", 0) > MAX_IMAGE_BYTES:
        raise FaceVerificationError(
            "Image is too large. Upload an image smaller than 8 MB."
        )

    try:
        uploaded_file.seek(0)

        image_bytes = uploaded_file.read(MAX_IMAGE_BYTES + 1)

        uploaded_file.seek(0)

    except Exception as exc:
        raise FaceVerificationError(
            "Unable to read the submitted image."
        ) from exc

    if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
        raise FaceVerificationError(
            "The image is empty or exceeds the 8 MB limit."
        )

    try:
        image_array = np.frombuffer(
            image_bytes,
            dtype=np.uint8,
        )

        image = cv2.imdecode(
            image_array,
            cv2.IMREAD_COLOR,
        )

        if image is None:
            raise ValueError("Invalid image.")

        height, width = image.shape[:2]

        largest_dimension = max(height, width)

        if largest_dimension > MAX_IMAGE_DIMENSION:
            scale = MAX_IMAGE_DIMENSION / largest_dimension

            new_width = max(1, int(width * scale))
            new_height = max(1, int(height * scale))

            image = cv2.resize(
                image,
                (new_width, new_height),
                interpolation=cv2.INTER_AREA,
            )

        # dlib / face_recognition expects RGB, not BGR.
        rgb_image = cv2.cvtColor(
            image,
            cv2.COLOR_BGR2RGB,
        )

        return rgb_image

    except FaceVerificationError:
        raise

    except Exception as exc:
        logger.exception("Could not decode uploaded face image")

        raise FaceVerificationError(
            "The uploaded file is not a supported image."
        ) from exc


def _read_registered_photo(image_bytes):
    """
    Decode the registered employee profile photo.
    """

    if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
        raise FaceVerificationError(
            "Registered profile photo is empty or too large."
        )

    try:
        image_array = np.frombuffer(
            image_bytes,
            dtype=np.uint8,
        )

        image = cv2.imdecode(
            image_array,
            cv2.IMREAD_COLOR,
        )

        if image is None:
            raise ValueError("Invalid registered image.")

        height, width = image.shape[:2]

        largest_dimension = max(height, width)

        if largest_dimension > MAX_IMAGE_DIMENSION:
            scale = MAX_IMAGE_DIMENSION / largest_dimension

            image = cv2.resize(
                image,
                (
                    max(1, int(width * scale)),
                    max(1, int(height * scale)),
                ),
                interpolation=cv2.INTER_AREA,
            )

        return cv2.cvtColor(
            image,
            cv2.COLOR_BGR2RGB,
        )

    except FaceVerificationError:
        raise

    except Exception as exc:
        logger.exception("Could not decode registered profile photo")

        raise FaceVerificationError(
            "Registered profile photo is not a valid image."
        ) from exc


# =========================================================
# FACE DETECTION AND ENCODING
# =========================================================

def _detect_single_face(rgb_image):
    """
    Detect exactly one face and return its dlib face encoding.

    Raises FaceVerificationError if:
        - No face is found.
        - Multiple faces are found.
        - Face encoding cannot be generated.
    """

    try:
        face_locations = face_recognition.face_locations(
            rgb_image,
            number_of_times_to_upsample=1,
            model=FACE_DETECTION_MODEL,
        )

        if not face_locations:
            raise FaceVerificationError(
                "No face detected. Look at the camera with your face clearly visible."
            )

        if len(face_locations) != 1:
            raise FaceVerificationError(
                "Please submit an image containing exactly one visible face."
            )

        encodings = face_recognition.face_encodings(
            rgb_image,
            known_face_locations=face_locations,
            num_jitters=FACE_ENCODING_JITTERS,
            model=FACE_ENCODING_MODEL,
        )

        if not encodings or len(encodings) != 1:
            raise FaceVerificationError(
                "Could not process the detected face. Try a clearer image."
            )

        embedding = encodings[0]

        if embedding is None or len(embedding) == 0:
            raise FaceVerificationError(
                "Could not generate a face representation."
            )

        return embedding

    except FaceVerificationError:
        raise

    except Exception as exc:
        logger.exception("Dlib face detection or encoding failed")

        raise FaceVerificationError(
            "Could not process the detected face. Try a clearer image."
        ) from exc


# =========================================================
# REGISTERED EMPLOYEE FACE CACHE
# =========================================================

@lru_cache(maxsize=512)
def _get_registered_embedding(
    employee_id,
    photo_name,
    updated_at_key,
):
    """
    Cache the registered employee face encoding.

    Cache invalidation is based on:
        - Employee ID
        - Profile photo filename
        - Employee updated_at timestamp
    """

    from app.employees.models import Employee

    try:
        employee = Employee.objects.get(
            pk=employee_id
        )

        if (
            not employee.profile_photo
            or employee.profile_photo.name != photo_name
        ):
            raise FaceVerificationError(
                "The employee's registered profile photo has changed. "
                "Please retry verification."
            )

        with employee.profile_photo.open("rb") as image_file:
            image_bytes = image_file.read(
                MAX_IMAGE_BYTES + 1
            )

    except FaceVerificationError:
        raise

    except ObjectDoesNotExist as exc:
        raise FaceVerificationError(
            "Employee profile was not found."
        ) from exc

    except Exception as exc:
        logger.exception(
            "Could not read registered photo for employee_id=%s",
            employee_id,
        )

        raise FaceVerificationError(
            "Could not read the registered profile photo."
        ) from exc

    rgb_image = _read_registered_photo(image_bytes)

    return _detect_single_face(rgb_image)


# =========================================================
# PROFILE PHOTO VALIDATION
# =========================================================

def validate_profile_photo(photo_file):
    """
    Validate the employee's registered profile photo.

    Exactly one detectable face is required.

    This uses the same dlib engine as attendance verification.
    """

    rgb_image = _read_uploaded_image(photo_file)

    _detect_single_face(rgb_image)

    try:
        photo_file.seek(0)
    except Exception:
        pass

    return True


# =========================================================
# EMPLOYEE FACE VERIFICATION
# =========================================================

def verify_employee_face(employee, selfie_file):
    """
    Compare the registered employee photo against the
    newly uploaded attendance selfie.

    Uses the existing AttendanceSettings.face_match_threshold.

    The threshold remains on a 0-100 scale.

    dlib calculation:
        distance = Euclidean distance between face encodings

        similarity = 1 - distance

        verified = similarity >= threshold

    Note:
        Similarity is a converted distance score, NOT a
        statistically calibrated probability or accuracy percentage.
    """

    if not employee.profile_photo:
        raise FaceVerificationError(
            "No registered profile photo exists for this employee."
        )

    if not selfie_file:
        raise FaceVerificationError(
            "A selfie image is required."
        )

    if not employee.organization_id:
        raise FaceVerificationError(
            "The employee is not linked to an organization."
        )

    try:
        # -------------------------------------------------
        # EXISTING ATTENDANCE SETTING
        # -------------------------------------------------

        from app.attendance.models import AttendanceSettings

        attendance_settings, _ = (
            AttendanceSettings.objects.get_or_create(
                organization_id=employee.organization_id
            )
        )

        threshold_percent = float(
            attendance_settings.face_match_threshold
        )

        # Keep the same 0-1 threshold scale in the response.
        threshold_similarity = threshold_percent / 100.0

        # -------------------------------------------------
        # READ SELFIE
        # -------------------------------------------------

        selfie_image = _read_uploaded_image(
            selfie_file
        )

        # -------------------------------------------------
        # GET REGISTERED FACE ENCODING
        # -------------------------------------------------

        updated_at_key = (
            employee.updated_at.isoformat()
            if employee.updated_at
            else ""
        )

        registered_embedding = _get_registered_embedding(
            employee.pk,
            employee.profile_photo.name,
            updated_at_key,
        )

        # -------------------------------------------------
        # GET SELFIE FACE ENCODING
        # -------------------------------------------------

        selfie_embedding = _detect_single_face(
            selfie_image
        )

        # -------------------------------------------------
        # DLIB FACE DISTANCE
        # -------------------------------------------------

        face_distance = float(
            face_recognition.face_distance(
                [registered_embedding],
                selfie_embedding,
            )[0]
        )

        # Convert distance into a higher-is-better score.
        similarity = 1.0 - face_distance

        verified = (
            similarity >= threshold_similarity
        )

        return {
            "verified": verified,
            "similarity": similarity,
            "threshold": threshold_similarity,
            "threshold_percent": threshold_percent,
        }

    except FaceVerificationError:
        raise

    except Exception as exc:
        logger.exception(
            "Unexpected dlib face verification error for employee_id=%s",
            employee.pk,
        )

        raise FaceVerificationError(
            "Face verification failed. Check the server logs."
        ) from exc
