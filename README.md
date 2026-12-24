# 🦎 Choremeleon — Chore Tracker & Rewards

*(formerly "Summer")*

A lightweight, self-hosted web app for tracking chores and rewarding
kids with points they can spend on a catalog of rewards. Mobile-friendly and
designed to be opened on a phone from anywhere on the home Wi-Fi.

## Features

### Chore & reward tracking
- **Configurable chore catalog** — name, description, points, category,
  active/inactive flag.
- **Configurable reward catalog** — name, description, cost, icon,
  active/inactive flag.
- **Categories CRUD** — group chores by room / area / type.
- **Point value locked at event time** — editing a chore or reward later
  doesn't rewrite history.
- **Per-completion points override** — the parent can award a different
  value at approval time without editing the chore.
- **Per-redemption cost override** — the parent can discount a reward at
  approval time.

### Must-do chores
- **Parent → Must-dos:** everyday chores per kid and weekday (no points).
  Kids tick them on their page; parents can tick or untick for them.
- **Week calendar** on the same page: Monday to Sunday, per kid, with what is done, missed, left today or
  coming up. Previous and Next show other weeks.
- **One-day changes:** in the calendar, tap a chore (today up to the end of next week) to skip or swap it for
  that day only, or use + Add. The weekly schedule stays the same, and Payday follows the changed list.
- Until all of today's must-dos are ticked, **chores a kid sends are saved** and
  **reading quiz points are held**. When the last one is ticked that day, the
  saved chores go to the parent for approval and the quiz points are paid.
  Saved chores are dropped at the end of the day, and the history says why. Days without must-dos have no gate; parent awards are
  never blocked. Home page cards show today's progress.

### Kid-driven flow (parent-approved)
- **Kid-initiated chore submissions** — kid picks a chore, adds an
  optional note, sends to the parent for approval.
- **Kid-initiated reward redemptions** — kid picks a reward from the
  catalog, adds an optional note, sends to the parent for approval.
- **Click-to-redeem on `/rewards`** — tapping a reward card takes the kid
  straight to a redemption form for that reward.
- **Parent approval queue** on `/parent` with inline Approve / Deny
  buttons for both chores and redemptions.
- **Deny with a reason** — the reason shows back to the kid on their
  timeline.
- **Insufficient-balance guard** — the parent can't accidentally
  over-spend a kid's balance when approving a redemption.

### Engagement
- **Leaderboard** with medals (gold / silver / bronze) on the home page.
- **41 badges**, each paying a small reward (harder = more): lifetime
  points, chores done, streaks, busy days and weeks, reading quizzes, finding a
  real mistake in a quiz (a flag that made a parent correct the question), first
  reward. **Champion of the Week** and **Reader of the Week** are earned again
  every week when it resets. Earned badges are stored (kid_badges); rewards
  are approved entries of the hidden "Badge reward" chore and never count
  toward any badge. Badges that take several steps show a progress bar. Only
  activity since the "badges_since" setting counts. Champion of the Week goes
  to whoever is first on the weekly leaderboard, so after deductions.
- **Bonus points** — anything above a chore's own value (a riddle's extra, a
  higher amount from a parent, badge rewards) can be spent but doesn't count
  toward badges, streaks, the leaderboard or weekly totals. "Count the extra
  too" makes a higher amount count. Points given with **Add points** on
  the parent page always count in full (but not as a chore done, so not for
  streaks or chore badges), and deductions always count against the kid.
  Points from before v0.22.0 all count. A kid can have a weekly limit on quiz
  points that count (Kids page); points over it are bonus.
- **Riddles** — pick a secret chore and a multiplier (up to ×10, decimals
  like ×1.5 or ×1.25 are fine, the total is rounded to whole points) with the home
  page note. The first kid approved for that chore gets the extra points
  ("Riddle bonus", counts for Champion of the Week) and the **Riddle Breaker**
  badge, and the note gets "Solved" at the end. Kids never see the chore or
  the multiplier before that; undoing the chore reopens the riddle.
- **Points on hold** — a kid who sends a chore or finishes a quiz before
  today's must-dos are done gets a popup listing what's left, which stays
  until they press OK.
