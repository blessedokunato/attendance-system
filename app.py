import os
import csv
import random
import qrcode
import json
import threading
from pywebpush import webpush, WebPushException
from io import StringIO, BytesIO
from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, send_from_directory, url_for, session, Response, flash
from flask_sqlalchemy import SQLAlchemy
from flask_bcrypt import Bcrypt
from flask_mail import Mail, Message
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from itsdangerous import URLSafeTimedSerializer
from datetime import datetime, timedelta, timezone

load_dotenv()

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'change-this-later-to-something-random')
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'sqlite:///attendance.db')
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    "pool_pre_ping": True,   # test the connection before using it
    "pool_recycle": 280,     # replace connections older than ~5 minutes
}
db = SQLAlchemy(app)
bcrypt = Bcrypt(app)

app.config['MAIL_SERVER'] = 'smtp.gmail.com'
app.config['MAIL_PORT'] = 587
app.config['MAIL_USE_TLS'] = True
app.config['MAIL_USERNAME'] = os.environ.get('MAIL_USERNAME')
app.config['MAIL_PASSWORD'] = os.environ.get('MAIL_PASSWORD')
mail = Mail(app)

serializer = URLSafeTimedSerializer(app.config['SECRET_KEY'])

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[]
)

WAT = timezone(timedelta(hours=1))  # West Africa Time = UTC+1

