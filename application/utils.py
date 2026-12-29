"""
Utility functions for the AssistITK12 application.
Contains reusable validation and helper functions.
"""
import re
import hmac as _hmac
import hashlib
import base64
from typing import Tuple, Optional
from cryptography.fernet import Fernet, InvalidToken


def _get_fernet(encryption_key: str) -> Fernet:
    """Derive a Fernet instance from the app's DATA_ENCRYPTION_KEY.

    Deliberately not SECRET_KEY — data-at-rest encryption and session/CSRF signing are
    different trust boundaries and use different keys, so a leak of one doesn't
    compromise the other. (Rotating SECRET_KEY also needs BLIND_INDEX_KEY pinned —
    see config.py — since the lookup hashes below default to SECRET_KEY.)
    """
    key = base64.urlsafe_b64encode(hashlib.sha256(encryption_key.encode()).digest())
    return Fernet(key)


def encrypt_mail_password(password: str, encryption_key: str) -> str:
    """Encrypt a plain-text value (SMTP/FTP password, user email) for storage.

    `encryption_key` should be app.config['DATA_ENCRYPTION_KEY'] — see _get_fernet.
    """
    if not password:
        return ''
    return _get_fernet(encryption_key).encrypt(password.encode()).decode()


def hash_email(email: str, secret_key: str) -> str:
    """HMAC-SHA256 of the normalised email — used as the DB lookup/uniqueness token.

    `secret_key` should be app.config['BLIND_INDEX_KEY'] (defaults to SECRET_KEY — see
    config.py): this is a one-way lookup index, not data-at-rest encryption.
    """
    return _hmac.new(
        secret_key.encode('utf-8'),
        email.strip().lower().encode('utf-8'),
        hashlib.sha256
    ).hexdigest()


def hash_ssid(ssid: str, secret_key: str) -> str:
    """HMAC-SHA256 of the SSID — a deterministic blind index so encrypted SSIDs can still
    be joined/grouped/filtered in SQL (Student.ssid_hash == Absence.ssid_hash) without ever
    decrypting. Same rationale as hash_email: a lookup index, not data-at-rest encryption,
    so it's keyed by BLIND_INDEX_KEY. No case-folding (SSIDs are numeric), just whitespace-strip.
    """
    return _hmac.new(
        secret_key.encode('utf-8'),
        ssid.strip().encode('utf-8'),
        hashlib.sha256
    ).hexdigest()


def make_ftp_client(use_tls: bool, ca_bundle: Optional[str] = None):
    """Return an ftplib client. For FTPS, verify the server certificate and hostname.

    ftplib.FTP_TLS() with no context falls back to an *unverified* SSL context, so anyone
    on the network path could impersonate the server and capture the FTP password and
    every student CSV. `ca_bundle` (app.config['FTP_CA_BUNDLE']) supports private CAs.
    """
    import ftplib
    import ssl
    if not use_tls:
        return ftplib.FTP()
    return ftplib.FTP_TLS(context=ssl.create_default_context(cafile=ca_bundle))


def decrypt_mail_password(encrypted: str, encryption_key: str) -> str:
    """Decrypt a stored value (SMTP/FTP password, user email). Returns '' on failure.

    `encryption_key` should be app.config['DATA_ENCRYPTION_KEY'] — see _get_fernet.
    """
    if not encrypted:
        return ''
    try:
        return _get_fernet(encryption_key).decrypt(encrypted.encode()).decode()
    except InvalidToken:
        return ''


def reset_id_sequences(session, metadata):
    """Move every table's id sequence past its highest id.

    Postgres doesn't advance a sequence when a row is inserted with an explicit id (the
    seeders and the MySQL import do this), so the next normal insert would fail with a
    duplicate key. Call it in the same transaction, after the inserts.
    """
    from sqlalchemy import text
    quote = session.get_bind().dialect.identifier_preparer.quote
    for table in metadata.sorted_tables:
        if 'id' in table.c and table.c.id.primary_key:
            name = quote(table.name)
            session.execute(text(
                f"SELECT setval(pg_get_serial_sequence(:t, 'id'), "
                f"COALESCE((SELECT MAX(id) FROM {name}), 0) + 1, false)"
            ), {'t': name})


