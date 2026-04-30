from flask import Flask, request, jsonify, render_template, Response, session, redirect, url_for, send_from_directory
import os
import csv
import io
import hashlib
from werkzeug.utils import secure_filename
from datetime import datetime as dt, timedelta
from functools import wraps
from pymongo import MongoClient, DESCENDING, ASCENDING
from bson import ObjectId

app = Flask(__name__)
app.secret_key = "desktime_premium_secret"

# --- CONFIGURATION ---
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_FOLDER = os.path.join(BASE_DIR, 'static', 'uploads')
AGENT_FOLDER = os.path.join(BASE_DIR, 'static', 'agent')

if not os.path.exists(UPLOAD_FOLDER):
    os.makedirs(UPLOAD_FOLDER)
if not os.path.exists(AGENT_FOLDER):
    os.makedirs(AGENT_FOLDER)

app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER

app_config = {
    'screenshot_interval': 10,
    'idle_timeout': 30,
    'app_version': '2.0.1 PREMIUM'
}

# ==============================================================================
# MONGODB CONNECTION
# ==============================================================================
MONGO_URI = os.environ.get("MONGO_URI", "mongodb://localhost:27017/")
MONGO_DB_NAME = "desktime"

client = MongoClient(MONGO_URI)
db = client[MONGO_DB_NAME]

# Collections
activity_logs_col       = db["activity_logs"]
users_col               = db["users"]
user_settings_col       = db["user_settings"]
app_settings_col        = db["app_settings"]
projects_col            = db["projects"]
manual_time_entries_col = db["manual_time_entries"]
system_settings_col     = db["system_settings"]
# ✅ FIX 4: Screenshot metadata track karne ke liye naya collection
screenshot_meta_col     = db["screenshot_metadata"]

# ==============================================================================
# ✅ FIX 2: PASSWORD HASHING HELPER
# Plain text password store karna security risk hai.
# Ab hum SHA-256 se hash karenge.
# ==============================================================================
def hash_password(plain_text: str) -> str:
    return hashlib.sha256(plain_text.encode()).hexdigest()

def verify_password(plain_text: str, hashed: str) -> bool:
    return hash_password(plain_text) == hashed

# ==============================================================================
# DATABASE INITIALIZATION
# ==============================================================================
def init_db():
    # Default admin user (hashed password ke saath)
    if not users_col.find_one({"username": "admin"}):
        users_col.insert_one({
            "username":   "admin",
            "password":   hash_password("admin123"),   # ✅ FIX 2: hashed
            "role":       "admin",
            "status":     "approved",
            "reports_to": None,
            # ✅ FIX 3: Basic profile fields
            "full_name":  "Administrator",
            "email":      "",
            "phone":      ""
        })

    # Default app categories
    default_apps = [
        ("code",    "productive"),
        ("studio",  "productive"),
        ("slack",   "productive"),
        ("youtube", "unproductive"),
        ("netflix", "unproductive")
    ]
    for pattern, category in default_apps:
        if not app_settings_col.find_one({"app_pattern": pattern}):
            app_settings_col.insert_one({"app_pattern": pattern, "category": category})

    # Default project
    if not projects_col.find_one({"name": "General Work"}):
        projects_col.insert_one({"name": "General Work", "status": "active"})

    # Default theme
    if not system_settings_col.find_one({"key": "theme"}):
        system_settings_col.insert_one({"key": "theme", "value": "light"})

    # Indexes for performance
    activity_logs_col.create_index([("user_id", ASCENDING), ("date", ASCENDING)])
    activity_logs_col.create_index([("date", ASCENDING)])
    users_col.create_index("username", unique=True)
    user_settings_col.create_index("username", unique=True)
    # ✅ FIX 4: Screenshot metadata index
    screenshot_meta_col.create_index([("user_id", ASCENDING), ("date", ASCENDING)])

    print("✅ MongoDB initialized successfully!")

init_db()

# ==============================================================================
# HELPER: HIERARCHY / TEAM FINDER
# ==============================================================================
def get_my_team(username, role):
    team = []

    if role == 'admin':
        rows = users_col.find(
            {"username": {"$ne": username}},
            {"username": 1}
        )
        team = [r['username'] for r in rows]

    elif role == 'hr':
        managers = users_col.find(
            {"role": "manager", "reports_to": username, "status": "approved"},
            {"username": 1}
        )
        manager_usernames = [m['username'] for m in managers]
        team.extend(manager_usernames)
        if manager_usernames:
            emps = users_col.find(
                {"role": "employee", "reports_to": {"$in": manager_usernames}, "status": "approved"},
                {"username": 1}
            )
            team.extend([e['username'] for e in emps])

    elif role == 'manager':
        emps = users_col.find(
            {"role": "employee", "reports_to": username, "status": "approved"},
            {"username": 1}
        )
        team = [e['username'] for e in emps]

    return team

