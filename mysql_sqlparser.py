import os
import sys
import json
import html
import re
import traceback
from datetime import datetime

try:
    from flask import Flask, request, jsonify
    FLASK_AVAILABLE = True
except ImportError:
    FLASK_AVAILABLE = False

try:
    import pymysql
    import pymysql.cursors
    PYMYSQL_AVAILABLE = True
except ImportError:
    PYMYSQL_AVAILABLE = False

try:
    import sqlparse
    from sqlparse.sql import IdentifierList, Identifier, Parenthesis
    SQLPARSE_AVAILABLE = True
except ImportError:
    SQLPARSE_AVAILABLE = False


# ── Reusable submodules (split out for use by other tools) ───────────────
from erd_engine import (
    extract_table_objects,
    extract_function_objects,
    extract_join_conditions,
    fetch_erd_metadata,
    score_relationship,
    build_erd_mermaid,
    collect_digest_join_pairs,
    collect_csv_join_pairs,
)
from ai_client import (
    call_ai_api,
    build_chat_context,
    pick_default_system_instruction,
)


def fallback_format_ddl(ddl: str) -> str:
    if not ddl:
        return ""
    keywords = ["SELECT", "FROM", "WHERE", "GROUP BY", "HAVING", "ORDER BY", 
                "LEFT JOIN", "RIGHT JOIN", "INNER JOIN", "JOIN", "UNION", "VALUES", "SET", "CREATE", "AS"]
    text = ddl.strip()
    for kw in keywords:
        pattern = re.compile(r'\b' + re.escape(kw) + r'\b', re.IGNORECASE)
        text = pattern.sub(lambda m: "\n    " + m.group(0), text)
    text = re.sub(r'\n\s*\n', '\n', text)
    return text.strip()


def format_ddl(ddl_sql: str) -> str:
    if not ddl_sql:
        return ""
    if SQLPARSE_AVAILABLE:
        try:
            formatted = sqlparse.format(
                ddl_sql,
                reindent=True,
                indent_width=4,
                keyword_case='upper'
            )
            return formatted.strip()
        except Exception:
            pass
    return fallback_format_ddl(ddl_sql)


class MySQLConfig:
    def __init__(self, host="localhost", port=3306, database="", user="root", password=""):
        self.host = host
        self.port = int(port)
        self.database = database if database else None
        self.user = user
        self.password = password

    @property
    def connect_target(self):
        db_suffix = f"/{self.database}" if self.database else ""
        return f"{self.host}:{self.port}{db_suffix}"


class DBInfo:
    def __init__(self, connected=False, version="", error=None, db_name="", connection_id=None):
        self.connected = connected
        self.version = version
        self.error = error
        self.db_name = db_name
        self.connection_id = connection_id


class ConnectionState:
    def __init__(self):
        self.conn = None
        self.cursor = None
        self.active_cfg = None
        # MySQL thread/connection id of the cached connection — used by the
        # cancel endpoint to issue KILL QUERY from a separate connection,
        # since a blocked cursor.execute() can't be interrupted in-place.
        self.connection_id = None

    def get_or_create_connection(self, cfg: MySQLConfig):
        if not PYMYSQL_AVAILABLE:
            raise Exception("pymysql module is not installed. Run 'pip install pymysql' to install it.")

        if self.conn and self.active_cfg and self._is_same_config(cfg):
            try:
                self.conn.ping(reconnect=True)
                return self.conn
            except Exception:
                pass

        self.close()
        # autocommit=True: this is a read-only tuning tool, so every SELECT/SHOW
        # gets the latest committed data instead of being pinned to a transaction
        # snapshot. Users can still override the per-session isolation level by
        # running `SET SESSION TRANSACTION ISOLATION LEVEL ...` from the editor.
        self.conn = pymysql.connect(
            host=cfg.host,
            port=cfg.port,
            user=cfg.user,
            password=cfg.password,
            database=cfg.database,
            charset='utf8mb4',
            cursorclass=pymysql.cursors.Cursor,
            connect_timeout=5,
            autocommit=True,
        )
        self.active_cfg = cfg
        # Cache the MySQL CONNECTION_ID so /api/cancel can KILL QUERY it later
        try:
            with self.conn.cursor() as cur:
                cur.execute("SELECT CONNECTION_ID()")
                row = cur.fetchone()
                self.connection_id = int(row[0]) if row else None
        except Exception:
            self.connection_id = None
        return self.conn

    def _is_same_config(self, cfg: MySQLConfig):
        return (
            self.active_cfg.host == cfg.host and
            self.active_cfg.port == cfg.port and
            self.active_cfg.user == cfg.user and
            self.active_cfg.password == cfg.password and
            self.active_cfg.database == cfg.database
        )

    def close_cursor(self):
        if self.cursor:
            try:
                self.cursor.close()
            except Exception:
                pass
            self.cursor = None

    def close(self):
        self.close_cursor()
        if self.conn:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None
            self.active_cfg = None
            self.connection_id = None


session_state = ConnectionState()

# ── SQL parsing + ERD inference moved to erd_engine.py for reuse.
# Imports at top of file expose: extract_table_objects, extract_function_objects,
# extract_join_conditions, fetch_erd_metadata, score_relationship,
# build_erd_mermaid, collect_digest_join_pairs.


def get_db_info(cfg: MySQLConfig) -> DBInfo:
    if not PYMYSQL_AVAILABLE:
        return DBInfo(error="pymysql is not installed.")
    try:
        conn = pymysql.connect(
            host=cfg.host,
            port=cfg.port,
            user=cfg.user,
            password=cfg.password,
            database=cfg.database,
            connect_timeout=3,
            autocommit=True,
        )
        with conn.cursor() as cursor:
            cursor.execute("SELECT VERSION()")
            ver = cursor.fetchone()[0]
            cursor.execute("SELECT CONNECTION_ID()")
            conn_id = cursor.fetchone()[0]
            db_name = cfg.database or "None"
        conn.close()
        return DBInfo(connected=True, version=ver, db_name=db_name, connection_id=conn_id)
    except Exception as e:
        return DBInfo(error=str(e))


# ── Static Asset Loader (offline-friendly with online fallback) ──────────
# - First tries local file next to the script (or PyInstaller _MEIPASS)
# - Falls back to CDN download (cached in-memory and saved to disk if possible)
# - Returns a graceful JS stub when both fail, so the UI doesn't crash silently.

_ASSET_CACHE = {}  # filename -> bytes
_ASSET_SOURCES = {
    'mermaid.min.js': 'https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.min.js',
}
_ASSET_WHITELIST = set(_ASSET_SOURCES.keys())


def _assets_dir() -> str:
    """Return the directory to look for bundled assets.

    Supports both regular execution (next to the .py file) and PyInstaller
    one-file builds (sys._MEIPASS extraction dir).
    """
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        return sys._MEIPASS  # PyInstaller
    try:
        return os.path.dirname(os.path.abspath(__file__))
    except NameError:
        return os.getcwd()


def _try_load_asset(filename: str, allow_network: bool = True) -> bytes:
    """Load a whitelisted asset by name.

    Lookup order: in-memory cache -> local file -> CDN download.
    Returns bytes or None if all sources fail.
    """
    if filename not in _ASSET_WHITELIST:
        return None
    if filename in _ASSET_CACHE:
        return _ASSET_CACHE[filename]

    # 1) Local file
    local_path = os.path.join(_assets_dir(), filename)
    if os.path.isfile(local_path):
        try:
            with open(local_path, 'rb') as f:
                data = f.read()
            _ASSET_CACHE[filename] = data
            return data
        except Exception:
            pass

    # 2) CDN fallback
    if allow_network:
        url = _ASSET_SOURCES.get(filename)
        if url:
            try:
                import urllib.request
                req = urllib.request.Request(url, headers={'User-Agent': 'mysql-sqlparser/1.0'})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = resp.read()
                _ASSET_CACHE[filename] = data
                # Best-effort save to disk for future runs (offline reuse)
                try:
                    with open(local_path, 'wb') as f:
                        f.write(data)
                except Exception:
                    pass
                return data
            except Exception:
                pass

    return None


def _asset_missing_stub(filename: str) -> bytes:
    """Return a graceful JS stub when an asset can't be loaded."""
    msg = (
        f"[{filename}] not found locally and CDN unreachable. "
        f"Place '{filename}' next to mysql_sqlparser.py for offline use."
    )
    js = (
        f"console.warn({json.dumps(msg)});\n"
        "window.mermaid = window.mermaid || {\n"
        "  initialize: function(){},\n"
        f"  render: function(){{ throw new Error({json.dumps(msg)}); }}\n"
        "};\n"
    )
    return js.encode('utf-8')


def preload_assets(verbose: bool = True):
    """Best-effort preload at startup so the first request is fast."""
    for name in _ASSET_WHITELIST:
        local = os.path.join(_assets_dir(), name)
        local_exists = os.path.isfile(local)
        data = _try_load_asset(name, allow_network=True)
        if not verbose:
            continue
        if data is None:
            print(f"  [asset] [!] {name}: NOT available (local missing & CDN unreachable). "
                  f"Place file at: {local}")
        elif local_exists:
            print(f"  [asset] [OK] {name}: loaded from local file ({len(data):,} bytes)")
        else:
            print(f"  [asset] [OK] {name}: downloaded from CDN and cached ({len(data):,} bytes)")


def _userdata_dir() -> str:
    """Return a writable directory for user data (profiles, etc).

    Differs from _assets_dir() in that PyInstaller _MEIPASS is READ-ONLY
    (cleared after process exit), so we write next to the executable instead.
    """
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    try:
        return os.path.dirname(os.path.abspath(__file__))
    except NameError:
        return os.getcwd()


# ── Connection Profile Storage ───────────────────────────────────────────
# Saved at {userdata_dir}/connection_profiles.json. Passwords prefixed with
# "base64:" are decoded; plaintext also accepted. This is obfuscation only,
# NOT encryption — the file should have appropriate filesystem permissions.

_PROFILES_FILE = 'connection_profiles.json'
_PROFILES_NOTE = (
    "연결 프로파일 파일. UI에서 저장/불러오기 가능하며, 직접 편집해도 됩니다. "
    "password 값이 'base64:'로 시작하면 base64로 디코딩됩니다 (난독화이며 암호화 아님). "
    "평문 비밀번호도 허용됩니다. 비밀번호를 저장하지 않으려면 password 값을 빈 문자열로 두세요."
)


def _profiles_path() -> str:
    """Default profiles file path (alongside the script / executable)."""
    return os.path.join(_userdata_dir(), _PROFILES_FILE)


def _resolve_profiles_path(custom_path) -> str:
    """Resolve user-supplied path or fall back to the default location.

    Custom paths are normalized; relative paths resolve against the user data
    directory so 'my.json' Just Works without the user having to type the full
    path. Empty / None returns the default.
    """
    if not custom_path or not str(custom_path).strip():
        return _profiles_path()
    p = str(custom_path).strip()
    # Strip surrounding quotes a user might have copy-pasted
    if (p.startswith('"') and p.endswith('"')) or (p.startswith("'") and p.endswith("'")):
        p = p[1:-1].strip()
    if not p:
        return _profiles_path()
    if not os.path.isabs(p):
        p = os.path.join(_userdata_dir(), p)
    return os.path.normpath(p)


def _validate_profiles_path(path: str) -> tuple:
    """Return (ok, error_message). Enforces .json extension and writable parent dir."""
    if not path:
        return False, "경로가 비어 있습니다."
    if not path.lower().endswith('.json'):
        return False, "경로는 .json 파일이어야 합니다."
    parent = os.path.dirname(path) or '.'
    if not os.path.isdir(parent):
        return False, f"상위 폴더가 존재하지 않습니다: {parent}"
    return True, None


def _encode_password(pw: str) -> str:
    if not pw:
        return ""
    import base64
    return 'base64:' + base64.b64encode(pw.encode('utf-8')).decode('ascii')


def _decode_password(stored) -> str:
    if not stored:
        return ""
    s = str(stored)
    if s.startswith('base64:'):
        import base64
        try:
            return base64.b64decode(s[7:].encode('ascii')).decode('utf-8')
        except Exception:
            return s  # fallback: treat as plain text
    return s


def _read_profiles_doc(path=None) -> dict:
    """Read the raw profiles JSON document, returning {} if missing/invalid."""
    path = path or _profiles_path()
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            doc = json.load(f)
        if isinstance(doc, list):
            return {'profiles': doc}
        if isinstance(doc, dict):
            return doc
    except Exception:
        pass
    return {}


def load_profiles(path=None) -> list:
    """Return a list of normalized profile dicts (passwords decoded).

    `path` may be a custom path; falls back to the default location.
    """
    resolved = _resolve_profiles_path(path)
    doc = _read_profiles_doc(resolved)
    profiles = doc.get('profiles', []) if isinstance(doc, dict) else []
    result = []
    for p in profiles:
        if not isinstance(p, dict) or not p.get('name'):
            continue
        try:
            port = int(p.get('port') or 3306)
        except (TypeError, ValueError):
            port = 3306
        result.append({
            'name': str(p.get('name')),
            'host': str(p.get('host') or 'localhost'),
            'port': port,
            'database': str(p.get('database') or ''),
            'user': str(p.get('user') or 'root'),
            'password': _decode_password(p.get('password')),
        })
    return result


def save_profile(profile: dict, path=None) -> dict:
    """Insert or replace a profile by name in the JSON at `path` (or default)."""
    name = (profile.get('name') or '').strip()
    if not name:
        return {'status': 'error', 'error': '프로파일 이름이 필요합니다.'}

    resolved = _resolve_profiles_path(path)
    ok, err = _validate_profiles_path(resolved)
    if not ok:
        return {'status': 'error', 'error': err}

    doc = _read_profiles_doc(resolved)
    existing = doc.get('profiles', []) if isinstance(doc.get('profiles'), list) else []

    try:
        port = int(profile.get('port') or 3306)
    except (TypeError, ValueError):
        port = 3306

    new_entry = {
        'name': name,
        'host': str(profile.get('host') or 'localhost'),
        'port': port,
        'database': str(profile.get('database') or ''),
        'user': str(profile.get('user') or 'root'),
        'password': _encode_password(str(profile.get('password') or '')),
    }

    replaced = False
    out = []
    for p in existing:
        if isinstance(p, dict) and p.get('name') == name:
            out.append(new_entry)
            replaced = True
        else:
            out.append(p)
    if not replaced:
        out.append(new_entry)

    doc_out = {'_note': _PROFILES_NOTE, 'profiles': out}
    try:
        with open(resolved, 'w', encoding='utf-8') as f:
            json.dump(doc_out, f, indent=2, ensure_ascii=False)
        return {'status': 'ok', 'replaced': replaced, 'path': resolved}
    except Exception as e:
        return {'status': 'error', 'error': str(e)}


def delete_profile(name: str, path=None) -> dict:
    """Remove a profile by name from the JSON at `path` (or default)."""
    if not name:
        return {'status': 'error', 'error': 'name required'}
    resolved = _resolve_profiles_path(path)
    ok, err = _validate_profiles_path(resolved)
    if not ok:
        return {'status': 'error', 'error': err}

    doc = _read_profiles_doc(resolved)
    existing = doc.get('profiles', []) if isinstance(doc.get('profiles'), list) else []
    new_list = [p for p in existing if not (isinstance(p, dict) and p.get('name') == name)]
    removed = len(new_list) != len(existing)

    doc_out = {'_note': _PROFILES_NOTE, 'profiles': new_list}
    try:
        with open(resolved, 'w', encoding='utf-8') as f:
            json.dump(doc_out, f, indent=2, ensure_ascii=False)
        return {'status': 'ok', 'removed': removed, 'path': resolved}
    except Exception as e:
        return {'status': 'error', 'error': str(e)}


def import_profiles_json(json_text: str, target_path=None, mode: str = 'replace') -> dict:
    """Parse uploaded JSON text and write it to `target_path` (or default).

    mode='replace': overwrite the destination
    mode='merge':   merge profiles by name (uploaded entries take precedence)
    """
    if not json_text or not json_text.strip():
        return {'status': 'error', 'error': '비어 있는 파일입니다.'}
    try:
        doc = json.loads(json_text)
    except Exception as e:
        return {'status': 'error', 'error': f'JSON 파싱 실패: {e}'}

    if isinstance(doc, list):
        incoming = doc
    elif isinstance(doc, dict):
        incoming = doc.get('profiles', [])
    else:
        return {'status': 'error', 'error': 'JSON 형식이 올바르지 않습니다 (profiles 배열을 찾을 수 없음).'}

    if not isinstance(incoming, list):
        return {'status': 'error', 'error': 'profiles는 배열이어야 합니다.'}

    resolved = _resolve_profiles_path(target_path)
    ok, err = _validate_profiles_path(resolved)
    if not ok:
        return {'status': 'error', 'error': err}

    if mode == 'merge':
        current = _read_profiles_doc(resolved).get('profiles', []) or []
        by_name = {p.get('name'): p for p in current if isinstance(p, dict) and p.get('name')}
        for p in incoming:
            if isinstance(p, dict) and p.get('name'):
                by_name[p.get('name')] = p
        final_list = list(by_name.values())
    else:
        final_list = [p for p in incoming if isinstance(p, dict) and p.get('name')]

    doc_out = {'_note': _PROFILES_NOTE, 'profiles': final_list}
    try:
        with open(resolved, 'w', encoding='utf-8') as f:
            json.dump(doc_out, f, indent=2, ensure_ascii=False)
        return {'status': 'ok', 'imported': len(final_list), 'mode': mode, 'path': resolved}
    except Exception as e:
        return {'status': 'error', 'error': str(e)}


# ── AI Profile Storage ───────────────────────────────────────────────────
# Same shape as connection profiles, but for AI provider settings (API keys,
# gateway credentials, system instructions, ...). Sensitive fields (api_key,
# client_secret) are base64-obfuscated on disk via _encode_password — same
# helper used for DB passwords.

_AI_PROFILES_FILE = 'ai_profiles.json'
_AI_PROFILES_NOTE = (
    "AI 프로파일 파일. UI에서 저장/불러오기 가능하며, 직접 편집해도 됩니다. "
    "api_key / client_secret 값이 'base64:'로 시작하면 base64로 디코딩됩니다 (난독화이며 암호화 아님). "
    "평문도 허용됩니다. 비밀 값을 저장하지 않으려면 해당 필드를 빈 문자열로 두세요."
)

# Fields that are sensitive — they are encoded with base64: prefix on disk.
_AI_SENSITIVE_FIELDS = ('api_key', 'client_secret')

# Non-sensitive AI profile fields (their values are written/read as-is).
_AI_PLAIN_FIELDS = (
    'provider', 'model', 'base_url', 'instruction',
    'gateway_url', 'client_id', 'agent_id', 'agent_code', 'user_id',
)


def _ai_profiles_path() -> str:
    """Default AI profiles file path (alongside the script / executable)."""
    return os.path.join(_userdata_dir(), _AI_PROFILES_FILE)


def _resolve_ai_profiles_path(custom_path) -> str:
    """Resolve user-supplied AI profile path; same conventions as connection profiles."""
    if not custom_path or not str(custom_path).strip():
        return _ai_profiles_path()
    p = str(custom_path).strip()
    if (p.startswith('"') and p.endswith('"')) or (p.startswith("'") and p.endswith("'")):
        p = p[1:-1].strip()
    if not p:
        return _ai_profiles_path()
    if not os.path.isabs(p):
        p = os.path.join(_userdata_dir(), p)
    return os.path.normpath(p)


def _read_ai_profiles_doc(path=None) -> dict:
    path = path or _ai_profiles_path()
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            doc = json.load(f)
        if isinstance(doc, list):
            return {'ai_profiles': doc}
        if isinstance(doc, dict):
            return doc
    except Exception:
        pass
    return {}


def _normalize_ai_profile_for_client(p: dict) -> dict:
    """Decode sensitive fields and return a clean dict for the UI."""
    out = {'name': str(p.get('name') or '')}
    for f in _AI_PLAIN_FIELDS:
        out[f] = str(p.get(f) or '')
    for f in _AI_SENSITIVE_FIELDS:
        out[f] = _decode_password(p.get(f))
    return out


def load_ai_profiles(path=None) -> list:
    """Return list of AI profiles with sensitive fields decoded."""
    resolved = _resolve_ai_profiles_path(path)
    doc = _read_ai_profiles_doc(resolved)
    profiles = doc.get('ai_profiles', []) if isinstance(doc, dict) else []
    result = []
    for p in profiles:
        if not isinstance(p, dict) or not p.get('name'):
            continue
        result.append(_normalize_ai_profile_for_client(p))
    return result


def save_ai_profile(profile: dict, path=None) -> dict:
    name = (profile.get('name') or '').strip()
    if not name:
        return {'status': 'error', 'error': 'AI 프로파일 이름이 필요합니다.'}
    resolved = _resolve_ai_profiles_path(path)
    ok, err = _validate_profiles_path(resolved)
    if not ok:
        return {'status': 'error', 'error': err}

    doc = _read_ai_profiles_doc(resolved)
    existing = doc.get('ai_profiles', []) if isinstance(doc.get('ai_profiles'), list) else []

    new_entry = {'name': name}
    for f in _AI_PLAIN_FIELDS:
        new_entry[f] = str(profile.get(f) or '')
    for f in _AI_SENSITIVE_FIELDS:
        new_entry[f] = _encode_password(str(profile.get(f) or ''))

    replaced = False
    out = []
    for p in existing:
        if isinstance(p, dict) and p.get('name') == name:
            out.append(new_entry)
            replaced = True
        else:
            out.append(p)
    if not replaced:
        out.append(new_entry)

    doc_out = {'_note': _AI_PROFILES_NOTE, 'ai_profiles': out}
    try:
        with open(resolved, 'w', encoding='utf-8') as f:
            json.dump(doc_out, f, indent=2, ensure_ascii=False)
        return {'status': 'ok', 'replaced': replaced, 'path': resolved}
    except Exception as e:
        return {'status': 'error', 'error': str(e)}


def delete_ai_profile(name: str, path=None) -> dict:
    if not name:
        return {'status': 'error', 'error': 'name required'}
    resolved = _resolve_ai_profiles_path(path)
    ok, err = _validate_profiles_path(resolved)
    if not ok:
        return {'status': 'error', 'error': err}

    doc = _read_ai_profiles_doc(resolved)
    existing = doc.get('ai_profiles', []) if isinstance(doc.get('ai_profiles'), list) else []
    new_list = [p for p in existing if not (isinstance(p, dict) and p.get('name') == name)]
    removed = len(new_list) != len(existing)

    doc_out = {'_note': _AI_PROFILES_NOTE, 'ai_profiles': new_list}
    try:
        with open(resolved, 'w', encoding='utf-8') as f:
            json.dump(doc_out, f, indent=2, ensure_ascii=False)
        return {'status': 'ok', 'removed': removed, 'path': resolved}
    except Exception as e:
        return {'status': 'error', 'error': str(e)}


def import_ai_profiles_json(json_text: str, target_path=None, mode: str = 'replace') -> dict:
    """Same import semantics as connection profiles but for AI ones."""
    if not json_text or not json_text.strip():
        return {'status': 'error', 'error': '비어 있는 파일입니다.'}
    try:
        doc = json.loads(json_text)
    except Exception as e:
        return {'status': 'error', 'error': f'JSON 파싱 실패: {e}'}

    if isinstance(doc, list):
        incoming = doc
    elif isinstance(doc, dict):
        # Accept either ai_profiles or profiles key (for forgiving copy-paste)
        incoming = doc.get('ai_profiles') or doc.get('profiles') or []
    else:
        return {'status': 'error', 'error': "JSON 형식이 올바르지 않습니다 (ai_profiles 배열을 찾을 수 없음)."}

    if not isinstance(incoming, list):
        return {'status': 'error', 'error': 'ai_profiles는 배열이어야 합니다.'}

    resolved = _resolve_ai_profiles_path(target_path)
    ok, err = _validate_profiles_path(resolved)
    if not ok:
        return {'status': 'error', 'error': err}

    if mode == 'merge':
        current = _read_ai_profiles_doc(resolved).get('ai_profiles', []) or []
        by_name = {p.get('name'): p for p in current if isinstance(p, dict) and p.get('name')}
        for p in incoming:
            if isinstance(p, dict) and p.get('name'):
                by_name[p.get('name')] = p
        final_list = list(by_name.values())
    else:
        final_list = [p for p in incoming if isinstance(p, dict) and p.get('name')]

    doc_out = {'_note': _AI_PROFILES_NOTE, 'ai_profiles': final_list}
    try:
        with open(resolved, 'w', encoding='utf-8') as f:
            json.dump(doc_out, f, indent=2, ensure_ascii=False)
        return {'status': 'ok', 'imported': len(final_list), 'mode': mode, 'path': resolved}
    except Exception as e:
        return {'status': 'error', 'error': str(e)}