- **Day streak** — consecutive days with at least one chore completed.

### E-reader
- **Reading → My books** — each kid signs in with their PIN and reads their
  own books in the app: tap, swipe or use the mouse wheel to turn pages, chapters, text size,
  light/sepia/night. Every kid's page is remembered on all devices.
- **Which books** — the library is a folder (`LIBRARY_DIR`, default
  `/app/data/library`) with `library.json` and one `<id>.epub` (or `<id>.pdf`) + `<id>.jpg`
  per book. A kid sees the books tagged with their name, or with another
  tag picked on **Parent → Kids** ("Same books as …"). The app never writes there.
- **Open-book quizzes** — a switch per kid on **Parent → Kids**. On: a "Look in
  the book" button on every question. Off: the book is locked until the quiz
  is finished.
- **Quiz clock** — runs on the question and in the open book, and pauses when
  the screen is off or another app is open. Parents see all three times.

`library.json`: `{"books": [{"id": 1, "title": "…", "authors": "…", "series": null,
"series_index": null, "ar_level": 3.2, "tags": ["Rose"], "format": "epub"}]}`
Add `"nonfiction": true` to nonfiction books (the rest count as fiction in the filters).
With `"format": "pdf"` the pages are shown exactly as printed (picture books, scans).

### Reading quizzes
- **Reading tab** — a cover grid of every book with a quiz: search, AR
  level chips (pick one or more), fiction/nonfiction and a "by series" view (series number order).
- Kids tap their avatar and enter **their PIN** (always required for
  quizzes), then answer one question per screen. **Previous question**
  goes back to change an answer until they tap **Finish**. Unfinished quizzes resume.
- Score, pass/fail and **time per quiz and per question** (measured on
  the server) are recorded; kids see their answers and the right answer
  for each one they missed; on **Parent → Reading** parents open any test and see
  every choice, the kid's pick and the right answer (or only the missed ones).
- **Points:** a quiz is worth the book's AR points × 10, halved for books at
  AR level 5 and up (at least 5). Each kid can have a "quiz points from AR
  level" (Parent → Kids): below it they can take quizzes but earn nothing.
- Per kid (Parent → Kids): a **points multiplier** (1 = full, 0.5 = half)
  and an optional **limit of N quizzes per day or per week**.
- Parents can put a **note on the home page** above the leaderboard
  (Parent → Home page note): a hot chore, a reminder or a quote.
  100% pays all of it, 80–99% pays 80%, 60–79% pays 60%, below 60% nothing
  (60% is the pass mark). Each book pays once per kid; a better retake pays
  the difference. Points land in the balance right away, as approved
  entries of a hidden system chore "Reading quiz".
- Kids can **flag a question** as wrong on the results screen. The parent
  gets a Pushover alert and can approve the question or fix it; a fix
  re-marks every attempt (by option position) and pays any extra points,
  never taking points back.
- Quizzes are imported from a folder of `<calibre_id>.json` + `<calibre_id>.jpg`
  (cover): `docker exec choremeleon python -m app import-quizzes /app/data/quiz-import`.
  Changed questions become a new quiz version; old attempts keep theirs.

### Admin / parent
- **Parent PIN** gates all admin pages.
- **Undo for chores and rewards** — works for both pending and approved
  rows. The row stays in history, marked "Undone by parent", and its
  points leave the balance.
- **Daily chores** — mark a chore Daily and each kid can log it once per
  day; the parent can still award it again with an explicit points
  override.
- **Chores with a minimum time** — set "Minimum minutes" on a chore and kids
  must enter when they started and stopped (today). Missing, impossible or
  too short times aren't sent; a popup says what to fix. The parent sees the
  times in approvals, history and alerts, with a flag when two chores of the
  same kid overlap. Parent awards don't need times.
- **Backup & export** — download a copy of the database (restorable as
  `choremeleon.db`, admin data stripped) or a ZIP of CSVs from `/parent`.
- **Kids, chores, rewards, categories CRUD** under the parent area.
- **Active / inactive flag** on chores and rewards — hide without
  deleting, so the kid's history stays intact.