# ==============================================================================
# DYNAMIC PRODUCTIVITY ENGINE
# ==============================================================================
def get_productivity_status(app_name):
    app_name_lower = app_name.lower()
    all_patterns = list(app_settings_col.find({}))
    for p in all_patterns:
        pattern = p['app_pattern'].lower()
        if pattern in app_name_lower or app_name_lower in pattern:
            return p['category']
    return 'neutral'

# ==============================================================================
# SECURITY & RBAC
# ==============================================================================
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

def role_required(*allowed_roles):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if 'user_id' not in session:
                return redirect(url_for('login'))
            user_role = session.get('role', 'employee')
            if user_role not in allowed_roles:
                if user_role == 'employee':
                    return redirect(url_for('my_dashboard', user_id=session['user_id']))
                else:
                    return "ACCESS DENIED: You don't have permission to view this page.", 403
            return f(*args, **kwargs)
        return decorated_function
    return decorator

# ==============================================================================
# STATS CALCULATION
# ==============================================================================
def get_stats_data(user_id=None, query_date=None, team_users=None):
    global app_config
    if not query_date:
        query_date = dt.now().strftime("%Y-%m-%d")
    interval = int(app_config.get('screenshot_interval', 10))

    match_filter = {"date": query_date}
    if user_id:
        match_filter["user_id"] = user_id
    elif team_users is not None:
        if not team_users:
            return {
                "total_time": "0h 0m", "idle_time": "0h 0m", "active_pct": 0,
                "active_users": 0, "prod_count": 0, "unprod_count": 0, "neutral_count": 0,
                "query_date": query_date, "chart_labels": ['No Data'],
                "chart_prod": [0], "chart_unprod": [0], "chart_neutral": [0]
            }
        match_filter["user_id"] = {"$in": team_users}

    pipeline = [
        {"$match": match_filter},
        {"$group": {
            "_id": None,
            "active": {"$sum": {"$cond": [{"$eq": [{"$toLower": "$status"}, "active"]}, 1, 0]}},
            "idle":   {"$sum": {"$cond": [{"$eq": [{"$toLower": "$status"}, "idle"]},   1, 0]}},
            "prod":   {"$sum": {"$cond": [{"$eq": [{"$toLower": "$productivity_status"}, "productive"]},   1, 0]}},
            "unprod": {"$sum": {"$cond": [{"$eq": [{"$toLower": "$productivity_status"}, "unproductive"]}, 1, 0]}},
            "neutral":{"$sum": {"$cond": [
                {"$not": [{"$in": [{"$toLower": "$productivity_status"}, ["productive", "unproductive"]]}]},
                1, 0
            ]}}
        }}
    ]

    result = list(activity_logs_col.aggregate(pipeline))
    if result:
        r = result[0]
        active, idle = r['active'], r['idle']
        prod, unprod, neutral = r['prod'], r['unprod'], r['neutral']
    else:
        active = idle = prod = unprod = neutral = 0

    total = active + idle
    active_pct = round((active / total) * 100) if total > 0 else 0
    sec        = total * interval
    idle_sec   = idle  * interval

    hourly_pipeline = [
        {"$match": match_filter},
        {"$group": {
            "_id": {
                "hour": {"$substr": ["$time", 0, 2]},
                "productivity_status": {"$toLower": "$productivity_status"}
            },
            "cnt": {"$sum": 1}
        }}
    ]

    h_rows = list(activity_logs_col.aggregate(hourly_pipeline))
    hourly_data = {f"{i:02d}": {'productive': 0, 'unproductive': 0, 'neutral': 0} for i in range(24)}

    for r in h_rows:
        h      = r['_id']['hour']
        p_stat = r['_id']['productivity_status']
        if h in hourly_data:
            if p_stat in hourly_data[h]:
                hourly_data[h][p_stat] += (r['cnt'] * interval) / 60.0
            else:
                hourly_data[h]['neutral'] += (r['cnt'] * interval) / 60.0

    chart_labels, chart_prod, chart_unprod, chart_neutral = [], [], [], []
    for i in range(24):
        h = f"{i:02d}"
        p, u, n = hourly_data[h]['productive'], hourly_data[h]['unproductive'], hourly_data[h]['neutral']
        if p > 0 or u > 0 or n > 0:
            chart_labels.append(f"{h}:00")
            chart_prod.append(round(p, 1))
            chart_unprod.append(round(u, 1))
            chart_neutral.append(round(n, 1))

    if not chart_labels:
        chart_labels = ['No Data']
        chart_prod = [0]; chart_unprod = [0]; chart_neutral = [0]

    thirty_secs_ago = (dt.now() - timedelta(seconds=30)).strftime("%H:%M:%S")
    active_filter = {
        "date": query_date,
        "time": {"$gte": thirty_secs_ago},
        "status": {"$not": {"$regex": "^offline$", "$options": "i"}}
    }
    if user_id:
        active_filter["user_id"] = user_id
    elif team_users is not None and team_users:
        active_filter["user_id"] = {"$in": team_users}

    active_users = len(activity_logs_col.distinct("user_id", active_filter))

    return {
        "total_time": f"{sec // 3600}h {(sec % 3600) // 60}m",
        "idle_time":  f"{idle_sec // 3600}h {(idle_sec % 3600) // 60}m",
        "active_pct": active_pct, "active_users": active_users,
        "prod_count": prod, "unprod_count": unprod, "neutral_count": neutral,
        "query_date": query_date,
        "chart_labels":  chart_labels,
        "chart_prod":    chart_prod,
        "chart_unprod":  chart_unprod,
        "chart_neutral": chart_neutral
    }