# --- FRONTEND TEMPLATE ---
HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>MySQL Performance Tuning Helper</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Fira+Code:wght@400;500&family=Inter:wght@300;400;500;600;700&display=swap" rel="stylesheet">
  <script src="/assets/mermaid.min.js"></script>
  <style>
    :root {
      --bg: #0d1117;
      --surface: #161b22;
      --surface-overlay: #21262d;
      --border: #30363d;
      --border-focus: #58a6ff;
      --text: #c9d1d9;
      --text-muted: #8b949e;
      --accent: #1f6feb;
      --accent-hover: #388bfd;
      --accent-text: #58a6ff;
      --success: #2ea44f;
      --success-hover: #3fb950;
      --warning: #d29922;
      --danger: #da3637;
      --font: 'Inter', -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      --font-mono: 'Fira Code', 'Courier New', Courier, monospace;
    }

    * {
      box-sizing: border-box;
      margin: 0;
      padding: 0;
    }

    body {
      background-color: var(--bg);
      color: var(--text);
      font-family: var(--font);
      line-height: 1.5;
      overflow-x: hidden;
    }

    .app-container {
      display: flex;
      min-height: 100vh;
      transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
    }

    /* --- Sidebar Styles --- */
    .sidebar {
      width: 320px;
      background-color: var(--surface);
      border-right: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      flex-shrink: 0;
      transition: margin-left 0.3s cubic-bezier(0.4, 0, 0.2, 1);
    }

    .sidebar.collapsed {
      margin-left: -320px;
    }

    .sidebar-header {
      padding: 20px;
      border-bottom: 1px solid var(--border);
      display: flex;
      align-items: center;
      gap: 12px;
    }

    .logo-badge {
      background: linear-gradient(135deg, #00758f, #f29111);
      width: 36px;
      height: 36px;
      border-radius: 8px;
      display: flex;
      align-items: center;
      justify-content: center;
      font-weight: bold;
      color: white;
      font-size: 14px;
      box-shadow: 0 4px 12px rgba(0, 117, 143, 0.3);
    }

    .sidebar-title {
      font-size: 16px;
      font-weight: 600;
      background: linear-gradient(120deg, #c9d1d9, #8b949e);
      -webkit-background-clip: text;
      -webkit-text-fill-color: transparent;
    }

    .settings-panes-wrapper {
      flex: 1;
      overflow-y: auto;
      padding: 20px;
    }

    .settings-pane {
      display: flex;
      flex-direction: column;
      gap: 16px;
    }

    .form-group {
      display: flex;
      flex-direction: column;
      gap: 6px;
    }

    .form-group label {
      font-size: 12px;
      font-weight: 500;
      color: var(--text-muted);
    }

    .form-row {
      display: flex;
      gap: 12px;
    }

    input, select, textarea {
      background-color: var(--bg);
      border: 1px solid var(--border);
      border-radius: 6px;
      color: var(--text);
      font-family: var(--font);
      font-size: 14px;
      padding: 8px 12px;
      width: 100%;
      transition: border-color 0.2s, box-shadow 0.2s;
    }

    input:focus, select:focus, textarea:focus {
      border-color: var(--border-focus);
      box-shadow: 0 0 0 3px rgba(88, 166, 255, 0.15);
      outline: none;
    }

    .btn-primary {
      background-color: var(--accent);
      border: 1px solid rgba(240, 246, 252, 0.1);
      border-radius: 6px;
      color: white;
      cursor: pointer;
      font-family: var(--font);
      font-size: 13px;
      font-weight: 500;
      padding: 8px 16px;
      transition: background-color 0.2s;
    }

    .btn-primary:hover {
      background-color: var(--accent-hover);
    }

    .btn-secondary {
      background-color: var(--surface-overlay);
      border: 1px solid var(--border);
      border-radius: 6px;
      color: var(--text);
      cursor: pointer;
      font-family: var(--font);
      font-size: 13px;
      font-weight: 500;
      padding: 8px 16px;
      transition: background-color 0.2s, border-color 0.2s;
    }

    .btn-secondary:hover {
      background-color: var(--border);
      border-color: var(--text-muted);
    }

    .btn-danger {
      background-color: var(--danger);
      border: 1px solid rgba(240, 246, 252, 0.1);
      border-radius: 6px;
      color: white;
      cursor: pointer;
      font-family: var(--font);
      font-size: 13px;
      font-weight: 500;
      padding: 8px 16px;
      transition: background-color 0.2s;
    }

    .connection-status-card {
      background-color: rgba(48, 54, 61, 0.2);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }

    .status-indicator {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 12px;
      font-weight: 500;
    }

    .dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background-color: var(--danger);
    }

    .dot.connected {
      background-color: var(--success);
      box-shadow: 0 0 8px var(--success);
    }

    /* --- Main Workspace --- */
    .workspace {
      flex: 1;
      display: flex;
      flex-direction: column;
      min-width: 0;
    }

    .workspace-header {
      background-color: var(--surface);
      border-bottom: 1px solid var(--border);
      padding: 12px 24px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      height: 60px;
    }

    .toggle-sidebar-btn {
      background: none;
      border: none;
      color: var(--text-muted);
      cursor: pointer;
      font-size: 20px;
      display: flex;
      align-items: center;
      justify-content: center;
      transition: color 0.2s;
    }

    .toggle-sidebar-btn:hover {
      color: var(--text);
    }

    .workspace-content {
      flex: 1;
      padding: 24px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 20px;
    }

    /* --- SQL Editor --- */
    .editor-card {
      background-color: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      display: flex;
      flex-direction: column;
      overflow: hidden;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
    }

    .card-header {
      background-color: rgba(48, 54, 61, 0.15);
      border-bottom: 1px solid var(--border);
      padding: 12px 20px;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }

    .card-title {
      font-size: 14px;
      font-weight: 600;
      color: var(--text);
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .editor-textarea {
      background-color: #090d13;
      border: none;
      border-radius: 0;
      color: #e6edf3;
      font-family: var(--font-mono);
      font-size: 14px;
      padding: 16px;
      min-height: 180px;
      resize: vertical;
      line-height: 1.6;
    }

    .editor-textarea:focus {
      box-shadow: none;
    }

    .editor-actions {
      background-color: var(--surface);
      border-top: 1px solid var(--border);
      padding: 10px 20px;
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }

    /* --- Sub-tabs inside Bind Variables Card --- */
    .bind-tabs {
      display: flex;
      border-bottom: 1px solid var(--border);
      margin-bottom: 12px;
      gap: 4px;
    }

    .bind-tab-btn {
      background: transparent;
      border: none;
      border-bottom: 2px solid transparent;
      color: var(--text-muted);
      cursor: pointer;
      font-family: var(--font);
      font-size: 11px;
      font-weight: 500;
      padding: 6px 12px;
      transition: all 0.2s;
    }

    .bind-tab-btn.active {
      color: var(--accent-text);
      border-bottom-color: var(--accent);
    }

    /* --- Bind Variables Form --- */
    .bind-card {
      background-color: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 16px;
    }

    .bind-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
      gap: 12px;
    }

    .bind-item {
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 8px 12px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }

    .bind-item-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
    }

    .bind-name {
      font-family: var(--font-mono);
      font-size: 12px;
      font-weight: 600;
      color: var(--accent-text);
    }

    .bind-type-select {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 4px;
      color: var(--text-muted);
      font-size: 10px;
      padding: 2px 4px;
      width: auto;
    }

    .bind-input {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 4px;
      color: var(--text);
      font-size: 12px;
      padding: 4px 8px;
    }

    /* --- Navigation Tabs --- */
    .tabs-nav {
      display: flex;
      border-bottom: 1px solid var(--border);
      gap: 8px;
      margin-top: 10px;
    }

    .tab-item {
      padding: 10px 16px;
      font-size: 13px;
      font-weight: 500;
      color: var(--text-muted);
      cursor: pointer;
      border-bottom: 2px solid transparent;
      transition: all 0.2s;
    }

    .tab-item:hover {
      color: var(--text);
      border-bottom-color: var(--border);
    }

    .tab-item.active {
      color: var(--accent-text);
      border-bottom-color: var(--accent);
      font-weight: 600;
    }

    .tab-pane {
      display: none;
    }

    .tab-pane.active {
      display: block;
    }

    /* --- Result Rendering Panels --- */
    .result-panel {
      background-color: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      overflow: hidden;
      margin-top: 10px;
    }

    .panel-header {
      background-color: rgba(48, 54, 61, 0.15);
      border-bottom: 1px solid var(--border);
      padding: 12px 20px;
    }

    .panel-title {
      font-size: 13px;
      font-weight: 600;
      color: var(--text);
    }

    .table-scroll {
      overflow-x: auto;
      max-height: 480px;
      overflow-y: auto;
    }

    .query-result-table {
      border-collapse: collapse;
      font-size: 13px;
      text-align: left;
      width: 100%;
    }

    .query-result-table th {
      background-color: var(--surface);
      border-bottom: 2px solid var(--border);
      color: var(--text-muted);
      font-weight: 600;
      padding: 12px 16px;
      position: sticky;
      top: 0;
      z-index: 10;
    }

    .query-result-table td {
      border-bottom: 1px solid var(--border);
      padding: 10px 16px;
      white-space: nowrap;
    }

    .query-result-table tbody tr:hover {
      background-color: rgba(48, 54, 61, 0.2);
    }

    .sql-block {
      background-color: #090d13;
      border-radius: 6px;
      color: #e6edf3;
      font-family: var(--font-mono);
      font-size: 13px;
      padding: 16px;
      white-space: pre-wrap;
      word-break: break-all;
      overflow-x: auto;
      line-height: 1.6;
    }

    .no-result {
      background-color: var(--surface);
      border: 1px dashed var(--border);
      border-radius: 8px;
      color: var(--text-muted);
      font-size: 13px;
      padding: 30px;
      text-align: center;
      margin-top: 10px;
    }

    .error-bar {
      background-color: rgba(218, 54, 55, 0.15);
      border: 1px solid rgba(218, 54, 55, 0.3);
      border-radius: 6px;
      color: #ff7b72;
      font-size: 13px;
      margin-top: 10px;
      padding: 12px 16px;
      word-break: break-all;
    }

    .mono {
      font-family: var(--font-mono) !important;
    }

    /* --- Spinner --- */
    .spinner {
      border: 2px solid rgba(56, 139, 253, 0.1);
      border-left-color: var(--accent-hover);
      border-radius: 50%;
      width: 16px;
      height: 16px;
      animation: spin 0.8s linear infinite;
    }

    @keyframes spin {
      to { transform: rotate(360deg); }
    }

    .mini-tabs {
      display: flex;
      gap: 6px;
      background: var(--bg);
      padding: 3px;
      border-radius: 6px;
      border: 1px solid var(--border);
      margin-bottom: 12px;
    }

    .mini-tab {
      flex: 1;
      background: transparent;
      border: none;
      border-radius: 4px;
      color: var(--text-muted);
      cursor: pointer;
      font-family: var(--font);
      font-size: 11px;
      font-weight: 500;
      padding: 6px;
      text-align: center;
      transition: all 0.2s;
    }

    .mini-tab.active {
      background: var(--surface-overlay);
      color: var(--accent-text);
      font-weight: 600;
    }

    /* Explain Badge highlight */
    .badge {
      display: inline-block;
      padding: 2px 6px;
      border-radius: 4px;
      font-size: 10px;
      font-weight: bold;
      color: white;
    }
    .badge-all {
      background-color: var(--danger);
      box-shadow: 0 0 6px var(--danger);
    }
    .badge-index {
      background-color: var(--success);
    }
    .badge-ref {
      background-color: var(--accent);
    }

    /* AI Message Bubble styles */
    .ai-msg {
      display: flex;
      flex-direction: column;
      gap: 6px;
      background: var(--surface-overlay);
      border: 1px solid var(--border);
      border-radius: 12px 12px 12px 2px;
      padding: 12px 16px;
      align-self: flex-start;
      max-width: 85%;
      font-size: 13px;
    }
    .user-msg {
      display: flex;
      flex-direction: column;
      gap: 6px;
      background: rgba(31, 111, 235, 0.15);
      border: 1px solid rgba(31, 111, 235, 0.3);
      border-radius: 12px 12px 2px 12px;
      padding: 12px 16px;
      align-self: flex-end;
      max-width: 85%;
      font-size: 13px;
    }
  </style>
