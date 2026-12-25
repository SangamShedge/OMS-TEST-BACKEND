# My Office HRMS — Marketing website API integration

Updated 24 Dec 2026 (backend batch 61). Every endpoint here is public: no sign-in, no token.

## Basics

- Base URL: `https://myofficehrms.com/` (the paths below go after it).
- Every call is `POST` with a JSON body (`Content-Type: application/json`). Send `{}` when there is nothing to send.
- Every answer has the same shape:

```json
{ "status": true, "message": "Text you can show", "data": { }, "errors": { "field": ["Problem"] } }
```

  `errors` comes only with `400` and holds one list of messages per field. Show `message` as the main text and
  `errors` under each field.
- The website's domain must be in `CORS_ALLOWED_ORIGINS` in the backend settings, or the browser blocks the calls.
- Rate limits: sign-up and demo requests allow 30 requests per hour per IP. Over that, the answer is `429`.
- Mobile numbers: 10 digits. `+91`, spaces and dashes are removed.

## Which buttons to show

Call `subscriptions/public/plans/` once when the page loads, then:

| `data` value | Show |
|---|---|
| `signup_open` true | "Start free trial" (sign-up form, section 3) |
| `google_signup_open` true | "Sign up with Google" (section 4) |
| `request_open` true | "Request a demo" (demo form, section 5) |
| all false | No sign-up; show "Contact us" with your email or phone only |

`signup_mode` holds the super admin's setting: `OPEN`, `REQUEST` or `CLOSED`. Only one of `signup_open` /
`request_open` is true at a time.

---

## 1. Pricing page — `subscriptions/public/plans/`

Request: `{}`

`data`:

```json
{
  "signup_open": true, "signup_mode": "OPEN", "google_signup_open": true, "request_open": false,
  "trial_days": 14, "trial_plan": "Standard",
  "core": "Company, branches, departments, ... help & support",
  "modules": [ { "code": "attendance", "label": "Attendance" } ],
  "plans": [
    {
      "id": 2, "code": "STANDARD", "name": "Standard", "description": "...",
      "modules": [ { "code": "attendance", "label": "Attendance" } ],
      "module_codes": ["attendance", "leave", "payroll"],
      "employee_limit": 100, "storage_quota_mb": 5120,
      "base_price": "999.00", "price_per_employee": "49.00", "billing_cycle": "MONTHLY",
      "is_public": true, "is_active": true, "sort_order": 2
    }
  ]
}
```

- Price shown to buyers: `base_price` + `price_per_employee` × number of employees, per `billing_cycle`. Amounts are
  strings. GST is added on the invoice.
- `core` is the always-included part, so show it as "Included in every plan".
- Build the comparison table from `modules` (all features) and each plan's `module_codes`.
- `trial_days` 0 means no free trial; say "Start" instead of "Start free trial".

## 2. Terms and Privacy — `subscriptions/public/legal/`

Request: `{}` for both documents, or `{"kind": "TERMS"}` / `{"kind": "PRIVACY"}`.

`data` is a list:

```json
[ { "id": 3, "kind": "TERMS", "kind_label": "Terms of Service", "version": "2.0", "title": "Terms of Service",
    "url": null, "published_at": "2026-12-01T10:00:00Z", "is_current": true, "content": "Full text..." } ]
```

Use it for the footer pages (`/terms`, `/privacy`) and link both next to the sign-up checkbox. If `url` is set, you
may link to it instead of showing `content`.

---

## 3. Sign-up with email code (when `signup_open`)

### 3a. `subscriptions/signup/start/`

```json
{ "organization_name": "Acme Pvt Ltd", "first_name": "Meera", "last_name": "Shah",
  "email": "meera@acme.com", "mobile": "9876543210", "password": "Strong#Pass2026", "accept_terms": true }
```

- `last_name` is optional.
- `accept_terms` must be `true`. The checkbox text links the Terms and Privacy pages.
- `200` → `data.signup_token`, and a 6-digit code is emailed. The code lasts 10 minutes.
- `400` errors per field:
  - `organization_name`: 2–200 characters, or a company with that name already exists.
  - `first_name`: missing.
  - `email`: not valid, or "An account with this email already exists. Sign in instead."
  - `mobile`: not 10 digits, or already used.
  - `password`: the password rules (minimum length set by the super admin, default 8).
  - `accept_terms`: not ticked.
- `403`: sign-up is closed (hide the form). `503`: sign-up isn't ready on the platform yet (no default plan).

### 3b. `subscriptions/signup/verify/`

```json
{ "signup_token": "...", "code": "123456" }
```

- `201` → the company is ready:

```json
{ "access": "...", "refresh": "...", "user": { }, "organization": { "id": 51, "name": "Acme Pvt Ltd", "code": "..." },
  "plan": { } }
```

