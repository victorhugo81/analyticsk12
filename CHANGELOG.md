# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).


## [Unreleased]

### Added
- **Test scores.** New `assessments.csv` import for CAASPP (ELA/Math), CAST, ELPAC and local tests. When the file has no `dfs` column, Distance from Standard is calculated for CAASPP from each grade's "Standard Met" cut score. Results appear on a new **Assessments** dashboard (percent meeting standard, average DFS, level distribution, results by grade and by student group, and ELPAC year-over-year progress) and on a new Assessments tab on the student page. The file is also picked up by the manual and scheduled FTP syncs when present.
- **LCAP Metrics dashboard.** Enrollment, chronic absenteeism, suspension rate, CAASPP ELA/Math results, seniors on track to graduate, EL reclassification and ELPAC progress, for every student group (EL, low income, foster, homeless, SWD, unduplicated pupils and each race/ethnicity). Groups under 11 students are suppressed. Includes a CSV export.
- **Attendance (truancy) letters.** `absences.csv` takes an optional `absence_type` column (U unexcused, E excused, T tardy over 30 minutes). A new **Attendance Letters** page lists students who reached letter 1, 2 or 3 (3/5/8 days by default) and which letters are due. Letters print in English or Spanish, one per page. "Record as sent" logs the letter and adds an Attendance intervention at the matching tier. Admins can change the thresholds and the wording. The default wording follows Ed Code 48260.5/48261/48262 and should be reviewed by district counsel before first use. Absences without a type are shown as unverified and never trigger a letter.
- **Early Warning trends.** Risk scores are now saved every Monday at 5:00 (or on demand from the Early Warning page). Early Warning shows each student's change over the last week and a new Rising Risk filter. The student page has a Risk Trend tab with a chart. A CAASPP "Standard Not Met" now raises the academic part of the risk score.
- **Printable student profile.** A one-page summary for SST, IEP, 504 and parent meetings, opened from "Print profile" on the student page. Each view is recorded in the audit log.

### Changed
- **Teachers see only their own students.** A Teacher login now sees, in student lists, details, absences, incidents, interventions, parents, grades and drill-downs, only students enrolled in the teacher's own course sections. Dashboard totals still cover the whole site. The teacher's login is matched to their staff record (staff.csv) by email; a teacher whose email doesn't match sees no students and is shown a notice. Teachers can't use Attendance Letters.
- Re-uploading `absences.csv` now updates `absence_type` on absences already imported, so codes can be added after the fact.

### Upgrade notes
- Run `flask --app main.py db upgrade` (migration `a7c3d9e1f2b4`). It adds the new tables and columns and fills in the teacher email lookup used for teacher scoping.
- Check that each Teacher user's email matches their `staff.csv` email; otherwise that teacher sees no students.


## [2026.2.3] - 2026-12-12

### Security
- **Fixed privilege escalation in user management.** School and District Administrators could save any field on `/edit_user`, so a School Administrator could make themselves an Admin, or change an Admin's email or password and take over the account. Saving is now Admin-only; a District Administrator can change only a user's additional schools.
- **Interventions are now site-scoped.** Adding, editing, or deleting an intervention checks that the user can access the student's site. Previously any signed-in user could change MTSS records for any student by editing the URL.
- **The Parents list is now site-scoped.** It previously showed every parent's email and phone district-wide to every role.
- **Deactivating a user now ends their sessions.** Previously an Inactive user stayed signed in until their session expired. Changing or resetting a password now also signs that user out everywhere else; users who change their own password stay signed in on that device.
- **`users.csv` imports no longer deactivate Admin accounts** (manual upload, manual FTP sync, and scheduled FTP sync), so an export without admin accounts can't lock everyone out. The person running a manual import is also never deactivated.
- FTPS connections now verify the server's certificate and hostname (new `FTP_CA_BUNDLE` setting for private CAs).
- New `BLIND_INDEX_KEY` setting for the email/SSID lookup hashes (defaults to `SECRET_KEY`), so `SECRET_KEY` can be rotated without breaking logins and attendance joins.
- New `TRUSTED_PROXY_COUNT` setting (default `1`) controls whether `X-Forwarded-For` is trusted. Set it to `0` when gunicorn is exposed directly, so clients can't bypass the login rate limit.
- The student CSV export now neutralizes spreadsheet formulas in cell values.
- The global filter links (School Year, Site, Snap Date, Status) only redirect back to pages on this site.
- Status messages on the Edit User and Organization pages are rendered as plain text instead of HTML.
- Lists are capped at 100 rows per page.

