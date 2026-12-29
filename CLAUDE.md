# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This App Is

**AnalyticsK12** is a K-12 school district analytics platform. It manages student demographics, attendance (absences), discipline (incidents), grades/graduation progress, English Learner status, MTSS interventions, staffing (teachers, courses), and family contacts (parents) across multiple school sites. It includes role-based access control, bulk CSV import, encrypted credentials, and session-based global filters (school year, site, snap date, student status).

---

## Running the App

Everything runs in Docker Compose: `web`, `db` (Postgres 18) and `redis`.

```bash
python3 installation/create_env.py     # writes .env (keys, DB password, ports, TZ); refuses if .env exists
docker compose up -d --build    # http://localhost:<WEB_PORT>, default 8000
docker compose logs -f web
```

`compose.yaml` is the production stack (gunicorn, `create_app('production')`). `compose.dev.yaml` adds the Flask debug server and mounts the working copy at `/app`; `COMPOSE_FILE` in `.env` selects which files apply. Don't name it `compose.override.yaml`: Compose loads that automatically, and `copy2production.py` would carry debug mode into production.

- **Dev must use `create_app('development')`.** Without the argument the app uses `ProductionConfig`, whose `Secure` session cookie can be dropped over plain HTTP, so session filters and login appear broken.
- **One gunicorn worker only.** APScheduler runs inside the app process, so more workers would run every scheduled job more than once. Scale with threads.
- `TZ` in the container matters: "today", the `localtime` filter and cron jobs all use server local time.

Dependencies are managed with `uv` (`uv add <package>`, then rebuild the image). The venv is at `/opt/venv` in the image so the bind mount doesn't hide it.

---

## Database

PostgreSQL via psycopg2. `compose.yaml` sets the container's `DATABASE_URL`; the one in `.env` is for commands run on the host.

The container entrypoint applies migrations on every start. After changing a model:

```bash
docker compose exec web flask --app main db migrate -m "description"
docker compose exec web flask --app main db upgrade
```

Migrations live in `migrations/versions_pg/` (set by `version_locations` in `migrations/alembic.ini`), starting from a single baseline. `migrations/versions/` is the retired MySQL history: it never ran on Postgres, never created the `user`/`site`/`role`/`organization` tables, and isn't read. Don't add files there.

Postgres rules for queries (it is stricter than the MySQL this app started on):
- `=` is case-sensitive. Compare names people type with `_ci_equals(column, value)`.
- Comparing an integer column to a non-numeric string is an error, not "no match". Pass ids from the URL through `_id_param()` or `_clamp_site_filter()`.
- `ORDER BY x DESC` puts NULLs first. Add `.nullslast()` on nullable columns.
- Rows that tie in `ORDER BY` can change order between queries, so paginated lists must end with a unique column (`Model.id`).
- Inserting an explicit `id` doesn't advance the sequence. Call `utils.reset_id_sequences()` afterward, as `seed_data.py` does.

---

## Seeding Data

```bash
docker compose exec web python installation/seed_data.py           # roles, default site, admin user, default graduation requirements (interactive)
docker compose exec web python installation/seed_academic_data.py  # demo data
```

`installation/mysql_to_postgres.py` is the one-time import from a MySQL install (see README). Add any new table to its `POSTGRES_ONLY_TABLES`, or the import fails because MySQL never had it.

---

## Architecture

### App Factory

`main.py` contains `create_app(config_name)`. It initializes Flask extensions (SQLAlchemy, Flask-Login, CSRF, Flask-Mail, Flask-Limiter, APScheduler), registers the single blueprint, applies security headers, and wires database-stored SMTP config from the `Organization` model.

Security-relevant config keys (all in `config.py`, read from the environment):
- `SECRET_KEY`: signs sessions and CSRF tokens, and keys the session password fingerprint (rotating it logs everyone out).
- `DATA_ENCRYPTION_KEY`: Fernet key for PII and credentials at rest.
- `BLIND_INDEX_KEY`: keys the `email_hash`/`ssid_hash` lookup indexes. It defaults to `SECRET_KEY` for backward compatibility; pin it to the old value before rotating `SECRET_KEY`.
- `TRUSTED_PROXY_COUNT`: how many reverse proxies' `X-Forwarded-*` headers `ProxyFix` trusts. Default `1`; set `0` when gunicorn is exposed directly, or the login rate limit can be bypassed.
- `FTP_CA_BUNDLE`: optional CA file for an FTPS server signed by a private CA.

### Single Blueprint

All routes live in `application/routes.py` under one blueprint (`routes_blueprint`). The file is large (~8000 lines) and organized into labeled sections:

- **Auth** — login, logout, set-password, account lockout (`unlock_user()` lets an Admin clear `failed_login_attempts`/`locked_until` for another user — `/unlock_user/<id>`, gated by `is_admin()`)
- **Users / Roles / Sites / Notifications / Organization** — admin management, incl. dashboard **Card Visibility** (`card_visibility()` — toggles `Organization.show_*` flags off a `cards` list, no per-card branching needed; `show_registration` is left over from a page that was never built and controls nothing). Roles: `Admin`, `District Administrator`, `School Administrator`, `Teacher`, `Staff` (seeded in `installation/seed_data.py` — see Role-Based Site Access below for what each can see). `/edit_user` is viewable by Admin and `is_tech_role` users, but only an Admin can save changes to it; a District Administrator may change only a user's additional schools (`sites`). `delete_site()`/`delete_role()` refuse while anything still references the site/role (see Key Conventions)
- **Global session filters** — `/set_school_year`, `/set_site_filter`, `/set_snap_date`, `/set_status_filter` (store to session, redirect back)
- **Context processor** — injects `active_schoolyr`, `active_site_filter`, `active_snap_date`, `active_status_filter`, `global_sites`, `global_school_years` into every template
- **Students** — list (paginated, multi-filter), detail (`student_details.html` — tabbed: Courses, Absences, Incidents, Interventions, Grades, Assessments, Risk trend, Graduation, Parents, Other information; `#pane-<id>` in the URL opens a tab), export CSV (`/students/export/csv`)
- **Demographics dashboard** — `/demographics` (charts + tables)
- **SWD dashboard** — `/swd`
- **English Learner Progress dashboard** — `/el-progress` — language status (EL/RFEP/IFEP/EO/TBD) counts, reclassification rate, EL-narrowed chronic-absence/F-grade signals, by-site breakdown
- **Absences** — `/absenteeism` (dashboard), `/attendance-rates` (dashboard), `/absences` (list)
- **Discipline dashboard** — `/discipline`
- **Incidents** — `/incidents` (list)
- **Interventions (MTSS/RTI)** — `/interventions` (list, filterable by tier/category/status), `/interventions/add/<student_id>`, `/interventions/edit/<id>`, `/interventions/delete/<id>` — always created in the context of a specific student (no bare "add" page; student_id comes from the URL, not a form field). Add/edit/delete call `require_site_access()` on the student's site; the list and its active count follow the session site filter
- **Early Warning System** — `/early-warning` — composite 0–100 risk score (see below), not just a flag count. Scoring lives in `_compute_ews_rows()`; `POST /early-warning/snapshot` (all-site users only) and the Monday 05:00 `weekly_risk_snapshot` job (`scheduled_jobs.run_weekly_risk_snapshot`, registered in `main.py`) save `RiskSnapshot` rows via `_take_risk_snapshot()`, which drive the Trend column, the Rising Risk filter (+10 points vs. ~7 days back) and the student Risk Trend tab
- **Assessments dashboard** — `/assessments` (`?test=`, `?window=`) — CAASPP/CAST/ELPAC/local results from `assessments.csv`: % at level 3+, average DFS, level distribution, by grade, by student group (`_report_groups()`, suppressed under `_MIN_GROUP_N` = 11), ELPAC progress (`_elpac_progress()`, a simplified 4-level approximation of the state ELPI)
- **LCAP Metrics dashboard** — `/lcap`, `/lcap/export/csv` — per-group metrics from `_lcap_rows()`; chronic/suspension flags come from `_student_indicator_flags()`, the same helper `_equity_gap_rows()` uses, and "seniors on track" from `_grad_status_by_student()` (same classification as Graduation Status). The CSV is group aggregates only, never student rows
- **Attendance Letters** — `/attendance-letters` (list; `?view=due|sent|unverified|all`), `/attendance-letters/print` (GET, repeated `student_id`, `lang=en|es`; renders only, records nothing), `/attendance-letters/record` (POST; creates `AttendanceLetter` + an Attendance `Intervention` at the same tier, skips a tier already recorded that year), `/attendance-letters/settings` (Admin: thresholds + wording). Not available to Teachers (`_require_not_teacher()`); each selected student goes through `require_site_access()`. Days counted by `_attendance_day_counts()`: distinct dates with `absence_type` U/T; NULL = "unverified", never counts. Default wording is in `application/letter_defaults.py`; a saved `LetterTemplate` row overrides it, filled with `str.format_map(_SafeDict(...))`
- **Printable student profile** — `/student/<id>/profile` — standalone print page (doesn't extend `base.html`), writes an `AuditLog` `student_profile_view` row on every view. Shares `_student_for_active_year()` (year-following PK lookup) and `_student_record_context()` (all tab data) with `student_details()` — add new per-student data to the context helper so both pages get it
- **Graduation Status dashboard** — `/graduation-status` — HS (grades 9–12) credit-completion vs. requirement, reads from the `StudentSubjectCredits` cache table (see Models). Status (Graduated/On Track/Behind/Credit Deficient) is driven by whichever subject area is furthest behind its own grade-paced target, not a blanket total-credits check — see `_grad_classify()`/`_grad_expected_fraction()` in Key Conventions.
- **Graduation Settings** — `/graduation-settings` (+ add/edit/delete) — admin CRUD for `GraduationRequirement` subject-area rows
- **Equity Gaps dashboard** — `/equity-gaps` — chronic-absenteeism and suspension rate gaps for key student subgroups (SWD, EL, FRM, foster, homeless) against the district baseline, computed by `_equity_gap_rows()`
- **Student Grades list** — `/student-grades` — flat filterable grade-record listing
- **Teachers / Courses / Parents** — list + detail. The `edit_teacher`/`edit_course`/`edit_parent` routes still exist but render deleted templates (`add_teacher.html` etc.), so opening one fails; nothing links to them
- **CALPADS Compliance** — `/calpads` (10 data quality checks in 3 groups)
- **Enrollment sub-pages** — `/enrollment`, `/enrollment-k6`, `/enrollment-ms`, `/enrollment-hs` — the K-6/MS/HS pages list active course sections per site, narrowed by the session site filter. `Course` has no school-year column (current sections are `status='Active'`), so the School Year filter doesn't apply to them
- **Bulk Upload** — `/bulk-data-upload` (manual CSV + FTP scheduled import)

### Models (`application/models.py`)

Key models and their notable fields:

| Model | Notes |
|---|---|
| `Student` | `status` is a computed `@property` from `enter_date`/`exit_date` — there is no `status` column in DB. Unique constraint is on `(student_id, schoolyr)`, **not** `student_id` alone — the same student can have one record per school year. `english_status` codes (`EO`/`IFEP`/`EL`/`RFEP`/`TBD`) are defined once in `forms.py` `_ENGLISH_STATUS_CHOICES` — no time-of-reclassification field exists. `email` and `ssid` are encrypted at rest (`email_enc`/`ssid_enc`, `cryptography.fernet`) behind Python properties of the same name — reading/writing `student.email`/`student.ssid` works exactly like a normal column everywhere except inside a SQLAlchemy query, where the property isn't queryable; use `Student.ssid_hash` (a deterministic HMAC blind index — see `utils.hash_ssid`) for any `.filter()`/`.join()`/`.group_by()`/`.in_()` that used to reference `Student.ssid`. `demographics.csv`'s district-local `student_id` (the `(student_id, schoolyr)` unique key) is **not** encrypted — only the CALPADS statewide `ssid` is. |
| `User` | Email stored encrypted (`cryptography.fernet`); password hashed with scrypt. `site_id` is the required "primary" site; `sites` is a `user_site` many-to-many for *extra* site assignments (e.g. a School Administrator covering several campuses) — see Role-Based Site Access below. `is_admin`/`is_district_admin`/`is_school_admin`/`is_tech_role`/`has_all_site_access` are all computed from `role.role_name` (never `role_id`, and never hardcode a role's numeric id — see Key Conventions). `is_locked` reflects `locked_until`/`failed_login_attempts` (set by the login-lockout logic; cleared by `unlock_user()`). |
| `AuditLog` | Records who exported/accessed student PII (currently: `/students/export/csv` and the printable `/student/<id>/profile`) — `user_id`, `action`, `detail` (filters used), `record_count`, `ip_address`, `created_at`. Exists for FERPA accountability (who accessed/disclosed a student's education record), not general app logging — don't repurpose it for unrelated events. |
| `Organization` | Stores SMTP, FTP config (encrypted), academic calendar (`current_school_year`, `first_school_day`, `last_school_day`), `show_*` dashboard-card-visibility booleans (config overrides `app.config` at startup), and `grad_auto_calculate_credits` (when `True`, the Graduation Status total-credits-required figure is summed live from `GraduationRequirement` rows instead of the fixed `grad_credits_required` fallback) |
| `Absence` | Linked to student via `ssid` string (not FK), site via `site_id` FK. No `abs_abbr` column. `ssid` is encrypted at rest exactly like `Student.ssid` (`ssid_enc` + `ssid_hash` blind index, same property pattern) — since there's no FK, every Student↔Absence cross-reference in `routes.py` (dozens of dashboards) joins/groups on `Absence.ssid_hash == Student.ssid_hash`, never on decrypted values. Indexed on `ssid_hash`, `(school_yr, site_id)`, and `(school_yr, ssid_hash)` — the table is 270K+ rows district-wide and every dashboard query filters by `school_yr` then groups by `ssid_hash` or `site_id`, so these were a real perf fix, not routine. |
| `Incident` | Linked to student via `sisid` string (not FK); `site` is stored as the site acronym string. **`sisid` is intentionally left unencrypted** (unlike `Student.ssid`/`Absence.ssid`) — it's just a denormalized copy of the SSID used solely as this join key, not a system of record for it. Cross-referencing it against an encrypted `Student.ssid` means hashing the plaintext `sisid` with `utils.hash_ssid()` and comparing to `Student.ssid_hash`, not decrypting the Student side — see `discipline()`/`incidents()`/`_suspension_rate()` in `routes.py` for the pattern (bounded to the students who actually have incidents, not a district-wide decrypt). |
| `Grade` | One row per student/course/term grade record (from `grades.csv`). `grades_stuid` matches `Student.student_id` (string, not FK) — the same student can have many rows across years. |
| `GraduationRequirement` | Admin-configured subject-area credit requirements (e.g. "English" needs 40 credits). `department_list`/`keyword_list`/`exclude_keyword_list` are `@cached_property` (not `@property`) — they're read in a hot loop matching courses to subjects, so re-parsing the comma string on every access was a measured perf issue. `start_grade`/`end_grade` (e.g. Algebra I is `'9'`–`'9'`, Social Science is `'10'`–`'12'`) control how much of `credits_required` is "expected by now" per grade level — a freshman isn't dinged for not yet touching a 12th-grade-only subject. Exactly one row should have `is_catch_all=True`; rows are matched in `sort_order` order, so a specific row (e.g. Algebra I) must sort before the broader row it's carved out of (e.g. Mathematics). **No rows exist until seeded** — a bare migration alone creates none; both `installation/seed_data.py` and `installation/seed_academic_data.py` seed the same standard 8-row/220-credit default set (`GRADUATION_REQUIREMENTS`, idempotent on `subject_name` so running both in the documented order is safe), and a DB that skipped both will show every student at a flat `0 / 220` on the Graduation Status dashboard until rows are added (via either seeder or `/graduation-settings`). |
| `StudentSubjectCredits` | **Cache table**, not source of truth — pre-summed completed credits per `(student_id, subject_name, schoolyr)` (`schoolyr` from `Grade.grades_courseyr`, `''` if unknown); readers go through `_grad_completed_by_student(ids, schoolyr)`, which counts only credits through that year and rebuilds an empty cache via `_ensure_grad_subject_credits()`. Exists because re-summing the raw `Grade` table (hundreds of thousands of rows district-wide) on every Graduation Status page view took 13+ seconds. Rebuilt by `_recompute_grad_subject_credits()` in `routes.py` — call it after any `grades.csv`/`courses.csv`/`master_schedule.csv` upload or `GraduationRequirement` CRUD, since course department/name changes affect subject classification too. Uses sentinel `'Unclassified'` instead of `NULL` for unmatched courses (`NULL != NULL` under a unique constraint). |
| `Assessment` | One test result per `(student_id, schoolyr, test_name, subject, test_window)` from `assessments.csv`; `student_id` is the business ID string (no FK, like `Grade`). `test_window` is `''` (not NULL) for annual tests so the unique key works. `test_name`/`subject` are normalized on import (`_normalize_test_name()`/`_normalize_subject()`: SBAC→CAASPP, English→ELA). `dfs` is computed from `_CAASPP_LEVEL3_CUTS` when the file omits it. `_latest_caaspp_levels()` feeds Early Warning (a level 1 sets the academic component to at least 50). |
| `RiskSnapshot` | Saved Early Warning score per `(student_id, schoolyr, snapshot_date)` with its components and raw counts. Written only by `_take_risk_snapshot()` (replaces that day's rows). |
| `SchoolCalendar` | First and last day of school per past `schoolyr`, edited in Data Integration (`school_dates()`, Admin only). The current year's dates stay on `Organization`; `organization()` copies them here when the current year moves forward. Read through `_saved_school_year()`, never directly. |
| `LetterTemplate` / `AttendanceLetter` | `LetterTemplate`: admin override of letter wording per `(tier, language)`; no row = default from `letter_defaults.py`. `AttendanceLetter`: one row per letter recorded as sent (FK to `Student.id`, the year's row), linked to the `Intervention` it created. |
| `Intervention` | MTSS/RTI support record (`tier`: Tier 1/2/3, `category`: Attendance/Behavior/Academic). FK to `Student.id` (not a string ID like Absence/Incident) since it's created via app forms, not CSV import. |
| `Site` | Has `site_name`, `site_acronyms`, `site_cds`, `site_city`, `site_state`, `site_zip`, and principal contact fields (`principal_first_name`, `principal_last_name`, `principal_email`, `principal_phone`). `principal_email`/`principal_phone` are encrypted at rest (`principal_email_enc`/`principal_phone_enc`, same property pattern as `Student.email`) — not used in any `.ilike()`/`.filter()` anywhere, so this didn't require dropping a search feature. |

### Global Session Filters

The context processor reads these four session keys and injects them into every template:
- `active_schoolyr` — school year string (e.g. `"2025-2026"`)
- `active_site_filter` — site ID as string
- `active_snap_date` — ISO date string for enrollment-as-of queries
- `active_status_filter` — `"active"` | `"inactive"` | `"all"`

Routes that support site filtering from the URL (e.g. dashboard table links) check `request.args.get('site_filter')` first, then fall back to session.

### Teacher Scope (own students only)

On top of site access, a `Teacher` login sees only students enrolled (`leave_date IS NULL`) in course sections whose `Course.teacher_id` is the teacher's own staff record. `User.teacher_record` matches `Teacher.email_hash == User.email_hash` (`Teacher.email_hash` is set by the `Teacher.email` setter and was backfilled by migration `a7c3d9e1f2b4`). Helpers in `routes.py`:
- `_teacher_student_ids()` — `None` for non-teachers (no restriction); otherwise a set of business `student_id`s (empty when unlinked), cached on `flask.g`.
- `_scope_students(query)` — apply to every student-level list query; `require_student_access(student)` (site + teacher check) for detail pages and intervention add/edit/delete; `_teacher_ssid_keys()` for `Absence` (`ssid_hash`) / `Incident` (plaintext `sisid`) lists.
- Dashboard aggregates (counts, charts, Assessments, LCAP, Early Warning KPIs) deliberately stay site-wide; only rows that name students are narrowed.
- An unlinked teacher sees nothing and `base.html` shows a notice (`teacher_unlinked` from the `inject_teacher_link_status` context processor).

### Role-Based Site Access

Only `Admin`/`District Administrator` (`User.has_all_site_access`) may view "all sites" (a blank filter) or a site outside their own assignment. Every other role — `School Administrator`, `Teacher`, `Staff` — is restricted to `User.allowed_site_ids` (their primary `site_id` plus any extra sites in `User.sites`; a School Administrator is the one role routinely assigned more than one). This is enforced at several layers, all in `routes.py`, and a new route/query touching `site_id` should go through one of these rather than inventing a new check:

- **`set_session_defaults()`** (a `before_request` hook) clamps `session['active_site_filter']` to an allowed value on *every* request — this is what every dashboard route's `session.get('active_site_filter', '')` read ultimately relies on, with no per-route code needed.
- **`_clamp_site_filter(site_filter)`** — for the handful of list routes that read `site_filter` straight from a URL param instead of session (`/students`, `/teachers`, `/courses`; `/students/export/csv` relies on the session value, already clamped by the hook above).
- **`require_site_access(site_id)`** — 403s detail pages (student/teacher/course/parent) and intervention add/edit/delete, which look up a record by numeric ID with no other scoping.
- **`/parents`** — `Parent` has no `site_id`, so the list filters on `Parent.students.any(Student.site_id == site_filter)` using the (clamped) session value; `parent_details()` uses the same "any linked child at an allowed site" rule.
- **`/incidents`** is a special case: `Incident.site` stores the site **acronym** string, not the numeric `site_id` every other table uses, so it clamps against `{Site.site_acronyms for site in allowed_site_ids}` instead of calling `_clamp_site_filter()`.
- **`/set_site_filter`** rejects a restricted user's attempt to select a disallowed site at the source, so the session never even briefly holds it.

Templates mirror this: the nav bar's global Site picker and the local "Filter By Site" dropdowns (Students/Incidents/Teachers/Courses) render one of three ways — full district picker (`has_all_site_access`), a picker scoped to just `current_user.sites` (multi-site users), or a fixed read-only site-name label (single-site users) — so a restricted user is never shown a control that would silently do nothing.

`/users` (system/account administration) is deliberately **not** part of this — it's gated separately (`is_admin()`/`is_tech_role()`) and its own site filter is just a local list-narrowing control, not exposure of student data.

### Student Subgroup Filtering

`/students` supports multi-select subgroup filtering via repeated `?subgroup=` URL params (`getlist`). The route applies **AND** logic across all selected subgroups. Supported values: `homeless`, `frm`, `swd`, `foster`, `migrant`, `sed504`, `no_ssid`.

English status and gender use single-value URL params (`english_status`, `gender`).

### Templates

- `application/templates/base.html` — main layout; includes `includes/nav.html` and `includes/footer.html`. Flash messages render in `#alert-container` as `.warning-message-box.alert.border-radius-lg`; org-wide notification banners in the same container lack `.border-radius-lg`, which is how scripts tell them apart (`bulk_upload_data.html` relies on it). The About window is `includes/about_modal.html`.
- `application/templates/includes/ui.html` — shared Jinja macros; build pages from these instead of repeating markup: `page_header`, `kpi`, `panel_head`, `share_table`, `doughnut`/`columns`, `tag`, `meter`, `table_foot` (pagination), `search_box`, `filter_select`, `edit_action`/`post_action`, `empty_state`, `fact`, `tab`, and for forms `form_section`, `field`, `form_actions`, `switch`, `checkbox`
- `application/templates/includes/nav.html` — sidebar (collapsible groups, icon-only mode, drawer below 1200px; one markup for all sizes), breadcrumb and the global filter bar. Add a page to the `nav_groups` list at the top; links not everyone may open go behind a role check there. Behavior is in `static/js/app.js`
- `application/templates/auth_base.html` — layout for `login`, `change_password` and the error pages (`error`, `server_error`)
- The `add_*` form pages (role, site, user, graduation requirement, intervention) are one-line templates that extend the matching `edit_*` page, so change the `edit_*` file. `add_notification.html` is separate
- `application/templates/includes/footer.html` — loads Bootstrap JS, then `app.js`, **after** `{% block content %}` in document order, so any page script that calls `bootstrap.*` synchronously at top level (not inside a later event callback) must be wrapped in a `DOMContentLoaded` listener or it'll throw `bootstrap is undefined`
- `application/templates/dashboard/` — analytics dashboards (demographics, swd, el_progress, discipline, absenteeism, attendance_rates, graduation, assessments, lcap, equity_gaps, enrollment, calpads). `enrollment_k6`/`_ms`/`_hs` share `enrollment_sections.html`
- `application/templates/early_warning.html`, `interventions.html`, `add_intervention.html`, `edit_intervention.html` — MTSS tracking pages
- Shared delete-confirmation modal (`#deleteConfirmModal`, defined once in `base.html`) — triggered via `data-bs-toggle="modal" data-bs-target="#deleteConfirmModal"` + `data-confirm-message="..."` + `data-form-id="..."` on the delete button; the actual `<form>` (with its own `csrf_token` hidden input) lives elsewhere on the page and gets `.submit()`-ed by `footer.html`'s modal controller script. Don't build one-off delete modals — use this pattern.
- Chart rendering uses Chart.js from `static/js/plugins/chartjs.min.js`, followed by `static/js/chart-theme.js`, which sets the defaults and exposes `ChartTheme` (colors read from the CSS tokens). Don't hardcode chart colors in a page
- Print/PDF export uses a `printDashboard()` JS function that swaps canvas elements for images and applies a zoom factor

### User Guides

`docs/instructions/` has one plain-language guide per page, written for school staff, with screenshots in `images/` and an index in `README.md`. When a page's labels, steps, access or figures change, update its guide and retake its screenshot. Take screenshots from the sample data only, never from real student records.

### CSS / Print

Load order is `bootstrap.min.css`, `style.css`, `dashboards.css`, `components.css`. Don't edit the Bootstrap files.

- `application/static/css/style.css` — design tokens on `:root` plus base styles for text, buttons, inputs and modals. `--bs-main-color-primary` (`#13284A`) is the fixed brand navy, with tints `--navy-50`…`--navy-900`; `--color-link` is the one brighter blue, for links, focus and active items. **No gradients.** Borders of inputs, selects and buttons must use `--input-color-border` (`#75808F`, ~4:1 contrast), **not** `--color-border` (`#E3E7EE`, ~1.2:1), which is for decorative dividers only and fails WCAG 1.4.11 as a control boundary.
- `application/static/css/components.css` — everything specific to the app: shell, filter bar, page header, panels, KPI tiles, `.data-table`, toolbar, tabs, detail pages, forms, home, sign-in pages, chart legends and their print rules. The macros in `includes/ui.html` output these classes.
- `application/static/css/dashboards.css` — status text colors, `.chart-wrap` heights and the shared `@media print` rules.
- Chart colors: a single series uses the navy; several series use `--chart-1`…`--chart-6` in that order (checked for color-blind separation); ordered results (test levels, graduation status) use `--level-1`…`--level-4`.
- Filled buttons (`.btn:not([class*=btn-outline-])`) get `color:#fff` from a global rule, so a new light-background button must be compounded with `.btn` (`.btn.my-variant`), or its text renders white on white.
- `static/img/logo.png` is navy on a white background, so use it only on white.
- `attendance_letters_print.html` and `student_profile.html` have their own print layout and don't use these styles.

---

## Bulk CSV Upload

All CSV imports go through `bulk_upload_users()` in `routes.py`. Files are detected by filename and processed in dependency order:

| Order | Filename | Processor | Required columns |
|---|---|---|---|
| 0 | `sites.csv` / `site.csv` | `_process_sites_rows` | `site_name`, `site_acronyms`, `site_cds`, `site_code`, `site_address`, `site_type` |
| 1 | `staff.csv` | `_process_staff_rows` | `site_id`, `employee_id`, `first_name`, `last_name` |
| 2 | `demographics.csv` | `_process_student_rows` | `stu_id`, `site_id`, `grade`, `schoolyr` |
| 3 | `absences.csv` | `_process_absence_rows` | `stu_id`, `site_id`, `abs_date`, `schoolyr` |
| 3 | `behavioral_incidents.csv` | `_process_incident_rows` | `stu_id`, `site_id`, `incident_id`, `incident_date`, `schoolyr` |
| 4 | `courses.csv` / `master_schedule.csv` | `_process_courses_rows` / `_process_master_schedule_rows` | varies |
| 5 | `students_schedule.csv` / `parents.csv` / `grades.csv` | `_process_student_schedule_rows` / `_process_parents_rows` / `_process_grades_rows` | varies |
| 5 | `assessments.csv` | `_process_assessment_rows` | `stu_id`, `test`, `subject` (+ `scale_score` or `performance_level`, else the row is skipped) |
| 6 | `users.csv` | inline in route | `first_name`, `last_name`, `email`, `role_id`, `site_name`, `rm_num` |

**`users.csv` notes:** it's treated as the full roster: any Active user whose email is not in the file is set to Inactive, **except** Admin-role accounts and the user running the import (the same applies in `ftp_bulk_upload_users()` and the scheduled job in `scheduled_jobs.py`). Deactivation ends that user's sessions immediately (see "Sessions are tied to status and password" in Key Conventions).

**`demographics.csv` notes:**
- `site_id` matches `Site.site_cds` with all non-digit separators stripped (so `67_67399_5136971` and `67-67399-5136971` both match).
- Upsert key is `(stu_id, schoolyr)` — the same student ID can appear in multiple school years as separate records.
- `schoolyr` defaults to `Organization.current_school_year` if omitted.
- `race` must be a valid CALPADS code (`100`–`900`); invalid values are stored as `None`.
- `gradyr` handles date-formatted values (e.g. `7/25/05`) by extracting the year (`2005`).
- Encoding: tries `utf-8-sig` first, falls back to `latin-1`.

**`absences.csv` notes:**
- `stu_id` is resolved to the student's `ssid` via `(stu_id, schoolyr)` lookup; falls back to storing `stu_id` if no SSID exists.
- Deduplicates by `(site_id, ssid, abs_date, bell_period)` — re-uploading the same file is safe. On a duplicate, only `absence_type` is updated (when the file gives a different code), so `_process_absence_rows` returns `(added, updated, skipped)`.
- Optional `absence_type` → `Absence.absence_type` via `_parse_absence_type()`: `U`/`E`/`T` (or the words Unexcused/Excused/Tardy); anything else is stored as NULL = unverified.

**`behavioral_incidents.csv` notes:**
- Same `site_id`/`stu_id` resolution as `absences.csv`. Dedupes by `incident_id`.
- `minor_incident`/`major_incident` are numeric flag columns (not text) — a non-zero value sets `Incident.minor`/`Incident.major` to a fixed label string; the CSV has no free-text infraction description column.

**`grades.csv` notes:**
- Upsert key is `(stu_id, section_id, term_code, course_yr)`.
- `course_yr` is a single 4-digit **ending** calendar year (e.g. `2025`), converted to the app's `"YYYY-YYYY"` school-year format (`2024-2025`) via `_parse_course_schoolyr()`.
- `term_code`'s trailing letter (`S`/`Q`/`T`/`M`/`Y`) sets `Grade.grades_type` (Semester/Quarter/Trimester/Marking Period/Full Year) via `_GRADE_TERM_TYPE`.
- After processing, `bulk_upload_users()` sets a `grad_recompute_needed` flag and calls `_recompute_grad_subject_credits()` **once** after the whole upload batch finishes (not once per file) — see `StudentSubjectCredits` in Models.

Download templates live in `application/static/download/`.

---

## Key Conventions

- **`site_filter` parameter**: In the students route, URL param `site_filter` overrides session. In all other routes it comes from session only. Regardless of source, the effective value is always restricted per-user — see Role-Based Site Access above; don't read `session['active_site_filter']` or `request.args['site_filter']` directly in a new route without clamping it.
- **Role checks compare by name, never by `role_id`**: `is_admin()`/`is_tech_role()` in `routes.py` delegate to `User.is_admin`/`User.is_tech_role` (compare `role.role_name`, e.g. `"admin"`), not to a hardcoded `role_id` integer. `installation/seed_data.py` happens to seed `Admin` as id `1`, but nothing in the app should assume that — a reseed/reorder that changes ids would silently swap who has access with a numeric check, with no error. This already broke once (a role rename desynced a stale `role_id in [2, 3]` check from the name-based property it duplicated) — always add new role checks as a `User` property keyed on `role_name`. The five seeded roles are protected from edit/delete by name via `_SYSTEM_ROLE_NAMES`/`_is_system_role()`, not by id.
- **Ethnicity codes**: Stored as 3-digit strings (`'500'` = Hispanic/Latino, `'600'` = African American, etc.). The `ethnicity_table_data` variable is always a list of `(code, label, count)` tuples.
- **Add pages removed**: `add_student`, `add_teacher`, `add_course`, `add_parent` routes redirect to their list pages — the templates were intentionally deleted. `Intervention` follows a similar contextual-add pattern deliberately: there's no bare "add intervention" page, only `/interventions/add/<student_id>` reached from Early Warning or a student's detail page.
- **`student.status`**: Never filter with `Student.status == 'Active'` in SQL — it's a Python property. Use `_filter_by_status()` or `_enrolled_in_year()` instead. In templates and exports show `student_status(student)` (a Jinja global), not `student.status`, which compares with today only and calls every finished year Inactive.
- **Student records are per school year**: `Student.student_id` is not globally unique. The composite unique constraint is `(student_id, schoolyr)`. Always scope student queries by `active_schoolyr` session filter. That includes lookups by `ssid_hash` (from `Absence`/`Incident`): without `Student.schoolyr == yr`, an arbitrary year's row wins. This applies to detail pages too, not just lists: `/student/<id>` and `/parent/<id>` are keyed by numeric PK, which pins them to one specific year's row/link. Both routes resolve to the row matching the active `active_schoolyr` filter (by the student's business `student_id`) when one exists, falling back to the originally-requested row otherwise — a new detail-style route reading `student.*` fields should follow the same pattern rather than trusting the PK's own `schoolyr` blindly.
- **Upload size limit**: `MAX_CONTENT_LENGTH = 100 MB` (set in `config.py`) to accommodate large absence exports.
- **Encrypted-field convention**: PII columns (`User.email`, `Parent.email`/`phone`, `Student.email`/`ssid`, `Teacher.email`, `Site.principal_email`/`principal_phone`) are Fernet-encrypted at rest (`utils.encrypt_mail_password`/`decrypt_mail_password`, keyed by `DATA_ENCRYPTION_KEY`) behind a Python `@property` of the plain field name backed by a `*_enc` column — reading/writing the property works exactly like a normal attribute (`student.email = 'x'`, `parent.phone`), including in `Model(**kwargs)` constructors and `obj=` form population, since those just go through `setattr`/`getattr`. The one thing a property can't do is appear in a SQLAlchemy query (`.filter()`, `.join()`, `.group_by()`, `.in_()`, `.ilike()`) — it isn't a mapped column. For fields only ever read/written on an already-loaded instance (`Teacher.email`, `Site.principal_*`) that's never an issue. For fields used in equality lookups at the SQL level (`Student.ssid`/`Absence.ssid`, the only link between those two tables since `Absence` has no FK to `Student`), there's also a deterministic HMAC blind-index column, `ssid_hash` (`utils.hash_ssid`, keyed by `BLIND_INDEX_KEY` like `User.email_hash` — always pass `current_app.config['BLIND_INDEX_KEY']`, never `SECRET_KEY` directly; it defaults to `SECRET_KEY` only for backward compatibility, and keeping them separate is what lets `SECRET_KEY` be rotated) — use `Student.ssid_hash`/`Absence.ssid_hash` for any join/group/filter that used to reference `.ssid` directly, never the decrypted value. `Incident.sisid` is deliberately **not** encrypted (see the `Incident` model row) — cross-referencing it against `Student.ssid_hash` means hashing the plaintext `sisid` with `hash_ssid()`, not decrypting the Student side. None of this is searchable with `ilike()` against ciphertext — encrypting a field that was previously in a text-search filter (e.g. `Parent.email`, `Absence.ssid`) means dropping it from that search, matching how `/users` already excludes `User.email` from its own search for the same reason.
- **`StudentSubjectCredits` is a cache, not source of truth**: if you add a new way to change `Grade`, `Course` department/name, or `GraduationRequirement` data, call `_recompute_grad_subject_credits()` afterward or the Graduation Status dashboard will silently show stale numbers. It's already wired into the grades/courses/master_schedule upload branches and the Graduation Settings CRUD routes — check there first before assuming a new call site is needed.
- **Early Warning risk score**: a weighted 0–100 composite (Attendance 40% + Academic 40%/F-grade count, or 50 if a current/prior-year CAASPP ELA or Math result is level 1, whichever is higher + Behavior 20%/incident count), each component linearly scaled against `threshold * 1.5`, not a count of tripped boolean flags. Buckets: High ≥67, Medium 34–66, On Track <34. The three boolean flags (`att_flag`/`beh_flag`/`grd_flag`) still exist for the per-column icons in the table but no longer drive the risk bucket.
- **Graduation Status classification**: `_grad_classify()` finds the subject area furthest behind its own grade-paced target (`_grad_expected_fraction()`, driven by each `GraduationRequirement.start_grade`/`end_grade`) and buckets on that, not on whether total credits earned meet total credits required. A student can't be "On Track" by stacking Electives while a required subject like English or Algebra I is behind. Rows come from `_grad_subject_rows()` (shared by the dashboard and `_grad_status_by_student()`; the student Graduation tab applies the same spill-over and year cutoff): credits beyond a subject's requirement spill into the catch-all, and the catch-all is judged by total credits against the overall 9–12 pace (`pace_completed`/`pace_expected`), not paced on its own. Pacing is by date as well as grade: `_grad_year_progress(schoolyr)` gives 0 / 0.5 / 1 of the current year's credits as expected (steps at mid-year and year end plus two weeks for grades to post, from the `Organization` calendar for the current year).
- **Continuation graduation track**: `Site.grad_track` (`'standard'` or `'continuation'`) picks which credit target applies to a student, since continuation schools typically require fewer credits. `GraduationRequirement.credits_required_continuation` is the per-subject override (NULL = same as `credits_required`); `Organization.grad_credits_required_continuation` is the manual-total fallback (NULL = same as `grad_credits_required`) used when `grad_auto_calculate_credits` is off. `_grad_credits_for(req_row, track)` in `routes.py` is the one place that resolves "which number applies" — `graduation_status()` looks up each student's site's `grad_track` and calls it per subject; don't recompute this fallback logic ad hoc elsewhere.
- **FTP sync treats every file as optional**: `ftp_bulk_upload_users()` (and the scheduled `run_org_ftp_schedule()` in `scheduled_jobs.py`) tries `sites.csv`, `demographics.csv`, `staff.csv`, `courses.csv`, `master_schedule.csv`, `students_schedule.csv`, `parents.csv`, `assessments.csv`, and `users.csv` in turn; a missing file (`ftplib.error_perm`, e.g. FTP 550) is caught and that file is skipped, not treated as a fatal error for the whole sync. If you add a new file to this list, wrap its `retrbinary` call the same way or one missing file will abort every other file's import.
- **Sessions are tied to status and password**: `User.is_active` returns `status == 'Active'` (Flask-Login's `is_authenticated` depends on it), and `User.get_id()` is `"<id>:<password fingerprint>"`, checked by `User.load_from_session_id()`. Deactivating a user or changing their password ends their existing sessions. Any route that changes the *current* user's own password must call `login_user(...)` again afterward (see `profile()`/`set_password()`) or it logs them out too.
- **`edit_user` is Admin-only for writes**: District/School Administrators can open it read-only; a District Administrator may change only `sites` (additional schools). Don't re-open other fields to non-Admins — that was a privilege escalation (a School Administrator could set their own `role_id` to Admin).
- **`users.csv` imports never deactivate Admin accounts** (manual upload, manual FTP, scheduled FTP) — keep it that way in any new import path.
- **Deleting a site or role is refused while anything references it**: `User`/`Student`/`Absence`/`Teacher`/`Course` FKs to `site.id` (and `User.role_id`) are `ON DELETE CASCADE`, so an unguarded delete wipes real data.
- **Small shared helpers in `routes.py`**: `_school_year_bounds(start_year)` (first/last school day: the `Organization` calendar for the current year, `SchoolCalendar` for past years, else an estimate of Aug 25 to Jun 10 — use it for any school-day count, don't hardcode dates), `_enrolled_in_year(schoolyr, on_date=None)` (filter conditions for who was enrolled: the exact date during the year, year end for a finished one, with exits in the last 30 days counted as year-end exits), `_filter_by_status(query, status, schoolyr, on_date=None)` (the same rule for the Students active/inactive/all filter) — use these instead of comparing `exit_date` to today, which empties past years, `_page_args()` (pagination with `per_page` capped at 100 — use it instead of `get_page_args`), `_redirect_back()` (same-site-only referrer redirect — don't `redirect(request.referrer)`), `_default_schoolyr()` (fallback when the session has no school year — don't hardcode a year), `_csv_safe()` (wrap every cell of any new CSV export to block spreadsheet formula injection). FTP connections go through `utils.make_ftp_client()`, which verifies FTPS certificates (`FTP_CA_BUNDLE` for a private CA).
- **Bootstrap JS loads after page content**: `footer.html` (with `bootstrap.min.js`) is included after `{% block content %}` in `base.html`'s document order, so a page's own inline `<script>` runs *before* Bootstrap is defined. Any code that calls `bootstrap.*` immediately on page load (not inside a click/submit handler, which naturally runs later) must be wrapped in `document.addEventListener('DOMContentLoaded', ...)`.