# ==============================================================================
# AUTH ROUTES
# ==============================================================================
@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':
        u = request.form['username']
        p = request.form['password']
        r = request.form['role']
        # ✅ FIX 3: Profile fields bhi lena signup form se (optional fields)
        full_name = request.form.get('full_name', '')
        email     = request.form.get('email', '')
        phone     = request.form.get('phone', '')

        if users_col.find_one({"username": u}):
            return render_template('signup.html', error="Username already taken!")
        try:
            users_col.insert_one({
                "username":   u,
                "password":   hash_password(p),  # ✅ FIX 2: hashed password
                "role":       r,
                "status":     "pending",
                "reports_to": None,
                # ✅ FIX 3: Profile fields store karna
                "full_name":  full_name,
                "email":      email,
                "phone":      phone
            })
            return render_template('signup.html',
                error="Account Created! Please wait for HR/Admin approval before logging in.",
                success=True)
        except Exception:
            return render_template('signup.html', error="Error creating account.")
    return render_template('signup.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        u, p = request.form['username'], request.form['password']
        user = users_col.find_one({"username": u})

        # ✅ FIX 2: Hashed password se verify karo
        if user and verify_password(p, user['password']):
            status = user.get('status', 'approved')
            if status == 'pending':
                return render_template('login.html', error="Your account is still Pending HR/Admin Approval.")
            elif status == 'rejected':
                return render_template('login.html', error="Your account request was Rejected.")

            session['user_id'] = user['username']
            session['role']    = user['role']

            if user['role'] == 'employee':
                return redirect(url_for('my_dashboard', user_id=user['username']))
            return redirect(url_for('home'))

        return render_template('login.html', error="Invalid Credentials!")
    return render_template('login.html', error=None)

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

# ==============================================================================
# ✅ FIX 1: PASSWORD CHANGE ROUTES
# Pehle yeh feature bilkul nahi tha — ab admin, manager, aur employee
# apna password badal sakte hain.
# ==============================================================================
@app.route('/change_password', methods=['GET', 'POST'])
@login_required
def change_password():
    """
    Koi bhi logged-in user apna password change kar sakta hai.
    - Current password verify hota hai
    - Naya password hashed hokar save hota hai
    """
    error   = None
    success = None

    if request.method == 'POST':
        current_pass = request.form.get('current_password', '')
        new_pass     = request.form.get('new_password', '')
        confirm_pass = request.form.get('confirm_password', '')

        if not current_pass or not new_pass or not confirm_pass:
            error = "Sabhi fields bharni zaroori hain."
        elif new_pass != confirm_pass:
            error = "Naya password aur confirm password match nahi karte."
        elif len(new_pass) < 6:
            error = "Password kam se kam 6 characters ka hona chahiye."
        else:
            user = users_col.find_one({"username": session['user_id']})
            if not verify_password(current_pass, user['password']):
                error = "Current password galat hai."
            else:
                users_col.update_one(
                    {"username": session['user_id']},
                    {"$set": {"password": hash_password(new_pass)}}
                )
                success = "Password successfully change ho gaya!"

    return render_template('change_password.html', error=error, success=success)


@app.route('/admin/reset_password/<username>', methods=['POST'])
@role_required('admin')
def admin_reset_password(username):
    """
    Admin kisi bhi employee ka password reset kar sakta hai.
    Default password 'Welcome@123' set hoga.
    """
    default_pass = "Welcome@123"
    users_col.update_one(
        {"username": username},
        {"$set": {"password": hash_password(default_pass)}}
    )
    # Referrer pe wapas redirect karo, warna employees page pe
    return redirect(request.referrer or url_for('employees'))

# ==============================================================================
# ✅ FIX 3: EMPLOYEE PROFILE UPDATE ROUTE
# Ab employee apna naam, email, phone update kar sakta hai.
# Admin/Manager kisi bhi employee ki profile update kar sakte hain.
# ==============================================================================
@app.route('/profile', methods=['GET', 'POST'])
@login_required
def my_profile():
    """Logged-in user apni profile dekh aur update kar sakta hai."""
    user_id = session['user_id']
    message = None

    if request.method == 'POST':
        full_name = request.form.get('full_name', '').strip()
        email     = request.form.get('email', '').strip()
        phone     = request.form.get('phone', '').strip()

        users_col.update_one(
            {"username": user_id},
            {"$set": {
                "full_name": full_name,
                "email":     email,
                "phone":     phone
            }}
        )
        message = "Profile update ho gayi!"

    user = users_col.find_one({"username": user_id})
    return render_template('profile.html', user=user, message=message)


@app.route('/admin/update_profile/<username>', methods=['POST'])
@role_required('admin', 'hr')
def admin_update_profile(username):
    """Admin/HR kisi bhi user ki profile update kar sakta hai."""
    full_name = request.form.get('full_name', '').strip()
    email     = request.form.get('email', '').strip()
    phone     = request.form.get('phone', '').strip()

    users_col.update_one(
        {"username": username},
        {"$set": {
            "full_name": full_name,
            "email":     email,
            "phone":     phone
        }}
    )
    return redirect(request.referrer or url_for('employees'))

# ==============================================================================
# APPROVAL ROUTES
# ==============================================================================
@app.route('/approvals')
@role_required('admin', 'hr')
def approvals():
    pending_users = list(users_col.find({"status": "pending"}).sort("_id", DESCENDING))
    current_role  = session.get('role')

    if current_role == 'admin':
        managers = list(users_col.find(
            {"role": {"$in": ["hr", "manager"]}, "status": "approved"},
            {"username": 1, "role": 1}
        ))
    else:
        managers = list(users_col.find(
            {"role": "manager", "status": "approved"},
            {"username": 1, "role": 1}
        ))

    for u in pending_users:
        u['_id'] = str(u['_id'])

    return render_template('approvals.html', users=pending_users, managers_list=managers)

@app.route('/approve_user/<username>', methods=['POST'])
@role_required('admin', 'hr')
def approve_user(username):
    reports_to = request.form.get('reports_to', 'admin')
    users_col.update_one(
        {"username": username},
        {"$set": {"status": "approved", "reports_to": reports_to}}
    )
    return redirect(url_for('approvals'))

@app.route('/reject_user/<username>', methods=['POST'])
@role_required('admin', 'hr')
def reject_user(username):
    users_col.update_one({"username": username}, {"$set": {"status": "rejected"}})
    return redirect(url_for('approvals'))

# ==============================================================================
# UI ROUTES
# ==============================================================================
@app.route('/')
@role_required('admin', 'hr', 'manager')
def home():
    current_role = session.get('role', 'employee')
    current_user = session.get('user_id')

    team_users = get_my_team(current_user, current_role)
    stats = get_stats_data(team_users=team_users)

    today  = dt.now().strftime("%Y-%m-%d")
    recent = []
    if team_users:
        recent = list(activity_logs_col.find(
            {"date": today, "user_id": {"$in": team_users}},
            {"_id": 1, "time": 1, "status": 1, "app_name": 1,
             "project_name": 1, "activity_pct": 1, "user_id": 1}
        ).sort("_id", DESCENDING).limit(5))
        for r in recent:
            r['id'] = str(r['_id'])

    return render_template('dashboard.html', **stats, recent_logs=recent)

@app.route('/employees')
@role_required('admin', 'hr', 'manager')
def employees():
    global app_config
    interval = int(app_config.get('screenshot_interval', 10))
    today    = dt.now().strftime("%Y-%m-%d")

    current_role = session.get('role', 'employee')
    current_user = session.get('user_id')
    team_users   = get_my_team(current_user, current_role)

    if not team_users:
        return render_template('employees.html', users=[])

    pipeline = [
        {"$match": {"date": today, "user_id": {"$in": team_users}}},
        {"$group": {
            "_id":          "$user_id",
            "active_beats": {"$sum": {"$cond": [{"$eq": [{"$toLower": "$status"}, "active"]}, 1, 0]}},
            "total_beats":  {"$sum": 1},
            "avg_act":      {"$avg": "$activity_pct"},
            "last_seen":    {"$max": "$time"}
        }}
    ]
    log_data = {r['_id']: r for r in activity_logs_col.aggregate(pipeline)}

    user_docs = list(users_col.find(
        {"status": "approved", "username": {"$in": team_users}}
    ))

    users_data = []
    now = dt.now()
    for user in user_docs:
        uname = user['username']
        ld    = log_data.get(uname, {})

        total_beats   = ld.get('total_beats', 0)
        active_beats  = ld.get('active_beats', 0)
        avg_act       = ld.get('avg_act', 0) or 0
        last_seen_str = ld.get('last_seen')

        sec       = total_beats * interval
        is_online = False
        if last_seen_str:
            try:
                last_seen_time = dt.strptime(f"{today} {last_seen_str}", "%Y-%m-%d %H:%M:%S")
                if (now - last_seen_time).total_seconds() <= 40:
                    is_online = True
            except Exception:
                pass

        ss_setting = user_settings_col.find_one({"username": uname})
        ss_enabled = True if (ss_setting is None or ss_setting.get('screenshots_enabled', 1) == 1) else False

        users_data.append({
            'name':         uname,
            # ✅ FIX 3: full_name bhi bhejo template ko
            'full_name':    user.get('full_name', ''),
            'email':        user.get('email', ''),
            'phone':        user.get('phone', ''),
            'role':         user.get('role'),
            'reports_to':   user.get('reports_to'),
            'time':         f"{sec // 3600}h {(sec % 3600) // 60}m",
            'productivity': round((active_beats / total_beats) * 100) if total_beats > 0 else 0,
            'avg_activity': int(avg_act),
            'ss_enabled':   ss_enabled,
            'is_online':    is_online,
            'last_seen':    last_seen_str
        })

    return render_template('employees.html', users=users_data)

@app.route('/employee/<user_id>')
@role_required('admin', 'hr', 'manager')
def employee_detail(user_id):
    stats = get_stats_data(user_id)
    today = dt.now().strftime("%Y-%m-%d")

    ss_row     = user_settings_col.find_one({"username": user_id})
    ss_enabled = True if (ss_row is None or ss_row.get('screenshots_enabled', 1) == 1) else False

    # ✅ FIX 3: Employee profile info fetch karo
    user_doc = users_col.find_one({"username": user_id}, {"full_name": 1, "email": 1, "phone": 1, "role": 1})

    logs = list(activity_logs_col.find(
        {"date": today, "user_id": user_id},
        {"_id": 1, "time": 1, "status": 1, "app_name": 1,
         "project_name": 1, "activity_pct": 1, "productivity_status": 1}
    ).sort("_id", DESCENDING).limit(50))

    for log in logs:
        log['id'] = str(log['_id'])

    # ✅ FIX 4: Screenshots filesystem + metadata dono se combine karo
    screenshots = []
    if os.path.exists(app.config['UPLOAD_FOLDER']):
        screenshots = [f for f in os.listdir(app.config['UPLOAD_FOLDER'])
                       if f.startswith(user_id)]
        screenshots.sort(reverse=True)

    return render_template('employee_detail.html', user_id=user_id, **stats,
                           user_logs=logs, screenshots=screenshots,
                           ss_enabled=ss_enabled, user_doc=user_doc)

# ==============================================================================
# TOGGLE SCREENSHOT
# ==============================================================================
@app.route('/toggle_screenshot/<user_id>', methods=['POST'])
@role_required('admin', 'manager')
def toggle_screenshot(user_id):
    ss_row     = user_settings_col.find_one({"username": user_id})
    current    = ss_row.get('screenshots_enabled', 1) if ss_row else 1
    new_status = 0 if current == 1 else 1

    user_settings_col.update_one(
        {"username": user_id},
        {"$set": {"username": user_id, "screenshots_enabled": new_status}},
        upsert=True
    )
    return redirect(request.referrer or url_for('employees'))

# ==============================================================================
# DESKTOP AGENT DOWNLOAD
# ==============================================================================
@app.route('/download_agent')
@login_required
def download_agent():
    try:
        return send_from_directory(AGENT_FOLDER, 'DeskTime_Agent.exe', as_attachment=True)
    except FileNotFoundError:
        return "Agent executable not found on server! Admin please place 'DeskTime_Agent.exe' in 'static/agent/' folder.", 404

# ==============================================================================
# TIMESHEETS & MANUAL TIME
# ==============================================================================
@app.route('/timesheets', methods=['GET', 'POST'])
@role_required('admin', 'hr', 'manager')
def timesheets():
    global app_config
    interval    = int(app_config.get('screenshot_interval', 10))
    filter_date = request.form.get('filter_date') if request.method == 'POST' else dt.now().strftime("%Y-%m-%d")

    current_role = session.get('role', 'employee')
    current_user = session.get('user_id')
    team_users   = get_my_team(current_user, current_role)

    if not team_users:
        return render_template('timesheets.html', timesheet_data=[], filter_date=filter_date,
                               users=[], projects=[], manual_entries=[])

    all_users = [u['username'] for u in users_col.find(
        {"status": "approved", "username": {"$in": team_users}}, {"username": 1}
    )]
    active_projects = [p['name'] for p in projects_col.find({"status": "active"}, {"name": 1})]

    pipeline = [
        {"$match": {"date": filter_date, "user_id": {"$in": team_users}}},
        {"$group": {
            "_id":          "$user_id",
            "active_beats": {"$sum": {"$cond": [{"$eq": [{"$toLower": "$status"}, "active"]}, 1, 0]}},
            "total_beats":  {"$sum": 1}
        }}
    ]

    timesheet_data = []
    for row in activity_logs_col.aggregate(pipeline):
        sec     = row['total_beats']  * interval
        act_sec = row['active_beats'] * interval
        user_doc = users_col.find_one({"username": row['_id']}, {"role": 1})
        timesheet_data.append({
            'name':         row['_id'],
            'role':         user_doc['role'] if user_doc else 'employee',
            'total_time':   f"{sec // 3600}h {(sec % 3600) // 60}m",
            'active_time':  f"{act_sec // 3600}h {(act_sec % 3600) // 60}m",
            'productivity': round((row['active_beats'] / row['total_beats']) * 100)
                            if row['total_beats'] > 0 else 0
        })

    manual_entries = list(manual_time_entries_col.find(
        {"date": filter_date}
    ).sort("_id", DESCENDING))
    for e in manual_entries:
        e['id'] = str(e['_id'])

    return render_template('timesheets.html', timesheet_data=timesheet_data, filter_date=filter_date,
                           users=all_users, projects=active_projects, manual_entries=manual_entries)

@app.route('/add_manual_time', methods=['POST'])
@role_required('admin', 'hr', 'manager')
def add_manual_time():
    global app_config
    interval = int(app_config.get('screenshot_interval', 10))

    user_id = request.form['user_id']
    date    = request.form['date']
    minutes = int(request.form['minutes'])
    project = request.form['project']
    reason  = request.form['reason']

    total_seconds = minutes * 60
    beats_to_add  = total_seconds // interval

    manual_time_entries_col.insert_one({
        "user_id":          user_id,
        "date":             date,
        "duration_minutes": minutes,
        "project_name":     project,
        "reason":           reason,
        "added_by":         session['user_id'],
        "added_on":         dt.now().strftime("%Y-%m-%d %H:%M:%S")
    })

    prod_status = get_productivity_status("Manual Time Addition")
    now_time    = dt.now().strftime("%H:%M:%S")
    if beats_to_add > 0:
        payloads = [{
            "user_id":             user_id,
            "date":                date,
            "time":                now_time,
            "status":              "active",
            "app_name":            "Manual Time Addition",
            "project_name":        project,
            "productivity_status": prod_status,
            "activity_pct":        100
        }] * beats_to_add
        activity_logs_col.insert_many(payloads)

    return redirect(url_for('timesheets'))

# ==============================================================================
# REPORTS
# ==============================================================================
@app.route('/reports', methods=['GET', 'POST'])
@role_required('admin', 'hr', 'manager')
def reports():
    filter_date   = request.form.get('filter_date') if request.method == 'POST' else dt.now().strftime("%Y-%m-%d")
    selected_user = request.form.get('selected_user', 'all')

    current_role = session.get('role', 'employee')
    current_user = session.get('user_id')
    team_users   = get_my_team(current_user, current_role)

    if not team_users:
        return render_template('reports.html', logs=[], date=filter_date,
                               team_details=[], selected_user='all')

    if selected_user != 'all' and selected_user in team_users:
        target_users = [selected_user]
    else:
        target_users = team_users

    logs = list(activity_logs_col.find(
        {"date": filter_date, "user_id": {"$in": target_users}},
        {"_id": 1, "time": 1, "user_id": 1, "app_name": 1, "project_name": 1,
         "status": 1, "productivity_status": 1, "activity_pct": 1}
    ).sort("_id", DESCENDING))
    for log in logs:
        log['id'] = str(log['_id'])

    team_details = list(users_col.find(
        {"username": {"$in": team_users}},
        {"username": 1, "role": 1, "reports_to": 1}
    ).sort([("role", ASCENDING), ("username", ASCENDING)]))

    return render_template('reports.html', logs=logs, date=filter_date,
                           team_details=team_details, selected_user=selected_user)

# ==============================================================================
# SETTINGS
# ==============================================================================
@app.route('/settings', methods=['GET', 'POST'])
@role_required('admin')
def settings():
    global app_config
    if request.method == 'POST':
        data = request.json
        app_config['screenshot_interval'] = int(data.get('screenshot_interval', 10))
        app_config['idle_timeout']         = int(data.get('idle_timeout', 30))
        return jsonify({"status": "success"})
    return render_template('settings.html', config=app_config)

@app.route('/categories', methods=['GET', 'POST'])
@role_required('admin')
def categories():
    if request.method == 'POST':
        app_pattern = request.form['pattern'].lower()
        category    = request.form['category'].lower()
        app_settings_col.update_one(
            {"app_pattern": app_pattern},
            {"$set": {"app_pattern": app_pattern, "category": category}},
            upsert=True
        )
    apps = list(app_settings_col.find({}))
    for a in apps:
        a['id'] = str(a['_id'])
    return render_template('categories.html', apps=apps)

@app.route('/delete_category/<category_id>', methods=['POST'])
@role_required('admin')
def delete_category(category_id):
    app_settings_col.delete_one({"_id": ObjectId(category_id)})
    return redirect(url_for('categories'))

@app.route('/projects', methods=['GET', 'POST'])
@role_required('admin', 'manager')
def projects():
    if request.method == 'POST':
        name = request.form['name']
        if not projects_col.find_one({"name": name}):
            projects_col.insert_one({"name": name, "status": "active"})

    active    = list(projects_col.find({"status": "active"}))
    completed = list(projects_col.find({"status": "completed"}))

    for p in active + completed:
        p['id'] = str(p['_id'])

    return render_template('projects.html', active_projects=active, completed_projects=completed)

@app.route('/complete_project/<project_id>', methods=['POST'])
@role_required('admin', 'manager')
def complete_project(project_id):
    projects_col.update_one({"_id": ObjectId(project_id)}, {"$set": {"status": "completed"}})
    return redirect(url_for('projects'))

@app.route('/delete_project/<project_id>', methods=['POST'])
@role_required('admin', 'manager')
def delete_project(project_id):
    projects_col.delete_one({"_id": ObjectId(project_id)})
    return redirect(url_for('projects'))

# ==============================================================================
# EXPORT
# ==============================================================================
@app.route('/export/csv')
@role_required('admin', 'hr', 'manager')
def export_csv():
    today        = dt.now().strftime("%Y-%m-%d")
    current_role = session.get('role', 'employee')
    current_user = session.get('user_id')
    team_users   = get_my_team(current_user, current_role)

    if not team_users:
        return Response("", mimetype="text/csv")

    rows = list(activity_logs_col.find(
        {"date": today, "user_id": {"$in": team_users}},
        {"date": 1, "time": 1, "user_id": 1, "project_name": 1,
         "app_name": 1, "status": 1, "productivity_status": 1, "activity_pct": 1}
    ))

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Date', 'Time', 'Employee ID', 'Project', 'Application',
                     'Status', 'Productivity Category', 'Activity %'])
    for r in rows:
        writer.writerow([
            r.get('date'), r.get('time'), r.get('user_id'),
            r.get('project_name'), r.get('app_name'),
            r.get('status'), r.get('productivity_status'),
            f"{r.get('activity_pct', 0)}%"
        ])
    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-disposition": f"attachment; filename=DeskTime_Report_{today}.csv"}
    )