def to_wat(dt):
    """Convert a UTC datetime to West Africa Time for display."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(WAT)

app.jinja_env.filters['to_wat'] = to_wat

# ---------- DATABASE MODELS ----------

class Teacher(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(100), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)

class StudentUser(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    matric_number = db.Column(db.String(50), unique=True, nullable=False)
    name = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120)) 
    password = db.Column(db.String(200), nullable=False)   

class PushSubscription(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    student_user_id = db.Column(db.Integer, db.ForeignKey('student_user.id'), nullable=False)
    endpoint = db.Column(db.Text, unique=True, nullable=False)
    p256dh = db.Column(db.String(200), nullable=False)
    auth = db.Column(db.String(100), nullable=False)     

class Course(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)  # e.g. "CSC 301 - Data Structures"
    teacher_id = db.Column(db.Integer, db.ForeignKey('teacher.id'), nullable=False)
    required_percentage = db.Column(db.Integer, nullable=False, default=75, server_default='75')   # <-- add
    late_after_minutes = db.Column(db.Integer, nullable=False, default=15, server_default='15')   # <-- add

class Semester(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False)
    course_id = db.Column(db.Integer, db.ForeignKey('course.id'), nullable=False)
    course = db.relationship('Course', backref='semesters')

class Student(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    matric_number = db.Column(db.String(50), nullable=False)
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=False)
    semester = db.relationship('Semester', backref='roster')
    
class AttendanceSession(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    semester_id = db.Column(db.Integer, db.ForeignKey('semester.id'), nullable=False)
    topic = db.Column(db.String(150))
    start_time = db.Column(db.DateTime, default=datetime.utcnow)
    end_time = db.Column(db.DateTime, nullable=False)
    semester = db.relationship('Semester', backref='sessions')

class AttendanceRecord(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey('attendance_session.id'), nullable=False)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    marked_at = db.Column(db.DateTime, default=datetime.utcnow)

# ---------- ROUTES ----------

@app.route('/')
def home():
    return render_template('home.html')

@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':
        name = request.form['name']
        email = request.form['email']
        password = request.form['password']

        existing_teacher = Teacher.query.filter_by(email=email).first()
        if existing_teacher:
            return "Email already registered. <a href='/signup'>Try again</a>"

        hashed_password = bcrypt.generate_password_hash(password).decode('utf-8')
        new_teacher = Teacher(name=name, email=email, password=hashed_password)
        db.session.add(new_teacher)
        db.session.commit()

        flash('Account created! Please log in.')
        return redirect(url_for('login'))

    return render_template('signup.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form['email']
        password = request.form['password']

        teacher = Teacher.query.filter_by(email=email).first()

        if teacher and bcrypt.check_password_hash(teacher.password, password):
            session['teacher_id'] = teacher.id
            session['teacher_name'] = teacher.name
            return redirect(url_for('dashboard'))
        else:
            flash('Invalid email or password. Please try again.', 'error')
            return redirect(url_for('login'))

    return render_template('login.html')

@app.route('/dashboard')
def dashboard():
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    now = datetime.utcnow()
    owned = Course.query.filter_by(teacher_id=session['teacher_id']).order_by(Course.name).all()

    courses = []
    all_sessions = []
    all_sem_ids = []
    for course in owned:
        semesters = Semester.query.filter_by(course_id=course.id).all()
        sem_ids = [s.id for s in semesters]
        all_sem_ids += sem_ids

        if sem_ids:
            student_count = db.session.query(Student.matric_number).filter(
                Student.semester_id.in_(sem_ids)).distinct().count()
            sessions = AttendanceSession.query.filter(
                AttendanceSession.semester_id.in_(sem_ids)).all()
        else:
            student_count, sessions = 0, []

        courses.append({'course': course, 'semesters': len(semesters),
                        'students': student_count, 'sessions': len(sessions)})
        for s in sessions:
            all_sessions.append((s, course.name))

    total_students = db.session.query(Student.matric_number).filter(
        Student.semester_id.in_(all_sem_ids)).distinct().count() if all_sem_ids else 0
    total_sessions = len(all_sessions)

    all_sessions.sort(key=lambda x: x[0].start_time, reverse=True)

    def numbers(s):
        attended = AttendanceRecord.query.filter_by(session_id=s.id).count()
        roster = Student.query.filter_by(semester_id=s.semester_id).count()
        return attended, roster

    live = []
    for s, course_name in all_sessions:
        if s.start_time <= now <= s.end_time:
            attended, roster = numbers(s)
            live.append({'session': s, 'course_name': course_name,
                         'attended': attended, 'roster': roster})

    recent = []
    for s, course_name in all_sessions[:5]:
        attended, roster = numbers(s)
        recent.append({'session': s, 'course_name': course_name,
                       'attended': attended, 'roster': roster})

    hour = to_wat(now).hour
    greeting = 'Good morning' if hour < 12 else 'Good afternoon' if hour < 17 else 'Good evening'

    return render_template(
        'dashboard.html',
        name=session['teacher_name'],
        greeting=greeting,
        courses=courses,
        live=live,
        recent=recent,
        total_courses=len(courses),
        total_students=total_students,
        total_sessions=total_sessions
    )

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

@app.route('/student/signup', methods=['GET', 'POST'])
def student_signup():
    if request.method == 'POST':
        matric_number = request.form['matric_number'].strip()
        name = request.form['name'].strip()
        email = request.form['email'].strip().lower()
        password = request.form['password']

        # Must already exist on at least one lecturer's roster
        roster_entry = Student.query.filter_by(matric_number=matric_number).first()
        if not roster_entry:
            flash('No student record found with that matric number. Ask your lecturer to register you first.', 'error')
            return redirect(url_for('student_signup'))

        existing_account = StudentUser.query.filter_by(matric_number=matric_number).first()
        if existing_account:
            flash('An account already exists for that matric number. Please log in instead.', 'error')
            return redirect(url_for('student_login'))

        hashed_password = bcrypt.generate_password_hash(password).decode('utf-8')
        new_account = StudentUser(matric_number=matric_number, name=name, email=email, password=hashed_password)
        db.session.add(new_account)
        db.session.commit()

        flash('Account created! Please log in.')
        return redirect(url_for('student_login'))

    return render_template('student_signup.html')

@app.route('/student/login', methods=['GET', 'POST'])
def student_login():
    if request.method == 'POST':
        matric_number = request.form['matric_number'].strip()
        password = request.form['password']

        account = StudentUser.query.filter_by(matric_number=matric_number).first()

        if account and bcrypt.check_password_hash(account.password, password):
            session['student_id'] = account.id
            session['student_name'] = account.name
            session['student_matric'] = account.matric_number
            return redirect(url_for('student_dashboard'))
        else:
            flash('Invalid matric number or password.', 'error')
            return redirect(url_for('student_login'))

    return render_template('student_login.html')

@app.route('/student/logout')
def student_logout():
    session.pop('student_id', None)
    session.pop('student_name', None)
    session.pop('student_matric', None)
    return redirect(url_for('student_login'))

def get_enrolled_students(matric_number):
    """All roster rows (across semesters/courses) matching this student's matric number."""
    return Student.query.filter_by(matric_number=matric_number).all()

