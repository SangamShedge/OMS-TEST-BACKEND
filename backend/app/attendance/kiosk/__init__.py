"""
Batch 68: kiosk logic (views stay in views.py).
  config.py   company + device + phone settings -> what the kiosk does; device PIN; health; versions
  roster.py   staff list for on-device matching (changes only)
  sync.py     offline punches: duplicate check, clock check, face check again, then merge
  merge.py    one check-in / one check-out per day: earliest in, latest out; review rules
"""
