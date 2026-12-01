import csv
import io
import json
import secrets
import time
import threading
import logging
from flask import Flask, render_template, request, jsonify, send_file, redirect, url_for, flash, session, Response
from datetime import datetime, timedelta
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from flask_wtf.csrf import CSRFProtect, CSRFError
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from database_controller import DatabaseController
from agent import (
    AVAILABLE_MODELS,
    MODEL_ID,
    clear_user_history,
    create_agent,
    get_response,
    get_response_with_meta,
    iter_stream_response,
    reset_agent,
)
import dotenv
import os

# Load environment variables from .env file (independent of working directory)
dotenv.load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'))
app = Flask(__name__)
app.secret_key = os.getenv('FLASK_SECRET_KEY') or os.urandom(24).hex()

# CSRF protection for all state-changing endpoints
csrf = CSRFProtect(app)

_rate_limit_lock = threading.Lock()
_rate_limit_buckets = {}


def _check_rate_limit(bucket: str, max_requests: int, window_seconds: int) -> bool:
    """Sliding-window rate limiter; returns True if allowed, False if throttled."""
    if app.config.get('DISABLE_RATE_LIMIT'):
        return True
    now = time.time()
    cutoff = now - window_seconds
    with _rate_limit_lock:
        hits = [t for t in _rate_limit_buckets.get(bucket, []) if t > cutoff]
        if len(hits) >= max_requests:
            _rate_limit_buckets[bucket] = hits
            return False
        hits.append(now)
        _rate_limit_buckets[bucket] = hits
        return True


@app.after_request
def _add_security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    return response

@app.before_request
def _make_session_permanent():
    # Refresh the session cookie with an expiry so existing sessions also
    # survive browser restarts, not just sessions created after this change.
    if request.endpoint != 'static':
        session.permanent = True


@app.errorhandler(CSRFError)
def csrf_error_handler(error):
    if request.path.startswith('/api/'):
        return jsonify({"status": "error", "message": "CSRF token missing or invalid. Please refresh the page and try again."}), 400
    flash('Session expired or invalid request. Please try again.', 'danger')
    return redirect(url_for('index'))
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# Keep sessions alive across browser restarts (30 days of inactivity)
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['REMEMBER_COOKIE_DURATION'] = timedelta(days=30)
app.config['REMEMBER_COOKIE_HTTPONLY'] = True
app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'
app.config['UPLOAD_FOLDER'] = os.path.join('static', 'uploads', 'profile_pics')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16MB limit

# Database Configuration
DB_CONFIG = {
    'host': os.getenv('host'),
    'user': os.getenv('user'),
    'password': os.getenv('password'),
    'database': os.getenv('database')
}

db = DatabaseController(DB_CONFIG)

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'
login_manager.login_message = None # Disable default login message

import smtplib
from email.message import EmailMessage

# --- Email Utility ---

def send_email(subject, recipient, body, html_body=None):
    """
    Sends an email using settings fetched dynamically from the database.
    Uses smtplib directly for reliable dynamic configuration.
    """
    settings = db.get_all_system_settings()

    if not settings.get('smtp_server') or not settings.get('sender_email'):
        print("[WARN] Email settings not configured. Falling back to console log.")
        print(f"[MOCK EMAIL] To: {recipient}\nSubject: {subject}\nBody: {body}")
        return False

    try:
        # Get and validate port
        smtp_port = settings.get('smtp_port')
        try:
            port = int(smtp_port) if smtp_port and str(smtp_port).strip() else 587
        except (ValueError, TypeError):
            port = 587

        # Determine security protocol based on port
        use_ssl = (port == 465)
        use_tls = (port == 587 or settings.get('smtp_use_tls') == 'True') and not use_ssl

        print(f"[DEBUG] Attempting to send email to {recipient}")
        print(f"[DEBUG] SMTP Server: {settings.get('smtp_server')}:{port}")
        print(f"[DEBUG] Use TLS: {use_tls}, Use SSL: {use_ssl}")

        # Create message
        msg = EmailMessage()
        msg['Subject'] = subject
        msg['From'] = settings.get('sender_email')
        msg['To'] = recipient
        msg.set_content(body)

        if html_body:
            msg.add_alternative(html_body, subtype='html')

        # Send using smtplib
        if use_ssl:
            with smtplib.SMTP_SSL(settings.get('smtp_server'), port, timeout=10) as server:
                server.login(settings.get('smtp_username'), settings.get('smtp_password'))
                server.send_message(msg)
        else:
            with smtplib.SMTP(settings.get('smtp_server'), port, timeout=10) as server:
                if use_tls:
                    server.starttls()
                if settings.get('smtp_username'):
                    server.login(settings.get('smtp_username'), settings.get('smtp_password'))
                server.send_message(msg)

        print(f"[DEBUG] Email sent successfully to {recipient}")
        return True
    except Exception as e:
        print(f"[ERROR] Failed to send email to {recipient}: {e}")
        import traceback
        traceback.print_exc()
        return False


def send_email_with_attachment(subject, recipients, body, filepath, filename=None, html_body=None):
    """
    Sends an email with a file attachment to one or more recipients.
    Uses the existing SMTP settings from the database.
    `recipients` can be a single email string or a list of emails.
    """
    from email.mime.base import MIMEBase
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    settings = db.get_all_system_settings()
    if not settings.get('smtp_server') or not settings.get('sender_email'):
        print("[WARN] Email settings not configured. Cannot send attachment.")
        return False

    try:
        smtp_port = settings.get('smtp_port')
        try:
            port = int(smtp_port) if smtp_port and str(smtp_port).strip() else 587
        except (ValueError, TypeError):
            port = 587

        use_ssl = (port == 465)
        use_tls = (port == 587 or settings.get('smtp_use_tls') == 'True') and not use_ssl

        if isinstance(recipients, str):
            recipients = [recipients]

        msg = MIMEMultipart('mixed')
        msg['Subject'] = subject
        msg['From'] = settings.get('sender_email')
        msg['To'] = ', '.join(recipients)

        alt = MIMEMultipart('alternative')
        alt.attach(MIMEText(body, 'plain', 'utf-8'))
        if html_body:
            alt.attach(MIMEText(html_body, 'html', 'utf-8'))
        msg.attach(alt)

        with open(filepath, 'rb') as f:
            part = MIMEBase('application', 'gzip')
            part.set_payload(f.read())
        from email import encoders
        encoders.encode_base64(part)
        part.add_header(
            'Content-Disposition',
            'attachment',
            filename=filename or os.path.basename(filepath)
        )
        msg.attach(part)

        if use_ssl:
            with smtplib.SMTP_SSL(settings.get('smtp_server'), port, timeout=15) as server:
                server.login(settings.get('smtp_username'), settings.get('smtp_password'))
                server.send_message(msg)
        else:
            with smtplib.SMTP(settings.get('smtp_server'), port, timeout=15) as server:
                if use_tls:
                    server.starttls()
                if settings.get('smtp_username'):
                    server.login(settings.get('smtp_username'), settings.get('smtp_password'))
                server.send_message(msg)

        print(f"[DEBUG] Email with attachment sent to {recipients}")
        return True
    except Exception as e:
        print(f"[ERROR] Failed to send email with attachment: {e}")
        import traceback
        traceback.print_exc()
        return False