### Fixed
- Student Grades listed each grade once per school year the student had a record in.
- Student Grades, Early Warning, EL Progress, and CALPADS fell back to a hardcoded `2025-2026` school year when none was selected. They now use the organization's current school year, or the year implied by today's date if none is configured.
- The scheduled FTP sync failed the whole run when `users.csv` was missing from the server. It's now optional, like every other file.
- Enrollment K-6, Middle School, and High School pages ignored the global Site filter.
- Deleting a site or role also deleted, through database cascades, every user (and, for a site, every student, absence, teacher, and course) attached to it. Both are now refused until nothing references them.
- The built-in roles are protected from editing and deletion by name instead of by database ID.

### Upgrade notes
- Everyone is signed out once after upgrading, because the session format changed.
- FTPS servers using a self-signed or private-CA certificate need `FTP_CA_BUNDLE` set.
- Review `TRUSTED_PROXY_COUNT` for your deployment. No database migration is required.

## [2026.2.2] - 2026-09-22

### Security
- Encrypted additional PII fields at rest (`cryptography.fernet`, same scheme as the existing `User.email`): `Parent.email`/`phone`, `Student.email`/`ssid`, `Teacher.email`, `Site.principal_email`/`principal_phone`. `Student.ssid` (and `Absence.ssid`, the only link between those two tables since `Absence` has no FK to `Student`) additionally get a deterministic HMAC blind-index column (`ssid_hash`) so every dashboard that joins/groups/filters on SSID (Absences, Early Warning, EL Progress, Equity Gaps, Attendance Rates, CALPADS, Discipline) keeps working without ever decrypting at the SQL level. `Incident.sisid` is deliberately left unencrypted — it's a denormalized join-key copy, not a system of record for the SSID.
- Removed partial-SSID text search from the Absences list and partial-email search from the Parents list — ciphertext can't be matched with SQL `LIKE`, matching the limitation `/users` already had searching by name only (not email).
- Moved the CALPADS "SSID format" compliance check (must be 10 digits) from a SQL `REGEXP` filter to a Python-side check, since that also can't run against an encrypted column.
- Fixed a regression where `login_manager.login_message` was no longer suppressed, causing the default "Please log in to access this page." flash message to reappear on the login screen.

## [2026.2.1] - 2026-09-21

### Fixed
- Global session filters (School Year, Site, Snap Date, Status) could appear to silently reset on every request when the dev server was started with `flask --app main.py run` — that invocation defaults to `ProductionConfig`, which marks the session cookie `Secure`, so browsers discard it on plain `http://localhost`. Documented the corrected dev run command (`flask --app "main:create_app('development')" run`) in CLAUDE.md.
- Student Details page ignored the global School Year filter — its URL is pinned to one specific year's database row (`Student` is unique per `(student_id, schoolyr)`), so changing the filter while viewing a student reloaded the exact same row. It now follows the filter to that same student's record for the selected year when one exists.
- Parent Details page listed a linked child once per school year they had a record in, instead of once, since bulk parent-student linking is created per year's `Student` row. "Linked Students" now shows each child exactly once, preferring their record for the active School Year filter.
- Graduation Status dashboard showed a flat `0 / 220` credits for every student because no `GraduationRequirement` subject-area rows existed in the database. Seeded a standard 8-row/220-credit default set (English, Algebra I, Mathematics, Science, Social Science, Physical Education, Visual/Performing Arts & World Language, Electives) and added the same seeding to `installation/seed_academic_data.py` so fresh installs aren't left with an empty requirements table.
- Cleaned up a residual 233-row `course_grade` inconsistency in `sample_files/2024-25/grades.csv` (stale grade-level tags left over from an earlier student grade-progression correction across the 3-year sample dataset).

## [2026.2.0] - 2026-09-19

### Added
- Mobile/tablet navigation now uses the same sidebar as desktop instead of a separate, incomplete mobile menu (the old one was missing Incidents, Interventions, Absences, and Student Grades links). The sidebar slides in from off-screen via the existing hamburger toggle.
- Hamburger menu icon morphs into an X while the mobile sidebar is open.
- Global filters (School Year, Site, Students, As of Date) are now a collapsible accordion on mobile/tablet, collapsed by default; still always expanded on desktop.
- Centered logo above the filters on mobile/tablet, since the sidebar's own logo is hidden below the desktop breakpoint there.
- Visible borders added to all buttons and input/select fields, with border colors meeting WCAG 1.4.11 non-text contrast (3:1 minimum).