@app.route('/student/forgot_password', methods=['GET', 'POST'])
@limiter.limit("5 per hour")
def student_forgot_password():
    if request.method == 'POST':
        matric_number = request.form['matric_number'].strip()
        account = StudentUser.query.filter_by(matric_number=matric_number).first()

        if account and account.email:
            token = serializer.dumps(
                {'matric': account.matric_number, 'pw': account.password[-12:]},
                salt='student-password-reset'
            )
            reset_url = url_for('student_reset_password', token=token, _external=True)

            msg = Message('Reset Your Attendora Password',
                          sender=app.config['MAIL_USERNAME'],
                          recipients=[account.email])
            msg.body = f'''Hi {account.name},

You requested a password reset. Click the link below to set a new password:

{reset_url}

This link expires in 30 minutes and works once. If you didn't request this, you can safely ignore this email.
'''
            mail.send(msg)

        flash('If that matric number has an account with an email on file, a reset link has been sent.')
        return redirect(url_for('student_login'))

    return render_template('student_forgot_password.html')


@app.route('/student/reset_password/<token>', methods=['GET', 'POST'])
def student_reset_password(token):
    try:
        data = serializer.loads(token, salt='student-password-reset', max_age=1800)
    except Exception:
        flash('This reset link is invalid or has expired. Please request a new one.', 'error')
        return redirect(url_for('student_forgot_password'))

    account = StudentUser.query.filter_by(matric_number=data['matric']).first()
    if not account or account.password[-12:] != data['pw']:
        flash('This reset link has already been used. Please request a new one.', 'error')
        return redirect(url_for('student_forgot_password'))

    if request.method == 'POST':
        new_password = request.form['password']
        account.password = bcrypt.generate_password_hash(new_password).decode('utf-8')
        db.session.commit()
        flash('Password updated! Please log in.')
        return redirect(url_for('student_login'))

    return render_template('student_reset_password.html', token=token)

@app.route('/sw.js')
def service_worker():
    return send_from_directory('static', 'sw.js', mimetype='application/javascript')


@app.route('/student/dashboard')
def student_dashboard():
    if 'student_id' not in session:
        return redirect(url_for('student_login'))

    matric = session['student_matric']
    roster_rows = get_enrolled_students(matric)
    semester_ids = [r.semester_id for r in roster_rows]
    student_ids = [r.id for r in roster_rows]

    now = datetime.utcnow()

    all_sessions = []
    open_sessions = []
    today_sessions = []
    if semester_ids:
        all_sessions = AttendanceSession.query.filter(
            AttendanceSession.semester_id.in_(semester_ids)
        ).order_by(AttendanceSession.start_time.desc()).all()

        for s in all_sessions:
            s.is_open = s.start_time <= now <= s.end_time

            if s.is_open:
                s.status = 'ongoing'
                open_sessions.append(s)
            elif s.start_time > now:
                s.status = 'upcoming'
            else:
                s.status = 'ended'

            if to_wat(s.start_time).date() == to_wat(now).date():
                today_sessions.append(s)

    total_sessions = len(all_sessions)

    # Split check-ins into on-time and late
    sessions_by_id = {s.id: s for s in all_sessions}
    records = AttendanceRecord.query.filter(
        AttendanceRecord.student_id.in_(student_ids)
    ).all() if student_ids else []

    present_count = 0
    late_count = 0
    for r in records:
        s = sessions_by_id.get(r.session_id)
        if s and is_late(r, s):
            late_count += 1
        else:
            present_count += 1

    attended = present_count + late_count
    absent_count = max(total_sessions - attended, 0)
    percentage = round((attended / total_sessions) * 100) if total_sessions > 0 else 0

    # SVG ring math
    radius = 54
    circumference = round(2 * 3.14159 * radius, 2)
    offset = round(circumference * (1 - percentage / 100), 2)

    # Greeting based on Nigerian time
    hour = to_wat(now).hour
    greeting = 'Good morning' if hour < 12 else 'Good afternoon' if hour < 17 else 'Good evening'

    return render_template(
        'student_dashboard.html',
        name=session['student_name'],
        greeting=greeting,
        open_sessions=open_sessions,
        today_sessions=today_sessions,
        present_count=present_count,
        late_count=late_count,
        absent_count=absent_count,
        total_sessions=total_sessions,
        percentage=percentage,
        circumference=circumference,
        offset=offset
    )

@app.route('/student/scan')
def student_scan():
    if 'student_id' not in session:
        return redirect(url_for('student_login'))
    return render_template('student_scan.html')

def is_late(record, att_session):
    """True if the student checked in after the course's 'late after' window."""
    limit = att_session.semester.course.late_after_minutes or 15
    return record.marked_at > att_session.start_time + timedelta(minutes=limit)


