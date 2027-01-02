"""
Batch 68: face files in one folder.
  engine.py       OpenCV YuNet + SFace (profile photo check, 1:1 verify, kiosk signatures)
  dlib_engine.py  dlib engine (FACE_ENGINE = "dlib")
  service.py      engine switch used by punches / profile photos
  identify.py     kiosk 1:N: who is this face (signatures, index)
  group.py        kiosk group photo / session: check each face crop again on the server
"""