### Changed
- Sidebar background changed to the brand navy color instead of white.
- Sidebar category headings ("Dashboards", "Academic", "Settings") switched to a dedicated `.navbar-heading` style so they're visible against the navy background.
- About modal redesigned with a circular icon badge, a version pill, and a separate copyright line; header title is visually hidden (icon-only close button), matching the reference design.
- Filters toggle and mobile menu toggle moved into a single row with matching alignment; filters toggle made smaller.
- Darkened the warning/accent color so white text on it meets the 4.5:1 contrast minimum (previously 3.64:1).
- Removed a stray `mx-3` class from the shared page header across all pages (had no visual effect; the layout already overrides it).

### Fixed
- "Add Subject Area" and other longer button labels no longer get clipped — the button now sizes to its content instead of a fixed width.
- Cancel button ("reset-button-box") no longer renders white text on a white background at rest.
- About modal's icon image no longer renders oversized inside its circular badge.

## [2026.1.2] - 2026-08-16
Added
About modal, opened by clicking the footer copyright notice, showing the app name, description, version, and copyright year.
Changed
Sidebar logo is now centered.
About modal's version number is now read from this changelog at runtime instead of being hardcoded in the template.

## [2026.1.1] - 2026-04-26

### Changed
- UI redesign: migrated stylesheet to a CSS custom-property design system (color palette, shadow scale, border-radius scale, spacing scale, transition tokens).
- Switched body font to Inter via Google Fonts for a modern, neutral appearance.
- Login page: increased "Sign In" heading size and weight; adjusted login panel layout to `flex-direction: column` with `align-items: stretch` for better vertical alignment.

## [2026.1.0] - 2026-04-12

### Added
- Production startup guards that raise `RuntimeError` on launch if `SECRET_KEY` or `RATELIMIT_STORAGE_URI` are misconfigured, preventing silent security issues.
- `ProxyFix` WSGI middleware so rate limiting and logging see the real client IP when the app runs behind Nginx or Apache.
- `_is_mail_configured()` guard in email utilities — all outbound email functions now silently skip sending if no SMTP credentials are saved in the database, preventing startup errors on fresh installs.
- `SQLALCHEMY_POOL_RECYCLE = 3600` to recycle MySQL connections before the server-side idle timeout (~8 h).
- `MAX_CONTENT_LENGTH = 16 MB` cap on request bodies to prevent denial-of-service via large file uploads.
- `PERMANENT_SESSION_LIFETIME = 8 hours` so sessions expire after inactivity.
- `testing` config entry in the config dictionary for use by the test suite.

### Changed
- Bulk data upload route renamed from `/upload-users` to `/bulk-data-upload` and page title updated to "Bulk Data Upload".
- Bulk upload log view simplified to a single unified log (previously split into user and site logs).
- All `Model.query.get()` calls replaced with `db.session.get()` (SQLAlchemy 2.0 style) throughout `main.py`.
- All `datetime.utcnow` references in models replaced with a timezone-aware `_utcnow()` helper to resolve deprecation warnings.
- FTP error handling: fixed variable shadowing bug in `error_perm` handler where `msg_lower` was assigned but the original `str(e)` was searched instead.
- Removed redundant `page_names` dict in `edit_ticket` — page name is now set directly.
- Production config guards moved from `ProductionConfig.__init__` into `create_app()` so they apply at runtime, not at import time.

### Fixed
- Suppressed Flask-Login's default "Please log in to access this page." flash message on login redirects by setting `login_manager.login_message = ""`.

### Dependencies
- Updated: `click` 8.3.1 → 8.3.2, `cryptography` 46.0.5 → 46.0.7, `flask` 3.1.2 → 3.1.3, `greenlet` 3.3.1 → 3.4.0, `python-dotenv` 1.2.1 → 1.2.2, `sqlalchemy` 2.0.46 → 2.0.49, `tzdata` 2025.3 → 2026.1, `werkzeug` 3.1.5 → 3.1.8, `wrapt` 2.1.1 → 2.1.2.

## [2026.0.0] - 2025-05-18

### Added
- First production release.
- User authentication with login/logout and temporary password flow.
- Models for users, roles, sites, tickets, notifications, and organizations.
- CRUD routes and forms for all models.
- Role-based access control (Admin, Specialist, Technician).
- Account lockout after repeated failed login attempts.
- Ticket system with attachments, comments, escalation, and email notifications.
- Bulk user and site import via CSV upload and FTP.
- FTP scheduling with configurable cron-style triggers.
- Email notification system for ticket events (created, updated, escalated, commented).
- Organization-level SMTP configuration stored in the database.
- Rate limiting on authentication endpoints.
- Security headers (CSP, X-Frame-Options, HSTS, etc.) applied to all responses.
- Base HTML templates and includes (nav, footer).
- Static files structure: CSS, JS, images, uploads.


## [2026.0.0] - 2025-04-27

### Added
 - update mobile resolution for dashboard
---