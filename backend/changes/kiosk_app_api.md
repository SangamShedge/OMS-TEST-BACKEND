# My Office HRMS — Attendance kiosk app API integration

Updated 24 Dec 2026 (backend batch 61). A kiosk is a shared tablet at the office entrance. It signs in as a
**device** (device code + password), not as a person. Employees punch on it with their employee code (typed or from
a QR on their ID card), plus a selfie and the tablet's location when the company needs them.

## Basics

- Base URL: `https://myofficehrms.com/`.
- All calls are `POST`. Login takes JSON; a punch takes multipart (because of the selfie).
- Answer shape: `{ "status": true|false, "message": "...", "data": {...}, "errors": {...} }`. Show `message`; on
  `400` there may be `errors` per field.
- The kiosk uses **its own token**, never a user JWT. Header: `Authorization: Device <token>`.
- Kiosk calls keep working while a company's plan is expired or read-only, so attendance is never blocked by billing.
- There is no rate limit on punches. Login allows 30 attempts per minute, and 5 wrong passwords lock the device for
  15 minutes.

## Before the tablet: the admin creates the device (admin website)

Permission `attendance.device_manage`. The admin website already has these screens:

| Action | API | Body |
|---|---|---|
| Create | `attendance/device/create/` | `{name, branch_id?, device_code?, notes?}` |
| List | `attendance/device/list/` | `{search?, branch_id?, include_inactive?}` |
| Edit | `attendance/device/update/` | `{device_id, name?, branch_id?, notes?, device_code?, is_active?}` |
| New password | `attendance/device/reset-password/` | `{device_id}` |
| Deactivate | `attendance/device/deactivate/` | `{device_id}` |

- `device_code`: if left blank, a code like `KSK-7QX2LM` is made. Codes use letters, digits, `-` and `_`, are 3–50
  characters, and are stored in capitals.
- The password is always generated, for example `k8Rm-42Tx-9pQa`, and is shown in the admin device list.
- These log the tablet out: changing the code, resetting the password, deactivating.
- `branch_id` is only a label. The location check uses the **employee's** branch.

---

## 1. Device login — `attendance/kiosk/login/`

```json
{ "device_code": "KSK-7QX2LM", "password": "k8Rm-42Tx-9pQa" }
```

The code isn't case-sensitive.

`200`:

```json
{ "status": true, "message": "Device logged in.",
  "data": {
    "token": "dvc_....",
    "device": { "id": 1, "name": "Lobby tablet", "device_code": "KSK-7QX2LM",
                "branch": { "id": 3, "name": "Mumbai HQ" } },
    "organization": { "id": 5, "name": "Acme Pvt Ltd", "logo": "https://.../logo.png" }
  } }
```

| Code | Meaning | App does |
|---|---|---|
| `400` | "Invalid device code or password." | Show it; stay on login |
| `403` | "Device is inactive." | Show it; ask the admin to reactivate |
| `423` | "Too many attempts. Try again in N minutes." | Show it; disable the button |
| `429` | Too many login calls | Wait and try again |

- Keep the token in **secure storage**. It doesn't expire on a timer. It ends when the device logs in again,
  the password is reset, the code changes, or the device is deactivated.
- One session per device: logging in on a second tablet with the same code ends the first one.
- Show the organisation logo, organisation name and device name on the home screen.

## 2. Punch — `attendance/kiosk/punch/`

Header `Authorization: Device <token>`; body as **multipart/form-data**:

| Field | Required | Notes |
|---|---|---|
| `punch_type` | yes | `CHECK_IN` or `CHECK_OUT` (the button pressed) |
| `employee_code` | yes | Typed, or read from the employee's QR |
| `selfie` | when the company has *photo required* | JPEG/PNG from the front camera |
| `latitude`, `longitude` | when the company has *location required* | Decimal degrees |
| `gps_accuracy_meters` | no | From the tablet's GPS |

**Simplest approach: always send the selfie and the location.** The tablet can't read the company's settings. When
a setting is off, the backend just keeps the photo or distance for the record and doesn't check it, so sending them
never causes an error. Leaving them out fails when the company needs them.

`201`:

```json
{ "status": true, "message": "Check-in recorded successfully.",
  "data": {
    "employee": { "id": 25, "employee_code": "EMP-025", "name": "Ravi Kumar", "photo": "https://..." },
    "punch": { "id": 9001, "punch_type": "CHECK_IN", "punched_at": "2026-12-24T09:05:12+05:30", "...": "..." },
    "attendance": { "id": 777, "work_date": "2026-12-24", "status": "PRESENT", "late_minutes": 0, "...": "..." }
  } }
```

`punch` and `attendance` hold the same fields as the mobile app's punch answer.

| Code | Message (examples) | App does |
|---|---|---|
| `400` | "No open check-in to check out from. Check in first." / "Already checked in. Use check-out." | Show it; back to home |
| `400` | Selfie required, face does not match, outside the allowed location, location required | Show it; offer "Try again" |
| `400` | "Punching is switched off for your company. Your attendance is marked by HR." | Show it (the company uses manual attendance) |
| `400` | `errors.location` / `errors.latitude` etc. | Location missing or wrong; check GPS |
| `401` | "Device not logged in." / "Device session ended. Log in again." / "Device is inactive." | Delete the token; go to the login screen |
| `404` | "Employee not found." | Wrong code, or not an active employee of this company |
| `500` | "Unable to process attendance punch. Please try again." | Show it; allow a retry |