def course_stats(roster_row, now):
    """Attendance record for one student in one course (semester)."""
    sessions = AttendanceSession.query.filter_by(
        semester_id=roster_row.semester_id
    ).order_by(AttendanceSession.start_time.desc()).all()

    records = AttendanceRecord.query.filter_by(student_id=roster_row.id).all()
    record_by_session = {r.session_id: r for r in records}

    entries = []
    present = 0
    late = 0
    open_unmarked = 0
    for s in sessions:
        rec = record_by_session.get(s.id)
        is_open = s.start_time <= now <= s.end_time
        if rec:
            if is_late(rec, s):
                status = 'late'
                late += 1
            else:
                status = 'present'
                present += 1
        elif is_open:
            status = 'open'
            open_unmarked += 1
        else:
            status = 'absent'
        entries.append({'session': s, 'status': status})

    counted = len(sessions) - open_unmarked
    attended = present + late
    absent = counted - attended
    percentage = round((attended / counted) * 100) if counted > 0 else 0

    return {'entries': entries, 'present': present, 'late': late, 'absent': absent,
            'total': counted, 'percentage': percentage}

@app.route('/student/courses')
def student_courses():
    if 'student_id' not in session:
        return redirect(url_for('student_login'))

    now = datetime.utcnow()
    courses = []
    for row in get_enrolled_students(session['student_matric']):
        stats = course_stats(row, now)
        courses.append({'row': row, **stats})

    return render_template('student_courses.html', name=session['student_name'], courses=courses)


@app.route('/student/course/<int:semester_id>')
def student_course_detail(semester_id):
    if 'student_id' not in session:
        return redirect(url_for('student_login'))

    # Only courses this student is registered in
    row = Student.query.filter_by(
        matric_number=session['student_matric'], semester_id=semester_id
    ).first_or_404()

    stats = course_stats(row, datetime.utcnow())

    radius = 54
    circumference = round(2 * 3.14159 * radius, 2)
    offset = round(circumference * (1 - stats['percentage'] / 100), 2)

    return render_template('student_course_detail.html', row=row, stats=stats,
                           circumference=circumference, offset=offset)


@app.route('/student/history')
def student_history():
    if 'student_id' not in session:
        return redirect(url_for('student_login'))

    roster_rows = get_enrolled_students(session['student_matric'])
    semester_ids = [r.semester_id for r in roster_rows]
    student_ids = [r.id for r in roster_rows]

    sessions = AttendanceSession.query.filter(
        AttendanceSession.semester_id.in_(semester_ids)
    ).order_by(AttendanceSession.start_time.desc()).all() if semester_ids else []

    record_by_session = {}
    if student_ids:
        records = AttendanceRecord.query.filter(AttendanceRecord.student_id.in_(student_ids)).all()
        record_by_session = {r.session_id: r for r in records}

    history = []
    for s in sessions:
        rec = record_by_session.get(s.id)
        if rec is None:
            status = 'absent'
        elif is_late(rec, s):
            status = 'late'
        else:
            status = 'present'
        history.append({'session': s, 'status': status})

    return render_template('student_history.html', name=session['student_name'], history=history)

@app.route('/student/profile')
def student_profile():
    if 'student_id' not in session:
        return redirect(url_for('student_login'))

    return render_template('student_profile.html', name=session['student_name'], matric=session['student_matric'])