</head>
<body>

  <div class="app-container" id="app-wrapper">

    <!-- --- Sidebar --- -->
    <div class="sidebar" id="app-sidebar">
      <div class="sidebar-header">
        <div class="logo-badge">🐬</div>
        <div>
          <h1 class="sidebar-title">MySQL Helper</h1>
          <span style="font-size:10px; color:var(--text-muted);">Version 1.0 (pymysql)</span>
        </div>
      </div>

      <div class="settings-panes-wrapper">
        <div class="mini-tabs">
          <button type="button" class="mini-tab active" data-pane="pane-db">MySQL Conn</button>
          <button type="button" class="mini-tab" data-pane="pane-ai">AI Settings</button>
        </div>

        <!-- Connection Settings Pane -->
        <div class="settings-pane" id="pane-db">
          <div class="form-group">
            <label for="profile-path-input">📂 프로파일 저장 경로 (.json)</label>
            <div style="display: flex; gap: 4px; align-items: stretch;">
              <input type="text" id="profile-path-input" placeholder="기본 위치 사용 시 비워두기"
                     class="mono" style="flex: 1; margin-bottom: 0; font-family: var(--font-mono); font-size: 11px;">
              <button type="button" id="btn-profile-path-default" class="btn-secondary"
                      style="padding: 4px 8px; font-size: 11px; white-space: nowrap;"
                      title="기본 위치로 되돌리기">↺ 기본</button>
            </div>
            <div style="font-size: 10px; color: var(--text-muted); margin-top: 4px; word-break: break-all;">
              현재 사용 중: <span id="profile-path" class="mono" style="font-family: var(--font-mono);">-</span>
              <span id="profile-path-status" style="margin-left:6px;"></span>
            </div>
          </div>

          <div class="form-group">
            <label for="profile-select">📁 저장된 프로파일</label>
            <div style="display: flex; gap: 4px; align-items: stretch;">
              <select id="profile-select" style="flex: 1; margin-bottom: 0;">
                <option value="">-- 선택 또는 신규 입력 --</option>
              </select>
              <button type="button" id="btn-profile-delete" class="btn-secondary" style="padding: 4px 8px; font-size: 13px;" title="선택한 프로파일 삭제" disabled>🗑️</button>
              <button type="button" id="btn-profile-reload" class="btn-secondary" style="padding: 4px 8px; font-size: 13px;" title="현재 경로에서 다시 불러오기">🔄</button>
            </div>
            <div style="display:flex; gap:4px; margin-top:6px;">
              <button type="button" id="btn-profile-import" class="btn-secondary"
                      style="flex:1; padding: 4px 8px; font-size: 11px;"
                      title="다른 .json 파일을 업로드해서 현재 경로에 적용">📥 파일에서 불러오기</button>
              <button type="button" id="btn-profile-export" class="btn-secondary"
                      style="flex:1; padding: 4px 8px; font-size: 11px;"
                      title="현재 경로의 JSON을 브라우저로 다운로드">📤 내보내기</button>
              <input type="file" id="profile-import-input" accept=".json,application/json" style="display:none;">
            </div>
          </div>

          <div class="form-group">
            <label for="profile-name">프로파일 이름</label>
            <div style="display: flex; gap: 4px; align-items: stretch;">
              <input type="text" id="profile-name" placeholder="예: prod-mysql, dev-local" style="flex: 1; margin-bottom: 0;">
              <button type="button" id="btn-profile-save" class="btn-secondary" style="padding: 4px 12px; font-size: 12px; white-space: nowrap;" title="아래 접속 정보를 이 이름으로 저장">💾 저장</button>
            </div>
          </div>

          <div class="form-group">
            <label for="db-host">Host Name / IP</label>
            <input type="text" id="db-host" value="localhost">
          </div>

          <div class="form-row">
            <div class="form-group" style="flex:1;">
              <label for="db-port">Port</label>
              <input type="number" id="db-port" value="3306">
            </div>
            <div class="form-group" style="flex:2;">
              <label for="db-schema">Database (Schema)</label>
              <input type="text" id="db-schema" placeholder="예: world">
            </div>
          </div>

          <div class="form-group">
            <label for="db-user">User Name</label>
            <input type="text" id="db-user" value="root">
          </div>

          <div class="form-group">
            <label for="db-password">Password</label>
            <input type="password" id="db-password" placeholder="••••••">
          </div>

          <button type="button" id="btn-test-conn" class="btn-secondary">Test Connection</button>

          <div class="connection-status-card">
            <div class="status-indicator">
              <span class="dot" id="conn-dot"></span>
              <span id="conn-text">Disconnected</span>
            </div>
            <div id="conn-details" style="font-size:11px; color:var(--text-muted); word-break:break-all;"></div>
          </div>
        </div>

        <!-- AI Settings Pane -->
        <div class="settings-pane" id="pane-ai" style="display:none;">
          <!-- AI Profile Storage -->
          <div class="form-group">
            <label for="ai-profile-path-input">📂 AI 프로파일 저장 경로 (.json)</label>
            <div style="display: flex; gap: 4px; align-items: stretch;">
              <input type="text" id="ai-profile-path-input" placeholder="기본 위치 사용 시 비워두기"
                     class="mono" style="flex: 1; margin-bottom: 0; font-family: var(--font-mono); font-size: 11px;">
              <button type="button" id="btn-ai-profile-path-default" class="btn-secondary"
                      style="padding: 4px 8px; font-size: 11px; white-space: nowrap;"
                      title="기본 위치로 되돌리기">↺ 기본</button>
            </div>
            <div style="font-size: 10px; color: var(--text-muted); margin-top: 4px; word-break: break-all;">
              현재 사용 중: <span id="ai-profile-path" class="mono" style="font-family: var(--font-mono);">-</span>
              <span id="ai-profile-path-status" style="margin-left:6px;"></span>
            </div>
          </div>

          <div class="form-group">
            <label for="ai-profile-select">📁 저장된 AI 프로파일</label>
            <div style="display: flex; gap: 4px; align-items: stretch;">
              <select id="ai-profile-select" style="flex: 1; margin-bottom: 0;">
                <option value="">-- 선택 또는 신규 입력 --</option>
              </select>
              <button type="button" id="btn-ai-profile-delete" class="btn-secondary" style="padding: 4px 8px; font-size: 13px;" title="선택한 AI 프로파일 삭제" disabled>🗑️</button>
              <button type="button" id="btn-ai-profile-reload" class="btn-secondary" style="padding: 4px 8px; font-size: 13px;" title="현재 경로에서 다시 불러오기">🔄</button>
            </div>
            <div style="display:flex; gap:4px; margin-top:6px;">
              <button type="button" id="btn-ai-profile-import" class="btn-secondary"
                      style="flex:1; padding: 4px 8px; font-size: 11px;"
                      title="다른 .json 파일을 업로드해서 현재 경로에 적용">📥 파일에서 불러오기</button>
              <button type="button" id="btn-ai-profile-export" class="btn-secondary"
                      style="flex:1; padding: 4px 8px; font-size: 11px;"
                      title="현재 경로의 JSON을 브라우저로 다운로드">📤 내보내기</button>
              <input type="file" id="ai-profile-import-input" accept=".json,application/json" style="display:none;">
            </div>
          </div>

          <div class="form-group">
            <label for="ai-profile-name">AI 프로파일 이름</label>
            <div style="display: flex; gap: 4px; align-items: stretch;">
              <input type="text" id="ai-profile-name" placeholder="예: personal-gemini, work-gateway" style="flex: 1; margin-bottom: 0;">
              <button type="button" id="btn-ai-profile-save" class="btn-secondary" style="padding: 4px 12px; font-size: 12px; white-space: nowrap;" title="아래 AI 설정을 이 이름으로 저장">💾 저장</button>
            </div>
          </div>

          <hr style="border:none; border-top:1px solid var(--border); margin: 8px 0;">

          <div class="form-group">
            <label for="ai-provider">AI Provider</label>
            <select id="ai-provider">
              <option value="gemini" selected>Google Gemini</option>
              <option value="openai">OpenAI (ChatGPT)</option>
              <option value="anthropic">Anthropic (Claude)</option>
              <option value="custom">Custom Endpoint (Ollama / Local)</option>
              <option value="gateway">Internal AI Gateway</option>
            </select>
          </div>
          <div class="form-group" id="ai-model-group">
            <label for="ai-model">Model Name</label>
            <input type="text" id="ai-model" value="gemini-2.5-flash" list="ai-model-suggestions" placeholder="gemini-2.5-flash">
            <datalist id="ai-model-suggestions">
              <option value="gemini-2.5-flash"></option>
              <option value="gemini-2.5-pro"></option>
              <option value="gemini-1.5-flash"></option>
              <option value="gemini-1.5-pro"></option>
            </datalist>
          </div>
          <div class="form-group" id="ai-key-group">
            <label for="ai-key">API Key</label>
            <input type="password" id="ai-key" placeholder="Enter Gemini API Key">
          </div>
          <div class="form-group" id="ai-base-url-group" style="display:none;">
            <label for="ai-base-url">Base URL</label>
            <input type="text" id="ai-base-url" value="http://localhost:11434/v1" placeholder="e.g. http://localhost:11434/v1">
          </div>
          <div id="ai-gateway-fields" style="display:none;">
            <div class="form-group">
              <label for="ai-gateway-url">Gateway URL</label>
              <input type="text" id="ai-gateway-url" placeholder="e.g. https://gateway.company.com">
            </div>
            <div class="form-group">
              <label for="ai-client-id">Client ID</label>
              <input type="text" id="ai-client-id" placeholder="usr-...">
            </div>
            <div class="form-group">
              <label for="ai-client-secret">Client Secret</label>
              <input type="password" id="ai-client-secret" placeholder="Enter Client Secret">
            </div>
            <div class="form-group">
              <label for="ai-agent-id">Agent ID</label>
              <input type="text" id="ai-agent-id" placeholder="UUID">
            </div>
            <div class="form-group">
              <label for="ai-agent-code">Agent Code</label>
              <input type="text" id="ai-agent-code" placeholder="custom_...">
            </div>
            <div class="form-group">
              <label for="ai-user-id">User ID (사원번호 등)</label>
              <input type="text" id="ai-user-id" placeholder="optional identifier">
            </div>
          </div>
          <div class="form-group">
            <label for="ai-instruction">System Instruction (Tuning Guide)</label>
            <textarea id="ai-instruction" rows="6" style="font-size: 11px;" placeholder="비워두면 기본 페르소나 자동 적용 (MySQL DBA · ERD 모드 시엔 아키텍트 자동 전환).&#10;입력 시 → 기본 지침을 완전히 대체 (추가가 아닌 덮어쓰기).&#10;Gateway 모드 → 빈 값이면 agent 내장 지침 사용, 입력 시 그 값으로 덮어쓰기."></textarea>
            <div id="ai-instruction-hint" style="font-size: 10px; color: var(--text-muted); margin-top: 4px; line-height: 1.4;">
              <span id="ai-instruction-hint-text">💡 비워두면 기본 페르소나(MySQL DBA)가 자동 적용됩니다. 입력 시 <strong>기본 지침을 완전히 대체</strong>합니다 (추가 아님).</span>
            </div>
          </div>

          <hr style="border:none; border-top:1px solid var(--border); margin: 8px 0;">

          <div class="form-group">
            <label for="ai-timeout">⏱ 응답 타임아웃 (초)</label>
            <input type="number" id="ai-timeout" min="10" max="300" value="90" step="10">
            <div style="font-size: 10px; color: var(--text-muted); margin-top: 4px;">
              AI 응답이 이 시간을 넘기면 자동으로 중단합니다. (10~300초, 기본 90초)
            </div>
          </div>

          <div class="form-group">
            <button type="button" id="btn-test-ai" class="btn-secondary" style="width: 100%;">🧪 Test AI 연결</button>
            <div class="connection-status-card" style="margin-top: 8px;">
              <div class="status-indicator">
                <span class="dot" id="ai-test-dot"></span>
                <span id="ai-test-text">미테스트</span>
              </div>
              <div id="ai-test-details" style="font-size:11px; color:var(--text-muted); word-break:break-all; margin-top:4px;"></div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- --- Main Workspace --- -->
    <div class="workspace">
      <div class="workspace-header">
        <button type="button" class="toggle-sidebar-btn" id="btn-toggle-sidebar" title="Toggle Sidebar">
          ☰
        </button>
        <div style="display: flex; gap: 8px;">
          <button type="button" class="btn-secondary" id="btn-hide-settings">Hide Settings</button>
        </div>
      </div>

      <div class="workspace-content">
        <form id="sql-form">
          <div class="editor-card">
            <div class="card-header">
              <span class="card-title">📝 SQL Query Editor</span>
            </div>
            <textarea class="editor-textarea" id="sql-input" placeholder="Type your MySQL query here... (e.g., select * from employees where id = :emp_id)"></textarea>
            
            <!-- Bind Variables Card -->
            <div class="bind-card" id="bind-variables-card" style="display:none; border-top:1px solid var(--border); border-radius:0;">
              <div class="bind-tabs">
                <button type="button" id="btn-bind-tab-grid" class="bind-tab-btn active">Grid View</button>
                <button type="button" id="btn-bind-tab-bulk" class="bind-tab-btn">Smart Bulk Paste (일괄 파싱)</button>
              </div>

              <!-- Grid View -->
              <div id="bind-view-grid">
                <div class="bind-grid" id="bind-inputs-grid"></div>
              </div>

              <!-- Smart Bulk Paste View -->
              <div id="bind-view-bulk" style="display:none;">
                <div class="form-group">
                  <textarea id="bind-bulk-textarea" rows="3" style="font-family: var(--font-mono); font-size:12px;" placeholder="MyBatis 로그나 변수 목록을 그대로 붙여넣으세요...&#10;예: Parameters: 100(Integer), 2000-01-01(String)"></textarea>
                </div>
              </div>
            </div>

            <div class="editor-actions">
              <button type="button" id="btn-parse" class="btn-primary">Parse SQL</button>
              <button type="button" id="btn-run" class="btn-primary" style="background-color: var(--success);" title="읽기 전용: SELECT / WITH / SET / SHOW / DESC / EXPLAIN / USE 만 실행 가능">Run SQL</button>
              <span title="이 도구는 읽기 전용입니다. DML(INSERT/UPDATE/DELETE) · DDL(CREATE/DROP/ALTER) 등은 차단됩니다."
                    style="display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; background: rgba(46,164,79,0.12); color: var(--success); border: 1px solid rgba(46,164,79,0.4); border-radius: 6px; font-size: 10px; font-weight: 600; white-space: nowrap;">
                🔒 Read-Only
              </span>
              <button type="button" id="btn-explain" class="btn-secondary">Explain</button>
              <button type="button" id="btn-explain-analyze" class="btn-secondary">Explain Analyze</button>
              <div style="display: inline-flex; align-items: center; gap: 6px; padding: 2px 8px; background: var(--surface-overlay); border: 1px solid var(--border); border-radius: 6px;">
                <label for="explain-format" style="font-size: 11px; font-weight: 500; color: var(--text-muted); white-space: nowrap;">포맷:</label>
                <select id="explain-format" style="width: auto; padding: 2px 6px; font-size: 11px; background: var(--bg); border: 1px solid var(--border); border-radius: 4px; color: var(--text); height: 24px; margin-bottom: 0;">
                  <option value="traditional" selected>Tabular (표)</option>
                  <option value="tree">Tree (트리)</option>
                  <option value="json">JSON</option>
                </select>
              </div>
              <button type="button" id="btn-erd" class="btn-secondary" style="color: var(--accent-text); border-color: rgba(31,111,235,.4);">📐 논리 ERD</button>
              <div style="display: inline-flex; align-items: center; gap: 6px; padding: 2px 8px; background: var(--surface-overlay); border: 1px solid var(--border); border-radius: 6px;">
                <label for="erd-threshold" style="font-size: 11px; font-weight: 500; color: var(--text-muted); white-space: nowrap;">Threshold:</label>
                <input type="range" id="erd-threshold" min="0" max="100" step="5" value="60" style="width: 90px; accent-color: var(--accent);">
                <span id="erd-threshold-val" style="font-size: 11px; color: var(--text); font-weight: 600; min-width: 22px; text-align: right;">60</span>
              </div>
              <div style="display: inline-flex; align-items: center; gap: 6px; padding: 2px 8px; background: var(--surface-overlay); border: 1px solid var(--border); border-radius: 6px;" title="각 테이블 박스에 컬럼 목록(PK/FK/UK)을 표시합니다.">
                <input type="checkbox" id="erd-show-attributes" style="accent-color: var(--accent); cursor: pointer;" checked>
                <label for="erd-show-attributes" style="font-size: 11px; font-weight: 500; color: var(--text-muted); white-space: nowrap; cursor: pointer; user-select: none;">컬럼 속성 표시</label>
              </div>
              <div style="display: inline-flex; align-items: center; gap: 6px; padding: 2px 8px; background: var(--surface-overlay); border: 1px solid var(--border); border-radius: 6px;" title="performance_schema에서 운영 쿼리 패턴을 분석합니다. 켜면 에디터 SQL은 무시됩니다.">
                <input type="checkbox" id="erd-digest-mode" style="accent-color: var(--accent); cursor: pointer;">
                <label for="erd-digest-mode" style="font-size: 11px; font-weight: 500; color: var(--text-muted); white-space: nowrap; cursor: pointer; user-select: none;">Digest 모드</label>
                <span id="erd-digest-topn-wrap" style="display:none; align-items:center; gap:4px; padding-left:6px; border-left:1px solid var(--border);">
                  <label for="erd-digest-topn" style="font-size: 11px; color: var(--text-muted); white-space: nowrap;">Top N:</label>
                  <input type="number" id="erd-digest-topn" min="1" max="1000" value="100" style="width: 56px; padding: 2px 4px; font-size: 11px; background: var(--bg); border: 1px solid var(--border); border-radius: 4px; color: var(--text); height: 22px;">
                </span>
              </div>
              <button type="button" id="btn-erd-csv" class="btn-secondary" style="color: var(--accent-text); border-color: rgba(31,111,235,.4);" title="Slow Query / TOP SQL CSV 파일을 업로드해 ERD를 생성합니다.">📂 Slow CSV</button>
              <input type="file" id="erd-csv-input" accept=".csv,text/csv" style="display:none;">
              <span id="erd-csv-name" style="display:none; font-size:11px; color:var(--text-muted); max-width:160px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;"></span>
              <button type="button" id="btn-session" class="btn-secondary">Process Monitor</button>
              <button type="button" id="btn-cancel" class="btn-danger" style="display:none;">Cancel</button>
              <button type="button" id="btn-clear" class="btn-secondary" style="margin-left:auto;">Clear</button>
            </div>
          </div>
        </form>

        <div class="tabs-nav">
          <div class="tab-item active" data-tab="tab-parse">Parse Result</div>
          <div class="tab-item" data-tab="tab-query">Query Result</div>
          <div class="tab-item" data-tab="tab-plan">Execution Plan</div>
          <div class="tab-item" data-tab="tab-erd">📐 Logical ERD</div>
          <div class="tab-item" data-tab="tab-topsql">🔥 Top SQL</div>
          <div class="tab-item" data-tab="tab-session">Process Monitor</div>
          <div class="tab-item" data-tab="tab-aichat" style="color: var(--accent-text); font-weight: bold;">💬 AI Chat</div>
        </div>

        <!-- Parse Result Tab -->
        <div id="tab-parse" class="tab-pane active">
          <div id="parse-container">
            <div class="no-result">No parsed SQL results yet. Click "Parse SQL".</div>
          </div>
        </div>

        <!-- Query Result Tab -->
        <div id="tab-query" class="tab-pane">
          <div id="query-container">
            <div class="no-result">No query executed yet. Click "Run SQL".</div>
          </div>
          <button type="button" id="btn-load-more" class="btn-secondary" style="display:none; width:100%; margin-top:1rem; padding: 12px; text-align:center;">Load More Rows (Next 50)</button>
        </div>

        <!-- Execution Plan Tab -->
        <div id="tab-plan" class="tab-pane">
          <div id="plan-container">
            <div class="no-result">No plan available yet. Click "Explain" or "Explain Analyze".</div>
          </div>
        </div>

        <!-- Logical ERD Tab -->
        <div id="tab-erd" class="tab-pane">
          <div id="erd-container">
            <div class="no-result">SQL을 입력하고 <strong>📐 논리 ERD</strong> 버튼을 누르면 JOIN/관계 조건을 분석해 ERD를 자동 생성합니다.</div>
          </div>
        </div>

        <!-- Top SQL Tab -->
        <div id="tab-topsql" class="tab-pane">
          <div style="display:flex; gap:10px; align-items:center; flex-wrap:wrap; padding:12px; background:var(--surface); border:1px solid var(--border); border-radius:6px; margin-bottom:12px;">
            <div style="display:inline-flex; align-items:center; gap:6px;">
              <label for="topsql-orderby" style="font-size:11px; color:var(--text-muted); white-space:nowrap;">정렬:</label>
              <select id="topsql-orderby" style="padding: 4px 8px; font-size: 12px; background: var(--bg); border: 1px solid var(--border); border-radius: 4px; color: var(--text); height: 28px; margin-bottom: 0; width: auto;">
                <option value="sum_time" selected>총 누적 시간 (SUM)</option>
                <option value="count">실행 횟수 (COUNT)</option>
                <option value="avg_time">평균 시간 (AVG)</option>
                <option value="max_time">최대 시간 (MAX)</option>
                <option value="rows_examined">스캔 행 수</option>
                <option value="last_seen">최근 실행</option>
              </select>
            </div>
            <div style="display:inline-flex; align-items:center; gap:6px;">
              <label for="topsql-topn" style="font-size:11px; color:var(--text-muted); white-space:nowrap;">Top N:</label>
              <input type="number" id="topsql-topn" min="1" max="500" value="50" style="width: 70px; padding: 4px 8px; font-size: 12px; background: var(--bg); border: 1px solid var(--border); border-radius: 4px; color: var(--text); height: 28px; margin-bottom: 0;">
            </div>
            <div style="display:inline-flex; align-items:center; gap:6px;">
              <label for="topsql-schema" style="font-size:11px; color:var(--text-muted); white-space:nowrap;">스키마 필터:</label>
              <input type="text" id="topsql-schema" placeholder="(선택사항)" style="width: 140px; padding: 4px 8px; font-size: 12px; background: var(--bg); border: 1px solid var(--border); border-radius: 4px; color: var(--text); height: 28px; margin-bottom: 0;">
            </div>
            <button type="button" id="btn-topsql-refresh" class="btn-primary" style="padding: 4px 14px; font-size: 12px; height: 28px;">🔥 불러오기</button>
            <span style="margin-left:auto; font-size:10px; color:var(--text-muted);">performance_schema 권한 필요</span>
          </div>
          <div id="topsql-container">
            <div class="no-result">정렬 기준과 Top N을 선택하고 <strong>🔥 불러오기</strong> 버튼을 누르세요. <code>performance_schema.events_statements_summary_by_digest</code>에서 운영 환경의 부하 패턴을 확인합니다.</div>
          </div>
        </div>

        <!-- Process Monitor Tab -->
        <div id="tab-session" class="tab-pane">
          <div id="session-container">
            <div class="no-result">Click "Process Monitor" to view active threads.</div>
          </div>
        </div>

        <!-- AI Chat Tab -->
        <div id="tab-aichat" class="tab-pane">
          <div class="result-panel" style="display: flex; flex-direction: column; min-height: 450px;">
            <div class="panel-header" style="display: flex; justify-content: space-between; align-items: center;">
              <span class="panel-title">AI MySQL Tuning Assistant</span>
              <button type="button" id="btn-quick-analyze" class="btn-secondary" style="padding: 4px 12px; font-size: 11px; color: var(--accent-text); border-color: rgba(31,111,235,.4);">
                ⚡ Run AI Analysis
              </button>
            </div>
            <div id="ai-chat-log" style="flex: 1; overflow-y: auto; padding: 16px; background: var(--bg); display: flex; flex-direction: column; gap: 16px; max-height: 400px;">
              <div class="no-result" style="margin-bottom:0; background:none; border:none; color:var(--muted); text-align:center; padding: 40px 20px;">
                <div style="font-size: 24px; margin-bottom: 12px;">🤖</div>
                안녕하세요! MySQL AI 튜닝 도우미입니다.<br>
                좌측 <strong>AI Settings</strong> 탭에서 API Key를 입력한 뒤 대화를 시작해 보세요.<br>
                우측 상단의 <strong>Run AI Analysis</strong> 버튼을 누르면 직전에 조회한 실행 계획을 분석해 드립니다.
              </div>
            </div>
            <div style="padding: 12px; border-top: 1px solid var(--border); display: flex; gap: 10px; background: var(--surface);">
              <input type="text" id="ai-chat-input" placeholder="Type your tuning question here... (e.g., 이 쿼리에 적절한 인덱스를 추천해줘)" style="flex:1; background: var(--bg); border: 1px solid var(--border); border-radius: 6px; padding: 10px 14px; color: var(--text); font-family: var(--font); font-size:13px;" disabled>
              <button type="button" id="btn-send-chat" class="btn-primary" style="padding: 10px 20px;" disabled>Send</button>
            </div>
          </div>
        </div>

      </div>
    </div>
  </div>

  <script>
    // --- Sidebar and Mini Tabs ---
    const btnToggleSidebar = document.getElementById('btn-toggle-sidebar');
    const appSidebar = document.getElementById('app-sidebar');
    const btnHideSettings = document.getElementById('btn-hide-settings');
    const appWrapper = document.getElementById('app-wrapper');

    btnToggleSidebar.addEventListener('click', () => {
      appSidebar.classList.toggle('collapsed');
    });

    let settingsHidden = false;
    btnHideSettings.addEventListener('click', () => {
      settingsHidden = !settingsHidden;
      if (settingsHidden) {
        appSidebar.style.display = 'none';
        btnHideSettings.textContent = 'Show Settings';
      } else {
        appSidebar.style.display = 'flex';
        btnHideSettings.textContent = 'Hide Settings';
      }
    });

    const miniTabs = document.querySelectorAll('.mini-tab');
    const settingsPanes = document.querySelectorAll('.settings-pane');

    miniTabs.forEach(tab => {
      tab.addEventListener('click', () => {
        miniTabs.forEach(t => t.classList.remove('active'));
        settingsPanes.forEach(p => p.style.display = 'none');
        tab.classList.add('active');
        document.getElementById(tab.getAttribute('data-pane')).style.display = 'flex';
      });
    });

    // --- Tab Navigation ---
    const tabItems = document.querySelectorAll('.tab-item');
    const tabPanes = document.querySelectorAll('.tab-pane');

    function switchTab(tabId) {
      tabItems.forEach(t => {
        if (t.getAttribute('data-tab') === tabId) t.classList.add('active');
        else t.classList.remove('active');
      });
      tabPanes.forEach(p => {
        if (p.id === tabId) p.classList.add('active');
        else p.classList.remove('active');
      });
    }

    tabItems.forEach(t => {
      t.addEventListener('click', () => switchTab(t.getAttribute('data-tab')));
    });

    // --- Connection logic ---
    const btnTestConn = document.getElementById('btn-test-conn');
    const connDot = document.getElementById('conn-dot');
    const connText = document.getElementById('conn-text');
    const connDetails = document.getElementById('conn-details');

    async function testConnection(showToast = true) {
      const payload = {
        db_host: document.getElementById('db-host').value,
        db_port: document.getElementById('db-port').value,
        db_schema: document.getElementById('db-schema').value,
        db_user: document.getElementById('db-user').value,
        db_password: document.getElementById('db-password').value,
      };

      btnTestConn.disabled = true;
      btnTestConn.textContent = 'Connecting...';

      try {
        const response = await fetch('/test_connection', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await response.json();
        if (data.connected) {
          connDot.className = 'dot connected';
          connText.textContent = 'Connected';
          connDetails.innerHTML = `Target: ${data.host}:${document.getElementById('db-port').value}<br>DB: ${data.db_name}<br>Ver: ${data.version}<br>Thread ID: ${data.connection_id}`;
          if (showToast) alert('Connection successful!');
        } else {
          connDot.className = 'dot';
          connText.textContent = 'Disconnected';
          connDetails.textContent = data.error || 'Unknown connection error';
          if (showToast) alert('Connection failed:\\n' + (data.error || 'Unknown error'));
        }
      } catch (e) {
        connDot.className = 'dot';
        connText.textContent = 'Disconnected';
        connDetails.textContent = 'Network error: ' + e.message;
        if (showToast) alert('Network error: ' + e.message);
      } finally {
        btnTestConn.disabled = false;
        btnTestConn.textContent = 'Test Connection';
      }
    }

    btnTestConn.addEventListener('click', () => testConnection(true));

    // --- Connection Profiles ---
    const profileSelect = document.getElementById('profile-select');
    const profileNameInput = document.getElementById('profile-name');
    const btnProfileSave = document.getElementById('btn-profile-save');
    const btnProfileDelete = document.getElementById('btn-profile-delete');
    const btnProfileReload = document.getElementById('btn-profile-reload');
    const profilePathEl = document.getElementById('profile-path');
    const profilePathInput = document.getElementById('profile-path-input');
    const profilePathStatus = document.getElementById('profile-path-status');
    const btnProfilePathDefault = document.getElementById('btn-profile-path-default');
    const btnProfileImport = document.getElementById('btn-profile-import');
    const btnProfileExport = document.getElementById('btn-profile-export');
    const profileImportInput = document.getElementById('profile-import-input');

    const PROFILE_PATH_LS_KEY = 'mysql_sqlparser:profile_path';

    let knownProfiles = [];
    let currentProfilePath = '';    // backend-resolved path (read-only display)
    let defaultProfilePath = '';

    // Read the path the user wants to use right now (input value, or empty for default)
    function getCustomPath() {
      return (profilePathInput && profilePathInput.value || '').trim();
    }

    function setPathStatus(text, color) {
      if (!profilePathStatus) return;
      profilePathStatus.textContent = text || '';
      profilePathStatus.style.color = color || 'var(--text-muted)';
    }

    function populateProfileSelect(selectedName) {
      const cur = selectedName !== undefined ? selectedName : profileSelect.value;
      profileSelect.innerHTML = '<option value="">-- 선택 또는 신규 입력 --</option>';
      knownProfiles.forEach(p => {
        const opt = document.createElement('option');
        opt.value = p.name;
        opt.textContent = p.name;
        if (p.name === cur) opt.selected = true;
        profileSelect.appendChild(opt);
      });
      btnProfileDelete.disabled = !profileSelect.value;
    }

    async function loadProfiles(selectedName) {
      try {
        const customPath = getCustomPath();
        const url = customPath
          ? '/api/profiles?path=' + encodeURIComponent(customPath)
          : '/api/profiles';
        const resp = await fetch(url);
        const data = await resp.json();
        knownProfiles = Array.isArray(data.profiles) ? data.profiles : [];
        currentProfilePath = data.path || '';
        defaultProfilePath = data.default_path || currentProfilePath;
        if (profilePathEl) profilePathEl.textContent = currentProfilePath || '-';
        if (typeof data.exists === 'boolean') {
          setPathStatus(data.exists ? '(파일 존재)' : '(파일 없음 — 저장 시 생성)',
                        data.exists ? 'var(--success)' : 'var(--warning)');
        }
        // Persist the user's chosen path between sessions (only when non-default)
        try {
          if (customPath) {
            localStorage.setItem(PROFILE_PATH_LS_KEY, customPath);
          } else {
            localStorage.removeItem(PROFILE_PATH_LS_KEY);
          }
        } catch (e) { /* ignore storage errors (private mode etc) */ }
        populateProfileSelect(selectedName);
      } catch (e) {
        console.warn('Failed to load profiles:', e);
        setPathStatus('(로드 실패: ' + e.message + ')', 'var(--danger)');
      }
    }

    function applyProfileToForm(profileName) {
      const prof = knownProfiles.find(p => p.name === profileName);
      if (!prof) return;
      document.getElementById('db-host').value = prof.host || '';
      document.getElementById('db-port').value = prof.port || 3306;
      document.getElementById('db-schema').value = prof.database || '';
      document.getElementById('db-user').value = prof.user || '';
      document.getElementById('db-password').value = prof.password || '';
      if (profileNameInput) profileNameInput.value = profileName;
    }

    profileSelect.addEventListener('change', () => {
      const name = profileSelect.value;
      btnProfileDelete.disabled = !name;
      if (name) {
        applyProfileToForm(name);
      } else if (profileNameInput) {
        profileNameInput.value = '';
      }
    });

    btnProfileSave.addEventListener('click', async () => {
      const name = (profileNameInput && profileNameInput.value || '').trim();
      if (!name) {
        alert('프로파일 이름을 입력해 주세요.');
        if (profileNameInput) profileNameInput.focus();
        return;
      }
      const existing = knownProfiles.find(p => p.name === name);
      if (existing) {
        if (!confirm(`"${name}" 프로파일이 이미 존재합니다. 현재 입력값으로 덮어쓸까요?`)) {
          return;
        }
      }
      const payload = {
        name: name,
        db_host: document.getElementById('db-host').value,
        db_port: document.getElementById('db-port').value,
        db_schema: document.getElementById('db-schema').value,
        db_user: document.getElementById('db-user').value,
        db_password: document.getElementById('db-password').value,
        path: getCustomPath(),
      };

      const origText = btnProfileSave.textContent;
      btnProfileSave.disabled = true;
      btnProfileSave.textContent = '저장 중...';
      try {
        const resp = await fetch('/api/profiles/save', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        const data = await resp.json();
        if (data.status === 'ok') {
          knownProfiles = Array.isArray(data.profiles) ? data.profiles : [];
          currentProfilePath = data.path || currentProfilePath;
          if (profilePathEl) profilePathEl.textContent = currentProfilePath || '-';
          setPathStatus('(저장됨)', 'var(--success)');
          populateProfileSelect(name);
          btnProfileSave.textContent = '✓ 저장됨';
          setTimeout(() => { btnProfileSave.textContent = origText; }, 1200);
        } else {
          alert('저장 실패: ' + (data.error || '알 수 없는 오류'));
          btnProfileSave.textContent = origText;
        }
      } catch (e) {
        alert('네트워크 오류: ' + e.message);
        btnProfileSave.textContent = origText;
      } finally {
        btnProfileSave.disabled = false;
      }
    });

    btnProfileDelete.addEventListener('click', async () => {
      const name = profileSelect.value;
      if (!name) return;
      if (!confirm(`프로파일 "${name}"을(를) 삭제하시겠습니까?`)) return;
      try {
        const resp = await fetch('/api/profiles/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name, path: getCustomPath() }),
        });
        const data = await resp.json();
        knownProfiles = Array.isArray(data.profiles) ? data.profiles : [];
        populateProfileSelect('');
        if (profileNameInput) profileNameInput.value = '';
      } catch (e) {
        alert('네트워크 오류: ' + e.message);
      }
    });

    btnProfileReload.addEventListener('click', () => loadProfiles(profileSelect.value));

    // Reload the moment the user changes the path (after they leave the field)
    if (profilePathInput) {
      let pathDebounce = null;
      profilePathInput.addEventListener('change', () => loadProfiles());
      profilePathInput.addEventListener('blur', () => loadProfiles());
      profilePathInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          loadProfiles();
        }
      });
    }

    if (btnProfilePathDefault) {
      btnProfilePathDefault.addEventListener('click', () => {
        if (profilePathInput) profilePathInput.value = '';
        loadProfiles();
      });
    }

    // 📥 Import — upload another JSON file and apply to the current path
    if (btnProfileImport && profileImportInput) {
      btnProfileImport.addEventListener('click', () => profileImportInput.click());
      profileImportInput.addEventListener('change', () => {
        const file = profileImportInput.files && profileImportInput.files[0];
        if (!file) return;
        if (file.size > 2 * 1024 * 1024) {
          alert('JSON 파일이 너무 큽니다 (최대 2MB).');
          profileImportInput.value = '';
          return;
        }
        const mode = confirm(
          `"${file.name}" 을 현재 경로에 적용합니다.\n\n` +
          `[확인]  현재 프로파일과 병합 (이름이 같으면 업로드한 것이 우선)\n` +
          `[취소]  현재 프로파일을 완전히 교체`
        ) ? 'merge' : null;
        // Confirm replace if they cancelled
        const finalMode = mode || (confirm(
          '현재 경로의 모든 프로파일을 업로드한 파일로 교체합니다. 계속할까요?'
        ) ? 'replace' : null);
        if (!finalMode) {
          profileImportInput.value = '';
          return;
        }

        const reader = new FileReader();
        reader.onload = async (e) => {
          const jsonText = e.target.result || '';
          try {
            const resp = await fetch('/api/profiles/import', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                json_text: jsonText,
                path: getCustomPath(),
                mode: finalMode,
              }),
            });
            const data = await resp.json();
            if (data.status === 'ok') {
              knownProfiles = Array.isArray(data.profiles) ? data.profiles : [];
              currentProfilePath = data.path || currentProfilePath;
              if (profilePathEl) profilePathEl.textContent = currentProfilePath || '-';
              setPathStatus(`(${finalMode === 'merge' ? '병합' : '교체'} 완료: ${data.imported || 0}개)`, 'var(--success)');
              populateProfileSelect('');
            } else {
              alert('불러오기 실패: ' + (data.error || '알 수 없는 오류'));
            }
          } catch (err) {
            alert('네트워크 오류: ' + err.message);
          } finally {
            profileImportInput.value = '';
          }
        };
        reader.onerror = () => {
          alert('파일 읽기 실패.');
          profileImportInput.value = '';
        };
        reader.readAsText(file, 'utf-8');
      });
    }

    // 📤 Export — download the current JSON file
    if (btnProfileExport) {
      btnProfileExport.addEventListener('click', () => {
        const customPath = getCustomPath();
        const url = customPath
          ? '/api/profiles/export?path=' + encodeURIComponent(customPath)
          : '/api/profiles/export';
        // Trigger browser download via a temporary anchor
        const a = document.createElement('a');
        a.href = url;
        a.style.display = 'none';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
      });
    }

    if (profileNameInput) {
      profileNameInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          btnProfileSave.click();
        }
      });
    }

    // Restore last-used path from localStorage before the first load
    try {
      const savedPath = localStorage.getItem(PROFILE_PATH_LS_KEY);
      if (savedPath && profilePathInput) profilePathInput.value = savedPath;
    } catch (e) { /* ignore */ }

    // Load profiles on startup
    loadProfiles();

    // --- API Action Logic ---
    const btnParse = document.getElementById('btn-parse');
    const btnRun = document.getElementById('btn-run');
    const btnExplain = document.getElementById('btn-explain');
    const btnExplainAnalyze = document.getElementById('btn-explain-analyze');
    const btnErd = document.getElementById('btn-erd');
    const erdThresholdInput = document.getElementById('erd-threshold');
    const erdThresholdVal = document.getElementById('erd-threshold-val');
    const erdDigestMode = document.getElementById('erd-digest-mode');
    const erdDigestTopn = document.getElementById('erd-digest-topn');
    const erdDigestTopnWrap = document.getElementById('erd-digest-topn-wrap');
    const erdShowAttributes = document.getElementById('erd-show-attributes');
    const btnErdCsv = document.getElementById('btn-erd-csv');
    const erdCsvInput = document.getElementById('erd-csv-input');
    const erdCsvName = document.getElementById('erd-csv-name');
    const btnSession = document.getElementById('btn-session');
    const btnCancel = document.getElementById('btn-cancel');
    const btnClear = document.getElementById('btn-clear');
    const btnLoadMore = document.getElementById('btn-load-more');
    const sqlInput = document.getElementById('sql-input');

    // --- Mermaid Init (defensive — safe to call multiple times) ---
    function ensureMermaidReady() {
      if (!window.mermaid || typeof window.mermaid.render !== 'function') return false;
      if (window.mermaid.__app_initialized) return true;
      try {
        window.mermaid.initialize({
          startOnLoad: false,
          theme: 'dark',
          themeVariables: {
            background: '#0d1117',
            primaryColor: '#161b22',
            primaryTextColor: '#c9d1d9',
            primaryBorderColor: '#30363d',
            lineColor: '#58a6ff',
            secondaryColor: '#21262d',
            tertiaryColor: '#0d1117'
          },
          securityLevel: 'loose',
          logLevel: 'error',
          er: { useMaxWidth: true }
        });
        window.mermaid.__app_initialized = true;
        return true;
      } catch (e) {
        console.warn('[ERD] Mermaid init failed:', e);
        return false;
      }
    }
    // Eager init when the script first runs (in case mermaid.min.js was already loaded).
    ensureMermaidReady();

    function htmlEscapeForPre(s) {
      return String(s == null ? '' : s)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    async function renderMermaidInContainer(container) {
      if (!container) return;
      const nodes = container.querySelectorAll('.erd-mermaid-rendered');
      if (nodes.length === 0) return;

      // If Mermaid hasn't loaded (closed network without mermaid.min.js), surface
      // a clear message and show the source instead of leaving plain text.
      if (!ensureMermaidReady()) {
        console.error('[ERD] Mermaid library is not loaded. Check /assets/mermaid.min.js.');
        for (const node of nodes) {
          const src = node.getAttribute('data-mermaid-src') || node.textContent || '';
          node.innerHTML =
            '<div class="error-bar" style="margin-bottom:8px;">' +
            '⚠️ <strong>Mermaid 라이브러리를 로드하지 못했습니다.</strong><br>' +
            '<code>mermaid.min.js</code> 파일이 <code>mysql_sqlparser.py</code>와 같은 폴더에 있는지 확인하거나, ' +
            '네트워크 연결 후 페이지를 새로고침해 주세요. (개발자 콘솔에서 <code>window.mermaid</code> 확인 가능)' +
            '</div>' +
            '<details open style="margin-top:8px;">' +
            '<summary style="cursor:pointer; color:var(--text-muted); font-size:11px;">Mermaid 원본 보기 (수동으로 https://mermaid.live 에 붙여넣어 미리보기 가능)</summary>' +
            '<pre style="white-space:pre; background:var(--surface); border:1px solid var(--border); ' +
            'border-radius:6px; padding:12px; font-family:var(--font-mono); font-size:11px; overflow:auto; margin-top:8px;">' +
            htmlEscapeForPre(src) + '</pre></details>';
          node.classList.remove('erd-mermaid-rendered');
        }
        return;
      }

      console.info('[ERD] Mermaid ready. Rendering ' + nodes.length + ' diagram(s)...');
      for (let i = 0; i < nodes.length; i++) {
        const node = nodes[i];
        const src = (node.getAttribute('data-mermaid-src') || node.textContent || '').trim();
        if (!src) continue;
        const id = 'mermaid-svg-' + Date.now() + '-' + i + '-' + Math.floor(Math.random() * 1e6);
        try {
          // Mermaid 10: render returns { svg, bindFunctions? }
          const result = await window.mermaid.render(id, src);
          const svg = (result && result.svg) || (typeof result === 'string' ? result : '');
          if (!svg) throw new Error('Mermaid returned empty SVG.');
          // Wrap the SVG in a scroll viewport + zoom controls so wide/tall
          // diagrams stay manageable instead of stretching the whole panel.
          const wrapId = 'erd-wrap-' + Date.now() + '-' + i;
          node.innerHTML =
            '<div class="erd-viewport-toolbar" style="display:flex; gap:6px; justify-content:flex-end; ' +
            'padding:4px 0 6px 0;">' +
            '<button type="button" data-action="zoom-out" class="btn-secondary" style="padding:2px 8px; font-size:11px;" title="축소">−</button>' +
            '<button type="button" data-action="zoom-reset" class="btn-secondary" style="padding:2px 8px; font-size:11px;" title="원래 크기로">⤢ 100%</button>' +
            '<button type="button" data-action="zoom-in" class="btn-secondary" style="padding:2px 8px; font-size:11px;" title="확대">＋</button>' +
            '<button type="button" data-action="fit" class="btn-secondary" style="padding:2px 8px; font-size:11px;" title="패널 너비에 맞춤">↔ Fit</button>' +
            '</div>' +
            '<div id="' + wrapId + '" class="erd-viewport" style="max-height:600px; overflow:auto; ' +
            'background:var(--bg); border:1px solid var(--border); border-radius:6px; padding:12px;">' +
            svg + '</div>';
          node.classList.remove('erd-mermaid-rendered');

          // Constrain the SVG so it doesn't dictate the page width.
          const wrap = document.getElementById(wrapId);
          const svgEl = wrap && wrap.querySelector('svg');
          if (svgEl) {
            // Capture intrinsic size from viewBox so the zoom controls can be relative.
            const vb = (svgEl.getAttribute('viewBox') || '').replace(/,/g, ' ').split(' ').filter(Boolean).map(parseFloat);
            const intrinsicW = (vb.length === 4 && isFinite(vb[2])) ? vb[2] : svgEl.clientWidth || 800;
            const intrinsicH = (vb.length === 4 && isFinite(vb[3])) ? vb[3] : svgEl.clientHeight || 400;
            svgEl.removeAttribute('width');
            svgEl.removeAttribute('height');
            svgEl.style.display = 'block';
            // Start at 100% native size (capped by viewport via overflow:auto)
            svgEl.style.width = intrinsicW + 'px';
            svgEl.style.height = intrinsicH + 'px';
            svgEl.style.maxWidth = 'none';

            let currentScale = 1;
            const setScale = (s) => {
              currentScale = Math.max(0.3, Math.min(3, s));
              svgEl.style.width = (intrinsicW * currentScale) + 'px';
              svgEl.style.height = (intrinsicH * currentScale) + 'px';
              const lbl = node.querySelector('[data-action="zoom-reset"]');
              if (lbl) lbl.textContent = '⤢ ' + Math.round(currentScale * 100) + '%';
            };
            const fitToWidth = () => {
              const avail = wrap.clientWidth - 24;  // padding compensation
              if (avail > 0 && intrinsicW > 0) {
                setScale(avail / intrinsicW);
              }
            };

            // Default to "Fit" so the diagram lands at a comfortable size.
            fitToWidth();

            node.querySelectorAll('.erd-viewport-toolbar button').forEach(btn => {
              btn.addEventListener('click', () => {
                const a = btn.getAttribute('data-action');
                if (a === 'zoom-in')      setScale(currentScale * 1.2);
                else if (a === 'zoom-out') setScale(currentScale / 1.2);
                else if (a === 'zoom-reset') setScale(1);
                else if (a === 'fit')      fitToWidth();
              });
            });
          }
          console.info('[ERD] Rendered diagram #' + i + ' (' + svg.length + ' SVG chars).');
        } catch (err) {
          console.error('[ERD] Mermaid render error on diagram #' + i + ':', err);
          console.error('[ERD] Source that failed:');
          console.error(src);
          const msg = (err && err.message) ? err.message : String(err);
          node.innerHTML =
            '<div class="error-bar" style="margin-bottom:8px;">⚠️ Mermaid 렌더 오류: ' +
            htmlEscapeForPre(msg) + '</div>' +
            '<details open><summary style="cursor:pointer; color:var(--text-muted); font-size:11px;">Mermaid 원본 (https://mermaid.live 에 붙여넣어 미리보기 가능)</summary>' +
            '<pre style="white-space:pre; background:var(--surface); border:1px solid var(--border); ' +
            'border-radius:6px; padding:12px; font-family:var(--font-mono); font-size:11px; overflow:auto; margin-top:8px;">' +
            htmlEscapeForPre(src) + '</pre></details>';
          node.classList.remove('erd-mermaid-rendered');
        }
      }
    }

    if (erdThresholdInput && erdThresholdVal) {
      erdThresholdInput.addEventListener('input', () => {
        erdThresholdVal.textContent = erdThresholdInput.value;
      });
    }

    if (erdDigestMode) {
      erdDigestMode.addEventListener('change', () => {
        if (erdDigestTopnWrap) {
          erdDigestTopnWrap.style.display = erdDigestMode.checked ? 'inline-flex' : 'none';
        }
        // Visual hint on the ERD button when digest mode is active
        if (btnErd) {
          if (erdDigestMode.checked) {
            btnErd.textContent = '📐 논리 ERD (Digest)';
          } else {
            btnErd.textContent = '📐 논리 ERD';
          }
        }
      });
    }

    // --- Bind Variables Logic ---
    const bindVariablesCard = document.getElementById('bind-variables-card');
    const bindInputsGrid = document.getElementById('bind-inputs-grid');
    const bindBulkTextarea = document.getElementById('bind-bulk-textarea');
    
    const btnBindTabGrid = document.getElementById('btn-bind-tab-grid');
    const btnBindTabBulk = document.getElementById('btn-bind-tab-bulk');
    const bindViewGrid = document.getElementById('bind-view-grid');
    const bindViewBulk = document.getElementById('bind-view-bulk');

    let activeBinds = {};
    let lastExplainPlanText = "";
    let lastErdMermaidText = "";
    let lastErdRelationships = [];
    let lastErdDigestStats = null;
    let lastErdDigestMode = false;

    // Dynamic Tab Switching
    btnBindTabGrid.addEventListener('click', () => {
      btnBindTabGrid.classList.add('active');
      btnBindTabBulk.classList.remove('active');
      bindViewGrid.style.display = 'block';
      bindViewBulk.style.display = 'none';
    });

    btnBindTabBulk.addEventListener('click', () => {
      btnBindTabBulk.classList.add('active');
      btnBindTabGrid.classList.remove('active');
      bindViewGrid.style.display = 'none';
      bindViewBulk.style.display = 'block';
    });

    // Detect Bind Variables dynamically
    function detectBindVariables(sql) {
      // Find both :param and ? in the SQL
      const regex = /:([a-zA-Z0-9_]+)/g;
      const binds = [];
      let match;
      while ((match = regex.exec(sql)) !== null) {
        if (!binds.includes(match[1])) {
          binds.push(match[1]);
        }
      }
      return binds;
    }

    // Auto-detect variable types based on name
    function autoDetectType(name) {
      const lower = name.toLowerCase();
      if (lower.includes('id') || lower.includes('no') || lower.includes('sal') || lower.includes('amt') || lower.includes('cnt') || lower.includes('num') || lower.includes('seq') || /\\d/.test(name)) {
        return 'NUMBER';
      }
      if (lower.includes('dt') || lower.includes('date') || lower.includes('ymd') || lower.includes('time') || lower.includes('day')) {
        return 'DATE';
      }
      return 'VARCHAR2';
    }

    function renderBindInputs(binds) {
      if (binds.length === 0) {
        bindVariablesCard.style.display = 'none';
        return;
      }
      bindVariablesCard.style.display = 'block';
      
      // Preserve existing values, remove old ones
      const nextBinds = {};
      binds.forEach(b => {
        nextBinds[b] = activeBinds[b] || { type: autoDetectType(b), value: '' };
      });
      activeBinds = nextBinds;

      bindInputsGrid.innerHTML = '';
      Object.keys(activeBinds).forEach(b => {
        const item = activeBinds[b];
        const div = document.createElement('div');
        div.className = 'bind-item';
        div.innerHTML = `
          <div class="bind-item-header">
            <span class="bind-name">:${b}</span>
            <select class="bind-type-select" data-bind="${b}">
              <option value="VARCHAR2" ${item.type === 'VARCHAR2' ? 'selected' : ''}>VARCHAR (문자)</option>
              <option value="NUMBER" ${item.type === 'NUMBER' ? 'selected' : ''}>NUMBER (숫자)</option>
              <option value="DATE" ${item.type === 'DATE' ? 'selected' : ''}>DATE (날짜)</option>
            </select>
          </div>
          <input type="text" class="bind-input" data-bind="${b}" value="${item.value || ''}" placeholder="값 입력...">
        `;
        bindInputsGrid.appendChild(div);
      });

      // Bind input listeners to save value in memory immediately
      bindInputsGrid.querySelectorAll('.bind-input').forEach(input => {
        input.addEventListener('input', (e) => {
          const name = e.target.getAttribute('data-bind');
          activeBinds[name].value = e.target.value;
          // Synchronize to bulk textarea for easy viewing
          syncToBulkTextarea();
        });
      });

      bindInputsGrid.querySelectorAll('.bind-type-select').forEach(select => {
        select.addEventListener('change', (e) => {
          const name = e.target.getAttribute('data-bind');
          activeBinds[name].type = e.target.value;
          syncToBulkTextarea();
        });
      });
    }

    function syncToBulkTextarea() {
      const list = Object.keys(activeBinds).map(k => `${k}=${activeBinds[k].value}(${activeBinds[k].type})`);
      bindBulkTextarea.value = list.join(', ');
    }

    // Smart Bulk Paste Parser Engine
    bindBulkTextarea.addEventListener('input', (e) => {
      const rawText = e.target.value.trim();
      if (!rawText) return;

      // Reset values first
      Object.keys(activeBinds).forEach(k => { activeBinds[k].value = ''; });

      // Pattern 1: Parameters: 100(Integer), 2000-01-01(String)
      if (rawText.startsWith('Parameters:')) {
        const paramContent = rawText.substring('Parameters:'.length).trim();
        const paramMatches = paramContent.match(/([^,\\(]+)\\(([^)]+)\\)/g);
        if (paramMatches) {
          const bindKeys = Object.keys(activeBinds);
          paramMatches.forEach((match, index) => {
            if (index < bindKeys.length) {
              const key = bindKeys[index];
              const parts = match.match(/([^,\\(]+)\\(([^)]+)\\)/);
              if (parts) {
                const val = parts[1].trim();
                const type = parts[2].trim().toUpperCase();
                activeBinds[key].value = val;
                if (type.includes('INT') || type.includes('LONG') || type.includes('DOUBLE') || type.includes('FLOAT') || type.includes('DECIMAL')) {
                  activeBinds[key].type = 'NUMBER';
                } else if (type.includes('DATE') || type.includes('TIMESTAMP') || type.includes('TIME')) {
                  activeBinds[key].type = 'DATE';
                } else {
                  activeBinds[key].type = 'VARCHAR2';
                }
              }
            }
          });
        }
      } else {
        // Pattern 2: comma or newline separated key=val, key2=val2
        const lines = rawText.split(/[,\\n]/);
        lines.forEach(line => {
          const eqIdx = line.indexOf('=');
          if (eqIdx !== -1) {
            let key = line.substring(0, eqIdx).replace(/[:]/g, '').trim();
            let valAndType = line.substring(eqIdx + 1).trim();
            
            // Check type pattern e.g. "value(TYPE)"
            let type = null;
            const typeMatch = valAndType.match(/(.+)\\(([^)]+)\\)/);
            if (typeMatch) {
              valAndType = typeMatch[1].trim();
              type = typeMatch[2].trim().toUpperCase();
            }

            if (activeBinds[key]) {
              activeBinds[key].value = valAndType;
              if (type) {
                if (type.includes('NUMBER') || type.includes('INT') || type.includes('LONG') || type.includes('DECIMAL')) {
                  activeBinds[key].type = 'NUMBER';
                } else if (type.includes('DATE') || type.includes('TIME')) {
                  activeBinds[key].type = 'DATE';
                } else {
                  activeBinds[key].type = 'VARCHAR2';
                }
              }
            }
          }
        });
      }

      // Synchronize back to visual input controls
      Object.keys(activeBinds).forEach(b => {
        const item = activeBinds[b];
        const input = bindInputsGrid.querySelector(`.bind-input[data-bind="${b}"]`);
        const select = bindInputsGrid.querySelector(`.bind-type-select[data-bind="${b}"]`);
        if (input) input.value = item.value;
        if (select) select.value = item.type;
      });
    });

    sqlInput.addEventListener('input', () => {
      const sql = sqlInput.value;
      const binds = detectBindVariables(sql);
      renderBindInputs(binds);
    });

    function getPayload() {
      return {
        db_host: document.getElementById('db-host').value,
        db_port: document.getElementById('db-port').value,
        db_schema: document.getElementById('db-schema').value,
        db_user: document.getElementById('db-user').value,
        db_password: document.getElementById('db-password').value,
        sql: sqlInput.value,
        binds: activeBinds,
        explain_format: document.getElementById('explain-format').value
      };
    }

    let currentPage = 1;
    let isRunning = false;

    function setExecuting() {
      isRunning = true;
      btnCancel.style.display = 'inline-block';
      btnRun.disabled = true;
      btnExplain.disabled = true;
      btnExplainAnalyze.disabled = true;
      if (btnErd) btnErd.disabled = true;
    }

    function clearExecuting() {
      isRunning = false;
      btnCancel.style.display = 'none';
      btnRun.disabled = false;
      btnExplain.disabled = false;
      btnExplainAnalyze.disabled = false;
      if (btnErd) btnErd.disabled = false;
    }

    async function doApiCall(endpoint, payload, containerId, tabId, append = false) {
      const container = document.getElementById(containerId);
      if (!append) {
        container.innerHTML = '<div style="display:flex; justify-content:center; align-items:center; min-height:150px;"><div class="spinner"></div><span style="margin-left:10px; color:var(--text-muted);">Executing query...</span></div>';
      }
      switchTab(tabId);
      setExecuting();

      try {
        const response = await fetch(endpoint, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await response.json();
        if (data.error) {
          if (append) {
            container.innerHTML += `<div class="error-bar">⚠️ Error: ${data.error}</div>`;
          } else {
            container.innerHTML = `<div class="error-bar">⚠️ Error: ${data.error}</div>`;
          }
        } else {
          if (append) {
            // Remove load spinner
            const oldTbody = container.querySelector('tbody');
            if (oldTbody && data.rows_html) {
              oldTbody.innerHTML += data.rows_html;
            }
          } else {
            container.innerHTML = data.html || `<div class="no-result">No results found.</div>`;
            if (data.plan_text) {
              lastExplainPlanText = data.plan_text;
            }
            if (endpoint === '/api/erd') {
              await renderMermaidInContainer(container);
              if (data.mermaid_text) {
                lastErdMermaidText = data.mermaid_text;
              }
              lastErdRelationships = Array.isArray(data.relationships) ? data.relationships : [];
              lastErdDigestStats = data.digest_stats || null;
              lastErdDigestMode = !!data.digest_mode;
            }
          }

          if (endpoint === '/api/run_sql') {
            if (data.has_more) {
              btnLoadMore.style.display = 'block';
            } else {
              btnLoadMore.style.display = 'none';
            }
          }
        }
      } catch (e) {
        container.innerHTML = `<div class="error-bar">Network error: ${e.message}</div>`;
      } finally {
        clearExecuting();
      }
    }

    btnParse.addEventListener('click', () => {
      doApiCall('/api/parse', getPayload(), 'parse-container', 'tab-parse');
    });

    btnRun.addEventListener('click', () => {
      currentPage = 1;
      const payload = getPayload();
      payload.page = currentPage;
      doApiCall('/api/run_sql', payload, 'query-container', 'tab-query');
    });

    btnLoadMore.addEventListener('click', () => {
      currentPage += 1;
      const payload = getPayload();
      payload.page = currentPage;
      doApiCall('/api/run_sql', payload, 'query-container', 'tab-query', true);
    });

    btnExplain.addEventListener('click', () => {
      doApiCall('/api/explain', getPayload(), 'plan-container', 'tab-plan');
    });

    btnExplainAnalyze.addEventListener('click', () => {
      doApiCall('/api/explain_analyze', getPayload(), 'plan-container', 'tab-plan');
    });

    if (btnErd) {
      btnErd.addEventListener('click', () => {
        const payload = getPayload();
        payload.threshold = parseInt(erdThresholdInput && erdThresholdInput.value || '60', 10);
        payload.digest_mode = !!(erdDigestMode && erdDigestMode.checked);
        payload.show_attributes = !!(erdShowAttributes && erdShowAttributes.checked);
        if (payload.digest_mode) {
          payload.digest_top_n = Math.max(1, Math.min(1000,
            parseInt(erdDigestTopn && erdDigestTopn.value || '100', 10) || 100));
        }
        doApiCall('/api/erd', payload, 'erd-container', 'tab-erd');
      });
    }

    // --- Slow Query CSV upload → ERD ---
    // The file input is hidden; the visible button triggers it. On file pick we
    // read the contents as text and immediately POST to /api/erd in CSV mode.
    if (btnErdCsv && erdCsvInput) {
      btnErdCsv.addEventListener('click', () => erdCsvInput.click());

      erdCsvInput.addEventListener('change', () => {
        const file = erdCsvInput.files && erdCsvInput.files[0];
        if (!file) return;

        // Hard cap so we don't OOM on huge slow-query dumps (browser-side)
        const MAX_BYTES = 25 * 1024 * 1024; // 25 MB
        if (file.size > MAX_BYTES) {
          alert(`파일이 너무 큽니다 (${(file.size / 1024 / 1024).toFixed(1)} MB). ` +
                `최대 ${MAX_BYTES / 1024 / 1024} MB까지 지원합니다.`);
          erdCsvInput.value = '';
          return;
        }

        if (erdCsvName) {
          erdCsvName.style.display = 'inline';
          erdCsvName.textContent = `📂 ${file.name} (${(file.size / 1024).toFixed(1)} KB)`;
        }

        const reader = new FileReader();
        reader.onload = (e) => {
          const csvText = e.target.result || '';
          const payload = getPayload();
          payload.threshold = parseInt(erdThresholdInput && erdThresholdInput.value || '60', 10);
          payload.csv_mode = true;
          payload.csv_text = csvText;
          payload.csv_filename = file.name;
          payload.show_attributes = !!(erdShowAttributes && erdShowAttributes.checked);
          // CSV mode supersedes editor and digest mode for this single call.
          payload.digest_mode = false;
          doApiCall('/api/erd', payload, 'erd-container', 'tab-erd');
          // Allow re-uploading the same file by clearing the input value
          erdCsvInput.value = '';
        };
        reader.onerror = () => {
          alert('CSV 파일을 읽는 중 오류가 발생했습니다.');
          erdCsvInput.value = '';
        };
        reader.readAsText(file, 'utf-8');
      });
    }

    btnSession.addEventListener('click', () => {
      doApiCall('/api/sessions', getPayload(), 'session-container', 'tab-session');
    });

    // --- Top SQL ---
    const btnTopSqlRefresh = document.getElementById('btn-topsql-refresh');
    const topSqlOrderBy = document.getElementById('topsql-orderby');
    const topSqlTopN = document.getElementById('topsql-topn');
    const topSqlSchema = document.getElementById('topsql-schema');

    if (btnTopSqlRefresh) {
      btnTopSqlRefresh.addEventListener('click', () => {
        const payload = getPayload();
        payload.order_by = topSqlOrderBy.value;
        payload.top_n = Math.max(1, Math.min(500, parseInt(topSqlTopN.value || '50', 10) || 50));
        payload.schema_filter = topSqlSchema.value.trim();
        doApiCall('/api/top_sql', payload, 'topsql-container', 'tab-topsql');
      });
    }

    // Global helpers used by buttons rendered inside Top SQL table
    window.copyDigestToEditor = function(btn) {
      const txt = btn.getAttribute('data-digest-text') || '';
      if (!txt) return;
      sqlInput.value = txt;
      // Move user back to a sensible tab
      switchTab('tab-parse');
      // Scroll the editor into view
      sqlInput.focus();
      sqlInput.scrollIntoView({ behavior: 'smooth', block: 'center' });
    };

    window.analyzeDigestErd = function(btn) {
      const txt = btn.getAttribute('data-digest-text') || '';
      if (!txt) return;
      sqlInput.value = txt;
      // Use editor-mode ERD (digest mode off so this single SQL is analyzed)
      if (erdDigestMode) erdDigestMode.checked = false;
      if (erdDigestTopnWrap) erdDigestTopnWrap.style.display = 'none';
      if (btnErd) btnErd.textContent = '📐 논리 ERD';
      const payload = getPayload();
      payload.threshold = parseInt(erdThresholdInput && erdThresholdInput.value || '60', 10);
      payload.digest_mode = false;
      payload.show_attributes = !!(erdShowAttributes && erdShowAttributes.checked);
      doApiCall('/api/erd', payload, 'erd-container', 'tab-erd');
    };

    btnCancel.addEventListener('click', async () => {
      btnCancel.disabled = true;
      btnCancel.textContent = 'Canceling...';
      try {
        // If an AI request is inflight, abort it client-side first
        if (typeof currentAiAbort !== 'undefined' && currentAiAbort) {
          try { currentAiAbort.abort('user-cancel'); } catch (e) {}
        }
        // Then cancel any inflight DB query on the server
        await fetch('/api/cancel', { method: 'POST' });
      } finally {
        btnCancel.textContent = 'Cancel';
        btnCancel.disabled = false;
      }
    });

    btnClear.addEventListener('click', () => {
      sqlInput.value = '';
      activeBinds = {};
      renderBindInputs([]);
      document.getElementById('parse-container').innerHTML = '<div class="no-result">No parsed SQL results yet. Click "Parse SQL".</div>';
      document.getElementById('query-container').innerHTML = '<div class="no-result">No query executed yet. Click "Run SQL".</div>';
      document.getElementById('plan-container').innerHTML = '<div class="no-result">No plan available yet. Click "Explain" or "Explain Analyze".</div>';
      const erdC = document.getElementById('erd-container');
      if (erdC) erdC.innerHTML = '<div class="no-result">SQL을 입력하고 <strong>📐 논리 ERD</strong> 버튼을 누르면 JOIN/관계 조건을 분석해 ERD를 자동 생성합니다.</div>';
      lastErdMermaidText = "";
      lastErdRelationships = [];
      lastErdDigestStats = null;
      lastErdDigestMode = false;
      if (erdCsvName) {
        erdCsvName.style.display = 'none';
        erdCsvName.textContent = '';
      }
      if (erdCsvInput) erdCsvInput.value = '';
      btnLoadMore.style.display = 'none';
    });

    // --- AI Chat Logic ---
    const aiProvider = document.getElementById('ai-provider');
    const aiKey = document.getElementById('ai-key');
    const aiModel = document.getElementById('ai-model');
    const aiChatInput = document.getElementById('ai-chat-input');
    const btnSendChat = document.getElementById('btn-send-chat');
    const aiChatLog = document.getElementById('ai-chat-log');
    const btnQuickAnalyze = document.getElementById('btn-quick-analyze');
    const aiInstruction = document.getElementById('ai-instruction');
    const aiModelGroup = document.getElementById('ai-model-group');
    const aiKeyGroup = document.getElementById('ai-key-group');
    const aiBaseUrlGroup = document.getElementById('ai-base-url-group');
    const aiGatewayFields = document.getElementById('ai-gateway-fields');
    const aiModelSuggestions = document.getElementById('ai-model-suggestions');

    // Provider catalog — mirrors PROVIDERS in ai_client.py for the relevant UI bits
    const PROVIDER_DEFAULTS = {
      gemini: {
        model: 'gemini-2.5-flash',
        keyPlaceholder: 'Enter Gemini API Key',
        models: ['gemini-2.5-flash', 'gemini-2.5-pro', 'gemini-1.5-flash', 'gemini-1.5-pro']
      },
      openai: {
        model: 'gpt-4o-mini',
        keyPlaceholder: 'Enter OpenAI API Key',
        models: ['gpt-4o-mini', 'gpt-4o', 'gpt-4-turbo', 'gpt-3.5-turbo']
      },
      anthropic: {
        model: 'claude-3-5-sonnet-20241022',
        keyPlaceholder: 'Enter Anthropic API Key',
        models: ['claude-3-5-sonnet-20241022', 'claude-3-5-haiku-20241022', 'claude-3-opus-20240229']
      },
      custom: {
        model: 'llama3',
        keyPlaceholder: 'API Key (Optional)',
        models: ['llama3', 'llama3.1', 'qwen2.5', 'mistral']
      },
      gateway: { model: '', keyPlaceholder: '', models: [] }
    };

    function applyProviderUi() {
      const p = aiProvider.value;
      const def = PROVIDER_DEFAULTS[p] || PROVIDER_DEFAULTS.gemini;
      if (p === 'gateway') {
        aiGatewayFields.style.display = 'block';
        aiKeyGroup.style.display = 'none';
        aiModelGroup.style.display = 'none';
        aiBaseUrlGroup.style.display = 'none';
      } else {
        aiGatewayFields.style.display = 'none';
        aiKeyGroup.style.display = 'block';
        aiModelGroup.style.display = 'block';
        aiBaseUrlGroup.style.display = (p === 'custom') ? 'block' : 'none';
        aiKey.placeholder = def.keyPlaceholder;
        if (!aiModel.value || aiModel.value === '' ||
            Object.values(PROVIDER_DEFAULTS).some(d => d.model === aiModel.value)) {
          aiModel.value = def.model;
        }
        // Refresh model suggestion list
        if (aiModelSuggestions) {
          aiModelSuggestions.innerHTML = '';
          (def.models || []).forEach(m => {
            const o = document.createElement('option');
            o.value = m;
            aiModelSuggestions.appendChild(o);
          });
        }
      }
      // Provider-aware system-instruction hint
      const hintEl = document.getElementById('ai-instruction-hint-text');
      if (hintEl) {
        if (p === 'gateway') {
          hintEl.innerHTML =
            '💡 Gateway 모드: 비워두면 <strong>agent의 내장 지침</strong>이 사용됩니다. ' +
            '입력 시 그 값으로 <strong>덮어쓰기</strong>됩니다.';
        } else {
          hintEl.innerHTML =
            '💡 비워두면 기본 페르소나(MySQL DBA · ERD 모드 시 아키텍트)가 자동 적용됩니다. ' +
            '입력 시 <strong>기본 지침을 완전히 대체</strong>합니다 (추가 아님).';
        }
      }
      checkAiState();
    }

    function getGatewayParams() {
      return {
        gateway_url:   (document.getElementById('ai-gateway-url').value || '').trim(),
        client_id:     (document.getElementById('ai-client-id').value || '').trim(),
        client_secret: (document.getElementById('ai-client-secret').value || '').trim(),
        agent_id:      (document.getElementById('ai-agent-id').value || '').trim(),
        agent_code:    (document.getElementById('ai-agent-code').value || '').trim(),
        user_id:       (document.getElementById('ai-user-id').value || '').trim(),
      };
    }

    function aiIsConfigured() {
      const p = aiProvider.value;
      if (p === 'gateway') {
        const gp = getGatewayParams();
        return !!(gp.gateway_url && gp.client_id && gp.client_secret && gp.agent_id && gp.agent_code);
      }
      if (p === 'custom') {
        return (document.getElementById('ai-base-url').value || '').trim().length > 0;
      }
      return aiKey.value.trim().length > 0;
    }

    function checkAiState() {
      const ok = aiIsConfigured();
      aiChatInput.disabled = !ok;
      btnSendChat.disabled = !ok;
      if (!ok) {
        const p = aiProvider.value;
        if (p === 'gateway') {
          aiChatInput.placeholder = 'Please configure Gateway settings first!';
        } else if (p === 'custom') {
          aiChatInput.placeholder = 'Please configure Base URL first!';
        } else {
          aiChatInput.placeholder = 'Please enter an API Key in AI Settings first!';
        }
      } else {
        aiChatInput.placeholder = 'Type your tuning question here... (e.g. 이 쿼리에 적절한 인덱스를 추천해줘)';
      }
    }

    aiProvider.addEventListener('change', applyProviderUi);
    aiKey.addEventListener('input', checkAiState);
    ['ai-base-url','ai-gateway-url','ai-client-id','ai-client-secret','ai-agent-id','ai-agent-code']
      .forEach(id => {
        const el = document.getElementById(id);
        if (el) el.addEventListener('input', checkAiState);
      });
    // Initial setup
    applyProviderUi();

    // --- AI Connection Test ---
    const btnTestAi = document.getElementById('btn-test-ai');
    const aiTestDot = document.getElementById('ai-test-dot');
    const aiTestText = document.getElementById('ai-test-text');
    const aiTestDetails = document.getElementById('ai-test-details');
    const aiTimeoutInput = document.getElementById('ai-timeout');

    function getAiTimeoutSec() {
      const v = parseInt(aiTimeoutInput && aiTimeoutInput.value || '90', 10);
      if (!isFinite(v) || v <= 0) return 90;
      return Math.max(10, Math.min(300, v));
    }

    function buildAiPayloadBase() {
      const provider = aiProvider.value;
      const payload = {
        provider: provider,
        model: aiModel.value,
        api_key: aiKey.value.trim(),
        timeout: getAiTimeoutSec(),
      };
      if (provider === 'custom') {
        payload.base_url = (document.getElementById('ai-base-url').value || '').trim();
      }
      if (provider === 'gateway') {
        payload.gateway_params = getGatewayParams();
      }
      return payload;
    }

    async function testAi() {
      if (!aiIsConfigured()) {
        alert('AI Settings를 먼저 채워주세요.');
        return;
      }
      const origText = btnTestAi.textContent;
      btnTestAi.disabled = true;
      btnTestAi.textContent = '⏳ 테스트 중...';
      aiTestDot.className = 'dot';
      aiTestText.textContent = 'Testing...';
      aiTestDetails.textContent = '';

      const payload = buildAiPayloadBase();
      // Cap the test-specific timeout so users get fast feedback on bad creds
      payload.timeout = Math.min(getAiTimeoutSec(), 30);

      const started = Date.now();
      try {
        const resp = await fetch('/api/ai_test', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        const data = await resp.json();
        const elapsed = data.elapsed_ms || (Date.now() - started);
        if (data.status === 'ok') {
          aiTestDot.className = 'dot connected';
          aiTestText.textContent = `✓ 연결 OK (${elapsed} ms)`;
          aiTestDetails.innerHTML =
            `Provider: ${data.provider}<br>` +
            `Model: ${data.model || '-'}<br>` +
            `Reply: <code>${(data.reply_preview || '').replace(/</g, '&lt;')}</code>`;
        } else {
          aiTestDot.className = 'dot';
          aiTestText.textContent = '✗ 연결 실패';
          aiTestDetails.textContent = data.error || 'Unknown error';
        }
      } catch (e) {
        aiTestDot.className = 'dot';
        aiTestText.textContent = '✗ 네트워크 오류';
        aiTestDetails.textContent = e.message;
      } finally {
        btnTestAi.disabled = false;
        btnTestAi.textContent = origText;
      }
    }

    if (btnTestAi) btnTestAi.addEventListener('click', testAi);

    // --- AI Profiles (save / load / import / export) ---
    const aiProfileSelect = document.getElementById('ai-profile-select');
    const aiProfileNameInput = document.getElementById('ai-profile-name');
    const btnAiProfileSave = document.getElementById('btn-ai-profile-save');
    const btnAiProfileDelete = document.getElementById('btn-ai-profile-delete');
    const btnAiProfileReload = document.getElementById('btn-ai-profile-reload');
    const aiProfilePathEl = document.getElementById('ai-profile-path');
    const aiProfilePathInput = document.getElementById('ai-profile-path-input');
    const aiProfilePathStatus = document.getElementById('ai-profile-path-status');
    const btnAiProfilePathDefault = document.getElementById('btn-ai-profile-path-default');
    const btnAiProfileImport = document.getElementById('btn-ai-profile-import');
    const btnAiProfileExport = document.getElementById('btn-ai-profile-export');
    const aiProfileImportInput = document.getElementById('ai-profile-import-input');

    const AI_PROFILE_PATH_LS_KEY = 'mysql_sqlparser:ai_profile_path';

    let knownAiProfiles = [];

    function getCustomAiPath() {
      return (aiProfilePathInput && aiProfilePathInput.value || '').trim();
    }

    function setAiPathStatus(text, color) {
      if (!aiProfilePathStatus) return;
      aiProfilePathStatus.textContent = text || '';
      aiProfilePathStatus.style.color = color || 'var(--text-muted)';
    }

    function populateAiProfileSelect(selectedName) {
      const cur = selectedName !== undefined ? selectedName : aiProfileSelect.value;
      aiProfileSelect.innerHTML = '<option value="">-- 선택 또는 신규 입력 --</option>';
      knownAiProfiles.forEach(p => {
        const opt = document.createElement('option');
        opt.value = p.name;
        opt.textContent = p.name + (p.provider ? ` (${p.provider})` : '');
        if (p.name === cur) opt.selected = true;
        aiProfileSelect.appendChild(opt);
      });
      btnAiProfileDelete.disabled = !aiProfileSelect.value;
    }

    async function loadAiProfiles(selectedName) {
      try {
        const customPath = getCustomAiPath();
        const url = customPath
          ? '/api/ai_profiles?path=' + encodeURIComponent(customPath)
          : '/api/ai_profiles';
        const resp = await fetch(url);
        const data = await resp.json();
        knownAiProfiles = Array.isArray(data.profiles) ? data.profiles : [];
        if (aiProfilePathEl) aiProfilePathEl.textContent = data.path || '-';
        if (typeof data.exists === 'boolean') {
          setAiPathStatus(data.exists ? '(파일 존재)' : '(파일 없음 — 저장 시 생성)',
                          data.exists ? 'var(--success)' : 'var(--warning)');
        }
        try {
          if (customPath) {
            localStorage.setItem(AI_PROFILE_PATH_LS_KEY, customPath);
          } else {
            localStorage.removeItem(AI_PROFILE_PATH_LS_KEY);
          }
        } catch (e) { /* ignore */ }
        populateAiProfileSelect(selectedName);
      } catch (e) {
        console.warn('Failed to load AI profiles:', e);
        setAiPathStatus('(로드 실패: ' + e.message + ')', 'var(--danger)');
      }
    }

    function applyAiProfileToForm(profileName) {
      const prof = knownAiProfiles.find(p => p.name === profileName);
      if (!prof) return;
      // Provider must be set first so applyProviderUi shows the right fields
      if (aiProvider) aiProvider.value = prof.provider || 'gemini';
      if (aiModel) aiModel.value = prof.model || '';
      if (aiKey) aiKey.value = prof.api_key || '';
      const baseUrl = document.getElementById('ai-base-url');
      if (baseUrl) baseUrl.value = prof.base_url || '';
      // Gateway fields
      const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v || ''; };
      setVal('ai-gateway-url',   prof.gateway_url);
      setVal('ai-client-id',     prof.client_id);
      setVal('ai-client-secret', prof.client_secret);
      setVal('ai-agent-id',      prof.agent_id);
      setVal('ai-agent-code',    prof.agent_code);
      setVal('ai-user-id',       prof.user_id);
      if (aiInstruction) aiInstruction.value = prof.instruction || '';
      // Mirror the profile name so 💾 overwrites the same entry directly
      if (aiProfileNameInput) aiProfileNameInput.value = profileName;
      // Refresh provider-driven UI visibility + connection-state hint
      applyProviderUi();
    }

    aiProfileSelect.addEventListener('change', () => {
      const name = aiProfileSelect.value;
      btnAiProfileDelete.disabled = !name;
      if (name) {
        applyAiProfileToForm(name);
      } else if (aiProfileNameInput) {
        aiProfileNameInput.value = '';
      }
    });

    btnAiProfileSave.addEventListener('click', async () => {
      const name = (aiProfileNameInput && aiProfileNameInput.value || '').trim();
      if (!name) {
        alert('AI 프로파일 이름을 입력해 주세요.');
        if (aiProfileNameInput) aiProfileNameInput.focus();
        return;
      }
      const existing = knownAiProfiles.find(p => p.name === name);
      if (existing) {
        if (!confirm(`"${name}" AI 프로파일이 이미 존재합니다. 덮어쓸까요?`)) return;
      }
      const payload = {
        name: name,
        path: getCustomAiPath(),
        provider:      aiProvider.value,
        model:         aiModel.value,
        api_key:       aiKey.value,
        base_url:      (document.getElementById('ai-base-url').value || ''),
        instruction:   aiInstruction.value,
        gateway_url:   (document.getElementById('ai-gateway-url').value || ''),
        client_id:     (document.getElementById('ai-client-id').value || ''),
        client_secret: (document.getElementById('ai-client-secret').value || ''),
        agent_id:      (document.getElementById('ai-agent-id').value || ''),
        agent_code:    (document.getElementById('ai-agent-code').value || ''),
        user_id:       (document.getElementById('ai-user-id').value || ''),
      };

      const origText = btnAiProfileSave.textContent;
      btnAiProfileSave.disabled = true;
      btnAiProfileSave.textContent = '저장 중...';
      try {
        const resp = await fetch('/api/ai_profiles/save', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        const data = await resp.json();
        if (data.status === 'ok') {
          knownAiProfiles = Array.isArray(data.profiles) ? data.profiles : [];
          if (aiProfilePathEl) aiProfilePathEl.textContent = data.path || '-';
          setAiPathStatus('(저장됨)', 'var(--success)');
          populateAiProfileSelect(name);
          btnAiProfileSave.textContent = '✓ 저장됨';
          setTimeout(() => { btnAiProfileSave.textContent = origText; }, 1200);
        } else {
          alert('저장 실패: ' + (data.error || '알 수 없는 오류'));
          btnAiProfileSave.textContent = origText;
        }
      } catch (e) {
        alert('네트워크 오류: ' + e.message);
        btnAiProfileSave.textContent = origText;
      } finally {
        btnAiProfileSave.disabled = false;
      }
    });

    btnAiProfileDelete.addEventListener('click', async () => {
      const name = aiProfileSelect.value;
      if (!name) return;
      if (!confirm(`AI 프로파일 "${name}"을(를) 삭제하시겠습니까?`)) return;
      try {
        const resp = await fetch('/api/ai_profiles/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name, path: getCustomAiPath() }),
        });
        const data = await resp.json();
        knownAiProfiles = Array.isArray(data.profiles) ? data.profiles : [];
        populateAiProfileSelect('');
        if (aiProfileNameInput) aiProfileNameInput.value = '';
      } catch (e) {
        alert('네트워크 오류: ' + e.message);
      }
    });

    btnAiProfileReload.addEventListener('click', () => loadAiProfiles(aiProfileSelect.value));

    if (aiProfilePathInput) {
      aiProfilePathInput.addEventListener('change', () => loadAiProfiles());
      aiProfilePathInput.addEventListener('blur', () => loadAiProfiles());
      aiProfilePathInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          loadAiProfiles();
        }
      });
    }

    if (btnAiProfilePathDefault) {
      btnAiProfilePathDefault.addEventListener('click', () => {
        if (aiProfilePathInput) aiProfilePathInput.value = '';
        loadAiProfiles();
      });
    }

    if (btnAiProfileImport && aiProfileImportInput) {
      btnAiProfileImport.addEventListener('click', () => aiProfileImportInput.click());
      aiProfileImportInput.addEventListener('change', () => {
        const file = aiProfileImportInput.files && aiProfileImportInput.files[0];
        if (!file) return;
        if (file.size > 2 * 1024 * 1024) {
          alert('JSON 파일이 너무 큽니다 (최대 2MB).');
          aiProfileImportInput.value = '';
          return;
        }
        const merge = confirm(
          `"${file.name}" 을 현재 경로에 적용합니다.\n\n` +
          `[확인]  현재 AI 프로파일과 병합 (이름이 같으면 업로드한 것이 우선)\n` +
          `[취소]  현재 AI 프로파일을 완전히 교체`
        );
        const finalMode = merge ? 'merge' : (
          confirm('현재 경로의 모든 AI 프로파일을 업로드한 파일로 교체합니다. 계속할까요?') ? 'replace' : null
        );
        if (!finalMode) {
          aiProfileImportInput.value = '';
          return;
        }
        const reader = new FileReader();
        reader.onload = async (e) => {
          const jsonText = e.target.result || '';
          try {
            const resp = await fetch('/api/ai_profiles/import', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                json_text: jsonText,
                path: getCustomAiPath(),
                mode: finalMode,
              }),
            });
            const data = await resp.json();
            if (data.status === 'ok') {
              knownAiProfiles = Array.isArray(data.profiles) ? data.profiles : [];
              if (aiProfilePathEl) aiProfilePathEl.textContent = data.path || '-';
              setAiPathStatus(`(${finalMode === 'merge' ? '병합' : '교체'} 완료: ${data.imported || 0}개)`, 'var(--success)');
              populateAiProfileSelect('');
            } else {
              alert('불러오기 실패: ' + (data.error || '알 수 없는 오류'));
            }
          } catch (err) {
            alert('네트워크 오류: ' + err.message);
          } finally {
            aiProfileImportInput.value = '';
          }
        };
        reader.onerror = () => {
          alert('파일 읽기 실패.');
          aiProfileImportInput.value = '';
        };
        reader.readAsText(file, 'utf-8');
      });
    }

    if (btnAiProfileExport) {
      btnAiProfileExport.addEventListener('click', () => {
        const customPath = getCustomAiPath();
        const url = customPath
          ? '/api/ai_profiles/export?path=' + encodeURIComponent(customPath)
          : '/api/ai_profiles/export';
        const a = document.createElement('a');
        a.href = url;
        a.style.display = 'none';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
      });
    }

    if (aiProfileNameInput) {
      aiProfileNameInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          btnAiProfileSave.click();
        }
      });
    }

    // Restore last-used AI profile path from localStorage
    try {
      const savedPath = localStorage.getItem(AI_PROFILE_PATH_LS_KEY);
      if (savedPath && aiProfilePathInput) aiProfilePathInput.value = savedPath;
    } catch (e) { /* ignore */ }
    loadAiProfiles();

    function appendChatMessage(sender, text) {
      // Remove placeholder first
      const noRes = aiChatLog.querySelector('.no-result');
      if (noRes) noRes.remove();

      const bubble = document.createElement('div');
      bubble.className = sender === 'ai' ? 'ai-msg' : 'user-msg';
      bubble.innerHTML = `
        <div style="font-weight:600; font-size:11px; color:var(--text-muted); margin-bottom:4px;">${sender === 'ai' ? '🤖 MySQL AI Tuning Assistant' : '👤 User'}</div>
        <div style="white-space:pre-wrap; line-height:1.6; font-size:13px;">${htmlEscape(text)}</div>
      `;
      aiChatLog.appendChild(bubble);
      aiChatLog.scrollTop = aiChatLog.scrollHeight;
    }

    function htmlEscape(str) {
      return str
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
    }

    // Inflight AI request handle so the user can cancel mid-stream
    let currentAiAbort = null;
    let currentAiTickTimer = null;

    function stopAiTicker() {
      if (currentAiTickTimer) {
        clearInterval(currentAiTickTimer);
        currentAiTickTimer = null;
      }
    }

    function clearAiLoadingBubble() {
      stopAiTicker();
      const ld = document.getElementById('ai-loading-bubble');
      if (ld) ld.remove();
    }

    async function sendChat(customText = null, options = {}) {
      const text = customText || aiChatInput.value.trim();
      if (!text) return;
      // Prevent overlapping AI calls — user must cancel current one first
      if (currentAiAbort) {
        const ok = confirm('이미 진행 중인 AI 요청이 있습니다. 취소하고 새로 보낼까요?');
        if (!ok) return;
        currentAiAbort.abort();
        await new Promise(r => setTimeout(r, 50));
      }

      if (!customText) aiChatInput.value = '';
      appendChatMessage('user', text);

      // Loading bubble with elapsed-time + inline Cancel button
      const startedAt = Date.now();
      const loader = document.createElement('div');
      loader.className = 'ai-msg';
      loader.id = 'ai-loading-bubble';
      loader.innerHTML = `
        <div style="font-weight:600; font-size:11px; color:var(--text-muted); margin-bottom:4px;">🤖 MySQL AI Tuning Assistant</div>
        <div style="display:flex; align-items:center; gap:10px;">
          <div class="spinner"></div>
          <span style="color:var(--text-muted); font-size:12px;">
            생각 중... <span id="ai-elapsed">0.0s</span> / 한도 <span id="ai-budget">${getAiTimeoutSec()}s</span>
          </span>
          <button type="button" id="btn-cancel-ai-inline" class="btn-secondary"
                  style="padding:2px 10px; font-size:11px; color:#ff7b72; border-color:rgba(218,54,55,.4);">
            ✕ 취소
          </button>
        </div>
      `;
      aiChatLog.appendChild(loader);
      aiChatLog.scrollTop = aiChatLog.scrollHeight;

      // Tick elapsed-time label every 100ms
      const elapsedEl = document.getElementById('ai-elapsed');
      currentAiTickTimer = setInterval(() => {
        const el = document.getElementById('ai-elapsed');
        if (el) el.textContent = ((Date.now() - startedAt) / 1000).toFixed(1) + 's';
      }, 100);

      // Set up AbortController + client-side hard timeout
      currentAiAbort = new AbortController();
      const timeoutSec = getAiTimeoutSec();
      // Give the server ~5s headroom over its own internal timeout
      const clientTimeoutMs = (timeoutSec + 5) * 1000;
      const clientTimeoutId = setTimeout(() => {
        if (currentAiAbort) currentAiAbort.abort('timeout');
      }, clientTimeoutMs);

      // Wire the inline cancel button
      const cancelBtn = document.getElementById('btn-cancel-ai-inline');
      if (cancelBtn) {
        cancelBtn.addEventListener('click', () => {
          if (currentAiAbort) currentAiAbort.abort('user-cancel');
        });
      }
      // Top "Cancel" button (next to Run/Explain etc.) also cancels AI when an AI request is inflight
      if (btnCancel) btnCancel.style.display = 'inline-block';

      // Build payload
      const provider = aiProvider.value;
      const payload = {
        message: text,
        provider: provider,
        model: aiModel.value,
        api_key: aiKey.value.trim(),
        instruction: aiInstruction.value.trim(),
        sql: sqlInput.value,
        plan: lastExplainPlanText,
        timeout: timeoutSec,
      };
      if (provider === 'custom') {
        payload.base_url = (document.getElementById('ai-base-url').value || '').trim();
      }
      if (provider === 'gateway') {
        payload.gateway_params = getGatewayParams();
      }
      if (options.includeErd && lastErdMermaidText) {
        payload.erd = lastErdMermaidText;
        payload.relationships = lastErdRelationships;
        payload.digest_stats = lastErdDigestStats;
      }

      try {
        const response = await fetch('/api/ai_chat', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          signal: currentAiAbort.signal,
        });
        const data = await response.json();
        clearAiLoadingBubble();
        const elapsedSec = ((Date.now() - startedAt) / 1000).toFixed(1);

        if (data.error) {
          appendChatMessage('ai', `⚠️ Error (${elapsedSec}s): ${data.error}`);
        } else {
          appendChatMessage('ai', data.reply);
        }
      } catch (e) {
        clearAiLoadingBubble();
        const elapsedSec = ((Date.now() - startedAt) / 1000).toFixed(1);
        if (e.name === 'AbortError') {
          // Distinguish client timeout vs user-cancel by checking elapsed against budget
          const wasTimeout = (Date.now() - startedAt) >= clientTimeoutMs - 200;
          appendChatMessage('ai', wasTimeout
            ? `⏱ 타임아웃 (${elapsedSec}s) — AI Settings의 "응답 타임아웃"을 늘려보세요.`
            : `✕ 사용자가 요청을 취소했습니다. (${elapsedSec}s)`);
        } else {
          appendChatMessage('ai', `Network error (${elapsedSec}s): ${e.message}`);
        }
      } finally {
        clearTimeout(clientTimeoutId);
        currentAiAbort = null;
        if (btnCancel && !isRunning) btnCancel.style.display = 'none';
      }
    }

    btnSendChat.addEventListener('click', () => {
      // Auto-attach ERD context when the user types from the chat input while
      // an ERD is already loaded — saves a copy-paste step
      sendChat(null, { includeErd: !!lastErdMermaidText });
    });
    aiChatInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        sendChat(null, { includeErd: !!lastErdMermaidText });
      }
    });

    btnQuickAnalyze.addEventListener('click', () => {
      if (!aiIsConfigured()) {
        alert('AI Settings 탭에서 선택한 AI Provider 설정을 먼저 완성해 주세요.');
        return;
      }
      // Context-aware quick analyze:
      // - When the ERD tab is active and ERD exists → analyze the ERD
      // - Otherwise → analyze the latest plan (legacy behavior)
      const erdTabActive = document.getElementById('tab-erd') &&
                           document.getElementById('tab-erd').classList.contains('active');
      if (erdTabActive && lastErdMermaidText) {
        switchTab('tab-aichat');
        const prompt = lastErdDigestMode
          ? "⚡ Run AI Analysis (ERD · Digest 모드): 운영 트래픽으로부터 추론된 논리적 ERD와 빈도 정보를 바탕으로, 정합성·인덱스·정규화 관점에서 종합 분석해 줘."
          : "⚡ Run AI Analysis (ERD): 입력 SQL로부터 추출된 논리적 ERD를 바탕으로, 정합성·인덱스·정규화 관점에서 종합 분석해 줘.";
        sendChat(prompt, { includeErd: true });
      } else {
        switchTab('tab-aichat');
        sendChat("⚡ Run AI Analysis: 직전의 쿼리와 실행 계획을 종합 분석해 줘.");
      }
    });

    // Exposed for the dynamically-rendered ERD result panel button
    window.analyzeErdWithAi = function() {
      if (!aiIsConfigured()) {
        alert('AI Settings 탭에서 선택한 AI Provider 설정을 먼저 완성해 주세요.');
        return;
      }
      if (!lastErdMermaidText) {
        alert('먼저 📐 논리 ERD 버튼으로 ERD를 생성해 주세요.');
        return;
      }
      switchTab('tab-aichat');
      const prompt = lastErdDigestMode
        ? "📐 이 논리적 ERD(Digest 모드, 운영 트래픽 기반)를 분석해 주세요. 정합성, 정규화 위반, 인덱스 권장, 명명 규칙 일관성, 이상 관계 패턴을 우선 짚어 주세요."
        : "📐 이 논리적 ERD를 분석해 주세요. 정합성, 정규화 위반, 인덱스 권장, 명명 규칙 일관성, 이상 관계 패턴을 우선 짚어 주세요.";
      sendChat(prompt, { includeErd: true });
    };

    // DDL Viewer Helper functions
    window.openDdlFromBtn = function(btn) {
      const name = btn.getAttribute('data-obj-name');
      const ddl = btn.getAttribute('data-ddl');
      showDdl(name, ddl);
    };

    window.showDdl = function(objName, ddlText) {
      document.getElementById('ddl-modal-title').textContent = '📜 DDL 정의: ' + objName;
      document.getElementById('ddl-modal-code').textContent = ddlText || 'DDL 정보를 가져올 수 없습니다.';
      document.getElementById('ddl-modal').style.display = 'flex';
    };

    window.closeDdlModal = function() {
      document.getElementById('ddl-modal').style.display = 'none';
    };

    // Run connection test silently on load if fields are populated
    testConnection(false);
  </script>

  <!-- DDL Viewer Modal -->
  <div id="ddl-modal" style="display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(0,0,0,0.75); z-index:9999; align-items:center; justify-content:center;">
    <div style="background:var(--surface); border:1px solid var(--border); border-radius:12px; width:700px; max-width:90%; display:flex; flex-direction:column; max-height:80%; box-shadow: 0 8px 32px rgba(0,0,0,0.5);">
      <div style="padding:16px; border-bottom:1px solid var(--border); display:flex; justify-content:space-between; align-items:center;">
        <span id="ddl-modal-title" style="font-weight:bold; font-size:14px; color:var(--text);">DDL Script Viewer</span>
        <button type="button" onclick="closeDdlModal()" style="background:none; border:none; color:var(--text-muted); cursor:pointer; font-size:20px; line-height:1;">&times;</button>
      </div>
      <div style="padding:16px; overflow-y:auto; flex:1; background:#090d13;">
        <pre id="ddl-modal-code" class="sql-block" style="margin:0; white-space:pre-wrap; word-break:break-all; font-size:12px; line-height:1.6; color:#e6edf3; font-family: var(--font-mono);"></pre>
      </div>
      <div style="padding:12px; border-top:1px solid var(--border); text-align:right; background:var(--surface);">
        <button type="button" onclick="closeDdlModal()" class="btn-secondary" style="padding:6px 16px; font-size:12px;">Close</button>
      </div>
    </div>
  </div>
