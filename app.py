import os
import sqlite3
import shutil
import subprocess
import psutil
import datetime
import logging
import json
import time
import signal
from flask import Flask, render_template, request, redirect, url_for, session, flash, abort, jsonify, send_from_directory
from flask_apscheduler import APScheduler
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash

# ==========================================
# 1. INITIALISATIE & CONFIGURATIE
# ==========================================

app = Flask(__name__)
app.secret_key = 'SWIFTHOST_ULTRA_SECURE_KEY_2026_XLR8'
scheduler = APScheduler()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'database.db')
SERVERS_DIR = os.path.join(BASE_DIR, 'servers', 'active')
LOGS_DIR = os.path.join(BASE_DIR, 'logs')
BACKUP_DIR = os.path.join(BASE_DIR, 'backups')

# Global dictionary om draaiende processen te onthouden voor console commando's
active_processes = {}

for folder in [SERVERS_DIR, LOGS_DIR, BACKUP_DIR]:
    os.makedirs(folder, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.FileHandler(os.path.join(LOGS_DIR, 'system.log')), logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

# ==========================================
# 2. DATABASE ENGINE
# ==========================================

def get_db():
    return get_db_connection()

def get_db_connection():
    try:
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as e:
        logger.error(f"Database verbindingsfout: {e}")
        return None

def init_db():
    conn = get_db_connection()
    if conn:
        cursor = conn.cursor()
        cursor.execute('''CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, 
            password TEXT NOT NULL, role TEXT DEFAULT 'user', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS servers (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT NOT NULL, 
            display_name TEXT, port INTEGER UNIQUE, status TEXT DEFAULT 'Offline', pid INTEGER DEFAULT 0, 
            ram_max TEXT DEFAULT '2GB', cpu_cores INTEGER DEFAULT 1, server_type TEXT DEFAULT 'Paper', 
            version TEXT DEFAULT '1.20.4', auto_restart INTEGER DEFAULT 0, last_started TIMESTAMP, 
            FOREIGN KEY (user_id) REFERENCES users (id))''')
        conn.commit()
        conn.close()

# ==========================================
# 3. AUTO-STOP LOGICA (30 MINUTEN)
# ==========================================

empty_timers = {}

def check_empty_servers():
    with app.app_context():
        db = get_db()
        active_servers = db.execute("SELECT id, pid, name FROM servers WHERE status='Online'").fetchall()
        for s in active_servers:
            is_empty = True # Implementeer hier RCON check voor echte spelersaantallen
            if is_empty:
                empty_timers[s['id']] = empty_timers.get(s['id'], 0) + 1
                if empty_timers[s['id']] >= 30:
                    stop_server_logic(s['id'])
                    logger.info(f"Auto-Stop: Server {s['name']} uitgeschakeld na 30 min inactiviteit.")
            else:
                empty_timers[s['id']] = 0
        db.close()

def stop_server_logic(server_id):
    conn = get_db_connection()
    server = conn.execute("SELECT pid FROM servers WHERE id = ?", (server_id,)).fetchone()
    if server and server['pid'] != 0:
        try:
            p = psutil.Process(server['pid'])
            for child in p.children(recursive=True): child.terminate()
            p.terminate()
        except psutil.NoSuchProcess: pass
    
    if server_id in active_processes:
        del active_processes[server_id]

    conn.execute("UPDATE servers SET status = 'Offline', pid = 0 WHERE id = ?", (server_id,))
    conn.commit()
    conn.close()

# ==========================================
# 4. ROUTES
# ==========================================

@app.route('/')
def landing(): return render_template('landing.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        u, p = request.form.get('username'), request.form.get('password')
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE username = ?", (u,)).fetchone()
        conn.close()
        if user and user['password'] == p:
            session.update({'user_id': user['id'], 'username': user['username'], 'role': user['role']})
            return redirect(url_for('dashboard'))
        flash("Foutive login.", "danger")
    return render_template('login.html')

@app.route('/dashboard')
def dashboard():
    if 'user_id' not in session: return redirect(url_for('login'))
    conn = get_db()
    servers = conn.execute("SELECT * FROM servers WHERE user_id = ?", (session['user_id'],)).fetchall()
    conn.close()
    return render_template('dashboard.html', servers=servers)

@app.route('/manage/<int:server_id>')
def manage_server(server_id):
    if 'user_id' not in session: return redirect(url_for('login'))
    db = get_db()
    server = db.execute("SELECT * FROM servers WHERE id=? AND user_id=?", (server_id, session['user_id'])).fetchone()
    if not server: abort(404)
    
    path = os.path.join(SERVERS_DIR, f"{session['username']}_{server['name']}")
    mods_path = os.path.join(path, 'mods')
    os.makedirs(mods_path, exist_ok=True)
    mods = os.listdir(mods_path)
    
    db.close()
    return render_template('manage.html', server=server, mods=mods, domain="swifthost.pro")

@app.route('/start/<int:server_id>')
def start_server(server_id):
    db = get_db()
    server = db.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
    path = os.path.join(SERVERS_DIR, f"{session['username']}_{server['name']}")
    os.makedirs(path, exist_ok=True)
    
    # Eula acceptatie
    with open(os.path.join(path, 'eula.txt'), 'w') as f: f.write("eula=true")
    
    # START MET STDIN PIPE (Cruciaal voor /op commando's)
    proc = subprocess.Popen(
        ['java', '-Xmx2G', '-jar', 'server.jar', 'nogui'], 
        cwd=path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0
    )
    
    active_processes[server_id] = proc
    db.execute("UPDATE servers SET status='Online', pid=? WHERE id=?", (proc.pid, server_id))
    db.commit()
    db.close()
    flash("Server wordt opgestart...", "success")
    return redirect(url_for('manage_server', server_id=server_id))

@app.route('/send_command/<int:server_id>', methods=['POST'])
def send_command(server_id):
    if 'user_id' not in session: abort(403)
    command = request.form.get('command')
    
    if server_id in active_processes:
        proc = active_processes[server_id]
        if proc.poll() is None: # Check of proces nog draait
            proc.stdin.write(command + "\n")
            proc.stdin.flush()
            flash(f"Commando verzonden: {command}", "success")
        else:
            flash("Server is gestopt, kan commando niet verzenden.", "danger")
    else:
        flash("Server proces niet gevonden. Herstart de server via het paneel.", "warning")
    
    return redirect(url_for('manage_server', server_id=server_id))

@app.route('/stop/<int:server_id>')
def stop_server(server_id):
    stop_server_logic(server_id)
    flash("Server is uitgezet.", "info")
    return redirect(url_for('manage_server', server_id=server_id))

@app.route('/api/stats/<int:server_id>')
def api_stats(server_id):
    db = get_db()
    s = db.execute("SELECT pid, status FROM servers WHERE id=?", (server_id,)).fetchone()
    db.close()
    cpu, ram = 0, 0
    status = s['status']
    if s and s['pid'] != 0:
        try:
            if psutil.pid_exists(s['pid']):
                p = psutil.Process(s['pid'])
                cpu, ram = p.cpu_percent(), round(p.memory_info().rss / 1048576, 1)
            else:
                status = 'Offline'
        except: pass
    return jsonify({"status": status, "cpu": cpu, "ram": ram})

# MODS ROUTES
@app.route('/upload_mod/<int:server_id>', methods=['POST'])
def upload_mod(server_id):
    db = get_db(); server = db.execute("SELECT name FROM servers WHERE id=?", (server_id,)).fetchone()
    file = request.files.get('mod_file')
    if file and file.filename.endswith('.jar'):
        p = os.path.join(SERVERS_DIR, f"{session['username']}_{server['name']}", 'mods', secure_filename(file.filename))
        file.save(p); flash("Mod geüpload!", "success")
    db.close()
    return redirect(url_for('manage_server', server_id=server_id))

@app.route('/delete_mod/<int:server_id>/<string:filename>')
def delete_mod(server_id, filename):
    db = get_db(); server = db.execute("SELECT name FROM servers WHERE id=?", (server_id,)).fetchone()
    p = os.path.join(SERVERS_DIR, f"{session['username']}_{server['name']}", 'mods', secure_filename(filename))
    if os.path.exists(p): os.remove(p)
    db.close(); return redirect(url_for('manage_server', server_id=server_id))

if __name__ == '__main__':
    init_db()
    if not scheduler.running:
        scheduler.add_job(id='auto_stop', func=check_empty_servers, trigger='interval', minutes=1)
        scheduler.start()
    app.run(host='0.0.0.0', port=80, debug=True, threaded=True)