# ==============================================================================
# ACTION ROUTES
# ==============================================================================
@app.route('/delete_employee/<user_id>', methods=['POST'])
@role_required('admin')
def delete_employee(user_id):
    activity_logs_col.delete_many({"user_id": user_id})
    # ✅ FIX 4: Screenshot metadata bhi delete karo
    screenshot_meta_col.delete_many({"user_id": user_id})
    users_col.delete_one({"username": user_id})
    return redirect(url_for('employees'))

@app.route('/clear_all_logs', methods=['POST'])
@role_required('admin')
def clear_all_logs():
    activity_logs_col.delete_many({})
    return redirect(url_for('home'))

@app.route('/delete_log/<log_id>', methods=['POST'])
@role_required('admin', 'manager')
def delete_log(log_id):
    activity_logs_col.delete_one({"_id": ObjectId(log_id)})
    return redirect(request.referrer or url_for('home'))

@app.route('/delete_screenshot/<filename>', methods=['POST'])
@role_required('admin', 'manager')
def delete_screenshot(filename):
    secure_name = secure_filename(filename)
    file_path   = os.path.join(app.config['UPLOAD_FOLDER'], secure_name)
    if os.path.exists(file_path):
        os.remove(file_path)
    # ✅ FIX 4: Metadata bhi delete karo
    screenshot_meta_col.delete_one({"filename": secure_name})
    return redirect(request.referrer or url_for('home'))