def validate_password(password: str, min_length: int = 12) -> Tuple[bool, Optional[str]]:
    """
    Validate password complexity requirements.

    Password must:
    - Be at least min_length characters long (default 12)
    - Contain at least one uppercase letter
    - Contain at least one lowercase letter
    - Contain at least one number
    - Contain at least one special character

    Args:
        password (str): The password to validate
        min_length (int): Minimum password length (default: 12)

    Returns:
        Tuple[bool, Optional[str]]: (is_valid, error_message)
            - is_valid: True if password meets all requirements, False otherwise
            - error_message: Description of validation failure, None if valid

    Example:
        >>> is_valid, error = validate_password("MyP@ssw0rd123")
        >>> if not is_valid:
        ...     flash(error, 'danger')
    """
    if not password:
        return False, "Password is required"

    if len(password) < min_length:
        return False, f"Password must be at least {min_length} characters long"

    if not re.search(r'[A-Z]', password):
        return False, "Password must contain at least one uppercase letter"

    if not re.search(r'[a-z]', password):
        return False, "Password must contain at least one lowercase letter"

    if not re.search(r'[0-9]', password):
        return False, "Password must contain at least one number"

    if not re.search(r'[!@#$%^&*(),.?":{}|<>]', password):
        return False, "Password must contain at least one special character (!@#$%^&*(),.?\":{}|<>)"

    return True, None


def validate_file_upload(file, allowed_extensions=None, max_size_mb=12):
    """
    Validate uploaded files for security using both extension and magic byte checks.

    Defends against:
    - Extension spoofing (e.g., malware.php renamed to malware.jpg)
    - Oversized uploads
    - Empty files

    Args:
        file: FileStorage object from request.files
        allowed_extensions (set): Set of allowed file extensions (e.g., {'.jpg', '.pdf'})
        max_size_mb (int): Maximum file size in megabytes

    Returns:
        Tuple[bool, Optional[str]]: (is_valid, error_message)
    """
    import os

    # Magic bytes (file signatures) for allowed types
    MAGIC_BYTES = {
        b'\xff\xd8\xff': '.jpg',         # JPEG
        b'\x89PNG\r\n\x1a\n': '.png',   # PNG
        b'%PDF': '.pdf',                 # PDF
    }

    if allowed_extensions is None:
        allowed_extensions = {'.jpg', '.jpeg', '.png', '.pdf'}

    if not file or not file.filename:
        return False, "No file selected"

    # 1. Check file extension
    file_ext = os.path.splitext(file.filename)[1].lower()
    if file_ext not in allowed_extensions:
        allowed = ', '.join(sorted(allowed_extensions))
        return False, f"Invalid file type. Allowed types: {allowed}"

    # 2. Check file size
    file.seek(0, os.SEEK_END)
    file_length = file.tell()
    file.seek(0)  # Reset file pointer

    if file_length == 0:
        return False, "File is empty"

    max_bytes = max_size_mb * 1024 * 1024
    if file_length > max_bytes:
        return False, f"File size exceeds {max_size_mb}MB limit"

    # 3. Validate actual file content using magic bytes
    header = file.read(8)
    file.seek(0)  # Reset file pointer after reading

    matched_type = None
    for magic, ext in MAGIC_BYTES.items():
        if header.startswith(magic):
            matched_type = ext
            break

    if matched_type is None:
        return False, "File content does not match an allowed file type (JPG, PNG, PDF)"

    # 4. Ensure extension matches the actual file content
    # .jpg and .jpeg both map to the JPEG magic bytes
    if matched_type == '.jpg' and file_ext not in {'.jpg', '.jpeg'}:
        return False, "File extension does not match file content"
    elif matched_type != '.jpg' and file_ext != matched_type:
        return False, "File extension does not match file content"

    return True, None