</body>
</html>
"""

# --- BACKEND LOGIC ---
if FLASK_AVAILABLE:
    app = Flask(__name__)

    @app.route("/test_connection", methods=["POST"])
    def test_connection():
        data = request.json
        cfg = MySQLConfig(
            host=data.get("db_host") or "localhost",
            port=data.get("db_port") or "3306",
            database=data.get("db_schema") or "",
            user=data.get("db_user") or "root",
            password=data.get("db_password") or ""
        )
        db_info = get_db_info(cfg)
        return {
            "connected": db_info.connected,
            "db_name": db_info.db_name,
            "version": db_info.version,
            "error": db_info.error,
            "host": cfg.host,
            "connect_target": cfg.connect_target,
            "user": cfg.user,
            "connection_id": db_info.connection_id,
        }

    # ── Connection Profiles ───────────────────────────────────────────────
    @app.route("/api/profiles", methods=["GET"])
    def api_profiles_list():
        # Path may be passed via ?path=... so the UI can switch storage location
        custom_path = request.args.get('path', '').strip()
        resolved = _resolve_profiles_path(custom_path) if custom_path else _profiles_path()
        return {
            "profiles": load_profiles(resolved),
            "path": resolved,
            "default_path": _profiles_path(),
            "exists": os.path.isfile(resolved),
        }

    @app.route("/api/profiles/save", methods=["POST"])
    def api_profiles_save():
        data = request.json or {}
        custom_path = (data.get('path') or '').strip()
        target = _resolve_profiles_path(custom_path) if custom_path else _profiles_path()
        result = save_profile({
            'name': data.get('name'),
            'host': data.get('db_host'),
            'port': data.get('db_port'),
            'database': data.get('db_schema'),
            'user': data.get('db_user'),
            'password': data.get('db_password'),
        }, path=target)
        if result.get('status') == 'error':
            return result, 400
        result['profiles'] = load_profiles(target)
        result['path'] = target
        result['default_path'] = _profiles_path()
        return result

    @app.route("/api/profiles/delete", methods=["POST"])
    def api_profiles_delete():
        data = request.json or {}
        name = (data.get('name') or '').strip()
        if not name:
            return {'status': 'error', 'error': 'name required'}, 400
        custom_path = (data.get('path') or '').strip()
        target = _resolve_profiles_path(custom_path) if custom_path else _profiles_path()
        result = delete_profile(name, path=target)
        result['profiles'] = load_profiles(target)
        result['path'] = target
        result['default_path'] = _profiles_path()
        return result

    @app.route("/api/profiles/import", methods=["POST"])
    def api_profiles_import():
        """Replace or merge the profiles file at `path` with uploaded JSON text."""
        data = request.json or {}
        json_text = data.get('json_text', '') or ''
        custom_path = (data.get('path') or '').strip()
        mode = (data.get('mode') or 'replace').lower()
        if mode not in ('replace', 'merge'):
            mode = 'replace'
        target = _resolve_profiles_path(custom_path) if custom_path else _profiles_path()
        result = import_profiles_json(json_text, target_path=target, mode=mode)
        if result.get('status') == 'error':
            return result, 400
        result['profiles'] = load_profiles(target)
        result['path'] = target
        result['default_path'] = _profiles_path()
        return result

    @app.route("/api/profiles/export", methods=["GET"])
    def api_profiles_export():
        """Stream the current profiles JSON as a downloadable file."""
        custom_path = request.args.get('path', '').strip()
        target = _resolve_profiles_path(custom_path) if custom_path else _profiles_path()
        try:
            if os.path.isfile(target):
                with open(target, 'r', encoding='utf-8') as f:
                    body = f.read()
            else:
                # Synthesize an empty doc so the user still gets a valid file
                body = json.dumps({'_note': _PROFILES_NOTE, 'profiles': []},
                                  indent=2, ensure_ascii=False)
        except Exception as e:
            return {'status': 'error', 'error': str(e)}, 500

        from flask import Response
        from datetime import datetime as _dt
        stamp = _dt.now().strftime('%Y%m%d_%H%M%S')
        filename = f"connection_profiles_{stamp}.json"
        resp = Response(body, mimetype='application/json; charset=utf-8')
        resp.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
        return resp

# ── AI Profiles ───────────────────────────────────────────────────────
    @app.route("/api/ai_profiles", methods=["GET"])
    def api_ai_profiles_list():
        custom_path = request.args.get('path', '').strip()
        resolved = _resolve_ai_profiles_path(custom_path) if custom_path else _ai_profiles_path()
        return {
            "profiles": load_ai_profiles(resolved),
            "path": resolved,
            "default_path": _ai_profiles_path(),
            "exists": os.path.isfile(resolved),
        }

    @app.route("/api/ai_profiles/save", methods=["POST"])
    def api_ai_profiles_save():
        data = request.json or {}
        custom_path = (data.get('path') or '').strip()
        target = _resolve_ai_profiles_path(custom_path) if custom_path else _ai_profiles_path()
        # Pluck only known fields so we don't accidentally store arbitrary client data
        payload = {'name': data.get('name')}
        for f in _AI_PLAIN_FIELDS:
            payload[f] = data.get(f, '')
        for f in _AI_SENSITIVE_FIELDS:
            payload[f] = data.get(f, '')
        result = save_ai_profile(payload, path=target)
        if result.get('status') == 'error':
            return result, 400
        result['profiles'] = load_ai_profiles(target)
        result['path'] = target
        result['default_path'] = _ai_profiles_path()
        return result

    @app.route("/api/ai_profiles/delete", methods=["POST"])
    def api_ai_profiles_delete():
        data = request.json or {}
        name = (data.get('name') or '').strip()
        if not name:
            return {'status': 'error', 'error': 'name required'}, 400
        custom_path = (data.get('path') or '').strip()
        target = _resolve_ai_profiles_path(custom_path) if custom_path else _ai_profiles_path()
        result = delete_ai_profile(name, path=target)
        result['profiles'] = load_ai_profiles(target)
        result['path'] = target
        result['default_path'] = _ai_profiles_path()
        return result

    @app.route("/api/ai_profiles/import", methods=["POST"])
    def api_ai_profiles_import():
        data = request.json or {}
        json_text = data.get('json_text', '') or ''
        custom_path = (data.get('path') or '').strip()
        mode = (data.get('mode') or 'replace').lower()
        if mode not in ('replace', 'merge'):
            mode = 'replace'
        target = _resolve_ai_profiles_path(custom_path) if custom_path else _ai_profiles_path()
        result = import_ai_profiles_json(json_text, target_path=target, mode=mode)
        if result.get('status') == 'error':
            return result, 400
        result['profiles'] = load_ai_profiles(target)
        result['path'] = target
        result['default_path'] = _ai_profiles_path()
        return result

    @app.route("/api/ai_profiles/export", methods=["GET"])
    def api_ai_profiles_export():
        custom_path = request.args.get('path', '').strip()
        target = _resolve_ai_profiles_path(custom_path) if custom_path else _ai_profiles_path()
        try:
            if os.path.isfile(target):
                with open(target, 'r', encoding='utf-8') as f:
                    body = f.read()
            else:
                body = json.dumps({'_note': _AI_PROFILES_NOTE, 'ai_profiles': []},
                                  indent=2, ensure_ascii=False)
        except Exception as e:
            return {'status': 'error', 'error': str(e)}, 500

        from flask import Response
        from datetime import datetime as _dt
        stamp = _dt.now().strftime('%Y%m%d_%H%M%S')
        filename = f"ai_profiles_{stamp}.json"
        resp = Response(body, mimetype='application/json; charset=utf-8')
        resp.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
        return resp

    def _parse_date(val_str):
        for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"]:
            try:
                return datetime.strptime(val_str, fmt)
            except ValueError:
                continue
        return val_str

    # ── Read-only SQL Guard ──────────────────────────────────────────────
    # Only diagnostic / read / session-tuning statements are allowed to execute.
    # DML / DDL / DCL / TCL / procedural statements are blocked at the route
    # level so accidental destructive SQL never reaches the database.

    _SQL_ALLOWED_FIRST_KEYWORDS = {
        'SELECT', 'WITH',
        'SET',
        'SHOW', 'DESC', 'DESCRIBE', 'EXPLAIN', 'USE',
    }
    _SQL_BLOCKED_KEYWORDS = {
        'INSERT': 'INSERT (DML)',
        'UPDATE': 'UPDATE (DML)',
        'DELETE': 'DELETE (DML)',
        'REPLACE': 'REPLACE (DML)',
        'MERGE':  'MERGE (DML)',
        'CREATE': 'CREATE (DDL)',
        'DROP':   'DROP (DDL)',
        'ALTER':  'ALTER (DDL)',
        'TRUNCATE': 'TRUNCATE (DDL)',
        'RENAME': 'RENAME (DDL)',
        'GRANT':  'GRANT (DCL)',
        'REVOKE': 'REVOKE (DCL)',
        'CALL':   'CALL (Procedure)',
        'EXEC':   'EXEC (Procedure)',
        'EXECUTE': 'EXECUTE (Procedure)',
        'LOAD':   'LOAD',
        'LOCK':   'LOCK',
        'UNLOCK': 'UNLOCK',
        'COMMIT': 'COMMIT (TCL)',
        'ROLLBACK': 'ROLLBACK (TCL)',
        'START':  'START TRANSACTION',
        'BEGIN':  'BEGIN (TCL)',
        'SAVEPOINT': 'SAVEPOINT (TCL)',
        'FLUSH':  'FLUSH',
        'RESET':  'RESET',
        'KILL':   'KILL',
        'OPTIMIZE': 'OPTIMIZE TABLE',
        'REPAIR': 'REPAIR TABLE',
        'ANALYZE': 'ANALYZE TABLE',
        'CHECK':  'CHECK TABLE',
        'HANDLER': 'HANDLER',
        'XA':     'XA TRANSACTION',
    }

    def _split_sql_statements(sql):
        """Split a script into top-level statements by semicolon, respecting
        string literals and stripping comments first.
        """
        # Strip block comments and line comments
        s = re.sub(r'/\*.*?\*/', ' ', sql or '', flags=re.DOTALL)
        s = re.sub(r'--[^\n]*', ' ', s)
        stmts = []
        buf = []
        in_str = None
        i = 0
        n = len(s)
        while i < n:
            c = s[i]
            if in_str is not None:
                buf.append(c)
                if c == '\\' and i + 1 < n:
                    buf.append(s[i + 1])
                    i += 2
                    continue
                if c == in_str:
                    in_str = None
            elif c in ("'", '"', '`'):
                in_str = c
                buf.append(c)
            elif c == ';':
                stmt = ''.join(buf).strip()
                if stmt:
                    stmts.append(stmt)
                buf = []
            else:
                buf.append(c)
            i += 1
        last = ''.join(buf).strip()
        if last:
            stmts.append(last)
        return stmts

    def _check_set_scope(stmt: str):
        """Within a SET statement, reject scopes that affect server-wide state.

        Returns (ok, error_message_or_None).
        Blocks:
          - SET GLOBAL / PERSIST / PERSIST_ONLY
          - SET @@GLOBAL.x / @@PERSIST.x / @@PERSIST_ONLY.x
          - SET PASSWORD (credentials)
          - SET RESOURCE GROUP (server-level)
        Allows:
          - SET SESSION / @@SESSION.x / @@x (default session) / @user_var
        """
        upper = stmt.upper()
        # SET <scope> form
        m = re.search(r'^\s*SET\s+(GLOBAL|PERSIST|PERSIST_ONLY|PASSWORD|RESOURCE)\b', upper)
        if m:
            scope = m.group(1)
            label = {
                'GLOBAL':       'SET GLOBAL (서버 전체에 영향)',
                'PERSIST':      'SET PERSIST (서버 재시작 후에도 유지됨)',
                'PERSIST_ONLY': 'SET PERSIST_ONLY (서버 재시작 후에도 유지됨)',
                'PASSWORD':     'SET PASSWORD (계정 자격증명 변경)',
                'RESOURCE':     'SET RESOURCE GROUP',
            }.get(scope, f'SET {scope}')
            return False, label
        # @@GLOBAL.x / @@PERSIST.x / @@PERSIST_ONLY.x (whitespace tolerated)
        if re.search(r'@@\s*(GLOBAL|PERSIST|PERSIST_ONLY)\s*\.', upper):
            return False, '@@GLOBAL./@@PERSIST. 변수 설정 (서버 전체 영향)'
        return True, None

    def _check_sql_safety(sql):
        """Return (is_safe, error_message_or_None).

        Allows only SELECT / WITH / SET / SHOW / DESC / DESCRIBE / EXPLAIN / USE.
        For SET specifically, blocks GLOBAL / PERSIST / PASSWORD scopes that
        affect the whole server.  Multi-statement scripts must have every
        statement pass.
        """
        if not sql or not sql.strip():
            return True, None
        statements = _split_sql_statements(sql)
        for idx, stmt in enumerate(statements):
            m = re.match(r'\s*(\w+)', stmt)
            if not m:
                continue
            first = m.group(1).upper()
            preview = stmt if len(stmt) <= 120 else (stmt[:120] + '…')
            if first in _SQL_BLOCKED_KEYWORDS:
                kind = _SQL_BLOCKED_KEYWORDS[first]
                return False, (
                    f"🔒 보안 정책 위반: {kind} 문장은 실행할 수 없습니다.\n"
                    f"이 도구는 읽기 전용입니다. SELECT / WITH / SET / SHOW / DESCRIBE / EXPLAIN / USE 만 허용됩니다.\n"
                    f"\n차단된 문장 #{idx + 1}: {preview}"
                )
            if first not in _SQL_ALLOWED_FIRST_KEYWORDS:
                return False, (
                    f"🔒 보안 정책: '{first}' 문장은 허용되지 않습니다.\n"
                    f"이 도구는 SELECT / WITH / SET / SHOW / DESCRIBE / EXPLAIN / USE 만 실행할 수 있습니다.\n"
                    f"\n문장 #{idx + 1}: {preview}"
                )
            # Extra scrutiny for SET: block global/persist/password scopes
            if first == 'SET':
                ok, why = _check_set_scope(stmt)
                if not ok:
                    return False, (
                        f"🔒 보안 정책: {why} 는 허용되지 않습니다.\n"
                        f"세션 레벨만 변경 가능합니다. <code>SET SESSION ...</code> 또는 <code>SET @user_var = ...</code>를 사용해 주세요.\n"
                        f"\n차단된 문장 #{idx + 1}: {preview}"
                    )
        return True, None

    def _process_bind_variables(binds):
        """Process incoming binds into correct python types."""
        if not binds:
            return {}
        processed = {}
        for k, item in binds.items():
            t = item.get("type", "VARCHAR2")
            v = item.get("value", "").strip()
            if not v:
                processed[k] = None
            elif t == "NUMBER":
                try:
                    if "." in v:
                        processed[k] = float(v)
                    else:
                        processed[k] = int(v)
                except ValueError:
                    processed[k] = v
            elif t == "DATE":
                processed[k] = _parse_date(v)
            else:
                processed[k] = v
        return processed

    def _get_cfg_from_request():
        data = request.json or {}
        return MySQLConfig(
            host=data.get("db_host") or "localhost",
            port=data.get("db_port") or "3306",
            database=data.get("db_schema") or "",
            user=data.get("db_user") or "root",
            password=data.get("db_password") or ""
        )

    def _mysql_to_positional(sql, processed_binds):
        """Converts named :param binds in SQL to MySQL positional %s format and returns list of values."""
        # Find all :name patterns
        pattern = r':([a-zA-Z0-9_]+)'
        matches = re.findall(pattern, sql)
        
        # Replace :name with %s
        converted_sql = re.sub(pattern, '%s', sql)
        
        values = []
        for m in matches:
            values.append(processed_binds.get(m, None))
            
        return converted_sql, values

    @app.route("/api/parse", methods=["POST"])
    def api_parse():
        data = request.json or {}
        sql = data.get("sql", "").strip()
        if not sql:
            return {"error": "No SQL provided."}

        # ── 1. SQL Formatting ──────────────────────────────────────────────
        formatted = sql
        formatted = re.sub(r'\s+SELECT\s+', '\nSELECT ', formatted, flags=re.IGNORECASE)
        formatted = re.sub(r'\s+FROM\s+', '\nFROM ', formatted, flags=re.IGNORECASE)
        formatted = re.sub(r'\s+WHERE\s+', '\nWHERE ', formatted, flags=re.IGNORECASE)
        formatted = re.sub(r'\s+AND\s+', '\n  AND ', formatted, flags=re.IGNORECASE)
        formatted = re.sub(r'\s+OR\s+', '\n  OR ', formatted, flags=re.IGNORECASE)
        formatted = re.sub(r'\s+GROUP\s+BY\s+', '\nGROUP BY ', formatted, flags=re.IGNORECASE)
        formatted = re.sub(r'\s+ORDER\s+BY\s+', '\nORDER BY ', formatted, flags=re.IGNORECASE)
        formatted = re.sub(r'\s+LEFT\s+JOIN\s+', '\nLEFT JOIN ', formatted, flags=re.IGNORECASE)
        formatted = re.sub(r'\s+INNER\s+JOIN\s+', '\nINNER JOIN ', formatted, flags=re.IGNORECASE)
        formatted = re.sub(r'\s+RIGHT\s+JOIN\s+', '\nRIGHT JOIN ', formatted, flags=re.IGNORECASE)
        formatted = re.sub(r'\s+CROSS\s+JOIN\s+', '\nCROSS JOIN ', formatted, flags=re.IGNORECASE)
        formatted = re.sub(r'\s+JOIN\s+', '\nJOIN ', formatted, flags=re.IGNORECASE)
        formatted = re.sub(r'\s+HAVING\s+', '\nHAVING ', formatted, flags=re.IGNORECASE)
        formatted = re.sub(r'\s+LIMIT\s+', '\nLIMIT ', formatted, flags=re.IGNORECASE)

        sql_panel = (
            "<div class='result-panel'>"
            "<div class='panel-header'><span class='panel-title'>📝 Formatted SQL</span></div>"
            f"<div style='padding: 16px;'><pre class='sql-block'>{html.escape(formatted)}</pre></div>"
            "</div>"
        )

        # ── 2. Object Extraction from SQL ─────────────────────────────
        objects = extract_table_objects(sql)
        func_candidates = extract_function_objects(sql)
        
        tables = []
        seen = set()
        for db, tbl in objects:
            # Reconstruct for metadata lookup: if db is present, use db.table
            full_name = f"{db}.{tbl}" if db else tbl
            if full_name not in seen:
                tables.append(full_name)
                seen.add(full_name)

        if not tables and not func_candidates:
            # No objects found — just return formatted sql
            return {"html": sql_panel}

        # ── 3. Try DB connection to get metadata ──────────────────────────
        cfg = _get_cfg_from_request()
        db_sections_html = ""
        summary_list = [] # List of dict: {"type": ..., "name": ..., "size_mb": ...}

        db_connected = False
        conn_err_msg = ""
        
        try:
            conn = session_state.get_or_create_connection(cfg)
            schema_name = cfg.database or ""
            db_connected = True
        except Exception as conn_err:
            conn_err_msg = str(conn_err)

        if db_connected:
            # Process Tables & Views
            for table_name in tables:
                if "." in table_name:
                    parts = table_name.split(".", 1)
                    t_schema, t_name = parts[0], parts[1]
                else:
                    t_schema = schema_name
                    t_name = table_name

                # Check actual object type & size from INFORMATION_SCHEMA.TABLES
                is_view = False
                data_length = 0
                index_length = 0
                obj_type = "테이블"
                db_found = False

                try:
                    with conn.cursor() as cur:
                        cur.execute("""
                            SELECT TABLE_TYPE, DATA_LENGTH, INDEX_LENGTH 
                            FROM INFORMATION_SCHEMA.TABLES 
                            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
                        """, (t_schema, t_name))
                        row = cur.fetchone()
                        if row:
                            db_found = True
                            raw_type = row[0]
                            data_length = row[1] or 0
                            index_length = row[2] or 0
                            if "VIEW" in raw_type.upper():
                                is_view = True
                                obj_type = "뷰"
                except Exception:
                    pass

                size_str = "none"
                if db_found and not is_view:
                    total_bytes = data_length + index_length
                    size_mb = total_bytes / 1024 / 1024
                    size_str = f"{size_mb:.2f} MB"

                summary_list.append({
                    "type": obj_type,
                    "name": table_name,
                    "size_mb": size_str
                })

                section_html = f"<div style='margin-bottom: 28px;'>"
                icon = "👁️ 뷰" if is_view else "🗂 테이블"
                section_html += (
                    f"<div style='font-size:15px; font-weight:700; color:var(--accent-text);"
                    f" padding: 10px 16px; background: var(--surface-overlay);"
                    f" border-left: 3px solid var(--accent); border-radius: 6px 6px 0 0; margin-bottom:0;'>"
                    f"{icon}: <code style='color:var(--text);'>{html.escape(table_name)}</code></div>"
                )

                if is_view:
                    # View 기본정보 및 DDL 조회
                    comment = "-"
                    ddl_text = ""
                    try:
                        with conn.cursor() as cur:
                            cur.execute("""
                                SELECT TABLE_COMMENT 
                                FROM INFORMATION_SCHEMA.TABLES 
                                WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
                            """, (t_schema, t_name))
                            vi_row = cur.fetchone()
                            comment = vi_row[0] if vi_row else "-"
                            
                            # SHOW CREATE VIEW
                            cur.execute(f"SHOW CREATE VIEW `{t_schema}`.`{t_name}`")
                            show_row = cur.fetchone()
                            if show_row:
                                ddl_text = format_ddl(show_row[1])
                    except Exception:
                        pass

                    ddl_btn = ""
                    if ddl_text:
                        ddl_btn = f"<div style='margin-top:8px;'><button type='button' class='btn-secondary' style='font-size:11px; padding:4px 8px;' data-obj-name='{html.escape(table_name)}' data-ddl='{html.escape(ddl_text)}' onclick='openDdlFromBtn(this)'>📜 DDL 스크립트 보기</button></div>"

                    section_html += (
                        "<div style='padding:12px 16px; background:var(--surface); border:1px solid var(--border); border-radius: 0 0 6px 6px;'>"
                        "<div style='font-size:12px; font-weight:600; color:var(--text-muted); margin-bottom:8px;'>뷰 정보</div>"
                        "<div style='display:grid; grid-template-columns: repeat(auto-fill, minmax(220px,1fr)); gap:8px;'>"
                        "<div style='background:var(--surface-overlay); border-radius:6px; padding:8px 10px;'>"
                        "<div style='font-size:10px; color:var(--text-muted); margin-bottom:2px;'>Type</div>"
                        "<div style='font-size:12px; color:var(--text); font-weight:500;'>VIEW (뷰)</div>"
                        "</div>"
                        "<div style='background:var(--surface-overlay); border-radius:6px; padding:8px 10px;'>"
                        "<div style='font-size:10px; color:var(--text-muted); margin-bottom:2px;'>Comment</div>"
                        "<div style='font-size:12px; color:var(--text); font-weight:500;'>" + html.escape(str(comment or "-")) + "</div>"
                        "</div>"
                        "</div>"
                        f"{ddl_btn}"
                        "</div>"
                    )
                else:
                    # ── 3-1. Table Info ────────────────────────────────────────
                    try:
                        with conn.cursor() as cur:
                            table_info_sql = """
                                SELECT
                                    TABLE_NAME,
                                    ENGINE,
                                    TABLE_ROWS,
                                    AVG_ROW_LENGTH,
                                    DATA_LENGTH,
                                    INDEX_LENGTH,
                                    AUTO_INCREMENT,
                                    TABLE_COLLATION,
                                    CREATE_TIME,
                                    UPDATE_TIME,
                                    TABLE_COMMENT
                                FROM INFORMATION_SCHEMA.TABLES
                                WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
                            """
                            cur.execute(table_info_sql, (t_schema, t_name))
                            ti_row = cur.fetchone()
                            ti_cols = [d[0] for d in cur.description]

                        if ti_row:
                            def fmt_size(b):
                                if b is None: return "N/A"
                                b = int(b)
                                if b >= 1024*1024: return f"{b/1024/1024:.1f} MB"
                                if b >= 1024: return f"{b/1024:.1f} KB"
                                return f"{b} B"

                            ti = dict(zip(ti_cols, ti_row))
                            section_html += (
                                "<div style='padding:12px 16px; background:var(--surface); border:1px solid var(--border); margin-bottom:2px;'>"
                                "<div style='font-size:12px; font-weight:600; color:var(--text-muted); margin-bottom:8px;'>① 테이블 기본 정보</div>"
                                "<div style='display:grid; grid-template-columns: repeat(auto-fill, minmax(220px,1fr)); gap:8px;'>"
                            )
                            info_items = [
                                ("Engine",          ti.get("ENGINE") or "N/A"),
                                ("예상 행 수 (Rows)", f"{int(ti['TABLE_ROWS']):,}" if ti.get("TABLE_ROWS") is not None else "N/A"),
                                ("Avg Row Length",  f"{int(ti['AVG_ROW_LENGTH']):,} B" if ti.get("AVG_ROW_LENGTH") is not None else "N/A"),
                                ("Data Size",       fmt_size(ti.get("DATA_LENGTH"))),
                                ("Index Size",      fmt_size(ti.get("INDEX_LENGTH"))),
                                ("Auto Increment",  str(ti.get("AUTO_INCREMENT") or "N/A")),
                                ("Collation",       ti.get("TABLE_COLLATION") or "N/A"),
                                ("생성 시각",        str(ti.get("CREATE_TIME") or "N/A")),
                                ("마지막 Update",    str(ti.get("UPDATE_TIME") or "N/A")),
                                ("Comment",         ti.get("TABLE_COMMENT") or "-"),
                            ]
                            for label, val in info_items:
                                section_html += (
                                    f"<div style='background:var(--surface-overlay); border-radius:6px; padding:8px 10px;'>"
                                    f"<div style='font-size:10px; color:var(--text-muted); margin-bottom:2px;'>{html.escape(label)}</div>"
                                    f"<div style='font-size:12px; color:var(--text); font-weight:500;'>{html.escape(str(val))}</div>"
                                    f"</div>"
                                )
                            section_html += "</div></div>"
                        else:
                            section_html += f"<div style='padding:10px 16px; color:var(--text-muted); font-size:12px;'>⚠️ 테이블 '{html.escape(table_name)}' 을 현재 DB({html.escape(t_schema)})에서 찾을 수 없습니다.</div>"
                    except Exception as e:
                        section_html += f"<div style='padding:10px 16px; color:#ff7b72; font-size:12px;'>테이블 정보 조회 오류: {html.escape(str(e))}</div>"

                    # ── 3-2. Index Info ───────────────────────────────────────
                    try:
                        with conn.cursor() as cur:
                            show_idx_sql = f"SHOW INDEX FROM `{t_schema}`.`{t_name}`"
                            cur.execute(show_idx_sql)
                            idx_cols = [d[0] for d in cur.description]
                            idx_rows = cur.fetchall()

                        if idx_rows:
                            from collections import OrderedDict
                            idx_map = OrderedDict()
                            for row in idx_rows:
                                r = dict(zip(idx_cols, row))
                                iname = r.get("Key_name", "")
                                if iname not in idx_map:
                                    idx_map[iname] = {
                                        "non_unique": r.get("Non_unique", ""),
                                        "index_type": r.get("Index_type", ""),
                                        "columns": [],
                                        "cardinality": [],
                                        "collation": [],
                                        "comment": r.get("Index_comment", ""),
                                    }
                                idx_map[iname]["columns"].append(r.get("Column_name", ""))
                                idx_map[iname]["cardinality"].append(str(r.get("Cardinality", "?")))
                                idx_map[iname]["collation"].append(str(r.get("Collation", "?")))

                            section_html += (
                                "<div style='padding:12px 16px; background:var(--surface); border:1px solid var(--border); margin-top:2px; margin-bottom:2px;'>"
                                "<div style='font-size:12px; font-weight:600; color:var(--text-muted); margin-bottom:8px;'>② 인덱스 정보</div>"
                                "<div class='table-scroll'><table class='query-result-table'>"
                                "<thead><tr>"
                                "<th>Index Name</th><th>Unique</th><th>Type</th>"
                                "<th>Columns (순서)</th><th>Cardinality</th><th>Comment</th>"
                                "</tr></thead><tbody>"
                            )
                            for iname, iinfo in idx_map.items():
                                is_unique = "✅ Unique" if iinfo["non_unique"] == 0 else "—"
                                is_pk = iname == "PRIMARY"
                                row_style = "color: var(--accent-text); font-weight: 700;" if is_pk else ""
                                idx_display = "🔑 PRIMARY" if is_pk else html.escape(iname)
                                section_html += (
                                    f"<tr style='{row_style}'>"
                                    f"<td>{idx_display}</td>"
                                    f"<td>{is_unique}</td>"
                                    f"<td>{html.escape(iinfo['index_type'])}</td>"
                                    f"<td style='color:var(--success); font-weight:600;'>"
                                    f"{html.escape(', '.join(iinfo['columns']))}</td>"
                                    f"<td style='text-align:right;'>{html.escape(', '.join(iinfo['cardinality']))}</td>"
                                    f"<td style='color:var(--text-muted); font-size:11px;'>{html.escape(iinfo['comment'] or '-')}</td>"
                                    f"</tr>"
                                )
                            section_html += "</tbody></table></div></div>"
                        else:
                            section_html += "<div style='padding:10px 16px; color:var(--text-muted); font-size:12px;'>ℹ️ 인덱스가 없습니다.</div>"
                    except Exception as e:
                        section_html += f"<div style='padding:10px 16px; color:#ff7b72; font-size:12px;'>인덱스 조회 오류: {html.escape(str(e))}</div>"

                    # ── 3-3. Table Statistics (InnoDB) ────────────────────────
                    try:
                        with conn.cursor() as cur:
                            stats_sql = """
                                SELECT
                                    s.TABLE_NAME,
                                    s.LAST_UPDATE,
                                    s.N_ROWS,
                                    s.CLUSTERED_INDEX_SIZE,
                                    s.SUM_OF_OTHER_INDEX_SIZES
                                FROM mysql.innodb_table_stats s
                                WHERE s.DATABASE_NAME = %s AND s.TABLE_NAME = %s
                            """
                            cur.execute(stats_sql, (t_schema, t_name))
                            stat_row = cur.fetchone()
                            stat_cols = [d[0] for d in cur.description]

                        if stat_row:
                            st = dict(zip(stat_cols, stat_row))
                            page_kb = 16
                            ci_pages = int(st.get("CLUSTERED_INDEX_SIZE") or 0)
                            oi_pages = int(st.get("SUM_OF_OTHER_INDEX_SIZES") or 0)
                            section_html += (
                                "<div style='padding:12px 16px; background:var(--surface); border:1px solid var(--border); margin-top:2px; border-radius: 0 0 6px 6px;'>"
                                "<div style='font-size:12px; font-weight:600; color:var(--text-muted); margin-bottom:8px;'>③ 통계 정보 (mysql.innodb_table_stats)</div>"
                                "<div style='display:grid; grid-template-columns: repeat(auto-fill, minmax(200px,1fr)); gap:8px;'>"
                            )
                            stat_items = [
                                ("통계 최종 수집 시각",  str(st.get("LAST_UPDATE") or "N/A")),
                                ("통계 기준 행 수 (N_ROWS)", f"{int(st['N_ROWS']):,}" if st.get("N_ROWS") is not None else "N/A"),
                                ("클러스터 인덱스 크기", f"{ci_pages:,} pages (~{ci_pages*page_kb/1024:.1f} MB)"),
                                ("기타 인덱스 크기",     f"{oi_pages:,} pages (~{oi_pages*page_kb/1024:.1f} MB)"),
                            ]
                            for label, val in stat_items:
                                section_html += (
                                    f"<div style='background:var(--surface-overlay); border-radius:6px; padding:8px 10px;'>"
                                    f"<div style='font-size:10px; color:var(--text-muted); margin-bottom:2px;'>{html.escape(label)}</div>"
                                    f"<div style='font-size:12px; color:var(--text); font-weight:500;'>{html.escape(str(val))}</div>"
                                    f"</div>"
                                )
                            section_html += "</div></div>"
                        else:
                            section_html += (
                                "<div style='padding:10px 16px; background:var(--surface); border:1px solid var(--border);"
                                " margin-top:2px; border-radius: 0 0 6px 6px; color:var(--text-muted); font-size:12px;'>"
                                "ℹ️ InnoDB 통계 정보를 찾을 수 없습니다 (비InnoDB 테이블이거나 ANALYZE TABLE이 아직 수행되지 않았을 수 있습니다)."
                                "</div>"
                            )
                    except Exception:
                        try:
                            with conn.cursor() as cur:
                                fb_sql = """
                                    SELECT TABLE_ROWS, CREATE_TIME, UPDATE_TIME, CHECK_TIME
                                    FROM INFORMATION_SCHEMA.TABLES
                                    WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
                                """
                                cur.execute(fb_sql, (t_schema, t_name))
                                fb_row = cur.fetchone()
                            if fb_row:
                                section_html += (
                                    "<div style='padding:12px 16px; background:var(--surface); border:1px solid var(--border);"
                                    " margin-top:2px; border-radius: 0 0 6px 6px;'>"
                                    "<div style='font-size:12px; font-weight:600; color:var(--text-muted); margin-bottom:8px;'>"
                                    "③ 통계 정보 (INFORMATION_SCHEMA 기반 — 권한 제한으로 대체)</div>"
                                    "<div style='display:grid; grid-template-columns: repeat(auto-fill, minmax(200px,1fr)); gap:8px;'>"
                                )
                                fb_items = [
                                    ("예상 행 수 (TABLE_ROWS)", f"{int(fb_row[0]):,}" if fb_row[0] is not None else "N/A"),
                                    ("테이블 생성 시각",         str(fb_row[1] or "N/A")),
                                    ("마지막 갱신 시각",         str(fb_row[2] or "N/A")),
                                    ("마지막 CHECK 시각",       str(fb_row[3] or "N/A")),
                                ]
                                for label, val in fb_items:
                                    section_html += (
                                        f"<div style='background:var(--surface-overlay); border-radius:6px; padding:8px 10px;'>"
                                        f"<div style='font-size:10px; color:var(--text-muted); margin-bottom:2px;'>{html.escape(label)}</div>"
                                        f"<div style='font-size:12px; color:var(--text); font-weight:500;'>{html.escape(str(val))}</div>"
                                        f"</div>"
                                    )
                                section_html += "</div></div>"
                        except Exception as e2:
                            section_html += f"<div style='padding:10px 16px; color:#ff7b72; font-size:12px;'>통계 조회 오류: {html.escape(str(e2))}</div>"

                section_html += "</div>"
                db_sections_html += section_html

            # Process Functions & Procedures
            for name, type_hint in sorted(func_candidates):
                obj_type = type_hint
                db_found = False
                ddl_text = ""
                try:
                    with conn.cursor() as cur:
                        cur.execute("""
                            SELECT ROUTINE_TYPE 
                            FROM INFORMATION_SCHEMA.ROUTINES 
                            WHERE ROUTINE_SCHEMA = %s AND ROUTINE_NAME = %s
                        """, (schema_name, name))
                        row = cur.fetchone()
                        if row:
                            db_found = True
                            obj_type = row[0].lower() # 'function' or 'procedure'
                            
                            # SHOW CREATE FUNCTION or PROCEDURE
                            q_type = "FUNCTION" if obj_type == "function" else "PROCEDURE"
                            cur.execute(f"SHOW CREATE {q_type} `{schema_name}`.`{name}`")
                            show_row = cur.fetchone()
                            if show_row:
                                ddl_text = format_ddl(show_row[2])
                except Exception:
                    pass

                # DB 연결된 상태에서는 실제 존재하는 UDF만 메타로 추가
                if db_found:
                    summary_list.append({
                        "type": obj_type,
                        "name": name,
                        "size_mb": "none"
                    })

                    icon = "⚡ function" if obj_type == "function" else "⚙️ procedure"
                    ddl_btn = ""
                    if ddl_text:
                        ddl_btn = f"<div style='margin-top:8px;'><button type='button' class='btn-secondary' style='font-size:11px; padding:4px 8px;' data-obj-name='{html.escape(name)}' data-ddl='{html.escape(ddl_text)}' onclick='openDdlFromBtn(this)'>📜 DDL 스크립트 보기</button></div>"
                        
                    section_html = f"<div style='margin-bottom: 28px;'>"
                    section_html += (
                        f"<div style='font-size:15px; font-weight:700; color:var(--accent-text);"
                        f" padding: 10px 16px; background: var(--surface-overlay);"
                        f" border-left: 3px solid var(--accent); border-radius: 6px; margin-bottom:0;'>"
                        f"{icon}: <code style='color:var(--text);'>{html.escape(name)}</code>"
                        f"{ddl_btn}</div>"
                        f"</div>"
                    )
                    db_sections_html += section_html
        else:
            # DB 연결 안 된 상태에서는 추출한 모든 후보들을 추정 분류로 목록화
            for table_name in tables:
                obj_type = "뷰" if table_name.lower().startswith("vw_") or table_name.lower().startswith("v_") else "테이블"
                summary_list.append({
                    "type": obj_type,
                    "name": table_name,
                    "size_mb": "none"
                })
            for name, type_hint in sorted(func_candidates):
                summary_list.append({
                    "type": type_hint,
                    "name": name,
                    "size_mb": "none"
                })

            db_sections_html = (
                f"<div style='padding:12px 16px; color:var(--text-muted); background:var(--surface);"
                f" border:1px solid var(--border); border-radius:6px; margin-top:12px;'>"
                f"⚠️ DB에 연결되지 않아 테이블/인덱스/통계/루틴 상세 정보를 조회할 수 없습니다.<br>"
                f"<span style='font-size:11px;'>{html.escape(conn_err_msg)}</span></div>"
            )

        # ── 4. Build Metadata Summary HTML ─────────────────────────────
        types_count = {}
        for item in summary_list:
            t = item["type"]
            types_count[t] = types_count.get(t, 0) + 1

        badge_cards_html = ""
        for t in ["테이블", "뷰", "function", "procedure"]:
            cnt = types_count.get(t, 0)
            badge_cards_html += (
                f"<div style='background: var(--surface-overlay); padding: 10px 14px; border-radius: 8px;"
                f" border: 1px solid var(--border); flex: 1; text-align: center; min-width: 100px;'>"
                f"<div style='font-size: 10px; color: var(--text-muted); margin-bottom: 4px;'>{t.upper()}</div>"
                f"<div style='font-size: 18px; font-weight: bold; color: var(--accent-text);'>{cnt}</div>"
                f"</div>"
            )

        summary_rows_html = ""
        for item in summary_list:
            summary_rows_html += (
                f"<tr>"
                f"<td><span style='background:rgba(88,166,255,0.15); color:var(--accent-text);"
                f" border:1px solid rgba(88,166,255,0.3); border-radius:4px; padding:2px 8px; font-size:11px;'>{html.escape(item['type'])}</span></td>"
                f"<td><code style='color:var(--text); font-weight: 600;'>{html.escape(item['name'])}</code></td>"
                f"<td style='text-align: right; font-family: var(--font-mono);'>{html.escape(item['size_mb'])}</td>"
                f"</tr>"
            )

        summary_table_html = (
            f"<div style='background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 16px; margin-bottom: 20px;'>"
            f"  <div style='font-size: 14px; font-weight: 600; color: var(--text); margin-bottom: 12px; display: flex; align-items: center; gap: 8px;'>"
            f"    📊 메타데이터 요약 (Metadata Summary)"
            f"  </div>"
            f"  <div style='display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 16px;'>{badge_cards_html}</div>"
            f"  <div class='table-scroll'>"
            f"    <table class='query-result-table' style='font-size: 13px;'>"
            f"      <thead>"
            f"        <tr>"
            f"          <th>오브젝트 종류</th>"
            f"          <th>이름</th>"
            f"          <th style='text-align: right;'>사이즈 (MB)</th>"
            f"        </tr>"
            f"      </thead>"
            f"      <tbody>"
            f"        {summary_rows_html if summary_rows_html else '<tr><td colspan=3 style=text-align:center;color:var(--text-muted);>검출된 오브젝트가 없습니다.</td></tr>'}"
            f"      </tbody>"
            f"    </table>"
            f"  </div>"
            f"</div>"
        )

        db_sections_html = summary_table_html + db_sections_html

        # ── 5. Compose Final HTML ──────────────────────────────────────────
        all_objects_badges = []
        for item in summary_list:
            icon = "🗂"
            if item["type"] == "뷰": icon = "👁️"
            elif item["type"] == "function": icon = "⚡"
            elif item["type"] == "procedure": icon = "⚙️"
            all_objects_badges.append(
                f"<span style='background:rgba(31,111,235,.15); color:var(--accent-text);"
                f" border:1px solid rgba(31,111,235,.3); border-radius:4px; padding:2px 8px; font-size:11px;'>"
                f"{icon} {html.escape(item['name'])}</span>"
            )
        objects_badge_html = " ".join(all_objects_badges)

        meta_panel = (
            "<div class='result-panel' style='margin-top:16px;'>"
            "<div class='panel-header'>"
            f"<span class='panel-title'>🔍 테이블 메타데이터 &amp; 인덱스 분석</span>"
            f"<span style='font-size:11px; color:var(--text-muted); margin-left:10px;'>감지된 오브젝트: {objects_badge_html}</span>"
            "</div>"
            f"<div style='padding: 16px;'>{db_sections_html}</div>"
            "</div>"
        )

        return {"html": sql_panel + meta_panel}

    def _render_explain_output(columns, rows, explain_format, notice_msg=None):
        notice_html = ""
        if notice_msg:
            notice_html = f"<div style='background:rgba(210,153,34,0.15); border:1px solid rgba(210,153,34,0.3); color:#d29922; font-size:12px; padding:10px 14px; margin-bottom:12px; border-radius:6px;'>⚠️ {html.escape(notice_msg)}</div>"

        # 만약 결과 컬럼이 1개이거나, 포맷이 tree/json 인 경우 pre 태그 렌더링
        if len(columns) == 1 or explain_format in ['tree', 'json']:
            plan_text = "\n".join(str(row[0]) for row in rows if row[0] is not None)
            
            # JSON 포맷팅 시도
            if explain_format == 'json':
                try:
                    parsed_json = json.loads(plan_text)
                    plan_text = json.dumps(parsed_json, indent=2, ensure_ascii=False)
                except Exception:
                    pass
            
            title = "MySQL Execution Plan (JSON)" if explain_format == 'json' else "MySQL Execution Plan (TREE)"
            html_out = (
                "<div class='result-panel'>"
                f"<div class='panel-header'><span class='panel-title'>{title}</span></div>"
                f"<div style='padding: 16px;'>{notice_html}<pre class='sql-block'>{html.escape(plan_text)}</pre></div>"
                "</div>"
            )
            return html_out, plan_text
        else:
            # Traditional Grid
            html_out = "<div class='table-scroll'><table class='query-result-table'><thead><tr>"
            for col in columns:
                html_out += f"<th>{html.escape(col)}</th>"
            html_out += "</tr></thead><tbody>"
            
            for row in rows:
                html_out += "<tr>"
                for idx, val in enumerate(row):
                    val_str = "" if val is None else str(val)
                    col_name = columns[idx].lower()
                    
                    # Highlight critical columns
                    if col_name == 'type': # join type
                        if val_str.upper() == 'ALL':
                            html_out += f"<td><span class='badge badge-all'>{html.escape(val_str)}</span></td>"
                        elif val_str.upper() in ['INDEX', 'RANGE']:
                            html_out += f"<td><span class='badge badge-index'>{html.escape(val_str)}</span></td>"
                        elif val_str.upper() in ['REF', 'EQ_REF', 'CONST']:
                            html_out += f"<td><span class='badge badge-ref'>{html.escape(val_str)}</span></td>"
                        else:
                            html_out += f"<td>{html.escape(val_str)}</td>"
                    elif col_name == 'key' and val_str: # Index used!
                        html_out += f"<td style='color: var(--success); font-weight: 600;'>{html.escape(val_str)}</td>"
                    elif col_name == 'extra' and ('USING FILESORT' in val_str.upper() or 'USING TEMPORARY' in val_str.upper()):
                        html_out += f"<td style='color: #ff7b72; font-weight: 500;'>{html.escape(val_str)}</td>"
                    else:
                        html_out += f"<td>{html.escape(val_str)}</td>"
                html_out += "</tr>"
                
            html_out += "</tbody></table></div>"
            html_out = f"<div class='result-panel'><div class='panel-header'><span class='panel-title'>MySQL Tabular Execution Plan</span></div><div style='padding: 12px 16px 0 16px;'>{notice_html}</div>{html_out}</div>"
            
            # AI 분석용 텍스트
            plan_text = "Columns: " + ", ".join(columns) + "\n"
            for r in rows:
                plan_text += " | ".join("" if x is None else str(x) for x in r) + "\n"
                
            return html_out, plan_text

    @app.route("/api/explain", methods=["POST"])
    def api_explain():
        data = request.json or {}
        sql = data.get("sql", "").strip()
        cfg = _get_cfg_from_request()
        explain_format = data.get("explain_format", "traditional")
        if not sql:
            return {"error": "No SQL provided."}

        # Read-only guard — block DML/DDL/DCL/TCL
        ok, err = _check_sql_safety(sql)
        if not ok:
            return {"error": err}

        binds = data.get("binds", {})
        processed_binds = _process_bind_variables(binds)

        # Strip any existing EXPLAIN from the start
        clean_sql = re.sub(r'^explain\s+(analyze\s+)?', '', sql, flags=re.IGNORECASE).strip()
        
        # Format-specific query syntax
        if explain_format == 'json':
            explain_sql = f"EXPLAIN FORMAT=JSON {clean_sql}"
        elif explain_format == 'tree':
            explain_sql = f"EXPLAIN FORMAT=TREE {clean_sql}"
        else:
            explain_sql = f"EXPLAIN {clean_sql}"

        try:
            conn = session_state.get_or_create_connection(cfg)
            session_state.close_cursor()
            cursor = conn.cursor()
            session_state.cursor = cursor
            
            # Convert named parameters to MySQL positional format %s
            pos_sql, pos_vals = _mysql_to_positional(explain_sql, processed_binds)
            
            cursor.execute(pos_sql, pos_vals)
            columns = [col[0] for col in cursor.description]
            rows = cursor.fetchall()
            
            if not rows:
                return {"html": "<div class='no-result'>No explain rows returned.</div>"}

            html_out, plan_text = _render_explain_output(columns, rows, explain_format)
            return {"html": html_out, "plan_text": plan_text}
            
        except Exception as e:
            return {"error": str(e)}

    @app.route("/api/explain_analyze", methods=["POST"])
    def api_explain_analyze():
        data = request.json or {}
        sql = data.get("sql", "").strip()
        cfg = _get_cfg_from_request()
        explain_format = data.get("explain_format", "tree")  # EXPLAIN ANALYZE의 기본 포맷은 트리
        if not sql:
            return {"error": "No SQL provided."}

        # Read-only guard — block DML/DDL/DCL/TCL
        ok, err = _check_sql_safety(sql)
        if not ok:
            return {"error": err}

        binds = data.get("binds", {})
        processed_binds = _process_bind_variables(binds)
        
        clean_sql = re.sub(r'^explain\s+(analyze\s+)?', '', sql, flags=re.IGNORECASE).strip()
        
        # Format-specific query syntax
        if explain_format == 'json':
            explain_sql = f"EXPLAIN ANALYZE FORMAT=JSON {clean_sql}"
        elif explain_format == 'tree':
            explain_sql = f"EXPLAIN ANALYZE FORMAT=TREE {clean_sql}"
        else:
            explain_sql = f"EXPLAIN ANALYZE FORMAT=TRADITIONAL {clean_sql}"

        try:
            conn = session_state.get_or_create_connection(cfg)
            session_state.close_cursor()
            cursor = conn.cursor()
            session_state.cursor = cursor
            
            pos_sql, pos_vals = _mysql_to_positional(explain_sql, processed_binds)
            
            notice_msg = None
            try:
                cursor.execute(pos_sql, pos_vals)
            except Exception as db_err:
                err_str = str(db_err).lower()
                # 1235 에러(미지원 문법)이거나 포맷 옵션 미지원 문구 포함 시 일반 EXPLAIN ANALYZE로 폴백
                if "format" in err_str or "1235" in err_str:
                    fallback_sql = f"EXPLAIN ANALYZE {clean_sql}"
                    pos_sql, pos_vals = _mysql_to_positional(fallback_sql, processed_binds)
                    cursor.execute(pos_sql, pos_vals)
                    notice_msg = f"현재 MySQL 버전은 EXPLAIN ANALYZE의 '{explain_format.upper()}' 포맷을 지원하지 않아, 기본 'TREE' 포맷으로 대체하여 출력합니다."
                    explain_format = 'tree'
                else:
                    raise db_err
            
            columns = [col[0] for col in cursor.description]
            rows = cursor.fetchall()
            
            if not rows:
                return {"html": "<div class='no-result'>No explain analyze output returned.</div>"}
            
            html_out, plan_text = _render_explain_output(columns, rows, explain_format, notice_msg)
            return {"html": html_out, "plan_text": plan_text}
            
        except Exception as e:
            return {"error": str(e)}

    @app.route("/api/run_sql", methods=["POST"])
    def api_run_sql():
        data = request.json or {}
        sql = data.get("sql", "").strip()
        cfg = _get_cfg_from_request()
        if not sql:
            return {"error": "No SQL provided."}

        # Read-only guard — block DML/DDL/DCL/TCL
        ok, err = _check_sql_safety(sql)
        if not ok:
            return {"error": err}

        binds = data.get("binds", {})
        processed_binds = _process_bind_variables(binds)
        
        page = int(data.get("page", 1))
        page_size = 50
        offset = (page - 1) * page_size
        
        # Inject MySQL LIMIT / OFFSET dynamically if it's a SELECT statement
        # Check if query ends with limit
        is_select = sql.strip().upper().startswith("SELECT") or sql.strip().upper().startswith("SHOW") or sql.strip().upper().startswith("DESC")
        
        paginated_sql = sql
        if is_select and not re.search(r'LIMIT\s+\d+', sql, flags=re.IGNORECASE):
            paginated_sql = f"{sql} LIMIT {page_size} OFFSET {offset}"

        try:
            conn = session_state.get_or_create_connection(cfg)
            session_state.close_cursor()
            cursor = conn.cursor()
            session_state.cursor = cursor
            
            pos_sql, pos_vals = _mysql_to_positional(paginated_sql, processed_binds)
            
            cursor.execute(pos_sql, pos_vals)
            
            if not cursor.description:
                # DML/DDL output
                conn.commit()
                rows_affected = cursor.rowcount
                html_out = f"<div class='no-result' style='color: var(--accent-text); border-color: rgba(31,111,235,.3);'>Command executed successfully. Rows affected: {rows_affected}</div>"
                return {"html": html_out, "has_more": False}
                
            columns = [col[0] for col in cursor.description]
            rows = cursor.fetchall()
            
            # Check if there is more
            has_more = len(rows) >= page_size
            
            # Start constructing tbody HTML if load more append
            rows_html = ""
            row_idx = offset + 1
            for row in rows:
                rows_html += "<tr>"
                rows_html += f"<td style='text-align: center; color: var(--text-muted); font-weight: 500;'>{row_idx}</td>"
                for val in row:
                    val_str = "" if val is None else str(val)
                    rows_html += f"<td>{html.escape(val_str)}</td>"
                rows_html += "</tr>"
                row_idx += 1
                
            if page > 1:
                # Appending rows directly
                return {"rows_html": rows_html, "has_more": has_more}
                
            # Otherwise build full table structure
            html_out = "<div class='table-scroll'><table class='query-result-table'><thead><tr>"
            html_out += "<th style='width: 60px; text-align: center;'>#</th>" # Numbering header
            for col in columns:
                html_out += f"<th>{html.escape(col)}</th>"
            html_out += "</tr></thead><tbody>"
            html_out += rows_html
            html_out += "</tbody></table></div>"
            
            html_out = f"<div class='result-panel'><div class='panel-header'><span class='panel-title'>MySQL Output Grid ({len(rows)} rows)</span></div>{html_out}</div>"
            return {"html": html_out, "has_more": has_more}

        except Exception as e:
            return {"error": str(e)}

    @app.route("/api/erd", methods=["POST"])
    def api_erd():
        data = request.json or {}
        sql = data.get("sql", "").strip()
        digest_mode = bool(data.get("digest_mode", False))
        csv_mode = bool(data.get("csv_mode", False))
        csv_text = data.get("csv_text", "") or ""
        csv_filename = (data.get("csv_filename") or "uploaded.csv").strip()
        # New: control whether the diagram includes per-column attributes.
        # Defaults to True so the user sees PK/FK/UK markers out of the box.
        show_attributes = data.get("show_attributes")
        if show_attributes is None:
            show_attributes = True
        show_attributes = bool(show_attributes)

        try:
            threshold = int(data.get("threshold", 60))
        except (TypeError, ValueError):
            threshold = 60
        threshold = max(0, min(100, threshold))

        try:
            digest_top_n = int(data.get("digest_top_n", 100))
        except (TypeError, ValueError):
            digest_top_n = 100
        digest_top_n = max(1, min(1000, digest_top_n))

        # Mode precedence: csv > digest > editor (only one effectively chosen)
        if csv_mode and not csv_text.strip():
            return {"error": "CSV 모드인데 csv_text가 비어 있습니다."}
        if not csv_mode and not digest_mode and not sql:
            return {"error": "No SQL provided. (Digest 모드를 켜거나 CSV를 업로드하면 SQL 입력 없이 분석 가능)"}

        cfg = _get_cfg_from_request()

        # 1. DB connection (always needed for metadata lookup; for CSV we still
        # need to know PK/UK info from INFORMATION_SCHEMA to score relationships)
        try:
            conn = session_state.get_or_create_connection(cfg)
            schema_name = cfg.database or ""
        except Exception as e:
            return {"error": f"DB 연결 실패: {str(e)}"}

        # 2. Collect join pairs from chosen source
        digest_stats = None
        source_label = ""

        if csv_mode:
            try:
                join_pairs, digest_stats = collect_csv_join_pairs(csv_text)
            except ValueError as e:
                return {"error": f"CSV 분석 실패: {str(e)}"}
            sql_col = digest_stats.get('sql_column') or '?'
            count_col = digest_stats.get('count_column') or '(없음 — count=1)'
            source_label = (
                f"CSV 모드 · {html.escape(csv_filename)} · "
                f"{digest_stats['digests_scanned']:,}행 스캔 · "
                f"JOIN 포함 {digest_stats['digests_with_joins']:,}행 · "
                f"SQL컬럼={html.escape(sql_col)} / Count컬럼={html.escape(count_col)}"
            )
            table_objects = set()
        elif digest_mode:
            try:
                join_pairs, digest_stats = collect_digest_join_pairs(
                    conn, schema_name, top_n=digest_top_n, min_count=1
                )
            except RuntimeError as e:
                return {"error": str(e)}
            source_label = (
                f"Digest 모드 · 상위 {digest_top_n}개 digest 스캔 · "
                f"JOIN 포함 {digest_stats['digests_with_joins']}개"
            )
            table_objects = set()
        else:
            table_objects = extract_table_objects(sql)
            join_pairs = extract_join_conditions(sql)
            source_label = "Editor 모드 · 현재 입력 SQL 분석"

        if not join_pairs:
            if csv_mode:
                empty_msg = (
                    f"CSV의 {digest_stats['digests_scanned']:,}개 행에서 "
                    "컬럼-컬럼 JOIN 조건을 찾지 못했습니다. "
                    "감지된 SQL 컬럼이 올바른지 확인해 주세요 (현재: "
                    f"<code>{html.escape(str(digest_stats.get('sql_column')))}</code>)."
                )
            elif digest_mode:
                empty_msg = (
                    f"performance_schema에서 상위 {digest_top_n}개 digest를 스캔했지만 "
                    "컬럼-컬럼 JOIN 조건을 찾지 못했습니다. "
                    "<code>statements_digest</code> 소비자가 비활성이거나, "
                    "운영 트래픽이 단순 INSERT/UPDATE 위주일 수 있습니다."
                )
            else:
                empty_msg = (
                    "분석할 JOIN/관계 조건을 찾지 못했습니다. "
                    "<code>ON a.id = b.user_id</code> 또는 <code>WHERE a.id = b.user_id</code> "
                    "형태의 컬럼 비교가 포함된 SQL을 입력해 주세요."
                )
            tip_html = (
                "<div class='result-panel'>"
                "<div class='panel-header'><span class='panel-title'>📐 논리적 ERD</span></div>"
                "<div style='padding:16px;'>"
                f"<div class='no-result' style='margin:0;'>{empty_msg}</div>"
                "</div>"
                "</div>"
            )
            return {"html": tip_html, "mermaid_text": "", "relationships": []}

        # 3. Collect all (schema, table) pairs to fetch metadata for
        table_keys = set()
        for s, t in table_objects:
            table_keys.add((s, t))
        for p in join_pairs:
            table_keys.add((p['a_schema'], p['a_table']))
            table_keys.add((p['b_schema'], p['b_table']))

        # 4. Fetch metadata once
        meta = fetch_erd_metadata(conn, schema_name, table_keys)

        # 5. Score each pair (frequency weight kicks in automatically when present)
        relationships = []
        for pair in join_pairs:
            relationships.append(score_relationship(pair, meta, schema_name))

        # 6. Build Mermaid text — include column attributes when meta is available
        all_tables = sorted({t for (_, t) in table_keys})
        mermaid_text = build_erd_mermaid(
            relationships, all_tables, threshold,
            meta=meta, default_schema=schema_name,
            show_attributes=show_attributes,
        )

        # 7. Render UI: diagram panel + relationship table
        qualifying = sum(1 for r in relationships if r['score'] >= threshold)

        # Frequency column shown for any source that carries exec counts
        show_freq = digest_mode or csv_mode

        rel_rows_html = ""
        for r in sorted(relationships, key=lambda x: (-x['score'], -(x.get('frequency') or 0))):
            if r['score'] >= 80:
                color = 'var(--success)'
            elif r['score'] >= threshold:
                color = 'var(--warning)'
            else:
                color = 'var(--text-muted)'
            rel_rows_html += "<tr>"
            rel_rows_html += f"<td style='color:{color}; font-weight:700; text-align:center;'>{r['score']}</td>"
            rel_rows_html += f"<td style='text-align:center;'>{html.escape(r['rel_type'])}</td>"
            rel_rows_html += f"<td class='mono'>{html.escape(r['parent_table'])}.{html.escape(r['parent_col'])}</td>"
            rel_rows_html += f"<td class='mono'>{html.escape(r['child_table'])}.{html.escape(r['child_col'])}</td>"
            rel_rows_html += f"<td style='text-align:center;'>{html.escape(r['op'])}</td>"
            if show_freq:
                freq_v = r.get('frequency') or 0
                rel_rows_html += f"<td style='text-align:right; color:var(--accent-text); font-weight:600;'>{freq_v:,}</td>"
            rel_rows_html += f"<td style='font-size:11px; color:var(--text-muted);'>{html.escape(' / '.join(r['reasons']))}</td>"
            rel_rows_html += "</tr>"

        freq_th = "<th style='width:90px; text-align:right;'>Freq</th>" if show_freq else ""
        rel_table_html = (
            "<div class='table-scroll'><table class='query-result-table'><thead><tr>"
            "<th style='width:60px;'>Score</th>"
            "<th style='width:70px;'>Type</th>"
            "<th>Parent</th>"
            "<th>Child</th>"
            "<th style='width:50px;'>Op</th>"
            f"{freq_th}"
            "<th>Reasons</th>"
            "</tr></thead><tbody>"
            f"{rel_rows_html}"
            "</tbody></table></div>"
        )

        # Summary card — shown in digest mode and CSV mode (both carry exec counts)
        digest_card = ""
        if (digest_mode or csv_mode) and digest_stats:
            tot = digest_stats.get('total_count_star', 0)
            if csv_mode:
                card_title = f"📊 CSV 스캔 요약 ({html.escape(csv_filename)})"
                scan_label = "CSV 행 스캔"
                join_label = "JOIN 포함 행"
            else:
                card_title = "📊 Digest 스캔 요약"
                scan_label = "Digests 스캔"
                join_label = "JOIN 포함 Digests"
            digest_card = (
                "<div class='result-panel' style='margin-bottom:12px;'>"
                f"<div class='panel-header'><span class='panel-title'>{card_title}</span></div>"
                "<div style='padding:12px 16px; display:grid; grid-template-columns: repeat(auto-fill, minmax(180px,1fr)); gap:10px;'>"
                "<div style='background:var(--surface-overlay); border-radius:6px; padding:8px 12px;'>"
                f"<div style='font-size:10px; color:var(--text-muted);'>{scan_label}</div>"
                f"<div style='font-size:14px; font-weight:600;'>{digest_stats['digests_scanned']:,}</div>"
                "</div>"
                "<div style='background:var(--surface-overlay); border-radius:6px; padding:8px 12px;'>"
                f"<div style='font-size:10px; color:var(--text-muted);'>{join_label}</div>"
                f"<div style='font-size:14px; font-weight:600; color:var(--success);'>{digest_stats['digests_with_joins']:,}</div>"
                "</div>"
                "<div style='background:var(--surface-overlay); border-radius:6px; padding:8px 12px;'>"
                "<div style='font-size:10px; color:var(--text-muted);'>Schema 불일치 (skip)</div>"
                f"<div style='font-size:14px; font-weight:600;'>{digest_stats.get('schema_filtered', 0):,}</div>"
                "</div>"
                "<div style='background:var(--surface-overlay); border-radius:6px; padding:8px 12px;'>"
                "<div style='font-size:10px; color:var(--text-muted);'>총 실행 (Exec Count)</div>"
                f"<div style='font-size:14px; font-weight:600; color:var(--accent-text);'>{tot:,}</div>"
                "</div>"
                "</div>"
                "</div>"
            )

        html_out = (
            f"{digest_card}"
            "<div class='result-panel'>"
            "<div class='panel-header' style='display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap;'>"
            "<span class='panel-title'>📐 논리적 ERD (Mermaid)</span>"
            "<div style='display:flex; align-items:center; gap:12px;'>"
            f"<span style='color:var(--text-muted); font-size:11px;'>{html.escape(source_label)} · "
            f"Threshold ≥ {threshold} · Qualifying {qualifying}/{len(relationships)}</span>"
            "<button type='button' id='btn-erd-ai-analyze' class='btn-secondary' "
            "style='padding: 4px 12px; font-size: 11px; color: var(--accent-text); border-color: rgba(31,111,235,.4);' "
            "onclick='analyzeErdWithAi()'>🤖 AI에게 분석 요청</button>"
            "</div>"
            "</div>"
            "<div style='padding:16px;'>"
            f"<div class='mermaid erd-mermaid-rendered' data-mermaid-src='{html.escape(mermaid_text)}'>"
            f"{html.escape(mermaid_text)}"
            "</div>"
            "</div>"
            "</div>"
            "<div class='result-panel' style='margin-top:12px;'>"
            "<div class='panel-header'><span class='panel-title'>🔗 관계 후보 (Score 정렬)</span></div>"
            f"{rel_table_html}"
            "</div>"
        )

        return {
            "html": html_out,
            "mermaid_text": mermaid_text,
            "relationships": relationships,
            "threshold": threshold,
            "digest_mode": digest_mode,
            "csv_mode": csv_mode,
            "digest_stats": digest_stats,
        }

    @app.route("/api/top_sql", methods=["POST"])
    def api_top_sql():
        """Top-N statements from performance_schema.events_statements_summary_by_digest."""
        data = request.json or {}
        cfg = _get_cfg_from_request()

        try:
            top_n = int(data.get('top_n') or 50)
        except (TypeError, ValueError):
            top_n = 50
        top_n = max(1, min(500, top_n))

        # Whitelisted ORDER BY (avoid SQL injection on column names)
        order_by_map = {
            'sum_time': ('SUM_TIMER_WAIT', '총 누적 시간'),
            'count': ('COUNT_STAR', '실행 횟수'),
            'avg_time': ('AVG_TIMER_WAIT', '평균 시간'),
            'max_time': ('MAX_TIMER_WAIT', '최대 시간'),
            'rows_examined': ('SUM_ROWS_EXAMINED', '스캔 행 수'),
            'last_seen': ('LAST_SEEN', '최근 실행'),
        }
        order_key = (data.get('order_by') or 'sum_time').lower()
        order_col, order_label = order_by_map.get(order_key, order_by_map['sum_time'])

        schema_filter = (data.get('schema_filter') or '').strip()

        sql = (
            "SELECT SCHEMA_NAME, DIGEST, DIGEST_TEXT, COUNT_STAR, "
            "ROUND(SUM_TIMER_WAIT/1000000000, 2) AS sum_ms, "
            "ROUND(AVG_TIMER_WAIT/1000000000, 2) AS avg_ms, "
            "ROUND(MAX_TIMER_WAIT/1000000000, 2) AS max_ms, "
            "SUM_ROWS_EXAMINED, SUM_ROWS_SENT, SUM_ROWS_AFFECTED, "
            "FIRST_SEEN, LAST_SEEN "
            "FROM performance_schema.events_statements_summary_by_digest "
            "WHERE DIGEST_TEXT IS NOT NULL "
        )
        params = []
        if schema_filter:
            sql += "AND SCHEMA_NAME = %s "
            params.append(schema_filter)
        sql += f"ORDER BY {order_col} DESC LIMIT %s"
        params.append(top_n)

        try:
            conn = session_state.get_or_create_connection(cfg)
            session_state.close_cursor()
            cursor = conn.cursor()
            session_state.cursor = cursor
            cursor.execute(sql, params)
            rows = cursor.fetchall()
        except Exception as e:
            return {"error": (
                f"performance_schema 접근 실패: {str(e)}\n\n해결 가이드:\n"
                "  1. GRANT SELECT ON performance_schema.* TO '<user>'@'<host>';\n"
                "  2. SHOW VARIABLES LIKE 'performance_schema'; (=ON 이어야 함)\n"
                "  3. SELECT * FROM performance_schema.setup_consumers WHERE NAME LIKE '%statements_digest%';"
            )}

        if not rows:
            return {
                "html": "<div class='no-result'>performance_schema에서 가져올 statement가 없습니다. 통계가 아직 누적되지 않았거나 statements_digest 소비자가 비활성일 수 있습니다.</div>",
                "rows": [],
            }

        # Build serializable row list (for AI / future use)
        row_dicts = []
        for r in rows:
            (schema_n, digest_h, digest_text, count_star, sum_ms, avg_ms, max_ms,
             rows_examined, rows_sent, rows_affected, first_seen, last_seen) = r
            row_dicts.append({
                'schema': schema_n,
                'digest': digest_h,
                'digest_text': digest_text,
                'count_star': int(count_star or 0),
                'sum_ms': float(sum_ms or 0),
                'avg_ms': float(avg_ms or 0),
                'max_ms': float(max_ms or 0),
                'rows_examined': int(rows_examined or 0),
                'rows_sent': int(rows_sent or 0),
                'rows_affected': int(rows_affected or 0),
                'first_seen': str(first_seen) if first_seen else '',
                'last_seen': str(last_seen) if last_seen else '',
            })

        # Render HTML — table with truncated digest + expandable detail
        head = (
            "<thead><tr>"
            "<th style='width:48px; text-align:center;'>#</th>"
            "<th style='width:80px;'>Schema</th>"
            "<th>Digest Text</th>"
            "<th style='width:90px; text-align:right;'>Count</th>"
            "<th style='width:110px; text-align:right;'>Sum (ms)</th>"
            "<th style='width:110px; text-align:right;'>Avg (ms)</th>"
            "<th style='width:110px; text-align:right;'>Max (ms)</th>"
            "<th style='width:120px; text-align:right;'>Rows Examined</th>"
            "<th style='width:120px;'>Last Seen</th>"
            "<th style='width:120px;'>Action</th>"
            "</tr></thead>"
        )

        body = "<tbody>"
        for idx, rd in enumerate(row_dicts, start=1):
            preview = (rd['digest_text'] or '')
            preview_short = preview if len(preview) <= 280 else (preview[:280] + ' …')
            # Heuristic: rows_examined >> rows_sent suggests inefficient scan
            row_warn = ""
            if rd['rows_sent'] > 0 and rd['rows_examined'] > 0:
                ratio = rd['rows_examined'] / max(rd['rows_sent'], 1)
                if ratio >= 100:
                    row_warn = (
                        f" <span style='background:rgba(218,54,55,0.15); color:#ff7b72; "
                        f"font-size:10px; padding:1px 6px; border-radius:3px; margin-left:6px;'>"
                        f"scan/sent {ratio:.0f}x</span>"
                    )
            body += "<tr>"
            body += f"<td style='text-align:center; color:var(--text-muted);'>{idx}</td>"
            body += f"<td>{html.escape(str(rd['schema']) if rd['schema'] else '-')}</td>"
            digest_attr = html.escape(rd['digest_text'] or '', quote=True)
            body += (
                f"<td style='font-family: var(--font-mono); font-size:11px; max-width:560px; "
                f"white-space: pre-wrap; word-break: break-word;'>"
                f"{html.escape(preview_short)}{row_warn}"
                f"</td>"
            )
            body += f"<td style='text-align:right; color:var(--accent-text); font-weight:600;'>{rd['count_star']:,}</td>"
            body += f"<td style='text-align:right;'>{rd['sum_ms']:,.2f}</td>"
            body += f"<td style='text-align:right;'>{rd['avg_ms']:,.2f}</td>"
            body += f"<td style='text-align:right;'>{rd['max_ms']:,.2f}</td>"
            body += f"<td style='text-align:right;'>{rd['rows_examined']:,}</td>"
            body += f"<td style='font-size:11px; color:var(--text-muted);'>{html.escape(rd['last_seen'])}</td>"
            body += (
                "<td style='text-align:center;'>"
                f"<button type='button' class='btn-secondary' style='font-size:11px; padding:2px 8px; margin-right:4px;' "
                f"data-digest-text='{digest_attr}' onclick='copyDigestToEditor(this)' title='SQL 에디터로 복사'>📋 SQL</button>"
                f"<button type='button' class='btn-secondary' style='font-size:11px; padding:2px 8px; color:var(--accent-text);' "
                f"data-digest-text='{digest_attr}' onclick='analyzeDigestErd(this)' title='ERD 분석'>📐</button>"
                "</td>"
            )
            body += "</tr>"
        body += "</tbody>"

        html_out = (
            "<div class='result-panel'>"
            "<div class='panel-header' style='display:flex; justify-content:space-between; align-items:center;'>"
            f"<span class='panel-title'>🔥 Top SQL · 정렬 기준: {html.escape(order_label)}</span>"
            f"<span style='color:var(--text-muted); font-size:11px;'>{len(row_dicts)} statements"
            f"{' · schema=' + html.escape(schema_filter) if schema_filter else ''}</span>"
            "</div>"
            "<div class='table-scroll'><table class='query-result-table'>"
            f"{head}{body}"
            "</table></div>"
            "</div>"
        )

        return {"html": html_out, "rows": row_dicts, "order_by": order_key, "order_label": order_label}

    @app.route("/api/sessions", methods=["POST"])
    def api_sessions():
        cfg = _get_cfg_from_request()
        try:
            conn = session_state.get_or_create_connection(cfg)
            session_state.close_cursor()
            cursor = conn.cursor()
            session_state.cursor = cursor
            
            cursor.execute("SHOW FULL PROCESSLIST")
            columns = [col[0] for col in cursor.description]
            rows = cursor.fetchall()
            
            if not rows:
                return {"html": "<div class='no-result'>No active sessions.</div>"}
                
            html_out = "<div class='table-scroll'><table class='query-result-table'><thead><tr>"
            for c in columns:
                html_out += f"<th>{html.escape(c)}</th>"
            html_out += "</tr></thead><tbody>"
            
            for row in rows:
                html_out += "<tr>"
                for idx, val in enumerate(row):
                    val_str = "" if val is None else str(val)
                    col_name = columns[idx].lower()
                    if col_name == 'info' and val_str: # Current active query
                        html_out += f"<td class='mono' style='text-align: left; font-size: 11px; white-space: pre-wrap; font-weight: 500;'>{html.escape(val_str)}</td>"
                    elif col_name == 'time' and val and int(val) > 10: # Long running query alert
                        html_out += f"<td style='color: #ff7b72; font-weight: bold;'>{html.escape(val_str)} s</td>"
                    else:
                        html_out += f"<td>{html.escape(val_str)}</td>"
                html_out += "</tr>"
            html_out += "</tbody></table></div>"
            
            html_out = f"<div class='result-panel'><div class='panel-header'><span class='panel-title'>MySQL Threads (SHOW PROCESSLIST)</span></div>{html_out}</div>"
            return {"html": html_out, "has_more": False}
            
        except Exception as e:
            return {"error": str(e)}

    @app.route("/api/cancel", methods=["POST"])
    def api_cancel():
        """Cancel the currently running query.

        Sending `cursor.execute()` is blocking in pymysql, so just closing the
        connection from another thread won't necessarily stop MySQL's work.
        The reliable way is to open a SEPARATE connection and run
        `KILL QUERY <connection_id>`. MySQL then immediately aborts the
        in-flight statement, the blocked execute() raises an OperationalError,
        and the original request returns.
        """
        cfg = session_state.active_cfg
        thread_id = session_state.connection_id
        kill_result = None
        killed = False

        # 1) Kill the running query on the server side via a fresh connection
        if cfg and thread_id and PYMYSQL_AVAILABLE:
            try:
                killer = pymysql.connect(
                    host=cfg.host,
                    port=cfg.port,
                    user=cfg.user,
                    password=cfg.password,
                    database=cfg.database,
                    connect_timeout=5,
                    autocommit=True,
                )
                try:
                    with killer.cursor() as cur:
                        cur.execute(f"KILL QUERY {int(thread_id)}")
                    kill_result = f"KILL QUERY {thread_id} 전송 완료"
                    killed = True
                finally:
                    try:
                        killer.close()
                    except Exception:
                        pass
            except Exception as e:
                kill_result = f"KILL 실패: {e}"

        # 2) Also force-close our cached connection so the blocked execute()
        #    unwinds even if KILL couldn't be sent (e.g., no thread_id cached).
        try:
            session_state.close()
        except Exception:
            pass

        return {
            "status": "cancelled",
            "killed": killed,
            "thread_id": thread_id,
            "detail": kill_result or "캐시된 연결을 닫았습니다. (KILL 보낼 thread_id 없음)",
        }

    # --- AI Integration Routes ---
    # call_ai_api, prompt templates, and context builder live in ai_client.py
    # (imported at the top of this file) so other tools can reuse them.

    @app.route("/api/ai_test", methods=["POST"])
    def api_ai_test():
        """Quickly verify the configured AI provider is reachable and responds.

        Sends a tiny 'ping' prompt with a short timeout (default 15s) so the user
        gets fast feedback on credentials / network / agent configuration.
        """
        import time as _time
        data = request.json or {}
        provider = (data.get("provider") or "gemini").lower()
        api_key = (data.get("api_key") or "").strip()
        model = data.get("model") or "gemini-2.5-flash"
        base_url = (data.get("base_url") or "").strip() or None
        gateway_params = data.get("gateway_params") or None
        try:
            timeout = int(data.get("timeout") or 15)
        except (TypeError, ValueError):
            timeout = 15
        timeout = max(3, min(60, timeout))

        # Same validation as ai_chat
        if provider in ("gemini", "openai", "anthropic") and not api_key:
            return {"status": "error", "error": "API Key가 필요합니다."}, 400
        if provider == "custom" and not base_url:
            return {"status": "error", "error": "Custom endpoint은 Base URL이 필요합니다."}, 400
        if provider == "gateway" and not gateway_params:
            return {"status": "error", "error": "AI Gateway 설정이 누락되었습니다."}, 400

        # Minimal ping — just want a 200 response, content doesn't matter.
        messages = [{"role": "user", "content": "Reply briefly with the word OK."}]

        started = _time.time()
        try:
            res = call_ai_api(
                provider, api_key, model, messages,
                base_url=base_url, gateway_params=gateway_params, timeout=timeout,
            )
        except Exception as e:
            elapsed_ms = int((_time.time() - started) * 1000)
            return {"status": "error", "error": f"Unexpected: {e}", "elapsed_ms": elapsed_ms}
        elapsed_ms = int((_time.time() - started) * 1000)

        if res.get("error"):
            return {"status": "error", "error": res["error"], "elapsed_ms": elapsed_ms}

        reply = (res.get("reply") or "").strip()
        preview = reply[:120] + ("…" if len(reply) > 120 else "")
        return {
            "status": "ok",
            "provider": provider,
            "model": model if provider not in ("gateway",) else "(agent-defined)",
            "elapsed_ms": elapsed_ms,
            "reply_preview": preview,
        }

    @app.route("/api/ai_chat", methods=["POST"])
    def api_ai_chat():
        data = request.json or {}
        msg = data.get("message", "").strip()
        provider = (data.get("provider") or "gemini").lower()
        model = data.get("model", "gemini-2.5-flash")
        api_key = data.get("api_key", "").strip()
        base_url = (data.get("base_url") or "").strip() or None
        gateway_params = data.get("gateway_params") or None
        custom_sys_inst = data.get("instruction", "").strip()
        sql = data.get("sql", "").strip()
        plan = data.get("plan", "").strip()
        erd = data.get("erd", "").strip()
        relationships = data.get("relationships") or []
        digest_stats = data.get("digest_stats") or None
        try:
            timeout = int(data.get("timeout") or 90)
        except (TypeError, ValueError):
            timeout = 90
        timeout = max(10, min(300, timeout))

        # Per-provider config validation (gateway/custom don't need an API key)
        if provider in ("gemini", "openai", "anthropic") and not api_key:
            return {"error": "API Key is required to call the AI assistant."}
        if provider == "custom" and not base_url:
            return {"error": "Custom endpoint은 Base URL이 필요합니다."}
        if provider == "gateway" and not gateway_params:
            return {"error": "AI Gateway 설정이 누락되었습니다."}

        # Gateway agents have their own built-in instructions baked into the
        # agent_id/agent_code on the server side. We only inject a system
        # message when the user explicitly typed an override — empty textarea
        # ⇒ defer to the agent's own configuration.
        if provider == "gateway":
            system_instruction = custom_sys_inst if custom_sys_inst else None
        else:
            system_instruction = pick_default_system_instruction(
                custom=custom_sys_inst,
                has_erd=bool(erd or relationships),
            )

        context_msg = build_chat_context(
            sql=sql,
            plan=plan,
            erd=erd,
            relationships=relationships,
            digest_stats=digest_stats,
            user_question=msg,
        )

        messages = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": context_msg})

        res = call_ai_api(
            provider, api_key, model, messages,
            base_url=base_url, gateway_params=gateway_params, timeout=timeout,
        )
        return res

    @app.route("/", methods=["GET"])
    def index():
        return HTML_TEMPLATE

    @app.route("/assets/<path:filename>", methods=["GET"])
    def serve_asset(filename):
        # Whitelist guard — only known assets are served
        if filename not in _ASSET_WHITELIST:
            return ("Asset not allowed.", 403)

        data = _try_load_asset(filename, allow_network=True)
        if data is None:
            # Graceful stub keeps the page functional (no JS error cascade)
            data = _asset_missing_stub(filename)
            status = 200  # Browser will execute the stub which surfaces a console warning

        else:
            status = 200

        mimetype = 'application/javascript' if filename.endswith('.js') else 'application/octet-stream'
        from flask import Response
        resp = Response(data, status=status, mimetype=mimetype)
        # Cache for one hour on the client side — assets are versioned by filename
        resp.headers['Cache-Control'] = 'public, max-age=3600'
        return resp


def main():
    import argparse
    parser = argparse.ArgumentParser(description="MySQL Performance Tuning Helper")
    parser.add_argument("--web", action="store_true", help="Start the web server")
    parser.add_argument("--port", type=int, default=5001, help="Port to run the web server on (default: 5001)")
    parser.add_argument("--no-asset-preload", action="store_true",
                        help="Skip startup asset preload (offline-only environments where CDN timeout slows startup)")
    args = parser.parse_args()

    # Automatically start web server since we are primarily a web utility!
    if FLASK_AVAILABLE:
        print(f"Starting web server at http://127.0.0.1:{args.port}")
        # Preload static assets (offline-friendly with online fallback)
        if not args.no_asset_preload:
            print("Preloading static assets...")
            try:
                preload_assets(verbose=True)
            except Exception as e:
                print(f"  [asset] preload error: {e}")
        app.run(host="127.0.0.1", port=args.port, debug=False)
    else:
        print("Flask is not installed. Web dashboard is unavailable. Run 'pip install flask'")


if __name__ == "__main__":
    main()