@app.route('/delete_multiple_screenshots', methods=['POST'])
@role_required('admin', 'manager')
def delete_multiple_screenshots():
    filenames = request.form.getlist('screenshots')
    for f in filenames:
        path = os.path.join(app.config['UPLOAD_FOLDER'], secure_filename(f))
        if os.path.exists(path):
            os.remove(path)
        # ✅ FIX 4: Har screenshot ka metadata bhi delete karo
        screenshot_meta_col.delete_one({"filename": secure_filename(f)})
    return redirect(request.referrer or url_for('home'))

# ==============================================================================
# API ENDPOINTS
# ==============================================================================
@app.route('/api/heartbeat', methods=['POST'])
def heartbeat():
    data     = request.json
    uid      = data.get('user_id', 'admin_user')
    app_n    = data.get('app_name', 'Unknown')
    proj_n   = data.get('project_name', 'General Work')
    st       = data.get('status', 'active').strip().lower()
    act_pct  = data.get('activity_pct', 0)
    prod_status = get_productivity_status(app_n)

    activity_logs_col.insert_one({
        "user_id":             uid,
        "date":                dt.now().strftime("%Y-%m-%d"),
        "time":                dt.now().strftime("%H:%M:%S"),
        "status":              st,
        "app_name":            app_n,
        "project_name":        proj_n,
        "productivity_status": prod_status,
        "activity_pct":        act_pct
    })
    return jsonify({"status": "ok"})