- **Emoji / icon picker** for kid avatars, category icons, and reward
  icons.
- **Version chip** in the header so you can see what's deployed at a
  glance.

### Platform admin, email and alerts
- **Admin account** (email + password, separate from the parent PIN) at
  `/admin`: app-wide settings, test email, email log, other admins.
- **Outbound email via Gmail SMTP** (STARTTLS, app password), configured
  on the admin page or with `SMTP_*` env vars. Every send is logged.
- **Activity alerts** — a Pushover ping the moment a kid submits a chore or
  reward request, finishes a reading quiz or ticks must-dos, and/or a daily email digest of everything
  waiting. One master switch turns all alerts off.
- **Admin password reset** by email link (1 hour), plus a break-glass
  command: `docker exec -it choremeleon python -m app reset-admin-password`.

### Print & mobile
- **Per-page print button** on home, chores, and rewards pages.
- **Weekly summary** for the fridge (and a printable rewards page).
- **PWA** — "Add to Home Screen" on iOS feels like a native app.
- **Mobile-friendly responsive design** — works on a phone from the
  home Wi-Fi.
- **Dark mode** with a persisted toggle.

### Technical
- **Single SQLite file** — no external DB to run.
- **FastAPI + Jinja2**, server-rendered HTML, no JS framework.
- **Docker** deployment via `Dockerfile` + `docker-compose.yml`, with a
  prebuilt image on Docker Hub (`abateman121/choremeleon`). The container
  runs as uid 99 / gid 100, so the data folder must be writable by that
  user (`chown -R 99:100 data`).
- **Hashed secrets** — kid PINs and admin passwords are stored as salted
  PBKDF2 hashes; older plain-text kid PINs are converted on upgrade.
- **Idempotent schema migrations** — safe to roll forward through
  versions without losing data.

---

## Quick start (Docker)

```bash
# 1. Configure your PIN
cp .env.example .env
# edit .env: set PARENT_PIN and SESSION_SECRET

# 2. Let the container's user (uid 99) write the data folder, then start
mkdir -p data && sudo chown -R 99:100 data
docker compose up -d --build

# 3. Open the app
#    http://localhost:8000        (or http://<host-ip>:8000 from a phone)
```

The first start seeds the database with two example kids, six categories, a
dozen chores, and a handful of rewards, then asks you to create the admin
account (enter the parent PIN first; the default is `1234`). Edit the
example data from the Parent area.

**Upgrading from v0.2.x:** pull and restart as usual. Existing kid PINs
are hashed automatically, and `/parent` shows a banner linking to
`/setup-admin` until you create the admin account (or run
`docker exec -it choremeleon python -m app create-admin`). The image now runs
as uid 99, so `chown -R 99:100` the data folder first.

To stop: `docker compose down`. To wipe data: `docker compose down -v`.

### Use the prebuilt image (faster startup, no build step)

Publishing a GitHub release builds `abateman121/choremeleon:<tag>` and
`:latest` on Docker Hub. To skip the local build:

```bash
docker compose pull        # fetch abateman121/choremeleon:latest
docker compose up -d        # start (uses the pulled image)
```

`docker compose build` always builds locally for development.

---

## Run without Docker (for development)

```bash
python -m venv .venv && source .venv/bin/activate     # optional
pip install -r requirements.txt
cp .env.example .env                                  # then edit

uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

The SQLite database is created at `./data/choremeleon.db` by default. Override
with `DATABASE_URL=sqlite:///some/other/path.db`.

---

## Using it from an iPhone

1. Make sure your phone is on the same Wi-Fi as the host running Docker.
2. Find the host's LAN IP (e.g. `192.168.1.42`).
3. Open Safari and go to `http://192.168.1.42:8000`.
4. Tap the **Share** button → **Add to Home Screen**.
5. It'll now launch as a full-screen app with the ☀️ icon.

> Want to reach it when away from home? Put it behind a Cloudflare Tunnel,
> Tailscale, or a Wireguard VPN — the app has no built-in auth beyond the
> parent PIN, so don't expose it directly to the public internet.

