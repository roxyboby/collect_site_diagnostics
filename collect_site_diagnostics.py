#!/usr/bin/env python3
"""
collect_site_diagnostics.py
Comprehensive collector: environment, files, services, logs, DB, app introspection, HTTP checks.

Usage:
  sudo python3 collect_site_diagnostics.py --out site_diagnostic_output.json

Note: some commands require sudo to read journalctl or service status.
"""
import os, sys, json, subprocess, argparse, sqlite3, socket, time
from pathlib import Path
import importlib.util

BASE = Path('.').resolve()
OUT_DEFAULT = BASE / 'site_diagnostic_output.json'

def run_cmd(cmd, capture=True, timeout=8):
    try:
        result = subprocess.run(cmd, shell=True, capture_output=capture, text=True, timeout=timeout)
        return {'rc': result.returncode, 'out': result.stdout.strip(), 'err': result.stderr.strip()}
    except Exception as e:
        return {'rc': -1, 'out': '', 'err': str(e)}

def read_file_safe(p):
    try:
        return p.read_text(encoding='utf-8', errors='ignore')
    except Exception as e:
        return f'ERROR: {e}'

def pip_freeze():
    return run_cmd(f"{sys.executable} -m pip freeze", timeout=20)

def collect_python_app_info(base_path):
    info = {}
    app_py = base_path / 'app.py'
    wsgi_py = base_path / 'wsgi.py'
    info['app_py_exists'] = app_py.exists()
    info['wsgi_py_exists'] = wsgi_py.exists()
    if app_py.exists():
        content = read_file_safe(app_py)
        info['app_py_snippet'] = content[:4000]
        info['contains_debug_true'] = 'debug=True' in content or "DEBUG = True" in content
        info['contains_secret_key'] = 'SECRET_KEY' in content or "secret_key" in content.lower()
        info['route_count_estimate'] = content.count('@app.route')
    if wsgi_py.exists():
        wsgi_content = read_file_safe(wsgi_py)
        info['wsgi_content_snippet'] = wsgi_content[:2000]
        info['wsgi_imports_app'] = ('from app import app' in wsgi_content) or ('import app' in wsgi_content)
        info['wsgi_exports_application'] = 'application = app' in wsgi_content
    # Try importing safely
    try:
        spec = importlib.util.spec_from_file_location("app", str(app_py))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        app_obj = getattr(module, 'app', None)
        if app_obj:
            info['flask_config'] = {
                'secret_key_set': bool(app_obj.config.get('SECRET_KEY')),
                'DEBUG': bool(app_obj.config.get('DEBUG', False)),
                'URL_RULES': len(app_obj.url_map._rules)
            }
    except Exception as e:
        info['import_error'] = str(e)
    return info

def sqlite_info(base_path):
    out = {}
    for db in base_path.rglob('*.db'):
        try:
            conn = sqlite3.connect(str(db))
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table';")
            tables = [r[0] for r in cur.fetchall()]
            table_counts = {}
            for t in tables:
                try:
                    cur.execute(f"SELECT COUNT(*) FROM {t}")
                    table_counts[t] = cur.fetchone()[0]
                except:
                    table_counts[t] = 'ERROR'
            out[str(db.relative_to(base_path))] = {'tables': table_counts}
            conn.close()
        except Exception as e:
            out[str(db.relative_to(base_path))] = {'error': str(e)}
    return out

def static_templates_info(base_path):
    s = base_path / 'static'
    t = base_path / 'templates'
    return {
        'static_exists': s.exists(),
        'static_css': [str(p.relative_to(base_path)) for p in s.rglob('*.css')] if s.exists() else [],
        'static_js': [str(p.relative_to(base_path)) for p in s.rglob('*.js')] if s.exists() else [],
        'static_images': [str(p.relative_to(base_path)) for p in s.rglob('*') if p.suffix.lower() in ['.png','.jpg','.jpeg','.gif','.avif']] if s.exists() else [],
        'templates_exists': t.exists(),
        'templates_list': [str(p.relative_to(base_path)) for p in t.rglob('*.html')] if t.exists() else []
    }

def permissions_check(base_path):
    checks = {}
    for name in ['app.py','static','templates','instance']:
        p = base_path / name
        if p.exists():
            st = p.stat()
            checks[name] = {
                'mode_octal': oct(st.st_mode & 0o777),
                'uid': st.st_uid,
                'gid': st.st_gid,
                'read_owner': bool(st.st_mode & 0o400)
            }
        else:
            checks[name] = 'missing'
    return checks

def service_status(names):
    res = {}
    for s in names:
        r = run_cmd(f"systemctl status {s} --no-pager || true", timeout=6)
        res[s] = r
    return res

def journal_recent(services, lines=200):
    out = {}
    for s in services:
        r = run_cmd(f"journalctl -u {s} -n {lines} --no-pager || true", timeout=10)
        out[s] = r
    return out

def local_http_check(port=5000, path='/'):
    r = {}
    try:
        import http.client
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        conn.request('GET', path)
        resp = conn.getresponse()
        r['status'] = resp.status
        r['reason'] = resp.reason
        r['headers'] = dict(resp.getheaders())
        r['body_snippet'] = resp.read(2048).decode('utf-8', errors='ignore')
    except Exception as e:
        r['error'] = str(e)
    return r

def cloudflared_info():
    return {
        'cloudflared_installed': run_cmd('which cloudflared || true'),
        'cloudflared_process': run_cmd("ps aux | grep -E 'cloudflared' | grep -v grep || true"),
        'cloudflared_config_ls': run_cmd("ls -la /etc/cloudflared || true")
    }

def main(outpath):
    report = {}
    report['timestamp'] = time.asctime()
    report['cwd'] = str(BASE)
    report['pip_freeze'] = pip_freeze()
    report['python_version'] = sys.version
    report['app_info'] = collect_python_app_info(BASE)
    report['sqlite'] = sqlite_info(BASE)
    report['static_templates'] = static_templates_info(BASE)
    report['permissions'] = permissions_check(BASE)
    # services to check (common)
    services = ['gunicorn', 'nginx', 'cloudflared']
    report['service_status'] = service_status(services)
    report['journal'] = journal_recent([s for s in services if True], lines=200)
    report['cloudflared'] = cloudflared_info()
    report['local_http_5000'] = local_http_check(port=5000, path='/')
    report['local_http_8000'] = local_http_check(port=8000, path='/')
    # save
    try:
        open(outpath, 'w', encoding='utf-8').write(json.dumps(report, indent=2))
        print("Wrote report to", outpath)
    except Exception as e:
        print("Could not write output:", e)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', '-o', default=str(OUT_DEFAULT))
    args = parser.parse_args()
    main(args.out)