@app.route('/api/upload', methods=['POST'])
def upload_data():
    """
    Screenshot upload endpoint.
    ✅ FIX 4: File save hone ke baad MongoDB mein bhi metadata track karo.
    """
    file    = request.files.get('screenshot')
    user_id = request.form.get('user_id', 'unknown')

    if file:
        filename    = secure_filename(file.filename)
        save_path   = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(save_path)

        # ✅ FIX 4: MongoDB mein screenshot record save karo
        screenshot_meta_col.insert_one({
            "user_id":    user_id,
            "filename":   filename,
            "date":       dt.now().strftime("%Y-%m-%d"),
            "time":       dt.now().strftime("%H:%M:%S"),
            "uploaded_at": dt.now()
        })
        return jsonify({"status": "ok"})
    return jsonify({"status": "no file"}), 400

@app.route('/api/dashboard_stats')
@role_required('admin', 'hr', 'manager')
def dashboard_stats_api():
    current_role = session.get('role', 'employee')
    current_user = session.get('user_id')
    team_users   = get_my_team(current_user, current_role)
    stats        = get_stats_data(team_users=team_users)

    today  = dt.now().strftime("%Y-%m-%d")
    recent = []
    if team_users:
        recent = list(activity_logs_col.find(
            {"date": today, "user_id": {"$in": team_users}},
            {"_id": 1, "time": 1, "status": 1, "app_name": 1,
             "project_name": 1, "activity_pct": 1, "user_id": 1}
        ).sort("_id", DESCENDING).limit(5))

    stats["recent_logs"] = [{
        "id":           str(r["_id"]),
        "time":         r.get("time"),
        "status":       r.get("status"),
        "app_name":     r.get("app_name"),
        "project_name": r.get("project_name"),
        "activity_pct": r.get("activity_pct"),
        "user_id":      r.get("user_id")
    } for r in recent]

    return jsonify(stats)