---

## How it works

### Point value locking
The point value for a chore (or cost of a reward) is **denormalized** into
the completion / redemption record at the time of the event. If you change
"Tidy room" from 15 → 20 points next month, the kid's history still shows
the 15 they earned. This is the whole point of the "earn at completion"
behavior — see [app/models.py](app/models.py).

For kid-initiated requests the value is captured at **approval time**, not
request time, so an admin edit between request and approval doesn't shift
the value the kid sees.

### Streak
A kid's "day streak" is the length of the run of consecutive days with at
least one chore completed, ending today or yesterday. They have until end
of day to extend an active streak; missing a full day resets it to 0. See
[app/achievements.py](app/achievements.py).

### Achievements
Computed lazily from existing data — no scheduled job, no separate table.
Only approved chores that earned points count (and only approved reward
redemptions), and a badge stays earned once earned: Week Warrior looks
at the longest streak ever, not the current one. The "earned on" date
is the moment the badge was actually reached. See `compute_badges` in
[app/achievements.py](app/achievements.py).

### Kid-initiated requests
Kids can submit completed chores or redemption requests directly from
their profile (or by clicking a reward on `/rewards`). The request lands
in the parent's "Pending approvals" queue on `/parent` with `status =
'pending'` and the point value unset. The parent can then:

- **Approve** — captures the chore's points (or the reward's cost) into
  the row at approval time, so edits in between don't change the value
  the kid sees, and flips the status to `approved`.
- **Deny with a reason** — the row stays in the audit trail with
  `status = 'denied'`; the reason is shown back to the kid on their
  timeline.
- **Approve without enough points** — blocked; the parent sees a clear
  error so they can't accidentally over-spend a kid's balance.

Only `status = 'approved'` rows count toward balance, streak, badges,
and the weekly summary. Pending rows are not counted anywhere until a
parent decides their fate.

### Print view
`/print` is a stand-alone layout with no nav, no bottom bar, no buttons
other than Print. It uses `@media print` rules in
[app/static/print.css](app/static/print.css). Open it in any browser, hit
Print, check the preview, and send to your printer.

---

## Project layout

```
Choremeleon/
├── app/
│   ├── main.py            # FastAPI app + family/parent routes, exports
│   ├── admin.py           # platform admin routes (setup, login, settings)
│   ├── booksearch.py      # finds a quiz answer's sentence in the book
│   ├── ereader.py         # e-reader: book list, book files, saved places
│   ├── reading.py         # reading quizzes: bookshelf, quiz, parent report, import
│   ├── notify.py          # settings store, SMTP email, Pushover, digest
│   ├── web.py             # shared templates, render/redirect helpers
│   ├── database.py        # engine, session, init + light migrations
│   ├── models.py          # SQLAlchemy ORM
│   ├── auth.py            # PINs, password hashing, lockouts, API keys
│   ├── achievements.py    # streak, balance, badge math (pure functions)
│   ├── seed.py            # first-start example data
│   ├── __main__.py        # CLI: create-admin, reset-admin-password, import-quizzes
│   ├── static/            # CSS, JS, icons
│   └── templates/         # Jinja2 pages
├── tests/                 # pytest (run: pip install -r requirements-dev.txt && pytest)
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── requirements-dev.txt
├── .env.example
├── .gitignore
├── CLAUDE.md
└── README.md
```

---

## Configuration (env vars)

| Var | Default | Purpose |
|---|---|---|
| `PARENT_PIN` | `1234` | PIN required to access admin pages |
| `SESSION_SECRET` | dev-only string | Secret used to sign session cookies — **set this in production** |
| `TZ` | `UTC` | IANA timezone for streak/date math (e.g. `America/New_York`) |
| `DATABASE_URL` | `sqlite:///<project>/data/choremeleon.db` | Override SQLite location |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | Bind address for uvicorn |
| `KID_PIN_REQUIRED` | `false` | Kids must enter their own PIN to submit requests |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_FROM` / `SMTP_USE_TLS` | (unset) | Optional: pin the email settings; otherwise set them on `/admin` |

Everything else (Pushover keys, alert switches, digest time and
recipients, the public URL used in email links) lives on the admin page.

---

## API

Two kinds of API key:

| Key | Created by | Can do |
|---|---|---|
| **Read-only** | the parent, on **API keys** (`/parent/api-keys`), or the admin | the `GET /api/v1/...` endpoints below (dashboards such as Homepage) |
| **Full access** | the admin only, on `/admin` → API keys | everything the parent area can do, plus the read endpoints |

Keys are shown once at creation; only a SHA-256 hash is stored. Send the key
in a header (`X-API-Key: <key>` or `Authorization: Bearer <key>`); keys in
the URL are not accepted. The admin can revoke any key on `/admin`.

### Read endpoints (any key)

| Endpoint | Returns |
|---|---|
| `GET /api/v1/stats` | dashboard summary (below) |
| `GET /api/v1/whoami` | the key's name, prefix and scope |
| `GET /api/v1/kids` | kids with balance, this week's earned/spent/deducted, goal |
| `GET /api/v1/chores[?include_inactive=true]` | chores with points, category, daily, active |
| `GET /api/v1/rewards[?include_inactive=true]` | rewards with cost |
| `GET /api/v1/categories` | categories |
| `GET /api/v1/pending` | pending chore and reward requests (ids to approve/deny) |
| `GET /api/v1/history[?kid_id=&limit=50]` | newest completions, redemptions and deductions with ids |

### Parent actions (full-access key)

A full-access key is accepted by **every parent route**, exactly like the
parent PIN session, so anything the parent pages can do, the API can do,
including features added later. Call the same URL the parent form posts to,
with the same form fields (`application/x-www-form-urlencoded` or
multipart). Instead of redirecting, the route answers JSON:

```json
{"ok": true, "message": "🎉 Rose earned 10 points for 'Dishes'!", "error": null, "location": "/parent"}
```

Errors come back as HTTP 400 with `"ok": false` and the `error` text. A
read-only key gets 403 on these routes, a wrong key 401.

| Action | Route | Form fields |
|---|---|---|
| Award a chore | `POST /parent/complete-chore` | `kid_id`, `chore_id`, `note`?, `points_override`? |
| Approve / deny a chore request | `POST /parent/approve-completion/{id}` / `deny-completion/{id}` | `points_override`? / `reason`? |
| Redeem a reward | `POST /parent/redeem` | `kid_id`, `reward_id`, `note`?, `cost_override`? |
| Approve / deny a reward request | `POST /parent/approve-redemption/{id}` / `deny-redemption/{id}` | — / `reason`? |
| Add points | `POST /parent/points/add` | `kid_id`, `points`, `reason`? |
| Deduct points | `POST /parent/deductions/add` | `kid_id`, `points`, `category`?, `reason`? |
| Remove a deduction | `POST /parent/deductions/{id}/delete` | — |
| Undo / adjust a completion | `POST /parent/undo-completion/{id}` / `adjust-completion/{id}` | — / `new_points` |
| Undo a redemption | `POST /parent/undo-redemption/{id}` | — |
| Kids | `POST /parent/kids/add`, `/parent/kids/{id}/edit`, `/delete` | `name`, `color`, `avatar_emoji`, `pin`?, `clear_pin`? |
| Chores | `POST /parent/chores/add`, `/parent/chores/{id}/edit`, `/delete` | `name`, `points`, `description`, `category_id`, `is_active=on`?, `is_daily=on`? |
| Rewards | `POST /parent/rewards/add`, `/parent/rewards/{id}/edit`, `/delete` | `name`, `cost`, `description`, `emoji`, `is_active=on`? |
| Categories | `POST /parent/categories/add`, `/parent/categories/{id}/edit`, `/delete` | `name`, `emoji` |
| Exports | `GET /parent/export/db`, `GET /parent/export/csv` | (file download) |

Example:

```bash
curl -H "X-API-Key: cm_..." -d kid_id=2 -d chore_id=5 -d note="from Home Assistant" \
  http://choremeleon.local:8000/parent/complete-chore
