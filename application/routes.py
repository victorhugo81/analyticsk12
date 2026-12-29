from flask import Blueprint, render_template, redirect, url_for, request, flash, abort, current_app, send_from_directory, jsonify, session, make_response, g
from flask_limiter.util import get_remote_address
from flask_login import login_user, login_required, logout_user, current_user
from flask_paginate import Pagination, get_page_args
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from .models import User, Role, Site, Notification, Organization, BulkUploadLog, AuditLog, Student, Teacher, Course, Parent, Absence, Incident, Grade, student_course, GraduationRequirement, StudentSubjectCredits, Intervention, Assessment, RiskSnapshot, LetterTemplate, AttendanceLetter, SchoolCalendar
from .forms import LoginForm, UserForm, RoleForm, SiteForm, NotificationForm, OrganizationForm, EmailConfigForm, StudentForm, TeacherForm, CourseForm, ParentForm, GraduationRequirementForm, InterventionForm
from .utils import validate_password, validate_file_upload, encrypt_mail_password, decrypt_mail_password, hash_email, hash_ssid, make_ftp_client
from .email_utils import send_temp_password_email, send_password_updated_email
from main import db, login_manager, mail, limiter, scheduler
from flask_mail import Message
from datetime import datetime, timedelta, timezone
import time, os, re, csv, logging, secrets, ftplib, io, socket, ssl
from collections import defaultdict
from sqlalchemy.sql import func
from sqlalchemy import case, extract
from sqlalchemy.orm import joinedload

# Security-relevant events (auth failures, lockouts, forbidden-access attempts) — kept on
# its own logger name so these can be filtered/shipped separately from general app logs
# for incident-response visibility. Never logs passwords or password hashes.
security_logger = logging.getLogger('security')

# Create a Blueprint for organizing routes
# This allows for modular application structure and route organization
routes_blueprint = Blueprint('routes', __name__)

def _get_app_version():
    """Read the current version number from the top entry of CHANGELOG.md
    (e.g. '## [1.1.2] - 2026-08-16') so the About modal never drifts out of
    sync with a hardcoded template value."""
    try:
        changelog_path = os.path.join(current_app.root_path, 'CHANGELOG.md')
        with open(changelog_path, encoding='utf-8') as f:
            for line in f:
                m = re.match(r'##\s*\[(\d+\.\d+\.\d+)\]', line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return None


@routes_blueprint.app_context_processor
def inject_app_version():
    return dict(app_version=_get_app_version())


@routes_blueprint.app_context_processor
def inject_active_notifications():
    try:
        notifications = Notification.query.filter_by(msg_status='Active').all()
    except Exception:
        notifications = []
    return dict(active_notifications=notifications)


@routes_blueprint.app_context_processor
def inject_org():
    try:
        org = db.session.get(Organization, 1)
    except Exception:
        org = None
    return dict(org=org)


@routes_blueprint.app_context_processor
def inject_global_school_year():
    try:
        school_years = [r[0] for r in
                        db.session.query(Student.schoolyr)
                        .filter(Student.schoolyr.isnot(None), Student.schoolyr != '')
                        .distinct().order_by(Student.schoolyr.desc()).all()]
        global_sites         = Site.query.order_by(Site.site_name).all()
        active_schoolyr      = session.get('active_schoolyr', '')
        active_status_filter = session.get('active_status_filter', 'active')
        active_site_filter   = session.get('active_site_filter', '')
        active_snap_date     = session.get('active_snap_date', '')
        active_site = next(
            (s.site_name for s in global_sites if str(s.id) == active_site_filter),
            ''
        )
    except Exception:
        school_years, global_sites                          = [], []
        active_schoolyr, active_status_filter               = '', 'active'
        active_site_filter, active_snap_date, active_site   = '', '', ''
    return dict(global_school_years=school_years, global_sites=global_sites,
                active_schoolyr=active_schoolyr, active_status_filter=active_status_filter,
                active_site_filter=active_site_filter, active_snap_date=active_snap_date,
                active_site=active_site)


@routes_blueprint.before_request
def set_session_defaults():
    """Set first-visit session defaults before any route reads them."""
    if not current_user.is_authenticated:
        return
    if 'active_schoolyr' not in session:
        try:
            row = db.session.query(Student.schoolyr)\
                    .filter(Student.schoolyr.isnot(None), Student.schoolyr != '')\
                    .distinct().order_by(Student.schoolyr.desc()).first()
            session['active_schoolyr'] = row[0] if row else ''
        except Exception:
            session['active_schoolyr'] = ''
    # Only Admin/District Administrator may view "all schools" (blank filter) or
    # a site outside their assignment. Everyone else is pinned to one of their
    # allowed_site_ids on every request, regardless of what a stale/shared
    # session value holds — this is what every dashboard route's
    # `session.get('active_site_filter', '')` read ultimately relies on.
    if not current_user.has_all_site_access:
        allowed = {str(i) for i in current_user.allowed_site_ids}
        if session.get('active_site_filter', '') not in allowed:
            session['active_site_filter'] = str(current_user.site_id)


def _id_param(value):
    """A numeric id from the URL, or '' (no filter) if it isn't one. Postgres raises an
    error when an integer column is compared to a non-numeric string."""
    value = (value or '').strip()
    return value if value.isascii() and value.isdigit() else ''


def _ci_equals(column, value):
    """Case-insensitive equality. Postgres `=` is case-sensitive, so names people type
    (sites, roles, subjects) must be compared this way."""
    return func.lower(column) == (value or '').strip().lower()


_MAX_PER_PAGE = 100  # the largest "rows per page" option any list template offers


def _page_args(page_parameter='page', per_page_parameter='per_page'):
    """get_page_args() with per_page clamped to 1.._MAX_PER_PAGE and page >= 1.
    Unclamped, ?per_page=1000000 dumps a whole table (e.g. every student or parent
    at once) in one request."""
    page, per_page, _ = get_page_args(page_parameter=page_parameter, per_page_parameter=per_page_parameter)
    page = max(page or 1, 1)
    per_page = min(max(per_page or 10, 1), _MAX_PER_PAGE)
    return page, per_page, (page - 1) * per_page


def _default_schoolyr():
    """Fallback school year when the session has none (i.e. no Student rows exist yet):
    the Organization's configured current year, else the year implied by today's date
    (July onward = the year starting now). Replaces a hardcoded '2025-2026' that would
    have silently gone stale."""
    org = db.session.get(Organization, 1)
    if org and org.current_school_year:
        return org.current_school_year
    today = datetime.now().date()
    start = today.year if today.month >= 7 else today.year - 1
    return f'{start}-{start + 1}'


# The roles seeded by installation/seed_data.py that the app's permission checks are
# keyed on by name (User.is_admin etc.) — renaming or deleting one would silently
# change who has access. Compared by name, never by id (see CLAUDE.md).
_SYSTEM_ROLE_NAMES = {'admin', 'district administrator', 'school administrator', 'teacher', 'staff'}


def _is_system_role(role):
    return (role.role_name or '').strip().lower() in _SYSTEM_ROLE_NAMES


def _redirect_back():
    """Redirect to the referring page, but only if it's on this site.

    The global filter links bounce back to wherever the user came from; trusting
    request.referrer blindly made them an open redirect (a link on another site to
    /set_school_year would send the user straight back to that site). Only the
    referrer's path and query string are reused, never its host.
    """
    from urllib.parse import urlsplit
    ref = urlsplit(request.referrer or '')
    if ref.netloc == request.host and ref.scheme in ('http', 'https') \
            and ref.path.startswith('/') and not ref.path.startswith('//'):
        return redirect(ref.path + (f'?{ref.query}' if ref.query else ''))
    return redirect(url_for('routes.index'))


@routes_blueprint.route('/set_school_year')
@login_required
def set_school_year():
    yr = request.args.get('yr', '').strip()
    if not yr:
        # Fall back to the most recent available year
        row = db.session.query(Student.schoolyr)\
                .filter(Student.schoolyr.isnot(None), Student.schoolyr != '')\
                .distinct().order_by(Student.schoolyr.desc()).first()
        yr = row[0] if row else ''
    session['active_schoolyr'] = yr
    return _redirect_back()


@routes_blueprint.route('/set_site_filter')
@login_required
def set_site_filter():
    sf = request.args.get('sf', '').strip()
    if not current_user.has_all_site_access:
        allowed = {str(i) for i in current_user.allowed_site_ids}
        if sf not in allowed:
            sf = str(current_user.site_id)
    session['active_site_filter'] = _id_param(sf)
    return _redirect_back()


@routes_blueprint.route('/set_snap_date')
@login_required
def set_snap_date():
    session['active_snap_date'] = request.args.get('d', '').strip()
    return _redirect_back()


@routes_blueprint.route('/set_status_filter')
@login_required
def set_status_filter():
    sf = request.args.get('sf', 'active').strip()
    if sf not in ('active', 'inactive', 'all'):
        sf = 'active'
    session['active_status_filter'] = sf
    return _redirect_back()


# *****************************************************************
#-------------------- Core Setup -------------------------
# -------------- Do not change this section --------------
# *****************************************************************


# ****************** Force Password Change Enforcement *************
@routes_blueprint.before_request
def enforce_password_change():
    """Redirect users with a temporary password to the set-password page before they can do anything else."""
    if current_user.is_authenticated and getattr(current_user, 'must_change_password', False):
        allowed = {'routes.set_password', 'routes.logout', 'static'}
        if request.endpoint not in allowed:
            return redirect(url_for('routes.set_password'))



# ****************** Set Password (temp password flow) *************
@routes_blueprint.route('/set-password', methods=['GET', 'POST'])
@login_required
def set_password():
    org = db.session.get(Organization, 1)
    organization_name = org.organization_name if org else 'AssistITk12'

    if request.method == 'POST':
        new_password     = request.form.get('new_password', '').strip()
        confirm_password = request.form.get('confirm_password', '').strip()

        if not new_password or not confirm_password:
            flash('Both fields are required.', 'danger')
            return render_template('change_password.html', organization_name=organization_name)

        if new_password != confirm_password:
            flash('Passwords do not match.', 'danger')
            return render_template('change_password.html', organization_name=organization_name)

        is_valid, error_message = validate_password(new_password)
        if not is_valid:
            flash(error_message, 'danger')
            return render_template('change_password.html', organization_name=organization_name)

        current_user.password = generate_password_hash(new_password)
        current_user.must_change_password = False
        db.session.add(current_user)
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"set_password failed for user {current_user.id}: {e}", exc_info=True)
            flash('An error occurred while saving your password. Please try again.', 'danger')
            return render_template('change_password.html', organization_name=organization_name)
        # The new password changes User.get_id()'s fingerprint, which ends every
        # session for this user (see User.load_from_session_id) — re-issue this one.
        login_user(current_user._get_current_object())
        flash('Password updated successfully. Welcome!', 'success')
        return redirect(url_for('routes.index'))

    return render_template('change_password.html', organization_name=organization_name)



# ****************** Login Setup *******************************
@login_manager.user_loader
def load_user(user_id):
    """
    Flask-Login user loader callback.
    Loads a user from the database for session management.
    
    Args:
        user_id (str): The session id from User.get_id() ("<id>:<fingerprint>")

    Returns:
        User | None: the user, or None if the session is stale (see
        User.load_from_session_id) — which logs them out
    """
    return User.load_from_session_id(user_id)

# ****************** Admin *******************************
def is_admin():
    """
    Check if the current user has admin privileges.
    Abort with 403 Forbidden if the user is not an admin.

    Delegates to User.is_admin (compares by role NAME, not role_id) so this
    stays correct even if role ids are ever reseeded/reordered — see
    User.is_admin/is_tech_role in models.py for the single source of truth.
    """
    if not current_user.is_authenticated or not current_user.is_admin:
        abort(403)

def is_tech_role():
    """
    Check if the current user has a technical role.
    Abort with 403 Forbidden if the user is not in a tech role.

    Technical roles are District Administrator and School Administrator.
    Delegates to User.is_tech_role (name-based) for the same reason as
    is_admin() above.
    """
    if not current_user.is_authenticated or not current_user.is_tech_role:
        abort(403)

def require_site_access(site_id):
    """Abort 403 unless the current user has all-site access or is assigned to
    the given site.

    Detail pages (student/teacher/course/parent) look records up by numeric ID with no
    other scoping — without this, any authenticated user from any site could view any
    other site's records just by changing the ID in the URL. List pages already filter
    by the session's active-site selection; this is the same boundary enforced at the
    object level, which a URL can't bypass.
    """
    if current_user.has_all_site_access:
        return
    if site_id not in current_user.allowed_site_ids:
        abort(403)

def _clamp_site_filter(site_filter):
    """Only Admin/District Administrator may request another site's (or all
    sites' — blank) data via a site_filter URL param. Every other role is
    restricted to one of their allowed_site_ids, same rule the before_request
    hook enforces for the session-based filter — this covers the handful of
    list routes that read site_filter straight from the URL instead of session.
    """
    if current_user.has_all_site_access:
        return _id_param(site_filter)
    allowed = {str(i) for i in current_user.allowed_site_ids}
    return site_filter if site_filter in allowed else str(current_user.site_id)

def _teacher_student_ids():
    """Student-level scope for Teacher-role users.

    Returns None for every other role (no student-level restriction beyond sites). For a
    Teacher, returns the set of district student_ids enrolled (not dropped) in a course
    section they teach — matched through User.teacher_record (email blind index). A Teacher
    with no linked staff record gets an empty set: they see no students rather than all of
    them. Uses the business student_id (not Student.id) so a current student's prior-year
    records stay visible too. Cached per request on flask.g.
    """
    if not current_user.is_authenticated or not current_user.is_teacher:
        return None
    if 'teacher_student_ids' not in g:
        teacher = current_user.teacher_record
        ids = set()
        if teacher:
            ids = {r[0] for r in (
                db.session.query(Student.student_id)
                .join(student_course, student_course.c.student_id == Student.id)
                .join(Course, Course.id == student_course.c.course_id)
                .filter(Course.teacher_id == teacher.id, student_course.c.leave_date.is_(None))
                .distinct().all()
            )}
        g.teacher_student_ids = ids
    return g.teacher_student_ids


def _scope_students(query):
    """Narrow any query that involves Student to the current Teacher's own students
    (no-op for other roles). Use on every student-level list."""
    ids = _teacher_student_ids()
    if ids is None:
        return query
    return query.filter(Student.student_id.in_(ids)) if ids else query.filter(db.false())


def _student_visible(student):
    ids = _teacher_student_ids()
    return ids is None or student.student_id in ids


def require_student_access(student):
    """require_site_access() plus, for Teachers, the student must be one of their own."""
    require_site_access(student.site_id)
    if not _student_visible(student):
        abort(403)


def _teacher_ssid_keys():
    """For Teachers: (ssid_hashes, plaintext_ssids) of their students, for scoping Absence
    (keyed by ssid_hash) and Incident (keyed by plaintext sisid). None for other roles."""
    ids = _teacher_student_ids()
    if ids is None:
        return None
    if not ids:
        return set(), set()
    key = current_app.config['DATA_ENCRYPTION_KEY']
    rows = (Student.query.with_entities(Student.ssid_hash, Student.ssid_enc)
            .filter(Student.student_id.in_(ids)).all())
    hashes = {r.ssid_hash for r in rows if r.ssid_hash}
    plain = {decrypt_mail_password(r.ssid_enc, key) for r in rows if r.ssid_enc}
    plain.discard('')
    return hashes, plain


def _require_not_teacher():
    """Attendance letters and similar staff workflows aren't available to Teacher logins."""
    if current_user.is_teacher:
        abort(403)


@routes_blueprint.app_context_processor
def inject_teacher_link_status():
    """Lets base.html warn a Teacher-role user whose login isn't linked to a staff record
    (they see no students until staff.csv lists them under the same email)."""
    try:
        unlinked = bool(current_user.is_authenticated and current_user.is_teacher
                        and current_user.teacher_record is None)
    except Exception:
        unlinked = False
    return dict(teacher_unlinked=unlinked)


# ****************** Forbidden Error Page *******************************
@routes_blueprint.app_errorhandler(403)
def forbidden_error(error):
    """
    Custom 403 error handler for the application.
    Renders a custom error page when access is forbidden.
    
    Args:
        error: The error that triggered this handler
        
    Returns:
        tuple: Rendered error template and 403 status code
    """
    security_logger.warning(
        'Forbidden (403): path=%s user_id=%s ip=%s',
        request.path,
        current_user.id if current_user.is_authenticated else 'anonymous',
        request.remote_addr,
    )
    return render_template('error.html'), 403


# ****************** Server Error Page *******************************
@routes_blueprint.app_errorhandler(500)
def server_error(error):
    """
    Custom 500 error handler.

    With DEBUG off (the correct state for anything serving real traffic — see
    create_app()'s production guards in main.py), Flask already withholds the stack
    trace from the response by default; this handler exists so the page shown for an
    unhandled exception looks intentional rather than a bare framework default, matching
    the existing custom 403 page. Flask logs the underlying exception server-side before
    this handler runs, so nothing here needs to re-log it.
    """
    return render_template('server_error.html'), 500


# A fixed, valid scrypt hash checked when no user matches the submitted email — computed
# once at import time, not per-request. Without this, a nonexistent-email login attempt
# returns almost instantly (no hash to check) while an existing-email attempt takes the
# full scrypt verification time, letting an attacker enumerate valid accounts purely by
# response timing even though the error message itself is identical either way.
_DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_urlsafe(32))


# ****************** Login Page *******************************
@routes_blueprint.route('/login', methods=['GET', 'POST'])
@limiter.limit("5 per minute", key_func=get_remote_address)
def login():
    """
    Handle user login requests.

    GET: Display the login form
    POST: Process the login form submission

    Returns:
        Response: Rendered login template or redirect to index on successful login
    """
    # Fetch organization name for display on login page
    organization = db.session.get(Organization, 1)
    organization_name = organization.organization_name if organization else "AssistITk12"

    _MAX_ATTEMPTS = 5
    _LOCKOUT_MINUTES = 15

    form = LoginForm()
    if form.validate_on_submit():
        _key = current_app.config['BLIND_INDEX_KEY']
        user = User.query.filter_by(email_hash=hash_email(form.email.data, _key)).first()

        # Check lockout before verifying the password
        if user and user.locked_until and user.locked_until > datetime.now(timezone.utc).replace(tzinfo=None):
            remaining = int((user.locked_until - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds() // 60) + 1
            security_logger.warning(
                'Login attempt on locked account: user_id=%s ip=%s remaining_minutes=%d',
                user.id, request.remote_addr, remaining
            )
            flash(f'Account locked. Try again in {remaining} minute(s).', 'danger')
            return render_template('login.html', form=form, organization_name=organization_name)

        if not user:
            # No account matches — still run a hash comparison against a fixed dummy
            # hash so this branch takes roughly the same time as a real failed password
            # check below, rather than returning near-instantly. Its result is discarded;
            # this exists purely to equalize timing.
            check_password_hash(_DUMMY_PASSWORD_HASH, form.password.data)

        if user and check_password_hash(user.password, form.password.data):
            if user.status != 'Active':
                security_logger.warning(
                    'Login attempt on inactive account: user_id=%s ip=%s',
                    user.id, request.remote_addr
                )
                flash('Your account is inactive. Please contact your administrator.', 'danger')
            else:
                # Successful login — reset lockout counters
                user.failed_login_attempts = 0
                user.locked_until = None
                db.session.commit()
                session.clear()
                session.permanent = True  # enforce PERMANENT_SESSION_LIFETIME
                login_user(user)
                security_logger.info(
                    'Successful login: user_id=%s ip=%s', user.id, request.remote_addr
                )
                if user.must_change_password:
                    return redirect(url_for('routes.set_password'))
                return redirect(url_for('routes.index'))
        else:
            # Failed attempt — increment counter and lock if threshold reached
            if user:
                user.failed_login_attempts += 1
                if user.failed_login_attempts >= _MAX_ATTEMPTS:
                    user.locked_until = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=_LOCKOUT_MINUTES)
                    user.failed_login_attempts = 0
                    db.session.commit()
                    security_logger.warning(
                        'Account locked after %d failed attempts: user_id=%s ip=%s',
                        _MAX_ATTEMPTS, user.id, request.remote_addr
                    )
                    flash(f'Too many failed attempts. Account locked for {_LOCKOUT_MINUTES} minutes.', 'danger')
                    return render_template('login.html', form=form, organization_name=organization_name)
                db.session.commit()
                security_logger.info(
                    'Failed login (bad password): user_id=%s ip=%s attempt=%d/%d',
                    user.id, request.remote_addr, user.failed_login_attempts, _MAX_ATTEMPTS
                )
            else:
                security_logger.info(
                    'Failed login (no matching account): ip=%s', request.remote_addr
                )
            flash('Login failed. Please check your credentials.', 'danger')

    return render_template(
        'login.html',
        form=form,
        organization_name=organization_name
    )


# ****************** Logout *******************************
@routes_blueprint.route('/logout')
@login_required
def logout():
    """
    Log out the currently authenticated user.
    Redirects to the login page after logout.
    
    Returns:
        Response: Redirect to login page
    """
    logout_user()
    flash('You have been logged out.', 'info')
    return redirect(url_for('routes.login'))



# ****************** Update Organization Page *******************************
@routes_blueprint.route('/organization', methods=['GET', 'POST'])
@login_required
def organization():
    is_admin()
    """
    Display and process organization settings form.
    
    GET: Display the organization settings form
    POST: Process the form submission to update organization details
    
    Returns:
        Response: Rendered organization template or redirect on successful update
    """
    # Map URL paths to readable page names for navigation
    page_names = {'/organization': 'Data Integration'}
    # Get current path for navigation highlighting
    current_path = request.path
    # Get page name for display in UI
    current_page_name = page_names.get(current_path, 'Unknown Page')
    
    # Hardcoding organization_id to 1
    # NOTE: This assumes a single organization in the system
    organization_id = 1
    organization = Organization.query.get_or_404(organization_id)
    
    # Initialize form with current organization data
    form = OrganizationForm(obj=organization)

    # Initialize email config form (pre-populate from DB, but never show password)
    email_form = EmailConfigForm(obj=organization)
    email_form.mail_password.data = ''

    if form.validate_on_submit():
        # Check for duplicate organization names (excluding the current one)
        existing_organization = Organization.query.filter(
            Organization.organization_name == form.organization_name.data,
            Organization.id != organization.id
        ).first()

        if existing_organization:
            flash('An organization with that name already exists.', 'danger')
            return render_template('organization.html', form=form, email_form=email_form, organization=organization,
                                   past_years=_past_school_years())

        # Moving on to a new school year: keep the old year's dates for its attendance figures.
        old_year = organization.current_school_year
        old_dates = _saved_school_year(old_year) if old_year else None
        if old_dates and old_year < (form.current_school_year.data or ''):
            _save_school_calendar(old_year, *old_dates)

        # Update organization with form data
        organization.organization_name   = form.organization_name.data
        organization.current_school_year = form.current_school_year.data or None
        organization.first_school_day    = form.first_school_day.data or None
        organization.last_school_day     = form.last_school_day.data or None
        db.session.commit()  # Save changes to database

        flash('Organization updated successfully!', 'success')
        return redirect(url_for('routes.organization'))

    # For GET requests or invalid form submissions, display the form
    return render_template('organization.html',
                          form=form,
                          email_form=email_form,
                          organization=organization,
                          past_years=_past_school_years(),
                          current_path=current_path,
                          current_page_name=current_page_name)

# *****************************************************************
#-------------------- END Core Setup ---------------------
# -------------- Do not change this section --------------
# *****************************************************************


# ****************** Email Configuration *******************************
@routes_blueprint.route('/email-config', methods=['POST'])
@login_required
def email_config():
    """
    Save Flask-Mail SMTP configuration from the organization settings page.
    Updates the Organization record and immediately applies settings to the running app.
    """
    is_admin()
    organization = Organization.query.get_or_404(1)
    email_form = EmailConfigForm()

    if email_form.validate_on_submit():
        organization.mail_server = email_form.mail_server.data or None
        organization.mail_port = email_form.mail_port.data or None
        organization.mail_use_tls = email_form.mail_use_tls.data
        organization.mail_use_ssl = email_form.mail_use_ssl.data
        organization.mail_username = email_form.mail_username.data or None
        if email_form.mail_password.data:
            organization.mail_password = encrypt_mail_password(
                email_form.mail_password.data, current_app.config['DATA_ENCRYPTION_KEY']
            )
        organization.mail_default_sender = email_form.mail_default_sender.data or None
        db.session.commit()

        # Apply updated settings to the running Flask-Mail instance
        current_app.config['MAIL_SERVER'] = organization.mail_server or 'localhost'
        current_app.config['MAIL_PORT'] = organization.mail_port or 587
        current_app.config['MAIL_USE_TLS'] = bool(organization.mail_use_tls)
        current_app.config['MAIL_USE_SSL'] = bool(organization.mail_use_ssl)
        current_app.config['MAIL_USERNAME'] = organization.mail_username
        current_app.config['MAIL_PASSWORD'] = decrypt_mail_password(
            organization.mail_password or '', current_app.config['DATA_ENCRYPTION_KEY']
        )
        current_app.config['MAIL_DEFAULT_SENDER'] = organization.mail_default_sender
        mail.init_app(current_app)

        flash('Email settings updated successfully!', 'success')
    else:
        for field, errors in email_form.errors.items():
            for error in errors:
                flash(f'{field}: {error}', 'danger')

    return redirect(url_for('routes.organization'))


# ****************** Test Email *******************************
@routes_blueprint.route('/email-config/test', methods=['POST'])
@login_required
def test_email():
    """
    Send a test email to verify the current Flask-Mail configuration.
    Returns JSON with success/error details.
    """
    is_admin()
    recipient = request.form.get('test_recipient', '').strip()
    if not recipient:
        return jsonify({'success': False, 'message': 'Recipient email is required.'}), 400

    try:
        msg = Message(
            subject='Test Email – AssistITK12',
            recipients=[recipient],
            body=(
                'This is a test email sent from AssistITK12.\n\n'
                'Your email configuration is working correctly.\n\n'
                '— AssistITK12 System'
            )
        )
        mail.send(msg)
        current_app.logger.info(f"Test email sent to {recipient} by user {current_user.id}")
        return jsonify({'success': True, 'message': f'Test email sent to {recipient}.'})
    except Exception as e:
        current_app.logger.error(f"Test email failed: {type(e).__name__}: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


# *****************************************************************
#-------------------- Site Template Pages ---------------------
# *****************************************************************

# *********************************************************************
# ****************** Home Page *******************************
@routes_blueprint.route('/', methods=['GET', 'POST'])
@login_required
def index():
    org = db.session.get(Organization, 1)
    return render_template(
        'index.html',
        current_page_name='Site Home',
        org=org,
    )


# ****************** Past School Years *******************************
_SCHOOLYR_RE = re.compile(r'^(\d{4})-(\d{4})$')


def _save_school_calendar(schoolyr, first_day, last_day):
    """Add or replace the dates for one school year. The caller commits."""
    row = SchoolCalendar.query.filter_by(schoolyr=schoolyr).first()
    if row:
        row.first_day, row.last_day = first_day, last_day
    else:
        db.session.add(SchoolCalendar(schoolyr=schoolyr, first_day=first_day, last_day=last_day))


def _past_school_years():
    """Every school year before the current one that has students, absences or saved dates,
    newest first, with the range of its absence dates as a guide to when school was open."""
    absences = {yr: (first, last) for yr, first, last in
                db.session.query(Absence.school_yr, func.min(Absence.abs_date), func.max(Absence.abs_date))
                .group_by(Absence.school_yr)}
    saved = {c.schoolyr: c for c in SchoolCalendar.query}
    years = {yr for (yr,) in db.session.query(Student.schoolyr).distinct()} | set(absences) | set(saved)
    current = _default_schoolyr()
    return [{
        'schoolyr':  yr,
        'first_day': saved[yr].first_day.isoformat() if yr in saved else '',
        'last_day':  saved[yr].last_day.isoformat() if yr in saved else '',
        'absences':  absences.get(yr, (None, None)),
        'error':     '',
    } for yr in sorted((y for y in years if y and _SCHOOLYR_RE.match(y) and y < current), reverse=True)]


@routes_blueprint.route('/organization/school-dates', methods=['POST'])
@login_required
def school_dates():
    """Save the first and last day of school for past years. A year left blank goes back to
    the estimate. Nothing is saved if any year has a mistake."""
    is_admin()
    organization = Organization.query.get_or_404(1)
    years = _past_school_years()
    parsed = {}
    for row in years:
        yr = row['schoolyr']
        row['first_day'] = request.form.get(f'first_{yr}', '').strip()
        row['last_day']  = request.form.get(f'last_{yr}', '').strip()
        if not row['first_day'] and not row['last_day']:
            parsed[yr] = None
            continue
        start, end = (int(p) for p in yr.split('-'))
        try:
            first, last = (datetime.strptime(row[k], '%Y-%m-%d').date() for k in ('first_day', 'last_day'))
        except ValueError:
            row['error'] = 'Enter both dates, or leave both blank.'
            continue
        if not datetime(start, 7, 1).date() <= first < last <= datetime(end, 7, 31).date():
            row['error'] = f'Dates must run from the first to the last day, between July {start} and July {end}.'
            continue
        parsed[yr] = (first, last)

    if any(row['error'] for row in years):
        flash('No dates were saved. Fix the school years marked below.', 'danger')
        email_form = EmailConfigForm(formdata=None, obj=organization)
        email_form.mail_password.data = ''
        return render_template('organization.html', form=OrganizationForm(formdata=None, obj=organization),
                               email_form=email_form, organization=organization, past_years=years,
                               current_page_name='Data Integration')

    for yr, dates in parsed.items():
        if dates:
            _save_school_calendar(yr, *dates)
        else:
            SchoolCalendar.query.filter_by(schoolyr=yr).delete()
    db.session.commit()
    flash('Past school years updated.', 'success')
    return redirect(url_for('routes.organization') + '#past-years')


# ****************** Card Visibility *******************************
@routes_blueprint.route('/organization/card-visibility', methods=['POST'])
@login_required
def card_visibility():
    is_admin()
    org = Organization.query.get_or_404(1)
    cards = ['demographics', 'absenteeism', 'discipline', 'swd',
             'registration', 'enrollment', 'attendance_rates', 'early_warning', 'calpads', 'graduation',
             'el_progress', 'equity_gaps', 'assessments', 'lcap']
    for card in cards:
        setattr(org, f'show_{card}', f'show_{card}' in request.form)

    org.grad_auto_calculate_credits = 'grad_auto_calculate_credits' in request.form

    db.session.commit()
    flash('Dashboard card visibility updated.', 'success')
    return redirect(url_for('routes.organization') + '#dashboard-cards')


# ***************************************************************
# ****************** Profile Page *******************************
@routes_blueprint.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
        # Mapping paths to page names
    page_names = {'/profile': 'My Profile'}
    # Get the current path
    current_path = request.path
    # Get the corresponding page name or default to "Unknown Page"
    current_page_name = page_names.get(current_path, 'Unknown Page')
    if request.method == 'POST':
        current_password = request.form.get('current_password')
        password = request.form.get('password')
        confirm_password = request.form.get('confirm_password')
        # Verify current password first
        if not current_password or not check_password_hash(current_user.password, current_password):
            flash('Current password is incorrect.', 'danger')
            return render_template('profile.html', user=current_user, role=current_user.role,
                current_path=current_path, current_page_name=current_page_name)
        # Validate new passwords
        if not password or not confirm_password:
            flash('Both password fields are required.', 'danger')
        elif password != confirm_password:
            flash('Passwords do not match. Please try again.', 'danger')
        else:
            # Validate password complexity
            is_valid, error_message = validate_password(password)
            if not is_valid:
                flash(error_message, 'danger')
                return render_template('profile.html', user=current_user, role=current_user.role,
                    current_path=current_path, current_page_name=current_page_name)

            # Password is valid, proceed with update
            current_user.password = generate_password_hash(password)
            current_user.must_change_password = False
            try:
                db.session.commit()
                # Keep this session; every other session for this user is ended by
                # the password fingerprint change (see User.load_from_session_id).
                login_user(current_user._get_current_object())
                flash('Password updated successfully!', 'success')
            except Exception as e:
                db.session.rollback()
                current_app.logger.error(f"profile password update failed for user {current_user.id}: {e}", exc_info=True)
                flash('An error occurred while updating your password. Please try again.', 'danger')
            return redirect(url_for('routes.profile'))
    role = current_user.role  # Assuming current_user has a 'role' attribute
    return render_template('profile.html', user=current_user, role=role,
        current_path=current_path, 
        current_page_name=current_page_name
    )



# *********************************************************************
# ****************** Users Management Page ****************************
@routes_blueprint.route('/users', methods=['GET'])
@login_required
def users():
    page_names = {'/users': 'Manage Users'}
    current_path = request.path
    current_page_name = page_names.get(current_path, 'Unknown Page')
    
    # Ensure only admins and tech roles can access this route
    if not (current_user.is_admin or current_user.is_tech_role):
        abort(403)

    page, per_page, offset = _page_args()
    search = request.args.get('search', '').strip()
    site_filter = _id_param(request.args.get('site_filter', ''))
    role_filter = _id_param(request.args.get('role_filter', ''))
    query = User.query
    # Apply search filter
    if search:
        query = query.filter(
            db.or_(
                User.first_name.ilike(f"%{search}%"),
                User.last_name.ilike(f"%{search}%"),
            )
        )
    # Apply site filter
    if site_filter:
        query = query.filter(User.site_id == site_filter)
    # Apply role filter
    if role_filter:
        query = query.filter(User.role_id == role_filter)
    total = query.count()
    users = query.order_by(User.first_name.asc(), User.id).offset(offset).limit(per_page).all()
    # Fetch all sites and roles for the filter dropdowns
    sites = Site.query.order_by(Site.site_name.asc()).all()
    roles = Role.query.order_by(Role.role_name.asc()).all()
    pagination = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')
    return render_template(
        'users.html',
        users=users,
        pagination=pagination,
        per_page=per_page,
        total=total,
        current_path=current_path,
        current_page_name=current_page_name,
        sites=sites,
        roles=roles,
        search=search,
        site_filter=site_filter,
        role_filter=role_filter
    )


# ****************** Add User Page *******************************
@routes_blueprint.route('/add_user', methods=['GET', 'POST'])
@login_required
def add_user():
    is_admin()  # Ensure only admins can access this route
    # Mapping paths to page names
    page_names = {'/add_user': 'Add User'}
    current_path = request.path
    current_page_name = page_names.get(current_path, 'Unknown Page')

    form = UserForm()
    form.role_id.choices = [(role.id, role.role_name) for role in Role.query.all()]
    form.site_id.choices = [(site.id, site.site_name) for site in Site.query.all()]
    form.sites.choices = [(site.id, site.site_name) for site in Site.query.all()]
    if form.validate_on_submit():
        # Check if a user with the same email already exists
        _key = current_app.config['BLIND_INDEX_KEY']
        existing_user = User.query.filter_by(email_hash=hash_email(form.email.data, _key)).first()
        if existing_user:
            flash('A user with this email already exists. Please use a different email.', 'danger')
            return render_template('add_user.html', form=form)
        # Validate password complexity
        password = form.password.data
        is_valid, error_message = validate_password(password)
        if not is_valid:
            flash(error_message, 'danger')
            return render_template('add_user.html', form=form)
        # Proceed with creating the new user
        hashed_password = generate_password_hash(form.password.data)
        new_user = User(
            first_name=form.first_name.data,
            middle_name=form.middle_name.data,
            last_name=form.last_name.data,
            email=form.email.data,
            status=form.status.data,
            rm_num=form.rm_num.data,
            site_id=form.site_id.data,
            role_id=form.role_id.data,
            password=hashed_password
        )
        # Additional site assignments (e.g. a School Administrator covering
        # several campuses) — reachable only by Admin, since add_user() itself
        # is Admin-gated above.
        if form.sites.data:
            new_user.sites = Site.query.filter(Site.id.in_(form.sites.data)).all()
        db.session.add(new_user)
        db.session.commit()
        flash('User added successfully!', 'success')
        return redirect(url_for('routes.users'))
    return render_template('add_user.html', form=form,current_path=current_path,
        current_page_name=current_page_name)




# ****************** Edit User Page *******************************
# ****************** Send Temporary Password (AJAX) *******************************
@routes_blueprint.route('/send_temp_password/<int:user_id>', methods=['POST'])
@login_required
def send_temp_password(user_id):
    if not current_user.is_admin:
        return jsonify({'success': False, 'message': 'Permission denied'}), 403

    user = User.query.get_or_404(user_id)
    temp_password = secrets.token_urlsafe(12)

    try:
        send_temp_password_email(user, temp_password)
    except Exception:
        return jsonify({'success': False, 'message': 'Failed to send email. Check your SMTP configuration.'}), 500

    user.password = generate_password_hash(temp_password)
    user.must_change_password = True
    db.session.commit()

    return jsonify({'success': True, 'message': f'Temporary password sent to {user.email}'})



@routes_blueprint.route('/edit_user/<int:user_id>', methods=['GET', 'POST'])
@login_required
def edit_user(user_id):
    # Ensure only admins and tech roles can access this route
    if not (current_user.is_admin or current_user.is_tech_role):
        abort(403)
    user = User.query.get_or_404(user_id)
    form = UserForm(obj=user)
    # Populate dynamic choices for role_id and site_id
    form.role_id.choices = [(role.id, role.role_name) for role in Role.query.all()]
    form.site_id.choices = [(site.id, site.site_name) for site in Site.query.all()]
    form.sites.choices = [(site.id, site.site_name) for site in Site.query.all()]
    if request.method == 'GET':
        # SelectMultipleField.process_data expects raw ids, not Site objects —
        # obj=user above can't populate this from the `sites` relationship.
        form.sites.data = [s.id for s in user.sites]
    if not current_user.is_admin:
        # Non-Admins (District/School Administrator via is_tech_role) get a
        # read-only view — edit_user.html renders every field readonly/disabled
        # for them except "Additional Schools", which only a District
        # Administrator may change. Enforce exactly that server-side: trusting
        # the posted form here would let a School Administrator set their own
        # role_id to Admin, or change an Admin's email/password and take over
        # the account. CSRF is already validated globally by CSRFProtect.
        if request.method == 'POST':
            if not current_user.is_district_admin:
                abort(403)
            try:
                new_site_ids = {int(i) for i in request.form.getlist('sites')}
            except ValueError:
                abort(400)
            if new_site_ids != {s.id for s in user.sites}:
                user.sites = Site.query.filter(Site.id.in_(new_site_ids)).all() if new_site_ids else []
                db.session.commit()
                security_logger.info(
                    'User site assignments changed: user_id=%s by=%s sites=%s',
                    user.id, current_user.id, sorted(new_site_ids)
                )
                flash('User updated successfully!', 'success')
                return redirect(url_for('routes.users'))
            flash('No changes were made.', 'info')
        return render_template('edit_user.html', form=form, user=user)
    if form.validate_on_submit():
        # Check if a user with the same email already exists
        _key = current_app.config['BLIND_INDEX_KEY']
        existing_user = User.query.filter(
            User.email_hash == hash_email(form.email.data, _key),
            User.id != user.id
        ).first()
        if existing_user:
            flash('A user with this email already exists. Please use a different email.', 'danger')
            return render_template('edit_user.html', form=form, user=user)
        # Track changes to avoid unnecessary updates
        changes_made = False
        # Update user details only if there are changes
        if user.first_name != form.first_name.data:
            user.first_name = form.first_name.data
            changes_made = True
        if user.middle_name != form.middle_name.data:
            user.middle_name = form.middle_name.data
            changes_made = True
        if user.last_name != form.last_name.data:
            user.last_name = form.last_name.data
            changes_made = True
        if user.email != form.email.data:
            user.email = form.email.data
            changes_made = True
        if user.status != form.status.data:
            user.status = form.status.data
            changes_made = True
        if user.rm_num != form.rm_num.data:
            user.rm_num = form.rm_num.data
            changes_made = True
        if user.site_id != form.site_id.data:
            user.site_id = form.site_id.data
            changes_made = True
        if user.role_id != form.role_id.data:
            user.role_id = form.role_id.data
            changes_made = True
        # Only Admins reach this point (non-Admins are handled above).
        new_site_ids = set(form.sites.data or [])
        current_site_ids = {s.id for s in user.sites}
        if new_site_ids != current_site_ids:
            user.sites = Site.query.filter(Site.id.in_(new_site_ids)).all() if new_site_ids else []
            changes_made = True
        # Validate and update password only if provided
        password_changed = False
        if form.password.data:
            password = form.password.data
            is_valid, error_message = validate_password(password)
            if not is_valid:
                flash(error_message, 'danger')
                return render_template('edit_user.html', form=form, user=user)
            user.password = generate_password_hash(password)
            user.must_change_password = False
            changes_made = True
            password_changed = True
        # Commit changes only if any were made
        if changes_made:
            db.session.commit()
            if password_changed and user.id == current_user.id:
                # An Admin resetting their own password here keeps this session.
                login_user(user)
            if password_changed:
                send_password_updated_email(user)
            flash('User updated successfully!', 'success')
            return redirect(url_for('routes.users'))
        else:
            flash('No changes were made.', 'info')
    return render_template('edit_user.html', form=form, user=user)



# ****************** Delete User Page *******************************
@routes_blueprint.route('/delete_user/<int:user_id>', methods=['POST'])
@login_required
def delete_user(user_id):
    is_admin()  # Ensure only admins can access this route
    user = User.query.get_or_404(user_id)
    db.session.delete(user)
    db.session.commit()
    flash('User deleted successfully!', 'warning')
    return redirect(url_for('routes.users'))


# ****************** Unlock User Account (Admin) *******************************
@routes_blueprint.route('/unlock_user/<int:user_id>', methods=['POST'])
@login_required
def unlock_user(user_id):
    is_admin()  # Ensure only admins can access this route
    user = User.query.get_or_404(user_id)
    user.failed_login_attempts = 0
    user.locked_until = None
    db.session.commit()
    security_logger.info(
        'Account unlocked by admin: user_id=%s admin_id=%s ip=%s',
        user.id, current_user.id, request.remote_addr
    )
    flash(f'Account for {user.first_name} {user.last_name} has been unlocked.', 'success')
    return redirect(url_for('routes.users'))



SITE_REQUIRED = ['site_name', 'site_acronyms', 'site_cds', 'site_code', 'site_address', 'site_type']
DEMOGRAPHICS_REQUIRED = ['stu_id', 'site_id', 'grade', 'schoolyr']

_MAX_ROW_ERRORS_SHOWN = 20


def _row_missing_field_errors(rows, required_fields, start=2):
    """Return a 'Row N: missing ...' string for every row missing one of required_fields."""
    errors = []
    for i, row in enumerate(rows, start=start):
        missing = [f for f in required_fields if not row.get(f, '').strip()]
        if missing:
            errors.append(f"Row {i}: missing {', '.join(missing)}")
    return errors


def _raise_if_row_errors(errors, total_rows):
    if not errors:
        return
    shown = errors[:_MAX_ROW_ERRORS_SHOWN]
    msg = '; '.join(shown)
    if len(errors) > _MAX_ROW_ERRORS_SHOWN:
        msg += f'; ... and {len(errors) - _MAX_ROW_ERRORS_SHOWN} more'
    raise ValueError(f'{len(errors)} of {total_rows} rows have problems: {msg}')


def _format_skip_summary(label, row_numbers):
    """Build a 'N skipped: label (e.g. rows ...)' string, or None if row_numbers is empty."""
    if not row_numbers:
        return None
    shown = row_numbers[:_MAX_ROW_ERRORS_SHOWN]
    text = f"{len(row_numbers)} skipped: {label} (e.g. rows {', '.join(map(str, shown))}"
    if len(row_numbers) > _MAX_ROW_ERRORS_SHOWN:
        text += f', +{len(row_numbers) - _MAX_ROW_ERRORS_SHOWN} more'
    text += ')'
    return text


def _parse_date(s):
    if not s or not s.strip():
        return None
    s = s.strip()
    for fmt in ('%m/%d/%y', '%m/%d/%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _saved_school_year(schoolyr):
    """(first_day, last_day) entered in Data Integration for `schoolyr`, or None. The current
    year's dates are on Organization, past years' in SchoolCalendar (read once per request)."""
    org = db.session.get(Organization, 1)
    if (org and org.current_school_year == schoolyr
            and org.first_school_day and org.last_school_day
            and org.first_school_day < org.last_school_day):
        return org.first_school_day, org.last_school_day
    if 'school_calendars' not in g:
        g.school_calendars = {c.schoolyr: (c.first_day, c.last_day) for c in SchoolCalendar.query}
    return g.school_calendars.get(schoolyr)


def _school_year_bounds(start_year):
    """(first_day, last_day) of the school year starting in `start_year`: the dates entered in
    Data Integration, else an estimate of Aug 25 to Jun 10."""
    return (_saved_school_year(f'{start_year}-{start_year + 1}')
            or (datetime(start_year, 8, 25).date(), datetime(start_year + 1, 6, 10).date()))


_YEAR_END_EXIT_WINDOW = timedelta(days=30)


def _enrollment_dates(schoolyr, on_date=None):
    """(entered_by, still_there_on) for counting who was enrolled in `schoolyr` on `on_date`
    (default today). A date after the year ended means the end of that year. Many student
    information systems give every student an exit date when the year closes, so for a finished
    year, exits in the last 30 days count as year-end exits, not as students who left."""
    on_date = on_date or datetime.now().date()
    try:
        last_day = _school_year_bounds(int((schoolyr or '').split('-')[0]))[1]
    except ValueError:
        return on_date, on_date
    if on_date <= last_day:
        return on_date, on_date
    return last_day, last_day - _YEAR_END_EXIT_WINDOW


def _enrolled_in_year(schoolyr, on_date=None):
    """Filter conditions for students enrolled in `schoolyr` (see _enrollment_dates). Doesn't
    filter on Student.schoolyr itself."""
    entered_by, still_there_on = _enrollment_dates(schoolyr, on_date)
    return (db.or_(Student.enter_date.is_(None), Student.enter_date <= entered_by),
            db.or_(Student.exit_date.is_(None),  Student.exit_date  >= still_there_on))


def _filter_by_status(query, status, schoolyr, on_date=None):
    """Apply the Students filter (active / inactive / all) for the selected school year."""
    if status == 'active':
        return query.filter(*_enrolled_in_year(schoolyr, on_date))
    if status == 'inactive':
        return query.filter(Student.exit_date.isnot(None),
                            Student.exit_date < _enrollment_dates(schoolyr, on_date)[1])
    return query


@routes_blueprint.app_template_global()
def student_status(student):
    """Active/Inactive for a student's year row, by the same rule as _filter_by_status().
    Student.status compares with today only, so it calls finished years Inactive."""
    entered_by, still_there_on = _enrollment_dates(student.schoolyr)
    active = ((student.enter_date is None or student.enter_date <= entered_by)
              and (student.exit_date is None or student.exit_date >= still_there_on))
    return 'Active' if active else 'Inactive'


def _count_weekdays(start, end):
    """Number of Mon-Fri weekdays in [start, end] inclusive — closed-form instead of iterating
    one day at a time, which showed up as a real cost once this ran per-student across an entire
    school year for thousands of students (attendance/absenteeism rate calculations)."""
    if start > end:
        return 0
    days = (end - start).days + 1
    full_weeks, remainder = divmod(days, 7)
    count = full_weeks * 5
    w = start.weekday()
    for _ in range(remainder):
        if w < 5:
            count += 1
        w = (w + 1) % 7
    return count


_VALID_ETHNICITY = {'100','200','300','400','500','600','700','800','900'}

def _parse_ethnicity(s):
    """Return a valid CALPADS ethnicity code or None."""
    if not s or not s.strip():
        return None
    s = s.strip()
    return s if s in _VALID_ETHNICITY else None


def _parse_gradyr(s):
    """Return a 4-digit graduation year string, handling dates like '7/25/05' or plain years like '2025'."""
    if not s or not s.strip():
        return None
    s = s.strip()
    if len(s) == 4 and s.isdigit():
        return s
    parsed = _parse_date(s)
    if parsed:
        return str(parsed.year)
    # Last resort: grab the first 4-digit sequence
    import re as _re
    m = _re.search(r'\b(\d{4})\b', s)
    return m.group(1) if m else None


def _normalize_siteid(raw):
    """Strip non-digit characters so siteid and site_cds can be compared regardless of separators."""
    return re.sub(r'[^0-9]', '', (raw or '').strip())


def _process_student_rows(rows):
    """Upsert students from demographics CSV rows. Returns (added, updated, skipped)."""
    added = updated = skipped = 0

    # Use org's current_school_year as default when rows omit schoolyr
    org = db.session.get(Organization, 1)
    org_school_year = org.current_school_year if org else None

    # Fill missing schoolyr from org setting before required-field check
    for row in rows:
        if not row.get('schoolyr', '').strip() and org_school_year:
            row['schoolyr'] = org_school_year
    _raise_if_row_errors(_row_missing_field_errors(rows, DEMOGRAPHICS_REQUIRED), len(rows))

    # Build site_cds cache keyed by digits-only CDS string
    raw_siteids = {_normalize_siteid(row['site_id']) for row in rows if row.get('site_id')}
    all_sites   = Site.query.all()
    site_cache  = {_normalize_siteid(s.site_cds): s.id for s in all_sites if s.site_cds}
    missing_sites = [sid for sid in raw_siteids if sid not in site_cache]
    if missing_sites:
        raise ValueError(f"Site CDS code(s) not found in the system: {', '.join(missing_sites)}")

    # Pre-fetch existing students by (student_id, schoolyr) for efficient upsert
    stuids = [row['stu_id'].strip() for row in rows if row.get('stu_id')]
    existing_by_pair = Student.query.filter(Student.student_id.in_(stuids)).all()
    existing_map = {(s.student_id, s.schoolyr): s for s in existing_by_pair}

    FRM_MAP = {'0': None, '': None, '1': 'F', '2': 'R', '3': 'P'}

    for row in rows:
        stuid   = row.get('stu_id', '').strip()
        siteid  = _normalize_siteid(row.get('site_id', ''))
        if not stuid or siteid not in site_cache:
            skipped += 1
            continue

        site_id = site_cache[siteid]

        frm_raw    = row.get('frmcode', '0').strip()
        frm_code   = FRM_MAP.get(frm_raw, frm_raw or None)
        dis_raw    = row.get('disability', '0').strip()
        disability = None if dis_raw in ('0', '') else dis_raw
        dwell_raw  = row.get('dwelling_type', '0').strip()
        dwelling   = None if dwell_raw in ('0', '') else 'U'
        migrant    = row.get('migrant', 'N').strip().upper() == 'Y'
        foster     = row.get('foster', 'N').strip().upper() == 'Y'
        sed504     = row.get('code_504', '0').strip() not in ('0', '')

        schoolyr = row.get('schoolyr', '').strip() or None
        key = (stuid, schoolyr)
        csv_first  = row.get('first_name',  '').strip()
        csv_middle = row.get('middle_name', '').strip()
        csv_last   = row.get('last_name',   '').strip()
        csv_email  = row.get('email',       '').strip()

        existing = existing_map.get(key)
        if existing:
            existing.ssid           = row.get('ssid', '').strip() or None
            if csv_first:
                existing.first_name = csv_first
            if csv_middle:
                existing.middle_name = csv_middle
            if csv_last:
                existing.last_name = csv_last
            if csv_email:
                existing.email = csv_email
            existing.grade          = row.get('grade', '').strip()
            existing.gender         = row.get('gender', '').strip() or None
            existing.date_of_birth  = _parse_date(row.get('birth_date'))
            existing.gradyr         = _parse_gradyr(row.get('gradyr', ''))
            existing.ethnicity      = _parse_ethnicity(row.get('race', ''))
            existing.frm_code       = frm_code
            existing.english_status = row.get('english_status', '').strip().upper() or None
            existing.enter_date     = _parse_date(row.get('entry_date'))
            existing.exit_date      = _parse_date(row.get('exit_date'))
            existing.disability     = disability
            existing.dwelling       = dwelling
            existing.migrant        = migrant
            existing.foster         = foster
            existing.sed504         = sed504
            existing.site_id        = site_id
            updated += 1
        else:
            new_stu = Student(
                student_id    = stuid,
                ssid          = row.get('ssid', '').strip() or None,
                first_name    = csv_first,
                middle_name   = csv_middle or None,
                last_name     = csv_last,
                email         = csv_email or None,
                grade         = row.get('grade', '').strip(),
                gender        = row.get('gender', '').strip() or None,
                date_of_birth = _parse_date(row.get('birth_date')),
                gradyr        = _parse_gradyr(row.get('gradyr', '')),
                ethnicity     = _parse_ethnicity(row.get('race', '')),
                frm_code      = frm_code,
                english_status= row.get('english_status', '').strip().upper() or None,
                enter_date    = _parse_date(row.get('entry_date')),
                exit_date     = _parse_date(row.get('exit_date')),
                disability    = disability,
                dwelling      = dwelling,
                migrant       = migrant,
                foster        = foster,
                sed504        = sed504,
                schoolyr      = schoolyr,
                site_id       = site_id,
            )
            db.session.add(new_stu)
            existing_map[key] = new_stu
            added += 1

    return added, updated, skipped

def _normalize_cds(raw):
    """Convert Excel scientific-notation CDS codes (e.g. '1.23457E+13') to integer strings."""
    raw = raw.strip()
    try:
        return str(int(float(raw)))
    except (ValueError, OverflowError):
        return raw


def _process_sites_rows(rows):
    """Upsert sites from a list of CSV dicts. Returns (added, updated). Raises ValueError on bad data."""
    added = updated = 0

    # sites.csv uses 'site_id' as the header for the CDS-style code
    for row in rows:
        if not row.get('site_cds', '').strip() and row.get('site_id', '').strip():
            row['site_cds'] = row['site_id']

    # Validate all rows first (no DB interaction)
    _raise_if_row_errors(_row_missing_field_errors(rows, SITE_REQUIRED), len(rows))

    # Pre-fetch all matching sites in one query to avoid mid-loop auto-flush
    # (matched case-insensitively, so a change of case in the file can't add a duplicate school)
    names = [row['site_name'].strip().lower() for row in rows]
    site_cache = {s.site_name.lower(): s for s in
                  Site.query.filter(func.lower(Site.site_name).in_(names)).all()}

    for row in rows:
        name = row['site_name'].strip()
        cds  = _normalize_cds(row['site_cds'])
        principal_first = row.get('prnfirstn', '').strip() or None
        principal_last  = row.get('prnlastn', '').strip() or None
        principal_email = row.get('email', '').strip() or None
        principal_phone = row.get('phone', '').strip() or None
        city  = row.get('sitecity', '').strip() or None
        state = row.get('sitestate', '').strip() or None
        zip_  = row.get('sitezip', '').strip() or None
        site = site_cache.get(name.lower())
        if site:
            site.site_acronyms         = row['site_acronyms'].strip()
            site.site_cds              = cds
            site.site_code             = row['site_code'].strip()
            site.site_address          = row['site_address'].strip()
            site.site_type             = row['site_type'].strip()
            site.site_city             = city
            site.site_state            = state
            site.site_zip              = zip_
            site.principal_first_name  = principal_first
            site.principal_last_name   = principal_last
            site.principal_email       = principal_email
            site.principal_phone       = principal_phone
            updated += 1
        else:
            new_site = Site(
                site_name             = name,
                site_acronyms         = row['site_acronyms'].strip(),
                site_cds              = cds,
                site_code             = row['site_code'].strip(),
                site_address          = row['site_address'].strip(),
                site_type             = row['site_type'].strip(),
                site_city             = city,
                site_state            = state,
                site_zip              = zip_,
                principal_first_name  = principal_first,
                principal_last_name   = principal_last,
                principal_email       = principal_email,
                principal_phone       = principal_phone,
            )
            db.session.add(new_site)
            site_cache[name.lower()] = new_site  # prevent duplicate inserts if name appears twice in CSV
            added += 1
    return added, updated


STAFF_REQUIRED = ['site_id', 'employee_id', 'first_name', 'last_name']


def _process_staff_rows(rows):
    """Upsert teachers from staff.csv rows. Returns (added, updated). Raises ValueError on bad data."""
    added = updated = 0

    _raise_if_row_errors(_row_missing_field_errors(rows, STAFF_REQUIRED), len(rows))

    # Build site_cds cache keyed by digits-only CDS string
    raw_siteids = {_normalize_siteid(row['site_id']) for row in rows if row.get('site_id')}
    all_sites   = Site.query.all()
    site_cache  = {_normalize_siteid(s.site_cds): s.id for s in all_sites if s.site_cds}
    missing_sites = [sid for sid in raw_siteids if sid not in site_cache]
    if missing_sites:
        raise ValueError(f"Site CDS code(s) not found in the system: {', '.join(missing_sites)}")

    # Pre-fetch existing teachers by employee_id for efficient upsert
    employee_ids = [row['employee_id'].strip() for row in rows]
    existing_map = {t.employee_id: t for t in Teacher.query.filter(Teacher.employee_id.in_(employee_ids)).all()}

    for row in rows:
        employee_id = row['employee_id'].strip()
        site_id     = site_cache[_normalize_siteid(row['site_id'])]
        first_name  = row['first_name'].strip()
        middle_name = row.get('middle_name', '').strip() or None
        last_name   = row['last_name'].strip()
        email       = row.get('email', '').strip() or None

        existing = existing_map.get(employee_id)
        if existing:
            existing.first_name  = first_name
            existing.middle_name = middle_name
            existing.last_name   = last_name
            existing.email       = email
            existing.site_id     = site_id
            updated += 1
        else:
            new_teacher = Teacher(
                employee_id = employee_id,
                first_name  = first_name,
                middle_name = middle_name,
                last_name   = last_name,
                email       = email,
                site_id     = site_id,
            )
            db.session.add(new_teacher)
            existing_map[employee_id] = new_teacher  # prevent duplicate inserts if employee_id repeats in CSV
            added += 1
    return added, updated


def _parse_int(raw):
    try:
        return int(str(raw).strip())
    except (ValueError, TypeError):
        return None


def _parse_float(raw):
    try:
        return float(str(raw).strip())
    except (ValueError, TypeError):
        return None


COURSES_REQUIRED = ['site_id', 'course_name', 'section_id']


def _course_site_cache():
    all_sites = Site.query.all()
    return {_normalize_siteid(s.site_cds): s.id for s in all_sites if s.site_cds}


def _existing_course_cache(rows, site_cache):
    keys = set()
    for row in rows:
        site_id = site_cache.get(_normalize_siteid(row.get('site_id', '')))
        section_id = row.get('section_id', '').strip()
        if site_id and section_id:
            keys.add((site_id, section_id))
    if not keys:
        return {}
    site_ids = {k[0] for k in keys}
    existing = Course.query.filter(Course.site_id.in_(site_ids), Course.section_id.isnot(None)).all()
    return {(c.site_id, c.section_id): c for c in existing}


def _process_courses_rows(rows):
    """Upsert course sections from courses.csv rows. Returns (added, updated). Raises ValueError on bad data."""
    added = updated = 0

    _raise_if_row_errors(_row_missing_field_errors(rows, COURSES_REQUIRED), len(rows))

    site_cache = _course_site_cache()
    raw_siteids = {_normalize_siteid(row['site_id']) for row in rows if row.get('site_id')}
    missing_sites = [sid for sid in raw_siteids if sid not in site_cache]
    if missing_sites:
        raise ValueError(f"Site CDS code(s) not found in the system: {', '.join(missing_sites)}")

    course_cache = _existing_course_cache(rows, site_cache)

    for row in rows:
        site_id    = site_cache[_normalize_siteid(row['site_id'])]
        section_id = row['section_id'].strip()
        key = (site_id, section_id)

        existing = course_cache.get(key)
        if existing:
            existing.course_name       = row['course_name'].strip()
            existing.course_catalog_id = row.get('course_id', '').strip() or None
            existing.college_dept      = row.get('college_dept', '').strip() or None
            existing.department        = row.get('deptartment', '').strip() or None
            existing.credits           = _parse_int(row.get('credits'))
            existing.max_students      = _parse_int(row.get('max_students'))
            existing.grade_level       = row.get('grade_level', '').strip() or existing.grade_level
            updated += 1
        else:
            new_course = Course(
                course_name       = row['course_name'].strip(),
                section_id        = section_id,
                course_catalog_id = row.get('course_id', '').strip() or None,
                college_dept      = row.get('college_dept', '').strip() or None,
                department        = row.get('deptartment', '').strip() or None,
                credits           = _parse_int(row.get('credits')),
                max_students      = _parse_int(row.get('max_students')),
                grade_level       = row.get('grade_level', '').strip() or None,
                site_id           = site_id,
            )
            db.session.add(new_course)
            course_cache[key] = new_course  # prevent duplicate inserts if section_id repeats in CSV
            added += 1
    return added, updated


MASTER_SCHEDULE_REQUIRED = ['site_id', 'section_id', 'course_name']


def _process_master_schedule_rows(rows):
    """Upsert course sections from master_schedule.csv rows. Returns (added, updated). Raises ValueError on bad data."""
    added = updated = 0

    _raise_if_row_errors(_row_missing_field_errors(rows, MASTER_SCHEDULE_REQUIRED), len(rows))

    site_cache = _course_site_cache()
    raw_siteids = {_normalize_siteid(row['site_id']) for row in rows if row.get('site_id')}
    missing_sites = [sid for sid in raw_siteids if sid not in site_cache]
    if missing_sites:
        raise ValueError(f"Site CDS code(s) not found in the system: {', '.join(missing_sites)}")

    staff_ids = {row['staff_id'].strip() for row in rows if row.get('staff_id', '').strip()}
    teacher_cache = {t.employee_id: t.id for t in Teacher.query.filter(Teacher.employee_id.in_(staff_ids)).all()}
    missing_staff = [sid for sid in staff_ids if sid not in teacher_cache]
    if missing_staff:
        raise ValueError(f"Staff employee ID(s) not found in the system: {', '.join(missing_staff)}")

    course_cache = _existing_course_cache(rows, site_cache)

    for row in rows:
        site_id    = site_cache[_normalize_siteid(row['site_id'])]
        section_id = row['section_id'].strip()
        key = (site_id, section_id)
        staff_id = row.get('staff_id', '').strip()
        teacher_id = teacher_cache.get(staff_id)

        existing = course_cache.get(key)
        if existing:
            existing.course_name = row['course_name'].strip()
            existing.period      = row.get('period', '').strip() or None
            existing.term_code   = row.get('term_code', '').strip() or None
            existing.grade_level = row.get('grade_level', '').strip() or existing.grade_level
            if teacher_id:
                existing.teacher_id = teacher_id
            updated += 1
        else:
            new_course = Course(
                course_name = row['course_name'].strip(),
                section_id  = section_id,
                period      = row.get('period', '').strip() or None,
                term_code   = row.get('term_code', '').strip() or None,
                grade_level = row.get('grade_level', '').strip() or None,
                teacher_id  = teacher_id,
                site_id     = site_id,
            )
            db.session.add(new_course)
            course_cache[key] = new_course  # prevent duplicate inserts if section_id repeats in CSV
            added += 1
    return added, updated


STUDENT_SCHEDULE_REQUIRED = ['stu_id', 'section_id', 'schoolyr']


def _process_student_schedule_rows(rows):
    """Enroll/drop students in course sections from students_schedule.csv rows.

    The section's site is taken from the row's own `site_id` column (CDS code,
    same matching as courses.csv/master_schedule.csv) when present; otherwise it
    falls back to the matched student's own site (looked up by stu_id + schoolyr).
    The explicit column is needed because section_id is not unique across sites —
    a student can be scheduled into a section hosted at a different site (e.g. a
    cyber/independent-study program) than their demographics.csv site.

    A drop sets `leave_date` on the existing enrollment row rather than deleting
    it, so course history survives (visible via Student.courses / Course.students).
    Student.active_courses / Course.active_students expose only rows still open
    (leave_date IS NULL) for enrollment-count purposes elsewhere in the app.

    Returns (enrolled, dropped, skipped_no_student, skipped_no_course), where the
    last two are lists of 1-indexed row numbers. Raises ValueError on bad data.
    """
    enrolled = dropped = 0
    skipped_no_student = []
    skipped_no_course = []

    _raise_if_row_errors(_row_missing_field_errors(rows, STUDENT_SCHEDULE_REQUIRED), len(rows))

    stu_ids = {row['stu_id'].strip() for row in rows if row.get('stu_id')}
    schoolyrs = {row['schoolyr'].strip() for row in rows if row.get('schoolyr')}
    students = Student.query.filter(Student.student_id.in_(stu_ids), Student.schoolyr.in_(schoolyrs)).all()
    student_cache = {(s.student_id, s.schoolyr): s for s in students}

    site_cache = _course_site_cache()
    raw_siteids = {_normalize_siteid(row['site_id']) for row in rows if row.get('site_id', '').strip()}
    missing_sites = [sid for sid in raw_siteids if sid not in site_cache]
    if missing_sites:
        raise ValueError(f"Site CDS code(s) not found in the system: {', '.join(missing_sites)}")

    site_ids = {s.site_id for s in students} | {site_cache[sid] for sid in raw_siteids}
    courses = (Course.query.filter(Course.site_id.in_(site_ids), Course.section_id.isnot(None)).all()
               if site_ids else [])
    course_cache = {(c.site_id, c.section_id): c for c in courses}

    student_ids = {s.id for s in students}
    course_ids  = {c.id for c in courses}
    existing_active = {}
    if student_ids and course_ids:
        existing_rows = db.session.execute(
            student_course.select().where(
                student_course.c.student_id.in_(student_ids),
                student_course.c.course_id.in_(course_ids),
            )
        ).all()
        existing_active = {(r.student_id, r.course_id): (r.leave_date is None) for r in existing_rows}

    for i, row in enumerate(rows, start=2):
        section_id = row['section_id'].strip()
        stu_id     = row['stu_id'].strip()
        schoolyr   = row['schoolyr'].strip()
        leave_date_str = row.get('leave_date', '').strip()
        row_site   = row.get('site_id', '').strip()

        student = student_cache.get((stu_id, schoolyr))
        if not student:
            skipped_no_student.append(i)
            continue

        target_site_id = site_cache[_normalize_siteid(row_site)] if row_site else student.site_id
        course = course_cache.get((target_site_id, section_id))
        if not course:
            skipped_no_course.append(i)
            continue

        key = (student.id, course.id)
        is_active  = existing_active.get(key)
        start_date = _parse_date(row.get('start_date'))
        leave_date = _parse_date(leave_date_str) if leave_date_str else None

        if leave_date:
            if is_active:
                db.session.execute(
                    student_course.update()
                    .where(student_course.c.student_id == student.id, student_course.c.course_id == course.id)
                    .values(leave_date=leave_date)
                )
                existing_active[key] = False
                dropped += 1
            elif is_active is None:
                # Row was never seen as active before (e.g. the student enrolled
                # and left before any prior upload) — still record it as history
                # instead of silently dropping it, so it shows up (as Inactive)
                # on the student's course list.
                db.session.execute(
                    student_course.insert().values(
                        student_id=student.id, course_id=course.id,
                        start_date=start_date, leave_date=leave_date,
                    )
                )
                existing_active[key] = False
        else:
            if is_active is None:
                db.session.execute(
                    student_course.insert().values(
                        student_id=student.id, course_id=course.id,
                        start_date=start_date, leave_date=None,
                    )
                )
                existing_active[key] = True
                enrolled += 1
            elif is_active is False:
                db.session.execute(
                    student_course.update()
                    .where(student_course.c.student_id == student.id, student_course.c.course_id == course.id)
                    .values(leave_date=None, start_date=start_date)
                )
                existing_active[key] = True
                enrolled += 1
            elif start_date:
                # Already actively enrolled — not a new enrollment, but backfill
                # start_date if this row has one and the stored row is missing it
                # (e.g. re-uploading after start_date support was added).
                db.session.execute(
                    student_course.update()
                    .where(student_course.c.student_id == student.id, student_course.c.course_id == course.id,
                           student_course.c.start_date.is_(None))
                    .values(start_date=start_date)
                )

    return enrolled, dropped, skipped_no_student, skipped_no_course


PARENTS_REQUIRED = ['first_name', 'last_name', 'relationship', 'stu_id']


ABSENCES_REQUIRED = ['stu_id', 'site_id', 'abs_date', 'schoolyr']

# absences.csv's optional `absence_type` column -> Absence.absence_type. Anything else
# (including blank) is stored as NULL = "unverified", which never counts toward truancy.
_ABSENCE_TYPE_CODES = {
    'U': 'U', 'UNEXCUSED': 'U', 'UNX': 'U', 'TRUANT': 'U',
    'E': 'E', 'EXCUSED': 'E', 'EXC': 'E',
    'T': 'T', 'TARDY': 'T', 'TARDY30': 'T',
}


def _parse_absence_type(raw):
    return _ABSENCE_TYPE_CODES.get((raw or '').strip().upper())


INCIDENTS_REQUIRED = ['stu_id', 'site_id', 'incident_id', 'incident_date', 'schoolyr']


def _process_absence_rows(rows):
    """Insert absence records from absences.csv. Returns (added, updated, skipped).

    An already-imported absence (same site/student/date/period) is not duplicated, but its
    absence_type is updated when the new file supplies a different code — so a district can
    re-send last month's file with codes added and have them applied."""
    added = updated = skipped = 0

    _raise_if_row_errors(_row_missing_field_errors(rows, ABSENCES_REQUIRED), len(rows))

    # Site cache keyed by digits-only CDS
    all_sites  = Site.query.all()
    site_cache = {_normalize_siteid(s.site_cds): s.id for s in all_sites if s.site_cds}

    raw_siteids = {_normalize_siteid(row['site_id']) for row in rows if row.get('site_id')}
    missing_sites = [sid for sid in raw_siteids if sid not in site_cache]
    if missing_sites:
        raise ValueError(f"Site CDS code(s) not found in the system: {', '.join(missing_sites)}")

    # Build stu_id → ssid lookup across all relevant school years. ssid_enc is fetched
    # (not the ssid property, which isn't a queryable column) and decrypted here since
    # the plaintext is what gets written into the new Absence row below.
    key = current_app.config['DATA_ENCRYPTION_KEY']
    school_years = {row.get('schoolyr', '').strip() for row in rows if row.get('schoolyr', '').strip()}
    stu_ids      = {row['stu_id'].strip() for row in rows if row.get('stu_id')}
    student_rows = (Student.query
                    .with_entities(Student.student_id, Student.ssid_enc, Student.schoolyr)
                    .filter(Student.student_id.in_(stu_ids))
                    .all())
    # prefer ssid; fall back to student_id string so the absence still links
    ssid_map = {}
    for s in student_rows:
        decrypted = decrypt_mail_password(s.ssid_enc, key) if s.ssid_enc else None
        ssid_map[(s.student_id, s.schoolyr)] = decrypted or s.student_id

    # Build dedup set of existing absences: (site_id, ssid_hash, abs_date, bell_period).
    # Compared by hash (not plaintext) so this doesn't have to decrypt every existing
    # absence row in the district just to check for duplicates on upload.
    site_ids_in_file = {site_cache[_normalize_siteid(r['site_id'])] for r in rows if r.get('site_id')}
    existing = db.session.query(
        Absence.id, Absence.site_id, Absence.ssid_hash, Absence.abs_date, Absence.bell_period,
        Absence.absence_type
    ).filter(Absence.site_id.in_(site_ids_in_file)).all()
    existing_map = {(r.site_id, r.ssid_hash, r.abs_date, r.bell_period): (r.id, r.absence_type) for r in existing}
    type_updates = {}

    for row in rows:
        site_norm = _normalize_siteid(row.get('site_id', ''))
        if not row.get('stu_id') or site_norm not in site_cache:
            skipped += 1
            continue

        site_id  = site_cache[site_norm]
        schoolyr = row.get('schoolyr', '').strip() or None
        stu_id   = row['stu_id'].strip()
        ssid     = ssid_map.get((stu_id, schoolyr)) or stu_id
        abs_date = _parse_date(row.get('abs_date'))
        period   = row.get('period', '').strip() or None

        if not abs_date:
            skipped += 1
            continue

        abs_type  = _parse_absence_type(row.get('absence_type'))
        dedup_key = (site_id, hash_ssid(ssid, current_app.config['BLIND_INDEX_KEY']), abs_date, period)
        if dedup_key in existing_map:
            existing_id, existing_type = existing_map[dedup_key]
            if abs_type and abs_type != existing_type and existing_id is not None:
                type_updates[existing_id] = abs_type
                existing_map[dedup_key] = (existing_id, abs_type)
                updated += 1
            else:
                skipped += 1
            continue

        db.session.add(Absence(
            site_id    = site_id,
            ssid       = ssid,
            grade      = row.get('grade', '').strip() or None,
            abs_date   = abs_date,
            abs_desc   = row.get('abs_desc', '').strip() or None,
            bell_period= period,
            school_yr  = schoolyr,
            absence_type = abs_type,
        ))
        existing_map[dedup_key] = (None, abs_type)
        added += 1

    if type_updates:
        db.session.bulk_update_mappings(Absence, [{'id': i, 'absence_type': t} for i, t in type_updates.items()])

    return added, updated, skipped


def _process_incident_rows(rows):
    """Insert behavioral incident records from behavioral_incidents.csv. Returns (added, skipped)."""
    added = skipped = 0

    _raise_if_row_errors(_row_missing_field_errors(rows, INCIDENTS_REQUIRED), len(rows))

    # Site cache keyed by digits-only CDS
    all_sites  = Site.query.all()
    site_cache = {_normalize_siteid(s.site_cds): s for s in all_sites if s.site_cds}

    raw_siteids = {_normalize_siteid(row['site_id']) for row in rows if row.get('site_id')}
    missing_sites = [sid for sid in raw_siteids if sid not in site_cache]
    if missing_sites:
        raise ValueError(f"Site CDS code(s) not found in the system: {', '.join(missing_sites)}")

    # Build stu_id → ssid lookup across all relevant school years. Incident.sisid is a
    # plain (unencrypted) copy of the SSID used only as this join key, so this needs the
    # decrypted plaintext, not the hash.
    key = current_app.config['DATA_ENCRYPTION_KEY']
    stu_ids      = {row['stu_id'].strip() for row in rows if row.get('stu_id')}
    student_rows = (Student.query
                    .with_entities(Student.student_id, Student.ssid_enc, Student.schoolyr)
                    .filter(Student.student_id.in_(stu_ids))
                    .all())
    # prefer ssid; fall back to student_id string so the incident still links
    ssid_map = {}
    for s in student_rows:
        decrypted = decrypt_mail_password(s.ssid_enc, key) if s.ssid_enc else None
        ssid_map[(s.student_id, s.schoolyr)] = decrypted or s.student_id

    # Dedup against existing incidents by incident_id
    existing_ids = {
        i.incident_id for i in
        db.session.query(Incident.incident_id).filter(Incident.incident_id.isnot(None)).all()
    }

    for row in rows:
        site_norm = _normalize_siteid(row.get('site_id', ''))
        if not row.get('stu_id') or site_norm not in site_cache:
            skipped += 1
            continue

        site_obj      = site_cache[site_norm]
        schoolyr      = row.get('schoolyr', '').strip() or None
        stu_id        = row['stu_id'].strip()
        sisid         = ssid_map.get((stu_id, schoolyr)) or stu_id
        incident_id   = row.get('incident_id', '').strip() or None
        incident_date = _parse_date(row.get('incident_date'))

        if not incident_date:
            skipped += 1
            continue

        if incident_id and incident_id in existing_ids:
            skipped += 1
            continue

        suspended_days = None
        raw_susp = row.get('suspension_days', '').strip()
        if raw_susp:
            try:
                suspended_days = float(raw_susp)
            except ValueError:
                suspended_days = None

        minor_flag = row.get('minor_incident', '').strip()
        major_flag = row.get('major_incident', '').strip()
        minor = 'Minor Incident' if minor_flag and minor_flag != '0' else None
        major = 'Major Incident' if major_flag and major_flag != '0' else None

        db.session.add(Incident(
            sisid         = sisid,
            site          = site_obj.site_acronyms,
            cds_code      = site_obj.site_cds,
            incident_id   = incident_id,
            incident_date = incident_date,
            schoolyr      = schoolyr,
            incident_time = row.get('incident_time', '').strip() or None,
            day_of_week   = incident_date.strftime('%A'),
            major         = major,
            minor         = minor,
            suspended_days= suspended_days,
        ))
        if incident_id:
            existing_ids.add(incident_id)
        added += 1

    return added, skipped


GRADES_REQUIRED = ['stu_id', 'site_id', 'section_id', 'term_code', 'course_yr']

ASSESSMENTS_REQUIRED = ['stu_id', 'test', 'subject']

# Smarter Balanced (CAASPP ELA/Math) Level 3 "Standard Met" minimum scale scores by grade.
# Distance from Standard (DFS) = scale score - this cut, the measure the CA School Dashboard's
# Academic indicator averages. Used only when assessments.csv doesn't supply its own `dfs`.
_CAASPP_LEVEL3_CUTS = {
    'ELA':  {'3': 2432, '4': 2473, '5': 2502, '6': 2531, '7': 2552, '8': 2567, '11': 2583},
    'Math': {'3': 2436, '4': 2485, '5': 2528, '6': 2552, '7': 2567, '8': 2586, '11': 2628},
}

# How test/subject spellings in the file are normalized, so 'caaspp', 'SBAC' and 'CAASPP'
# all land on one test and 'English Language Arts' and 'ELA' on one subject.
_TEST_ALIASES = {'SBAC': 'CAASPP', 'SBA': 'CAASPP', 'CAASPP': 'CAASPP', 'CAST': 'CAST',
                 'ELPAC': 'ELPAC', 'SUMMATIVE ELPAC': 'ELPAC', 'ELPAC SUMMATIVE': 'ELPAC'}
_SUBJECT_ALIASES = {'ELA': 'ELA', 'ENGLISH': 'ELA', 'ENGLISH LANGUAGE ARTS': 'ELA', 'ELA/LITERACY': 'ELA',
                    'MATH': 'Math', 'MATHEMATICS': 'Math', 'SCIENCE': 'Science',
                    'OVERALL': 'Overall', 'ORAL': 'Oral', 'ORAL LANGUAGE': 'Oral',
                    'WRITTEN': 'Written', 'WRITTEN LANGUAGE': 'Written'}

# Performance level names per test (1-4), for display.
_LEVEL_LABELS = {
    'CAASPP': {1: 'Standard Not Met', 2: 'Standard Nearly Met', 3: 'Standard Met', 4: 'Standard Exceeded'},
    'CAST':   {1: 'Standard Not Met', 2: 'Standard Nearly Met', 3: 'Standard Met', 4: 'Standard Exceeded'},
    'ELPAC':  {1: 'Minimally Developed', 2: 'Somewhat Developed', 3: 'Moderately Developed', 4: 'Well Developed'},
}
_GENERIC_LEVEL_LABELS = {1: 'Level 1', 2: 'Level 2', 3: 'Level 3', 4: 'Level 4'}


def _level_label(test_name, level):
    return _LEVEL_LABELS.get(test_name, _GENERIC_LEVEL_LABELS).get(level, f'Level {level}' if level else '—')


def _normalize_test_name(raw):
    key = (raw or '').strip().upper()
    return _TEST_ALIASES.get(key, key[:30])


def _normalize_subject(raw):
    key = (raw or '').strip()
    return _SUBJECT_ALIASES.get(key.upper(), key[:50])


def _caaspp_dfs(subject, grade, scale_score):
    cut = _CAASPP_LEVEL3_CUTS.get(subject, {}).get((grade or '').lstrip('0'))
    return round(scale_score - cut, 1) if cut is not None and scale_score is not None else None


def _process_assessment_rows(rows):
    """Insert or update test results from assessments.csv. Returns (added, updated, skipped).

    Upsert key: (stu_id, schoolyr, test, subject, test_window). A row is skipped when it has
    neither a scale_score nor a performance_level (1-4), or no school year can be determined.
    `site_id` (CDS) and `grade` are optional — when absent they're taken from the student's
    demographics record for that year."""
    added = updated = skipped = 0
    _raise_if_row_errors(_row_missing_field_errors(rows, ASSESSMENTS_REQUIRED), len(rows))

    org = db.session.get(Organization, 1)
    default_yr = org.current_school_year if org and org.current_school_year else None
    site_cache = {_normalize_siteid(s.site_cds): s.id for s in Site.query.all() if s.site_cds}

    stu_ids = {row['stu_id'].strip() for row in rows if row.get('stu_id')}
    students = {(s.student_id, s.schoolyr): s for s in (
        Student.query.with_entities(Student.student_id, Student.schoolyr, Student.site_id, Student.grade)
        .filter(Student.student_id.in_(stu_ids)).all())}
    existing = {(a.student_id, a.schoolyr, a.test_name, a.subject, a.test_window): a for a in
                Assessment.query.filter(Assessment.student_id.in_(stu_ids)).all()}

    for row in rows:
        stu_id   = (row.get('stu_id') or '').strip()
        schoolyr = (row.get('schoolyr') or '').strip() or default_yr
        test     = _normalize_test_name(row.get('test'))
        subject  = _normalize_subject(row.get('subject'))
        window   = (row.get('test_window') or '').strip()[:20]
        score    = _parse_float(row.get('scale_score'))
        try:
            level = int(float(row.get('performance_level'))) if (row.get('performance_level') or '').strip() else None
        except ValueError:
            level = None
        if level is not None and not 1 <= level <= 4:
            level = None
        if not stu_id or not schoolyr or not test or not subject or (score is None and level is None):
            skipped += 1
            continue

        stu      = students.get((stu_id, schoolyr))
        grade    = (row.get('grade') or '').strip() or (stu.grade if stu else None)
        site_raw = _normalize_siteid(row.get('site_id', '')) if row.get('site_id') else ''
        site_id  = site_cache.get(site_raw) or (stu.site_id if stu else None)
        dfs      = _parse_float(row.get('dfs'))
        if dfs is None and test == 'CAASPP':
            dfs = _caaspp_dfs(subject, grade, score)

        values = dict(site_id=site_id, grade=grade, scale_score=score, performance_level=level,
                      dfs=dfs, test_date=_parse_date(row.get('test_date')))
        key = (stu_id, schoolyr, test, subject, window)
        if key in existing:
            for attr, val in values.items():
                setattr(existing[key], attr, val)
            updated += 1
        else:
            obj = Assessment(student_id=stu_id, schoolyr=schoolyr, test_name=test,
                             subject=subject, test_window=window, **values)
            db.session.add(obj)
            existing[key] = obj
            added += 1
    return added, updated, skipped

_GRADE_TERM_TYPE = {'S': 'Semester', 'Q': 'Quarter', 'T': 'Trimester', 'M': 'Marking Period', 'Y': 'Full Year'}


def _parse_course_schoolyr(raw):
    """Convert a 4-digit ending calendar year (e.g. '2025') to 'YYYY-YYYY' school year format."""
    s = (raw or '').strip()
    if len(s) == 4 and s.isdigit():
        yr = int(s)
        return f"{yr - 1}-{yr}"
    return s or None


def _process_grades_rows(rows):
    """Insert or update student course grade records from grades.csv. Returns (added, updated, skipped)."""
    added = updated = skipped = 0

    _raise_if_row_errors(_row_missing_field_errors(rows, GRADES_REQUIRED), len(rows))

    # Site cache keyed by digits-only CDS
    all_sites  = Site.query.all()
    site_cache = {_normalize_siteid(s.site_cds): s for s in all_sites if s.site_cds}

    raw_siteids = {_normalize_siteid(row['site_id']) for row in rows if row.get('site_id')}
    missing_sites = [sid for sid in raw_siteids if sid not in site_cache]
    if missing_sites:
        raise ValueError(f"Site CDS code(s) not found in the system: {', '.join(missing_sites)}")

    # Match existing grade records by (student, section, term, school year) — update in place if found
    stu_ids  = {row['stu_id'].strip() for row in rows if row.get('stu_id')}
    existing = Grade.query.filter(Grade.grades_stuid.in_(stu_ids)).all()
    existing_map = {(g.grades_stuid, g.grades_coursenum, g.grades_term, g.grades_courseyr): g for g in existing}

    for row in rows:
        site_norm = _normalize_siteid(row.get('site_id', ''))
        if not row.get('stu_id') or site_norm not in site_cache:
            skipped += 1
            continue

        site_obj = site_cache[site_norm]
        stu_id   = row['stu_id'].strip()
        section  = row.get('section_id', '').strip() or None
        term     = row.get('term_code', '').strip() or None
        schoolyr = _parse_course_schoolyr(row.get('course_yr'))
        grade_type = _GRADE_TERM_TYPE.get((term or '')[-1:].upper())

        dedup_key = (stu_id, section, term, schoolyr)
        existing_grade = existing_map.get(dedup_key)
        if existing_grade:
            existing_grade.grades_schoolid  = site_obj.site_cds
            existing_grade.grades_grade     = row.get('mark', '').strip() or None
            existing_grade.grades_type      = grade_type
            existing_grade.grades_credatt   = _parse_float(row.get('credit_attempted'))
            existing_grade.grades_credcomp  = _parse_float(row.get('creadit_completed'))
            existing_grade.grades_currgrade = row.get('course_grade', '').strip() or None
            updated += 1
            continue

        new_grade = Grade(
            grades_stuid     = stu_id,
            grades_schoolid  = site_obj.site_cds,
            grades_coursenum = section,
            grades_courseyr  = schoolyr,
            grades_term      = term,
            grades_grade     = row.get('mark', '').strip() or None,
            grades_type      = grade_type,
            grades_credatt   = _parse_float(row.get('credit_attempted')),
            grades_credcomp  = _parse_float(row.get('creadit_completed')),
            grades_currgrade = row.get('course_grade', '').strip() or None,
        )
        db.session.add(new_grade)
        existing_map[dedup_key] = new_grade
        added += 1

    return added, updated, skipped


def _process_parents_rows(rows):
    """Upsert parents from parents.csv rows and link them to matching students (by stu_id, across all
    school years). Upserts on email when present, otherwise always inserts. Rows missing a required
    field or whose stu_id doesn't match a student are skipped rather than aborting the whole file.

    Returns (added, updated, skipped_missing_field, skipped_no_student), where the last two are lists
    of 1-indexed row numbers.
    """
    from collections import defaultdict

    added = updated = 0
    skipped_missing_field = []
    skipped_no_student = []

    stu_ids = {row['stu_id'].strip() for row in rows if row.get('stu_id', '').strip()}
    student_map = defaultdict(list)
    for s in Student.query.filter(Student.student_id.in_(stu_ids)).all():
        student_map[s.student_id].append(s)

    emails = {row['email'].strip().lower() for row in rows if row.get('email', '').strip()}
    # Parent.email is encrypted at rest (no DB-side equality/lookup possible on ciphertext) —
    # filter on email_enc for "has an email at all", then decrypt via the property to match.
    existing_by_email = {
        p.email.strip().lower(): p for p in Parent.query.filter(Parent.email_enc.isnot(None)).all()
        if p.email and p.email.strip().lower() in emails
    }

    for i, row in enumerate(rows, start=2):
        if any(not row.get(f, '').strip() for f in PARENTS_REQUIRED):
            skipped_missing_field.append(i)
            continue

        stu_id = row['stu_id'].strip()
        matched_students = student_map.get(stu_id, [])
        if not matched_students:
            skipped_no_student.append(i)
            continue

        email = row.get('email', '').strip() or None
        email_key = email.lower() if email else None

        existing = existing_by_email.get(email_key) if email_key else None
        if existing:
            existing.first_name   = row['first_name'].strip()
            existing.middle_name  = row.get('middle_name', '').strip() or None
            existing.last_name    = row['last_name'].strip()
            existing.relationship = row['relationship'].strip()
            existing.phone        = row.get('phone', '').strip() or None
            parent = existing
            updated += 1
        else:
            parent = Parent(
                first_name=row['first_name'].strip(),
                middle_name=row.get('middle_name', '').strip() or None,
                last_name=row['last_name'].strip(),
                relationship=row['relationship'].strip(),
                email=email,
                phone=row.get('phone', '').strip() or None,
            )
            db.session.add(parent)
            if email_key:
                existing_by_email[email_key] = parent
            added += 1

        for student in matched_students:
            if student not in parent.students:
                parent.students.append(student)

    return added, updated, skipped_missing_field, skipped_no_student


# ****************** Upload Users Page *******************************
@routes_blueprint.route('/bulk-data-upload', methods=['GET'])
@login_required
def upload_users():
    is_admin()
    log_page  = request.args.get('log_page', 1, type=int)
    per_page  = 10
    user_logs = BulkUploadLog.query.order_by(
        BulkUploadLog.uploaded_at.desc()
    ).paginate(page=log_page, per_page=per_page, error_out=False)
    org  = db.session.get(Organization, 1)
    ftp_host_plain     = ''
    ftp_username_plain = ''
    schedule_time = ''
    if org:
        key = current_app.config['DATA_ENCRYPTION_KEY']
        ftp_host_plain     = decrypt_mail_password(org.ftp_host_enc or '', key)
        ftp_username_plain = decrypt_mail_password(org.ftp_username_enc or '', key)
        if org.ftp_schedule_hour is not None:
            schedule_time = f"{org.ftp_schedule_hour:02d}:{org.ftp_schedule_minute or 0:02d}"
    return render_template('bulk_upload_data.html',
                           user_logs=user_logs,
                           org=org,
                           ftp_host_plain=ftp_host_plain,
                           ftp_username_plain=ftp_username_plain,
                           ftp_schedule_time=schedule_time,
                           current_page_name='Bulk Data Upload')


# ****************** Import Bulk Users *******************************
@routes_blueprint.route('/bulk-upload-users', methods=['POST'])
@login_required
def bulk_upload_users():
    is_admin()

    files = request.files.getlist('csvFile')
    files = [f for f in files if f and f.filename]
    if not files:
        flash('No file selected.', 'danger')
        return redirect(url_for('routes.upload_users'))

    for f in files:
        if not f.filename.lower().endswith('.csv'):
            flash(f'Invalid file: {f.filename}. Only .csv files are accepted.', 'danger')
            return redirect(url_for('routes.upload_users'))

    # Process sites → staff → demographics → absences → courses/master schedule → student schedules/parents → users
    def _sort_key(f):
        n = f.filename.lower()
        if n in ('sites.csv', 'site.csv'):               return 0
        if n == 'staff.csv':                              return 1
        if n == 'demographics.csv':                       return 2
        if n == 'absences.csv':                           return 3
        if n == 'behavioral_incidents.csv':               return 3
        if n in ('courses.csv', 'master_schedule.csv'):   return 4
        if n == 'grades.csv':                             return 5
        if n == 'assessments.csv':                        return 5
        if n in ('students_schedule.csv', 'parents.csv'): return 5
        return 6
    files.sort(key=_sort_key)

    flash_messages = []
    grad_recompute_needed = False

    for file in files:
        filename = secure_filename(file.filename)
        is_sites            = filename.lower() in ('sites.csv', 'site.csv')
        is_demographics      = filename.lower() == 'demographics.csv'
        is_staff             = filename.lower() == 'staff.csv'
        is_absences          = filename.lower() == 'absences.csv'
        is_incidents          = filename.lower() == 'behavioral_incidents.csv'
        is_grades             = filename.lower() == 'grades.csv'
        is_assessments        = filename.lower() == 'assessments.csv'
        is_courses           = filename.lower() == 'courses.csv'
        is_master_schedule   = filename.lower() == 'master_schedule.csv'
        is_student_schedule  = filename.lower() == 'students_schedule.csv'
        is_parents           = filename.lower() == 'parents.csv'
        is_users             = filename.lower() == 'users.csv'
        log_tag = (
            '[Sites] ' if is_sites else
            '[Demographics] ' if is_demographics else
            '[Staff] ' if is_staff else
            '[Absences] ' if is_absences else
            '[Incidents] ' if is_incidents else
            '[Grades] ' if is_grades else
            '[Assessments] ' if is_assessments else
            '[Courses] ' if is_courses else
            '[Master Schedule] ' if is_master_schedule else
            '[Student Schedule] ' if is_student_schedule else
            '[Parents] ' if is_parents else ''
        )
        added = updated = total = 0

        try:
            if not (is_sites or is_demographics or is_staff or is_absences or is_incidents or is_grades
                    or is_assessments or is_courses or is_master_schedule or is_student_schedule or is_parents or is_users):
                raise ValueError(
                    f"'{filename}' is not a supported upload type. "
                    "Supported files: sites.csv, demographics.csv, staff.csv, absences.csv, "
                    "behavioral_incidents.csv, courses.csv, master_schedule.csv, students_schedule.csv, "
                    "parents.csv, grades.csv, assessments.csv, users.csv."
                )

            raw = file.stream.read()
            try:
                stream = raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                stream = raw.decode('latin-1')
            rows = list(csv.DictReader(stream.splitlines()))
            total = len(rows)

            if is_sites:
                added, updated = _process_sites_rows(rows)
                db.session.commit()
                db.session.add(BulkUploadLog(
                    filename=f'[Sites] {filename}',
                    uploaded_by_id=current_user.id,
                    total_records=total,
                    users_added=added,
                    users_updated=updated,
                    status='success'
                ))
                db.session.commit()
                flash_messages.append(f'Sites: {added} added, {updated} updated.')
            elif is_demographics:
                added, updated, skipped = _process_student_rows(rows)
                db.session.commit()
                db.session.add(BulkUploadLog(
                    filename=f'[Demographics] {filename}',
                    uploaded_by_id=current_user.id,
                    total_records=total,
                    users_added=added,
                    users_updated=updated,
                    status='success'
                ))
                db.session.commit()
                msg = f'Demographics: {added} added, {updated} updated.'
                if skipped:
                    msg += f' {skipped} skipped.'
                flash_messages.append(msg)
            elif is_absences:
                added, updated, skipped = _process_absence_rows(rows)
                db.session.commit()
                db.session.add(BulkUploadLog(
                    filename=f'[Absences] {filename}',
                    uploaded_by_id=current_user.id,
                    total_records=total,
                    users_added=added,
                    users_updated=updated,
                    status='success'
                ))
                db.session.commit()
                msg = f'Absences: {added} added.'
                if updated:
                    msg += f' {updated} existing absence(s) had their absence type updated.'
                if skipped:
                    msg += f' {skipped} skipped (duplicates or missing date).'
                flash_messages.append(msg)
            elif is_incidents:
                added, skipped = _process_incident_rows(rows)
                db.session.commit()
                db.session.add(BulkUploadLog(
                    filename=f'[Incidents] {filename}',
                    uploaded_by_id=current_user.id,
                    total_records=total,
                    users_added=added,
                    users_updated=0,
                    status='success'
                ))
                db.session.commit()
                msg = f'Behavioral Incidents: {added} added.'
                if skipped:
                    msg += f' {skipped} skipped (duplicates or missing date).'
                flash_messages.append(msg)
            elif is_staff:
                added, updated = _process_staff_rows(rows)
                db.session.commit()
                db.session.add(BulkUploadLog(
                    filename=f'[Staff] {filename}',
                    uploaded_by_id=current_user.id,
                    total_records=total,
                    users_added=added,
                    users_updated=updated,
                    status='success'
                ))
                db.session.commit()
                flash_messages.append(f'Staff: {added} added, {updated} updated.')
            elif is_courses:
                added, updated = _process_courses_rows(rows)
                db.session.commit()
                db.session.add(BulkUploadLog(
                    filename=f'[Courses] {filename}',
                    uploaded_by_id=current_user.id,
                    total_records=total,
                    users_added=added,
                    users_updated=updated,
                    status='success'
                ))
                db.session.commit()
                grad_recompute_needed = True
                flash_messages.append(f'Courses: {added} added, {updated} updated.')
            elif is_master_schedule:
                added, updated = _process_master_schedule_rows(rows)
                db.session.commit()
                db.session.add(BulkUploadLog(
                    filename=f'[Master Schedule] {filename}',
                    uploaded_by_id=current_user.id,
                    total_records=total,
                    users_added=added,
                    users_updated=updated,
                    status='success'
                ))
                db.session.commit()
                grad_recompute_needed = True
                flash_messages.append(f'Master Schedule: {added} added, {updated} updated.')
            elif is_student_schedule:
                enrolled, dropped, skipped_no_student, skipped_no_course = _process_student_schedule_rows(rows)
                skip_parts = [
                    p for p in (
                        _format_skip_summary('student not found', skipped_no_student),
                        _format_skip_summary('section not found', skipped_no_course),
                    ) if p
                ]
                skip_detail = ' '.join(skip_parts) or None
                db.session.commit()
                db.session.add(BulkUploadLog(
                    filename=f'[Student Schedule] {filename}',
                    uploaded_by_id=current_user.id,
                    total_records=total,
                    users_added=enrolled,
                    users_updated=dropped,
                    status='success',
                    error_message=skip_detail
                ))
                db.session.commit()
                msg = f'Student Schedule: {enrolled} enrolled, {dropped} dropped.'
                if skip_detail:
                    msg += ' ' + skip_detail
                flash_messages.append(msg)
            elif is_parents:
                added, updated, skipped_missing_field, skipped_no_student = _process_parents_rows(rows)
                skip_parts = [
                    p for p in (
                        _format_skip_summary('missing a required field', skipped_missing_field),
                        _format_skip_summary('student not found', skipped_no_student),
                    ) if p
                ]
                skip_detail = ' '.join(skip_parts) or None
                db.session.commit()
                db.session.add(BulkUploadLog(
                    filename=f'[Parents] {filename}',
                    uploaded_by_id=current_user.id,
                    total_records=total,
                    users_added=added,
                    users_updated=updated,
                    status='success',
                    error_message=skip_detail
                ))
                db.session.commit()
                msg = f'Parents: {added} added, {updated} updated.'
                if skip_detail:
                    msg += ' ' + skip_detail
                flash_messages.append(msg)
            elif is_grades:
                added, updated, skipped = _process_grades_rows(rows)
                db.session.commit()
                db.session.add(BulkUploadLog(
                    filename=f'[Grades] {filename}',
                    uploaded_by_id=current_user.id,
                    total_records=total,
                    users_added=added,
                    users_updated=updated,
                    status='success'
                ))
                db.session.commit()
                grad_recompute_needed = True
                msg = f'Grades: {added} added, {updated} updated.'
                if skipped:
                    msg += f' {skipped} skipped (unknown site or missing student ID).'
                flash_messages.append(msg)
            elif is_assessments:
                added, updated, skipped = _process_assessment_rows(rows)
                db.session.commit()
                db.session.add(BulkUploadLog(
                    filename=f'[Assessments] {filename}',
                    uploaded_by_id=current_user.id,
                    total_records=total,
                    users_added=added,
                    users_updated=updated,
                    status='success'
                ))
                db.session.commit()
                msg = f'Assessments: {added} added, {updated} updated.'
                if skipped:
                    msg += f' {skipped} skipped (no score/level, or no school year).'
                flash_messages.append(msg)
            else:
                # Build site lookup cache and validate all rows, collecting every problem row
                USERS_REQUIRED = ('first_name', 'last_name', 'email', 'role_id', 'site_name', 'rm_num')
                csv_emails = set()
                site_cache = {}
                row_errors = []
                for i, row in enumerate(rows, start=2):
                    missing = [f for f in USERS_REQUIRED if not row.get(f, '').strip()]
                    if missing:
                        row_errors.append(f"Row {i}: missing {', '.join(missing)}")
                        continue
                    name = row['site_name'].strip()
                    if name not in site_cache:
                        site = Site.query.filter(_ci_equals(Site.site_name, name)).first()
                        site_cache[name] = site.id if site else None
                        if not site:
                            row_errors.append(f"Row {i}: site '{name}' not found")
                    if site_cache[name] is None:
                        continue
                    csv_emails.add(row['email'].strip())
                _raise_if_row_errors(row_errors, len(rows))

                # Upsert users
                _bulk_key = current_app.config['BLIND_INDEX_KEY']
                for row in rows:
                    site_id = site_cache[row['site_name'].strip()]
                    existing_user = User.query.filter_by(email_hash=hash_email(row['email'].strip(), _bulk_key)).first()
                    if existing_user:
                        existing_user.first_name  = row['first_name']
                        existing_user.middle_name = row.get('middle_name') or None
                        existing_user.last_name   = row['last_name']
                        existing_user.rm_num      = row.get('rm_num') or existing_user.rm_num
                        existing_user.role_id     = int(row['role_id'])
                        existing_user.site_id     = site_id
                        existing_user.status      = row.get('status') or 'Active'
                        updated += 1
                    else:
                        db.session.add(User(
                            first_name=row['first_name'],
                            middle_name=row.get('middle_name') or None,
                            last_name=row['last_name'],
                            email=row['email'].strip(),
                            status=row.get('status') or 'Active',
                            password=generate_password_hash(secrets.token_urlsafe(16)),
                            must_change_password=True,
                            rm_num=row.get('rm_num') or None,
                            role_id=int(row['role_id']),
                            site_id=site_id
                        ))
                        added += 1

                # Flush pending inserts/updates, then deactivate absent users
                db.session.flush()
                csv_email_hashes = {hash_email(e, _bulk_key) for e in csv_emails}
                # Never sweep Admin accounts (or the uploader): SIS staff exports
                # usually don't list them, and deactivating every Admin would lock
                # the district out of this app. Admins are deactivated by hand.
                admin_role_ids = db.session.query(Role.id).filter(func.lower(Role.role_name) == 'admin')
                deactivated = User.query.filter(
                    User.status == 'Active',
                    ~User.email_hash.in_(csv_email_hashes),
                    ~User.role_id.in_(admin_role_ids),
                    User.id != current_user.id,
                ).update({'status': 'Inactive'}, synchronize_session=False)

                db.session.commit()
                db.session.add(BulkUploadLog(
                    filename=filename,
                    uploaded_by_id=current_user.id,
                    total_records=total,
                    users_added=added,
                    users_updated=updated,
                    status='success'
                ))
                db.session.commit()
                msg = f'Users: {added} added, {updated} updated.'
                if deactivated:
                    msg += f' {deactivated} marked Inactive (not in file).'
                flash_messages.append(msg)

        except ValueError as e:
            db.session.rollback()
            db.session.add(BulkUploadLog(
                filename=f'{log_tag}{filename}',
                uploaded_by_id=current_user.id,
                total_records=total,
                users_added=added,
                users_updated=updated,
                status='error',
                error_message=str(e)
            ))
            db.session.commit()
            flash(f'Error processing {filename}: {e}', 'danger')
            return redirect(url_for('routes.upload_users'))
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Bulk upload failed for {filename}: {e}", exc_info=True)
            db.session.add(BulkUploadLog(
                filename=f'{log_tag}{filename}',
                uploaded_by_id=current_user.id,
                total_records=total,
                users_added=added,
                users_updated=updated,
                status='error',
                # Not the raw exception: it can embed row data (names, emails, etc.) via the
                # SQL/params repr, and this message is displayed in the Upload Log UI. Full
                # details are in the server log above.
                error_message='An unexpected error occurred while processing this file. See server logs for details.'
            ))
            db.session.commit()
            flash(f'An unexpected error occurred while processing {filename}.', 'danger')
            return redirect(url_for('routes.upload_users'))

    if grad_recompute_needed:
        _recompute_grad_subject_credits()

    if flash_messages:
        flash(' | '.join(flash_messages), 'success')

    return redirect(url_for('routes.upload_users'))


# ****************** FTP Bulk Upload Users *******************************
@routes_blueprint.route('/ftp-settings/save', methods=['POST'])
@login_required
def ftp_save_settings():
    """Save FTP credentials and schedule settings into the Organization record."""
    is_admin()
    org = Organization.query.get_or_404(1)
    key = current_app.config['DATA_ENCRYPTION_KEY']

    # --- Credentials ---
    raw_host = re.sub(r'^ftps?://', '', request.form.get('ftp_host', '').strip(), flags=re.IGNORECASE)
    username = request.form.get('ftp_username', '').strip()
    password = request.form.get('ftp_password', '').strip()
    if raw_host:
        org.ftp_host_enc = encrypt_mail_password(raw_host, key)
    if username:
        org.ftp_username_enc = encrypt_mail_password(username, key)
    if password:
        org.ftp_password_enc = encrypt_mail_password(password, key)
    org.ftp_port    = int(request.form.get('ftp_port') or 21)
    org.ftp_path    = request.form.get('ftp_path', '').strip() or None
    org.ftp_use_tls = request.form.get('ftp_use_tls') == 'on'

    # --- Schedule ---
    schedule_enabled = request.form.get('ftp_schedule_enabled') == 'on'
    org.ftp_schedule_enabled = schedule_enabled
    if schedule_enabled:
        schedule_time = (request.form.get('ftp_schedule_time') or '00:00').strip()
        try:
            hour, minute = map(int, schedule_time.split(':'))
        except ValueError:
            hour, minute = 0, 0
        days_list = request.form.getlist('ftp_schedule_days')
        all_days  = {'mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'}
        org.ftp_schedule_hour   = hour
        org.ftp_schedule_minute = minute
        org.ftp_schedule_days   = '*' if not days_list or set(days_list) >= all_days else ','.join(days_list)

    from datetime import date as _date
    for attr, field in [('ftp_schedule_start_date', 'ftp_schedule_start_date'),
                        ('ftp_schedule_stop_date',  'ftp_schedule_stop_date')]:
        raw = request.form.get(field, '').strip()
        try:
            setattr(org, attr, _date.fromisoformat(raw) if raw else None)
        except ValueError:
            setattr(org, attr, None)

    db.session.add(org)
    db.session.commit()

    # Sync APScheduler job (non-fatal if scheduler unavailable)
    try:
        from application.scheduled_jobs import run_org_ftp_schedule
        if schedule_enabled and org.ftp_schedule_hour is not None:
            scheduler.add_job(
                id='org_ftp_schedule',
                func=run_org_ftp_schedule,
                trigger='cron',
                day_of_week=org.ftp_schedule_days,
                hour=org.ftp_schedule_hour,
                minute=org.ftp_schedule_minute,
                replace_existing=True
            )
        else:
            try:
                scheduler.remove_job('org_ftp_schedule')
            except Exception:
                pass
    except Exception:
        pass

    if schedule_enabled:
        flash('FTP settings and schedule saved.', 'success')
    else:
        flash('FTP settings saved. Schedule disabled.', 'success')

    return redirect(url_for('routes.upload_users') + '?tab=ftp')


@routes_blueprint.route('/ftp-upload-users', methods=['POST'])
@login_required
def ftp_bulk_upload_users():
    is_admin()

    ftp_host     = re.sub(r'^ftps?://', '', request.form.get('ftp_host', '').strip(), flags=re.IGNORECASE)
    ftp_port     = request.form.get('ftp_port', '21').strip()
    ftp_username = request.form.get('ftp_username', '').strip()
    ftp_path     = request.form.get('ftp_path', '').strip()
    use_tls      = request.form.get('ftp_use_tls') == 'on'
    ftp_password = request.form.get('ftp_password', '').strip()

    # data_key decrypts FTP credentials (data at rest); secret_key hashes emails for the
    # User lookup index further down in this function — deliberately different keys, see
    # utils.py. Declared unconditionally since secret_key is needed below regardless of
    # whether `org` has saved FTP credentials to fall back to.
    data_key   = current_app.config['DATA_ENCRYPTION_KEY']
    secret_key = current_app.config['BLIND_INDEX_KEY']

    # Fall back to saved org credentials (decrypt) if form fields are blank
    org = db.session.get(Organization, 1)
    if org:
        if not ftp_host and org.ftp_host_enc:
            ftp_host = decrypt_mail_password(org.ftp_host_enc, data_key)
        if not ftp_username and org.ftp_username_enc:
            ftp_username = decrypt_mail_password(org.ftp_username_enc, data_key)
        if not ftp_password and org.ftp_password_enc:
            ftp_password = decrypt_mail_password(org.ftp_password_enc, data_key)
        ftp_path = ftp_path or (org.ftp_path or '')
        ftp_port = ftp_port or str(org.ftp_port or 21)
        use_tls  = use_tls  or bool(org.ftp_use_tls)

    if not all([ftp_host, ftp_username, ftp_path]):
        flash('FTP host, username, and remote directory are required.', 'danger')
        return redirect(url_for('routes.upload_users') + '?tab=ftp')

    try:
        port = int(ftp_port)
    except ValueError:
        flash('FTP port must be a valid number.', 'danger')
        return redirect(url_for('routes.upload_users') + '?tab=ftp')

    # Normalise: if the stored path still has a .csv filename (old format), strip it
    if ftp_path.lower().endswith('.csv'):
        import posixpath as _pp
        ftp_path = _pp.dirname(ftp_path)
    ftp_dir = ftp_path.rstrip('/')
    users_path              = f'{ftp_dir}/users.csv'
    sites_path              = f'{ftp_dir}/sites.csv'
    demographics_path       = f'{ftp_dir}/demographics.csv'
    staff_path               = f'{ftp_dir}/staff.csv'
    courses_path             = f'{ftp_dir}/courses.csv'
    master_schedule_path     = f'{ftp_dir}/master_schedule.csv'
    students_schedule_path   = f'{ftp_dir}/students_schedule.csv'
    parents_path             = f'{ftp_dir}/parents.csv'
    assessments_path         = f'{ftp_dir}/assessments.csv'

    users_added = users_updated = users_deactivated = total_records = 0
    sites_added = sites_updated = sites_total = 0
    demographics_added = demographics_updated = demographics_skipped = demographics_total = 0
    staff_added = staff_updated = staff_total = 0
    courses_added = courses_updated = courses_total = 0
    master_added = master_updated = master_total = 0
    sched_enrolled = sched_dropped = sched_total = 0
    sched_skip_detail = None
    parents_added = parents_updated = parents_total = 0
    assess_added = assess_updated = assess_total = 0
    parents_skip_detail = None
    grad_recompute_needed = False

    try:
        ftp = make_ftp_client(use_tls, current_app.config.get('FTP_CA_BUNDLE'))
        ftp.connect(ftp_host, port, timeout=30)
        ftp.login(ftp_username, ftp_password)
        if use_tls:
            ftp.prot_p()

        # --- Download and process sites.csv first ---
        sites_buf = io.BytesIO()
        try:
            ftp.retrbinary(f'RETR {sites_path}', sites_buf.write)
            sites_buf.seek(0)
            _sites_raw = sites_buf.read()
            try:
                _sites_text = _sites_raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                _sites_text = _sites_raw.decode('latin-1')
            site_rows   = list(csv.DictReader(_sites_text.splitlines()))
            sites_total = len(site_rows)
            sites_added, sites_updated = _process_sites_rows(site_rows)
            db.session.commit()
            db.session.add(BulkUploadLog(
                filename='[FTP Sites] sites.csv',
                uploaded_by_id=current_user.id,
                total_records=sites_total,
                users_added=sites_added,
                users_updated=sites_updated,
                status='success'
            ))
            db.session.commit()
        except ftplib.error_perm:
            pass  # sites.csv not found on server — skip silently

        # --- Download and process demographics.csv (optional) ---
        demo_buf = io.BytesIO()
        try:
            ftp.retrbinary(f'RETR {demographics_path}', demo_buf.write)
            demo_buf.seek(0)
            _demo_raw = demo_buf.read()
            try:
                _demo_text = _demo_raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                _demo_text = _demo_raw.decode('latin-1')
            demo_rows = list(csv.DictReader(_demo_text.splitlines()))
            demographics_total = len(demo_rows)
            demographics_added, demographics_updated, demographics_skipped = _process_student_rows(demo_rows)
            db.session.commit()
            db.session.add(BulkUploadLog(
                filename='[FTP Demographics] demographics.csv',
                uploaded_by_id=current_user.id,
                total_records=demographics_total,
                users_added=demographics_added,
                users_updated=demographics_updated,
                status='success'
            ))
            db.session.commit()
        except ftplib.error_perm:
            pass  # demographics.csv not found on server — skip silently

        # --- Download and process staff.csv (optional) ---
        staff_buf = io.BytesIO()
        try:
            ftp.retrbinary(f'RETR {staff_path}', staff_buf.write)
            staff_buf.seek(0)
            _staff_raw = staff_buf.read()
            try:
                _staff_text = _staff_raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                _staff_text = _staff_raw.decode('latin-1')
            staff_rows = list(csv.DictReader(_staff_text.splitlines()))
            staff_total = len(staff_rows)
            staff_added, staff_updated = _process_staff_rows(staff_rows)
            db.session.commit()
            db.session.add(BulkUploadLog(
                filename='[FTP Staff] staff.csv',
                uploaded_by_id=current_user.id,
                total_records=staff_total,
                users_added=staff_added,
                users_updated=staff_updated,
                status='success'
            ))
            db.session.commit()
        except ftplib.error_perm:
            pass  # staff.csv not found on server — skip silently

        # --- Download and process courses.csv (optional) ---
        courses_buf = io.BytesIO()
        try:
            ftp.retrbinary(f'RETR {courses_path}', courses_buf.write)
            courses_buf.seek(0)
            _courses_raw = courses_buf.read()
            try:
                _courses_text = _courses_raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                _courses_text = _courses_raw.decode('latin-1')
            courses_rows = list(csv.DictReader(_courses_text.splitlines()))
            courses_total = len(courses_rows)
            courses_added, courses_updated = _process_courses_rows(courses_rows)
            db.session.commit()
            db.session.add(BulkUploadLog(
                filename='[FTP Courses] courses.csv',
                uploaded_by_id=current_user.id,
                total_records=courses_total,
                users_added=courses_added,
                users_updated=courses_updated,
                status='success'
            ))
            db.session.commit()
            grad_recompute_needed = True
        except ftplib.error_perm:
            pass  # courses.csv not found on server — skip silently

        # --- Download and process master_schedule.csv (optional) ---
        master_buf = io.BytesIO()
        try:
            ftp.retrbinary(f'RETR {master_schedule_path}', master_buf.write)
            master_buf.seek(0)
            _master_raw = master_buf.read()
            try:
                _master_text = _master_raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                _master_text = _master_raw.decode('latin-1')
            master_rows = list(csv.DictReader(_master_text.splitlines()))
            master_total = len(master_rows)
            master_added, master_updated = _process_master_schedule_rows(master_rows)
            db.session.commit()
            db.session.add(BulkUploadLog(
                filename='[FTP Master Schedule] master_schedule.csv',
                uploaded_by_id=current_user.id,
                total_records=master_total,
                users_added=master_added,
                users_updated=master_updated,
                status='success'
            ))
            db.session.commit()
            grad_recompute_needed = True
        except ftplib.error_perm:
            pass  # master_schedule.csv not found on server — skip silently

        # courses.csv / master_schedule.csv can change how a course maps to a subject area,
        # so the Graduation Status summary table needs a refresh if either one landed.
        if grad_recompute_needed:
            _recompute_grad_subject_credits()

        # --- Download and process students_schedule.csv (optional) ---
        sched_buf = io.BytesIO()
        try:
            ftp.retrbinary(f'RETR {students_schedule_path}', sched_buf.write)
            sched_buf.seek(0)
            _sched_raw = sched_buf.read()
            try:
                _sched_text = _sched_raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                _sched_text = _sched_raw.decode('latin-1')
            sched_rows = list(csv.DictReader(_sched_text.splitlines()))
            sched_total = len(sched_rows)
            sched_enrolled, sched_dropped, sched_skip_no_student, sched_skip_no_course = _process_student_schedule_rows(sched_rows)
            sched_skip_parts = [
                p for p in (
                    _format_skip_summary('student not found', sched_skip_no_student),
                    _format_skip_summary('section not found', sched_skip_no_course),
                ) if p
            ]
            sched_skip_detail = ' '.join(sched_skip_parts) or None
            db.session.commit()
            db.session.add(BulkUploadLog(
                filename='[FTP Student Schedule] students_schedule.csv',
                uploaded_by_id=current_user.id,
                total_records=sched_total,
                users_added=sched_enrolled,
                users_updated=sched_dropped,
                status='success',
                error_message=sched_skip_detail
            ))
            db.session.commit()
        except ftplib.error_perm:
            pass  # students_schedule.csv not found on server — skip silently

        # --- Download and process parents.csv (optional) ---
        parents_buf = io.BytesIO()
        try:
            ftp.retrbinary(f'RETR {parents_path}', parents_buf.write)
            parents_buf.seek(0)
            _parents_raw = parents_buf.read()
            try:
                _parents_text = _parents_raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                _parents_text = _parents_raw.decode('latin-1')
            parents_rows = list(csv.DictReader(_parents_text.splitlines()))
            parents_total = len(parents_rows)
            parents_added, parents_updated, parents_skipped_missing_field, parents_skipped_no_student = _process_parents_rows(parents_rows)
            parents_skip_parts = [
                p for p in (
                    _format_skip_summary('missing a required field', parents_skipped_missing_field),
                    _format_skip_summary('student not found', parents_skipped_no_student),
                ) if p
            ]
            parents_skip_detail = ' '.join(parents_skip_parts) or None
            db.session.commit()
            db.session.add(BulkUploadLog(
                filename='[FTP Parents] parents.csv',
                uploaded_by_id=current_user.id,
                total_records=parents_total,
                users_added=parents_added,
                users_updated=parents_updated,
                status='success',
                error_message=parents_skip_detail
            ))
            db.session.commit()
        except ftplib.error_perm:
            pass  # parents.csv not found on server — skip silently

        # --- Download and process assessments.csv (optional) ---
        assess_buf = io.BytesIO()
        try:
            ftp.retrbinary(f'RETR {assessments_path}', assess_buf.write)
            _assess_raw = assess_buf.getvalue()
            try:
                _assess_text = _assess_raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                _assess_text = _assess_raw.decode('latin-1')
            assess_rows = list(csv.DictReader(_assess_text.splitlines()))
            assess_total = len(assess_rows)
            assess_added, assess_updated, _assess_skipped = _process_assessment_rows(assess_rows)
            db.session.commit()
            db.session.add(BulkUploadLog(
                filename='[FTP Assessments] assessments.csv',
                uploaded_by_id=current_user.id,
                total_records=assess_total,
                users_added=assess_added,
                users_updated=assess_updated,
                status='success'
            ))
            db.session.commit()
        except ftplib.error_perm:
            pass  # assessments.csv not found on server — skip silently

        # --- Download and process users.csv ---
        users_found = True
        try:
            user_buf = io.BytesIO()
            ftp.retrbinary(f'RETR {users_path}', user_buf.write)
        except ftplib.error_perm:
            users_found = False  # users.csv not found on server — skip silently

        ftp.quit()

        if users_found:
            user_buf.seek(0)
            _user_raw = user_buf.read()
            try:
                _user_text = _user_raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                _user_text = _user_raw.decode('latin-1')
            rows = list(csv.DictReader(_user_text.splitlines()))
            total_records = len(rows)

            # First pass: validate all rows and collect emails
            csv_emails = set()
            for row in rows:
                if not all([row.get('first_name'), row.get('last_name'), row.get('email'),
                            row.get('role_id'), row.get('site_name'), row.get('rm_num')]):
                    raise ValueError('Some rows in the CSV file are missing required fields.')
                site = Site.query.filter(_ci_equals(Site.site_name, row['site_name'])).first()
                if not site:
                    raise ValueError(f"Site '{row['site_name']}' not found. Please verify the CSV file.")
                csv_emails.add(row['email'].strip().lower())

            # Second pass: upsert users
            for row in rows:
                site = Site.query.filter(_ci_equals(Site.site_name, row['site_name'])).first()
                existing_user = User.query.filter_by(email_hash=hash_email(row['email'].strip(), secret_key)).first()
                if existing_user:
                    existing_user.first_name  = row['first_name']
                    existing_user.middle_name = row.get('middle_name') or None
                    existing_user.last_name   = row['last_name']
                    existing_user.rm_num      = row.get('rm_num') or existing_user.rm_num
                    existing_user.role_id     = int(row['role_id'])
                    existing_user.site_id     = site.id
                    existing_user.status      = row.get('status') or 'Active'
                    users_updated += 1
                else:
                    db.session.add(User(
                        first_name=row['first_name'],
                        middle_name=row.get('middle_name', None),
                        last_name=row['last_name'],
                        email=row['email'].strip(),
                        status=row.get('status', 'Active'),
                        password=generate_password_hash(secrets.token_urlsafe(16)),
                        must_change_password=True,
                        rm_num=row.get('rm_num', None),
                        role_id=row['role_id'],
                        site_id=site.id
                    ))
                    users_added += 1

            # Third pass: deactivate users absent from the CSV
            ftp_csv_hashes = {hash_email(e, secret_key) for e in csv_emails}
            # Admin accounts (and the user running the sync) are never swept — see
            # the matching note in bulk_upload_users().
            for user in User.query.filter(User.status == 'Active').all():
                if user.email_hash not in ftp_csv_hashes and not user.is_admin and user.id != current_user.id:
                    user.status = 'Inactive'
                    users_deactivated += 1

            db.session.commit()

            db.session.add(BulkUploadLog(
                filename='[FTP] users.csv',
                uploaded_by_id=current_user.id,
                total_records=total_records,
                users_added=users_added,
                users_updated=users_updated,
                status='success'
            ))
            db.session.commit()

        if users_found:
            msg = f'FTP import successful: {users_added} users added, {users_updated} updated.'
            if users_deactivated:
                msg += f' {users_deactivated} marked Inactive (not in file).'
        else:
            msg = 'FTP import successful.'
        if sites_total:
            msg += f' Sites: {sites_added} added, {sites_updated} updated.'
        if demographics_total:
            demo_msg = f' Demographics: {demographics_added} added, {demographics_updated} updated.'
            if demographics_skipped:
                demo_msg += f' {demographics_skipped} skipped.'
            msg += demo_msg
        if staff_total:
            msg += f' Staff: {staff_added} added, {staff_updated} updated.'
        if courses_total:
            msg += f' Courses: {courses_added} added, {courses_updated} updated.'
        if master_total:
            msg += f' Master Schedule: {master_added} added, {master_updated} updated.'
        if sched_total:
            sched_msg = f' Student Schedule: {sched_enrolled} enrolled, {sched_dropped} dropped.'
            if sched_skip_detail:
                sched_msg += ' ' + sched_skip_detail
            msg += sched_msg
        if parents_total:
            parents_msg = f' Parents: {parents_added} added, {parents_updated} updated.'
            if parents_skip_detail:
                parents_msg += ' ' + parents_skip_detail
            msg += parents_msg
        if assess_total:
            msg += f' Assessments: {assess_added} added, {assess_updated} updated.'
        flash(msg, 'success')

    except (ftplib.Error, OSError, EOFError, UnicodeDecodeError, ValueError) as e:
        db.session.rollback()
        if isinstance(e, ssl.SSLCertVerificationError):
            friendly = (f"The FTPS certificate for '{ftp_host}' could not be verified ({e.verify_message}). "
                        "If the server uses a private CA, set FTP_CA_BUNDLE to its CA file.")
        elif isinstance(e, socket.gaierror):
            friendly = f"Cannot reach FTP host '{ftp_host}'. Check that the hostname is correct and the server is reachable."
        elif isinstance(e, ConnectionRefusedError):
            friendly = f"Connection refused by '{ftp_host}:{port}'. Check the port number and that the FTP service is running."
        elif isinstance(e, TimeoutError):
            friendly = f"Connection to '{ftp_host}' timed out. The server may be down or blocked by a firewall."
        elif isinstance(e, ftplib.error_perm):
            msg_lower = str(e)
            if any(code in msg_lower for code in ('530', '331', '332')):
                friendly = 'FTP login failed. Check your username and password.'
            else:
                friendly = f'FTP error: {e}'
        else:
            friendly = str(e)
        try:
            db.session.add(BulkUploadLog(
                filename='[FTP] users.csv',
                uploaded_by_id=current_user.id,
                total_records=total_records,
                users_added=users_added,
                users_updated=users_updated,
                status='error',
                error_message=friendly
            ))
            db.session.commit()
        except Exception:
            db.session.rollback()
        flash(friendly, 'danger')

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f'FTP bulk upload unexpected error: {e}', exc_info=True)
        flash('An unexpected error occurred during the FTP import.', 'danger')

    return redirect(url_for('routes.upload_users'))


# ****************** Bulk Upload Sites (CSV) *******************************
@routes_blueprint.route('/bulk-upload-sites', methods=['POST'])
@login_required
def bulk_upload_sites():
    is_admin()

    if 'csvFile' not in request.files:
        flash('No file selected.', 'danger')
        return redirect(url_for('routes.upload_users') + '?tab=sites')

    file = request.files['csvFile']
    if not file or file.filename == '':
        flash('No file selected.', 'danger')
        return redirect(url_for('routes.upload_users') + '?tab=sites')

    if not file.filename.lower().endswith('.csv'):
        flash('Invalid file format. Please upload a CSV file.', 'danger')
        return redirect(url_for('routes.upload_users') + '?tab=sites')

    sites_added = sites_updated = total_records = 0
    filename = secure_filename(file.filename)

    try:
        stream = file.read().decode('utf-8')
        rows = list(csv.DictReader(stream.splitlines()))
        total_records = len(rows)
        if total_records == 0:
            flash('The CSV file is empty.', 'warning')
            return redirect(url_for('routes.upload_users') + '?tab=sites')

        sites_added, sites_updated = _process_sites_rows(rows)
        db.session.commit()

        db.session.add(BulkUploadLog(
            filename=f'[Sites] {filename}',
            uploaded_by_id=current_user.id,
            total_records=total_records,
            users_added=sites_added,
            users_updated=sites_updated,
            status='success'
        ))
        db.session.commit()
        flash(f'Sites import successful: {sites_added} added, {sites_updated} updated.', 'success')

    except UnicodeDecodeError as e:
        db.session.rollback()
        current_app.logger.error(f"Sites CSV encoding error for {filename}: {e}", exc_info=True)
        db.session.add(BulkUploadLog(
            filename=f'[Sites] {filename}',
            uploaded_by_id=current_user.id,
            total_records=total_records,
            users_added=sites_added,
            users_updated=sites_updated,
            status='error',
            error_message=str(e)
        ))
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
        flash('Sites import failed: file encoding not supported. Please save the CSV as UTF-8.', 'danger')

    except ValueError as e:
        db.session.rollback()
        db.session.add(BulkUploadLog(
            filename=f'[Sites] {filename}',
            uploaded_by_id=current_user.id,
            total_records=total_records,
            users_added=sites_added,
            users_updated=sites_updated,
            status='error',
            error_message=str(e)
        ))
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
        flash(f'Sites import failed: {e}', 'danger')

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f'Bulk upload sites unexpected error: {e}', exc_info=True)
        flash('An unexpected error occurred during the sites import.', 'danger')

    return redirect(url_for('routes.upload_users') + '?tab=sites')


# *********************************************************************
# ****************** Role Management Page *******************************
@routes_blueprint.route('/roles')
@login_required
def roles():
        # Mapping paths to page names
    page_names = {'/roles': 'Manage User Roles'}
    current_path = request.path
    current_page_name = page_names.get(current_path, 'Unknown Page')
    is_admin()  # Ensure only admins can access this route
    # Get the page number and per_page from the query parameters, default to 10 for per_page
    page, per_page, offset = _page_args()
    # Query the users
    total = Role.query.count()
    roles = Role.query.order_by(Role.id.asc()).offset(offset).limit(per_page).all()    
    # Set up pagination with Bootstrap 5 styling
    pagination = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')
    return render_template('roles.html', roles=roles, pagination=pagination, per_page=per_page, total=total, 
        current_path=current_path, 
        current_page_name=current_page_name
    )

# ****************** Add New Role Page *******************************
@routes_blueprint.route('/add_role', methods=['GET', 'POST'])
@login_required
def add_role():
            # Mapping paths to page names
    page_names = {'/add_role': 'New Role'}
    current_path = request.path
    current_page_name = page_names.get(current_path, 'Unknown Page')
    is_admin()  # Ensure only admins can access this route
    form = RoleForm()
    if form.validate_on_submit():
        # Check if a role with the same name already exists
        existing_role = Role.query.filter(_ci_equals(Role.role_name, form.role_name.data)).first()
        if existing_role:
            flash('This role already exists.', 'danger')
            return render_template('add_role.html', form=form)  # Re-render form with the error message
        # Create and add the new role
        new_role = Role(
            role_name=form.role_name.data
        )
        db.session.add(new_role)
        db.session.commit()
        flash('Role added successfully!', 'success')
        return redirect(url_for('routes.roles'))
    return render_template('add_role.html', form=form,
        current_path=current_path, 
        current_page_name=current_page_name)

# ****************** Edit Role Page *******************************
@routes_blueprint.route('/edit_role/<int:role_id>', methods=['GET', 'POST'])
@login_required
def edit_role(role_id):
    is_admin()  # Ensure only admins can access this route
    role = Role.query.get_or_404(role_id)
    if _is_system_role(role):
        flash('You are not allowed to edit this role.', 'danger')
        return redirect(url_for('routes.roles'))

    form = RoleForm(obj=role)
    if form.validate_on_submit():
        # Check for duplicate entries
        existing_role = Role.query.filter(_ci_equals(Role.role_name, form.role_name.data), Role.id != role.id).first()
        if existing_role:
            flash('This role already exists.', 'danger')
            return render_template('add_role.html', form=form)  # Re-render form with the error message
        # Check if there are any changes to the form
        if (
            role.role_name == form.role_name.data
        ):
            flash('No changes were made.', 'info')
            return render_template('edit_role.html', form=form, role=role)
        role.role_name = form.role_name.data
        db.session.commit()
        flash('Role updated successfully!', 'success')
        return redirect(url_for('routes.roles'))
    return render_template('edit_role.html', form=form, role=role)


# ****************** Delete Role Page *******************************
@routes_blueprint.route('/delete_role/<int:role_id>', methods=['POST'])
@login_required
def delete_role(role_id):
    is_admin()  # Ensure only admins can access this route

    role = Role.query.get_or_404(role_id)
    if _is_system_role(role):
        flash('You are not allowed to delete this role.', 'danger')
        return redirect(url_for('routes.roles'))
    # User.role_id is ON DELETE CASCADE at the DB level — deleting a role that's
    # still assigned would silently delete every one of those user accounts.
    assigned = User.query.filter_by(role_id=role.id).count()
    if assigned:
        flash(f'This role is still assigned to {assigned} user(s). Reassign them before deleting it.', 'danger')
        return redirect(url_for('routes.roles'))
    db.session.delete(role)
    db.session.commit()
    flash('Role deleted successfully!', 'warning')
    return redirect(url_for('routes.roles'))


# *********************************************************************
# ****************** Site Management Page *******************************
@routes_blueprint.route('/sites', methods=['GET'])
@login_required
def sites():
        # Mapping paths to page names
    page_names = {'/sites': 'Manage Sites'}
    current_path = request.path
    current_page_name = page_names.get(current_path, 'Unknown Page')
    is_admin()  # Ensure only admins can access this route
    # Get the page number and per_page from the query parameters, default to 10 for per_page
    page, per_page, offset = _page_args()
    # Query the users
    total = Site.query.count()
    sites = Site.query.order_by(Site.id.asc()).offset(offset).limit(per_page).all()
    # Set up pagination with Bootstrap 5 styling
    pagination = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')
    return render_template('sites.html', sites=sites, pagination=pagination, per_page=per_page, total=total, 
        current_path=current_path, 
        current_page_name=current_page_name
    )

# ****************** Add New Site Page *******************************
@routes_blueprint.route('/add_site', methods=['GET', 'POST'])
@login_required
def add_site():
            # Mapping paths to page names
    page_names = {'/add_site': 'New Site'}
    current_path = request.path
    current_page_name = page_names.get(current_path, 'Unknown Page')
    is_admin()  # Ensure only admins can access this route
    form = SiteForm()
    if form.validate_on_submit():
        # Check if a role with the same name already exists
        existing_site = Site.query.filter_by(site_cds=form.site_cds.data).first()
        if existing_site:
            flash('This site already exists.', 'danger')
            return render_template('add_site.html', form=form)  # Re-render form with the error message
        new_site = Site(
            site_name=form.site_name.data,
            site_acronyms=form.site_acronyms.data,
            site_code=form.site_code.data,
            site_cds=form.site_cds.data,
            site_address=form.site_address.data,
            site_type=form.site_type.data,
            grad_track=form.grad_track.data,
            site_city=form.site_city.data,
            site_state=form.site_state.data,
            site_zip=form.site_zip.data,
            principal_first_name=form.principal_first_name.data,
            principal_last_name=form.principal_last_name.data,
            principal_email=form.principal_email.data,
            principal_phone=form.principal_phone.data,
        )
        db.session.add(new_site)
        db.session.commit()
        flash('Site added successfully!', 'success')
        return redirect(url_for('routes.sites'))
    # Pass None for site to differentiate between add and edit
    return render_template('add_site.html', form=form,
        current_path=current_path, 
        current_page_name=current_page_name
    )


# ****************** Edit Site Page *******************************
@routes_blueprint.route('/edit_site/<int:site_id>', methods=['GET', 'POST'])
@login_required
def edit_site(site_id):
    is_admin()  # Ensure only admins can access this route
    site = Site.query.get_or_404(site_id)
    form = SiteForm(obj=site)
    if form.validate_on_submit():
        # Check if a role with the same name already exists
        existing_site = Site.query.filter(Site.site_cds == form.site_cds.data, Site.id != site.id).first()
        if existing_site:
            flash('This site already exists.', 'danger')
            return render_template('add_site.html', form=form)  # Re-render form with the error message
        # Check if there are any changes to the form
        if (
            site.site_name == form.site_name.data and
            site.site_acronyms == form.site_acronyms.data and
            site.site_code == form.site_code.data and
            site.site_cds == form.site_cds.data and
            site.site_address == form.site_address.data and
            site.site_type == form.site_type.data and
            site.grad_track == form.grad_track.data and
            site.site_city == form.site_city.data and
            site.site_state == form.site_state.data and
            site.site_zip == form.site_zip.data and
            site.principal_first_name == form.principal_first_name.data and
            site.principal_last_name == form.principal_last_name.data and
            site.principal_email == form.principal_email.data and
            site.principal_phone == form.principal_phone.data
        ):
            flash('No changes were made.', 'info')
            return render_template('edit_site.html', form=form, site=site)
        site.site_name = form.site_name.data
        site.site_acronyms = form.site_acronyms.data
        site.site_code = form.site_code.data
        site.site_cds = form.site_cds.data
        site.site_address = form.site_address.data
        site.site_type = form.site_type.data
        site.grad_track = form.grad_track.data
        site.site_city = form.site_city.data
        site.site_state = form.site_state.data
        site.site_zip = form.site_zip.data
        site.principal_first_name = form.principal_first_name.data
        site.principal_last_name = form.principal_last_name.data
        site.principal_email = form.principal_email.data
        site.principal_phone = form.principal_phone.data
        db.session.commit()
        flash('Site updated successfully!', 'success')
        return redirect(url_for('routes.sites'))
    return render_template('edit_site.html', form=form, site=site)

# ****************** Delete Site Page *******************************
@routes_blueprint.route('/delete_site/<int:site_id>', methods=['POST'])
@login_required
def delete_site(site_id):
    is_admin()  # Ensure only admins can access this route
    site = Site.query.get_or_404(site_id)
    # Every table below references site.id with ON DELETE CASCADE, so deleting a site
    # that's in use would silently wipe its users, students (and their interventions),
    # absences, teachers and courses. Only allow deleting an empty site.
    in_use = [(label, n) for label, n in (
        ('users',    User.query.filter_by(site_id=site.id).count()),
        ('students', Student.query.filter_by(site_id=site.id).count()),
        ('absences', Absence.query.filter_by(site_id=site.id).count()),
        ('teachers', Teacher.query.filter_by(site_id=site.id).count()),
        ('courses',  Course.query.filter_by(site_id=site.id).count()),
    ) if n]
    if in_use:
        detail = ', '.join(f'{n} {label}' for label, n in in_use)
        flash(f'This site still has {detail}. Reassign or remove them before deleting the site.', 'danger')
        return redirect(url_for('routes.sites'))
    db.session.delete(site)
    db.session.commit()
    flash('Site deleted successfully!', 'warning')
    return redirect(url_for('routes.sites'))


# *********************************************************************
# ****************** Notification Management Page *********************
@routes_blueprint.route('/notifications', methods=['GET'])
@login_required
def notifications():
        # Mapping paths to page names
    page_names = {'/notifications': 'Manage Notifications'}
    current_path = request.path
    current_page_name = page_names.get(current_path, 'Unknown Page')
    is_admin()  # Ensure only admins can access this route
    # Get the page number and per_page from the query parameters, default to 10 for per_page
    page, per_page, offset = _page_args()
    # Query the users
    total = Notification.query.count()
    notifications = Notification.query.offset(offset).limit(per_page).all()
    # Set up pagination with Bootstrap 5 styling
    pagination = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')
    return render_template('notifications.html', notifications=notifications, pagination=pagination, per_page=per_page, total=total, 
        current_path=current_path, 
        current_page_name=current_page_name
    )

# ****************** Add New Notification *********************
@routes_blueprint.route('/add_notification', methods=['GET', 'POST'])
@login_required
def add_notification():
    page_names = {'/add_notification': 'New Notification'}
    current_path = request.path
    current_page_name = page_names.get(current_path, 'Unknown Page')
    is_admin()  # Ensure only admins can access this route
    form = NotificationForm()
    if form.validate_on_submit():
        # Check if a notification with the same name already exists
        existing_notification = Notification.query.filter(_ci_equals(Notification.msg_name, form.msg_name.data)).first()
        if existing_notification:
            flash('This notification name already exists.', 'danger')
            return render_template('add_notification.html', form=form)  # Re-render form with the error message
        new_notification = Notification(
            msg_name=form.msg_name.data,
            msg_content=form.msg_content.data,
            msg_status="Inactive"
        )
        db.session.add(new_notification)
        db.session.commit()
        flash('Notification added successfully!', 'success')
        return redirect(url_for('routes.notifications'))
    # Pass None for notification to differentiate between add and edit
    return render_template('add_notification.html', form=form,
        current_path=current_path, 
        current_page_name=current_page_name
    )


# ****************** Edit Notification Page *********************
@routes_blueprint.route('/edit_notification/<int:notification_id>', methods=['GET', 'POST'])
@login_required
def edit_notification(notification_id):
    is_admin()  # Ensure only admins can access this route
    notification = Notification.query.get_or_404(notification_id)
    form = NotificationForm(obj=notification)

    if request.method == 'POST':
        # Capture original values before any mutation
        orig_name    = notification.msg_name
        orig_content = notification.msg_content
        orig_status  = notification.msg_status

        # Determine new status from checkbox
        new_status = 'Active' if request.form.get('msg_status') else 'Inactive'

        # Check for duplicate notification name
        existing_notification = Notification.query.filter(
            _ci_equals(Notification.msg_name, form.msg_name.data),
            Notification.id != notification.id
        ).first()
        if existing_notification:
            flash('This notification name already exists.', 'danger')
            return render_template('edit_notification.html', form=form, notification=notification)

        # Check if no changes were made
        if (
            orig_name    == form.msg_name.data and
            orig_content == form.msg_content.data and
            orig_status  == new_status
        ):
            flash('No changes were made.', 'info')
            return render_template('edit_notification.html', form=form, notification=notification)

        # Enforce only one active notification
        if new_status == 'Active':
            active_notification = Notification.query.filter_by(msg_status='Active').first()
            if active_notification and active_notification.id != notification.id:
                flash('Only one notification can be active at a time. Please deactivate the current notification before activating a new one. ', 'danger')
                return render_template('edit_notification.html', form=form, notification=notification)

        # Update and save changes
        notification.msg_name    = form.msg_name.data
        notification.msg_content = form.msg_content.data
        notification.msg_status  = new_status
        db.session.commit()
        flash('Notification updated successfully!', 'success')
        return redirect(url_for('routes.notifications'))

    return render_template('edit_notification.html', form=form, notification=notification)



# ****************** Toggle Notification Status *********************
@routes_blueprint.route('/toggle_notification/<int:notification_id>', methods=['POST'])
@login_required
def toggle_notification(notification_id):
    is_admin()
    notification = Notification.query.get_or_404(notification_id)
    if notification.msg_status == 'Active':
        notification.msg_status = 'Inactive'
    else:
        # Deactivate all others first, then activate this one
        Notification.query.filter(Notification.id != notification_id).update({'msg_status': 'Inactive'})
        notification.msg_status = 'Active'
    db.session.commit()
    return redirect(url_for('routes.notifications'))


# ****************** Delete Notification Page *********************
@routes_blueprint.route('/delete_notification/<int:notification_id>', methods=['POST'])
@login_required
def delete_notification(notification_id):
    is_admin()  # Ensure only admins can access this route
    notification = Notification.query.get_or_404(notification_id)
    db.session.delete(notification)
    db.session.commit()
    flash('Notification deleted successfully!', 'warning')
    return redirect(url_for('routes.notifications'))


_GRADE_LIST = ['TK', 'KN', '1', '2', '3', '4', '5', '6', '7', '8', '9', '10', '11', '12']


# =============================================================================
# STUDENTS
# =============================================================================

@routes_blueprint.route('/students', methods=['GET'])
@login_required
def students():
    page, per_page, offset = _page_args()
    search          = request.args.get('search', '').strip()
    _url_site       = request.args.get('site_filter', '').strip()
    site_filter     = _url_site if _url_site else session.get('active_site_filter', '')
    site_filter     = _clamp_site_filter(site_filter)
    grade_filter    = request.args.get('grade_filter', '').strip()
    subgroups       = [s.strip() for s in request.args.getlist('subgroup') if s.strip()]
    english_status  = [s.strip() for s in request.args.getlist('english_status') if s.strip()]
    gender_filters  = [s.strip() for s in request.args.getlist('gender') if s.strip()]
    status_filter   = session.get('active_status_filter', 'active')
    schoolyr_filter = session.get('active_schoolyr', '')

    _SUBGROUP_LABELS = {
        'homeless':           'Homeless / Dwelling',
        'frm':                'Free / Reduced Meal',
        'swd':                'Students with Disability',
        'no_ssid':            'Missing SSID',
        'foster':             'Foster Youth',
        'migrant':            'Migrant',
        'sed504':             '504 Plan',
        'no_english_status':  'Missing English Status',
    }

    query = Student.query
    query = _filter_by_status(query, status_filter, schoolyr_filter)
    if search:
        query = query.filter(
            db.or_(Student.first_name.ilike(f'%{search}%'),
                   Student.last_name.ilike(f'%{search}%'),
                   Student.student_id.ilike(f'%{search}%'))
        )
    if site_filter:
        query = query.filter(Student.site_id == site_filter)
    if grade_filter:
        query = query.filter(Student.grade == grade_filter)
    if subgroups:
        _sg_conditions = {
            'homeless':          db.and_(Student.dwelling.isnot(None), Student.dwelling != ''),
            'frm':               Student.frm_code.in_(['F', 'R']),
            'swd':               db.and_(Student.disability.isnot(None), Student.disability != ''),
            'foster':            Student.foster == True,
            'migrant':           Student.migrant == True,
            'sed504':            Student.sed504 == True,
            'no_ssid':           Student.ssid_hash.is_(None),
            'no_english_status': db.or_(Student.english_status.is_(None), Student.english_status == ''),
        }
        conditions = [_sg_conditions[sg] for sg in subgroups if sg in _sg_conditions]
        if conditions:
            query = query.filter(db.and_(*conditions))
    ethnicity_filter = request.args.get('ethnicity', '').strip()
    if english_status:
        query = query.filter(Student.english_status.in_(english_status))
    if ethnicity_filter:
        query = query.filter(Student.ethnicity == ethnicity_filter)
    if gender_filters:
        query = query.filter(Student.gender.in_(gender_filters))
    if schoolyr_filter:
        query = query.filter(Student.schoolyr == schoolyr_filter)
    query = _scope_students(query)

    subgroup_label = ' + '.join(_SUBGROUP_LABELS[sg] for sg in subgroups if sg in _SUBGROUP_LABELS)
    if english_status:
        subgroup_label = (subgroup_label + ' · ' if subgroup_label else '') + 'English Status: ' + ', '.join(english_status)

    total      = query.count()
    students_q = query.order_by(Student.last_name.asc(), Student.first_name.asc(), Student.id).offset(offset).limit(per_page).all()
    pagination = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')
    sites = Site.query.order_by(Site.site_name.asc()).all()

    return render_template('students.html',
        students=students_q, pagination=pagination, per_page=per_page,
        total=total, sites=sites, grades=_GRADE_LIST,
        current_page_name='Students',
        subgroups=subgroups, english_status=english_status, gender_filters=gender_filters, subgroup_label=subgroup_label,
        schoolyr_filter=schoolyr_filter)


_CSV_FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r')


def _csv_safe(value):
    """Neutralize spreadsheet formula injection (OWASP "CSV injection"): a text cell
    starting with = + - @ (or tab/CR) is executed as a formula when the export is
    opened in Excel/Sheets, and these values come from imported SIS CSVs. Prefixing a
    single quote makes the spreadsheet treat it as literal text."""
    if isinstance(value, str) and value.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + value
    return value


@routes_blueprint.route('/students/export/csv')
@login_required
def students_export_csv():
    import csv, io
    search          = request.args.get('search', '').strip()
    # session['active_site_filter'] is already restricted to one of the user's
    # allowed_site_ids by the before_request hook — only Admin/District
    # Administrator can export another site's (or all sites') data.
    site_filter     = session.get('active_site_filter', '')
    grade_filter    = request.args.get('grade_filter', '').strip()
    subgroups       = [s.strip() for s in request.args.getlist('subgroup') if s.strip()]
    english_status  = request.args.get('english_status', '').strip()
    status_filter   = session.get('active_status_filter', 'active')
    schoolyr_filter = session.get('active_schoolyr', '')

    query = Student.query
    query = _filter_by_status(query, status_filter, schoolyr_filter)
    if search:
        query = query.filter(db.or_(
            Student.first_name.ilike(f'%{search}%'),
            Student.last_name.ilike(f'%{search}%'),
            Student.student_id.ilike(f'%{search}%'),
        ))
    if site_filter:
        query = query.filter(Student.site_id == site_filter)
    if grade_filter:
        query = query.filter(Student.grade == grade_filter)
    if subgroups:
        _sg = {
            'homeless':          db.and_(Student.dwelling.isnot(None), Student.dwelling != ''),
            'frm':               Student.frm_code.in_(['F', 'R']),
            'swd':               db.and_(Student.disability.isnot(None), Student.disability != ''),
            'foster':            Student.foster == True,
            'migrant':           Student.migrant == True,
            'sed504':            Student.sed504 == True,
            'no_ssid':           Student.ssid_hash.is_(None),
            'no_english_status': db.or_(Student.english_status.is_(None), Student.english_status == ''),
        }
        conditions = [_sg[s] for s in subgroups if s in _sg]
        if conditions:
            query = query.filter(db.and_(*conditions))
    if english_status:
        query = query.filter(Student.english_status == english_status)
    if schoolyr_filter:
        query = query.filter(Student.schoolyr == schoolyr_filter)
    query = _scope_students(query)

    _eth = {'100':'Native American','200':'Asian','300':'Pacific Islander','400':'Filipino',
            '500':'Hispanic/Latino','600':'African American','700':'White','900':'Two or More Races'}
    _gen = {'M':'Male','F':'Female','X':'Non-Binary','U':'Unknown'}
    _frm = {'F':'Free','R':'Reduced','P':'Paid'}
    _el  = {'EO':'English Only','EL':'English Learner','IFEP':'IFEP','RFEP':'RFEP','TBD':'TBD'}

    rows = query.order_by(Student.last_name, Student.first_name).all()
    out  = io.StringIO()
    w    = csv.writer(out)
    w.writerow(['Last Name','First Name','Middle Name','Student ID','SSID','Grade','Gender',
                'Date of Birth','Grad Year','Ethnicity','English Status','FRM','Disability',
                'Foster','Migrant','Homeless','504 Plan','Site','School Year','Status'])
    for s in rows:
        w.writerow([_csv_safe(v) for v in [
            s.last_name, s.first_name, s.middle_name or '',
            s.student_id, s.ssid or '', s.grade,
            _gen.get(s.gender, s.gender or ''),
            s.date_of_birth or '', s.gradyr or '',
            _eth.get(s.ethnicity, s.ethnicity or ''),
            _el.get(s.english_status, s.english_status or ''),
            _frm.get(s.frm_code, s.frm_code or ''),
            s.disability or '',
            'Yes' if s.foster  else 'No',
            'Yes' if s.migrant else 'No',
            'Yes' if s.dwelling else 'No',
            'Yes' if s.sed504  else 'No',
            s.site.site_name, s.schoolyr or '', student_status(s),
        ]])
    db.session.add(AuditLog(
        user_id=current_user.id,
        action='student_export_csv',
        detail=f"site={site_filter or 'all'}; search={search!r}; subgroups={subgroups}; "
               f"grade={grade_filter or 'all'}; english_status={english_status or 'all'}; "
               f"status={status_filter}; schoolyr={schoolyr_filter or 'all'}",
        record_count=len(rows),
        ip_address=request.remote_addr,
    ))
    db.session.commit()

    resp = make_response(out.getvalue())
    resp.headers['Content-Disposition'] = 'attachment; filename=students_export.csv'
    resp.headers['Content-Type'] = 'text/csv; charset=utf-8'
    return resp


@routes_blueprint.route('/add_student', methods=['GET', 'POST'])
@login_required
def add_student():
    return redirect(url_for('routes.students'))


def _student_record_context(student):
    """Everything the student detail page and the printable profile show about one student:
    absences, incidents, grades, interventions, schedule dates, graduation credits, test
    results and Early Warning risk history. Caller must already have run
    require_student_access(student)."""
    student_absences = (Absence.query
                               .filter(Absence.ssid_hash == student.ssid_hash)
                               .order_by(Absence.school_yr.desc().nullslast(), Absence.abs_date.desc().nullslast(), Absence.id)
                               .all()) if student.ssid_hash else []
    student_incidents = (Incident.query
                                 .filter(Incident.sisid == student.ssid)
                                 .order_by(Incident.incident_date.desc().nullslast(), Incident.id)
                                 .all()) if student.ssid else []
    student_grade_records = (Grade.query
                                   .filter(Grade.grades_stuid == student.student_id)
                                   .order_by(Grade.grades_courseyr.desc().nullslast(), Grade.grades_term, Grade.grades_coursenum, Grade.id)
                                   .all())
    student_interventions = (Intervention.query
                                   .filter(Intervention.student_id == student.id)
                                   .order_by((Intervention.status == 'Active').desc(), Intervention.start_date.desc())
                                   .all())
    active_intervention_count = sum(1 for iv in student_interventions if iv.status == 'Active')
    course_dates = {
        r.course_id: (r.start_date, r.leave_date)
        for r in db.session.execute(
            student_course.select().where(student_course.c.student_id == student.id)
        ).all()
    }

    # Look up each grade record's real course (by site + section_id) so the Grades tab can show
    # the course name alongside the raw section id, not just the section id twice.
    pairs = {(r.grades_schoolid, r.grades_coursenum)
             for r in student_grade_records if r.grades_schoolid and r.grades_coursenum}
    course_map = {}
    if pairs:
        site_cds_set = {p[0] for p in pairs}
        for course, site_cds in (db.session.query(Course, Site.site_cds)
                                  .join(Site, Course.site_id == Site.id)
                                  .filter(Site.site_cds.in_(site_cds_set)).all()):
            course_map[(site_cds, course.section_id)] = course
    grade_course_names = {
        gr.id: course_map[(gr.grades_schoolid, gr.grades_coursenum)].course_name
        for gr in student_grade_records
        if (gr.grades_schoolid, gr.grades_coursenum) in course_map
    }

    org = db.session.get(Organization, 1)
    show_graduation_tab = bool(org and org.show_graduation and student.grade in _GRAD_HS_GRADES)
    grad_subject_rows = []
    grad_totals = None
    if show_graduation_tab:
        from collections import defaultdict

        requirements = _load_grad_requirements()

        # Same rules as the Graduation Status dashboard: only credits through the active school
        # year count, and credits beyond a subject's requirement count toward the catch-all.
        yr_filter = session.get('active_schoolyr', '')
        track = (student.site.grad_track if student.site else None) or 'standard'
        completed = defaultdict(float)
        for gr in student_grade_records:
            if yr_filter and (gr.grades_courseyr or '')[:9] > yr_filter:
                continue
            course = course_map.get((gr.grades_schoolid, gr.grades_coursenum))
            subject = _grad_subject_for_course(course.department if course else None,
                                                course.course_name if course else None, requirements)
            completed[subject] += float(gr.grades_credcomp or 0)

        # In-progress: currently-active enrollments for the active school year with no grade posted yet
        graded_sections = {(gr.grades_schoolid, gr.grades_coursenum)
                            for gr in student_grade_records if gr.grades_courseyr == yr_filter}
        in_progress = defaultdict(float)
        for course in student.active_courses:
            if (course.site.site_cds, course.section_id) in graded_sections:
                continue
            subject = _grad_subject_for_course(course.department, course.course_name, requirements)
            in_progress[subject] += float(course.credits or 0)

        spill = sum(max(completed.get(r.subject_name, 0.0) - _grad_credits_for(r, track), 0.0)
                    for r in requirements if not r.is_catch_all)
        catch_all = next((r.subject_name for r in requirements if r.is_catch_all), None)
        tot_req = tot_comp = tot_prog = tot_rem = 0.0
        for req in requirements:
            required = _grad_credits_for(req, track)
            comp = completed.get(req.subject_name, 0.0)
            if req.subject_name == catch_all:
                comp += spill
            elif comp > required:
                comp = required  # the excess is shown under the catch-all instead
            prog = in_progress.get(req.subject_name, 0.0)
            rem  = max(required - comp - prog, 0.0)
            pct  = round(min(comp / required, 1.0) * 100, 1) if required else 0.0
            grad_subject_rows.append({
                'subject': req.subject_name, 'required': required, 'completed': round(comp, 2),
                'in_progress': round(prog, 2), 'remaining': round(rem, 2), 'pct': pct,
            })
            tot_req += required; tot_comp += comp; tot_prog += prog; tot_rem += rem
        grad_totals = {
            'required': round(tot_req, 2), 'completed': round(tot_comp, 2),
            'in_progress': round(tot_prog, 2), 'remaining': round(tot_rem, 2),
        }

    student_assessments = (Assessment.query
                           .filter(Assessment.student_id == student.student_id)
                           .order_by(Assessment.schoolyr.desc(), Assessment.test_name,
                                     Assessment.subject, Assessment.test_window)
                           .all())
    risk_snapshots = (RiskSnapshot.query
                      .filter(RiskSnapshot.student_id == student.student_id)
                      .order_by(RiskSnapshot.snapshot_date)
                      .all())
    unexcused_count = len({a.abs_date for a in student_absences
                           if a.school_yr == student.schoolyr and a.absence_type in ('U', 'T')})

    return dict(student=student,
                student_absences=student_absences,
                student_incidents=student_incidents,
                student_interventions=student_interventions,
                active_intervention_count=active_intervention_count,
                student_grade_records=student_grade_records,
                grade_course_names=grade_course_names,
                course_dates=course_dates,
                show_graduation_tab=show_graduation_tab,
                grad_subject_rows=grad_subject_rows,
                grad_totals=grad_totals,
                student_assessments=student_assessments,
                risk_snapshots=risk_snapshots,
                unexcused_count=unexcused_count,
                level_label=_level_label)


def _student_for_active_year(student_id):
    """Load a student by PK, then follow the global School Year filter to that student's
    row for the active year when one exists (student rows are per school year)."""
    student = Student.query.get_or_404(student_id)

    # Student rows are per school year (unique on (student_id, schoolyr)), so the
    # numeric PK in the URL pins this page to one specific year's snapshot. If the
    # global School Year filter has since moved to a different year, transparently
    # follow it to that same student's row for the active year, when one exists —
    # otherwise the page would silently ignore the filter like every other route
    # does NOT (see "Student records are per school year" in CLAUDE.md).
    schoolyr_filter = session.get('active_schoolyr', '')
    if schoolyr_filter and student.schoolyr != schoolyr_filter:
        sibling = Student.query.filter(
            Student.student_id == student.student_id,
            Student.schoolyr == schoolyr_filter,
        ).first()
        if sibling:
            student = sibling
        else:
            flash(f'No {schoolyr_filter} record exists for this student — showing {student.schoolyr}.', 'warning')

    return student


@routes_blueprint.route('/student/<int:student_id>', methods=['GET'])
@login_required
def student_details(student_id):
    student = _student_for_active_year(student_id)
    require_student_access(student)
    return render_template('student_details.html',
                           current_page_name=f'{student.first_name} {student.last_name}',
                           **_student_record_context(student))


@routes_blueprint.route('/student/<int:student_id>/profile', methods=['GET'])
@login_required
def student_profile(student_id):
    """One-page printable student profile for SST/IEP/504 meetings and parent conferences.
    Logged to AuditLog: it puts a student's whole education record on paper."""
    student = _student_for_active_year(student_id)
    require_student_access(student)
    ctx = _student_record_context(student)

    ews = _compute_ews_rows(student.schoolyr, [student]) if student.schoolyr else []
    ctx['ews'] = ews[0] if ews else None
    ctx['year_absences'] = [a for a in ctx['student_absences'] if a.school_yr == student.schoolyr]
    ctx['year_incidents'] = [i for i in ctx['student_incidents'] if i.schoolyr == student.schoolyr]
    ctx['year_grades'] = [gr for gr in ctx['student_grade_records'] if gr.grades_courseyr == student.schoolyr]
    ctx['latest_assessments'] = [a for a in ctx['student_assessments']
                                 if a.schoolyr == (ctx['student_assessments'][0].schoolyr
                                                   if ctx['student_assessments'] else None)]
    ctx['printed_at'] = datetime.now()
    ctx['ethnicity_label'] = _EQUITY_ETHNICITY_MAP.get(student.ethnicity or '', student.ethnicity)
    ctx['org'] = db.session.get(Organization, 1)

    db.session.add(AuditLog(
        user_id=current_user.id,
        action='student_profile_view',
        detail=f'student_id={student.student_id}; schoolyr={student.schoolyr}',
        record_count=1,
        ip_address=request.remote_addr,
    ))
    db.session.commit()

    return render_template('student_profile.html',
                           current_page_name=f'Profile: {student.first_name} {student.last_name}', **ctx)


# =============================================================================
# STUDENT GRADES
# =============================================================================

@routes_blueprint.route('/student-grades', methods=['GET'])
@login_required
def student_grades():
    page, per_page, offset = _page_args()
    search        = request.args.get('search', '').strip()
    site_filter   = session.get('active_site_filter', '')
    schoolyr      = session.get('active_schoolyr', '') or _default_schoolyr()
    term_filter   = request.args.get('term', '').strip()
    grade_filter  = request.args.get('grade_letter', '').strip()
    course_filter = request.args.get('course', '').strip()
    has_criteria  = bool(search or term_filter or grade_filter or course_filter)

    if has_criteria:
        # Student is one row per (student_id, schoolyr) — joining on student_id alone
        # repeated every grade once per year the student has a record, and let the
        # site filter match a prior year's site. Pin the join to the same year.
        query = (db.session.query(Grade, Student)
                 .join(Student, db.and_(Student.student_id == Grade.grades_stuid,
                                        Student.schoolyr == schoolyr))
                 .filter(Grade.grades_courseyr == schoolyr))

        if search:
            query = query.filter(db.or_(
                Student.first_name.ilike(f'%{search}%'),
                Student.last_name.ilike(f'%{search}%'),
                Student.student_id.ilike(f'%{search}%'),
            ))
        if site_filter:
            query = query.filter(Student.site_id == site_filter)
        query = _scope_students(query)
        if term_filter:
            query = query.filter(Grade.grades_term == term_filter)
        if grade_filter:
            query = query.filter(Grade.grades_grade == grade_filter)
        if course_filter:
            query = query.filter(Grade.grades_coursenum == course_filter)

        total   = query.count()
        results = (query.order_by(Student.last_name, Student.first_name, Grade.grades_coursenum, Grade.grades_term, Grade.id)
                   .offset(offset).limit(per_page).all())
    else:
        total   = 0
        results = []
    pagination = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')

    terms   = [r[0] for r in db.session.query(Grade.grades_term).filter_by(grades_courseyr=schoolyr).distinct().order_by(Grade.grades_term).all()]
    courses = [r[0] for r in db.session.query(Grade.grades_coursenum).filter_by(grades_courseyr=schoolyr).distinct().order_by(Grade.grades_coursenum).all()]

    return render_template('student_grades.html',
        results=results, pagination=pagination, per_page=per_page,
        total=total, terms=terms, courses=courses,
        term_filter=term_filter, grade_filter=grade_filter, course_filter=course_filter,
        current_page_name='Student Grades',
    )


# =============================================================================
# DEMOGRAPHICS DASHBOARD
# =============================================================================

@routes_blueprint.route('/demographics')
@login_required
def demographics():

    site_filter   = session.get('active_site_filter', '')
    yr_filter     = session.get('active_schoolyr', '')
    status_filter = session.get('active_status_filter', 'active')
    snap_date_str = session.get('active_snap_date', '')

    # Parse snapshot date
    snap_date = None
    if snap_date_str:
        try:
            snap_date = datetime.strptime(snap_date_str, '%Y-%m-%d').date()
        except ValueError:
            snap_date_str = ''

    # Reference date: snapshot date if provided, otherwise today.
    ref_date = snap_date or datetime.now().date()

    def _date_filter(q):
        return _filter_by_status(q, status_filter, yr_filter, ref_date)

    base = _date_filter(Student.query)
    if site_filter:
        base = base.filter(Student.site_id == site_filter)
    if yr_filter:
        base = base.filter(Student.schoolyr == yr_filter)

    def agg(col):
        q = _date_filter(db.session.query(col, func.count(Student.id)))
        if site_filter:
            q = q.filter(Student.site_id == site_filter)
        if yr_filter:
            q = q.filter(Student.schoolyr == yr_filter)
        return q.group_by(col).all()

    total = base.count()

    # KPI counts
    eo_count      = base.filter_by(english_status='EO').count()
    el_count      = base.filter_by(english_status='EL').count()
    ifep_count    = base.filter_by(english_status='IFEP').count()
    rfep_count    = base.filter_by(english_status='RFEP').count()
    homeless_count = base.filter(Student.dwelling.isnot(None), Student.dwelling != '').count()
    tbd_count      = base.filter(Student.ssid_hash.is_(None)).count()
    frm_count     = base.filter(Student.frm_code.in_(['F', 'R'])).count()
    swd_count     = base.filter(Student.disability.isnot(None), Student.disability != '').count()
    foster_count  = base.filter_by(foster=True).count()
    migrant_count = base.filter_by(migrant=True).count()
    sed504_count  = base.filter_by(sed504=True).count()

    # Ethnicity
    _eth_map = {
        '100': 'Native American', '200': 'Asian', '300': 'Pacific Islander',
        '400': 'Filipino', '500': 'Hispanic/Latino', '600': 'African American',
        '700': 'White', '900': 'Two or More Races',
    }
    eth_rows = agg(Student.ethnicity)
    ethnicity_table_data = [
        (r[0] or '', _eth_map.get(r[0], r[0] or 'Unknown'), r[1]) for r in
        sorted(eth_rows, key=lambda x: x[1], reverse=True)
    ]

    # Gender
    _gen_map = {'M': 'Male', 'F': 'Female', 'X': 'Non-Binary', 'U': 'Unknown'}
    gen_rows      = agg(Student.gender)
    gender_labels = [_gen_map.get(r[0], r[0] or 'Unknown') for r in gen_rows]
    gender_counts = [r[1] for r in gen_rows]

    # Grade (ordered)
    _grade_order = ['TK', 'KN', '1', '2', '3', '4', '5', '6', '7', '8', '9', '10', '11', '12']
    grade_dict   = {r[0]: r[1] for r in agg(Student.grade)}
    _g_labels    = [g for g in _grade_order if g in grade_dict]
    grade_labels = _g_labels
    grade_counts = [grade_dict[g] for g in _g_labels]

    # Enrollment by site — respects year & date filters but ignores site filter
    site_q = _date_filter(
        db.session.query(Site.id, Site.site_acronyms, func.count(Student.id))
        .join(Student, Site.id == Student.site_id)
    )
    if yr_filter:
        site_q = site_q.filter(Student.schoolyr == yr_filter)
    site_table_data = site_q.group_by(Site.id, Site.site_acronyms).order_by(Site.site_acronyms).all()
    site_grand_total = sum(r[2] for r in site_table_data)

    return render_template('dashboard/demographics.html',
        current_page_name='Demographics',
        snap_date_str=snap_date_str,
        total=total, eo_count=eo_count, el_count=el_count, ifep_count=ifep_count, rfep_count=rfep_count,
        homeless_count=homeless_count, tbd_count=tbd_count, frm_count=frm_count, swd_count=swd_count,
        foster_count=foster_count, migrant_count=migrant_count, sed504_count=sed504_count,
        ethnicity_table_data=ethnicity_table_data,
        gender_labels=gender_labels, gender_counts=gender_counts,
        grade_labels=grade_labels, grade_counts=grade_counts,
        site_table_data=site_table_data, site_grand_total=site_grand_total,
    )


# =============================================================================
# ENROLLMENT DASHBOARD
# =============================================================================

@routes_blueprint.route('/enrollment')
@login_required
def enrollment():
    from datetime import date as _date

    site_filter   = session.get('active_site_filter', '')
    yr_filter     = session.get('active_schoolyr', '')
    status_filter = session.get('active_status_filter', 'active')
    snap_date_str = session.get('active_snap_date', '')

    snap_date = None
    if snap_date_str:
        try:
            snap_date = datetime.strptime(snap_date_str, '%Y-%m-%d').date()
        except ValueError:
            snap_date_str = ''

    ref_date = snap_date or _date.today()

    def _status_filter(q):
        return _filter_by_status(q, status_filter, yr_filter, ref_date)

    base = _status_filter(Student.query)
    if site_filter:
        base = base.filter(Student.site_id == site_filter)
    if yr_filter:
        base = base.filter(Student.schoolyr == yr_filter)

    total = base.count()

    # Teacher-to-student ratio
    teacher_q = Teacher.query.filter_by(status='Active')
    if site_filter:
        teacher_q = teacher_q.filter(Teacher.site_id == site_filter)
    teacher_count = teacher_q.count()
    teacher_ratio = f"1:{round(total / teacher_count)}" if teacher_count else '—'

    # Max students per course
    course_enrollment_q = (
        db.session.query(Course.id, func.count(Student.id).label('cnt'))
        .join(student_course, student_course.c.course_id == Course.id)
        .join(Student, Student.id == student_course.c.student_id)
        .filter(Course.status == 'Active',
                # Year-end leave dates count as still in the class, like year-end exits.
                db.or_(student_course.c.leave_date.is_(None),
                       student_course.c.leave_date >= _enrollment_dates(yr_filter)[1]))
    )
    if yr_filter:  # a section holds every year's student rows; count this year's only
        course_enrollment_q = course_enrollment_q.filter(Student.schoolyr == yr_filter)
    if site_filter:
        course_enrollment_q = course_enrollment_q.filter(Course.site_id == site_filter)
    course_counts = course_enrollment_q.group_by(Course.id).all()
    max_students_per_course = max((r.cnt for r in course_counts), default=0)

    # Subgroup KPIs
    el_count      = base.filter(Student.english_status == 'EL').count()
    frm_count     = base.filter(Student.frm_code.in_(['F', 'R'])).count()
    homeless_count = base.filter(Student.dwelling.isnot(None), Student.dwelling != '').count()
    swd_count     = base.filter(Student.disability.isnot(None), Student.disability != '').count()
    foster_count  = base.filter_by(foster=True).count()
    migrant_count = base.filter_by(migrant=True).count()
    sed504_count  = base.filter_by(sed504=True).count()

    def pct(n):
        return round(n / total * 100, 1) if total else 0.0

    subgroup_data = [
        ('English Learner',        el_count,      pct(el_count)),
        ('Free / Reduced Meal',    frm_count,     pct(frm_count)),
        ('Students w/ Disability', swd_count,     pct(swd_count)),
        ('Homeless',               homeless_count, pct(homeless_count)),
        ('Foster',                 foster_count,  pct(foster_count)),
        ('Migrant',                migrant_count, pct(migrant_count)),
        ('504 Plan',               sed504_count,  pct(sed504_count)),
    ]

    # Year-over-year enrollment — students enrolled now, or at the end of each finished year
    all_yrs = sorted(set(
        r[0] for r in db.session.query(Student.schoolyr)
        .filter(Student.schoolyr.isnot(None), Student.schoolyr != '').all()
    ))
    yoy_rows = []
    for yr in all_yrs:
        cnt = Student.query.filter(Student.schoolyr == yr, *_enrolled_in_year(yr)).count()
        yoy_rows.append((yr, cnt))

    yoy_labels = [r[0] for r in yoy_rows]
    yoy_counts = [r[1] for r in yoy_rows]

    # Determine previous school year
    prev_yr = None
    yoy_change = None
    yoy_change_pct = None
    if len(yoy_rows) >= 2 and yr_filter:
        yoy_dict = {r[0]: r[1] for r in yoy_rows}
        if yr_filter in yoy_dict:
            yrs = sorted(yoy_dict.keys())
            idx = yrs.index(yr_filter)
            if idx > 0:
                prev_yr    = yrs[idx - 1]
                # Same site and Students filter as this year's total
                prev_q = _filter_by_status(Student.query, status_filter, prev_yr).filter(Student.schoolyr == prev_yr)
                if site_filter:
                    prev_q = prev_q.filter(Student.site_id == site_filter)
                prev_total = prev_q.count()
                yoy_change = total - prev_total
                yoy_change_pct = round(yoy_change / prev_total * 100, 1) if prev_total else None

    # Grade breakdown
    _grade_order = ['TK', 'KN', '1', '2', '3', '4', '5', '6', '7', '8', '9', '10', '11', '12']
    grade_dict = {r[0]: r[1] for r in
                  base.with_entities(Student.grade, func.count(Student.id)).group_by(Student.grade).all()}

    prev_grade_dict = {}
    if prev_yr:
        prev_grade_q = _filter_by_status(db.session.query(Student.grade, func.count(Student.id)),
                                         status_filter, prev_yr).filter(Student.schoolyr == prev_yr)
        if site_filter:
            prev_grade_q = prev_grade_q.filter(Student.site_id == site_filter)
        prev_grade_dict = {r[0]: r[1] for r in prev_grade_q.group_by(Student.grade).all()}

    grade_keys = [g for g in _grade_order if g in grade_dict]
    grade_table_data = [
        (g, grade_dict[g], grade_dict[g] - prev_grade_dict.get(g, grade_dict[g]))
        for g in grade_keys
    ]

    # Ethnicity breakdown
    _eth_map = {
        '100': 'Native American', '200': 'Asian', '300': 'Pacific Islander',
        '400': 'Filipino', '500': 'Hispanic/Latino', '600': 'African American',
        '700': 'White', '900': 'Two or More Races',
    }
    eth_rows = (base.with_entities(Student.ethnicity, func.count(Student.id))
                .group_by(Student.ethnicity).all())
    ethnicity_table_data = sorted(
        [(_eth_map.get(r[0], r[0] or 'Unknown'), r[1], pct(r[1])) for r in eth_rows],
        key=lambda x: x[1], reverse=True
    )

    # Enrollment by site — current year
    site_base = _status_filter(
        db.session.query(Site.site_acronyms, func.count(Student.id))
        .join(Student, Site.id == Student.site_id)
    )
    if yr_filter:
        site_base = site_base.filter(Student.schoolyr == yr_filter)
    curr_site_rows = site_base.group_by(Site.id, Site.site_acronyms).order_by(Site.site_acronyms).all()

    # Previous year enrollment by site
    prev_site_dict = {}
    if prev_yr:
        prev_site_q = (_filter_by_status(db.session.query(Site.site_acronyms, func.count(Student.id))
                                         .join(Student, Site.id == Student.site_id),
                                         status_filter, prev_yr)
                       .filter(Student.schoolyr == prev_yr)
                       .group_by(Site.id, Site.site_acronyms).all())
        prev_site_dict = {r[0]: r[1] for r in prev_site_q}

    # Build site table: (acronym, current_count, change)
    site_table_data = [
        (acronym, cnt, cnt - prev_site_dict.get(acronym, cnt))
        for acronym, cnt in curr_site_rows
    ]

    return render_template('dashboard/enrollment.html',
        current_page_name='Enrollment',
        total=total, el_count=el_count, frm_count=frm_count,
        teacher_ratio=teacher_ratio, max_students_per_course=max_students_per_course,
        yoy_change=yoy_change, yoy_change_pct=yoy_change_pct,
        subgroup_data=subgroup_data,
        grade_table_data=grade_table_data,
        ethnicity_table_data=ethnicity_table_data,
        site_table_data=site_table_data,
        yoy_labels=yoy_labels, yoy_counts=yoy_counts,
        yr_filter=yr_filter,
    )


# =============================================================================
# EARLY WARNING SYSTEM
# =============================================================================

# ---------------------------------------------------------------------------------------------
# Early Warning scoring — shared by the dashboard, the weekly RiskSnapshot job, and the
# printable student profile, so all three always agree on a student's score.
# ---------------------------------------------------------------------------------------------
_EWS_ABS_THRESHOLD     = 10
_EWS_INC_THRESHOLD     = 3
_EWS_CHRONIC_THRESHOLD = 18
_EWS_F_CAP             = 3     # 3+ F's in the year scores as maximally severe on the academic component
# Composite risk score (0-100): each component is scaled 0-100 against a "severe" cap, then
# combined with fixed weights — attendance and academics matter twice as much as a single
# behavior incident count, since those two are stronger predictors of not graduating on time.
_EWS_RISK_WEIGHTS = {'attendance': 0.4, 'academic': 0.4, 'behavior': 0.2}
# Academic component floor for a student whose most recent CAASPP ELA or Math result is
# Level 1 (Standard Not Met). Deliberately half-weight: on its own it adds 20 points (still
# "On Track"), so test scores raise a student who is also struggling on grades/attendance
# without flooding Medium risk with every Level 1 scorer.
_EWS_CAASPP_NOT_MET_SCORE = 50


def _ews_scale(value, cap):
    return round(max(0.0, min(100.0, value / cap * 100)), 1) if cap > 0 else 0.0


def _ews_bucket(risk_score):
    if risk_score >= 67:
        return 'high'
    if risk_score >= 34:
        return 'medium'
    return 'on_track'


def _prev_schoolyr(yr):
    """'2025-2026' -> '2024-2025'. Returns None if yr isn't in that format."""
    try:
        start, end = yr.split('-')
        return f'{int(start) - 1}-{int(end) - 1}'
    except (ValueError, AttributeError):
        return None


def _latest_caaspp_levels(schoolyr):
    """{student_id: {'ELA': level, 'Math': level}} using each student's most recent CAASPP
    result from this school year or the one before (spring scores arrive over the summer,
    so during most of a school year the newest available result is last year's)."""
    years = [y for y in (schoolyr, _prev_schoolyr(schoolyr)) if y]
    rows = (Assessment.query
            .with_entities(Assessment.student_id, Assessment.schoolyr, Assessment.subject,
                           Assessment.performance_level)
            .filter(Assessment.test_name == 'CAASPP', Assessment.subject.in_(['ELA', 'Math']),
                    Assessment.schoolyr.in_(years), Assessment.performance_level.isnot(None))
            .all())
    best = {}
    for r in rows:
        key = (r.student_id, r.subject)
        if key not in best or r.schoolyr > best[key][0]:
            best[key] = (r.schoolyr, r.performance_level)
    levels = defaultdict(dict)
    for (stu, subject), (_, level) in best.items():
        levels[stu][subject] = level
    return levels


def _compute_ews_rows(schoolyr, students):
    """Score `students` (Student rows for `schoolyr`) and return one dict per student."""
    if not students:
        return []
    # Absence is keyed by ssid_hash (the blind index); Incident.sisid stays a plain column.
    # Scoring a handful of students (the printable profile) narrows each query to just them;
    # a whole school's worth is cheaper as one grouped pass over the year than a huge IN list.
    narrow = len(students) <= 200
    abs_q = db.session.query(Absence.ssid_hash, func.count(Absence.id)).filter(Absence.school_yr == schoolyr)
    inc_q = db.session.query(Incident.sisid, func.count(Incident.id)).filter(Incident.schoolyr == schoolyr)
    grd_q = (db.session.query(Grade.grades_stuid, func.count(Grade.id))
             .filter(Grade.grades_courseyr == schoolyr, Grade.grades_grade == 'F'))
    if narrow:
        abs_q = abs_q.filter(Absence.ssid_hash.in_([s.ssid_hash for s in students if s.ssid_hash]))
        inc_q = inc_q.filter(Incident.sisid.in_([s.ssid for s in students if s.ssid]))
        grd_q = grd_q.filter(Grade.grades_stuid.in_([s.student_id for s in students]))
    abs_counts = dict(abs_q.group_by(Absence.ssid_hash).all())
    inc_counts = dict(inc_q.group_by(Incident.sisid).all())
    f_counts   = dict(grd_q.group_by(Grade.grades_stuid).all())
    caaspp = _latest_caaspp_levels(schoolyr)
    active_iv_counts = dict(
        db.session.query(Intervention.student_id, func.count(Intervention.id))
        .filter(Intervention.student_id.in_([s.id for s in students]), Intervention.status == 'Active')
        .group_by(Intervention.student_id).all()
    )
    site_names = {s.id: s.site_name for s in Site.query.with_entities(Site.id, Site.site_name).all()}

    rows = []
    for s in students:
        absences  = abs_counts.get(s.ssid_hash or '', 0)
        incidents = inc_counts.get(s.ssid or '', 0)
        f_count   = f_counts.get(s.student_id, 0)
        levels    = caaspp.get(s.student_id, {})
        caaspp_not_met = any(lvl == 1 for lvl in levels.values())

        att_score = _ews_scale(absences,  _EWS_ABS_THRESHOLD * 1.5)
        beh_score = _ews_scale(incidents, _EWS_INC_THRESHOLD * 1.5)
        acd_score = max(_ews_scale(f_count, _EWS_F_CAP),
                        _EWS_CAASPP_NOT_MET_SCORE if caaspp_not_met else 0.0)
        risk_score = round(
            att_score * _EWS_RISK_WEIGHTS['attendance'] +
            acd_score * _EWS_RISK_WEIGHTS['academic'] +
            beh_score * _EWS_RISK_WEIGHTS['behavior'], 1
        )
        rows.append({
            'student':   s,
            'site_name': site_names.get(s.site_id, ''),
            'absences':  absences,
            'incidents': incidents,
            'f_count':   f_count,
            'has_f':     f_count > 0,
            'caaspp':    levels,
            'att_flag':  absences  >= _EWS_ABS_THRESHOLD,
            'beh_flag':  incidents >= _EWS_INC_THRESHOLD,
            'grd_flag':  f_count > 0 or caaspp_not_met,
            'att_score': att_score,
            'acd_score': acd_score,
            'beh_score': beh_score,
            'risk':      _ews_bucket(risk_score),
            'risk_score': risk_score,
            'open_interventions': active_iv_counts.get(s.id, 0),
        })
    return rows


def _active_students_query(schoolyr, today=None):
    return Student.query.filter(*_enrolled_in_year(schoolyr, today), Student.schoolyr == schoolyr)


def _snapshot_schoolyr():
    """School year the weekly snapshot job scores: the Organization's configured current
    year, else the newest year with student records."""
    org = db.session.get(Organization, 1)
    if org and org.current_school_year:
        return org.current_school_year
    row = (db.session.query(Student.schoolyr)
           .filter(Student.schoolyr.isnot(None), Student.schoolyr != '')
           .order_by(Student.schoolyr.desc()).first())
    return row[0] if row else _default_schoolyr()


def _take_risk_snapshot(schoolyr=None, snapshot_date=None):
    """Save today's Early Warning score for every active student district-wide. Re-running
    on the same day replaces that day's rows, so it's safe to run more than once (e.g. the
    button after the weekly job, or several gunicorn workers firing the same cron job).
    Returns the number of students saved."""
    from datetime import date as _date
    from sqlalchemy.exc import IntegrityError
    schoolyr = schoolyr or _snapshot_schoolyr()
    snapshot_date = snapshot_date or _date.today()
    rows = _compute_ews_rows(schoolyr, _active_students_query(schoolyr).all())
    try:
        RiskSnapshot.query.filter_by(schoolyr=schoolyr, snapshot_date=snapshot_date).delete()
        db.session.bulk_save_objects([
            RiskSnapshot(
                student_id=r['student'].student_id, schoolyr=schoolyr,
                site_id=r['student'].site_id, snapshot_date=snapshot_date,
                risk_score=r['risk_score'], attendance_score=r['att_score'],
                academic_score=r['acd_score'], behavior_score=r['beh_score'],
                absences=r['absences'], incidents=r['incidents'], f_count=r['f_count'],
            ) for r in rows
        ])
        db.session.commit()
    except IntegrityError:
        # Another worker wrote the same day's snapshot at the same moment — theirs stands.
        db.session.rollback()
        return 0
    return len(rows)


def _risk_baseline(schoolyr, days_back=7):
    """(baseline_date, {student_id: risk_score}) from the newest snapshot at least
    `days_back` days old, or (None, {}) if there isn't one yet."""
    from datetime import date as _date, timedelta
    cutoff = _date.today() - timedelta(days=days_back)
    base_date = (db.session.query(func.max(RiskSnapshot.snapshot_date))
                 .filter(RiskSnapshot.schoolyr == schoolyr, RiskSnapshot.snapshot_date <= cutoff)
                 .scalar())
    if not base_date:
        return None, {}
    scores = dict(db.session.query(RiskSnapshot.student_id, RiskSnapshot.risk_score)
                  .filter(RiskSnapshot.schoolyr == schoolyr, RiskSnapshot.snapshot_date == base_date)
                  .all())
    return base_date, scores


_EWS_RISING_POINTS = 10  # "Rising risk" filter: score up at least this much since the baseline


@routes_blueprint.route('/early-warning')
@login_required
def early_warning():
    schoolyr     = session.get('active_schoolyr', '') or _default_schoolyr()
    site_filter  = session.get('active_site_filter', '')
    risk_filter  = request.args.get('risk_filter',  '').strip()
    grade_filter = request.args.get('grade_filter', '').strip()
    page, per_page, _ = _page_args()

    sq = _active_students_query(schoolyr)
    if site_filter:
        sq = sq.filter(Student.site_id == site_filter)
    if grade_filter:
        sq = sq.filter(Student.grade == grade_filter)
    sq = _scope_students(sq)
    ews_rows = _compute_ews_rows(schoolyr, sq.all())

    # Trend: change since the newest weekly snapshot at least 7 days old.
    baseline_date, baseline_scores = _risk_baseline(schoolyr)
    for r in ews_rows:
        base = baseline_scores.get(r['student'].student_id)
        r['trend'] = round(r['risk_score'] - base, 1) if base is not None else None

    chronic_count = sum(1 for r in ews_rows if r['absences'] >= _EWS_CHRONIC_THRESHOLD)
    rising_count  = sum(1 for r in ews_rows if r['trend'] is not None and r['trend'] >= _EWS_RISING_POINTS)

    if risk_filter == 'chronic':
        ews_rows = [r for r in ews_rows if r['absences'] >= _EWS_CHRONIC_THRESHOLD]
    elif risk_filter == 'rising':
        ews_rows = [r for r in ews_rows if r['trend'] is not None and r['trend'] >= _EWS_RISING_POINTS]
    elif risk_filter:
        ews_rows = [r for r in ews_rows if r['risk'] == risk_filter]

    if risk_filter == 'rising':
        ews_rows.sort(key=lambda r: (-r['trend'], r['student'].last_name))
    else:
        ews_rows.sort(key=lambda r: (-r['risk_score'], r['student'].last_name))

    high_count     = sum(1 for r in ews_rows if r['risk'] == 'high')
    medium_count   = sum(1 for r in ews_rows if r['risk'] == 'medium')
    on_track_count = sum(1 for r in ews_rows if r['risk'] == 'on_track')
    total          = len(ews_rows)

    offset     = (page - 1) * per_page
    ews_page   = ews_rows[offset: offset + per_page]
    pagination = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')

    last_snapshot = (db.session.query(func.max(RiskSnapshot.snapshot_date))
                     .filter(RiskSnapshot.schoolyr == schoolyr).scalar())

    return render_template('early_warning.html',
        ews_rows=ews_page,
        high_count=high_count,
        medium_count=medium_count,
        chronic_count=chronic_count,
        rising_count=rising_count,
        rising_points=_EWS_RISING_POINTS,
        on_track_count=on_track_count,
        total=total,
        per_page=per_page,
        pagination=pagination,
        risk_filter=risk_filter,
        grade_filter=grade_filter,
        grades=_GRADE_LIST,
        baseline_date=baseline_date,
        last_snapshot=last_snapshot,
        current_page_name='Early Warning System',
    )


@routes_blueprint.route('/early-warning/snapshot', methods=['POST'])
@login_required
def take_risk_snapshot():
    """Save today's risk scores now, instead of waiting for the weekly job."""
    if not current_user.has_all_site_access:
        abort(403)
    n = _take_risk_snapshot()
    if n:
        flash(f'Saved today\'s risk scores for {n} students. Trends compare against snapshots at least a week old.', 'success')
    else:
        flash('No snapshot was saved (no active students, or one was being saved at the same moment).', 'info')
    return redirect(url_for('routes.early_warning'))


# =============================================================================
# INTERVENTIONS (MTSS / RTI TRACKING)
# =============================================================================

_INTERVENTION_TIERS      = ['Tier 1', 'Tier 2', 'Tier 3']
_INTERVENTION_CATEGORIES = ['Attendance', 'Behavior', 'Academic']


@routes_blueprint.route('/interventions', methods=['GET'])
@login_required
def interventions():
    page, per_page, offset = _page_args()
    search           = request.args.get('search', '').strip()
    tier_filter      = request.args.get('tier_filter', '').strip()
    category_filter  = request.args.get('category_filter', '').strip()
    status_filter    = request.args.get('status_filter', '').strip()
    site_filter      = session.get('active_site_filter', '')

    query = Intervention.query.join(Student, Intervention.student_id == Student.id)
    if search:
        query = query.filter(db.or_(
            Student.first_name.ilike(f'%{search}%'),
            Student.last_name.ilike(f'%{search}%'),
            Student.student_id.ilike(f'%{search}%'),
        ))
    if tier_filter:
        query = query.filter(Intervention.tier == tier_filter)
    if category_filter:
        query = query.filter(Intervention.category == category_filter)
    if status_filter:
        query = query.filter(Intervention.status == status_filter)
    if site_filter:
        query = query.filter(Student.site_id == site_filter)
    query = _scope_students(query)

    total = query.count()
    rows = (query.order_by((Intervention.status == 'Active').desc(), Intervention.start_date.desc(), Intervention.id)
                 .offset(offset).limit(per_page).all())
    pagination = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')

    active_q = Intervention.query.filter(Intervention.status == 'Active')
    if site_filter:
        active_q = active_q.join(Student, Intervention.student_id == Student.id).filter(Student.site_id == site_filter)
    if _teacher_student_ids() is not None:
        if not site_filter:
            active_q = active_q.join(Student, Intervention.student_id == Student.id)
        active_q = _scope_students(active_q)
    active_count = active_q.count()

    return render_template('interventions.html',
        rows=rows, pagination=pagination, per_page=per_page, total=total,
        active_count=active_count,
        search=search, tier_filter=tier_filter, category_filter=category_filter, status_filter=status_filter,
        tiers=_INTERVENTION_TIERS, categories=_INTERVENTION_CATEGORIES,
        current_page_name='Interventions')


@routes_blueprint.route('/interventions/add/<int:student_id>', methods=['GET', 'POST'])
@login_required
def add_intervention(student_id):
    student = Student.query.get_or_404(student_id)
    require_student_access(student)
    form = InterventionForm()
    if form.validate_on_submit():
        db.session.add(Intervention(
            student_id=student.id,
            tier=form.tier.data,
            category=form.category.data,
            description=form.description.data.strip(),
            start_date=form.start_date.data,
            end_date=form.end_date.data,
            status=form.status.data,
            outcome=form.outcome.data or None,
            notes=form.notes.data.strip() if form.notes.data else None,
            created_by_id=current_user.id,
        ))
        db.session.commit()
        flash('Intervention logged successfully!', 'success')
        return redirect(url_for('routes.student_details', student_id=student.id) + '#pane-interventions')
    return render_template('add_intervention.html', form=form, student=student)


@routes_blueprint.route('/interventions/edit/<int:intervention_id>', methods=['GET', 'POST'])
@login_required
def edit_intervention(intervention_id):
    intervention = Intervention.query.get_or_404(intervention_id)
    require_student_access(intervention.student)
    form = InterventionForm(obj=intervention)
    if form.validate_on_submit():
        intervention.tier        = form.tier.data
        intervention.category    = form.category.data
        intervention.description = form.description.data.strip()
        intervention.start_date  = form.start_date.data
        intervention.end_date    = form.end_date.data
        intervention.status      = form.status.data
        intervention.outcome     = form.outcome.data or None
        intervention.notes       = form.notes.data.strip() if form.notes.data else None
        db.session.commit()
        flash('Intervention updated successfully!', 'success')
        return redirect(url_for('routes.student_details', student_id=intervention.student_id) + '#pane-interventions')
    return render_template('edit_intervention.html', form=form, intervention=intervention, student=intervention.student)


@routes_blueprint.route('/interventions/delete/<int:intervention_id>', methods=['POST'])
@login_required
def delete_intervention(intervention_id):
    intervention = Intervention.query.get_or_404(intervention_id)
    require_student_access(intervention.student)
    student_id = intervention.student_id
    db.session.delete(intervention)
    db.session.commit()
    flash('Intervention deleted successfully!', 'warning')
    return redirect(url_for('routes.student_details', student_id=student_id) + '#pane-interventions')


# =============================================================================
# GRADUATION STATUS DASHBOARD
# =============================================================================

_GRAD_HS_GRADES = ['9', '10', '11', '12']
_GRAD_GRADE_IDX = {'9': 1, '10': 2, '11': 3, '12': 4}
_GRAD_STATUS_ORDER = ['Credit Deficient', 'Behind', 'On Track', 'Graduated']


def _grad_expected_fraction(grade, start_grade, end_grade, progress=1.0):
    """How much of a subject's credits should typically be done by now, based on the grade
    span it's normally taken in — not a blanket 1/4-per-year split of the whole requirement.
    E.g. Algebra I ('9'-'9') is expected 100% done by the end of 9th grade; CTE ('12'-'12') is
    expected 0% done until senior year; Social Science ('10'-'12') ramps up from sophomore year.
    `progress` is how much of the current grade's year is done (0, 0.5 or 1 — see
    _grad_year_progress()), so a student isn't expected to have this year's credits in October."""
    g = _GRAD_GRADE_IDX.get(grade)
    s = _GRAD_GRADE_IDX.get(start_grade) or 1
    e = _GRAD_GRADE_IDX.get(end_grade) or 4
    if g is None:
        return 1.0
    years_done = (g - 1) + progress
    return min(max((years_done - (s - 1)) / (e - s + 1), 0.0), 1.0)


_GRAD_GRADE_POSTING_GRACE = timedelta(days=14)


def _grad_year_progress(schoolyr, today=None):
    """How much of `schoolyr`'s credits should have been posted by `today`: 0 before the first
    semester's grades are in, 0.5 after mid-year, 1 once the year is over (any past year).
    Credits post at term ends, not daily, so this steps rather than ramping. Uses the
    dates entered in Data Integration, else an estimate of Aug 15 to Jun 10. Each step waits two weeks after the term ends for grades to be posted."""
    today = today or datetime.now().date()
    try:
        start_yr, end_yr = (int(p) for p in (schoolyr or '').split('-'))
    except ValueError:
        return 1.0
    first, last = (_saved_school_year(schoolyr)
                   or (datetime(start_yr, 8, 15).date(), datetime(end_yr, 6, 10).date()))
    if today >= last + _GRAD_GRADE_POSTING_GRACE:
        return 1.0
    if today >= first + (last - first) / 2 + _GRAD_GRADE_POSTING_GRACE:
        return 0.5
    return 0.0


def _grad_subject_rows(requirements, track, grade, completed_by_subject, progress):
    """Per-subject rows for one student: required, completed, expected-by-now.

    * Credits beyond a subject's requirement count toward the catch-all (Electives), as a
      transcript audit does: a third year of Spanish is still an elective credit.
    * The catch-all (Electives) isn't paced on its own: electives fill whatever periods the
      required courses leave, so how many a student has by a given grade varies. It is judged
      instead by total credits earned against the overall pace (total required x the share of
      high school done) — 'pace_completed'/'pace_expected', used by _grad_classify().
    'credits' is the raw total earned (no double counting from the spill-over)."""
    rows, spill, catch_all = [], 0.0, None
    for r in requirements:
        required = _grad_credits_for(r, track)
        done = float(completed_by_subject.get(r.subject_name, 0.0))
        row = {'name': r.subject_name, 'required': required, 'completed': done,
               'expected': required * _grad_expected_fraction(grade, r.start_grade, r.end_grade, progress)}
        if r.is_catch_all and catch_all is None:
            catch_all = row
        else:
            spill += max(done - required, 0.0)
        rows.append(row)
    credits = sum(r['completed'] for r in rows)
    if catch_all is not None:
        catch_all['completed'] += spill
        overall_pace = _grad_expected_fraction(grade, '9', '12', progress)
        catch_all['expected'] = catch_all['required'] * overall_pace
        catch_all['pace_completed'] = credits
        catch_all['pace_expected'] = sum(r['required'] for r in rows) * overall_pace
    return rows, credits


def _grad_completed_by_student(student_ids, schoolyr):
    """{student_id: {subject: credits}} from the StudentSubjectCredits cache, counting only
    credits from `schoolyr` and earlier — a past year's view must not include credits the
    student earned afterwards. Rows with an unknown year ('') always count."""
    from collections import defaultdict
    out = defaultdict(lambda: defaultdict(float))
    if not student_ids:
        return out
    _ensure_grad_subject_credits()
    q = (StudentSubjectCredits.query
         .filter(StudentSubjectCredits.student_id.in_(set(student_ids)))
         .with_entities(StudentSubjectCredits.student_id, StudentSubjectCredits.subject_name,
                        StudentSubjectCredits.credits))
    if schoolyr:
        q = q.filter(StudentSubjectCredits.schoolyr <= schoolyr)
    for stuid, subject, credits in q.all():
        out[stuid][subject] += float(credits or 0)
    return out


def _grad_classify(subject_rows):
    """Classify using the subject area furthest behind its own grade-paced target — not just
    total credits — so a student can't be marked 'Graduated'/'On Track' by stacking Electives
    while missing a required subject like English or Algebra I. `subject_rows` entries carry
    a precomputed 'expected' credit amount (required * grade-span-aware pace)."""
    if all(r['completed'] >= r['required'] for r in subject_rows if r['required'] > 0):
        return 'Graduated'

    ratios = []
    for r in subject_rows:
        if r['required'] <= 0 or r['completed'] >= r['required']:
            continue
        done, expected = r.get('pace_completed', r['completed']), r.get('pace_expected', r['expected'])
        if expected <= 0:
            continue  # not due yet — doesn't count against the student
        ratios.append(done / expected)
    worst_ratio = min(ratios) if ratios else 1.0

    if worst_ratio >= 1.0:
        return 'On Track'
    elif worst_ratio >= 0.75:
        return 'Behind'
    return 'Credit Deficient'


def _load_grad_requirements():
    """Admin-configured subject-area rows for the Graduation tab, in display/matching order."""
    return GraduationRequirement.query.order_by(GraduationRequirement.sort_order, GraduationRequirement.id).all()


def _grad_credits_for(req_row, track):
    """Credits required for a subject row under a given Site.grad_track ('standard'/'continuation').
    Continuation falls back to the standard amount when no override is set for that subject."""
    if track == 'continuation' and req_row.credits_required_continuation is not None:
        return float(req_row.credits_required_continuation)
    return float(req_row.credits_required or 0)


def _grad_status_by_student(students, schoolyr):
    """{student_id: Graduated/On Track/Behind/Credit Deficient} for `students` (rows with
    student_id, grade, site_id) in `schoolyr`, classified exactly as the Graduation Status
    dashboard does: per-subject, paced by grade and date, track-aware, from the cache."""
    requirements = _load_grad_requirements()
    if not students or not requirements:
        return {}
    site_track = {s.id: s.grad_track for s in Site.query.with_entities(Site.id, Site.grad_track).all()}
    completed = _grad_completed_by_student([s.student_id for s in students], schoolyr)
    progress = _grad_year_progress(schoolyr)
    out = {}
    for s in students:
        track = site_track.get(s.site_id) or 'standard'
        rows, _ = _grad_subject_rows(requirements, track, s.grade, completed[s.student_id], progress)
        out[s.student_id] = _grad_classify(rows)
    return out


def _grad_subject_for_course(department, course_name, requirements):
    """Match a course to a subject-area row: department (if set) must match, name must
    contain a keyword (if set) and must not contain an exclude-keyword (if set).
    Falls back to whichever row is marked as the catch-all."""
    dept = (department or '').strip()
    name = (course_name or '').upper()
    catch_all = None
    for req in requirements:
        if req.is_catch_all:
            catch_all = catch_all or req
            continue
        if req.department_list and dept not in req.department_list:
            continue
        if req.keyword_list and not any(kw.upper() in name for kw in req.keyword_list):
            continue
        if req.exclude_keyword_list and any(kw.upper() in name for kw in req.exclude_keyword_list):
            continue
        return req.subject_name
    return catch_all.subject_name if catch_all else None


_GRAD_UNCLASSIFIED_SUBJECT = 'Unclassified'


def _recompute_grad_subject_credits():
    """Rebuild the StudentSubjectCredits summary table from the raw Grade + Course data.

    This does the same per-course subject classification the dashboard used to do live on every
    page view, but runs it once here instead — call it after grades.csv uploads, course data
    changes (department/course_name drive subject matching), or GraduationRequirement edits,
    all of which can change how a grade's credits get bucketed into a subject area.
    """
    from collections import defaultdict

    requirements = _load_grad_requirements()

    grade_records = (
        Grade.query
        .with_entities(Grade.grades_stuid, Grade.grades_schoolid, Grade.grades_coursenum,
                       Grade.grades_courseyr, Grade.grades_credcomp)
        .all()
    )

    pairs = {(r.grades_schoolid, r.grades_coursenum) for r in grade_records if r.grades_schoolid and r.grades_coursenum}
    course_map = {}
    if pairs:
        site_cds_set = {p[0] for p in pairs}
        for course, site_cds in (db.session.query(Course, Site.site_cds)
                                  .join(Site, Course.site_id == Site.id)
                                  .filter(Site.site_cds.in_(site_cds_set)).all()):
            course_map[(site_cds, course.section_id)] = course

    course_subject_map = {
        key: (_grad_subject_for_course(course.department, course.course_name, requirements) or _GRAD_UNCLASSIFIED_SUBJECT)
        for key, course in course_map.items()
    }
    no_course_subject = _grad_subject_for_course(None, None, requirements) or _GRAD_UNCLASSIFIED_SUBJECT

    totals = defaultdict(float)
    for r in grade_records:
        subject = course_subject_map.get((r.grades_schoolid, r.grades_coursenum), no_course_subject)
        totals[(r.grades_stuid, subject, (r.grades_courseyr or '')[:9])] += float(r.grades_credcomp or 0)

    existing = {(row.student_id, row.subject_name, row.schoolyr): row for row in StudentSubjectCredits.query.all()}
    seen = set()
    for (stuid, subject, yr), credits in totals.items():
        seen.add((stuid, subject, yr))
        row = existing.get((stuid, subject, yr))
        if row:
            row.credits = round(credits, 2)
        else:
            db.session.add(StudentSubjectCredits(student_id=stuid, subject_name=subject, schoolyr=yr,
                                                 credits=round(credits, 2)))

    # Drop rows that no longer have any matching grade data (subject renamed/deleted, grades removed)
    for key, row in existing.items():
        if key not in seen:
            db.session.delete(row)

    db.session.commit()


def _ensure_grad_subject_credits():
    """Build the credits cache if it's empty while grades exist (e.g. right after the migration
    that added its school-year column, which clears it)."""
    if (db.session.query(StudentSubjectCredits.id).first() is None
            and db.session.query(Grade.id).first() is not None):
        _recompute_grad_subject_credits()


# ****************** Graduation Settings (subject-area requirements) *******************************
@routes_blueprint.route('/graduation-settings')
@login_required
def graduation_settings():
    is_admin()
    requirements = _load_grad_requirements()
    total_credits = sum(float(r.credits_required or 0) for r in requirements)
    total_credits_continuation = sum(_grad_credits_for(r, 'continuation') for r in requirements)
    return render_template('graduation_settings.html',
        requirements=requirements, total_credits=round(total_credits, 2),
        total_credits_continuation=round(total_credits_continuation, 2),
        current_page_name='Graduation Settings')


@routes_blueprint.route('/graduation-settings/add', methods=['GET', 'POST'])
@login_required
def add_graduation_requirement():
    is_admin()
    form = GraduationRequirementForm()
    course_departments = sorted({c.department for c in Course.query.with_entities(Course.department).all() if c.department})
    form.departments.choices = [(d, d) for d in course_departments]
    if form.validate_on_submit():
        existing = GraduationRequirement.query.filter(_ci_equals(GraduationRequirement.subject_name, form.subject_name.data)).first()
        if existing:
            flash('A subject area with this name already exists.', 'danger')
            return render_template('add_graduation_requirement.html', form=form)
        db.session.add(GraduationRequirement(
            subject_name=form.subject_name.data.strip(),
            credits_required=form.credits_required.data,
            credits_required_continuation=form.credits_required_continuation.data,
            departments=','.join(form.departments.data) or None,
            name_keywords=form.name_keywords.data.strip() or None,
            name_exclude_keywords=form.name_exclude_keywords.data.strip() or None,
            is_catch_all=form.is_catch_all.data,
            sort_order=form.sort_order.data or 0,
            start_grade=form.start_grade.data,
            end_grade=form.end_grade.data,
        ))
        db.session.commit()
        _recompute_grad_subject_credits()
        flash('Subject area added successfully!', 'success')
        return redirect(url_for('routes.graduation_settings'))
    return render_template('add_graduation_requirement.html', form=form)


@routes_blueprint.route('/graduation-settings/edit/<int:req_id>', methods=['GET', 'POST'])
@login_required
def edit_graduation_requirement(req_id):
    is_admin()
    requirement = GraduationRequirement.query.get_or_404(req_id)
    # departments is excluded from obj= population here — SelectMultipleField expects a list,
    # but Model.departments is a raw comma string, which would otherwise get iterated character
    # by character. Set explicitly below instead.
    form = GraduationRequirementForm(obj=requirement, departments=[])
    course_departments = sorted({c.department for c in Course.query.with_entities(Course.department).all() if c.department})
    # Union with whatever this row already has, so a legacy/renamed department value that's no
    # longer on any course still shows up (and stays selected) instead of silently disappearing.
    form.departments.choices = [(d, d) for d in sorted(set(course_departments) | set(requirement.department_list))]
    if request.method == 'GET':
        form.departments.data = requirement.department_list
    if form.validate_on_submit():
        existing = GraduationRequirement.query.filter(
            _ci_equals(GraduationRequirement.subject_name, form.subject_name.data),
            GraduationRequirement.id != requirement.id,
        ).first()
        if existing:
            flash('A subject area with this name already exists.', 'danger')
            return render_template('edit_graduation_requirement.html', form=form, requirement=requirement)
        requirement.subject_name = form.subject_name.data.strip()
        requirement.credits_required = form.credits_required.data
        requirement.credits_required_continuation = form.credits_required_continuation.data
        requirement.departments = ','.join(form.departments.data) or None
        requirement.name_keywords = form.name_keywords.data.strip() or None
        requirement.name_exclude_keywords = form.name_exclude_keywords.data.strip() or None
        requirement.is_catch_all = form.is_catch_all.data
        requirement.sort_order = form.sort_order.data or 0
        requirement.start_grade = form.start_grade.data
        requirement.end_grade = form.end_grade.data
        db.session.commit()
        _recompute_grad_subject_credits()
        flash('Subject area updated successfully!', 'success')
        return redirect(url_for('routes.graduation_settings'))
    return render_template('edit_graduation_requirement.html', form=form, requirement=requirement)


@routes_blueprint.route('/graduation-settings/delete/<int:req_id>', methods=['POST'])
@login_required
def delete_graduation_requirement(req_id):
    is_admin()
    requirement = GraduationRequirement.query.get_or_404(req_id)
    db.session.delete(requirement)
    db.session.commit()
    _recompute_grad_subject_credits()
    flash('Subject area deleted successfully!', 'warning')
    return redirect(url_for('routes.graduation_settings'))


@routes_blueprint.route('/graduation-status')
@login_required
def graduation_status():
    from collections import defaultdict

    yr_filter     = session.get('active_schoolyr', '')
    site_filter   = session.get('active_site_filter', '')
    status_filter = request.args.get('status_filter', '').strip()
    grade_filter  = request.args.get('grade_filter', '').strip()
    page, per_page, offset = _page_args()

    org = db.session.get(Organization, 1)
    requirements  = _load_grad_requirements()

    # Two credit-target sets — 'standard' and 'continuation' (Site.grad_track) — since a
    # continuation school typically requires fewer credits per subject. Requirement rows,
    # subject matching, and start/end grade pacing stay shared across both tracks; only the
    # credits-required target differs (GraduationRequirement.credits_required_continuation).
    subj_required_by_track = {
        track: {r.subject_name: _grad_credits_for(r, track) for r in requirements}
        for track in ('standard', 'continuation')
    }
    manual_total_by_track = {
        'standard':     float(org.grad_credits_required) if org and org.grad_credits_required else 220.0,
        'continuation': float(org.grad_credits_required_continuation) if org and org.grad_credits_required_continuation
                         else (float(org.grad_credits_required) if org and org.grad_credits_required else 220.0),
    }
    if org and org.grad_auto_calculate_credits:
        required_by_track = {
            track: sum(subj_required_by_track[track].values()) or manual_total_by_track[track]
            for track in ('standard', 'continuation')
        }
    else:
        required_by_track = manual_total_by_track

    site_track = {s.id: s.grad_track for s in Site.query.with_entities(Site.id, Site.grad_track).all()}

    # Base student query — HS students enrolled now, or at the end of a finished year
    sq = Student.query.filter(
        *_enrolled_in_year(yr_filter),
        Student.grade.in_(_GRAD_HS_GRADES),
    )
    if yr_filter:
        sq = sq.filter(Student.schoolyr == yr_filter)
    if site_filter:
        sq = sq.filter(Student.site_id == site_filter)
    if grade_filter:
        sq = sq.filter(Student.grade == grade_filter)
    students = sq.all()

    # Completed credits per student, broken down by subject area, through the selected school year.
    # Read from the StudentSubjectCredits summary table (kept in sync by _recompute_grad_subject_credits,
    # called after grades.csv/courses.csv/master_schedule.csv uploads and GraduationRequirement edits)
    # instead of re-summing the raw Grade table here — that table can run into the hundreds of
    # thousands of rows for a district's full grade history, and doing that work on every single
    # dashboard view was what made this page slow to load.
    student_subject_completed = _grad_completed_by_student([s.student_id for s in students], yr_filter)
    progress = _grad_year_progress(yr_filter)

    site_names = {s.id: s.site_name for s in Site.query.with_entities(Site.id, Site.site_name).all()}

    rows = []
    grade_status_counts = defaultdict(lambda: defaultdict(int))
    for s in students:
        track = site_track.get(s.site_id) or 'standard'
        required = required_by_track[track]
        subject_rows, credits = _grad_subject_rows(requirements, track, s.grade,
                                                   student_subject_completed.get(s.student_id, {}), progress)
        missing  = [r['name'] for r in subject_rows if r['completed'] < r['required']]
        expected = sum(r['expected'] for r in subject_rows)
        status   = _grad_classify(subject_rows)
        grade_status_counts[s.grade][status] += 1
        rows.append({
            'student':         s,
            'site_name':       site_names.get(s.site_id, ''),
            'track':           track,
            'credits':         round(credits, 1),
            'required':        round(required, 1),
            'expected':        round(expected, 1),
            'pct':             round(min(credits / required, 1.0) * 100, 1) if required else 0.0,
            'status':          status,
            'missing_subjects': missing,
        })

    status_counts = defaultdict(int)
    for r in rows:
        status_counts[r['status']] += 1

    # Charts/totals above stay site-wide; the student table is limited to a Teacher's own students.
    rows = [r for r in rows if _student_visible(r['student'])]
    if status_filter:
        rows = [r for r in rows if r['status'] == status_filter]

    rows.sort(key=lambda r: r['pct'])

    total      = len(rows)
    rows_page  = rows[offset: offset + per_page]
    pagination = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')

    on_track_pct = round(
        (status_counts['On Track'] + status_counts['Graduated']) / len(students) * 100, 1
    ) if students else 0.0

    status_labels   = _GRAD_STATUS_ORDER
    status_data     = [status_counts.get(st, 0) for st in _GRAD_STATUS_ORDER]
    grade_labels    = _GRAD_HS_GRADES
    grade_datasets  = {
        st: [grade_status_counts[g].get(st, 0) for g in _GRAD_HS_GRADES]
        for st in _GRAD_STATUS_ORDER
    }

    # Cohort Progression — the CA Dashboard's cohort Graduation Rate concept, tracking the
    # oldest 9th-grade cohort with data on hand forward year by year. Becomes a true 4-year
    # graduation rate automatically once a 4th year of demographics.csv is uploaded.
    earliest_yr = db.session.query(func.min(Student.schoolyr)).filter(Student.grade == '9').scalar()
    cohort = _cohort_progression(earliest_yr) if earliest_yr else None

    return render_template('dashboard/graduation.html',
        current_page_name='Graduation Status',
        total=total,
        total_students=len(students),
        credits_required=required_by_track['standard'],
        status_counts=status_counts,
        on_track_pct=on_track_pct,
        status_filter=status_filter,
        grade_filter=grade_filter,
        grades=_GRAD_HS_GRADES,
        rows=rows_page,
        per_page=per_page,
        pagination=pagination,
        status_labels=status_labels,
        status_data=status_data,
        grade_labels=grade_labels,
        grade_datasets=grade_datasets,
        cohort=cohort,
    )


# =============================================================================
# ENROLLMENT K-6 AVAILABILITY
# =============================================================================

def _section_enrollment_counts(course_ids, schoolyr):
    """{course_id: students currently enrolled} counting only `schoolyr`'s student rows.
    Course has no school-year column, so each year's students_schedule.csv links that
    year's Student rows to the same section — counting every link (course.active_students)
    adds up all the years. A blank `schoolyr` counts every year."""
    if not course_ids:
        return {}
    q = (db.session.query(student_course.c.course_id, func.count(student_course.c.student_id))
         .join(Student, Student.id == student_course.c.student_id)
         .filter(student_course.c.course_id.in_(list(course_ids)), student_course.c.leave_date.is_(None)))
    if schoolyr:
        q = q.filter(Student.schoolyr == schoolyr)
    return dict(q.group_by(student_course.c.course_id).all())


@routes_blueprint.route('/enrollment-k6')
@login_required
def enrollment_k6():
    _grade_order = ['TK', 'KN', '1', '2', '3', '4', '5', '6']

    yr_filter = session.get('active_schoolyr', '')

    # Only elementary grades (TK–6) that have at least one active course
    all_grades = sorted(
        set(c.grade_level for c in Course.query.filter_by(status='Active').all()
            if c.grade_level in _grade_order),
        key=lambda g: _grade_order.index(g)
    )

    grade_filter = request.args.get('grade', all_grades[0] if all_grades else '')

    # Honor the global Site filter (already clamped to the user's allowed sites by
    # set_session_defaults) — previously every site's sections and teachers were listed.
    site_filter = session.get('active_site_filter', '')
    sites_q = Site.query.order_by(Site.site_name)
    if site_filter:
        sites_q = sites_q.filter(Site.id == site_filter)
    sites = sites_q.all()

    _sdc_keywords = ('special', 'sped', 'sdc', 'resource')

    def _inst(teacher):
        dept = (teacher.department or '').lower()
        return 'SDC' if any(k in dept for k in _sdc_keywords) else 'S'

    site_data = []
    summary_rows = []
    grand_total = 0

    for site in sites:
        courses = (Course.query
                   .filter_by(status='Active', site_id=site.id, grade_level=grade_filter)
                   .outerjoin(Teacher, Course.teacher_id == Teacher.id)
                   .order_by(Teacher.last_name.nullsfirst(), Course.period.nullsfirst(), Course.id)
                   .all())
        if not courses:
            continue
        counts = _section_enrollment_counts([c.id for c in courses], yr_filter)

        rows = []
        site_total = 0
        for course in courses:
            teacher  = course.teacher
            enrolled = counts.get(course.id, 0)
            capacity = course.max_students or 0
            if not teacher and enrolled == 0:
                continue
            rows.append({
                'teacher':    f'{teacher.last_name}, {teacher.first_name}' if teacher else 'Unassigned',
                'teacher_id': teacher.id if teacher else None,
                'inst':       _inst(teacher) if teacher else 'S',
                'section_id': course.section_id or '—',
                'course_id':  course.id,
                'grade':      course.grade_level,
                'totals':     enrolled,
                'capacity':   capacity,
                'available':  capacity - enrolled,
            })
            site_total += enrolled

        if not rows:
            continue

        site_available = sum(r['available'] for r in rows)
        site_data.append({
            'site_name': site.site_name,
            'rows':      rows,
            'total':     site_total,
            'available': site_available,
        })

    total_available = sum(s['available'] for s in site_data)
    total_enrolled  = sum(s['total']     for s in site_data)
    total_capacity  = sum(
        r['capacity'] for s in site_data for r in s['rows']
    )

    return render_template('dashboard/enrollment_k6.html',
        current_page_name='Enrollment K-6',
        all_grades=all_grades,
        grade_filter=grade_filter,
        site_data=site_data,
        total_available=total_available,
        total_enrolled=total_enrolled,
        total_capacity=total_capacity,
    )


# =============================================================================
# ENROLLMENT MS AVAILABILITY
# =============================================================================

@routes_blueprint.route('/enrollment-ms')
@login_required
def enrollment_ms():
    _grade_order = ['7', '8']

    yr_filter = session.get('active_schoolyr', '')

    all_grades = sorted(
        set(c.grade_level for c in Course.query.filter_by(status='Active').all()
            if c.grade_level in _grade_order),
        key=lambda g: _grade_order.index(g)
    )

    grade_filter = request.args.get('grade', all_grades[0] if all_grades else '')

    # Honor the global Site filter (already clamped to the user's allowed sites by
    # set_session_defaults) — previously every site's sections and teachers were listed.
    site_filter = session.get('active_site_filter', '')
    sites_q = Site.query.order_by(Site.site_name)
    if site_filter:
        sites_q = sites_q.filter(Site.id == site_filter)
    sites = sites_q.all()

    _sdc_keywords = ('special', 'sped', 'sdc', 'resource')

    def _inst(teacher):
        dept = (teacher.department or '').lower()
        return 'SDC' if any(k in dept for k in _sdc_keywords) else 'S'

    site_data = []

    for site in sites:
        courses = (Course.query
                   .filter_by(status='Active', site_id=site.id, grade_level=grade_filter)
                   .outerjoin(Teacher, Course.teacher_id == Teacher.id)
                   .order_by(Teacher.last_name.nullsfirst(), Course.period.nullsfirst(), Course.id)
                   .all())
        if not courses:
            continue
        counts = _section_enrollment_counts([c.id for c in courses], yr_filter)

        rows = []
        site_total = 0
        for course in courses:
            teacher  = course.teacher
            enrolled = counts.get(course.id, 0)
            capacity = course.max_students or 0
            if not teacher and enrolled == 0:
                continue
            rows.append({
                'teacher':    f'{teacher.last_name}, {teacher.first_name}' if teacher else 'Unassigned',
                'teacher_id': teacher.id if teacher else None,
                'inst':       _inst(teacher) if teacher else 'S',
                'section_id': course.section_id or '—',
                'course_id':  course.id,
                'grade':      course.grade_level,
                'totals':     enrolled,
                'capacity':   capacity,
                'available':  capacity - enrolled,
            })
            site_total += enrolled

        if not rows:
            continue

        site_available = sum(r['available'] for r in rows)
        site_data.append({
            'site_name': site.site_name,
            'rows':      rows,
            'total':     site_total,
            'available': site_available,
        })

    total_available = sum(s['available'] for s in site_data)
    total_enrolled  = sum(s['total']     for s in site_data)
    total_capacity  = sum(r['capacity'] for s in site_data for r in s['rows'])

    return render_template('dashboard/enrollment_ms.html',
        current_page_name='Enrollment MS',
        all_grades=all_grades,
        grade_filter=grade_filter,
        site_data=site_data,
        total_available=total_available,
        total_enrolled=total_enrolled,
        total_capacity=total_capacity,
    )


# =============================================================================
# ENROLLMENT HS AVAILABILITY
# =============================================================================

@routes_blueprint.route('/enrollment-hs')
@login_required
def enrollment_hs():
    _grade_order = ['9', '10', '11', '12']

    yr_filter = session.get('active_schoolyr', '')

    all_grades = sorted(
        set(c.grade_level for c in Course.query.filter_by(status='Active').all()
            if c.grade_level in _grade_order),
        key=lambda g: _grade_order.index(g)
    )

    grade_filter = request.args.get('grade', all_grades[0] if all_grades else '')

    # Honor the global Site filter (already clamped to the user's allowed sites by
    # set_session_defaults) — previously every site's sections and teachers were listed.
    site_filter = session.get('active_site_filter', '')
    sites_q = Site.query.order_by(Site.site_name)
    if site_filter:
        sites_q = sites_q.filter(Site.id == site_filter)
    sites = sites_q.all()

    _sdc_keywords = ('special', 'sped', 'sdc', 'resource')

    def _inst(teacher):
        dept = (teacher.department or '').lower()
        return 'SDC' if any(k in dept for k in _sdc_keywords) else 'S'

    site_data = []

    for site in sites:
        courses = (Course.query
                   .filter_by(status='Active', site_id=site.id, grade_level=grade_filter)
                   .outerjoin(Teacher, Course.teacher_id == Teacher.id)
                   .order_by(Teacher.last_name.nullsfirst(), Course.period.nullsfirst(), Course.id)
                   .all())
        if not courses:
            continue
        counts = _section_enrollment_counts([c.id for c in courses], yr_filter)

        rows = []
        site_total = 0
        for course in courses:
            teacher  = course.teacher
            enrolled = counts.get(course.id, 0)
            capacity = course.max_students or 0
            if not teacher and enrolled == 0:
                continue
            rows.append({
                'teacher':    f'{teacher.last_name}, {teacher.first_name}' if teacher else 'Unassigned',
                'teacher_id': teacher.id if teacher else None,
                'inst':       _inst(teacher) if teacher else 'S',
                'section_id': course.section_id or '—',
                'course_id':  course.id,
                'grade':      course.grade_level,
                'totals':     enrolled,
                'capacity':   capacity,
                'available':  capacity - enrolled,
            })
            site_total += enrolled

        if not rows:
            continue

        site_available = sum(r['available'] for r in rows)
        site_data.append({
            'site_name': site.site_name,
            'rows':      rows,
            'total':     site_total,
            'available': site_available,
        })

    total_available = sum(s['available'] for s in site_data)
    total_enrolled  = sum(s['total']     for s in site_data)
    total_capacity  = sum(r['capacity'] for s in site_data for r in s['rows'])

    return render_template('dashboard/enrollment_hs.html',
        current_page_name='Enrollment HS',
        all_grades=all_grades,
        grade_filter=grade_filter,
        site_data=site_data,
        total_available=total_available,
        total_enrolled=total_enrolled,
        total_capacity=total_capacity,
    )


# =============================================================================
# SWD DASHBOARD
# =============================================================================

@routes_blueprint.route('/swd')
@login_required
def swd_dashboard():

    site_filter   = session.get('active_site_filter', '')
    yr_filter     = session.get('active_schoolyr', '')
    status_filter = session.get('active_status_filter', 'active')
    snap_date_str = session.get('active_snap_date', '')

    snap_date = None
    if snap_date_str:
        try:
            snap_date = datetime.strptime(snap_date_str, '%Y-%m-%d').date()
        except ValueError:
            snap_date_str = ''

    ref_date = snap_date or datetime.now().date()

    def _date_filter(q):
        return _filter_by_status(q, status_filter, yr_filter, ref_date)

    # Total enrollment (for % context)
    enrollment_base = _date_filter(Student.query)
    if site_filter:
        enrollment_base = enrollment_base.filter(Student.site_id == site_filter)
    if yr_filter:
        enrollment_base = enrollment_base.filter(Student.schoolyr == yr_filter)
    total_enrollment = enrollment_base.count()

    # SWD base — all above filters + must have a disability code
    base = enrollment_base.filter(Student.disability.isnot(None), Student.disability != '')
    total_swd = base.count()

    # KPI counts — all scoped to SWD students
    sed504_count    = base.filter_by(sed504=True).count()
    el_count        = base.filter_by(english_status='EL').count()
    homeless_count  = base.filter(Student.dwelling.isnot(None), Student.dwelling != '').count()
    frm_count       = base.filter(Student.frm_code.in_(['F', 'R'])).count()
    foster_count    = base.filter_by(foster=True).count()
    migrant_count   = base.filter_by(migrant=True).count()

    def agg(col):
        q = _date_filter(db.session.query(col, func.count(Student.id)))
        q = q.filter(Student.disability.isnot(None), Student.disability != '')
        if site_filter:
            q = q.filter(Student.site_id == site_filter)
        if yr_filter:
            q = q.filter(Student.schoolyr == yr_filter)
        return q.group_by(col).all()

    # Disability breakdown (sorted by count desc)
    _dis_map = {
        'AU':  'Autism',              'DB':  'Deaf-Blindness',
        'DD':  'Developmental Delay', 'ED':  'Emotional Disturbance',
        'HH':  'Hard of Hearing',     'ID':  'Intellectual Disability',
        'MD':  'Multiple Disabilities','OHI': 'Other Health Impairment',
        'OI':  'Orthopedic Impairment','SLD': 'Specific Learning Disability',
        'SLI': 'Speech/Language',     'TBI': 'Traumatic Brain Injury',
        'VI':  'Visual Impairment',
    }
    dis_rows = agg(Student.disability)
    dis_rows_sorted = sorted(dis_rows, key=lambda x: x[1], reverse=True)
    disability_labels = [_dis_map.get(r[0], r[0] or 'Unknown') for r in dis_rows_sorted]
    disability_counts = [r[1] for r in dis_rows_sorted]

    # Grade breakdown
    _grade_order = ['TK','KN','1','2','3','4','5','6','7','8','9','10','11','12']
    grade_dict   = {r[0]: r[1] for r in agg(Student.grade)}
    _g_labels    = [g for g in _grade_order if g in grade_dict]
    grade_labels = _g_labels
    grade_counts = [grade_dict[g] for g in _g_labels]

    # Gender breakdown
    _gen_map = {'M': 'Male', 'F': 'Female', 'X': 'Non-Binary', 'U': 'Unknown'}
    gen_rows      = agg(Student.gender)
    gender_labels = [_gen_map.get(r[0], r[0] or 'Unknown') for r in gen_rows]
    gender_counts = [r[1] for r in gen_rows]

    # Ethnicity table
    _eth_map = {
        '100': 'Native American', '200': 'Asian', '300': 'Pacific Islander',
        '400': 'Filipino', '500': 'Hispanic/Latino', '600': 'African American',
        '700': 'White', '900': 'Two or More Races',
    }
    eth_rows = agg(Student.ethnicity)
    ethnicity_table_data = [
        (r[0] or '', _eth_map.get(r[0], r[0] or 'Unknown'), r[1]) for r in
        sorted(eth_rows, key=lambda x: x[1], reverse=True)
    ]

    # Site table (SWD by site, ignores site filter)
    site_q = _date_filter(
        db.session.query(Site.id, Site.site_acronyms, func.count(Student.id))
        .join(Student, Site.id == Student.site_id)
    ).filter(Student.disability.isnot(None), Student.disability != '')
    if yr_filter:
        site_q = site_q.filter(Student.schoolyr == yr_filter)
    site_table_data  = site_q.group_by(Site.id, Site.site_acronyms).order_by(Site.site_acronyms).all()
    site_grand_total = sum(r[2] for r in site_table_data)

    return render_template('dashboard/swd.html',
        current_page_name='SWD',
        snap_date_str=snap_date_str,
        total=total_swd, total_swd=total_swd, total_enrollment=total_enrollment,
        sed504_count=sed504_count, el_count=el_count,
        homeless_count=homeless_count, frm_count=frm_count,
        foster_count=foster_count, migrant_count=migrant_count,
        disability_labels=disability_labels, disability_counts=disability_counts,
        grade_labels=grade_labels, grade_counts=grade_counts,
        gender_labels=gender_labels, gender_counts=gender_counts,
        ethnicity_table_data=ethnicity_table_data,
        site_table_data=site_table_data, site_grand_total=site_grand_total,
    )


# =============================================================================
# ENGLISH LEARNER PROGRESS DASHBOARD
# =============================================================================

@routes_blueprint.route('/el-progress')
@login_required
def el_progress_dashboard():

    site_filter   = session.get('active_site_filter', '')
    yr_filter     = session.get('active_schoolyr', '')
    status_filter = session.get('active_status_filter', 'active')
    snap_date_str = session.get('active_snap_date', '')

    snap_date = None
    if snap_date_str:
        try:
            snap_date = datetime.strptime(snap_date_str, '%Y-%m-%d').date()
        except ValueError:
            snap_date_str = ''
    ref_date = snap_date or datetime.now().date()

    def _date_filter(q):
        return _filter_by_status(q, status_filter, yr_filter, ref_date)

    enrollment_base = _date_filter(Student.query)
    if site_filter:
        enrollment_base = enrollment_base.filter(Student.site_id == site_filter)
    if yr_filter:
        enrollment_base = enrollment_base.filter(Student.schoolyr == yr_filter)
    total_enrollment = enrollment_base.count()

    # Language-status KPI counts. english_status codes per forms.py _ENGLISH_STATUS_CHOICES:
    # EO=English Only, IFEP=Initially Fluent, EL=English Learner, RFEP=Reclassified Fluent, TBD=pending.
    eo_count      = enrollment_base.filter(Student.english_status == 'EO').count()
    el_count      = enrollment_base.filter(Student.english_status == 'EL').count()
    ifep_count    = enrollment_base.filter(Student.english_status == 'IFEP').count()
    rfep_count    = enrollment_base.filter(Student.english_status == 'RFEP').count()
    tbd_count     = enrollment_base.filter(Student.english_status == 'TBD').count()
    missing_count = enrollment_base.filter(
        db.or_(Student.english_status.is_(None), Student.english_status == '')
    ).count()

    # Reclassification rate: RFEP as a share of everyone who has ever been through the EL pipeline.
    # Note: there's no field tracking *when* a student became EL or was reclassified, so this is a
    # point-in-time ratio, not a cohort/time-to-reclassify metric — that would need a schema change.
    ever_el_pool = el_count + rfep_count
    reclass_rate = round(rfep_count / ever_el_pool * 100, 1) if ever_el_pool else 0.0

    el_base = enrollment_base.filter(Student.english_status == 'EL')

    # EL by grade
    def agg_el(col):
        q = _date_filter(db.session.query(col, func.count(Student.id))).filter(Student.english_status == 'EL')
        if site_filter:
            q = q.filter(Student.site_id == site_filter)
        if yr_filter:
            q = q.filter(Student.schoolyr == yr_filter)
        return q.group_by(col).all()

    _grade_order = ['TK', 'KN', '1', '2', '3', '4', '5', '6', '7', '8', '9', '10', '11', '12']
    grade_dict   = {r[0]: r[1] for r in agg_el(Student.grade)}
    _g_labels    = [g for g in _grade_order if g in grade_dict]
    grade_labels = _g_labels
    grade_counts = [grade_dict[g] for g in _g_labels]

    # Language status distribution (donut)
    status_labels = ['EL', 'RFEP', 'IFEP', 'EO', 'TBD', 'Missing']
    status_counts = [el_count, rfep_count, ifep_count, eo_count, tbd_count, missing_count]

    # EL + RFEP by site, with a per-site reclassification rate
    el_by_site   = dict(_date_filter(
        db.session.query(Site.id, func.count(Student.id)).join(Student, Site.id == Student.site_id)
    ).filter(Student.english_status == 'EL').group_by(Site.id).all())
    rfep_by_site = dict(_date_filter(
        db.session.query(Site.id, func.count(Student.id)).join(Student, Site.id == Student.site_id)
    ).filter(Student.english_status == 'RFEP').group_by(Site.id).all())
    site_names = {s.id: s.site_name for s in Site.query.with_entities(Site.id, Site.site_name).all()}

    site_table_data = []
    for site_id in set(el_by_site) | set(rfep_by_site):
        el_n, rfep_n = el_by_site.get(site_id, 0), rfep_by_site.get(site_id, 0)
        pool = el_n + rfep_n
        site_table_data.append((
            site_id, site_names.get(site_id, ''), el_n, rfep_n,
            round(rfep_n / pool * 100, 1) if pool else 0.0
        ))
    site_table_data.sort(key=lambda r: r[1])
    el_site_grand_total = sum(r[2] for r in site_table_data)

    # Academic support signals for currently-EL students — chronic absenteeism and F-grade rate,
    # the same underlying data Early Warning uses, narrowed to the EL population. Ellevation-style
    # "is the EL program working" signal, not just a headcount.
    schoolyr = yr_filter or _default_schoolyr()
    el_ssids      = {s.ssid_hash for s in el_base.with_entities(Student.ssid_hash).all() if s.ssid_hash}
    el_student_ids = {s.student_id for s in el_base.with_entities(Student.student_id).all()}

    chronic_el = 0
    if el_ssids:
        abs_counts = dict(
            db.session.query(Absence.ssid_hash, func.count(Absence.id))
            .filter(Absence.ssid_hash.in_(el_ssids), Absence.school_yr == schoolyr)
            .group_by(Absence.ssid_hash).all()
        )
        chronic_el = sum(1 for c in abs_counts.values() if c >= 18)

    f_el = 0
    if el_student_ids:
        f_el = (db.session.query(Grade.grades_stuid)
                .filter(Grade.grades_stuid.in_(el_student_ids),
                        Grade.grades_courseyr == schoolyr, Grade.grades_grade == 'F')
                .distinct().count())

    return render_template('dashboard/el_progress.html',
        current_page_name='English Learner Progress',
        total_enrollment=total_enrollment,
        el_count=el_count, rfep_count=rfep_count, ifep_count=ifep_count,
        eo_count=eo_count, tbd_count=tbd_count, missing_count=missing_count,
        reclass_rate=reclass_rate,
        chronic_el=chronic_el, f_el=f_el, schoolyr=schoolyr,
        grade_labels=grade_labels, grade_counts=grade_counts,
        status_labels=status_labels, status_counts=status_counts,
        site_table_data=site_table_data, el_site_grand_total=el_site_grand_total,
    )


# =============================================================================
# ACCOUNTABILITY-STYLE RATE INDICATORS
# (shared helpers for Chronic Absenteeism Rate, Suspension Rate, Cohort Progression —
# modeled on, not a certified match for, the CA School Dashboard's five-level status +
# year-over-year change methodology. Adjust _RATE_STATUS_BANDS if you need these to line
# up with a specific official cut-score table.)
# =============================================================================

_RATE_STATUS_BANDS = [
    (5.0,          'Very Low',  'blue',   '#1d4ed8'),
    (10.0,         'Low',       'green',  '#16a34a'),
    (16.5,         'Medium',    'yellow', '#ca8a04'),
    (24.5,         'High',      'orange', '#ea580c'),
    (float('inf'), 'Very High', 'red',    '#dc2626'),
]


def _rate_status(pct):
    """Bucket a percentage into a 5-level status band. Returns a dict with label/key/color."""
    for cutoff, label, key, color in _RATE_STATUS_BANDS:
        if pct < cutoff:
            return {'label': label, 'key': key, 'color': color}
    return {'label': 'Very High', 'key': 'red', 'color': '#dc2626'}


def _rate_change(current, prior):
    """Year-over-year change direction for a rate where LOWER is better (absenteeism,
    suspensions) — 'increased' is the unfavorable direction. Returns None fields if there's
    no prior-year figure to compare against."""
    if prior is None or current is None:
        return {'direction': None, 'label': 'No prior-year data', 'delta': None}
    delta = round(current - prior, 1)
    if abs(delta) < 0.5:
        direction, label = 'maintained', 'Maintained'
    elif delta > 0:
        direction, label = 'increased', 'Increased'
    else:
        direction, label = 'declined', 'Declined'
    return {'direction': direction, 'label': label, 'delta': delta}


def _prior_schoolyr(yr):
    """'2024-2025' -> '2023-2024'. Returns None if yr isn't in that format."""
    try:
        start, end = yr.split('-')
        return f'{int(start) - 1}-{int(end) - 1}'
    except (ValueError, AttributeError):
        return None


def _site_rate_rows(site_names, site_flagged, site_total):
    """Build sorted [{'site_name','pct','count','total','status'}, ...] rows, status precomputed
    via _rate_status() so templates never have to re-derive the band cut points themselves."""
    rows = []
    for sid, total in site_total.items():
        flagged = site_flagged.get(sid, 0)
        pct = round(flagged / total * 100, 1) if total else 0.0
        rows.append({
            'site_name': site_names.get(sid, ''), 'pct': pct,
            'count': flagged, 'total': total, 'status': _rate_status(pct),
        })
    rows.sort(key=lambda r: r['pct'], reverse=True)
    return rows


def _next_schoolyr(yr):
    """'2024-2025' -> '2025-2026'. Returns None if yr isn't in that format."""
    try:
        start, end = yr.split('-')
        return f'{int(start) + 1}-{int(end) + 1}'
    except (ValueError, AttributeError):
        return None


def _cohort_progression(entry_yr):
    """Track a 9th-grade entering cohort forward year by year, checking how many are still
    enrolled in the district at each step. This is the CA Dashboard's cohort Graduation Rate
    concept (% of a 9th-grade cohort that graduates 4 years later) — but a true 4-year outcome
    needs 4 full years of demographics.csv on hand. With fewer years loaded, this safely reports
    partial progression ("N of 4 years tracked") instead of a misleading graduation-rate number;
    it becomes the real thing automatically once a 4th year of data is uploaded.
    """
    _EXPECTED_GRADE_BY_STEP = ['9', '10', '11', '12']

    cohort_ids = {
        s.student_id for s in
        Student.query.filter(Student.schoolyr == entry_yr, Student.grade == '9')
        .with_entities(Student.student_id).all()
    }
    cohort_size = len(cohort_ids)
    if not cohort_size:
        return None

    steps = []
    yr = entry_yr
    for i, expected_grade in enumerate(_EXPECTED_GRADE_BY_STEP):
        if i > 0:
            yr = _next_schoolyr(yr)
        if not yr:
            break
        rows = (Student.query.filter(Student.schoolyr == yr, Student.student_id.in_(cohort_ids))
                .with_entities(Student.student_id, Student.grade).all())
        if not rows:
            break  # no data uploaded yet for this year — stop rather than report a false 0%
        present_ids  = {r.student_id for r in rows}
        on_grade_ids = {r.student_id for r in rows if r.grade == expected_grade}
        steps.append({
            'schoolyr': yr, 'expected_grade': expected_grade,
            'present': len(present_ids), 'on_grade': len(on_grade_ids),
            'present_pct': round(len(present_ids) / cohort_size * 100, 1),
        })

    return {
        'entry_yr': entry_yr, 'cohort_size': cohort_size, 'steps': steps,
        'years_tracked': len(steps), 'complete': len(steps) == 4,
    }


def _chronic_absenteeism_rate(schoolyr, site_filter=None, extra_filter=None):
    """Chronic absenteeism rate (% of students absent >=10% of their own enrolled days) for a
    completed school year — a full-year retrospective figure, not a live snapshot, so it's
    comparable year over year regardless of today's date or the active/inactive session filter.
    `extra_filter` narrows to a subgroup (e.g. Student.disability.isnot(None)) — used by the
    Equity Gaps dashboard to compute the same rate for a student group vs. the whole district.
    Returns (chronic_pct, chronic_count, total_students, site_rows); site_rows is a list of
    dicts (see _site_rate_rows) sorted by rate descending.
    """
    from collections import defaultdict

    if not schoolyr or '-' not in schoolyr:
        return None, 0, 0, []

    start_year   = int(schoolyr.split('-')[0])
    school_start, school_end = _school_year_bounds(start_year)

    student_q = Student.query.filter(Student.schoolyr == schoolyr)
    if site_filter:
        student_q = student_q.filter(Student.site_id == site_filter)
    if extra_filter is not None:
        student_q = student_q.filter(extra_filter)
    students = student_q.with_entities(
        Student.ssid_hash, Student.site_id, Student.enter_date, Student.exit_date
    ).all()
    if not students:
        return None, 0, 0, []

    # Filtering Absence directly by (school_yr, site_id) — both columns it already has —
    # is far cheaper than passing the whole district's ssid set as a giant IN(...) clause.
    # Any ssid not in `students` below is simply never looked up, so extra rows here (e.g.
    # when `extra_filter` narrows to a subgroup) don't affect correctness. Joined/grouped on
    # ssid_hash (the blind index — see Student.ssid_hash) since Absence.ssid is encrypted.
    abs_q = Absence.query.filter(Absence.school_yr == schoolyr)
    if site_filter:
        abs_q = abs_q.filter(Absence.site_id == site_filter)
    abs_counts = dict(
        abs_q.with_entities(Absence.ssid_hash, func.count(Absence.id))
        .group_by(Absence.ssid_hash).all()
    )

    site_names = {s.id: s.site_name for s in Site.query.with_entities(Site.id, Site.site_name).all()}
    site_chronic = defaultdict(int)
    site_total   = defaultdict(int)
    chronic_count = 0

    for s in students:
        site_total[s.site_id] += 1
        if not s.ssid_hash:
            continue
        eff_start = max(s.enter_date, school_start) if s.enter_date else school_start
        eff_end   = min(s.exit_date,  school_end)   if s.exit_date  else school_end
        if eff_start > eff_end:
            continue
        enrolled_days = _count_weekdays(eff_start, eff_end)
        if not enrolled_days:
            continue
        if abs_counts.get(s.ssid_hash, 0) / enrolled_days * 100 >= 10:
            chronic_count += 1
            site_chronic[s.site_id] += 1

    total_students = len(students)
    chronic_pct = round(chronic_count / total_students * 100, 1) if total_students else 0.0
    site_rows = _site_rate_rows(site_names, site_chronic, site_total)
    return chronic_pct, chronic_count, total_students, site_rows


def _suspension_rate(schoolyr, site_filter=None, extra_filter=None):
    """Suspension rate (% of enrolled students with at least one suspension day) for a
    completed school year. `extra_filter` narrows to a subgroup — see _chronic_absenteeism_rate.
    Returns (rate_pct, suspended_count, total_students, site_rows);
    site_rows is a list of dicts (see _site_rate_rows) sorted by rate descending.
    """
    from collections import defaultdict

    if not schoolyr or '-' not in schoolyr:
        return None, 0, 0, []

    student_q = Student.query.filter(Student.schoolyr == schoolyr)
    if site_filter:
        student_q = student_q.filter(Student.site_id == site_filter)
    if extra_filter is not None:
        student_q = student_q.filter(extra_filter)
    students = student_q.with_entities(Student.ssid_enc, Student.site_id).all()
    if not students:
        return None, 0, 0, []

    # Incident.sisid is a plain (unencrypted) column — see routes.py's ssid/sisid note —
    # so this lookup needs the decrypted plaintext, not the ssid_hash blind index.
    key = current_app.config['DATA_ENCRYPTION_KEY']
    ssids = {decrypt_mail_password(s.ssid_enc, key) for s in students if s.ssid_enc}
    ssids.discard('')
    suspended_ssids = set()
    if ssids:
        suspended_ssids = {
            r[0] for r in db.session.query(Incident.sisid)
            .filter(Incident.sisid.in_(ssids), Incident.schoolyr == schoolyr,
                    Incident.suspended_days.isnot(None), Incident.suspended_days > 0)
            .distinct().all()
        }

    site_names = {s.id: s.site_name for s in Site.query.with_entities(Site.id, Site.site_name).all()}
    site_susp = defaultdict(int)
    site_total = defaultdict(int)
    suspended_count = 0

    for s in students:
        site_total[s.site_id] += 1
        s_ssid = decrypt_mail_password(s.ssid_enc, key) if s.ssid_enc else None
        if s_ssid and s_ssid in suspended_ssids:
            suspended_count += 1
            site_susp[s.site_id] += 1

    total_students = len(students)
    rate_pct = round(suspended_count / total_students * 100, 1) if total_students else 0.0
    site_rows = _site_rate_rows(site_names, site_susp, site_total)
    return rate_pct, suspended_count, total_students, site_rows


# Student groups compared on the Equity Gaps dashboard — the CA Dashboard's core idea of
# surfacing performance gaps between groups per indicator, rather than only a district average.
_EQUITY_SUBGROUPS = [
    ('swd',      'Students with Disabilities', lambda s: bool(s.disability)),
    ('el',       'English Learners',           lambda s: s.english_status == 'EL'),
    ('frm',      'Low Income (FRM)',           lambda s: s.frm_code in ('F', 'R')),
    ('foster',   'Foster Youth',               lambda s: bool(s.foster)),
    ('homeless', 'Homeless',                   lambda s: bool(s.dwelling)),
]

_EQUITY_ETHNICITY_MAP = {
    '100': 'Native American', '200': 'Asian', '300': 'Pacific Islander',
    '400': 'Filipino', '500': 'Hispanic/Latino', '600': 'African American',
    '700': 'White', '900': 'Two or More Races',
}


def _student_indicator_flags(schoolyr, site_filter=None, extra_columns=()):
    """One pass over a year's students: returns (students, flags), where flags[i] is
    {'chronic': bool, 'suspended': bool} for students[i]. Shared by the Equity Gaps and LCAP
    dashboards so both classify chronic absence and suspension identically.

    `students` rows carry ssid_hash, ssid_enc, enter/exit dates, the subgroup columns used by
    _EQUITY_SUBGROUPS, ethnicity, and any `extra_columns` (Student attributes) requested.
    Returns ([], []) when the school year is missing or malformed.
    """

    if not schoolyr or '-' not in schoolyr:
        return [], []

    start_year   = int(schoolyr.split('-')[0])
    school_start, school_end = _school_year_bounds(start_year)

    student_q = Student.query.filter(Student.schoolyr == schoolyr)
    if site_filter:
        student_q = student_q.filter(Student.site_id == site_filter)
    students = student_q.with_entities(
        Student.ssid_hash, Student.ssid_enc, Student.enter_date, Student.exit_date,
        Student.disability, Student.english_status, Student.frm_code, Student.foster, Student.dwelling,
        Student.ethnicity, *extra_columns
    ).all()
    if not students:
        return [], []

    # Absence.ssid is encrypted, so its cross-reference is keyed by ssid_hash (the blind
    # index). Incident.sisid stays a plain column, so that cross-reference needs the
    # actual decrypted plaintext instead — hence tracking both ssid_hash and a decrypted
    # plain_ssid per row below.
    key = current_app.config['DATA_ENCRYPTION_KEY']
    plain_ssid = {s: (decrypt_mail_password(s.ssid_enc, key) or None) for s in students if s.ssid_enc}

    ssid_hashes = {s.ssid_hash for s in students if s.ssid_hash}
    abs_counts = dict(
        db.session.query(Absence.ssid_hash, func.count(Absence.id))
        .filter(Absence.ssid_hash.in_(ssid_hashes), Absence.school_yr == schoolyr)
        .group_by(Absence.ssid_hash).all()
    ) if ssid_hashes else {}
    plain_ssids = {v for v in plain_ssid.values() if v}
    suspended_ssids = set()
    if plain_ssids:
        suspended_ssids = {
            r[0] for r in db.session.query(Incident.sisid)
            .filter(Incident.sisid.in_(plain_ssids), Incident.schoolyr == schoolyr,
                    Incident.suspended_days.isnot(None), Incident.suspended_days > 0)
            .distinct().all()
        }

    def _is_chronic(s):
        if not s.ssid_hash:
            return False
        eff_start = max(s.enter_date, school_start) if s.enter_date else school_start
        eff_end   = min(s.exit_date,  school_end)   if s.exit_date  else school_end
        if eff_start > eff_end:
            return False
        enrolled_days = _count_weekdays(eff_start, eff_end)
        return bool(enrolled_days) and abs_counts.get(s.ssid_hash, 0) / enrolled_days * 100 >= 10

    flags = [{'chronic': _is_chronic(s), 'suspended': bool(plain_ssid.get(s) and plain_ssid.get(s) in suspended_ssids)} for s in students]

    return students, flags


def _equity_gap_rows(schoolyr, site_filter=None):
    """For each key student group, compute Chronic Absenteeism Rate and Suspension Rate
    against the whole-district baseline, with the gap in percentage points. A positive gap
    means the group's rate is worse (higher) than the district average for that indicator.

    Deliberately NOT built on top of _chronic_absenteeism_rate()/_suspension_rate() called once
    per subgroup — that re-fetches absence/incident data and re-walks each student's enrolled-days
    window from scratch per call (6 subgroups x 2 indicators = 12 calls), which measured at ~8.5s.
    This does one query pass and classifies every student once, then slices the same in-memory
    result per subgroup — same page, ~10x faster.
    """
    students, flags = _student_indicator_flags(schoolyr, site_filter)
    if not students:
        return [], [], None, None

    total = len(students)
    baseline_ca = round(sum(f['chronic']   for f in flags) / total * 100, 1) if total else 0.0
    baseline_sr = round(sum(f['suspended'] for f in flags) / total * 100, 1) if total else 0.0

    def _gap(pct, baseline):
        return round(pct - baseline, 1) if pct is not None and baseline is not None else None

    rows = []
    for key, label, in_group in _EQUITY_SUBGROUPS:
        group_idx = [i for i, s in enumerate(students) if in_group(s)]
        group_size = len(group_idx)
        if group_size:
            ca_pct = round(sum(flags[i]['chronic']   for i in group_idx) / group_size * 100, 1)
            sr_pct = round(sum(flags[i]['suspended'] for i in group_idx) / group_size * 100, 1)
        else:
            ca_pct = sr_pct = None
        rows.append({
            'key': key, 'label': label, 'group_size': group_size,
            'chronic_absenteeism': {'pct': ca_pct, 'gap': _gap(ca_pct, baseline_ca)},
            'suspension_rate':     {'pct': sr_pct, 'gap': _gap(sr_pct, baseline_sr)},
        })

    # Race/Ethnicity — same single-pass data, just sliced a different way. Only codes actually
    # present in the data get a row, sorted by group size descending like the other ethnicity
    # tables elsewhere in the app.
    ethnicity_rows = []
    present_codes = sorted(
        {s.ethnicity for s in students if s.ethnicity},
        key=lambda code: sum(1 for s in students if s.ethnicity == code),
        reverse=True,
    )
    for code in present_codes:
        group_idx = [i for i, s in enumerate(students) if s.ethnicity == code]
        group_size = len(group_idx)
        ca_pct = round(sum(flags[i]['chronic']   for i in group_idx) / group_size * 100, 1)
        sr_pct = round(sum(flags[i]['suspended'] for i in group_idx) / group_size * 100, 1)
        ethnicity_rows.append({
            'key': code, 'label': _EQUITY_ETHNICITY_MAP.get(code, code), 'group_size': group_size,
            'chronic_absenteeism': {'pct': ca_pct, 'gap': _gap(ca_pct, baseline_ca)},
            'suspension_rate':     {'pct': sr_pct, 'gap': _gap(sr_pct, baseline_sr)},
        })

    return rows, ethnicity_rows, baseline_ca, baseline_sr


# =============================================================================
# EQUITY GAPS DASHBOARD
# =============================================================================

@routes_blueprint.route('/equity-gaps')
@login_required
def equity_gaps_dashboard():
    yr_filter   = session.get('active_schoolyr', '')
    site_filter = session.get('active_site_filter', '')
    org = db.session.get(Organization, 1)
    indicator_yr = yr_filter or (org.current_school_year if org else None)

    rows, ethnicity_rows, baseline_ca, baseline_sr = ([], [], None, None)
    if indicator_yr:
        rows, ethnicity_rows, baseline_ca, baseline_sr = _equity_gap_rows(indicator_yr, site_filter)

    return render_template('dashboard/equity_gaps.html',
        current_page_name='Equity Gaps',
        indicator_yr=indicator_yr,
        rows=rows,
        ethnicity_rows=ethnicity_rows,
        baseline_ca=baseline_ca,
        baseline_sr=baseline_sr,
    )


# =============================================================================
# ASSESSMENTS DASHBOARD (CAASPP / CAST / ELPAC / local tests from assessments.csv)
# =============================================================================

# Groups smaller than this are suppressed in group breakdowns, the same minimum n the
# CA School Dashboard uses (and FERPA-minded small-cell practice generally).
_MIN_GROUP_N = 11


def _report_groups():
    """(key, label, predicate) student groups for LCAP-style breakdowns: All Students, the
    Equity Gaps subgroups, LCFF 'unduplicated' pupils, then race/ethnicity. Predicates take a
    row with disability, english_status, frm_code, foster, dwelling and ethnicity."""
    return ([('all', 'All Students', lambda s: True)] + _EQUITY_SUBGROUPS + [
        ('unduplicated', 'Unduplicated (EL, Low Income, Foster)',
         lambda s: s.english_status == 'EL' or s.frm_code in ('F', 'R') or bool(s.foster)),
    ] + [(f'eth{code}', label, (lambda c: lambda s: s.ethnicity == c)(code))
         for code, label in _EQUITY_ETHNICITY_MAP.items()])


def _score_stats(results):
    """Summary of a list of Assessment rows: n, % at level 3+ ('met'), average DFS, and the
    count at each performance level 1-4. Rows without a level count toward n and avg DFS only."""
    n = len(results)
    levels = [r.performance_level for r in results if r.performance_level]
    dfs = [r.dfs for r in results if r.dfs is not None]
    return {
        'n': n,
        'leveled': len(levels),
        'pct_met': round(sum(1 for lv in levels if lv >= 3) / len(levels) * 100, 1) if levels else None,
        'avg_dfs': round(sum(dfs) / len(dfs), 1) if dfs else None,
        'levels': [sum(1 for lv in levels if lv == k) for k in (1, 2, 3, 4)],
    }


def _assessment_results(schoolyr, site_filter=None, test_name=None, test_window=None):
    q = Assessment.query.filter(Assessment.schoolyr == schoolyr)
    if site_filter:
        q = q.filter(Assessment.site_id == site_filter)
    if test_name:
        q = q.filter(Assessment.test_name == test_name)
    if test_window is not None:
        q = q.filter(Assessment.test_window == test_window)
    return q.all()


def _elpac_progress(schoolyr, site_filter=None):
    """Simplified ELPAC progress: of students with an ELPAC Overall level both this year and
    last year, the share who moved up at least one level or held at Level 4. (The state's
    English Learner Progress Indicator splits levels 2 and 3 into low/high halves using scale
    scores; this uses the four reported levels only, so treat it as an approximation.)"""
    prev = _prev_schoolyr(schoolyr)
    if not prev:
        return None
    cur = {r.student_id: r.performance_level for r in
           _assessment_results(schoolyr, site_filter, 'ELPAC') if r.subject == 'Overall' and r.performance_level}
    if not cur:
        return None
    old = {r.student_id: r.performance_level for r in
           Assessment.query.filter(Assessment.schoolyr == prev, Assessment.test_name == 'ELPAC',
                                   Assessment.subject == 'Overall',
                                   Assessment.student_id.in_(cur.keys())).all() if r.performance_level}
    both = [sid for sid in cur if sid in old]
    if not both:
        return {'n': 0, 'pct': None, 'up': 0, 'held4': 0, 'same': 0, 'down': 0}
    up    = sum(1 for sid in both if cur[sid] > old[sid])
    held4 = sum(1 for sid in both if cur[sid] == old[sid] == 4)
    down  = sum(1 for sid in both if cur[sid] < old[sid])
    return {'n': len(both), 'pct': round((up + held4) / len(both) * 100, 1),
            'up': up, 'held4': held4, 'same': len(both) - up - held4 - down, 'down': down}


@routes_blueprint.route('/assessments')
@login_required
def assessments_dashboard():
    schoolyr    = session.get('active_schoolyr', '') or _default_schoolyr()
    site_filter = session.get('active_site_filter', '')

    tests = [t for (t,) in db.session.query(Assessment.test_name).filter(Assessment.schoolyr == schoolyr)
             .distinct().order_by(Assessment.test_name).all()]
    test_name = request.args.get('test', '')
    if test_name not in tests:
        test_name = 'CAASPP' if 'CAASPP' in tests else (tests[0] if tests else '')
    # Windows in the order they were given (earliest test date first), so Fall/Winter/Spring
    # read in calendar order and the default is the most recent window, not the last name
    # alphabetically. A window with no test dates sorts last.
    windows = [w for (w, _) in db.session.query(Assessment.test_window, func.min(Assessment.test_date))
               .filter(Assessment.schoolyr == schoolyr, Assessment.test_name == test_name)
               .group_by(Assessment.test_window)
               .order_by(func.min(Assessment.test_date).is_(None), func.min(Assessment.test_date),
                         Assessment.test_window).all()] if test_name else []
    test_window = request.args.get('window')
    if test_window not in windows:
        test_window = windows[-1] if windows else None

    results = _assessment_results(schoolyr, site_filter, test_name, test_window) if test_name else []
    subjects = sorted({r.subject for r in results}, key=lambda x: ({'ELA': 0, 'Math': 1, 'Science': 2, 'Overall': 3}.get(x, 9), x))
    by_subject = {subj: [r for r in results if r.subject == subj] for subj in subjects}
    subject_stats = [(subj, _score_stats(rows)) for subj, rows in by_subject.items()]

    def _grade_key(g):
        g = (g or '').strip().upper()
        return (-1, g) if g in ('K', 'TK') else ((int(g), g) if g.isdigit() else (99, g))
    grades = sorted({r.grade for r in results if r.grade}, key=_grade_key)
    grade_rows = [(g, [(_score_stats([r for r in by_subject[subj] if r.grade == g])) for subj in subjects])
                  for g in grades]

    # Student groups: join results to the same year's demographics row in Python (Assessment
    # has no FK to Student — student records are per year, keyed by business student_id).
    stu_ids = {r.student_id for r in results}
    stu_map = {s.student_id: s for s in Student.query.with_entities(
        Student.student_id, Student.disability, Student.english_status, Student.frm_code,
        Student.foster, Student.dwelling, Student.ethnicity
    ).filter(Student.schoolyr == schoolyr, Student.student_id.in_(stu_ids)).all()} if stu_ids else {}

    group_rows = []
    for key, label, in_group in _report_groups():
        cells = []
        any_shown = False
        for subj in subjects:
            rows = [r for r in by_subject[subj]
                    if key == 'all' or (r.student_id in stu_map and in_group(stu_map[r.student_id]))]
            st = _score_stats(rows)
            st['suppressed'] = 0 < st['n'] < _MIN_GROUP_N
            any_shown = any_shown or st['n'] > 0
            cells.append(st)
        if any_shown:
            group_rows.append((label, cells))

    level_labels = [_level_label(test_name, k) for k in (1, 2, 3, 4)]

    return render_template('dashboard/assessments.html',
        current_page_name='Assessments',
        schoolyr=schoolyr, tests=tests, test_name=test_name,
        windows=windows, test_window=test_window,
        subjects=subjects, subject_stats=subject_stats,
        grade_rows=grade_rows, group_rows=group_rows,
        level_labels=level_labels, min_group_n=_MIN_GROUP_N,
        has_dfs=any(st['avg_dfs'] is not None for _, st in subject_stats),
        elpac=_elpac_progress(schoolyr, site_filter) if test_name == 'ELPAC' else None,
        prev_schoolyr=_prev_schoolyr(schoolyr),
    )


# =============================================================================
# LCAP METRICS DASHBOARD
# =============================================================================

def _lcap_rows(schoolyr, site_filter=None):
    """LCAP state-priority metrics for every student group, from one pass over the year's
    students. Returns (rows, summary). Each row: label, n, and per-metric {'pct'/'dfs', 'n'}
    cells; a cell whose denominator is under _MIN_GROUP_N carries suppressed=True."""
    students, flags = _student_indicator_flags(
        schoolyr, site_filter, extra_columns=(Student.student_id, Student.grade, Student.site_id))
    if not students:
        return [], None

    caaspp = {}
    for a in (Assessment.query.filter(Assessment.schoolyr == schoolyr, Assessment.test_name == 'CAASPP',
                                      Assessment.subject.in_(('ELA', 'Math')),
                                      Assessment.student_id.in_({s.student_id for s in students}))
              .order_by(Assessment.test_window).all()):
        caaspp[(a.student_id, a.subject)] = a  # last window wins
    seniors = [s for s in students if (s.grade or '').lstrip('0') == '12']
    grad = _grad_status_by_student(seniors, schoolyr)

    def pct(hits, n):
        return {'pct': round(hits / n * 100, 1) if n else None, 'n': n, 'suppressed': 0 < n < _MIN_GROUP_N}

    def test_cell(idx, subject):
        res = [caaspp[(students[i].student_id, subject)] for i in idx if (students[i].student_id, subject) in caaspp]
        st = _score_stats(res)
        return {'pct': st['pct_met'], 'dfs': st['avg_dfs'], 'n': st['n'], 'suppressed': 0 < st['n'] < _MIN_GROUP_N}

    rows = []
    for key, label, in_group in _report_groups():
        idx = [i for i, s in enumerate(students) if in_group(s)]
        if not idx:
            continue
        sr = [students[i] for i in idx if (students[i].grade or '').lstrip('0') == '12']
        rows.append({
            'key': key, 'label': label, 'n': len(idx),
            'chronic':   pct(sum(flags[i]['chronic'] for i in idx), len(idx)),
            'suspended': pct(sum(flags[i]['suspended'] for i in idx), len(idx)),
            'ela':  test_cell(idx, 'ELA'),
            'math': test_cell(idx, 'Math'),
            'grad': pct(sum(1 for s in sr if grad.get(s.student_id) in ('Graduated', 'On Track')), len(sr)),
        })

    el   = sum(1 for s in students if s.english_status == 'EL')
    rfep = sum(1 for s in students if s.english_status == 'RFEP')
    summary = {
        'reclass_rate': round(rfep / (el + rfep) * 100, 1) if (el + rfep) else None,
        'el_count': el, 'rfep_count': rfep,
        'elpac': _elpac_progress(schoolyr, site_filter),
        'has_caaspp': bool(caaspp),
        'has_grad': bool(grad),
    }
    return rows, summary


def _lcap_context():
    schoolyr    = session.get('active_schoolyr', '') or _default_schoolyr()
    site_filter = session.get('active_site_filter', '')
    rows, summary = _lcap_rows(schoolyr, site_filter)
    site = db.session.get(Site, int(site_filter)) if site_filter and str(site_filter).isdigit() else None
    return schoolyr, site, rows, summary


@routes_blueprint.route('/lcap')
@login_required
def lcap_dashboard():
    schoolyr, site, rows, summary = _lcap_context()
    return render_template('dashboard/lcap.html',
        current_page_name='LCAP Metrics',
        schoolyr=schoolyr, site=site, rows=rows, summary=summary, min_group_n=_MIN_GROUP_N,
        prev_schoolyr=_prev_schoolyr(schoolyr))


@routes_blueprint.route('/lcap/export/csv')
@login_required
def lcap_export_csv():
    """Group-level aggregates only (no student rows), with the same small-group suppression
    as the page, so the file can go into an LCAP draft or a board packet as-is."""
    schoolyr, site, rows, _ = _lcap_context()

    def fmt(cell, field='pct'):
        if cell['suppressed']:
            return '*'
        return '' if cell.get(field) is None else cell[field]

    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(['School Year', 'Scope', 'Student Group', 'Enrollment',
                'Chronic Absenteeism %', 'Suspension Rate %',
                'CAASPP ELA % Met/Exceeded', 'CAASPP ELA Avg DFS', 'CAASPP ELA Tested',
                'CAASPP Math % Met/Exceeded', 'CAASPP Math Avg DFS', 'CAASPP Math Tested',
                'Seniors On Track/Graduated %', 'Seniors'])
    scope = site.site_name if site else 'All sites'
    for r in rows:
        w.writerow([_csv_safe(v) for v in (
            schoolyr, scope, r['label'], r['n'],
            fmt(r['chronic']), fmt(r['suspended']),
            fmt(r['ela']), fmt(r['ela'], 'dfs'), r['ela']['n'],
            fmt(r['math']), fmt(r['math'], 'dfs'), r['math']['n'],
            fmt(r['grad']), r['grad']['n'],
        )])
    resp = make_response(out.getvalue())
    resp.headers['Content-Disposition'] = f'attachment; filename=lcap_metrics_{schoolyr}.csv'
    resp.headers['Content-Type'] = 'text/csv; charset=utf-8'
    return resp


# =============================================================================
# ATTENDANCE (TRUANCY) LETTERS
# =============================================================================

_LETTER_LANGS = {'en': 'English', 'es': 'Spanish'}


class _SafeDict(dict):
    """format_map() helper: an unknown {placeholder} in an admin-edited letter is left as-is
    instead of raising KeyError."""
    def __missing__(self, key):
        return '{' + key + '}'


def _truancy_thresholds(org=None):
    org = org or db.session.get(Organization, 1)
    return [
        (org.truancy_tier1_threshold if org and org.truancy_tier1_threshold else 3),
        (org.truancy_tier2_threshold if org and org.truancy_tier2_threshold else 5),
        (org.truancy_tier3_threshold if org and org.truancy_tier3_threshold else 8),
    ]


def _truancy_tier(unexcused, thresholds):
    tier = 0
    for i, t in enumerate(thresholds, start=1):
        if unexcused >= t:
            tier = i
    return tier


def _letter_template(tier, lang):
    from application.letter_defaults import DEFAULT_LETTERS
    row = LetterTemplate.query.filter_by(tier=tier, language=lang).first()
    if row:
        return {'title': row.title, 'body': row.body, 'custom': True}
    d = DEFAULT_LETTERS[(tier, lang)]
    return {'title': d['title'], 'body': d['body'], 'custom': False}


def _attendance_day_counts(schoolyr, ssid_hashes):
    """{ssid_hash: (unexcused_days, unverified_days)} for the year. A day counts once however
    many periods were missed; 'U' and 'T' count toward truancy, NULL type is 'unverified'.
    A day with both a coded and an uncoded period counts only as coded."""
    from collections import defaultdict
    if not ssid_hashes:
        return {}
    days = defaultdict(lambda: {'u': set(), 'n': set()})
    for h, d, t in (db.session.query(Absence.ssid_hash, Absence.abs_date, Absence.absence_type)
                    .filter(Absence.school_yr == schoolyr, Absence.ssid_hash.in_(ssid_hashes),
                            db.or_(Absence.absence_type.in_(('U', 'T')), Absence.absence_type.is_(None)))
                    .all()):
        if d is None:
            continue
        days[h]['u' if t in ('U', 'T') else 'n'].add(d)
    return {h: (len(v['u']), len(v['n'] - v['u'])) for h, v in days.items()}


def _letter_rows(schoolyr, site_filter=None):
    """One row per student in the year who has reached at least Tier 1, plus students with
    unverified absences only (so staff can see what still needs coding)."""
    thresholds = _truancy_thresholds()
    q = Student.query.filter(Student.schoolyr == schoolyr, Student.ssid_hash.isnot(None))
    if site_filter:
        q = q.filter(Student.site_id == site_filter)
    students = q.all()
    counts = _attendance_day_counts(schoolyr, [s.ssid_hash for s in students])
    sent = {}
    for l in (AttendanceLetter.query.filter(AttendanceLetter.schoolyr == schoolyr,
                                            AttendanceLetter.student_id.in_([s.id for s in students]))
              .order_by(AttendanceLetter.sent_at).all()) if students else []:
        prev = sent.get(l.student_id)
        if not prev or l.tier >= prev.tier:
            sent[l.student_id] = l
    rows = []
    for s in students:
        unexcused, unverified = counts.get(s.ssid_hash, (0, 0))
        tier = _truancy_tier(unexcused, thresholds)
        if not tier and not unverified:
            continue
        last = sent.get(s.id)
        last_tier = last.tier if last else 0
        rows.append({
            'student': s, 'unexcused': unexcused, 'unverified': unverified,
            'tier': tier, 'last_letter': last, 'last_tier': last_tier,
            'due_tier': tier if tier > last_tier else 0,
        })
    rows.sort(key=lambda r: (-r['due_tier'], -r['unexcused'], r['student'].last_name or ''))
    return rows, thresholds


@routes_blueprint.route('/attendance-letters')
@login_required
def attendance_letters():
    _require_not_teacher()
    schoolyr    = session.get('active_schoolyr', '') or _default_schoolyr()
    site_filter = session.get('active_site_filter', '')
    view        = request.args.get('view', 'due')
    rows, thresholds = _letter_rows(schoolyr, site_filter)
    counts = {
        'due': sum(1 for r in rows if r['due_tier']),
        'sent': sum(1 for r in rows if r['last_tier']),
        'unverified': sum(1 for r in rows if r['unverified']),
        'tiers': [sum(1 for r in rows if r['tier'] == t) for t in (1, 2, 3)],
    }
    if view == 'due':
        rows = [r for r in rows if r['due_tier']]
    elif view == 'sent':
        rows = [r for r in rows if r['last_tier']]
    elif view == 'unverified':
        rows = [r for r in rows if r['unverified']]
    else:
        view = 'all'
    return render_template('attendance_letters.html',
        current_page_name='Attendance Letters',
        schoolyr=schoolyr, rows=rows, view=view, counts=counts, thresholds=thresholds,
        langs=_LETTER_LANGS)


def _selected_letter_students():
    """Students named by repeated student_id params (GET or POST), each access-checked."""
    ids = [int(x) for x in (request.values.getlist('student_id')) if str(x).isdigit()][:500]
    students = Student.query.filter(Student.id.in_(ids)).all() if ids else []
    for s in students:
        require_site_access(s.site_id)
    return students


@routes_blueprint.route('/attendance-letters/print')
@login_required
def print_attendance_letters():
    """Printable letters, one per page, for the selected students at each one's due tier (or
    their current tier, for a reprint). Rendering doesn't record anything: staff use
    'Record as sent' once the letters actually go out."""
    _require_not_teacher()
    lang = request.args.get('lang', 'en')
    if lang not in _LETTER_LANGS:
        lang = 'en'
    schoolyr = session.get('active_schoolyr', '') or _default_schoolyr()
    students = _selected_letter_students()
    if not students:
        flash('Select at least one student to print letters for.', 'warning')
        return redirect(url_for('routes.attendance_letters'))

    thresholds = _truancy_thresholds()
    counts = _attendance_day_counts(schoolyr, [s.ssid_hash for s in students if s.ssid_hash])
    org = db.session.get(Organization, 1)
    today = datetime.now().date()
    date_str = today.strftime('%B %d, %Y') if lang == 'en' else today.strftime('%d/%m/%Y')
    letters = []
    for s in sorted(students, key=lambda s: (s.last_name or '', s.first_name or '')):
        unexcused = counts.get(s.ssid_hash, (0, 0))[0]
        tier = _truancy_tier(unexcused, thresholds)
        if not tier:
            continue
        tpl = _letter_template(tier, lang)
        guardian = s.parents[0] if s.parents else None
        site = s.site
        principal = ' '.join(p for p in (site.principal_first_name, site.principal_last_name) if p) if site else ''
        values = _SafeDict(
            parent_name=(f'{guardian.first_name} {guardian.last_name}' if guardian
                         else ('Parent/Guardian' if lang == 'en' else 'Padre/Madre/Tutor')),
            student_name=f'{s.first_name} {s.last_name}', student_first_name=s.first_name,
            student_id=s.student_id, grade=s.grade, school_name=site.site_name if site else '',
            school_year=schoolyr, unexcused_count=unexcused, date=date_str,
            principal_name=principal or ('Principal' if lang == 'en' else 'Director(a)'),
            district_name=org.organization_name if org else '',
        )
        try:
            body = tpl['body'].format_map(values)
            title = tpl['title'].format_map(values)
        except (ValueError, IndexError):
            body, title = tpl['body'], tpl['title']  # stray brace in an edited template
        letters.append({'student': s, 'tier': tier, 'title': title, 'body': body})
    if not letters:
        flash('None of the selected students has reached a letter tier.', 'warning')
        return redirect(url_for('routes.attendance_letters'))
    return render_template('attendance_letters_print.html', letters=letters, lang=lang,
                           student_ids=[l['student'].id for l in letters])


@routes_blueprint.route('/attendance-letters/record', methods=['POST'])
@login_required
def record_attendance_letters():
    """Record that letters went out: one AttendanceLetter per student at their current tier,
    plus an Attendance intervention (letter tier N -> Tier N) so the MTSS record shows it.
    A student who already has a letter at that tier this year is skipped."""
    _require_not_teacher()
    lang = request.form.get('lang', 'en')
    if lang not in _LETTER_LANGS:
        lang = 'en'
    schoolyr = session.get('active_schoolyr', '') or _default_schoolyr()
    students = _selected_letter_students()
    thresholds = _truancy_thresholds()
    counts = _attendance_day_counts(schoolyr, [s.ssid_hash for s in students if s.ssid_hash])
    today = datetime.now().date()
    recorded = skipped = 0
    for s in students:
        unexcused = counts.get(s.ssid_hash, (0, 0))[0]
        tier = _truancy_tier(unexcused, thresholds)
        already = AttendanceLetter.query.filter_by(student_id=s.id, schoolyr=schoolyr, tier=tier).first()
        if not tier or already:
            skipped += 1
            continue
        iv = Intervention(
            student_id=s.id, tier=f'Tier {tier}', category='Attendance',
            description=f'Truancy letter {tier} sent ({_LETTER_LANGS[lang]}): {unexcused} unexcused day(s).',
            start_date=today, status='Active', created_by_id=current_user.id,
        )
        db.session.add(iv)
        db.session.flush()
        db.session.add(AttendanceLetter(
            student_id=s.id, schoolyr=schoolyr, tier=tier, language=lang,
            unexcused_count=unexcused, sent_by_id=current_user.id, intervention_id=iv.id,
        ))
        recorded += 1
    db.session.commit()
    msg = f'Recorded {recorded} letter(s) as sent, each with an Attendance intervention.'
    if skipped:
        msg += f' {skipped} skipped (no tier reached, or that letter was already recorded).'
    flash(msg, 'success' if recorded else 'warning')
    return redirect(url_for('routes.attendance_letters'))


@routes_blueprint.route('/attendance-letters/settings', methods=['GET', 'POST'])
@login_required
def attendance_letter_settings():
    is_admin()
    from application.letter_defaults import LETTER_PLACEHOLDERS
    org = Organization.query.get_or_404(1)
    if request.method == 'POST':
        try:
            t = [int(request.form.get(f'tier{i}', '')) for i in (1, 2, 3)]
        except ValueError:
            t = None
        if not t or not (0 < t[0] < t[1] < t[2] <= 200):
            flash('Thresholds must be whole numbers that increase from Tier 1 to Tier 3.', 'danger')
            return redirect(url_for('routes.attendance_letter_settings'))
        org.truancy_tier1_threshold, org.truancy_tier2_threshold, org.truancy_tier3_threshold = t
        for tier in (1, 2, 3):
            for lang in _LETTER_LANGS:
                key = f'{tier}_{lang}'
                row = LetterTemplate.query.filter_by(tier=tier, language=lang).first()
                if request.form.get(f'reset_{key}'):
                    if row:
                        db.session.delete(row)
                    continue
                title = (request.form.get(f'title_{key}') or '').strip()[:200]
                body  = (request.form.get(f'body_{key}') or '').replace('\r\n', '\n').strip()
                default = _letter_template(tier, lang) if not row else None
                if not title or not body:
                    continue
                if row:
                    row.title, row.body = title, body  # updated_at bumps via onupdate
                elif default and (title != default['title'] or body != default['body'].strip()):
                    db.session.add(LetterTemplate(tier=tier, language=lang, title=title, body=body))
        db.session.commit()
        flash('Attendance letter settings saved.', 'success')
        return redirect(url_for('routes.attendance_letter_settings'))

    templates = {(tier, lang): _letter_template(tier, lang) for tier in (1, 2, 3) for lang in _LETTER_LANGS}
    return render_template('attendance_letter_settings.html',
        current_page_name='Attendance Letter Settings',
        thresholds=_truancy_thresholds(org), templates=templates, langs=_LETTER_LANGS,
        placeholders=LETTER_PLACEHOLDERS)


# =============================================================================
# ABSENTEEISM DASHBOARD
# =============================================================================

@routes_blueprint.route('/absenteeism')
@login_required
def absenteeism():
    import calendar

    site_filter   = session.get('active_site_filter', '')
    yr_filter     = session.get('active_schoolyr', '')
    snap_date_str = session.get('active_snap_date', '')

    snap_date = None
    if snap_date_str:
        try:
            snap_date = datetime.strptime(snap_date_str, '%Y-%m-%d').date()
        except ValueError:
            snap_date_str = ''

    def base_q():
        q = Absence.query.filter(Absence.abs_date.isnot(None))
        if site_filter:
            q = q.filter(Absence.site_id == site_filter)
        if yr_filter:
            q = q.filter(Absence.school_yr == yr_filter)
        if snap_date:
            q = q.filter(Absence.abs_date <= snap_date)
        return q

    total_absences = base_q().count()

    # Enrolled students for Absenteeism rate
    from datetime import date as _date
    today = _date.today()
    student_base = Student.query
    if session.get('active_status_filter', 'active') == 'active':
        student_base = student_base.filter(*_enrolled_in_year(yr_filter, snap_date))
    if site_filter:
        student_base = student_base.filter(Student.site_id == site_filter)
    if yr_filter:
        student_base = student_base.filter(Student.schoolyr == yr_filter)
    total_students = student_base.count()
    avg_absences_per_student = round(total_absences / total_students, 1) if total_students else 0.0

    # School days elapsed (approx: weekdays since the first day of school), up to the As of
    # date if one is set, since base_q() leaves out later absences too
    if yr_filter and '-' in yr_filter:
        start_year = int(yr_filter.split('-')[0])
    else:
        start_year = today.year if today.month >= 8 else today.year - 1
    school_start, school_end = _school_year_bounds(start_year)
    ref_end      = min(today, school_end, snap_date or today)
    school_days  = max(_count_weekdays(school_start, ref_end), 1)

    total_possible  = total_students * school_days
    absence_rate    = round(total_absences / total_possible * 100, 1) if total_possible else 0.0

    # Chronic absenteeism — per student (ssid), classified against each student's own
    # enrolled days (not a blanket school_days figure), matching /absences' methodology
    # exactly so the KPI counts here match what clicking through shows (unless an As of
    # date is set, which /absences doesn't use).
    ssid_rows = (base_q()
                 .with_entities(Absence.ssid_hash, func.count(Absence.id).label('cnt'))
                 .group_by(Absence.ssid_hash).all())

    _abs_ssids = {r.ssid_hash for r in ssid_rows if r.ssid_hash}
    # A student has one row per school year, so these lookups must use the selected year's row.
    _stu_enroll = {}
    if _abs_ssids:
        _stu_enroll = {
            s.ssid_hash: s for s in Student.query
                .with_entities(Student.ssid_hash, Student.enter_date, Student.exit_date)
                .filter(Student.ssid_hash.in_(_abs_ssids),
                        *([Student.schoolyr == yr_filter] if yr_filter else [])).all()
        }

    def _enrolled_days(s):
        eff_start = max(s.enter_date, school_start) if s.enter_date else school_start
        eff_end   = min(s.exit_date,  ref_end)      if s.exit_date  else ref_end
        return _count_weekdays(eff_start, eff_end)

    borderline_count = chronic_count = severe_count = 0
    for r in ssid_rows:
        stu = _stu_enroll.get(r.ssid_hash)
        if not stu:
            continue
        enrolled = _enrolled_days(stu)
        if not enrolled:
            continue
        pct = r.cnt / enrolled * 100
        if pct >= 25:
            severe_count += 1
        elif pct >= 10:
            chronic_count += 1
        elif pct > 7:
            borderline_count += 1

    chronic_students = chronic_count + severe_count
    chronic_pct      = round(chronic_students / total_students * 100, 1) if total_students else 0.0

    # Every breakdown below used to fetch one row per absence (all_abs, hundreds of thousands
    # of rows district-wide) and group it in Python. Grouping in SQL instead means the DB
    # transfers a few dozen aggregate rows per chart instead of the whole absence table.
    from collections import defaultdict

    # Absences per month
    month_rows = (base_q()
                  .with_entities(extract('month', Absence.abs_date).label('m'), func.count(Absence.id).label('cnt'))
                  .group_by('m').all())
    month_dict = {int(r.m): r.cnt for r in month_rows if r.m}
    _month_names = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec']
    month_labels = [_month_names[m-1] for m in sorted(month_dict)]
    month_counts = [month_dict[m] for m in sorted(month_dict)]

    # Absences per grade
    grade_rows = (base_q()
                  .with_entities(Absence.grade, func.count(Absence.id).label('cnt'))
                  .group_by(Absence.grade).all())
    grade_dict = defaultdict(int)
    for r in grade_rows:
        grade_dict[r.grade or 'N/A'] += r.cnt
    _grade_order = ['TK','KN','1','2','3','4','5','6','7','8','9','10','11','12','N/A']
    grade_sorted = sorted(grade_dict.items(), key=lambda x: _grade_order.index(x[0]) if x[0] in _grade_order else len(_grade_order))
    grade_labels = [g for g, _ in grade_sorted]
    grade_counts = [c for _, c in grade_sorted]
    grade_pcts   = [round(c / total_absences * 100, 1) if total_absences else 0
                                for _, c in grade_sorted]

    # Absences per ethnicity — reuses ssid_rows (already fetched above, one row per student
    # with an absence) instead of a fresh pass over every absence row, joined in Python via
    # ssid → Student lookup since Absence.ssid isn't an FK.
    _eth_map = {'100':'Native American','200':'Asian','300':'Pacific Islander',
                '400':'Filipino','500':'Hispanic/Latino','600':'African American',
                '700':'White','900':'Two or More Races'}
    ssid_eth = {s.ssid_hash: s.ethnicity for s in
                Student.query.with_entities(Student.ssid_hash, Student.ethnicity)
                .filter(Student.ssid_hash.in_(_abs_ssids),
                        *([Student.schoolyr == yr_filter] if yr_filter else [])).all()} if _abs_ssids else {}
    eth_dict = defaultdict(int)
    for r in ssid_rows:
        eth = ssid_eth.get(r.ssid_hash, None)
        eth_dict[_eth_map.get(eth, 'Unknown')] += r.cnt
    ethnicity_data = sorted(
        [(label, cnt, round(cnt / total_absences * 100, 1) if total_absences else 0)
         for label, cnt in eth_dict.items()],
        key=lambda x: x[1], reverse=True
    )

    # Most absences in a day — direct SQL GROUP BY so filters are always applied
    top_days = (base_q()
                .with_entities(Absence.abs_date, func.count(Absence.id).label('cnt'))
                .group_by(Absence.abs_date)
                .order_by(func.count(Absence.id).desc(), Absence.abs_date)
                .limit(10)
                .all())

    # Totals by site
    site_abs_rows = (base_q()
                      .with_entities(Absence.site_id, func.count(Absence.id).label('cnt'))
                      .group_by(Absence.site_id).all())
    site_total_abs = {r.site_id: r.cnt for r in site_abs_rows}
    sites_all = Site.query.order_by(Site.site_name).all()
    # One grouped query for every site's enrolled-student count, instead of a separate
    # .count() query per site (was N+1 across every site in the district).
    site_student_counts = dict(
        student_base.with_entities(Student.site_id, func.count(Student.id))
        .group_by(Student.site_id).all()
    )
    site_table = []
    for s in sites_all:
        if s.id not in site_total_abs:
            continue
        sp  = max(site_student_counts.get(s.id, 0) * school_days, 1)
        att = round(site_total_abs[s.id] / sp * 100, 1)
        site_table.append((s.site_acronyms, site_total_abs[s.id], att))

    # Absences by day of week — ISODOW is 1=Mon..7=Sun; minus 1 matches Python's
    # date.weekday() (0=Mon..6=Sun).
    _dow_names = {0:'Monday',1:'Tuesday',2:'Wednesday',3:'Thursday',4:'Friday',5:'Saturday',6:'Sunday'}
    dow_rows = (base_q()
                .with_entities(extract('isodow', Absence.abs_date).label('dow'), func.count(Absence.id).label('cnt'))
                .group_by('dow').all())
    dow_dict = {int(r.dow) - 1: r.cnt for r in dow_rows if r.dow is not None}
    weekday_keys = sorted(k for k in dow_dict if k < 5)  # Mon–Fri only
    dow_labels  = [_dow_names[k] for k in weekday_keys]
    dow_counts  = [dow_dict[k] for k in weekday_keys]

    # Chronic Absenteeism Rate indicator — a full-year retrospective figure (not filtered by
    # snap_date/active-status) so this year's rate and last year's rate are computed the same
    # way and are genuinely comparable, mirroring how the CA School Dashboard publishes rates.
    indicator_yr = yr_filter or (Organization.query.get(1).current_school_year if Organization.query.get(1) else None)
    ca_pct, ca_count, ca_total, ca_site_rows = _chronic_absenteeism_rate(indicator_yr, site_filter)
    ca_prior_pct = None
    if indicator_yr:
        prior_yr = _prior_schoolyr(indicator_yr)
        if prior_yr:
            ca_prior_pct = _chronic_absenteeism_rate(prior_yr, site_filter)[0]
    ca_status = _rate_status(ca_pct) if ca_pct is not None else None
    ca_change = _rate_change(ca_pct, ca_prior_pct)

    return render_template('dashboard/absenteeism.html',
        current_page_name='Absenteeism',
        total_absences=total_absences, total_students=total_students,
        avg_absences_per_student=avg_absences_per_student,
        absence_rate=absence_rate, chronic_pct=chronic_pct, chronic_students=chronic_students,
        borderline_count=borderline_count, chronic_count=chronic_count, severe_count=severe_count,
        month_labels=month_labels, month_counts=month_counts,
        grade_labels=grade_labels, grade_counts=grade_counts, grade_pcts=grade_pcts,
        ethnicity_data=ethnicity_data,
        top_days=top_days,
        site_table=site_table,
        dow_labels=dow_labels, dow_counts=dow_counts,
        indicator_yr=indicator_yr, ca_pct=ca_pct, ca_count=ca_count, ca_total=ca_total,
        ca_site_rows=ca_site_rows, ca_status=ca_status, ca_change=ca_change,
    )


@routes_blueprint.route('/attendance-rates')
@login_required
def attendance_rates():
    from collections import defaultdict
    from datetime import timedelta, date as _date

    yr_filter   = session.get('active_schoolyr', '')
    site_filter = session.get('active_site_filter', '')
    today       = _date.today()

    # School days elapsed
    if yr_filter and '-' in yr_filter:
        start_year = int(yr_filter.split('-')[0])
    else:
        start_year = today.year if today.month >= 8 else today.year - 1
    school_start, school_end = _school_year_bounds(start_year)
    ref_end      = min(today, school_end)
    school_days  = max(_count_weekdays(school_start, ref_end), 1)

    # Absence counts per SSID
    abs_q = Absence.query
    if yr_filter:
        abs_q = abs_q.filter(Absence.school_yr == yr_filter)
    if site_filter:
        site_obj = Site.query.get(site_filter)
        if site_obj:
            abs_q = abs_q.filter(Absence.site_id == site_obj.id)
    ssid_abs = defaultdict(int)
    for a in abs_q.with_entities(Absence.ssid_hash, func.count(Absence.id)).group_by(Absence.ssid_hash).all():
        if a[0]:
            ssid_abs[a[0]] = a[1]

    # Build per-course data
    _grade_order = ['TK', 'KN', '1', '2', '3', '4', '5', '6', '7', '8', '9', '10', '11', '12']
    courses_q = Course.query.filter_by(status='Active').options(joinedload(Course.teacher))
    if site_filter:
        courses_q = courses_q.filter(Course.site_id == site_filter)
    courses_list = courses_q.order_by(Course.grade_level.nullsfirst(), Course.course_name, Course.id).all()

    # One lightweight (course_id, ssid) query for every active enrollment district-wide,
    # instead of accessing course.active_students per course — that was a separate query
    # per course (1000+ courses meant 1000+ extra round trips) and loaded full Student rows
    # (name, dates, etc.) when only ssid is actually used below.
    course_ids = [c.id for c in courses_list]
    course_ssids = defaultdict(list)
    if course_ids:
        enroll_rows = (
            db.session.query(student_course.c.course_id, Student.ssid_hash)
            .join(Student, Student.id == student_course.c.student_id)
            .filter(student_course.c.course_id.in_(course_ids),
                    # Year-end leave dates count as still in the class, like year-end exits.
                    db.or_(student_course.c.leave_date.is_(None),
                           student_course.c.leave_date >= _enrollment_dates(yr_filter)[1]),
                    *([Student.schoolyr == yr_filter] if yr_filter else []))
            .all()
        )
        for course_id, ssid in enroll_rows:
            course_ssids[course_id].append(ssid)

    grades_data = defaultdict(list)
    for course in courses_list:
        grade       = course.grade_level or 'N/A'
        enrolled    = course_ssids.get(course.id, [])
        n_enrolled  = len(enrolled)
        if n_enrolled == 0:
            continue
        absences    = sum(ssid_abs.get(ssid, 0) for ssid in enrolled if ssid)
        possible    = n_enrolled * school_days
        att_pct     = round((possible - absences) / possible * 100, 1) if possible else 100.0
        grades_data[grade].append({
            'teacher':     f'{course.teacher.last_name}, {course.teacher.first_name}' if course.teacher else 'Unassigned',
            'teacher_id':  course.teacher.id if course.teacher else None,
            'course_name': course.course_name,
            'section_id':  course.section_id,
            'course_id':   course.id,
            'enrolled':    n_enrolled,
            'absences':    absences,
            'att_pct':     att_pct,
        })

    sorted_grades = sorted(grades_data.keys(),
                           key=lambda g: _grade_order.index(g) if g in _grade_order else 99)

    # KPI summary
    all_rows       = [r for rows in grades_data.values() for r in rows]
    enrolled_q = Student.query.filter(*_enrolled_in_year(yr_filter))
    if yr_filter:
        enrolled_q = enrolled_q.filter(Student.schoolyr == yr_filter)
    if site_filter:
        enrolled_q = enrolled_q.filter(Student.site_id == site_filter)
    # Count each student's absences once. Summing the course rows would count them again for
    # every class the student takes.
    enrolled_ssids = [h for (h,) in enrolled_q.with_entities(Student.ssid_hash).all()]
    total_enrolled = len(enrolled_ssids)
    total_absences = sum(ssid_abs.get(h, 0) for h in enrolled_ssids if h)
    possible_all   = total_enrolled * school_days
    overall_att    = round((possible_all - total_absences) / possible_all * 100, 1) if possible_all else 100.0
    # Best grade
    grade_avgs  = {g: round(sum(r['att_pct'] for r in rows) / len(rows), 1)
                   for g, rows in grades_data.items() if rows}
    best_grade  = max(grade_avgs, key=grade_avgs.get) if grade_avgs else '—'

    # Best course
    best_course = max(all_rows, key=lambda r: r['att_pct']) if all_rows else None

    return render_template('dashboard/attendance_rates.html',
        current_page_name='Attendance Rates',
        overall_att=overall_att, total_enrolled=total_enrolled,
        best_course=best_course,
        best_grade=best_grade, best_grade_att=grade_avgs.get(best_grade, 0),
        grades_data=grades_data, sorted_grades=sorted_grades,
        school_days=school_days,
    )


@routes_blueprint.route('/absences', methods=['GET'])
@login_required
def absences():
    page, per_page, offset = _page_args()
    search         = request.args.get('search', '').strip()
    grade_filter   = request.args.get('grade_filter', '').strip()
    stu_status     = request.args.get('stu_status', '').strip()
    abs_types      = request.args.getlist('abs_type')
    subgroups      = [s.strip() for s in request.args.getlist('subgroup') if s.strip()]
    english_status = [s.strip() for s in request.args.getlist('english_status') if s.strip()]
    gender_filters = [s.strip() for s in request.args.getlist('gender') if s.strip()]
    site_filter    = session.get('active_site_filter', '')
    yr_filter      = session.get('active_schoolyr', '')

    query = Absence.query
    if site_filter:
        query = query.filter(Absence.site_id == site_filter)
    if yr_filter:
        query = query.filter(Absence.school_yr == yr_filter)
    _t_keys = _teacher_ssid_keys()
    if _t_keys is not None:
        query = query.filter(Absence.ssid_hash.in_(_t_keys[0])) if _t_keys[0] else query.filter(db.false())
    if grade_filter:
        query = query.filter(Absence.grade == grade_filter)
    if abs_types:
        query = query.filter(Absence.abs_desc.in_(abs_types))
    if search:
        # Absence.ssid is encrypted — ciphertext can't be ilike()'d, so the old "search by
        # SSID text" behavior is dropped here (same limitation as Parent/User email search).
        name_ssids = db.session.query(Student.ssid_hash).filter(
            db.or_(
                Student.first_name.ilike(f'%{search}%'),
                Student.last_name.ilike(f'%{search}%'),
            ),
            Student.ssid_hash.isnot(None)
        ).subquery()
        query = query.filter(
            db.or_(
                Absence.abs_desc.ilike(f'%{search}%'),
                Absence.ssid_hash.in_(name_ssids),
            )
        )

    # Demographic filters — resolve matching SSIDs via Student table
    if subgroups or english_status or gender_filters:
        stu_q = Student.query.with_entities(Student.ssid_hash).filter(Student.ssid_hash.isnot(None))
        if yr_filter:
            stu_q = stu_q.filter(Student.schoolyr == yr_filter)
        if english_status:
            stu_q = stu_q.filter(Student.english_status.in_(english_status))
        if gender_filters:
            stu_q = stu_q.filter(Student.gender.in_(gender_filters))
        if subgroups:
            _sg = {
                'homeless': db.and_(Student.dwelling.isnot(None), Student.dwelling != ''),
                'frm':      Student.frm_code.in_(['F', 'R']),
                'swd':      db.and_(Student.disability.isnot(None), Student.disability != ''),
                'foster':   Student.foster == True,
                'migrant':  Student.migrant == True,
                'sed504':   Student.sed504 == True,
            }
            conds = [_sg[sg] for sg in subgroups if sg in _sg]
            if conds:
                stu_q = stu_q.filter(db.and_(*conds))
        matching_ssids = [r[0] for r in stu_q.all()]
        query = query.filter(Absence.ssid_hash.in_(matching_ssids))

    total      = query.count()
    absences_q = query.order_by(Absence.school_yr.desc().nullslast(), Absence.site_id.asc(), Absence.id).offset(offset).limit(per_page).all()
    pagination = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')
    grades     = _GRADE_LIST

    # Build ssid → full name and ssid → student.id lookups for the current page. `absence.ssid`
    # in the template decrypts to plaintext via the property, so these dicts stay keyed by
    # plaintext too (bounded to one page's worth of absences, so decrypting each is cheap) —
    # the Student-side lookup itself still has to go through ssid_hash.
    page_ssids = {a.ssid for a in absences_q if a.ssid}
    if page_ssids:
        ssid_to_hash = {s: hash_ssid(s, current_app.config['BLIND_INDEX_KEY']) for s in page_ssids}
        stu_rows = (Student.query
                           .with_entities(Student.ssid_hash, Student.id, Student.first_name,
                                          Student.last_name, Student.student_id)
                           .filter(Student.ssid_hash.in_(ssid_to_hash.values())).all())
        stu_by_hash  = {s.ssid_hash: s for s in stu_rows}
        ssid_names   = {p: f"{stu_by_hash[h].last_name}, {stu_by_hash[h].first_name}" for p, h in ssid_to_hash.items() if h in stu_by_hash}
        ssid_ids     = {p: stu_by_hash[h].id for p, h in ssid_to_hash.items() if h in stu_by_hash}
        ssid_stu_ids = {p: stu_by_hash[h].student_id for p, h in ssid_to_hash.items() if h in stu_by_hash}
    else:
        ssid_names   = {}
        ssid_ids     = {}
        ssid_stu_ids = {}

    # Build site_id → site_name lookup
    site_id_names = {s.id: s.site_name for s in Site.query.with_entities(Site.id, Site.site_name).all()}

    # Student totals — same filters, grouped by ssid, sorted by total desc. The raw SSID is
    # never displayed for this table (only name/grade/site/student_id are), so this stays in
    # ssid_hash space throughout — no decryption needed for the whole district's worth of rows.
    totals_q = (
        query.with_entities(Absence.ssid_hash, func.count(Absence.id).label('total'))
        .group_by(Absence.ssid_hash)
        .order_by(func.count(Absence.id).desc())
        .all()
    )
    all_ssids = {r.ssid_hash for r in totals_q if r.ssid_hash}
    if all_ssids:
        stu_info_rows = (Student.query
                         .with_entities(Student.ssid_hash, Student.id, Student.first_name,
                                        Student.last_name, Student.grade, Student.site_id,
                                        Student.enter_date, Student.exit_date, Student.student_id)
                         .filter(Student.ssid_hash.in_(all_ssids),
                                 *([Student.schoolyr == yr_filter] if yr_filter else [])).all())
        stu_info = {s.ssid_hash: s for s in stu_info_rows}
    else:
        stu_info = {}

    # School year window for enrolled days calculation
    _today = datetime.now().date()
    if yr_filter and '-' in yr_filter:
        _yr_start = int(yr_filter.split('-')[0])
    else:
        _yr_start = _today.year if _today.month >= 8 else _today.year - 1
    _school_start, _school_end = _school_year_bounds(_yr_start)
    _school_end = min(_today, _school_end)

    def _enrolled_days(s):
        eff_start = max(s.enter_date, _school_start) if s.enter_date else _school_start
        eff_end   = min(s.exit_date,  _school_end)   if s.exit_date  else _school_end
        return _count_weekdays(eff_start, eff_end)

    def _standing(total, enrolled):
        if not isinstance(enrolled, int) or enrolled == 0:
            return 'good'
        pct = total / enrolled * 100
        if pct >= 10:
            return 'chronic'
        if pct > 7:
            return 'danger'
        return 'good'

    all_student_totals = []
    for r in totals_q:
        enrolled = _enrolled_days(stu_info[r.ssid_hash]) if r.ssid_hash in stu_info else '—'
        if isinstance(enrolled, int) and enrolled > 0:
            abs_pct = round(r.total / enrolled * 100, 1)
        else:
            abs_pct = None
        standing = _standing(r.total, enrolled)
        all_student_totals.append({
            'ssid_hash':    r.ssid_hash,
            'total':        r.total,
            'name':         f"{stu_info[r.ssid_hash].last_name}, {stu_info[r.ssid_hash].first_name}" if r.ssid_hash in stu_info else '—',
            'student_id':   stu_info[r.ssid_hash].id if r.ssid_hash in stu_info else None,
            'stu_num':      stu_info[r.ssid_hash].student_id if r.ssid_hash in stu_info else '—',
            'grade':        stu_info[r.ssid_hash].grade if r.ssid_hash in stu_info else '—',
            'site':         site_id_names.get(stu_info[r.ssid_hash].site_id, '—') if r.ssid_hash in stu_info else '—',
            'enrolled_days': enrolled,
            'abs_pct':      abs_pct,
            'standing':     standing,
        })

    if stu_status == 'severe':
        all_student_totals = [
            r for r in all_student_totals
            if isinstance(r['enrolled_days'], int) and r['enrolled_days'] > 0
            and (r['total'] / r['enrolled_days'] * 100) >= 25
        ]
    elif stu_status:
        all_student_totals = [r for r in all_student_totals if r['standing'] == stu_status]

    stu_page, stu_per_page, _ = _page_args('stu_page', 'stu_per_page')
    stu_total      = len(all_student_totals)
    stu_offset     = (stu_page - 1) * stu_per_page
    student_totals = all_student_totals[stu_offset: stu_offset + stu_per_page]
    stu_pagination = Pagination(page=stu_page, per_page=stu_per_page, total=stu_total, css_framework='bootstrap5')

    return render_template('absences.html',
        absences=absences_q, pagination=pagination, per_page=per_page,
        total=total, grades=grades,
        grade_filter=grade_filter, abs_types=abs_types,
        subgroups=subgroups, english_status=english_status, gender_filters=gender_filters,
        ssid_names=ssid_names, ssid_ids=ssid_ids, ssid_stu_ids=ssid_stu_ids,
        site_id_names=site_id_names,
        student_totals=student_totals, stu_total=stu_total,
        stu_per_page=stu_per_page, stu_pagination=stu_pagination,
        stu_status=stu_status,
        current_page_name='Absences')


# =============================================================================
# DISCIPLINE DASHBOARD
# =============================================================================

@routes_blueprint.route('/discipline')
@login_required
def discipline_dashboard():
    from collections import defaultdict

    yr_filter   = session.get('active_schoolyr', '')
    site_filter = session.get('active_site_filter', '')

    base = Incident.query
    if yr_filter:
        base = base.filter(Incident.schoolyr == yr_filter)
    if site_filter:
        site_obj = Site.query.get(site_filter)
        if site_obj:
            base = base.filter(Incident.site == site_obj.site_acronyms)

    all_inc = base.all()

    total_incidents = len(all_inc)
    major_count     = sum(1 for i in all_inc if i.major)
    minor_count     = sum(1 for i in all_inc if i.minor)
    total_susp_days = sum(i.suspended_days or 0 for i in all_inc)

    # Student lookup: sisid → (gender, grade). Incident.sisid stays plaintext, so rather than
    # decrypting Student.ssid for the whole district just to build this dict, hash the (already
    # plaintext) incident sisids we actually have and look students up by ssid_hash instead —
    # bounded to students who actually have an incident, and no decryption needed either side.
    _secret_key = current_app.config['BLIND_INDEX_KEY']
    incident_hashes = {hash_ssid(i.sisid, _secret_key) for i in all_inc if i.sisid}
    students_all = (Student.query
                     .with_entities(Student.ssid_hash, Student.gender, Student.grade)
                     .filter(Student.ssid_hash.in_(incident_hashes),
                             *([Student.schoolyr == yr_filter] if yr_filter else [])).all()) if incident_hashes else []
    hash_gender = {s.ssid_hash: s.gender for s in students_all}
    hash_grade  = {s.ssid_hash: s.grade  for s in students_all}

    # Incident rate per 100 students enrolled at any time in the year, the same denominator as
    # _suspension_rate(). Don't filter on exit_date: a year-end exit date would empty past years.
    enrolled_q = Student.query
    if yr_filter:
        enrolled_q = enrolled_q.filter(Student.schoolyr == yr_filter)
    if site_filter:
        enrolled_q = enrolled_q.filter(Student.site_id == site_filter)
    total_enrolled  = enrolled_q.count() or 1
    incident_rate   = round(total_incidents / total_enrolled * 100, 1)

    # By month
    month_dict = defaultdict(int)
    _mon_names = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec']
    for i in all_inc:
        if i.incident_date:
            month_dict[i.incident_date.month] += 1
    month_labels = [_mon_names[m-1] for m in sorted(month_dict)]
    month_counts = [month_dict[m] for m in sorted(month_dict)]

    # By site (bar chart)
    site_dict  = defaultdict(int)
    for i in all_inc:
        site_dict[i.site or 'Unknown'] += 1
    site_items  = sorted(site_dict.items(), key=lambda x: x[1], reverse=True)
    site_labels = [s for s, _ in site_items]
    site_counts = [c for _, c in site_items]

    # Top infractions
    infraction_dict = defaultdict(int)
    for i in all_inc:
        label = i.major or i.minor
        if label:
            infraction_dict[label] += 1
    top_infractions   = sorted(infraction_dict.items(), key=lambda x: x[1], reverse=True)[:8]
    infraction_labels = [k for k, _ in top_infractions]
    infraction_counts = [v for _, v in top_infractions]

    # By day of week
    dow_order = ['Monday','Tuesday','Wednesday','Thursday','Friday']
    dow_dict  = defaultdict(int)
    for i in all_inc:
        if i.day_of_week and i.day_of_week in dow_order:
            dow_dict[i.day_of_week] += 1
    dow_labels = dow_order
    dow_counts = [dow_dict[d] for d in dow_order]

    # By gender
    _gen_map   = {'M': 'Male', 'F': 'Female', 'X': 'Non-Binary', 'U': 'Unknown'}
    gender_dict = defaultdict(int)
    for i in all_inc:
        g = hash_gender.get(hash_ssid(i.sisid, _secret_key), 'Unknown') if i.sisid else 'Unknown'
        gender_dict[_gen_map.get(g, 'Unknown')] += 1
    gender_labels = list(gender_dict.keys())
    gender_counts = list(gender_dict.values())

    # By grade
    _grade_order = ['TK','KN','1','2','3','4','5','6','7','8','9','10','11','12']
    grade_dict   = defaultdict(int)
    for i in all_inc:
        gr = hash_grade.get(hash_ssid(i.sisid, _secret_key), 'N/A') if i.sisid else 'N/A'
        grade_dict[gr] += 1
    grade_sorted  = sorted(grade_dict.items(), key=lambda x: _grade_order.index(x[0]) if x[0] in _grade_order else 99)
    grade_labels  = [g for g, _ in grade_sorted]
    grade_counts  = [c for _, c in grade_sorted]

    # Site table
    site_table = defaultdict(lambda: {'major': 0, 'minor': 0, 'susp': 0.0})
    for i in all_inc:
        s = i.site or 'Unknown'
        if i.major:   site_table[s]['major'] += 1
        elif i.minor: site_table[s]['minor'] += 1
        site_table[s]['susp'] += i.suspended_days or 0
    site_table_data = sorted(site_table.items(), key=lambda x: x[1]['major'] + x[1]['minor'], reverse=True)

    # Suspension Rate indicator — full-year retrospective figure, comparable year over year
    # the same way the Chronic Absenteeism Rate indicator is on the Absenteeism dashboard.
    indicator_yr = yr_filter or (Organization.query.get(1).current_school_year if Organization.query.get(1) else None)
    sr_pct, sr_count, sr_total, sr_site_rows = _suspension_rate(indicator_yr, site_filter)
    sr_prior_pct = None
    if indicator_yr:
        prior_yr = _prior_schoolyr(indicator_yr)
        if prior_yr:
            sr_prior_pct = _suspension_rate(prior_yr, site_filter)[0]
    sr_status = _rate_status(sr_pct) if sr_pct is not None else None
    sr_change = _rate_change(sr_pct, sr_prior_pct)

    return render_template('dashboard/discipline.html',
        current_page_name='Discipline',
        total_incidents=total_incidents, major_count=major_count,
        minor_count=minor_count, total_susp_days=total_susp_days,
        incident_rate=incident_rate,
        month_labels=month_labels, month_counts=month_counts,
        site_labels=site_labels, site_counts=site_counts,
        infraction_labels=infraction_labels, infraction_counts=infraction_counts,
        dow_labels=dow_labels, dow_counts=dow_counts,
        gender_labels=gender_labels, gender_counts=gender_counts,
        grade_labels=grade_labels, grade_counts=grade_counts,
        site_table_data=site_table_data,
        indicator_yr=indicator_yr, sr_pct=sr_pct, sr_count=sr_count, sr_total=sr_total,
        sr_site_rows=sr_site_rows, sr_status=sr_status, sr_change=sr_change,
    )


# =============================================================================
# INCIDENTS
# =============================================================================

@routes_blueprint.route('/incidents', methods=['GET'])
@login_required
def incidents():
    page, per_page, offset = _page_args()
    search      = request.args.get('search', '').strip()
    site_filter = request.args.get('site_filter', '').strip()
    if not current_user.has_all_site_access:
        # Incident.site stores the site acronym string, not the numeric site_id
        # every other table uses — _clamp_site_filter doesn't apply here.
        allowed_acronyms = {
            s.site_acronyms for s in Site.query.filter(Site.id.in_(current_user.allowed_site_ids)).all()
        }
        if site_filter not in allowed_acronyms:
            site_filter = current_user.site.site_acronyms
    type_filter = request.args.get('type_filter', '').strip()
    yr_filter   = request.args.get('schoolyr', '').strip() or session.get('active_schoolyr', '')

    query = Incident.query
    if search:
        query = query.filter(db.or_(
            Incident.sisid.ilike(f'%{search}%'),
            Incident.incident_id.ilike(f'%{search}%'),
            Incident.major.ilike(f'%{search}%'),
            Incident.minor.ilike(f'%{search}%'),
        ))
    if site_filter:
        query = query.filter(Incident.site == site_filter)
    if type_filter == 'major':
        query = query.filter(Incident.major.isnot(None), Incident.major != '')
    elif type_filter == 'minor':
        query = query.filter(Incident.minor.isnot(None), Incident.minor != '')
    if yr_filter:
        query = query.filter(Incident.schoolyr == yr_filter)
    _t_keys = _teacher_ssid_keys()
    if _t_keys is not None:
        query = query.filter(Incident.sisid.in_(_t_keys[1])) if _t_keys[1] else query.filter(db.false())

    total       = query.count()
    incidents_q = query.order_by(Incident.incident_date.desc().nullslast(), Incident.id).offset(offset).limit(per_page).all()
    pagination  = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')
    sites       = sorted({i.site for i in Incident.query.with_entities(Incident.site).distinct() if i.site})
    # Incident.sisid stays plaintext, so rather than decrypting Student.ssid district-wide,
    # hash this page's (already plaintext) sisids and look students up by ssid_hash — bounded
    # to the current page, and no decryption needed on either side. See discipline() above
    # for the same pattern.
    _secret_key = current_app.config['BLIND_INDEX_KEY']
    page_hashes = {hash_ssid(i.sisid, _secret_key) for i in incidents_q if i.sisid}
    stu_by_hash = (Student.query.with_entities(Student.ssid_hash, Student.id)
                   .filter(Student.ssid_hash.in_(page_hashes)).all()) if page_hashes else []
    hash_to_id  = {s.ssid_hash: s.id for s in stu_by_hash}
    ssid_to_id  = {i.sisid: hash_to_id[hash_ssid(i.sisid, _secret_key)]
                   for i in incidents_q if i.sisid and hash_ssid(i.sisid, _secret_key) in hash_to_id}

    return render_template('incidents.html',
        incidents=incidents_q, pagination=pagination, per_page=per_page,
        total=total, sites=sites, site_filter=site_filter,
        type_filter=type_filter, yr_filter=yr_filter,
        ssid_to_id=ssid_to_id,
        current_page_name='Incidents')


# =============================================================================
# TEACHERS
# =============================================================================

@routes_blueprint.route('/teachers', methods=['GET'])
@login_required
def teachers():
    page, per_page, offset = _page_args()
    search      = request.args.get('search', '').strip()
    site_filter = _clamp_site_filter(request.args.get('site_filter', '').strip())
    dept_filter = request.args.get('dept_filter', '').strip()

    query = Teacher.query
    if search:
        query = query.filter(
            db.or_(Teacher.first_name.ilike(f'%{search}%'),
                   Teacher.last_name.ilike(f'%{search}%'),
                   Teacher.employee_id.ilike(f'%{search}%'))
        )
    if site_filter:
        query = query.filter(Teacher.site_id == site_filter)
    if dept_filter:
        query = query.filter(Teacher.department == dept_filter)

    total      = query.count()
    teachers_q = query.order_by(Teacher.last_name.asc(), Teacher.first_name.asc(), Teacher.id).offset(offset).limit(per_page).all()
    pagination = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')
    sites      = Site.query.order_by(Site.site_name.asc()).all()
    departments = sorted({t.department for t in Teacher.query.all() if t.department})

    return render_template('teachers.html',
        teachers=teachers_q, pagination=pagination, per_page=per_page,
        sites=sites, departments=departments, dept_filter=dept_filter,
        site_filter=site_filter,
        current_page_name='Teachers')


@routes_blueprint.route('/add_teacher', methods=['GET', 'POST'])
@login_required
def add_teacher():
    return redirect(url_for('routes.teachers'))


@routes_blueprint.route('/teacher/<int:teacher_id>', methods=['GET'])
@login_required
def teacher_details(teacher_id):
    teacher = Teacher.query.get_or_404(teacher_id)
    require_site_access(teacher.site_id)
    # A teacher page lists that teacher's students — Teachers may open only their own.
    if current_user.is_teacher:
        own = current_user.teacher_record
        if not own or teacher.id != own.id:
            abort(403)
    # Flat, deduplicated list of students across all teacher's courses, for the active school
    # year only (a section holds a separate Student row per year for each year it's scheduled).
    yr_filter = session.get('active_schoolyr', '')
    seen = set()
    teacher_students = []
    for course in teacher.courses:
        for student in course.students:
            if yr_filter and student.schoolyr != yr_filter:
                continue
            if student.id not in seen:
                seen.add(student.id)
                teacher_students.append((student, course))
    teacher_students.sort(key=lambda x: (x[0].last_name, x[0].first_name))

    course_ids = {course.id for _, course in teacher_students}
    student_dates = {
        (r.student_id, r.course_id): (r.start_date, r.leave_date)
        for r in db.session.execute(
            student_course.select().where(student_course.c.course_id.in_(course_ids))
        ).all()
    } if course_ids else {}
    active_student_count = sum(
        1 for student, course in teacher_students
        if student_dates.get((student.id, course.id), (None, None))[1] is None
    )

    return render_template('teacher_details.html', teacher=teacher,
                           teacher_students=teacher_students,
                           enrolled_counts=_section_enrollment_counts([c.id for c in teacher.courses], yr_filter),
                           student_dates=student_dates,
                           active_student_count=active_student_count,
                           current_page_name=f'{teacher.first_name} {teacher.last_name}')


@routes_blueprint.route('/edit_teacher/<int:teacher_id>', methods=['GET', 'POST'])
@login_required
def edit_teacher(teacher_id):
    is_admin()
    teacher = Teacher.query.get_or_404(teacher_id)
    form = TeacherForm(obj=teacher)
    form.site_id.choices = [(s.id, s.site_name) for s in Site.query.order_by(Site.site_name).all()]

    if form.validate_on_submit():
        conflict = Teacher.query.filter(
            Teacher.employee_id == form.employee_id.data.strip(),
            Teacher.id != teacher.id
        ).first()
        if conflict:
            flash('A teacher with this Employee ID already exists.', 'danger')
            return render_template('add_teacher.html', form=form, current_page_name='Edit Teacher')
        teacher.first_name  = form.first_name.data
        teacher.middle_name = form.middle_name.data or None
        teacher.last_name   = form.last_name.data
        teacher.employee_id = form.employee_id.data.strip()
        teacher.email       = form.email.data or None
        teacher.department  = form.department.data or None
        teacher.site_id     = form.site_id.data
        teacher.status      = form.status.data
        db.session.commit()
        flash('Teacher updated successfully!', 'success')
        return redirect(url_for('routes.teacher_details', teacher_id=teacher.id))

    return render_template('add_teacher.html', form=form, current_page_name='Edit Teacher')


@routes_blueprint.route('/delete_teacher/<int:teacher_id>', methods=['POST'])
@login_required
def delete_teacher(teacher_id):
    is_admin()
    teacher = Teacher.query.get_or_404(teacher_id)
    db.session.delete(teacher)
    db.session.commit()
    flash('Teacher deleted successfully!', 'warning')
    return redirect(url_for('routes.teachers'))


# =============================================================================
# COURSES
# =============================================================================

@routes_blueprint.route('/courses', methods=['GET'])
@login_required
def courses():
    page, per_page, offset = _page_args()
    search       = request.args.get('search', '').strip()
    site_filter  = _clamp_site_filter(request.args.get('site_filter', '').strip())
    grade_filter = request.args.get('grade_filter', '').strip()
    dept_filter  = request.args.get('dept_filter', '').strip()

    query = Course.query.outerjoin(Teacher, Course.teacher_id == Teacher.id)
    if search:
        query = query.filter(
            db.or_(Course.course_name.ilike(f'%{search}%'),
                   Course.section_id.ilike(f'%{search}%'))
        )
    if site_filter:
        query = query.filter(Course.site_id == site_filter)
    if grade_filter:
        query = query.filter(Course.grade_level == grade_filter)
    if dept_filter:
        query = query.filter(Course.department == dept_filter)

    total       = query.count()
    courses_q   = query.order_by(Course.course_name.asc(), Course.id).offset(offset).limit(per_page).all()
    pagination  = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')
    sites       = Site.query.order_by(Site.site_name.asc()).all()
    departments = sorted({c.department for c in Course.query.all() if c.department})

    return render_template('courses.html',
        courses=courses_q, pagination=pagination, per_page=per_page,
        sites=sites, grades=_GRADE_LIST, departments=departments,
        dept_filter=dept_filter, site_filter=site_filter, current_page_name='Courses')


@routes_blueprint.route('/add_course', methods=['GET', 'POST'])
@login_required
def add_course():
    return redirect(url_for('routes.courses'))


@routes_blueprint.route('/course/<int:course_id>', methods=['GET'])
@login_required
def course_details(course_id):
    course = Course.query.get_or_404(course_id)
    require_site_access(course.site_id)
    # A course page lists its whole roster — Teachers may open only sections they teach.
    if current_user.is_teacher:
        own = current_user.teacher_record
        if not own or course.teacher_id != own.id:
            abort(403)
    student_dates = {
        r.student_id: (r.start_date, r.leave_date)
        for r in db.session.execute(
            student_course.select().where(student_course.c.course_id == course.id)
        ).all()
    }
    # The section's roster for the active school year (it holds each year's Student rows).
    yr_filter = session.get('active_schoolyr', '')
    roster = [st for st in course.students if not yr_filter or st.schoolyr == yr_filter]
    enrolled = sum(1 for st in roster if (student_dates.get(st.id) or (None, None))[1] is None)
    return render_template('course_details.html', course=course,
                           student_dates=student_dates, roster=roster, enrolled=enrolled,
                           current_page_name=course.course_name)


@routes_blueprint.route('/edit_course/<int:course_id>', methods=['GET', 'POST'])
@login_required
def edit_course(course_id):
    is_admin()
    course = Course.query.get_or_404(course_id)
    form = CourseForm(obj=course)
    form.teacher_id.choices = [
        (t.id, f'{t.last_name}, {t.first_name}')
        for t in Teacher.query.order_by(Teacher.last_name).all()
    ]
    form.site_id.choices = [(s.id, s.site_name) for s in Site.query.order_by(Site.site_name).all()]

    if form.validate_on_submit():
        conflict = Course.query.filter(
            Course.course_code == form.course_code.data.strip().upper(),
            Course.id != course.id
        ).first()
        if conflict:
            flash('A course with this code already exists.', 'danger')
            return render_template('add_course.html', form=form, current_page_name='Edit Course')
        course.course_name   = form.course_name.data
        course.course_code   = form.course_code.data.strip().upper()
        course.grade_level   = form.grade_level.data or None
        course.period        = form.period.data or None
        course.description   = form.description.data or None
        course.max_students  = form.max_students.data or None
        course.status        = form.status.data
        course.teacher_id    = form.teacher_id.data
        course.site_id       = form.site_id.data
        db.session.commit()
        flash('Course updated successfully!', 'success')
        return redirect(url_for('routes.course_details', course_id=course.id))

    return render_template('add_course.html', form=form, current_page_name='Edit Course')


@routes_blueprint.route('/delete_course/<int:course_id>', methods=['POST'])
@login_required
def delete_course(course_id):
    is_admin()
    course = Course.query.get_or_404(course_id)
    db.session.delete(course)
    db.session.commit()
    flash('Course deleted successfully!', 'warning')
    return redirect(url_for('routes.courses'))


# =============================================================================
# PARENTS
# =============================================================================

@routes_blueprint.route('/parents', methods=['GET'])
@login_required
def parents():
    page, per_page, offset = _page_args()
    search = request.args.get('search', '').strip()

    query = Parent.query
    # Parent has no site_id of its own — in scope for a site when at least one linked
    # student is enrolled there (same rule as parent_details). The session value is
    # already clamped to the user's allowed sites by set_session_defaults(); blank
    # (all sites) is only possible for has_all_site_access users.
    site_filter = session.get('active_site_filter', '')
    if site_filter:
        query = query.filter(Parent.students.any(Student.site_id == site_filter))
    _t_ids = _teacher_student_ids()
    if _t_ids is not None:
        query = query.filter(Parent.students.any(Student.student_id.in_(_t_ids))) if _t_ids else query.filter(db.false())
    if search:
        # Parent.email is encrypted at rest, so it can't be searched with ilike() against
        # ciphertext — dropped from this OR, matching /users' own email-less search.
        query = query.filter(
            db.or_(Parent.first_name.ilike(f'%{search}%'),
                   Parent.last_name.ilike(f'%{search}%'))
        )

    total      = query.count()
    parents_q  = query.order_by(Parent.last_name.asc(), Parent.first_name.asc(), Parent.id).offset(offset).limit(per_page).all()
    pagination = Pagination(page=page, per_page=per_page, total=total, css_framework='bootstrap5')

    return render_template('parents.html',
        parents=parents_q, pagination=pagination, per_page=per_page,
        current_page_name='Parents')


@routes_blueprint.route('/add_parent', methods=['GET', 'POST'])
@login_required
def add_parent():
    return redirect(url_for('routes.parents'))


@routes_blueprint.route('/parent/<int:parent_id>', methods=['GET'])
@login_required
def parent_details(parent_id):
    parent = Parent.query.get_or_404(parent_id)
    # Parent has no site_id of its own — it's in scope for a site if at least one of
    # the parent's linked students is enrolled there (siblings can span sites).
    if not current_user.has_all_site_access and not any(
        s.site_id in current_user.allowed_site_ids for s in parent.students
    ):
        abort(403)
    if not any(_student_visible(s) for s in parent.students):
        abort(403)

    # parent.students holds one row per school year per linked child — bulk upload
    # links every year's Student row for a stu_id (see _process_parents_rows), since
    # Student is unique on (student_id, schoolyr). Collapse that to one row per
    # child so the same student doesn't list once per year, preferring the record
    # for the active School Year filter when the child has one that year.
    from collections import defaultdict
    schoolyr_filter = session.get('active_schoolyr', '')
    by_student_id = defaultdict(list)
    for s in parent.students:
        by_student_id[s.student_id].append(s)
    linked_students = []
    for rows in by_student_id.values():
        match = next((r for r in rows if r.schoolyr == schoolyr_filter), None) if schoolyr_filter else None
        linked_students.append(match or max(rows, key=lambda r: r.schoolyr or ''))
    linked_students.sort(key=lambda s: (s.last_name or '', s.first_name or ''))

    return render_template('parent_details.html', parent=parent, linked_students=linked_students,
                           current_page_name=f'{parent.first_name} {parent.last_name}')


@routes_blueprint.route('/edit_parent/<int:parent_id>', methods=['GET', 'POST'])
@login_required
def edit_parent(parent_id):
    is_admin()
    parent = Parent.query.get_or_404(parent_id)
    form = ParentForm(obj=parent)
    form.student_ids.choices = [
        (s.id, f'{s.last_name}, {s.first_name} ({s.student_id})')
        for s in Student.query.order_by(Student.last_name).all()
    ]

    if request.method == 'GET':
        form.student_ids.data = [s.id for s in parent.students]

    if form.validate_on_submit():
        parent.first_name   = form.first_name.data
        parent.middle_name  = form.middle_name.data or None
        parent.last_name    = form.last_name.data
        parent.relationship = form.relationship.data
        parent.email        = form.email.data or None
        parent.phone        = form.phone.data or None
        parent.status       = form.status.data
        parent.students     = Student.query.filter(Student.id.in_(form.student_ids.data or [])).all()
        db.session.commit()
        flash('Parent updated successfully!', 'success')
        return redirect(url_for('routes.parent_details', parent_id=parent.id))

    return render_template('add_parent.html', form=form, current_page_name='Edit Parent')


@routes_blueprint.route('/delete_parent/<int:parent_id>', methods=['POST'])
@login_required
def delete_parent(parent_id):
    is_admin()
    parent = Parent.query.get_or_404(parent_id)
    db.session.delete(parent)
    db.session.commit()
    flash('Parent deleted successfully!', 'warning')
    return redirect(url_for('routes.parents'))


# =============================================================================
# CALPADS COMPLIANCE
# =============================================================================

@routes_blueprint.route('/calpads')
@login_required
def calpads_compliance():
    schoolyr    = session.get('active_schoolyr', '') or _default_schoolyr()
    site_filter = session.get('active_site_filter', '')

    VALID_ETHNICITY = {'100', '200', '300', '400', '500', '600', '700', '800', '900'}
    VALID_GENDER    = {'M', 'F', 'N', 'X'}

    base = Student.query.filter(Student.schoolyr == schoolyr)
    if site_filter:
        base = base.filter(Student.site_id == site_filter)

    total_students = base.count()

    def run_check(q):
        # Counts stay site-wide (a data-quality total); the drill-down list of names is
        # limited to a Teacher's own students, like every other student-level list.
        rows = q.order_by(Student.last_name, Student.first_name).all()
        return len(rows), [r for r in rows if _student_visible(r)]

    # Identity & Demographics
    ssid_count,    ssid_stu    = run_check(base.filter(Student.ssid_hash.is_(None)))
    # SSID format (must be exactly 10 digits) can't be checked with SQL REGEXP against an
    # encrypted column, so this one filters in Python instead of through run_check().
    import re as _re
    ssid_fmt_stu = [
        s for s in base.filter(Student.ssid_hash.isnot(None)).order_by(Student.last_name, Student.first_name).all()
        if s.ssid and not _re.match(r'^[0-9]{10}$', s.ssid)
    ]
    ssid_fmt_count = len(ssid_fmt_stu)
    dob_count,     dob_stu     = run_check(base.filter(Student.date_of_birth.is_(None)))
    gnd_m_count,   gnd_m_stu   = run_check(base.filter(db.or_(Student.gender.is_(None),     Student.gender == '')))
    gnd_i_count,   gnd_i_stu   = run_check(base.filter(Student.gender.isnot(None), Student.gender != '', ~Student.gender.in_(list(VALID_GENDER))))
    eth_m_count,   eth_m_stu   = run_check(base.filter(db.or_(Student.ethnicity.is_(None),  Student.ethnicity == '')))
    eth_i_count,   eth_i_stu   = run_check(base.filter(Student.ethnicity.isnot(None), Student.ethnicity != '', ~Student.ethnicity.in_(list(VALID_ETHNICITY))))

    # Enrollment
    enter_count,   enter_stu   = run_check(base.filter(Student.enter_date.is_(None)))
    exit_x_count,  exit_x_stu  = run_check(base.filter(Student.exit_date.isnot(None), Student.enter_date.isnot(None), Student.exit_date < Student.enter_date))

    # Program Flags
    swd_count,     swd_stu     = run_check(base.filter(Student.sed504 == True, db.or_(Student.disability.is_(None), Student.disability == '')))
    el_count,      el_stu      = run_check(base.filter(db.or_(Student.english_status.is_(None), Student.english_status == '')))

    # Attendance — a student can never legitimately be absent more days than there were
    # school days in the year; more recorded absence rows than that is a data-integrity
    # red flag (duplicate import, wrong school year on the row, bad date range), not a
    # real attendance pattern, and CALPADS SIRS submissions can reject on it.
    total_school_days = None
    if schoolyr and '-' in schoolyr:
        _start_year = int(schoolyr.split('-')[0])
        total_school_days = max(_count_weekdays(*_school_year_bounds(_start_year)), 1)

    over_days_count, over_days_stu = 0, []
    if total_school_days:
        abs_per_ssid = (
            db.session.query(Absence.ssid_hash.label('ssid_hash'), func.count(Absence.id).label('abs_cnt'))
            .filter(Absence.school_yr == schoolyr)
            .group_by(Absence.ssid_hash).subquery()
        )
        over_days_count, over_days_stu = run_check(
            base.join(abs_per_ssid, abs_per_ssid.c.ssid_hash == Student.ssid_hash)
                .filter(abs_per_ssid.c.abs_cnt > total_school_days)
        )

    checks = {
        'identity': [
            {'id': 'missing_ssid',      'label': 'Missing SSID',             'submission': 'All Submissions', 'severity': 'critical',
             'desc': 'State Student ID is required for all CALPADS submissions.',
             'count': ssid_count,   'students': ssid_stu,   'students_url': url_for('routes.students', subgroup='no_ssid')},
            {'id': 'invalid_ssid_format', 'label': 'Invalid SSID Format',   'submission': 'All Submissions', 'severity': 'warning',
             'desc': 'SSID must be exactly 10 digits per CALPADS specification.',
             'count': ssid_fmt_count, 'students': ssid_fmt_stu, 'students_url': None},
            {'id': 'missing_dob',       'label': 'Missing Date of Birth',    'submission': 'SDEM / CENR',     'severity': 'critical',
             'desc': 'Date of birth is required for SDEM and all enrollment records.',
             'count': dob_count,    'students': dob_stu,    'students_url': None},
            {'id': 'missing_gender',    'label': 'Missing Gender',           'submission': 'SDEM',            'severity': 'critical',
             'desc': 'Gender code is required for student demographic reporting.',
             'count': gnd_m_count,  'students': gnd_m_stu,  'students_url': None},
            {'id': 'invalid_gender',    'label': 'Invalid Gender Code',      'submission': 'SDEM',            'severity': 'warning',
             'desc': 'Gender must be one of: M, F, N, X per CALPADS specification.',
             'count': gnd_i_count,  'students': gnd_i_stu,  'students_url': None},
            {'id': 'missing_ethnicity', 'label': 'Missing Ethnicity',        'submission': 'SDEM',            'severity': 'critical',
             'desc': 'Ethnicity code is required for student demographic reporting.',
             'count': eth_m_count,  'students': eth_m_stu,  'students_url': None},
            {'id': 'invalid_ethnicity', 'label': 'Invalid Ethnicity Code',   'submission': 'SDEM',            'severity': 'warning',
             'desc': 'Ethnicity must be a valid 3-digit CALPADS code (100–900).',
             'count': eth_i_count,  'students': eth_i_stu,  'students_url': None},
        ],
        'enrollment': [
            {'id': 'missing_enter_date',  'label': 'Missing Enrollment Date',       'submission': 'CENR / SENR', 'severity': 'critical',
             'desc': 'Enter date is required for all enrollment reporting.',
             'count': enter_count,  'students': enter_stu,  'students_url': None},
            {'id': 'exit_before_enter',   'label': 'Exit Date Before Enrollment',   'submission': 'CENR / SENR', 'severity': 'critical',
             'desc': 'Exit date cannot be earlier than the enrollment date.',
             'count': exit_x_count, 'students': exit_x_stu, 'students_url': None},
        ],
        'programs': [
            {'id': 'swd_no_disability',   'label': '504/SWD Flag Without Disability Code', 'submission': 'SPRG', 'severity': 'warning',
             'desc': 'Students flagged as SWD/504 must have a disability code for SPRG reporting.',
             'count': swd_count,    'students': swd_stu,    'students_url': url_for('routes.students', subgroup='sed504')},
            {'id': 'missing_el_status',   'label': 'Missing English Language Status',       'submission': 'SELA', 'severity': 'warning',
             'desc': 'All students must have an English Language Acquisition status (EL, IFEP, RFEP, EO).',
             'count': el_count,     'students': el_stu,     'students_url': None},
        ],
        'attendance': [
            {'id': 'absences_exceed_school_days', 'label': 'Absences Exceed Total School Days', 'submission': 'SIRS', 'severity': 'critical',
             'desc': f'A student cannot be absent more days than the {total_school_days} school days in {schoolyr}.' if total_school_days
                     else 'A student cannot be absent more days than there are school days in the year.',
             'count': over_days_count, 'students': over_days_stu, 'students_url': None},
        ],
    }

    total_critical = sum(c['count'] for g in checks.values() for c in g if c['severity'] == 'critical')
    total_warning  = sum(c['count'] for g in checks.values() for c in g if c['severity'] == 'warning')

    # Count distinct students with at least one flag, not summed check counts,
    # since one student can trip multiple checks at once.
    flagged_ids = {s.id for g in checks.values() for c in g for s in c['students']}
    if total_students:
        pct_clean = round((total_students - len(flagged_ids)) / total_students * 100, 1)
        if flagged_ids and pct_clean >= 100:
            pct_clean = 99.9
    else:
        pct_clean = 100.0

    return render_template('dashboard/calpads.html',
        checks=checks,
        total_students=total_students,
        total_critical=total_critical,
        total_warning=total_warning,
        pct_clean=pct_clean,
        current_page_name='CALPADS Compliance',
    )