def get_otp_template(otp, user_name="User", purpose="Verification"):
    """
    Returns a professional HTML template for OTP emails.
    """
    bg_color = "#f8fafc"
    card_bg = "#ffffff"
    brand_color = "#2563eb"
    text_color = "#1e293b"

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <style>
            body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color: {bg_color}; margin: 0; padding: 0; }}
            .container {{ max-width: 600px; margin: 40px auto; padding: 20px; }}
            .card {{ background-color: {card_bg}; border-radius: 12px; padding: 40px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1); border: 1px solid #e2e8f0; }}
            .header {{ text-align: center; margin-bottom: 30px; }}
            .logo {{ color: {brand_color}; font-size: 24px; font-weight: bold; text-decoration: none; }}
            .title {{ font-size: 20px; font-weight: 600; color: {text_color}; margin-bottom: 10px; }}
            .message {{ color: #64748b; font-size: 16px; line-height: 1.5; margin-bottom: 30px; }}
            .otp-container {{ background-color: #f1f5f9; border-radius: 8px; padding: 20px; text-align: center; margin-bottom: 30px; letter-spacing: 8px; }}
            .otp-code {{ font-size: 32px; font-weight: 800; color: {brand_color}; margin: 0; }}
            .footer {{ text-align: center; font-size: 12px; color: #94a3b8; margin-top: 20px; }}
            .warning {{ font-size: 13px; color: #94a3b8; border-top: 1px solid #f1f5f9; pt: 20px; margin-top: 20px; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="card">
                <div class="header">
                    <span class="logo">M<span style="color: #64748b;">Tracker</span></span>
                </div>
                <div class="title">Hello {user_name},</div>
                <div class="message">
                    We received a request for <b>{purpose}</b> on your MTracker account.
                    Please use the following code to complete the process:
                </div>
                <div class="otp-container">
                    <div class="otp-code">{otp}</div>
                </div>
                <div class="message" style="margin-bottom: 10px;">
                    This code will expire in <b>5 minutes</b>.
                </div>
                <div class="warning">
                    If you did not request this code, you can safely ignore this email. Someone might have entered your email address by mistake.
                </div>
            </div>
            <div class="footer">
                &copy; 2026 MTracker Systems. All rights reserved.<br>
                This is an automated security notification.
            </div>
        </div>
    </body>
    </html>
    """

def get_backup_email_html(filename, file_size_str, user_name="Admin"):
    """Returns a professional HTML template for backup notification emails."""
    bg_color = "#f8fafc"
    card_bg = "#ffffff"
    brand_color = "#2563eb"
    text_color = "#1e293b"

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <style>
            body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color: {bg_color}; margin: 0; padding: 0; }}
            .container {{ max-width: 600px; margin: 40px auto; padding: 20px; }}
            .card {{ background-color: {card_bg}; border-radius: 12px; padding: 40px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1); border: 1px solid #e2e8f0; }}
            .header {{ text-align: center; margin-bottom: 30px; }}
            .logo {{ color: {brand_color}; font-size: 24px; font-weight: bold; text-decoration: none; }}
            .icon {{ font-size: 48px; margin-bottom: 10px; }}
            .title {{ font-size: 20px; font-weight: 600; color: {text_color}; margin-bottom: 10px; }}
            .message {{ color: #64748b; font-size: 16px; line-height: 1.5; margin-bottom: 24px; text-align: center; }}
            .info-card {{ background-color: #f1f5f9; border-radius: 8px; padding: 20px; margin-bottom: 24px; }}
            .info-row {{ display: flex; justify-content: space-between; padding: 8px 0; border-bottom: 1px solid #e2e8f0; font-size: 14px; }}
            .info-row:last-child {{ border-bottom: none; }}
            .info-label {{ color: #94a3b8; }}
            .info-value {{ color: {text_color}; font-weight: 600; }}
            .footer {{ text-align: center; font-size: 12px; color: #94a3b8; margin-top: 20px; }}
            .warning {{ font-size: 13px; color: #94a3b8; border-top: 1px solid #f1f5f9; padding-top: 20px; margin-top: 20px; text-align: center; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="card">
                <div class="header">
                    <span class="logo">M<span style="color: #64748b;">Tracker</span></span>
                </div>
                <div class="icon" style="text-align: center;">💾</div>
                <div class="title" style="text-align: center;">Database Backup Created</div>
                <div class="message">
                    Hello <b>{user_name}</b>,<br><br>
                    A new database backup has been created and is attached to this email.
                </div>
                <div class="info-card">
                    <div class="info-row">
                        <span class="info-label">Filename</span>
                        <span class="info-value">{filename}</span>
                    </div>
                    <div class="info-row">
                        <span class="info-label">Size</span>
                        <span class="info-value">{file_size_str}</span>
                    </div>
                    <div class="info-row">
                        <span class="info-label">Date</span>
                        <span class="info-value">{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</span>
                    </div>
                </div>
                <div class="message" style="font-size: 14px; margin-bottom: 10px;">
                    Please keep this backup in a secure location. You can also download it from the MTracker admin panel.
                </div>
                <div class="warning">
                    This is an automated backup notification from your MTracker system.<br>
                    If you did not expect this email, please verify your backup schedule settings.
                </div>
            </div>
            <div class="footer">
                &copy; 2026 MTracker Systems. All rights reserved.<br>
                Automated system notification
            </div>
        </div>
    </body>
    </html>
    """

# --- User Management ---

class User(UserMixin):
    def __init__(self, id, name, password_hash, email=None, phone=None, registration_method='email', profile_pic_path=None, currency_pref='INR', default_account_id=None, is_admin=False, pin_hash=None, pin_length=None):
        self.id = id
        self.name = name
        self.password_hash = password_hash
        self.email = email
        self.phone = phone
        self.registration_method = registration_method
        self.profile_pic_path = profile_pic_path
        self.currency_pref = currency_pref
        self.default_account_id = default_account_id
        self.is_admin = is_admin
        self.pin_hash = pin_hash
        self.pin_length = pin_length

@login_manager.user_loader
def load_user(user_id):
    u = db.get_user_by_id(user_id)
    if u:
        return User(
            user_id,
            u['name'],
            u['password_hash'],
            u.get('email'),
            u.get('phone'),
            u.get('registration_method', 'email'),
            u.get('profile_pic_path'),
            u.get('currency_pref', 'INR'),
            u.get('default_account_id'),
            u.get('is_admin', False),
            u.get('pin_hash'),
            u.get('pin_length')
        )
    return None

# --- Data Management ---
def parse_month_date(date_str):
    formats = [
        '%b-%y',       # Nov-25
        '%b-%Y',       # Nov-2025
        '%B-%y',       # November-25
        '%B-%Y',       # November-2025
        '%m-%Y',       # 11-2025
        '%m-%y',       # 11-25
        '%Y-%m',       # 2025-11
        '%b %y',       # Nov 25
        '%b %Y',       # Nov 2025
    ]

    # Try as provided
    for fmt in formats:
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            pass

    # Try Title Case (for NOV-25 -> Nov-25)
    date_str_title = date_str.title()
    for fmt in formats:
        try:
            return datetime.strptime(date_str_title, fmt)
        except ValueError:
            pass

    return None

# --- Forgot Password Routes ---

@app.route('/forgot_password')
def forgot_password():
    return render_template('forgot_password.html')

@app.route('/api/forgot_password/send', methods=['POST'])
def forgot_password_send_otp():
    if not _check_rate_limit(f"fp_send:{request.remote_addr}", 5, 300):
        return jsonify({"status": "error", "message": "Too many recovery requests. Please wait a few minutes."}), 429
    identifier = request.json.get('identifier')
    if not identifier:
        return jsonify({"status": "error", "message": "Email or Phone is required"}), 400

    user_data = db.get_user_by_identifier(identifier)

    otp = str(secrets.randbelow(900000) + 100000)

    if not user_data:
        # Mask existence: still store a dummy OTP to consume attacker's time
        otp_storage[identifier] = {"otp": otp, "expiry": time.time() + 300, "user_id": None}
        return jsonify({"status": "success", "message": "If this account exists, a recovery code has been sent."})
    otp_storage[identifier] = {
        "otp": otp,
        "expiry": time.time() + 300,
        "user_id": user_data['id']
    }

    if '@' in identifier:
        html_body = get_otp_template(otp, user_data['name'], "Password Recovery")
        success = send_email(
            "MTracker - Password Recovery",
            identifier,
            f"Hello {user_data['name']},\n\nYour password recovery code is: {otp}\nThis code will expire in 5 minutes.",
            html_body=html_body
        )
        if success:
            return jsonify({"status": "success", "message": "Recovery code sent to your email."})
        else:
            return jsonify({"status": "error", "message": "Failed to send email. Please try again later."}), 500
    else:
        # SMS Mocking
        print(f"[MOCK SMS] Recovery OTP {otp} sent to {identifier}")
        return jsonify({"status": "success", "message": "Recovery code sent via SMS."})

@app.route('/api/forgot_password/reset', methods=['POST'])
def forgot_password_reset():
    if not _check_rate_limit(f"fp_reset:{request.remote_addr}", 10, 300):
        return jsonify({"status": "error", "message": "Too many attempts. Please wait a few minutes."}), 429
    data = request.json
    identifier = data.get('identifier')
    otp = data.get('otp')
    new_password = data.get('new_password')

    if not all([identifier, otp, new_password]):
        return jsonify({"status": "error", "message": "Missing required fields"}), 400

    stored_otp_data = otp_storage.get(identifier)
    if not stored_otp_data:
        return jsonify({"status": "error", "message": "Invalid or expired code. Please request a new one."}), 400

    if time.time() > stored_otp_data['expiry']:
        del otp_storage[identifier]
        return jsonify({"status": "error", "message": "Code has expired. Please request a new one."}), 400

    if stored_otp_data['otp'] != otp:
        return jsonify({"status": "error", "message": "Incorrect recovery code."}), 400

    # OTP is valid, reset password
    user_id = stored_otp_data['user_id']
    hashed_password = generate_password_hash(new_password)

    if db.update_user_password(user_id, hashed_password):
        del otp_storage[identifier]
        return jsonify({"status": "success", "message": "Password reset successful. You can now login."})
    else:
        return jsonify({"status": "error", "message": "Failed to update password. Please try again."}), 500

# --- Auth Routes ---

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        if not _check_rate_limit(f"login:{request.remote_addr}", 15, 300):
            flash('Too many login attempts. Please wait a few minutes and try again.')
            return render_template('login.html'), 429
        identifier = request.form['username']
        password = request.form['password']

        user_data = db.get_user_by_identifier(identifier)

        if user_data and check_password_hash(user_data['password_hash'], password):
            user = User(
                user_data['id'],
                user_data['name'],
                user_data['password_hash'],
                user_data.get('email'),
                user_data.get('phone'),
                user_data.get('registration_method', 'email'),
                user_data.get('profile_pic_path'),
                user_data.get('currency_pref', 'INR'),
                user_data.get('default_account_id'),
                user_data.get('is_admin', False),
                user_data.get('pin_hash'),
                user_data.get('pin_length')
            )
            login_user(user, remember=True)
            session.permanent = True
            return redirect(url_for('index'))
        flash('Invalid Email/Phone or password')
    return render_template('login.html')

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        name = request.form['name']
        identifier = request.form['username']
        password = request.form['password']

        if db.get_user_by_identifier(identifier):
            flash('Email or Phone number already registered')
            return redirect(url_for('register'))

        user_id = str(datetime.now().timestamp())
        password_hash = generate_password_hash(password)

        email = identifier if '@' in identifier else None
        phone = identifier if '@' not in identifier else None
        reg_method = 'email' if '@' in identifier else 'phone'

        if db.create_user(user_id, name, password_hash, email, phone, reg_method):
            db.seed_user_defaults(user_id)
            user = User(user_id, name, password_hash, email, phone, reg_method, is_admin=False)
            login_user(user, remember=True)
            session.permanent = True
            return redirect(url_for('index'))
        else:
            flash('Error creating account. Please try again.')

    return render_template('register.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

# --- Routes ---
@app.route('/')
@login_required
def index():
    return render_template('index.html', name=current_user.name, user=current_user)

# ── Chat ──────────────────────────────────────────────

@app.route('/chat')
@login_required
def chat_page():
    return render_template('chat.html', name=current_user.name, user=current_user)

@app.route('/api/models', methods=['GET'])
@login_required
def get_models():
    return jsonify({"models": AVAILABLE_MODELS, "default": MODEL_ID})

@app.route('/api/chat/history', methods=['GET', 'DELETE'])
@login_required
def chat_history_api():
    if request.method == 'DELETE':
        db.clear_chat_history(current_user.id)
        clear_user_history(current_user.id, mcp_server=mcp_server)
        return jsonify({"status": "success"})
    messages = db.get_chat_history(current_user.id, limit=60)
    return jsonify({"messages": messages})

@app.route('/api/chat', methods=['POST'])
@login_required
@csrf.exempt
def chat_api():
    data = request.get_json(silent=True) or {}
    message = (data.get('message') or '').strip()
    model_id = (data.get('model') or '').strip() or None
    if not message:
        return jsonify({"error": "Message is required"}), 400

    t0 = time.time()
    try:
        db.append_chat_message(current_user.id, 'user', message, model_id=model_id)
        res = get_response_with_meta(
            message,
            user_id=current_user.id,
            mcp_server=mcp_server,
            db=db,
            model_id=model_id,
        )
        reply = res.get('reply', '')
        db.append_chat_message(current_user.id, 'assistant', reply, model_id=res.get('model'))
        elapsed = time.time() - t0
        app.logger.info(f"Chat OK user={current_user.id} elapsed={elapsed:.1f}s len={len(reply)} mutated={res.get('mutated')}")
        return jsonify({
            "reply": reply,
            "mutated": bool(res.get("mutated")),
            "tools_used": res.get("tools_used", []),
            "model": res.get("model"),
        })
    except Exception as e:
        elapsed = time.time() - t0
        app.logger.error(f"Chat ERROR user={current_user.id} elapsed={elapsed:.1f}s: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500

@app.route('/api/chat/stream', methods=['POST'])
@login_required
@csrf.exempt
def chat_stream_api():
    data = request.get_json(silent=True) or {}
    message = (data.get('message') or '').strip()
    model_id = (data.get('model') or '').strip() or None
    if not message:
        return jsonify({"error": "Message is required"}), 400

    user_id = current_user.id
    db.append_chat_message(user_id, 'user', message, model_id=model_id)

    def generate():
        final_reply = ""
        used_model = model_id
        try:
            for ev in iter_stream_response(
                message,
                user_id=user_id,
                mcp_server=mcp_server,
                db=db,
                model_id=model_id,
            ):
                if ev.get("type") == "done":
                    final_reply = ev.get("reply") or ""
                    used_model = ev.get("model") or used_model
                    if final_reply:
                        db.append_chat_message(user_id, 'assistant', final_reply, model_id=used_model)
                yield f"data: {json.dumps(ev)}\n\n"
        except Exception as exc:
            yield f"data: {json.dumps({'type': 'error', 'error': str(exc)})}\n\n"

    response = Response(generate(), mimetype='text/event-stream')
    response.headers['Cache-Control'] = 'no-cache'
    response.headers['Connection'] = 'keep-alive'
    response.headers['X-Accel-Buffering'] = 'no'
    return response

# ─────────────────────────────────────────────────────

@app.route('/api/categories', methods=['GET'])
@login_required
def get_categories():
    categories = db.get_categories(current_user.id)
    return jsonify(categories)

@app.route('/api/categories/update', methods=['POST'])
@login_required
def update_category():
    old_name = request.json.get('old_name')
    new_name = request.json.get('new_name')
    if not old_name or not new_name:
        return jsonify({"status": "error", "message": "Both old and new category names required"}), 400

    if db.update_category(current_user.id, old_name, new_name):
        categories = db.get_categories(current_user.id)
        return jsonify({"status": "success", "categories": categories})
    return jsonify({"status": "error", "message": "Could not update category (check if name is unique)"}), 500

@app.route('/api/categories', methods=['POST'])
@login_required
def add_category():
    new_cat = request.json.get('category')
    if not new_cat:
        return jsonify({"status": "error", "message": "Category name required"}), 400

    if db.add_category(current_user.id, new_cat):
        categories = db.get_categories(current_user.id)
        return jsonify({"status": "success", "categories": categories})
    return jsonify({"status": "error", "message": "Could not add category"}), 500

@app.route('/api/accounts', methods=['GET'])
@login_required
def get_accounts():
    accounts = db.get_accounts(current_user.id)
    return jsonify(accounts)

@app.route('/api/accounts/update', methods=['POST'])
@login_required
def update_account():
    old_name = request.json.get('old_name')
    new_name = request.json.get('new_name')
    if not old_name or not new_name:
        return jsonify({"status": "error", "message": "Both old and new account names required"}), 400

    if db.update_account(current_user.id, old_name, new_name):
        accounts = db.get_accounts(current_user.id)
        return jsonify({"status": "success", "accounts": accounts})
    return jsonify({"status": "error", "message": "Could not update account (check if name is unique)"}), 500

@app.route('/api/accounts', methods=['POST'])
@login_required
def add_account():
    new_acc = request.json.get('account')
    if not new_acc:
        return jsonify({"status": "error", "message": "Account name required"}), 400

    if db.add_account(current_user.id, new_acc):
        accounts = db.get_accounts(current_user.id)
        return jsonify({"status": "success", "accounts": accounts})
    return jsonify({"status": "error", "message": "Could not add account"}), 500

@app.route('/api/months', methods=['GET'])
@login_required
def get_months():
    months = db.get_months(current_user.id)

    def sort_key(m):
        d = parse_month_date(m)
        return d if d else datetime.min

    months.sort(key=sort_key)

    current_month_str = datetime.now().strftime('%Y-%m')

    # Check if current month exists
    now = datetime.now()
    current_month_exists = False
    for m in months:
        d = parse_month_date(m)
        if d and d.year == now.year and d.month == now.month:
            current_month_exists = True
            break

    if not current_month_exists:
        months.append(current_month_str)
        months.sort(key=sort_key)

    return jsonify(months)

@app.route('/api/month/<month_id>', methods=['GET'])
@login_required
def get_month_data(month_id):
    month_data = db.get_month_data(current_user.id, month_id)

    if month_data:
        return jsonify(month_data)

    # ---[ AUTO-CREATE MONTH LOGIC ]---
    # If month_id doesn't exist, create it on the fly.
    new_month_date = parse_month_date(month_id)
    if not new_month_date:
        return jsonify({"status": "error", "message": "Invalid month format"}), 400

    db.create_month(current_user.id, month_id, copy_pending=True)
    month_data = db.get_month_data(current_user.id, month_id)

    if month_data:
        return jsonify(month_data)

    return jsonify({"status": "error", "message": "Could not create month data"}), 500

@app.route('/api/save', methods=['POST'])
@login_required
def save_month_data():
    req = request.json or {}
    month_id = req.get('id')
    month_data = req.get('data')
    expected_version = req.get('version')

    if not month_id or not isinstance(month_data, dict):
        return jsonify({"status": "error", "message": "Invalid month payload"}), 400

    ok, err_code, new_version = db.save_month_data_checked(
        current_user.id, month_id, month_data, expected_version=expected_version
    )
    if ok:
        db.log_audit(current_user.id, 'UPDATE', 'months', str(month_id), {'action': 'save_month'}, origin='web')
        return jsonify({"status": "success", "version": new_version})
    if err_code == 'month_closed':
        return jsonify({"status": "error", "code": "month_closed", "message": "This month is closed/locked. Reopen it before editing."}), 403
    if err_code == 'version_conflict':
        return jsonify({"status": "error", "code": "version_conflict", "message": "Data was modified in another tab or by the AI assistant. Reloading latest data.", "version": new_version}), 409
    return jsonify({"status": "error", "message": "Could not save month data"}), 500

@app.route('/api/create_month', methods=['POST'])
@login_required
def create_month():
    req = request.json or {}
    month_input = req.get('month_input') # Expected format: YYYY-MM
    copy_pending = bool(req.get('copy_pending', False))
    carry_balances = bool(req.get('carry_balances', False))

    if not month_input:
        return jsonify({"status": "error", "message": "Month selection required"}), 400

    # Validate format YYYY-MM
    try:
        datetime.strptime(month_input, '%Y-%m')
        new_month_id = month_input
    except ValueError:
        return jsonify({"status": "error", "message": "Invalid date format"}), 400

    # Check if month already exists
    existing_months = db.get_months(current_user.id)
    if new_month_id in existing_months:
         return jsonify({"status": "error", "message": f"Month {new_month_id} already exists"}), 400

    db.create_month(current_user.id, new_month_id, copy_pending, carry_balances=carry_balances)
    new_data = db.get_month_data(current_user.id, new_month_id)

    if new_data:
        db.log_audit(current_user.id, 'INSERT', 'months', new_month_id, {'copy_pending': copy_pending, 'carry_balances': carry_balances}, origin='web')
        return jsonify({"status": "success", "data": new_data, "id": new_month_id})
    return jsonify({"status": "error", "message": "Could not create month"}), 500

@app.route('/api/delete_month', methods=['POST'])
@login_required
def delete_month():
    month_id = (request.json or {}).get('id')
    if not month_id:
        return jsonify({"status": "error", "message": "Month ID required"}), 400
    if db.delete_month(current_user.id, month_id):
        db.log_audit(current_user.id, 'DELETE', 'months', str(month_id), origin='web')
        return jsonify({"status": "success"})
    return jsonify({"status": "error", "message": "Could not delete month"}), 500

@app.route('/api/month/<month_id>/close', methods=['POST'])
@login_required
def close_month(month_id):
    if db.set_month_closed(current_user.id, month_id, True):
        db.log_audit(current_user.id, 'UPDATE', 'months', month_id, {'is_closed': True}, origin='web')
        return jsonify({"status": "success", "is_closed": True})
    return jsonify({"status": "error", "message": "Month not found"}), 404

@app.route('/api/month/<month_id>/reopen', methods=['POST'])
@login_required
def reopen_month(month_id):
    if db.set_month_closed(current_user.id, month_id, False):
        db.log_audit(current_user.id, 'UPDATE', 'months', month_id, {'is_closed': False}, origin='web')
        return jsonify({"status": "success", "is_closed": False})
    return jsonify({"status": "error", "message": "Month not found"}), 404

@app.route('/api/month/<month_id>/export', methods=['GET'])
@login_required
def export_month_data(month_id):
    fmt = (request.args.get('format') or 'csv').lower()
    data = db.get_month_data(current_user.id, month_id)
    if data is None:
        return jsonify({"status": "error", "message": "Month not found"}), 404

    if fmt == 'json':
        payload = json.dumps({"month_id": month_id, **data}, indent=2)
        return Response(
            payload,
            mimetype='application/json',
            headers={'Content-Disposition': f'attachment; filename="MTracker_{month_id}.json"'},
        )

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(['Type', 'Date', 'Description/Source', 'Category', 'Account', 'Amount', 'Mode/Notes'])
    for acc, bal in (data.get('openingBalance') or {}).items():
        writer.writerow(['Opening Balance', '', f'Opening ({acc})', '', acc, bal, ''])
    for item in data.get('income') or []:
        writer.writerow(['Income', '', item.get('source', ''), 'Income', item.get('account', 'Cash'), item.get('amount', 0), item.get('notes') or ''])
    for item in data.get('paidExpenses') or []:
        writer.writerow(['Paid Expense', item.get('date', ''), item.get('reason', ''), item.get('category', ''), item.get('account', 'Cash'), item.get('amount', 0), item.get('notes') or ''])
    for item in data.get('personalExpenses') or []:
        writer.writerow(['Daily Expense', item.get('date', ''), item.get('reason', ''), item.get('category', 'Personal'), item.get('account', 'Cash'), item.get('amount', 0), ''])
    for item in data.get('pendingExpenses') or []:
        writer.writerow(['Pending Budget', '', item.get('reason', ''), item.get('category', ''), '', item.get('amount', 0), item.get('mode', 'Online')])
    for item in data.get('notes') or []:
        writer.writerow(['Note', item.get('date', ''), item.get('title', ''), 'Note', '', 0, item.get('content', '')])

    return Response(
        out.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename="MTracker_{month_id}.csv"'},
    )

# --- CSV Import Logic ---

def _parse_csv_content(raw_text: str, target_account: str = 'Cash') -> dict:
    """Parse MTracker CSV sections into a normalized month_data dict."""
    stream = io.StringIO(raw_text, newline=None)
    rows = list(csv.reader(stream))
    ts_prefix = str(int(time.time() * 1000))

    paid_expenses = []
    pending_expenses = []
    personal_expenses = []
    income = 0.0
    opening_balance = 0.0
    section = None

    for i, row in enumerate(rows):
        clean_row = [str(cell).strip() for cell in row]
        first_cell = clean_row[0] if len(clean_row) > 0 else ""

        if "TOTAL EXPENSE LIST" in first_cell or ("PAYMENT REASON" in first_cell and section is None):
            section = 'paid'
            continue
        if "PENDING" in first_cell:
            section = 'pending'
            continue
        if "Personal Expenses" in first_cell:
            section = 'personal'
            continue

        for col_idx, cell in enumerate(clean_row):
            if "INCOME IN CURRENT MONTH" in str(cell) and col_idx + 1 < len(clean_row):
                try:
                    income = float(clean_row[col_idx + 1].replace(',', ''))
                except Exception:
                    pass
            if "AVAILABLE FROM PREVIOUS MONTH" in str(cell) and col_idx + 1 < len(clean_row):
                try:
                    opening_balance = float(clean_row[col_idx + 1].replace(',', ''))
                except Exception:
                    pass

        if first_cell in ["PAYMENT REASON", "Type", ""]:
            continue

        try:
            if section == 'paid':
                if len(clean_row) >= 4 and clean_row[3]:
                    amt = float(clean_row[3].replace(',', ''))
                    if amt > 0:
                        paid_expenses.append({
                            "id": f"csv-{ts_prefix}-{i}",
                            "reason": clean_row[0],
                            "category": clean_row[1] or "Other",
                            "date": clean_row[2] or datetime.now().strftime('%Y-%m-%d'),
                            "amount": amt,
                            "account": target_account,
                            "mode": "Online",
                        })
            elif section == 'pending':
                if len(clean_row) >= 4 and clean_row[3]:
                    amt = float(clean_row[3].replace(',', ''))
                    pending_expenses.append({
                        "id": f"csv-pend-{ts_prefix}-{i}",
                        "reason": clean_row[0],
                        "category": clean_row[1] or "Other",
                        "amount": amt,
                        "mode": clean_row[2] or "Online",
                    })
            elif section == 'personal':
                non_empty = [c for c in clean_row if c]
                if len(non_empty) >= 2:
                    try:
                        amt = float(non_empty[-1].replace(',', ''))
                        personal_expenses.append({
                            "id": f"csv-pers-{ts_prefix}-{i}",
                            "reason": non_empty[0],
                            "date": datetime.now().strftime('%Y-%m-%d'),
                            "amount": amt,
                            "account": target_account,
                            "category": "Personal",
                        })
                    except Exception:
                        pass
        except ValueError:
            continue

    income_list = []
    if income > 0:
        income_list.append({
            'id': f'csv-inc-{ts_prefix}',
            'source': 'CSV Import',
            'amount': income,
            'account': target_account,
        })

    return {
        "income": income_list,
        "openingBalance": {target_account: opening_balance} if opening_balance else {},
        "paidExpenses": paid_expenses,
        "pendingExpenses": pending_expenses,
        "personalExpenses": personal_expenses,
    }


@app.route('/api/import/preview', methods=['POST'])
@login_required
def preview_csv_import():
    if 'file' not in request.files:
        return jsonify({"status": "error", "message": "No file part"}), 400
    file = request.files['file']
    target_account = request.form.get('account') or 'Cash'
    try:
        raw_text = file.stream.read().decode("utf-8-sig")
    except Exception:
        return jsonify({"status": "error", "message": "File must be valid UTF-8 CSV"}), 400

    parsed = _parse_csv_content(raw_text, target_account=target_account)
    return jsonify({
        "status": "success",
        "counts": {
            "income": len(parsed["income"]),
            "paidExpenses": len(parsed["paidExpenses"]),
            "personalExpenses": len(parsed["personalExpenses"]),
            "pendingExpenses": len(parsed["pendingExpenses"]),
        },
        "preview": parsed,
    })


@app.route('/api/import', methods=['POST'])
@login_required
def import_csv():
    if 'file' not in request.files:
        return jsonify({"error": "No file part"}), 400
    file = request.files['file']
    month_id = request.form.get('month_id')
    target_account = request.form.get('account') or 'Cash'
    mode = (request.form.get('mode') or 'replace').lower()

    if not month_id:
        return jsonify({"error": "Month ID required"}), 400

    raw_text = file.stream.read().decode("utf-8-sig")
    month_data = _parse_csv_content(raw_text, target_account=target_account)

    if mode == 'merge':
        existing = db.get_month_data(current_user.id, month_id) or {}
        if existing.get('is_closed'):
            return jsonify({"status": "error", "message": "Month is closed/locked"}), 403
        merged_ob = dict(existing.get('openingBalance') or {})
        for k, v in month_data.get('openingBalance', {}).items():
            merged_ob[k] = merged_ob.get(k, 0) + v
        month_data = {
            "income": (existing.get('income') or []) + month_data["income"],
            "openingBalance": merged_ob,
            "paidExpenses": (existing.get('paidExpenses') or []) + month_data["paidExpenses"],
            "pendingExpenses": (existing.get('pendingExpenses') or []) + month_data["pendingExpenses"],
            "personalExpenses": (existing.get('personalExpenses') or []) + month_data["personalExpenses"],
            "notes": existing.get('notes') or [],
        }

    ok, err_code, _ = db.save_month_data_checked(current_user.id, month_id, month_data)
    if ok:
        db.log_audit(current_user.id, 'INSERT', 'months', month_id, {'csv_import': True, 'mode': mode}, origin='web')
        fresh = db.get_month_data(current_user.id, month_id) or month_data
        return jsonify({"status": "success", "data": fresh})
    if err_code == 'month_closed':
        return jsonify({"status": "error", "message": "Month is closed/locked"}), 403
    return jsonify({"status": "error", "message": "Could not import CSV data"}), 500

# --- Long Pending Payments (Global) ---
@app.route('/api/long_pending', methods=['GET'])
@login_required
def get_all_long_pending():
    long_pending = db.get_long_pending(current_user.id)
    return jsonify(long_pending)

@app.route('/api/long_pending', methods=['POST'])
@login_required
def add_long_pending():
    req = request.json

    new_item = {
        "id": req.get('id') or str(datetime.now().timestamp()),
        "reason": req.get('reason'),
        "totalAmount": float(req.get('totalAmount')),
        "paidAmount": float(req.get('paidAmount', 0)),
        "category": req.get('category', 'General'),
        "createdDate": req.get('createdDate', datetime.now().strftime('%Y-%m-%d'))
    }

    if db.add_long_pending(current_user.id, new_item):
        return jsonify({"status": "success", "data": new_item})
    return jsonify({"status": "error", "message": "Could not add long pending item"}), 500

@app.route('/api/long_pending/update', methods=['POST'])
@login_required
def update_long_pending():
    req = request.json
    try:
        item_data = {
            "id": req.get('id'),
            "reason": req.get('reason'),
            "totalAmount": float(req.get('totalAmount')),
            "category": req.get('category')
        }
    except (ValueError, TypeError):
        return jsonify({"status": "error", "message": "Invalid amount format"}), 400

    if not item_data['id']:
        return jsonify({"status": "error", "message": "Item ID required"}), 400

    if db.update_long_pending(current_user.id, item_data):
         return jsonify({"status": "success"})
    return jsonify({"status": "error", "message": "Could not update item"}), 500

@app.route('/api/long_pending/<item_id>', methods=['DELETE'])
@login_required
def delete_long_pending(item_id):
    if db.delete_long_pending(current_user.id, item_id):
        return jsonify({"status": "success"})
    return jsonify({"status": "error", "message": "Could not delete long pending item"}), 500

@app.route('/api/long_pending/<item_id>/partial_payment', methods=['POST'])
@login_required
def make_partial_payment(item_id):
    req = request.json
    payment_amount = float(req.get('amount', 0))
    month_id = req.get('month_id')
    account = req.get('account')
    mode = req.get('mode', 'Online')

    if payment_amount <= 0:
        return jsonify({"status": "error", "message": "Payment amount must be positive"}), 400

    if not month_id:
        return jsonify({"status": "error", "message": "Month ID required"}), 400

    if db.make_partial_payment(current_user.id, item_id, month_id, payment_amount, account, mode):
        return jsonify({"status": "success"})

    return jsonify({"status": "error", "message": "Could not process partial payment (ensure month is not closed and account is valid)"}), 500

@app.route('/api/long_pending/<item_id>/payments', methods=['GET'])
@login_required
def get_long_pending_item_payments(item_id):
    payments = db.get_long_pending_payments(current_user.id, None if item_id == 'all' else item_id)
    return jsonify({"payments": payments})

@app.route('/api/analytics', methods=['GET'])
@login_required
def get_analytics_api():
    try:
        months = int(request.args.get('months', 12))
    except (TypeError, ValueError):
        months = 12
    months = max(1, min(months, 36))
    return jsonify(db.get_multi_month_analytics(current_user.id, months_limit=months))

@app.route('/api/search', methods=['GET'])
@login_required
def search_transactions_api():
    q = request.args.get('q', '')
    category = request.args.get('category', '')
    account = request.args.get('account', '')
    date_from = request.args.get('from', '')
    date_to = request.args.get('to', '')
    tx_type = request.args.get('type', '')
    min_amt = request.args.get('min')
    max_amt = request.args.get('max')
    try:
        min_val = float(min_amt) if min_amt not in (None, '') else None
        max_val = float(max_amt) if max_amt not in (None, '') else None
    except ValueError:
        return jsonify({"status": "error", "message": "Invalid amount range"}), 400

    results = db.search_transactions(
        current_user.id,
        query=q,
        category=category,
        account=account,
        date_from=date_from,
        date_to=date_to,
        min_amount=min_val,
        max_amount=max_val,
        tx_type=tx_type,
    )
    return jsonify({"results": results, "count": len(results)})

@app.route('/api/suggestions', methods=['GET'])
@login_required
def get_suggestions_api():
    return jsonify(db.get_reason_suggestions(current_user.id))

@app.route('/api/audit_log', methods=['GET'])
@login_required
def get_audit_log_api():
    return jsonify({"logs": db.get_audit_logs(current_user.id, limit=60)})

@app.route('/api/budgets/<month_id>', methods=['GET', 'POST'])
@login_required
def month_budgets_api(month_id):
    if request.method == 'GET':
        return jsonify({"month_key": month_id, "budgets": db.get_budgets(current_user.id, month_id)})

    data = request.get_json(silent=True) or {}
    category = (data.get('category') or '').strip()
    try:
        amount = float(data.get('amount', 0))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid budget amount"}), 400
    if not category or amount <= 0:
        return jsonify({"status": "error", "message": "Category and positive amount required"}), 400

    if db.set_budget(current_user.id, month_id, category, amount):
        return jsonify({"status": "success", "budgets": db.get_budgets(current_user.id, month_id)})
    return jsonify({"status": "error", "message": "Could not save budget"}), 500

@app.route('/api/budgets/<month_id>/<category>', methods=['DELETE'])
@login_required
def delete_month_budget_api(month_id, category):
    if db.delete_budget(current_user.id, month_id, category):
        return jsonify({"status": "success", "budgets": db.get_budgets(current_user.id, month_id)})
    return jsonify({"status": "error", "message": "Budget not found"}), 404

@app.route('/api/month/<month_id>/expense/<expense_id>', methods=['DELETE'])
@login_required
def delete_expense(month_id, expense_id):
    if db.delete_expense(current_user.id, month_id, expense_id):
        return jsonify({"status": "success"})
    return jsonify({"status": "error", "message": "Could not delete expense"}), 500

@app.route('/api/update_password', methods=['POST'])
@login_required
def update_password():
    current_password = request.form.get('current_password')
    new_password = request.form.get('new_password')
    confirm_password = request.form.get('confirm_password')

    if not new_password or len(new_password) < 6:
        return jsonify({"status": "error", "message": "New password must be at least 6 characters long."}), 400

    if new_password != confirm_password:
        return jsonify({"status": "error", "message": "Passwords do not match."}), 400

    is_verified = False
    if current_password and check_password_hash(current_user.password_hash, current_password):
        is_verified = True
    elif session.get('pwd_verified_via_otp'):
        is_verified = True
        session.pop('pwd_verified_via_otp', None)

    if not is_verified:
        return jsonify({"status": "error", "message": "Identity verification failed."}), 403

    password_hash = generate_password_hash(new_password)
    if db.update_user(current_user.id, password_hash=password_hash):
        return jsonify({"status": "success", "message": "Password updated successfully!"})

    return jsonify({"status": "error", "message": "Failed to update password."}), 500

# --- Dashboard Privacy PIN ---

def _validate_pin(pin):
    """Validates that a PIN is 4-8 numeric digits."""
    if not pin or not pin.isdigit() or not (4 <= len(pin) <= 8):
        return False
    return True

@app.route('/api/pin/status', methods=['GET'])
@login_required
def pin_status():
    return jsonify({
        "status": "success",
        "has_pin": bool(current_user.pin_hash),
        "pin_length": current_user.pin_length
    })

@app.route('/api/pin/set', methods=['POST'])
@login_required
def pin_set():
    data = request.get_json(silent=True) or {}
    pin = str(data.get('pin', ''))
    if not _validate_pin(pin):
        return jsonify({"status": "error", "message": "PIN must be 4-8 numeric digits."}), 400
    pin_hash = generate_password_hash(pin)
    if db.update_user(current_user.id, pin_hash=pin_hash, pin_length=len(pin)):
        return jsonify({"status": "success", "message": "PIN set successfully!"})
    return jsonify({"status": "error", "message": "Failed to set PIN."}), 500

@app.route('/api/pin/verify', methods=['POST'])
@login_required
def pin_verify():
    if not _check_rate_limit(f"pin_verify:{current_user.id}", 12, 300):
        return jsonify({"status": "error", "message": "Too many PIN attempts. Please wait a few minutes."}), 429
    data = request.get_json(silent=True) or {}
    pin = str(data.get('pin', ''))
    if not current_user.pin_hash:
        return jsonify({"status": "error", "message": "No PIN is set."}), 404
    if check_password_hash(current_user.pin_hash, pin):
        return jsonify({"status": "success", "message": "PIN verified."})
    return jsonify({"status": "error", "message": "Incorrect PIN. Please try again."}), 403

@app.route('/api/pin/update', methods=['POST'])
@login_required
def pin_update():
    if not session.get('pwd_verified_via_otp'):
        return jsonify({"status": "error", "message": "Identity verification missing."}), 403
    data = request.get_json(silent=True) or {}
    pin = str(data.get('pin', ''))
    if not _validate_pin(pin):
        return jsonify({"status": "error", "message": "PIN must be 4-8 numeric digits."}), 400
    session.pop('pwd_verified_via_otp', None)
    pin_hash = generate_password_hash(pin)
    if db.update_user(current_user.id, pin_hash=pin_hash, pin_length=len(pin)):
        return jsonify({"status": "success", "message": "PIN updated successfully!"})
    return jsonify({"status": "error", "message": "Failed to update PIN."}), 500

@app.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    if request.method == 'POST':
        name = request.form.get('name')
        currency_pref = request.form.get('currency_pref', 'INR')
        default_account_id = request.form.get('default_account_id')

        # We keep email/phone in the form for fallback, but they are disabled if handled by OTP
        # and identifying registration method, so we should be careful.
        # Actually, the requirement says "User can update email and phone both with proper OTP verification".
        # This implies we should handle them specifically.

        if db.update_user(
            current_user.id,
            name=name,
            profile_pic_path=None, # will be updated if file present
            currency_pref=currency_pref,
            default_account_id=default_account_id if default_account_id else None
        ):
            # Re-handle profile pic specifically since we skipped it above for DB call simplicity
            if 'profile_pic' in request.files:
                file = request.files['profile_pic']
                if file and file.filename != '':
                    ext = os.path.splitext(file.filename)[1].lower().lstrip('.')
                    if ext not in {'png', 'jpg', 'jpeg', 'webp', 'gif'}:
                        flash('Invalid image type. Please upload PNG, JPG, WEBP, or GIF.', 'danger')
                        return redirect(url_for('profile'))
                    filename = secure_filename(f"{current_user.id}_{file.filename}")
                    rel_path = os.path.join('uploads', 'profile_pics', filename)
                    full_path = os.path.join(app.root_path, 'static', rel_path)
                    os.makedirs(os.path.dirname(full_path), exist_ok=True)
                    file.save(full_path)
                    db.update_user(current_user.id, profile_pic_path=os.path.join('static', rel_path).replace('\\', '/'))

            flash('Profile updated successfully', 'success')
        else:
            flash('Error updating profile', 'danger')

        return redirect(url_for('profile'))

    accounts = db.get_accounts(current_user.id)
    return render_template('profile.html', user=current_user, accounts=accounts)

# --- Admin Routes ---

@app.route('/admin')
@login_required
def admin_dashboard():
    if not current_user.is_admin:
        flash('Access denied. Admin privileges required.', 'danger')
        return redirect(url_for('index'))

    users = db.get_all_users_with_stats()
    stats = db.get_system_stats()
    return render_template('admin.html', users=users, stats=stats)

@app.route('/admin/toggle_user/<user_id>', methods=['POST'])
@login_required
def admin_toggle_user(user_id):
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    if user_id == current_user.id:
        return jsonify({"status": "error", "message": "You cannot deactivate your own account."}), 400

    if db.toggle_user_status(user_id):
        return jsonify({"status": "success"})
    return jsonify({"status": "error", "message": "Could not toggle user status"}), 500

@app.route('/admin/toggle_admin/<user_id>', methods=['POST'])
@login_required
def admin_toggle_admin(user_id):
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    if user_id == str(current_user.id):
        return jsonify({"status": "error", "message": "You cannot remove your own admin status."}), 400

    if db.toggle_admin_status(user_id):
        return jsonify({"status": "success"})
    return jsonify({"status": "error", "message": "Could not toggle admin status"}), 500

@app.route('/admin/delete_user/<user_id>', methods=['POST'])
@login_required
def admin_delete_user(user_id):
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    if user_id == current_user.id:
        return jsonify({"status": "error", "message": "You cannot delete your own account."}), 400

    if db.delete_user_cascading(user_id):
        return jsonify({"status": "success"})
    return jsonify({"status": "error", "message": "Could not delete user"}), 500

# --- Admin Settings API ---

@app.route('/api/admin/settings/mail', methods=['GET'])
@login_required
def get_mail_settings():
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    settings = db.get_all_system_settings()
    # Mask password for security
    if settings.get('smtp_password'):
        settings['smtp_password'] = '********'

    return jsonify(settings)

@app.route('/api/admin/settings/mail', methods=['POST'])
@login_required
def update_mail_settings():
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    data = request.json
    keys = ['smtp_server', 'smtp_port', 'smtp_username', 'smtp_password', 'smtp_use_tls', 'sender_email']

    for key in keys:
        if key in data:
            # Don't overwrite password if it's masked or empty
            if key == 'smtp_password' and (data[key] == '********' or not data[key]):
                continue
            db.update_system_setting(key, str(data[key]))

    return jsonify({"status": "success", "message": "Mail settings updated successfully"})

@app.route('/api/admin/settings/mail/test', methods=['POST'])
@login_required
def test_mail_settings():
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    test_subject = "MTracker - SMTP Test Connection"
    test_body = f"Hello {current_user.name},\n\nThis is a test email from MTracker to verify your SMTP configuration."

    html_body = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <style>
            .card {{ font-family: sans-serif; max-width: 500px; margin: 20px auto; padding: 30px; border: 1px solid #e2e8f0; border-radius: 12px; text-align: center; }}
            .status {{ color: #059669; font-weight: bold; font-size: 24px; margin: 20px 0; }}
        </style>
    </head>
    <body>
        <div class="card">
            <h2 style="color: #2563eb;">MTracker SMTP Test</h2>
            <div class="status">✓ Connection Successful</div>
            <p>Hello <b>{current_user.name}</b>,</p>
            <p>Your SMTP configuration has been verified successfully.</p>
            <p style="color: #64748b; font-size: 12px; margin-top: 30px;">Sent at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
        </div>
    </body>
    </html>
    """

    success = send_email(
        test_subject,
        current_user.email or "admin@mtracker.com",
        test_body,
        html_body=html_body
    )

    if success:
        return jsonify({"status": "success", "message": "Test email sent successfully to your registered email."})
    else:
        return jsonify({"status": "error", "message": "Failed to send test email. Please check your SMTP settings and terminal logs."}), 500

# ─────────────────────────────────────────────────────────
#  Database Backup & Restore (Admin)
# ─────────────────────────────────────────────────────────

@app.route('/admin/backup', methods=['POST'])
@login_required
def admin_create_backup():
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    filename = db.create_backup(user_id=current_user.id)
    if filename:
        return jsonify({"status": "success", "filename": filename})
    return jsonify({"status": "error", "message": "Backup failed. Check server logs."}), 500


@app.route('/admin/backups', methods=['GET'])
@login_required
def admin_list_backups():
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    backups = db.list_backups()
    return jsonify(backups)


@app.route('/admin/backup/<filename>/download', methods=['GET'])
@login_required
def admin_download_backup(filename):
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    import urllib.parse
    safe_name = urllib.parse.unquote(filename)
    if '..' in safe_name or '/' in safe_name:
        return jsonify({"status": "error", "message": "Invalid filename"}), 400

    filepath = os.path.join(db.get_backup_dir(), safe_name)
    if not os.path.exists(filepath):
        return jsonify({"status": "error", "message": "Backup not found"}), 404

    return send_file(filepath, as_attachment=True, download_name=safe_name)


@app.route('/admin/backup/<filename>/restore', methods=['POST'])
@login_required
def admin_restore_backup(filename):
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    import urllib.parse
    safe_name = urllib.parse.unquote(filename)
    if '..' in safe_name or '/' in safe_name:
        return jsonify({"status": "error", "message": "Invalid filename"}), 400

    success = db.restore_backup(safe_name, user_id=current_user.id)
    if success:
        return jsonify({"status": "success", "message": "Database restored successfully."})
    return jsonify({"status": "error", "message": "Restore failed. Check server logs."}), 500


@app.route('/admin/backup/<filename>/delete', methods=['POST'])
@login_required
def admin_delete_backup(filename):
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    import urllib.parse
    safe_name = urllib.parse.unquote(filename)
    if '..' in safe_name or '/' in safe_name:
        return jsonify({"status": "error", "message": "Invalid filename"}), 400

    if db.delete_backup(safe_name):
        return jsonify({"status": "success", "message": "Backup deleted."})
    return jsonify({"status": "error", "message": "Backup not found."}), 404


@app.route('/admin/backup/<filename>/email', methods=['POST'])
@login_required
def admin_email_backup(filename):
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    import urllib.parse
    safe_name = urllib.parse.unquote(filename)
    if '..' in safe_name or '/' in safe_name:
        return jsonify({"status": "error", "message": "Invalid filename"}), 400

    filepath = os.path.join(db.get_backup_dir(), safe_name)
    if not os.path.exists(filepath):
        return jsonify({"status": "error", "message": "Backup not found"}), 404

    # Fetch all admin users with email
    admins = db.get_admin_users_with_email()
    if not admins:
        return jsonify({"status": "error", "message": "No admin users with email configured."}), 400

    recipient_emails = [a['email'] for a in admins if a.get('email')]
    if not recipient_emails:
        return jsonify({"status": "error", "message": "No admin users have an email address set."}), 400

    file_size = os.path.getsize(filepath)
    size_str = f"{file_size / 1024:.1f} KB" if file_size < 1024 * 1024 else f"{file_size / 1024 / 1024:.2f} MB"
    subject = f"MTracker Database Backup — {safe_name}"
    body = (
        f"Hello Admin,\n\n"
        f"A database backup file has been shared with you.\n\n"
        f"  File: {safe_name}\n"
        f"  Size: {size_str}\n\n"
        f"Please keep this backup in a secure location.\n\n"
        f"— MTracker System"
    )
    html_body = get_backup_email_html(safe_name, size_str, current_user.name)

    success = send_email_with_attachment(
        subject=subject,
        recipients=recipient_emails,
        body=body,
        filepath=filepath,
        filename=safe_name,
        html_body=html_body
    )

    if success:
        return jsonify({"status": "success", "message": f"Backup emailed to {len(recipient_emails)} admin(s)."})
    return jsonify({"status": "error", "message": "Failed to send email. Check SMTP settings."}), 500


@app.route('/admin/backup/schedule', methods=['GET'])
@login_required
def admin_get_backup_schedule():
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    return jsonify(db.get_backup_schedule())


@app.route('/admin/backup/schedule', methods=['POST'])
@login_required
def admin_set_backup_schedule():
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    data = request.json
    enabled = data.get('enabled', False)
    backup_time = data.get('backup_time', '02:00')
    email_enabled = data.get('email_enabled', False)

    try:
        parts = backup_time.split(':')
        h, m = int(parts[0]), int(parts[1])
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError
    except (ValueError, IndexError):
        return jsonify({"status": "error", "message": "Invalid time format. Use HH:MM (24-hour format)."}), 400

    db.set_backup_schedule(enabled, backup_time, email_enabled)
    return jsonify({"status": "success", "message": "Backup schedule saved."})


@app.route('/admin/backup/check-schedule', methods=['POST'])
@login_required
def admin_check_backup_schedule():
    if not current_user.is_admin:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    result = db.check_and_run_scheduled_backup()
    if result:
        return jsonify({"status": "success", "message": f"Scheduled backup created: {result}", "filename": result})
    return jsonify({"status": "info", "message": "No backup was due. Check backup schedule settings."})


# --- Jinja Filters ---

@app.template_filter('format_currency')
def format_currency_filter(value):
    try:
        return "{:,.0f}".format(value)
    except (ValueError, TypeError):
        return value

# For OTP storage (in production, use Redis or DB with expiry)
otp_storage = {}

@app.route('/api/verify_password', methods=['POST'])
@login_required
def verify_password():
    password = request.json.get('password')
    if not password:
        return jsonify({"status": "error", "message": "Password is required"}), 400

    if check_password_hash(current_user.password_hash, password):
        return jsonify({"status": "success"})
    return jsonify({"status": "error", "message": "Incorrect password"}), 401

# ─────────────────────────────────────────────────────────
#  MCP (Model Context Protocol) Server
# ─────────────────────────────────────────────────────────

from mcp_server import MTrackerMCPServer, sessions, PROTOCOL_VERSION, SUPPORTED_PROTOCOL_VERSIONS
import uuid

mcp_server = MTrackerMCPServer(db)

def _mcp_authenticate():
    """Validate the MCP caller's personal access token (PAT).

    Accepts the token from either:
      - the ``Authorization: Bearer <token>`` header (SSE/web-key clients), or
      - the ``?token=<token>`` query parameter (for clients that cannot send
        custom headers, e.g. Claude web custom connectors without the
        Request-headers beta).
    Returns the user info dict or None.
    """
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:]
    else:
        token = request.args.get("token", "")
    if not token:
        return None
    result = db.validate_pat(token)
    if result:
        db.update_pat_last_used(token)
    return result


@app.route('/api/mcp/sse', methods=['GET'])
@csrf.exempt
def mcp_sse():
    """SSE endpoint: maintains a persistent connection, sends server → client events."""
    auth_result = _mcp_authenticate()
    if not auth_result:
        return jsonify({"error": "Unauthorized. Provide a valid Bearer token."}), 401

    user_id = auth_result["user_id"]
    user_name = auth_result.get("user_name", "Unknown")
    scope = auth_result.get("scope", "read_write")

    session_id = str(uuid.uuid4())
    session = sessions.create(session_id, user_id, user_name, scope)

    endpoint_url = url_for('mcp_messages', _external=True) + f"?session_id={session_id}"

    def event_stream():
        try:
            yield f"event: endpoint\ndata: {endpoint_url}\n\n"
            while True:
                responses = session.drain_responses()
                for resp in responses:
                    yield f"data: {json.dumps(resp)}\n\n"
                time.sleep(0.5)
        except GeneratorExit:
            pass
        finally:
            sessions.remove(session_id)

    response = Response(event_stream(), mimetype='text/event-stream')
    # Prevent TLS/CDN proxies from buffering or closing the idle stream.
    response.headers['Cache-Control'] = 'no-cache'
    response.headers['Connection'] = 'keep-alive'
    response.headers['X-Accel-Buffering'] = 'no'
    return response


@app.route('/api/mcp/streamable-http', methods=['GET', 'POST'])
@csrf.exempt
def mcp_streamable_http():
    """Streamable HTTP endpoint: single URL for MCP clients (e.g. Claude web).

    Per the MCP streamable HTTP spec:
    - POST: receives a JSON-RPC 2.0 request and returns its response inline
      (stateless — no session needed, unlike the SSE transport).
    - GET: opens an SSE-style event stream for server → client events
      (kept for compatibility; plain request/response clients only use POST).
    """
    auth_result = _mcp_authenticate()
    if not auth_result:
        return jsonify({"error": "Unauthorized. Provide a valid Bearer token."}), 401

    user_id = auth_result["user_id"]
    user_name = auth_result.get("user_name", "Unknown")
    scope = auth_result.get("scope", "read_write")

    if request.method == 'GET':
        # Initiate streamable HTTP connection
        session_id = str(uuid.uuid4())
        session = sessions.create(session_id, user_id, user_name, scope)
        endpoint_url = url_for('mcp_streamable_http', _external=True) + f"?session_id={session_id}"

        def event_stream():
            try:
                yield f"event: endpoint\ndata: {endpoint_url}\n\n"
                while True:
                    responses = session.drain_responses()
                    for resp in responses:
                        yield f"data: {json.dumps(resp)}\n\n"
                    time.sleep(0.5)
            except GeneratorExit:
                pass
            finally:
                sessions.remove(session_id)

        response = Response(event_stream(), mimetype='text/event-stream')
        response.headers['Cache-Control'] = 'no-cache'
        response.headers['Connection'] = 'keep-alive'
        response.headers['X-Accel-Buffering'] = 'no'
        return response

    # POST: stateless JSON-RPC — dispatch and return the response inline so
    # the client gets its result on the same request (no session round-trip).
    try:
        message = request.get_json(force=True)
    except Exception:
        return jsonify(mcp_server.dispatch(
            {"jsonrpc": "2.0", "method": "unknown", "id": None},
            user_id, user_name, scope
        ))
    responses = mcp_server.dispatch(message, user_id, user_name, scope)
    if len(responses) == 1:
        return jsonify(responses[0])
    return jsonify(responses)


@app.route('/api/mcp/messages', methods=['POST'])
@csrf.exempt
def mcp_messages():
    """Messages endpoint: receives JSON-RPC 2.0 requests from the client."""
    auth_result = _mcp_authenticate()
    if not auth_result:
        return jsonify({"error": "Unauthorized. Provide a valid Bearer token."}), 401

    user_id = auth_result["user_id"]
    user_name = auth_result.get("user_name", "Unknown")
    scope = auth_result.get("scope", "read_write")
    session_id = request.args.get("session_id")

    try:
        message = request.get_json(force=True)
    except Exception:
        return jsonify(mcp_server.dispatch(
            {"jsonrpc": "2.0", "method": "unknown", "id": None},
            user_id, user_name, scope
        ))

    session = sessions.get(session_id) if session_id else None
    if session:
        # Session-based: add response to SSE stream
        responses = mcp_server.dispatch(message, user_id, user_name, scope)
        for resp in responses:
            session.add_response(resp)
        return jsonify({"status": "queued"})
    else:
        # No session: return response directly. A session_id that misses here
        # means the SSE stream lives in another worker process — the server
        # must run as a single gthread worker (see Dockerfile) or the client
        # will wait on its stream forever.
        if session_id:
            app.logger.warning(f"MCP session miss for session_id={session_id[:8]}…; returning inline response")
        responses = mcp_server.dispatch(message, user_id, user_name, scope)
        if len(responses) == 1:
            return jsonify(responses[0])
        return jsonify(responses)


@app.route('/manifest.json')
def pwa_manifest():
    return send_file(os.path.join(app.root_path, 'static', 'manifest.json'), mimetype='application/manifest+json')


@app.route('/sw.js')
def pwa_service_worker():
    return send_file(os.path.join(app.root_path, 'static', 'sw.js'), mimetype='application/javascript')


@app.route('/help')
def help_page():
    """Public help/documentation page (available to guests and signed-in users)."""
    return render_template(
        'help.html',
        name=current_user.name if current_user.is_authenticated else None,
        user=current_user,
    )


@app.route('/api-keys')
@login_required
def api_keys_page():
    """Self-service API key (PAT) management page."""
    return render_template('api_keys.html', name=current_user.name, user=current_user)


@app.route('/mcp-help')
@login_required
def mcp_help_page():
    """MCP setup and reference help page (rendered from the live tool registry)."""
    tools = mcp_server.list_tools()["tools"]
    resources = mcp_server._list_resources(current_user.id)["resources"]
    groups = [
        ("Financial data", ["get_summary", "get_month_data", "get_account_balances", "get_last_expense_date"]),
        ("Expenses", ["manage_expenses"]),
        ("Income", ["manage_income"]),
        ("Budget", ["manage_pending"]),
        ("Transfers & Import", ["transfer_funds", "import_bulk"]),
        ("Accounts", ["manage_accounts"]),
        ("Categories", ["manage_categories"]),
        ("Debts & Loans", ["manage_debts"]),
        ("Months", ["manage_months"]),
        ("Notes", ["manage_notes"]),
        ("Profile", ["manage_profile"]),
        ("API Tokens", ["manage_tokens"]),
    ]
    by_name = {t["name"]: t for t in tools}
    grouped_tools = [(title, [by_name[n] for n in names if n in by_name]) for title, names in groups]
    sse_url = url_for('mcp_sse', _external=True)
    streamable_http_url = url_for('mcp_streamable_http', _external=True)
    return render_template(
        'mcp_help.html',
        name=current_user.name,
        user=current_user,
        grouped_tools=grouped_tools,
        tool_count=len(tools),
        resources=resources,
        protocol_version=PROTOCOL_VERSION,
        supported_versions=SUPPORTED_PROTOCOL_VERSIONS,
        server_info={"name": "mtracker", "version": "1.1.0"},
        sse_url=sse_url,
        streamable_http_url=streamable_http_url,
        messages_url=url_for('mcp_messages', _external=True),
    )


MAX_PATS_PER_USER = 10


@app.route('/api/mcp/tokens', methods=['POST'])
@login_required
def mcp_create_token():
    """Create a new Personal Access Token for the current user."""
    data = request.get_json(silent=True)
    if data is None:
        if request.content_length:
            return jsonify({"error": "Request body must be JSON."}), 400
        data = {}
    name = (data.get("name") or "MCP Token").strip()
    scope = data.get("scope", "read_write")
    if not name:
        return jsonify({"error": "Token name is required."}), 400
    if len(name) > 64:
        return jsonify({"error": "Token name must be 64 characters or fewer."}), 400
    if scope not in ("read", "read_write"):
        return jsonify({"error": "Scope must be 'read' or 'read_write'"}), 400
    expires_at = None
    if data.get("expires_in_days") is not None:
        try:
            days = int(data.get("expires_in_days"))
            if days <= 0:
                raise ValueError
        except (TypeError, ValueError):
            return jsonify({"error": "expires_in_days must be a positive integer."}), 400
        expires_at = (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    existing = db.list_pats(current_user.id) or []
    if len(existing) >= MAX_PATS_PER_USER:
        return jsonify({"error": f"Token limit reached ({MAX_PATS_PER_USER}). Revoke an unused token first."}), 400
    result = db.create_pat(current_user.id, name, scope, expires_at=expires_at)
    if result:
        return jsonify({"status": "success", "token": result["token"], "id": result["id"], "name": result["name"], "scope": result["scope"], "expires_at": result.get("expires_at")})
    return jsonify({"error": "Failed to create token"}), 500


@app.route('/api/mcp/tokens', methods=['GET'])
@login_required
def mcp_list_tokens():
    """List all active PATs for the current user."""
    tokens = db.list_pats(current_user.id)
    return jsonify(tokens)


@app.route('/api/mcp/tokens/<pat_id>', methods=['DELETE'])
@login_required
def mcp_revoke_token(pat_id):
    """Revoke a Personal Access Token."""
    if db.revoke_pat(current_user.id, pat_id):
        return jsonify({"status": "success", "message": "Token revoked."})
    return jsonify({"error": "Token not found."}), 404


# ─────────────────────────────────────────────────────────

@app.route('/api/send_otp', methods=['POST'])
@login_required
def send_otp():
    if not _check_rate_limit(f"send_otp:{current_user.id}", 5, 300):
        return jsonify({"status": "error", "message": "Too many OTP requests. Please wait a few minutes."}), 429
    new_identifier = request.json.get('identifier')

    # If a new identifier is provided, check if it's already in use
    if new_identifier:
        if not db.is_identifier_available(new_identifier, exclude_user_id=current_user.id):
            return jsonify({"status": "error", "message": "This email/phone is already registered to another account."}), 400
        target_info = f"New Identifier: {new_identifier}"
    else:
        if not current_user.email and not current_user.phone:
            return jsonify({"status": "error", "message": "No contact information found"}), 400
        target_info = f"Registered Email: {current_user.email}, Phone: {current_user.phone}"

    otp = str(secrets.randbelow(900000) + 100000)
    otp_storage[current_user.id] = {
        "otp": otp,
        "expiry": time.time() + 300,
        "pending_identifier": new_identifier # Store if we are updating identifier
    }

    # Mocking sending
    targets = []
    if new_identifier:
        # If updating, send ONLY to the new one
        if '@' in new_identifier:
            html_body = get_otp_template(otp, current_user.name, "Identity Verification")
            send_email("MTracker - Verification Code", new_identifier, f"Your verification code is: {otp}. It will expire in 5 minutes.", html_body=html_body)
            targets.append("Email")
        else:
            print(f"[MOCK] Sending Verification OTP {otp} to NEW identifier: {new_identifier}")
            targets.append("SMS")
    else:
        # If just verifying for password change, send to existing
        if current_user.email:
            html_body = get_otp_template(otp, current_user.name, "Security Verification")
            send_email("MTracker - Security Code", current_user.email, f"Your security code is: {otp}. It will expire in 5 minutes.", html_body=html_body)
            targets.append("Email")
        if current_user.phone:
            print(f"[MOCK] Sending OTP {otp} to SMS: {current_user.phone}")
            targets.append("SMS")

    return jsonify({"status": "success", "message": f"OTP sent to {target_info}", "target": ', '.join(targets)})

@app.route('/api/verify_otp', methods=['POST'])
@login_required
def verify_otp():
    if not _check_rate_limit(f"verify_otp:{current_user.id}", 10, 300):
        return jsonify({"status": "error", "message": "Too many OTP attempts. Please wait a few minutes."}), 429
    user_otp = request.json.get('otp')
    if not user_otp:
        return jsonify({"status": "error", "message": "OTP is required"}), 400

    stored = otp_storage.get(current_user.id)
    if not stored:
        return jsonify({"status": "error", "message": "OTP session not found"}), 404

    if time.time() > stored['expiry']:
        del otp_storage[current_user.id]
        return jsonify({"status": "error", "message": "OTP expired"}), 400

    if stored['otp'] == user_otp:
        # If there's a pending identifier, update it in the database immediately
        pending_id = stored.get('pending_identifier')
        if pending_id:
            if '@' in pending_id:
                db.update_user(current_user.id, email=pending_id)
            else:
                db.update_user(current_user.id, phone=pending_id)
            del otp_storage[current_user.id]
            return jsonify({"status": "success", "message": "Identity updated successfully", "type": "identifier_update"})

        session['pwd_verified_via_otp'] = True
        return jsonify({"status": "success", "message": "Verification successful", "type": "password_verification"})

    return jsonify({"status": "error", "message": "Invalid OTP"}), 400

# ─────────────────────────────────────────────────────────
#  Scheduled Backup Worker
# ─────────────────────────────────────────────────────────

def _backup_scheduler_worker():
    """Background thread that checks every 60s if a scheduled backup is due."""
    import random
    log_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs', 'backup_scheduler.log')
    def log(msg):
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            with open(log_path, 'a') as f:
                f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
        except Exception:
            pass

    log("Scheduler thread started")
    time.sleep(random.uniform(5, 45))
    while True:
        try:
            filename = db.check_and_run_scheduled_backup()
            if filename:
                schedule = db.get_backup_schedule()
                if schedule.get('email_enabled'):
                    log(f"Email notification enabled — sending backup to admins")
                    admins = db.get_admin_users_with_email()
                    recipient_emails = [a['email'] for a in admins if a.get('email')]
                    if recipient_emails:
                        filepath = os.path.join(db.get_backup_dir(), filename)
                        if os.path.exists(filepath):
                            file_size = os.path.getsize(filepath)
                            size_str = f"{file_size / 1024:.1f} KB" if file_size < 1024 * 1024 else f"{file_size / 1024 / 1024:.2f} MB"
                            subject = f"MTracker Database Backup — {filename}"
                            body = (
                                f"Hello Admin,\n\n"
                                f"A scheduled database backup has been created.\n\n"
                                f"  File: {filename}\n"
                                f"  Size: {size_str}\n\n"
                                f"— MTracker System"
                            )
                            html_body = get_backup_email_html(filename, size_str, "Admin")
                            ok = send_email_with_attachment(subject, recipient_emails, body, filepath, filename, html_body=html_body)
                            log(f"Email {'sent' if ok else 'FAILED'} to {len(recipient_emails)} admin(s)")
                        else:
                            log(f"Backup file not found for email: {filepath}")
                    else:
                        log("No admin emails found — skipping email")
        except Exception as e:
            log(f"Thread error: {e}")
        time.sleep(60)

_backup_thread = threading.Thread(target=_backup_scheduler_worker, daemon=True)
_backup_thread.start()

if __name__ == '__main__':
    app.run(debug=os.getenv('FLASK_DEBUG', 'false').lower() == 'true', host='0.0.0.0')