```

Kid-facing routes (`/kid/{id}/...`) are for the kids' own devices and work
without a key. The admin area (`/admin`) is not reachable with API keys.

### `GET /api/v1/stats`

```json
{
  "kids": 2, "pending": 1, "pending_chores": 1, "pending_rewards": 0,
  "chores_today": 3, "points_today": 25, "points_week": 140, "total_balance": 310,
  "leaderboard": [
    {"id": 1, "name": "Ava", "avatar": "🦊", "color": "#3b82f6", "balance": 180,
     "rank": 1, "streak": 4, "points_today": 15, "points_week": 80,
     "deducted_week": -10, "score_week": 70}
  ],
  "version": "0.2.2"
}
```

"Today" and "week" (Monday to Sunday) use `TZ`. Only approved completions count.
`rank` follows the home page leaderboard: this week's score (`score_week` =
points earned this week + `deducted_week`, which is negative). It resets every
Monday, ties share a rank, and spending points never lowers it.

### Kid cards for a dashboard iframe

`/embed/kids` shows just the home page kid cards on a transparent background,
for an iframe in a dashboard. It needs no key (it is the same public data as the
home page). Options: `?theme=dark` and `?refresh=<seconds>` (default 60).
Homepage example:

```yaml
- Choremeleon:
    widget:
      type: iframe
      name: choremeleon-kids
      src: http://choremeleon.local:8000/embed/kids?theme=dark
      classes: h-48