@app.route('/forgot_password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        email = request.form['email']
        teacher = Teacher.query.filter_by(email=email).first()

        if teacher:
            token = serializer.dumps(email, salt='password-reset')
            reset_url = url_for('reset_password', token=token, _external=True)

            msg = Message('Reset Your Password - Attendance System',
                          sender=app.config['MAIL_USERNAME'],
                          recipients=[email])
            msg.body = f'''Hi {teacher.name},

You requested a password reset. Click the link below to set a new password:

{reset_url}

This link expires in 30 minutes. If you didn't request this, you can safely ignore this email.
'''
            mail.send(msg)

        flash('If that email is registered, a reset link has been sent.')
        return redirect(url_for('login'))

    return render_template('forgot_password.html')

@app.route('/reset_password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    try:
        email = serializer.loads(token, salt='password-reset', max_age=1800)
    except Exception:
        flash('This reset link is invalid or has expired. Please request a new one.', 'error')
        return redirect(url_for('forgot_password'))

    teacher = Teacher.query.filter_by(email=email).first()
    if not teacher:
        flash('Account not found.', 'error')
        return redirect(url_for('forgot_password'))

    if request.method == 'POST':
        new_password = request.form['password']
        teacher.password = bcrypt.generate_password_hash(new_password).decode('utf-8')
        db.session.commit()
        flash('Password updated! Please log in.')
        return redirect(url_for('login'))

    return render_template('reset_password.html', token=token)


@app.context_processor
def inject_vapid():
    return {'vapid_public_key': os.environ.get('VAPID_PUBLIC_KEY', '')}


def notify_session_started(session_id):
    """Send a push notification to every registered student in the session's class."""
    if not os.environ.get('VAPID_PRIVATE_KEY'):
        return
    with app.app_context():
        att = AttendanceSession.query.get(session_id)
        if not att:
            return

        matrics = [s.matric_number for s in Student.query.filter_by(semester_id=att.semester_id).all()]
        if not matrics:
            return
        account_ids = [a.id for a in StudentUser.query.filter(StudentUser.matric_number.in_(matrics)).all()]
        if not account_ids:
            return
        subs = PushSubscription.query.filter(PushSubscription.student_user_id.in_(account_ids)).all()

        payload = json.dumps({
            'title': 'Class in session',
            'body': f'{att.semester.course.name}: {att.topic}. Check-in is open.',
            'url': '/student/dashboard'
        })

        dead = []
        for sub in subs:
            try:
                webpush(
                    subscription_info={'endpoint': sub.endpoint,
                                       'keys': {'p256dh': sub.p256dh, 'auth': sub.auth}},
                    data=payload,
                    vapid_private_key=os.environ['VAPID_PRIVATE_KEY'],
                    vapid_claims={'sub': 'mailto:' + (os.environ.get('MAIL_USERNAME') or 'admin@example.com')}
                )
            except WebPushException as e:
                # 404/410 means the phone no longer accepts notifications
                if e.response is not None and e.response.status_code in (404, 410):
                    dead.append(sub)
            except Exception:
                pass

        for sub in dead:
            db.session.delete(sub)
        if dead:
            db.session.commit()


@app.route('/student/push/subscribe', methods=['POST'])
def push_subscribe():
    if 'student_id' not in session:
        return {'ok': False}, 401
    data = request.get_json(silent=True) or {}
    keys = data.get('keys') or {}
    endpoint, p256dh, auth = data.get('endpoint'), keys.get('p256dh'), keys.get('auth')
    if not (endpoint and p256dh and auth):
        return {'ok': False}, 400

    sub = PushSubscription.query.filter_by(endpoint=endpoint).first()
    if sub:
        sub.student_user_id = session['student_id']
        sub.p256dh, sub.auth = p256dh, auth
    else:
        db.session.add(PushSubscription(student_user_id=session['student_id'],
                                        endpoint=endpoint, p256dh=p256dh, auth=auth))
    db.session.commit()
    return {'ok': True}


@app.route('/student/push/unsubscribe', methods=['POST'])
def push_unsubscribe():
    if 'student_id' not in session:
        return {'ok': False}, 401
    data = request.get_json(silent=True) or {}
    sub = PushSubscription.query.filter_by(endpoint=data.get('endpoint'),
                                           student_user_id=session['student_id']).first()
    if sub:
        db.session.delete(sub)
        db.session.commit()
    return {'ok': True}

# ---------- COURSES ----------

@app.route('/create_course', methods=['GET', 'POST'])
def create_course():
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    if request.method == 'POST':
        name = request.form['name']
        try:
            required = int(request.form.get('required_percentage', 75))
        except ValueError:
            required = 75
        required = min(max(required, 1), 100)
        new_course = Course(name=name, teacher_id=session['teacher_id'], required_percentage=required)
        db.session.add(new_course)
        db.session.commit()
        flash(f'Course "{name}" created.')
        return redirect(url_for('dashboard'))

    return render_template('create_course.html')

@app.route('/course/<int:course_id>')
def view_course(course_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    course = Course.query.get_or_404(course_id)
    if course.teacher_id != session['teacher_id']:
        return "Not authorized", 403

    semesters = Semester.query.filter_by(course_id=course.id).order_by(Semester.id.desc()).all()
    required = course.required_percentage or 75

    cards = []
    all_students = set()
    for sem in semesters:
        roster = Student.query.filter_by(semester_id=sem.id).all()
        sessions_list = AttendanceSession.query.filter_by(semester_id=sem.id).all()
        n_students = len(roster)
        n_sessions = len(sessions_list)
        all_students.update(s.matric_number for s in roster)

        average = None
        if n_students and n_sessions:
            ids = [s.id for s in sessions_list]
            attended = AttendanceRecord.query.filter(
                AttendanceRecord.session_id.in_(ids)
            ).count()
            average = min(100, round(attended / (n_students * n_sessions) * 100))

        cards.append({
            'semester': sem,
            'students': n_students,
            'sessions': n_sessions,
            'average': average,
            'below': average is not None and average < required,
        })

    return render_template(
        'view_course.html',
        course=course,
        cards=cards,
        total_students=len(all_students),
        required=required,
        late_after=course.late_after_minutes or 15,
    )

@app.route('/course/<int:course_id>/settings', methods=['GET', 'POST'])
def course_settings(course_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    course = Course.query.get_or_404(course_id)
    if course.teacher_id != session['teacher_id']:
        return "Not authorized", 403

    if request.method == 'POST':
        try:
            required = int(request.form['required_percentage'])
            late_after = int(request.form['late_after_minutes'])
        except (ValueError, KeyError):
            required = late_after = None

        if required is None or not (1 <= required <= 100) or not (1 <= late_after <= 240):
            flash('Enter whole numbers: attendance 1-100 and late minutes 1-240.', 'error')
            return redirect(url_for('course_settings', course_id=course.id))

        course.required_percentage = required
        course.late_after_minutes = late_after
        db.session.commit()
        flash('Attendance settings updated.')
        return redirect(url_for('view_course', course_id=course.id))

    return render_template('course_settings.html', course=course)

# ---------- SEMESTERS ----------

@app.route('/course/<int:course_id>/create_semester', methods=['GET', 'POST'])
def create_semester(course_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    course = Course.query.get_or_404(course_id)
    if course.teacher_id != session['teacher_id']:
        return "Not authorized", 403

    if request.method == 'POST':
        name = request.form['name']
        new_semester = Semester(name=name, course_id=course.id)
        db.session.add(new_semester)
        db.session.commit()
        return redirect(url_for('view_course', course_id=course.id))

    return render_template('create_semester.html', course=course)

@app.route('/semester/<int:semester_id>')
def view_semester(semester_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    semester = Semester.query.get_or_404(semester_id)

    if semester.course.teacher_id != session['teacher_id']:
        return "Not authorized", 403

    now = datetime.utcnow()
    students = Student.query.filter_by(semester_id=semester.id).order_by(Student.name).all()
    all_sessions = AttendanceSession.query.filter_by(
        semester_id=semester.id
    ).order_by(AttendanceSession.id.desc()).all()

    total = len(students)
    session_rows = []
    live = None
    for s in all_sessions:
        records = AttendanceRecord.query.filter_by(session_id=s.id).all()
        late = sum(1 for r in records if is_late(r, s))
        attended = len(records)
        row = {
            'session': s,
            'is_open': s.end_time > now,
            'attended': attended,
            'present': attended - late,
            'late': late,
            'absent': max(total - attended, 0),
        }
        session_rows.append(row)
        if row['is_open'] and live is None:
            live = row

    return render_template(
        'view_semester.html',
        semester=semester,
        students=students,
        session_rows=session_rows,
        live=live,
        total=total,
    )

# ---------- STUDENTS ----------

@app.route('/semester/<int:semester_id>/add_student', methods=['GET', 'POST'])
def add_student(semester_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    semester = Semester.query.get_or_404(semester_id)

    if semester.course.teacher_id != session['teacher_id']:
        return "Not authorized", 403

    if request.method == 'POST':
        name = request.form['name']
        matric_number = request.form['matric_number']
        new_student = Student(name=name, matric_number=matric_number, semester_id=semester.id)
        db.session.add(new_student)
        db.session.commit()
        flash(f'{name} added successfully.')
        return redirect(url_for('view_semester', semester_id=semester.id))

    return render_template('add_student.html', semester=semester)

@app.route('/semester/<int:semester_id>/bulk_upload', methods=['GET', 'POST'])
def bulk_upload_students(semester_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    semester = Semester.query.get_or_404(semester_id)
    if semester.course.teacher_id != session['teacher_id']:
        return "Not authorized", 403

    if request.method == 'POST':
        file = request.files.get('csv_file')

        if not file or file.filename == '':
            flash('Please choose a CSV file to upload.', 'error')
            return redirect(url_for('bulk_upload_students', semester_id=semester.id))

        if not file.filename.lower().endswith('.csv'):
            flash('File must be a .csv file.', 'error')
            return redirect(url_for('bulk_upload_students', semester_id=semester.id))

        stream = StringIO(file.stream.read().decode('utf-8-sig'))
        reader = csv.reader(stream)

        added = 0
        skipped = 0

        for row_num, row in enumerate(reader, start=1):
            if row_num == 1 and row and row[0].strip().lower() in ('name', 'full name'):
                continue

            if len(row) < 2:
                skipped += 1
                continue

            name = row[0].strip()
            matric_number = row[1].strip()

            if not name or not matric_number:
                skipped += 1
                continue

            existing = Student.query.filter_by(semester_id=semester.id, matric_number=matric_number).first()
            if existing:
                skipped += 1
                continue

            new_student = Student(name=name, matric_number=matric_number, semester_id=semester.id)
            db.session.add(new_student)
            added += 1

        db.session.commit()
        flash(f'{added} student(s) added. {skipped} row(s) skipped (duplicates or missing data).')
        return redirect(url_for('view_semester', semester_id=semester.id))

    return render_template('bulk_upload.html', semester=semester)

@app.route('/student/<int:student_id>/edit', methods=['GET', 'POST'])
def edit_student(student_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    student = Student.query.get_or_404(student_id)
    semester = Semester.query.get_or_404(student.semester_id)

    if semester.course.teacher_id != session['teacher_id']:
        return "Not authorized", 403

    if request.method == 'POST':
        student.name = request.form['name']
        student.matric_number = request.form['matric_number']
        db.session.commit()
        flash('Student details updated.')
        return redirect(url_for('view_semester', semester_id=semester.id))

    return render_template('edit_student.html', student=student, semester=semester)

@app.route('/student/<int:student_id>/delete', methods=['POST'])
def delete_student(student_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    student = Student.query.get_or_404(student_id)
    semester = Semester.query.get_or_404(student.semester_id)

    if semester.course.teacher_id != session['teacher_id']:
        return "Not authorized", 403

    AttendanceRecord.query.filter_by(student_id=student.id).delete()
    db.session.delete(student)
    db.session.commit()

    flash('Student removed.')
    return redirect(url_for('view_semester', semester_id=semester.id))

# ---------- ATTENDANCE SESSIONS ----------

@app.route('/semester/<int:semester_id>/create_session', methods=['GET', 'POST'])
def create_session(semester_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    semester = Semester.query.get_or_404(semester_id)
    if semester.course.teacher_id != session['teacher_id']:
        return "Not authorized", 403

    if request.method == 'POST':
        topic = request.form['topic']
        minutes = int(request.form['minutes'])

        new_session = AttendanceSession(
            semester_id=semester.id,
            topic=topic,
            start_time=datetime.utcnow(),
            end_time=datetime.utcnow() + timedelta(minutes=minutes)
        )
        db.session.add(new_session)
        db.session.commit()
        threading.Thread(target=notify_session_started, args=(new_session.id,), daemon=True).start()
        return redirect(url_for('session_created', session_id=new_session.id))

    return render_template('create_session.html', semester=semester)

@app.route('/session/<int:session_id>/created')
def session_created(session_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    attendance_session = AttendanceSession.query.get_or_404(session_id)
    return render_template('session_created.html', session=attendance_session)

@app.route('/session/<int:session_id>/qr')
def session_qr(session_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    attendance_session = AttendanceSession.query.get_or_404(session_id)
    mark_url = url_for('mark_attendance', session_id=attendance_session.id, _external=True)

    qr = qrcode.QRCode(box_size=8, border=2)
    qr.add_data(mark_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")

    buffer = BytesIO()
    img.save(buffer, format="PNG")
    buffer.seek(0)

    return Response(buffer.getvalue(), mimetype='image/png')

@app.route('/session/<int:session_id>/end', methods=['POST'])
def end_session(session_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    attendance_session = AttendanceSession.query.get_or_404(session_id)
    semester = Semester.query.get_or_404(attendance_session.semester_id)

    if semester.course.teacher_id != session['teacher_id']:
        return "Not authorized", 403

    attendance_session.end_time = datetime.utcnow()
    db.session.commit()

    flash('Session ended.')
    return redirect(url_for('session_results', session_id=attendance_session.id))

@app.route('/session/<int:session_id>/mark', methods=['GET', 'POST'])
@limiter.limit("5 per minute")
def mark_attendance(session_id):
    attendance_session = AttendanceSession.query.get_or_404(session_id)
    now = datetime.utcnow()

    is_open = attendance_session.start_time <= now <= attendance_session.end_time

    if request.method == 'POST':
        if not is_open:
            return render_template('attendance_result.html', success=False, message="Sorry, this attendance window has closed.")

        expected_answer = session.get('captcha_answer')
        submitted_answer = request.form.get('captcha_answer', '').strip()

        if not expected_answer or submitted_answer != str(expected_answer):
            flash('Incorrect answer to the security question. Please try again.', 'error')
            return redirect(url_for('mark_attendance', session_id=session_id))

        matric_number = request.form['matric_number'].strip()

        student = Student.query.filter_by(
            semester_id=attendance_session.semester_id,
            matric_number=matric_number
        ).first()

        if not student:
            return render_template('attendance_result.html', success=False, message="Matric number not found for this semester.")

        existing = AttendanceRecord.query.filter_by(
            session_id=attendance_session.id,
            student_id=student.id
        ).first()

        if existing:
            return render_template('attendance_result.html', success=True, message=f"{student.name}, you've already been marked present for this session.")

        record = AttendanceRecord(session_id=attendance_session.id, student_id=student.id)
        db.session.add(record)
        db.session.commit()
        return render_template('attendance_result.html', success=True, message=f"Thanks {student.name}! You've been marked present.")

    num1 = random.randint(1, 10)
    num2 = random.randint(1, 10)
    session['captcha_answer'] = num1 + num2

    return render_template('mark_attendance.html', session=attendance_session, is_open=is_open, num1=num1, num2=num2, logged_in_matric=session.get('student_matric'))

@app.route('/session/<int:session_id>/results')
def session_results(session_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    attendance_session = AttendanceSession.query.get_or_404(session_id)
    semester = Semester.query.get_or_404(attendance_session.semester_id)

    if semester.course.teacher_id != session['teacher_id']:
        return "Not authorized", 403

    all_students = Student.query.filter_by(semester_id=semester.id).all()
    records = AttendanceRecord.query.filter_by(session_id=attendance_session.id).all()
    present_student_ids = {record.student_id for record in records}
    late_student_ids = {record.student_id for record in records if is_late(record, attendance_session)}

    return render_template(
        'session_results.html',
        session=attendance_session,
        semester=semester,
        all_students=all_students,
        present_student_ids=present_student_ids,
        late_student_ids=late_student_ids,
        now=datetime.utcnow()
    )

@app.route('/session/<int:session_id>/export')
def export_session_csv(session_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    attendance_session = AttendanceSession.query.get_or_404(session_id)
    semester = Semester.query.get_or_404(attendance_session.semester_id)

    if semester.course.teacher_id != session['teacher_id']:
        return "Not authorized", 403

    all_students = Student.query.filter_by(semester_id=semester.id).all()
    records = AttendanceRecord.query.filter_by(session_id=attendance_session.id).all()
    record_by_student = {record.student_id: record for record in records}

    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(['Name', 'Matric Number', 'Status'])

    for student in all_students:
        rec = record_by_student.get(student.id)
        if rec is None:
            status = 'Absent'
        elif is_late(rec, attendance_session):
            status = 'Late'
        else:
            status = 'Present'
        writer.writerow([student.name, student.matric_number, status])

    csv_data = output.getvalue()
    output.close()

    filename = f"{attendance_session.topic}_attendance.csv".replace(' ', '_')

    return Response(
        csv_data,
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'}
    )

@app.route('/semester/<int:semester_id>/summary')
def semester_summary(semester_id):
    if 'teacher_id' not in session:
        return redirect(url_for('login'))

    semester = Semester.query.get_or_404(semester_id)
    if semester.course.teacher_id != session['teacher_id']:
        return "Not authorized", 403

    students = Student.query.filter_by(semester_id=semester.id).all()
    sessions = AttendanceSession.query.filter_by(semester_id=semester.id).all()
    sessions_by_id = {s.id: s for s in sessions}
    total_sessions = len(sessions)

    records = AttendanceRecord.query.join(AttendanceSession).filter(
        AttendanceSession.semester_id == semester.id
    ).all()
    records_by_student = {}
    for r in records:
        records_by_student.setdefault(r.student_id, []).append(r)

    summary = []
    for student in students:
        recs = records_by_student.get(student.id, [])
        late = sum(1 for r in recs if is_late(r, sessions_by_id[r.session_id]))
        attended = len(recs)
        percentage = round((attended / total_sessions) * 100, 1) if total_sessions > 0 else 0

        summary.append({
            'name': student.name,
            'matric_number': student.matric_number,
            'on_time': attended - late,
            'late': late,
            'attended': attended,
            'total': total_sessions,
            'percentage': percentage
        })

    summary.sort(key=lambda s: s['percentage'])

    return render_template('semester_summary.html', semester=semester, summary=summary,
                           total_sessions=total_sessions,
                           required=semester.course.required_percentage)
# ---------- RUN ----------

if __name__ == '__main__':
    with app.app_context():
        db.create_all()
    app.run(debug=True)