The same rules apply as on the mobile app: face match (when photo is required), the branch location fence or
remote-work exemption, shift, late, half day and night shifts. The punch is saved with source `KIOSK` and the
device's id, name and code, and the employee sees it in their own attendance like any other punch.

## 3. Logout

There's no API. Ask for confirmation, then delete the token from storage and go back to the login screen. To end a
lost tablet's session, the admin resets the device password or deactivates the device.

---

## Screens (suggested)

1. **Login:** device code + password, then `kiosk/login/`.
2. **Home:** organisation logo and name, device name, clock, two big buttons **Check in** / **Check out**, and a
   small logout icon.
3. **Who:** scan the employee QR (it holds the `employee_code`) or type the code.
4. **Capture:** front-camera selfie, plus the tablet's GPS. Ask for location permission once; a fixed tablet can
   reuse its last good position.
5. **Result:** for 3 seconds, the employee's photo and name with "Checked in 09:05", then back to Home. On an error,
   show the message with "Try again".
6. On any `401`, go to Login.

**Employee QR:** a QR code that holds only the `employee_code`. Print it on ID cards or show it in the employee app.
No API is needed to make it.

## Tips

- Keep the screen awake and lock the tablet to the app (Android "screen pinning" / iPad "Guided Access").
- Use HTTPS only. Don't log the token or selfies on the device.
- If the network drops, show "No internet, try again". Punches aren't queued offline, because the time must come
  from the server.
- Device time doesn't matter: the server records the punch time (Asia/Kolkata).

## Checklist

- [ ] The admin created the device and noted its code + password.
- [ ] Token kept in secure storage; `401` sends the app to Login.
- [ ] Every punch sends the selfie + location.
- [ ] Both buttons map to `punch_type`; QR scan and typed code both work.
- [ ] Error messages from the server are shown as they come.

## App version check (batch 62)

Send on every request:

```
X-App-Platform: KIOSK_ANDROID      (or KIOSK_IOS)
X-App-Version: 1.4.2
```

On start, call `POST accounts/app-version/check/` `{platform, version}` (no sign-in). `update` is `NONE`, `OPTIONAL` (show "Update available") or `REQUIRED` (block with the message and an Update button to `store_url`). Any API answering **426** means the same as `REQUIRED`.

## Face-only kiosk (batch 63)

When the company switches on face-only punching, the person just looks at the kiosk; typing the employee code becomes optional.

### Config

`POST attendance/kiosk/config/` (Device token) — also returned as `data.config` by `kiosk/login/`.

```json
{
  "punch_allowed": true,
  "photo_required": false,
  "location_required": false,
  "face_identify": {
    "enabled": true,
    "employee_code_fallback": true,
    "match_scope": "BRANCH",
    "liveness_required": true,
    "undo_seconds": 30,
    "index_ready": true,
    "ready": 182,
    "missing": 3
  },
  "punch_types": ["AUTO", "CHECK_IN", "CHECK_OUT"],
  "selfie": {"max_bytes": 8388608, "max_dimension": 1280, "one_face": true},
  "server_time": "2026-12-26T09:00:00+05:30",
  "config_version": "a1b2c3d4e5f6",
  "app_update": null
}
```

Every punch answer carries `config_version`. When it changes, call `kiosk/config/` again.

### Punch with the face only

`POST attendance/kiosk/punch/` multipart:

| field | value |
|---|---|
| `punch_type` | `AUTO` (server decides in / out) or `CHECK_IN` / `CHECK_OUT` |
| `selfie` | the camera photo (one face) |
| `liveness_passed` | `true` after the app's own blink / head-turn check (required when `liveness_required`) |
| `employee_code` | leave empty for face-only; send it for the code fallback |

Success (201) adds `identified` `{by: "FACE", score, second_score}`, `undo_token`, `undo_seconds`.
Show the person's name and photo with a big **"Not you?"** button for `undo_seconds`.

Not recognised → **422** with `errors.reason`:
- `NO_FACE`: no clear face in the photo
- `NO_MATCH`: nobody matches
- `AMBIGUOUS`: too close to two people
- `INDEX_EMPTY`: HR has not built the face index yet

`data.code_fallback` true → show the keypad for the employee code. 400 `LIVENESS_REQUIRED` → ask to blink / turn the head again. 400 `CODE_NOT_ALLOWED` → codes are switched off; use the camera.

### Not you?

`POST attendance/kiosk/undo/` `{undo_token}` within `undo_seconds` → the punch is taken back (200). 410 = too late or already undone; 409 = a later punch exists.

### Liveness

The server trusts the app's liveness result, so the check must run on the device (for example ML Kit face detection: ask for a blink or a head turn, take the photo right after). Never send a photo picked from the gallery.