@app.route('/my-dashboard/<user_id>')
@login_required
def my_dashboard(user_id):
    if session.get('role') == 'employee' and session.get('user_id') != user_id:
        return redirect(url_for('my_dashboard', user_id=session['user_id']))

    stats  = get_stats_data(user_id)
    today  = dt.now().strftime("%Y-%m-%d")
    recent = list(activity_logs_col.find(
        {"date": today, "user_id": user_id},
        {"time": 1, "status": 1, "app_name": 1, "project_name": 1, "activity_pct": 1}
    ).sort("_id", DESCENDING).limit(5))

    return render_template('my_dashboard.html', user_id=user_id, **stats, recent_logs=recent)

@app.route('/api/update_theme', methods=['POST'])
@role_required('admin')
def update_theme():
    data      = request.json
    new_theme = data.get('theme', 'light')
    system_settings_col.update_one(
        {"key": "theme"},
        {"$set": {"value": new_theme}},
        upsert=True
    )
    return jsonify({"status": "success"})

@app.route('/api/get_config', methods=['GET'])
def get_config():
    user_id = request.args.get('user_id', 'unknown')
    global app_config

    ss_row    = user_settings_col.find_one({"username": user_id})
    ss_status = True if (ss_row is None or ss_row.get('screenshots_enabled', 1) == 1) else False

    projects    = [p['name'] for p in projects_col.find({"status": "active"}, {"name": 1})]
    theme_row   = system_settings_col.find_one({"key": "theme"})
    current_theme = theme_row['value'] if theme_row else 'light'

    response_data = app_config.copy()
    response_data.update({
        'projects':            projects,
        'screenshots_enabled': ss_status,
        'theme':               current_theme
    })
    return jsonify(response_data)

