# AnalyticsK12

![AnalyticsK12 Logo](https://apps.zavistar.com/wp-content/uploads/2026/08/logo.png) 

AnalyticsK12 is a K-12 school district analytics platform built with Flask and PostgreSQL. It centralizes student demographics, attendance, discipline, grades and graduation progress, English Learner status, MTSS interventions, staffing, and family contact data across multiple school sites, and surfaces it through role-based dashboards and data quality tools.

[AnalyticsK12.com](https://AnalyticsK12.com) 

![AnalyticsK12 Analytics Home](https://apps.zavistar.com/wp-content/uploads/2026/08/analyticsk12-dashboard-scaled.png) 
![AnalyticsK12 Sample Dashboard](https://apps.zavistar.com/wp-content/uploads/2026/08/analyticsk12-demog-dash-scaled.png) 

---

## Features

- **Multi-site analytics dashboards** — Demographics, SWD, English Learner Progress, Absenteeism, Discipline, Enrollment (K–6, Middle, High School), Graduation Status, Equity Gaps, Assessments, LCAP Metrics, and Early Warning dashboards with Chart.js visualizations and PDF/print export.
- **Graduation tracking** — Configurable subject-area credit requirements (English, Math, etc., with department/keyword-based course matching and admin-defined grade spans, e.g. Algebra I due by 9th grade vs. Social Science phased in from 10th–12th), and a Graduation Status dashboard showing every high schooler's on-track/behind/credit-deficient standing against those requirements — status reflects whichever subject is furthest behind its own pace, not just a total-credits count. Sites can be flagged as a Continuation track with lower per-subject (and total) credit targets than Standard sites.
- **Assessments** — CAASPP, CAST, ELPAC and local test results from `assessments.csv`: percent meeting standard, Distance from Standard, level distribution, results by grade and student group, and ELPAC year-over-year progress.
- **LCAP Metrics** — State-priority metrics (chronic absenteeism, suspension, CAASPP, seniors on track, EL reclassification and ELPAC progress) for every LCAP student group, with small-group suppression and CSV export.
- **Attendance letters** — Tiered truancy notifications (English and Spanish) driven by coded unexcused absences, with editable thresholds and wording, and a record of letters sent that feeds MTSS interventions.
- **Equity Gaps dashboard** — Chronic absenteeism and suspension rate gaps for key student subgroups (SWD, EL, FRM, foster, homeless) measured against the district baseline.
- **English Learner Progress** — Language proficiency status breakdown (EL/RFEP/IFEP/EO/TBD), reclassification rate, and chronic-absence/failing-grade signals narrowed to the EL population.
- **Early Warning System with MTSS tracking** — A weighted, continuous 0–100 risk score (not just a flag count) combining attendance, academics, and behavior, plus built-in Tier 1/2/3 intervention logging so staff can record what's been tried for an at-risk student and whether it worked. Weekly risk snapshots show which students are trending up.
- **CALPADS Compliance** — 10 automated data quality checks across identity, enrollment, and program submission types with per-student drill-down.
- **Student management** — Paginated list with multi-filter subgroup support (homeless, FRM, SWD, foster, migrant, 504, EL status, gender). Student detail pages include demographics, grades, graduation progress, absences, incidents, interventions, test results, risk trend, courses, and linked parents, plus a printable one-page profile.
- **Per-school-year student records** — The same student ID can have separate enrollment records per school year. All dashboards and lists are scoped to the active school year session filter.
- **Bulk CSV import** — Upload `sites.csv`, `demographics.csv`, `absences.csv`, `behavioral_incidents.csv`, `grades.csv`, `assessments.csv`, `staff.csv`, `courses.csv`, `master_schedule.csv`, `students_schedule.csv`, `parents.csv`, and `users.csv` individually or together. Files are processed in dependency order automatically, with a processing modal and result summary shown for large uploads.
- **FTP integration** — Configure an FTP server and schedule automatic imports with per-day-of-week scheduling, start/stop dates, and last-run status tracking.
- **Organization settings** — Configure organization name, logo, SMTP email, FTP connection, academic calendar (current school year, first/last school day), graduation credit requirements, and dashboard card visibility.
- **Role-based access control** — Admin, District Administrator, School Administrator, Teacher, and Staff roles with route-level enforcement. Only Admin and District Administrator can view data across every school; School Administrator can be assigned to more than one campus by an Admin/District Administrator, everyone else is scoped to their own site. Teachers see only the students in their own course sections. Only Admins can change a user's role, email, or password.
- **Encrypted PII and credentials** — Email addresses (users, students, teachers, parents), phone numbers (parents, site principals), student statewide IDs (SSID), SMTP passwords, and FTP credentials all stored encrypted using Fernet symmetric encryption.
- **Login security** — Rate limiting, account lockout after repeated failures, admin-initiated account unlock, forced password change on first login, minimum 12-character complexity requirement. Deactivating a user or changing their password signs them out of every existing session.
- **Works on phones and tablets** — Every page adapts to the screen size, and the sidebar can be collapsed to icons on a desktop.
- **Session-based global filters** — School year, site, snap date, and student status filters persist across all pages for the session.
- **Upload log** — Every bulk import is logged with added/updated counts, uploader, timestamp, and error details.

For how to use each page, see the [instructions](docs/instructions/README.md).

---

## Application Stack

- **Python 3.13+**
- **Flask 3.x** with Flask-Login, Flask-WTF, Flask-Migrate, Flask-Mail, Flask-Limiter, APScheduler
- **PostgreSQL 18** via psycopg2 / SQLAlchemy
- **Redis** for login rate limiting
- **Docker Compose** for development and production
- **Bootstrap 5** with a custom responsive design, and **Chart.js 4** for charts (no front-end build step)
- See `pyproject.toml` for the complete dependency list

---

## Installation

### Prerequisites

- [Git](https://git-scm.com/downloads/)
- [Docker](https://docs.docker.com/get-docker/) with Compose v2
- Python 3 (only to generate `.env`)

### Step 1: Clone the repository

```bash
git clone https://github.com/victorhugo81/analyticsk12
cd analyticsk12
```

### Step 2: Create `.env`

```bash
python3 installation/create_env.py
```

This asks for the time zone, the ports for the web app (default 8000) and the database (default 5432), and whether this is a local development install. It then writes a `.env` file with random keys and a random database password. Pick ports no other app on the machine uses. To write `.env` by hand instead, start from `.env.example`.

> **Important:** never commit `.env`, and keep a backup of it. Without its `SECRET_KEY` and `DATA_ENCRYPTION_KEY`, logins stop working and encrypted data can't be read. The script never changes an existing `.env`.

PostgreSQL keeps the password from its first start. If you lose `.env` after that, a newly generated one won't connect to the existing database: restore `.env` from your backup.

### Step 3: Start the app

```bash
docker compose up -d --build
```

This starts the web app, PostgreSQL and Redis, and applies any pending database migrations.

The first start takes a little longer. Before going on, check that `docker compose ps` shows `web` as `healthy`.

### Step 4: Seed initial data

```bash
docker compose exec web python installation/seed_data.py           # roles, default site, admin user, default graduation requirements
docker compose exec web python installation/seed_academic_data.py  # optional demo sites, students, staff, absences, incidents, grades
```

Open [http://localhost:8000](http://localhost:8000) (or the web port you chose) and log in with the admin credentials you just created.

### Everyday commands

```bash
docker compose logs -f web                                  # follow the app log
docker compose exec db psql -U analyticsk12                 # database shell
docker compose down                                         # stop; data stays in the pgdata volume
```

> `docker compose down -v` also deletes the database.

In development, your working copy is mounted into the container and the server reloads when a file changes. Rebuild (`docker compose up -d --build`) only after changing dependencies.

After changing a model, create a migration, review the new file in `migrations/versions_pg/`, then apply it:

```bash
docker compose exec web flask --app main db migrate -m "description"
docker compose exec web flask --app main db upgrade
```

To run Flask outside Docker, start only the database with `docker compose up -d db` and use `uv run flask --app "main:create_app('development')" run`.

---

## Bulk CSV Import

In the sidebar, open **Settings → Data Integration**, then click **Bulk upload** (Admin only). Drop one or more supported CSV files onto the upload zone. Files are processed in dependency order automatically (sites → staff → demographics → absences/incidents → courses → schedules/parents/grades → users), with a processing modal shown while large files are still uploading and a result modal summarizing what was added/updated/skipped once it's done.

| File | Purpose |
|---|---|
| `sites.csv` | Add or update school sites |
| `demographics.csv` | Add or update student enrollment records (one record per student per school year) |
| `absences.csv` | Insert absence/attendance records (deduplicates by site + student + date + period). Optional `absence_type` (U/E/T) drives attendance letters and is updated on re-upload |
| `behavioral_incidents.csv` | Insert discipline incident records (deduplicates by incident ID) |
| `staff.csv` | Add or update teachers/staff |
| `courses.csv` | Add or update course sections |
| `master_schedule.csv` | Assign teachers and periods to existing course sections |
| `students_schedule.csv` | Enroll or drop students from course sections |
| `parents.csv` | Add or update parent/guardian contacts and link to students |
| `grades.csv` | Add or update student course grade records; feeds the Grades tab, Graduation Status dashboard, and Early Warning's academic risk signal |
| `assessments.csv` | Add or update test results (CAASPP, CAST, ELPAC, local tests); feeds the Assessments and LCAP dashboards, the student Assessments tab, and Early Warning |
| `users.csv` | Add or update system user accounts. Treated as the full roster: active users missing from the file are marked Inactive, except Admin accounts and the person running the import |

See the [bulk upload CSV guide](docs/bulk-upload-csv-guide.md) for more on the files. Download column-reference templates from the upload page. All files accept UTF-8 or Windows (latin-1) encoding.

Graduation Status also depends on **Graduation Settings** (**Settings → Graduation Settings** in the sidebar), where you define subject-area credit requirements (e.g. "English: 40 credits"), how courses map to them by department and/or course-name keywords, and the grade span each subject is normally completed across (e.g. Algebra I by 9th grade, Social Science phased in from 10th–12th).

---

## Security

- Login rate limiting (Flask-Limiter) and account lockout after repeated failures
- CSRF protection on all forms (Flask-WTF)
- Passwords hashed with scrypt; minimum 12-character complexity enforced
- PII encrypted at rest (Fernet), never stored in plaintext: user/student/teacher/parent email addresses, parent/site-principal phone numbers, and student statewide IDs (SSID). SSIDs additionally use a deterministic HMAC blind index so dashboards can still join/group/filter by student across tables without ever decrypting.
- SMTP and FTP passwords encrypted at rest
- Forced password change on first login for bulk-created users
- Security headers applied via `after_request` in `main.py`
- Site-scoped data access — non-Admin/District-Administrator roles can only view or export students, teachers, courses, incidents, parents, and interventions at the school(s) they're assigned to, enforced server-side (not just hidden in the UI)
- User management writes are Admin-only — District and School Administrators can view user records, but can't change roles, emails, or passwords (a District Administrator can only assign a user's additional schools)
- Sessions end when a user is deactivated or their password is changed or reset
- FTPS connections verify the server certificate and hostname
- CSV exports neutralize spreadsheet formulas (cells starting with `=`, `+`, `-`, `@`)
- Sites and roles can't be deleted while users or student data still reference them, since the database would cascade-delete those records
- Bulk student-data exports (`/students/export/csv`) and printable student profile views are recorded in an audit log (who, when, what, record count) for FERPA accountability

---

## Production Deployment

Answer "N" to the local development question in `create_env.py` (or remove `COMPOSE_FILE` from `.env`), then:

```bash
docker compose up -d --build
```

The app listens on `127.0.0.1` only, on the web port you chose (default 8000). Put an HTTPS reverse proxy (Nginx, Caddy, Apache) in front of it that sets `X-Forwarded-For`, `X-Forwarded-Proto` and `X-Forwarded-Host`, and allows 100 MB uploads. Production session cookies require HTTPS.

- **`TRUSTED_PROXY_COUNT`** is the number of proxies in front of the app (default `1`). A wrong value lets clients spoof their IP address and bypass the login rate limit.
- **Keep one gunicorn worker.** Scheduled jobs run inside the app process, so a second worker would run each job twice. Raise `--threads` in the `Dockerfile` for more concurrency.
- **`TZ`** (default `America/Los_Angeles`) sets the time zone for displayed times, "today", and scheduled jobs.
- **Two installs on one machine** need different `WEB_PORT` and `DB_PORT` values in `.env`, and different folder names (Compose names the database volume after the folder).
- **Rotating `SECRET_KEY`:** first set `BLIND_INDEX_KEY` to the current `SECRET_KEY`, or logins and attendance joins stop matching.

FTPS connections verify the server's TLS certificate against the system CA store. If your
FTPS host uses a private CA, mount the CA file into the `web` container and set `FTP_CA_BUNDLE` to its path there.

### Back up and restore

```bash
docker compose exec -T db pg_dump -U analyticsk12 -Fc analyticsk12 > backup.dump
```

Store the backup together with a copy of `.env`, somewhere other than this server. The dump contains student data, so protect it accordingly.

Restoring replaces everything in the current database:

```bash
docker compose stop web
docker compose exec -T db pg_restore -U analyticsk12 -d analyticsk12 --clean --if-exists --single-transaction < backup.dump
docker compose start web
```

### Updating

Back up the database, get the new code, then run `docker compose up -d --build`. Migrations are applied when the app starts. Check the [changelog](CHANGELOG.md) for upgrade notes.

### Moving an existing MySQL install to PostgreSQL

1. Back up MySQL and `.env`. While still on the last MySQL release, run `flask --app main.py db upgrade`, then stop the app.
2. Update the code, rename the old `.env` to `.env.mysql`, and run `python3 installation/create_env.py`. Then edit the new `.env`:
   - Replace `SECRET_KEY` and `DATA_ENCRYPTION_KEY` with the values from `.env.mysql`, and copy `BLIND_INDEX_KEY` if it was set. With different keys, the copied data can't be read.
   - If the old file had no `DATA_ENCRYPTION_KEY`, the data was encrypted with the built-in development key: use `dev-data-key-insecure`. Production refuses to start with that key, so such an install can only run in development mode until its data is re-encrypted.
   - Add `MYSQL_DATABASE_URL=` followed by the old `DATABASE_URL` value.
   - Copy any other settings you had, such as `MAIL_*`, `FTP_CA_BUNDLE` or `TRUSTED_PROXY_COUNT`.
3. Build the app and create the empty tables, without starting the web server: `docker compose build web`, then `docker compose run --rm web true`. Don't run the seeders.
4. Copy the data (needs [uv](https://docs.astral.sh/uv/) on the host): `uv run --group mysql-import python installation/mysql_to_postgres.py`. It only reads MySQL, checks every table's row count, and saves nothing if a step fails.
5. Start the app with `docker compose up -d`.

If you change `DB_PORT` in `.env` later, change the port in `DATABASE_URL` too.

### Upgrading to the next release (district features)

- MySQL installs, before moving to PostgreSQL: run `flask --app main.py db upgrade` (adds test scores, risk snapshots, attendance letters, and the teacher email lookup).
- Teacher logins are matched to staff records by email. A teacher whose login email differs from their `staff.csv` email sees no students until the two match.
- Have district counsel review the attendance letter wording (**Records → Attendance Letters** in the sidebar, then **Letter settings**) before the first mailing.

### Upgrading to 2026.2.3

- Everyone is signed out once after the upgrade, because the session format changed.
- If your FTP server uses FTPS with a self-signed or private-CA certificate, the sync now fails
  until you set `FTP_CA_BUNDLE`. A manual sync shows a certificate error on the upload page;
  scheduled runs record an error status and log the details.
- Check `TRUSTED_PROXY_COUNT` against your deployment (see above).
- No database migration is needed.

---

## Project Structure

```
analyticsk12/
├── application/
│   ├── models.py              # SQLAlchemy models
│   ├── forms.py               # Flask-WTF form classes
│   ├── routes.py              # All routes (~8000 lines, single blueprint)
│   ├── utils.py               # Encryption, hashing helpers
│   ├── scheduled_jobs.py      # APScheduler jobs: FTP import, weekly risk snapshot
│   ├── static/
│   │   ├── css/
│   │   │   ├── style.css      # Design tokens (colors, spacing) and base styles
│   │   │   ├── components.css # App layout, tables, KPI tiles, forms, pages
│   │   │   └── dashboards.css # Chart sizes and print rules
│   │   ├── download/          # CSV upload templates
│   │   └── js/
│   └── templates/
│       ├── includes/
│       │   ├── nav.html
│       │   ├── ui.html        # Shared page macros
│       │   └── footer.html
│       ├── base.html          # Layout for signed-in pages
│       ├── auth_base.html     # Layout for sign-in and error pages
│       ├── index.html
│       ├── bulk_upload_data.html
│       ├── organization.html
│       ├── student_details.html
│       ├── dashboard/         # Analytics dashboards
│       ├── early_warning.html, interventions.html  # Early Warning + MTSS intervention tracking
│       └── ...
├── migrations/
│   ├── versions_pg/           # PostgreSQL migrations
│   └── versions/              # Retired MySQL migrations (reference only)
├── docs/                      # CSV upload guide
│   └── instructions/          # User guide for every page, with screenshots
├── docker/entrypoint.sh       # Applies migrations, then starts the server
├── installation/
│   ├── create_env.py          # Generates .env
│   ├── mysql_to_postgres.py   # One-time import from a MySQL install
│   ├── seed_data.py
│   └── seed_academic_data.py
├── sample_files/              # Local sample district data, one folder per school year (built by generate_sample_data.py)
├── .env.example               # All .env settings
├── Dockerfile
├── compose.yaml               # Production stack
├── compose.dev.yaml           # Development overrides
├── main.py
├── config.py
├── pyproject.toml
└── uv.lock
```

---

## License

AnalyticsK12 is licensed under the GNU General Public License v3. See the LICENSE file for details.

## Contact

For questions or suggestions, open an issue on GitHub or contact contact@victorhugosolis.com.