- `400`: wrong code ("Wrong code. N tries left.") or the code expired ("Ask for a new code").
- `429`: 5 wrong codes. Offer "Send a new code" (3c).
- `410`: this sign-up expired or was already used. Start again from 3a.

### 3c. `subscriptions/signup/resend/`

```json
{ "signup_token": "..." }
```

Sends a new code: at most 5 times, at least 1 minute apart (`429` otherwise).

**After sign-up:** send the person to the admin panel login page, with a message like "Your company is ready. Sign
in with your email and password." Don't pass the tokens in a URL. The tokens returned here are for when the website
itself is the app, so the marketing site can ignore them.

---

## 4. Sign-up with Google (when `google_signup_open`)

Setup (once):

- Website env: `VITE_GOOGLE_CLIENT_ID=216154206099-63eocv3uv5q1av0268e40ajf0fumrf02.apps.googleusercontent.com`
  (the **web** client ID).
- Package `@react-oauth/google`, or Google's script `https://accounts.google.com/gsi/client`.
- Google Cloud Console → web client → Authorized JavaScript origins: add the site's URL (and the local dev URL, e.g.
  `http://localhost:5173`).
- Never put the client secret from the downloaded JSON in the website; it isn't needed.

Flow:

1. The person clicks the Google button and Google returns a `credential`: that is the `id_token`.
2. Ask for company name, mobile and the terms tick (first and last name come from Google, and can be changed).
3. Call `subscriptions/signup/google/`:

```json
{ "id_token": "eyJ...", "organization_name": "Acme Pvt Ltd", "mobile": "9876543210",
  "first_name": "Meera", "last_name": "Shah", "accept_terms": true }
```

- `201` → same as 3b, plus `"has_password": false`. There is no email code: Google already confirmed the email.
- `409`: this email already has an account. Show "Sign in with Google" and link to the admin panel login.
- `400` errors per field (`organization_name`, `mobile`, `accept_terms`).
- `401`: the Google token was refused (expired, or for another app). Ask them to click the Google button again.
- `403`: sign-up, or Google sign-up, is switched off.
- `503`: Google isn't set up on the server.

The owner can sign in with Google straight away. To also use a password later, they use "Forgot password" on the
login page once. One email is always one account, whichever way it was made.

---

## 5. Request a demo / contact form (when `request_open`)

### 5a. `subscriptions/lead/submit/`

```json
{ "company_name": "Acme Pvt Ltd", "contact_name": "Meera Shah", "email": "meera@acme.com", "mobile": "9876543210",
  "employee_count": "50-100", "city": "Pune", "preferred_time": "Weekdays after 3 pm",
  "message": "We need payroll and attendance", "source": "website-pricing" }
```

- Required: `company_name` (at least 2 characters), `contact_name`, `email`, `mobile`.
- Optional: `employee_count`, `city`, `preferred_time`, `message` (up to 2000 characters), `source`.
- Use `source` to tag where the form was filled: `website-home`, `website-pricing`, `website-contact`, and so on.
- `200` → `data.request_token`, and a 6-digit code is emailed.
- `400` errors per field, or "We already have your request" when the same person sent one recently.
- `403`: demo requests are closed.

### 5b. `subscriptions/lead/verify/`

```json
{ "request_token": "...", "code": "123456" }
```

The request reaches the team **only after this step**. Show "Thank you, we will contact you soon."
Errors are the same as 3b: `400` wrong or expired code, `429` too many tries, `410` the request expired.

### 5c. `subscriptions/lead/resend/`

```json
{ "request_token": "..." }
```

Sends a new code: at most 5 times, at least 1 minute apart.

---

## 6. "Login" on the website

Make it a link to the admin panel's login page. That page already handles password, Google, 2-step codes and forgot
password. Only build login inside the website if the website is itself the app; it would then use
`accounts/login/`, `accounts/login/google/`, `accounts/login/verify-2fa/`, `accounts/login/resend-2fa/` and
`accounts/forgot-password/` (see the employee / admin API docs).

## Not for the website

- `subscriptions/billing/webhook/`: Razorpay only.
- `health/`: uptime monitor only.
- `recruitment/careers/...`, `recruitment/jobs/...`, `recruitment/public/...`: each client company's own careers
  pages.
- `recruitment/offer/<token>/`, `recruitment/preboarding/<token>/`, `set-password/<token>/`: links sent in emails.
- `attendance/kiosk/...`: the attendance tablet (see `kiosk_app_api.md`).

## Quick checklist

- [ ] Website domain added to `CORS_ALLOWED_ORIGINS` (backend).
- [ ] Website URL added to the web client's Authorized JavaScript origins (Google Console).
- [ ] `VITE_GOOGLE_CLIENT_ID` set in the website env (web client ID only).
- [ ] Buttons follow `signup_open` / `google_signup_open` / `request_open`.
- [ ] Terms and Privacy pages read from `public/legal/`.
- [ ] After sign-up, the person is sent to the admin panel login.