# ==============================================================================
# ✅ FIX 5: API Toggle Screenshot — ab `enabled` field ka use hota hai
# Pehle sirf toggle (0→1, 1→0) hota tha, frontend ki `enabled` value ignore hoti thi.
# Ab agar frontend `enabled: true/false` bheje, toh woh value directly set hogi.
# Agar `enabled` field nahi aayi, toh pehle jaisi toggle behavior rahegi.
# ==============================================================================
@app.route('/api/toggle_screenshot', methods=['POST'])
@role_required('admin', 'manager')
def api_toggle_screenshot():
    data    = request.json
    user_id = data.get('user_id')
    if not user_id:
        return jsonify({"status": "error", "message": "user_id required"}), 400

    # ✅ FIX 5: Agar frontend ne explicit `enabled` value bheji hai toh use karo
    if 'enabled' in data:
        new_status = 1 if data['enabled'] else 0
    else:
        # Fallback: toggle behavior (backward compatible)
        ss_row     = user_settings_col.find_one({"username": user_id})
        current    = ss_row.get('screenshots_enabled', 1) if ss_row else 1
        new_status = 0 if current == 1 else 1

    user_settings_col.update_one(
        {"username": user_id},
        {"$set": {"username": user_id, "screenshots_enabled": new_status}},
        upsert=True
    )
    return jsonify({"status": "ok", "screenshots_enabled": bool(new_status)})

# ==============================================================================
# ✅ BONUS API: Screenshot history MongoDB se fetch karna
# Yeh useful hai agar server reset ho aur filesystem clear ho jaaye —
# MongoDB record ab bhi available rahega.
# ==============================================================================
@app.route('/api/screenshot_history/<user_id>')
@role_required('admin', 'hr', 'manager')
def screenshot_history(user_id):
    """Kisi user ke saare screenshot records MongoDB se fetch karo."""
    date_filter = request.args.get('date', dt.now().strftime("%Y-%m-%d"))
    records = list(screenshot_meta_col.find(
        {"user_id": user_id, "date": date_filter},
        {"_id": 0, "filename": 1, "date": 1, "time": 1}
    ).sort("time", DESCENDING))
    return jsonify({"status": "ok", "screenshots": records})

if __name__ == '__main__':
    app.run(host='0.0.0.0', debug=True, port=5000)