```

Homepage `customapi` example:

```yaml
- Choremeleon:
    href: http://choremeleon.local:8000
    widgets:
      - type: customapi
        url: http://choremeleon:8000/api/v1/stats
        headers:
          X-API-Key: "{{HOMEPAGE_VAR_CHOREMELEON_KEY}}"
        mappings:
          - field: points_today
            label: Points today
          - field: chores_today
            label: Chores today
          - field: pending
            label: To approve
      - type: customapi
        url: http://choremeleon:8000/api/v1/stats
        headers:
          X-API-Key: "{{HOMEPAGE_VAR_CHOREMELEON_KEY}}"
        display: dynamic-list
        mappings:
          items: leaderboard
          name: name
          label: balance
```

---

## Future

The full design notes for these are in [CLAUDE.md](CLAUDE.md) under
"Deferred features" — what's below is the at-a-glance summary. Features
C, D and E are built (v0.3.0 and earlier); A and B are not yet.

- **Feature A — Multi-tenant family switching.** Let friends use the
  app for their own families, with strict data isolation per family,
  per-family parent PINs, and a parent-invite flow.
- **Feature B — OAuth with Authentik.** OIDC / OAuth login against a
  self-hosted Authentik instance (email or username). Composes with
  Feature A so each Authentik user maps to a family and a role.
- **Feature C — SMTP for Gmail (built in v0.3.0).** Transactional email for parent
  invites, basic-auth password resets, chore-completion alerts to
  parents, and an admin "test fire" button. Authentik users bypass
  the password-reset path — Authentik handles that itself.
- **Feature D — Negative points / point adjustments (built).** Adjust
  already-approved chore completions in place, plus a parent-driven
  deduction flow for negative behaviors (fighting, missed routines,
  etc.) with a "category" tag the parent fills out.
- **Feature E — Platform-level admin account (built in v0.3.0).** A new platform-level
  admin (above the family level) that can reset passwords for any
  user, fire test emails, see the recent email log, and manage
  global settings. Includes a `/setup-admin` first-run wizard for
  new installs and a defined upgrade path for existing installs.

---

## Development tips

- `uvicorn app.main:app --reload` gives you hot reload on Python file changes.
- Templates and static files reload automatically — no build step.
- The DB file lives at `data/choremeleon.db` by default. Delete it to start fresh.
- Tests: `pip install -r requirements-dev.txt && pytest` (unit tests for the
  badge/streak/balance math plus end-to-end tests on a throwaway database).
- To re-seed: `rm data/choremeleon.db && uvicorn app.main:app` (or just delete via
  the Parent UI).

---

## License

MIT — do whatever you want with it.
