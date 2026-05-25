"""Simple Oracle DB query example using python-oracledb."""

import html
import os
import re
import sys
import traceback
from datetime import datetime
from dataclasses import dataclass, field
from typing import Optional

import glob

try:
    import oracledb
    # DPY-3015 방지: 10G 패스워드 verifier는 Thin 모드에서 미지원 → Thick 모드 활성화
    # ORACLE_HOME 및 일반 설치 경로에서 Oracle Client를 자동 탐색
    def _find_oracle_client_dir():
        """Oracle Client lib 디렉토리를 자동 탐색하여 반환."""
        # 1) ORACLE_HOME 환경변수
        oracle_home = os.environ.get("ORACLE_HOME", "")
        if oracle_home:
            for sub in ["bin", ""]:
                candidate = os.path.join(oracle_home, sub) if sub else oracle_home
                if os.path.isfile(os.path.join(candidate, "oci.dll")):
                    return candidate

        # 2) PATH에서 oci.dll 탐색
        for p in os.environ.get("PATH", "").split(";"):
            p = p.strip()
            if p and os.path.isfile(os.path.join(p, "oci.dll")):
                return p

        # 3) 일반적인 Oracle Client 설치 경로 탐색
        common_patterns = [
            r"C:\oracle\product\*\client*\bin",
            r"C:\oracle\product\*\dbhome*\bin",
            r"C:\app\*\product\*\client*\bin",
            r"C:\app\*\product\*\dbhome*\bin",
            r"C:\oracle\instantclient*",
            r"C:\instantclient*",
            r"C:\WINDOWS.X64_*\bin",
        ]
        for pattern in common_patterns:
            matches = glob.glob(pattern)
            for m in matches:
                if os.path.isfile(os.path.join(m, "oci.dll")):
                    return m

        return None

    # --- Thick 모드 초기화 (한 번만 호출) ---
    _thick_mode_ok = False
    _client_dir = _find_oracle_client_dir()

    # ORACLE_HOME 환경변수 자동 설정
    if _client_dir and not os.environ.get("ORACLE_HOME"):
        if os.path.basename(_client_dir).lower() == "bin":
            os.environ["ORACLE_HOME"] = os.path.dirname(_client_dir)
        else:
            os.environ["ORACLE_HOME"] = _client_dir
        print(f"ORACLE_HOME auto-set to: {os.environ['ORACLE_HOME']}")

    try:
        if _client_dir:
            oracledb.init_oracle_client(lib_dir=_client_dir)
        else:
            oracledb.init_oracle_client()
        _thick_mode_ok = True
        print(f"Oracle Thick mode enabled. (lib_dir={_client_dir})")
    except Exception as e:
        print(f"[WARNING] Thick mode init failed: {e}")

    if not _thick_mode_ok:
        print("[WARNING] Running in Thin mode. 10G password verifier (DPY-3015) will NOT work.")
        print("         Set ORACLE_HOME or ensure oci.dll is in PATH.")
    # PyInstaller 빌드 시 암호화 관련 종속성이 누락되는 에러(DPY-3016)를 방지하기 위한 명시적 임포트
    try:
        import cryptography.hazmat.primitives.kdf.pbkdf2
        import cryptography.hazmat.backends
    except ImportError:
        pass
except ImportError:
    print("Error: oracledb module is not installed. Install with: pip install oracledb")
    sys.exit(1)

try:
    from flask import Flask, request, render_template_string
    FLASK_AVAILABLE = True
except ImportError:
    FLASK_AVAILABLE = False

try:
    import sqlparse
    from sqlparse.sql import IdentifierList, Identifier, Parenthesis
    SQLPARSE_AVAILABLE = True
except ImportError:
    SQLPARSE_AVAILABLE = False


def log_error_to_file(msg: str) -> None:
    """Write an error message to the local log file."""
    try:
        with open("oracle_parser_error.log", "a", encoding="utf-8") as f:
            f.write(f"--- {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ---\n{msg}\n\n")
    except Exception:
        pass

DEFAULT_QUERY = (
    "SELECT OWNER, SEGMENT_NAME, SEGMENT_TYPE, ROUND(SUM(BYTES) / 1024 / 1024, 2) AS SIZE_MB "
    "FROM DBA_SEGMENTS "
    "WHERE OWNER = 'TEST' "
    "GROUP BY OWNER, SEGMENT_NAME, SEGMENT_TYPE "
    "ORDER BY SIZE_MB DESC"
)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class OracleConfig:
    host: str = field(default_factory=lambda: os.environ.get("ORACLE_HOST", "localhost"))
    port: str = field(default_factory=lambda: os.environ.get("ORACLE_PORT", "1521"))
    service_name: Optional[str] = field(default_factory=lambda: os.environ.get("ORACLE_SERVICE"))
    sid: str = field(default_factory=lambda: os.environ.get("ORACLE_SID", "ORCL"))
    user: str = field(default_factory=lambda: os.environ.get("ORACLE_USER", "system"))
    password: str = field(default_factory=lambda: os.environ.get("ORACLE_PASSWORD", "oracle"))

    @property
    def dsn(self) -> str:
        if self.service_name:
            return oracledb.makedsn(self.host, self.port, service_name=self.service_name)
        return oracledb.makedsn(self.host, self.port, sid=self.sid)

    @property
    def connect_target(self) -> str:
        if self.service_name:
            return f"SERVICE={self.service_name}"
        return f"SID={self.sid}"



# ---------------------------------------------------------------------------
# DB status info
# ---------------------------------------------------------------------------

@dataclass
class DbInfo:
    db_name: str = "UNKNOWN"
    version: str = "UNKNOWN"
    host: str = "UNKNOWN"
    connect_target: str = "UNKNOWN"
    user: str = "UNKNOWN"
    connection_id: str = ""
    connected: bool = False
    error: str = ""


def get_db_info(config: Optional[OracleConfig] = None) -> DbInfo:
    """Connect to Oracle and return DB name, version, host, connection status."""
    cfg = config or OracleConfig()
    info = DbInfo(
        host=cfg.host,
        connect_target=cfg.connect_target,
        user=cfg.user,
    )
    try:
        with get_connection(cfg) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT NAME, DB_UNIQUE_NAME FROM V$DATABASE"
            )
            row = cursor.fetchone()
            if row:
                info.db_name = row[1] if row[1] else row[0]

            # BANNER_FULL은 18c 이상에서만 존재 → 11g/12c 호환을 위해 BANNER 폴백
            try:
                cursor.execute(
                    "SELECT BANNER_FULL FROM V$VERSION WHERE ROWNUM = 1"
                )
                ver_row = cursor.fetchone()
                if ver_row and ver_row[0]:
                    info.version = ver_row[0].split("\n")[0].strip()
            except Exception:
                cursor.execute(
                    "SELECT BANNER FROM V$VERSION WHERE ROWNUM = 1"
                )
                ver_row = cursor.fetchone()
                if ver_row and ver_row[0]:
                    info.version = ver_row[0].strip()

            # Connection ID (SID, SERIAL#) 조회
            try:
                cursor.execute(
                    "SELECT SID, SERIAL# FROM V$SESSION WHERE AUDSID = SYS_CONTEXT('USERENV', 'SESSIONID')"
                )
                sess_row = cursor.fetchone()
                if sess_row:
                    info.connection_id = f"{sess_row[0]},{sess_row[1]}"
            except Exception as e:
                info.connection_id = "UNKNOWN"

            info.connected = True
    except Exception as exc:
        info.error = str(exc)
        log_error_to_file(f"[DB Info Error]\n{traceback.format_exc()}")
    return info


# ---------------------------------------------------------------------------
# DB connection
# ---------------------------------------------------------------------------

def get_connection(config: Optional[OracleConfig] = None):
    """Create and return a verified Oracle DB connection."""
    cfg = config or OracleConfig()
    try:
        connection = oracledb.connect(user=cfg.user, password=cfg.password, dsn=cfg.dsn)
        print(f"Connected to Oracle {cfg.host}:{cfg.port} ({cfg.connect_target}) as {cfg.user}")
        try:
            connection.ping()
            print("Connection check passed.")
        except Exception:
            connection.close()
            raise
        return connection
    except Exception as exc:
        log_error_to_file(f"[DB Connection Failed]\n{traceback.format_exc()}")
        raise

# ---------------------------------------------------------------------------
# Global Session State (for Cancel & Load More)
# ---------------------------------------------------------------------------
class SessionState:
    def __init__(self):
        self.connection = None
        self.cursor = None
        self.columns = []
        self.current_user = None
        self.current_dsn = None
        self.row_counter = 0

    def get_or_create_connection(self, cfg: OracleConfig):
        # We assume for a single-user local tool, we just keep one connection
        # If config changes, we must reconnect.
        config_changed = False
        if self.connection:
            if self.current_user != cfg.user or self.current_dsn != cfg.dsn:
                config_changed = True
                
        if config_changed:
            try:
                self.connection.close()
            except: pass
            self.connection = None

        try:
            if self.connection:
                self.connection.ping()
        except Exception:
            if self.connection:
                try:
                    self.connection.close()
                except: pass
            self.connection = None
            
        if not self.connection:
            self.connection = oracledb.connect(user=cfg.user, password=cfg.password, dsn=cfg.dsn)
            self.current_user = cfg.user
            self.current_dsn = cfg.dsn
            
        return self.connection

    def cancel(self):
        if self.connection:
            try:
                self.connection.cancel()
                return True
            except Exception as e:
                log_error_to_file(f"[Cancel Error]\n{e}")
                return False
        return False
        
    def close_cursor(self):
        if self.cursor:
            try:
                self.cursor.close()
            except: pass
            self.cursor = None
            self.columns = []

session_state = SessionState()


# ---------------------------------------------------------------------------
# Shared DB object info fetcher  (replaces duplicated logic)
# ---------------------------------------------------------------------------

@dataclass
class ObjectInfo:
    owner: str = "NONE"
    obj_type: str = "UNKNOWN"
    size_mb: float = 0.0
    is_partitioned: str = "NO"
    last_analyzed: str = "NONE"
    indexes: list = field(default_factory=list)
    ddl: str = ""


def _fetch_object_detail(cursor, owner: str, obj_type: str, obj: str) -> ObjectInfo:
    """Fetch segment size, partition info, last_analyzed, indexes for a known owner+obj."""
    info = ObjectInfo(owner=owner, obj_type=obj_type)

    # Segment size
    cursor.execute(
        "SELECT ROUND(SUM(BYTES) / 1024 / 1024, 2) FROM DBA_SEGMENTS "
        "WHERE OWNER = :owner AND SEGMENT_NAME = :obj "
        "AND SEGMENT_TYPE IN ('TABLE','TABLE PARTITION','TABLE SUBPARTITION',"
        "'INDEX','INDEX PARTITION','CLUSTER')",
        owner=owner, obj=obj,
    )
    size_row = cursor.fetchone()
    info.size_mb = size_row[0] if size_row and size_row[0] is not None else 0.0

    # Partition type
    cursor.execute(
        "SELECT PARTITIONING_TYPE FROM DBA_PART_TABLES "
        "WHERE OWNER = :owner AND TABLE_NAME = :obj",
        owner=owner, obj=obj,
    )
    part_row = cursor.fetchone()
    if part_row:
        info.is_partitioned = f"YES ({part_row[0]})"

    # Last analyzed: DBA_TABLES first, fallback to DBA_OBJECTS LAST_DDL_TIME
    cursor.execute(
        "SELECT TO_CHAR(LAST_ANALYZED, 'YYYY-MM-DD HH24:MI:SS') "
        "FROM DBA_TABLES WHERE OWNER = :owner AND TABLE_NAME = :obj",
        owner=owner, obj=obj,
    )
    analyzed_row = cursor.fetchone()
    if analyzed_row and analyzed_row[0]:
        info.last_analyzed = analyzed_row[0]
    else:
        cursor.execute(
            "SELECT TO_CHAR(LAST_DDL_TIME, 'YYYY-MM-DD HH24:MI:SS') "
            "FROM DBA_OBJECTS WHERE OWNER = :owner AND OBJECT_NAME = :obj "
            "AND OBJECT_TYPE = :obj_type",
            owner=owner, obj=obj, obj_type=obj_type,
        )
        ddl_row = cursor.fetchone()
        if ddl_row and ddl_row[0]:
            info.last_analyzed = ddl_row[0]

    # Indexes with details
    cursor.execute(
        """
        SELECT 
            i.INDEX_NAME,
            i.UNIQUENESS,
            i.STATUS,
            i.BLEVEL,
            i.NUM_ROWS,
            i.DISTINCT_KEYS,
            i.LEAF_BLOCKS,
            i.CLUSTERING_FACTOR,
            TO_CHAR(i.LAST_ANALYZED, 'YYYY-MM-DD HH24:MI:SS') AS LAST_ANALYZED,
            (SELECT LISTAGG(c.COLUMN_NAME, ', ') WITHIN GROUP (ORDER BY c.COLUMN_POSITION) 
             FROM DBA_IND_COLUMNS c 
             WHERE c.INDEX_OWNER = i.OWNER AND c.INDEX_NAME = i.INDEX_NAME) AS COLUMNS,
            ROUND(NVL((SELECT SUM(s.BYTES) FROM DBA_SEGMENTS s 
                       WHERE s.OWNER = i.OWNER AND s.SEGMENT_NAME = i.INDEX_NAME), 0) / 1024 / 1024, 2) AS SIZE_MB
        FROM DBA_INDEXES i
        WHERE i.TABLE_OWNER = :owner AND i.TABLE_NAME = :obj
        ORDER BY i.INDEX_NAME
        """,
        owner=owner, obj=obj,
    )
    info.indexes = cursor.fetchall()

    # DDL for VIEW
    if obj_type == "VIEW":
        try:
            cursor.execute(
                "SELECT DBMS_METADATA.GET_DDL('VIEW', :obj, :owner) FROM DUAL",
                obj=obj, owner=owner
            )
            ddl_val = cursor.fetchone()
            if ddl_val and ddl_val[0]:
                info.ddl = ddl_val[0].read() if hasattr(ddl_val[0], 'read') else str(ddl_val[0])
        except Exception:
            pass

    return info


def _fetch_object_info_all_schemas(cursor, parsed_owner: str, obj: str) -> list:
    """Query DBA views for an object and return ObjectInfo for ALL matching schemas.

    Owner resolution:
      - SQL에 OWNER.TABLE 형식으로 명시 -> 해당 owner만 정확히 조회
      - owner 미명시(기본 TEST) -> 모든 스키마에서 검색하여 전부 반환
      - 없으면 빈 리스트 반환
    """
    upper_owner = parsed_owner.upper() if parsed_owner else "TEST"

    # Owner + type
    if upper_owner != "TEST":
        cursor.execute(
            "SELECT OWNER, OBJECT_TYPE FROM DBA_OBJECTS "
            "WHERE OWNER = :owner AND OBJECT_NAME = :obj "
            "AND OBJECT_TYPE NOT IN ('INDEX','SYNONYM','GRANT')",
            owner=upper_owner, obj=obj,
        )
    else:
        cursor.execute(
            "SELECT OWNER, OBJECT_TYPE FROM DBA_OBJECTS "
            "WHERE OBJECT_NAME = :obj "
            "AND OBJECT_TYPE NOT IN ('INDEX','SYNONYM','GRANT') "
            "ORDER BY OWNER",
            obj=obj,
        )
    rows = cursor.fetchall()
    if not rows:
        return []

    # 동일 OWNER에 여러 OBJECT_TYPE이 있을 수 있으므로 OWNER별로 한 건만 (첫 번째 type 우선)
    seen_owners = {}
    for row_owner, row_type in rows:
        if row_owner not in seen_owners:
            seen_owners[row_owner] = row_type

    results = []
    for owner, obj_type in seen_owners.items():
        try:
            info = _fetch_object_detail(cursor, owner, obj_type, obj)
            results.append(info)
        except Exception:
            info = ObjectInfo(owner=owner, obj_type=obj_type)
            results.append(info)

    return results


def _fetch_all_object_info(objects: set, config: OracleConfig) -> list:
    """Return a list of (obj_name, ObjectInfo) for all objects across all schemas."""
    result = []
    with get_connection(config) as connection:
        cursor = connection.cursor()
        for parsed_owner, obj in sorted(objects):
            try:
                infos = _fetch_object_info_all_schemas(cursor, parsed_owner, obj)
                if infos:
                    for info in infos:
                        result.append((obj, info))
                else:
                    result.append((obj, ObjectInfo()))
            except Exception as exc:
                print(f"Warning: could not fetch info for {parsed_owner}.{obj}: {exc}")
                log_error_to_file(f"[Object Fetch Warning] {parsed_owner}.{obj}\n{traceback.format_exc()}")
                result.append((obj, ObjectInfo()))
    return result


# ---------------------------------------------------------------------------
# SQL parsing
# ---------------------------------------------------------------------------

def _extract_cte_names(sql: str) -> set:
    """Return CTE alias names from a WITH clause by tracking parenthesis depth.

    기존 정규식(WITH...SELECT)은 서브쿼리 내부 SELECT에서 조기 종료되어
    두 번째 이후 CTE를 놓치는 버그가 있었음.
    괄호 depth를 직접 추적하여 depth=0 구간의 'NAME AS (' 패턴만 수집.
    """
    cte_names: set = set()
    sql_upper = sql.upper().strip()

    if not sql_upper.startswith('WITH'):
        return cte_names

    pos = 4  # skip 'WITH'
    length = len(sql_upper)
    depth = 0
    depth0_buf: list = []

    while pos < length:
        ch = sql_upper[pos]
        if ch == '(':
            if depth == 0:
                chunk = ''.join(depth0_buf).strip()
                m = re.search(r'\b([A-Z0-9_]+)\s+AS\s*$', chunk)
                if m:
                    cte_names.add(m.group(1))
                depth0_buf = []
            depth += 1
        elif ch == ')':
            depth -= 1
        else:
            if depth == 0:
                depth0_buf.append(ch)
        pos += 1

    return cte_names


def _get_identifiers(token, cte_names: set) -> set:
    """Extract (owner, table) pairs from an sqlparse identifier token."""
    objects: set = set()
    if isinstance(token, IdentifierList):
        for identifier in token.get_identifiers():
            objects.update(_get_identifiers(identifier, cte_names))
    elif isinstance(token, Identifier):
        if any(isinstance(t, Parenthesis) for t in token.tokens):
            objects.update(_extract_from_token(token, cte_names))
        else:
            real_name = token.get_real_name()
            if real_name:
                real_name = real_name.upper()
                if real_name not in cte_names:
                    owner = token.get_parent_name()
                    owner = owner.upper() if owner else "TEST"
                    objects.add((owner, real_name))
    elif token.is_group:
        objects.update(_extract_from_token(token, cte_names))
    return objects


def _extract_from_token(token, cte_names: set) -> set:
    """Recursively walk sqlparse tokens to find table references."""
    objects: set = set()
    if not token.is_group:
        return objects

    idx = 0
    while idx < len(token.tokens):
        t = token.tokens[idx]

        if t.ttype is sqlparse.tokens.Keyword:
            val = t.value.upper()
            if val == "FROM" or "JOIN" in val:
                next_t = token.token_next(idx, skip_ws=True, skip_cm=True)
                if next_t:
                    if isinstance(next_t, tuple):
                        next_tok = next_t[1]
                    else:
                        next_tok = token.tokens[next_t] if next_t < len(token.tokens) else None
                    if next_tok:
                        objects.update(_get_identifiers(next_tok, cte_names))

        elif t.ttype is sqlparse.tokens.Keyword.DML:
            val = t.value.upper()
            if val == "UPDATE":
                next_t = token.token_next(idx, skip_ws=True, skip_cm=True)
                if next_t:
                    if isinstance(next_t, tuple):
                        next_tok = next_t[1]
                    else:
                        next_tok = token.tokens[next_t] if next_t < len(token.tokens) else None
                    if next_tok:
                        objects.update(_get_identifiers(next_tok, cte_names))
            elif val == "INSERT":
                next_t = token.token_next(idx, skip_ws=True, skip_cm=True)
                if next_t:
                    if isinstance(next_t, tuple):
                        next_idx = next_t[0]
                        next_tok = next_t[1]
                    else:
                        next_idx = next_t
                        next_tok = token.tokens[next_idx] if next_idx < len(token.tokens) else None
                        
                    if next_tok and next_tok.ttype is sqlparse.tokens.Keyword and next_tok.value.upper() == "INTO":
                        next_t2 = token.token_next(next_idx, skip_ws=True, skip_cm=True)
                        if next_t2:
                            if isinstance(next_t2, tuple):
                                next_tok2 = next_t2[1]
                            else:
                                next_tok2 = token.tokens[next_t2] if next_t2 < len(token.tokens) else None
                            if next_tok2:
                                objects.update(_get_identifiers(next_tok2, cte_names))

        if t.is_group:
            objects.update(_extract_from_token(t, cte_names))

        idx += 1

    return objects


def _parse_table_reference(table_ref: str) -> tuple:
    parts = table_ref.split(".")
    if len(parts) == 2:
        return (parts[0].upper(), parts[1].upper())
    if len(parts) == 1:
        return ("TEST", parts[0].upper())
    return (parts[0].upper(), parts[-1].upper())


def _split_table_list(from_clause: str) -> list:
    """Split a FROM clause by commas, ignoring commas inside parentheses."""
    parts, depth, current = [], 0, ""
    for char in from_clause:
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(depth - 1, 0)
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
            continue
        current += char
    if current.strip():
        parts.append(current)
    return parts


def extract_table_objects_regex(sql: str) -> set:
    """Regex-based table extraction — scans ALL FROM/JOIN clauses individually.

    이전 구현은 첫 번째 FROM 절만 파싱해서 다중 서브쿼리/CTE 내부 테이블을 놓쳤음.
    FROM/JOIN 키워드 뒤 토큰을 전체 스캔하는 방식으로 교체.
    """
    sql_upper = sql.upper()
    objects: set = set()
    cte_names = _extract_cte_names(sql)

    SKIP_KEYWORDS = {
        'WHERE', 'SET', 'ON', 'AND', 'OR', 'NOT', 'IN', 'IS', 'NULL',
        'LIKE', 'BETWEEN', 'EXISTS', 'CASE', 'WHEN', 'THEN', 'ELSE', 'END',
        'GROUP', 'ORDER', 'HAVING', 'UNION', 'INTERSECT', 'MINUS',
        'START', 'CONNECT', 'PRIOR', 'BY', 'WITH', 'AS', 'SELECT',
        'INSERT', 'UPDATE', 'DELETE', 'MERGE', 'INTO',
    }

    # FROM <table> — 각 FROM 마다 개별 스캔
    for m in re.finditer(r'\bFROM\s+([A-Z0-9_$#]+(?:\.[A-Z0-9_$#]+)?)', sql_upper):
        token = m.group(1).strip()
        if token and token not in SKIP_KEYWORDS:
            owner, obj = _parse_table_reference(token)
            if obj not in cte_names:
                objects.add((owner, obj))

    # JOIN <table>
    for m in re.finditer(r'\bJOIN\s+([A-Z0-9_$#]+(?:\.[A-Z0-9_$#]+)?)', sql_upper):
        token = m.group(1).strip()
        if token and token not in SKIP_KEYWORDS:
            owner, obj = _parse_table_reference(token)
            if obj not in cte_names:
                objects.add((owner, obj))

    # INSERT INTO, UPDATE, DELETE FROM, MERGE INTO
    for keyword in [r'INSERT\s+INTO', r'UPDATE', r'DELETE\s+FROM', r'MERGE\s+INTO']:
        for m in re.finditer(r'\b' + keyword + r'\s+([A-Z0-9_$#]+(?:\.[A-Z0-9_$#]+)?)', sql_upper):
            owner, obj = _parse_table_reference(m.group(1))
            if obj not in cte_names:
                objects.add((owner, obj))

    return objects


def extract_table_objects(sql: str) -> set:
    """Extract table objects from SQL using sqlparse (with regex fallback)."""
    objects: set = set()
    cte_names = _extract_cte_names(sql)

    if SQLPARSE_AVAILABLE:
        try:
            parsed = sqlparse.parse(sql)
            for statement in parsed:
                objects.update(_extract_from_token(statement, cte_names))
        except Exception:
            pass

    if not objects:
        objects = extract_table_objects_regex(sql)

    return objects


def extract_function_objects(sql: str) -> set:
    """Extract candidate user-defined functions and procedures from SQL using regex (Oracle syntax)."""
    sql_clean = re.sub(r'--.*', '', sql)
    sql_clean = re.sub(r'/\*.*?\*/', '', sql_clean, flags=re.DOTALL)
    
    # 1. Function call pattern: [schema.]name( or [package.]name( or [schema.package.]name(
    func_pattern = re.compile(r'\b([a-zA-Z_][a-zA-Z0-9_$#]*(?:\.[a-zA-Z_][a-zA-Z0-9_$#]*){0,2})\s*\(', re.IGNORECASE)
    matches = func_pattern.findall(sql_clean)
    
    # 2. Procedure call pattern: CALL name, EXECUTE name, EXEC name
    proc_pattern = re.compile(r'\b(?:CALL|EXECUTE|EXEC)\s+([a-zA-Z_][a-zA-Z0-9_$#]*(?:\.[a-zA-Z_][a-zA-Z0-9_$#]*){0,2})\b', re.IGNORECASE)
    proc_matches = proc_pattern.findall(sql_clean)
    
    builtin_funcs = {
        "nvl", "decode", "coalesce", "substr", "instr", "to_char", "to_date", "to_number", 
        "trunc", "round", "sysdate", "upper", "lower", "replace", "trim", "lpad", "rpad", 
        "length", "concat", "sum", "avg", "count", "max", "min", "least", "greatest", 
        "abs", "ceil", "floor", "power", "sqrt", "mod", "add_months", "last_day", 
        "months_between", "next_day", "row_number", "rank", "dense_rank", "lag", "lead", 
        "first_value", "last_value", "stddev", "variance", "listagg", "sys_guid", "uid", 
        "user", "userenv", "vsize", "cast", "extract", "nvl2", "nullif", "lnnvl", "sin", 
        "cos", "tan", "asin", "acos", "atan", "sinh", "cosh", "tanh", "ln", "log", "exp",
        "in", "exists", "between", "like", "and", "or", "not", "is", "null", "any", "some", "all"
    }
    
    candidates = set()
    for m in matches:
        parts = m.split('.')
        base_name = parts[-1].lower()
        if base_name not in builtin_funcs:
            candidates.add((m, "function"))
            
    for pm in proc_matches:
        parts = pm.split('.')
        base_name = parts[-1].lower()
        if base_name not in builtin_funcs:
            candidates.add((pm, "procedure"))
            
    return candidates


# ---------------------------------------------------------------------------
# Console output
# ---------------------------------------------------------------------------

def parse_sql_objects(sql: str, config: Optional[OracleConfig] = None) -> None:
    """Parse SQL, print object details to stdout."""
    cfg = config or OracleConfig()
    normalized_sql = re.sub(r'\s+', ' ', sql.strip())
    print(f"Normalized SQL: {normalized_sql}")

    objects = extract_table_objects(normalized_sql)
    if not objects:
        print("No SQL objects found in statement.")
        return

    db_info_list = _fetch_all_object_info(objects, cfg)

    print("\nParsed Objects:")
    print("| OWNER | OBJECT_NAME | TYPE | SIZE_MB | IS_PARTITIONED | LAST_ANALYZED | INDEXES |")
    print("|---|---|---|---|---|---|---|")
    for obj, info in db_info_list:
        indexes_str = "NONE"
        if info.indexes:
            indexes_str = ", ".join([f"{name}({cols})" for name, cols in info.indexes])

        print(
            f"| {info.owner} | {obj} | {info.obj_type} | {info.size_mb} "
            f"| {info.is_partitioned} | {info.last_analyzed} | {indexes_str} |"
        )


# ---------------------------------------------------------------------------
# HTML output
# ---------------------------------------------------------------------------

def _highlight_sql(sql: str) -> str:
    """Apply simple keyword highlighting to a SQL string (returns HTML)."""
    keywords = [
        "SELECT", "FROM", "WHERE", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER",
        "ON", "AND", "OR", "NOT", "IN", "IS", "NULL", "AS", "GROUP", "BY",
        "ORDER", "HAVING", "UNION", "ALL", "DISTINCT", "INSERT", "INTO",
        "UPDATE", "SET", "DELETE", "MERGE", "WITH", "CASE", "WHEN", "THEN",
        "ELSE", "END", "EXISTS", "BETWEEN", "LIKE", "ROUND", "SUM", "COUNT",
        "MAX", "MIN", "AVG", "DECODE", "NVL", "COALESCE", "ASC", "DESC",
    ]
    safe = html.escape(sql)
    pattern = r'\b(' + '|'.join(keywords) + r')\b'
    highlighted = re.sub(
        pattern,
        r'<span class="sql-kw">\1</span>',
        safe,
        flags=re.IGNORECASE,
    )
    highlighted = re.sub(r"('.*?')", r'<span class="sql-str">\1</span>', highlighted)
    highlighted = re.sub(r'\b(\d+(?:\.\d+)?)\b', r'<span class="sql-num">\1</span>', highlighted)
    return highlighted


def format_normalized_sql(sql: str) -> str:
    """Prettify SQL for presentation, keeping SELECT clause elements inline."""
    # Remove excessive whitespaces first
    single_line = re.sub(r'\s+', ' ', sql.strip())
    
    # Prettify keyword linebreaks
    replacements = [
        (r'\bSELECT\b', '\nSELECT'),
        (r'\bFROM\b', '\nFROM'),
        (r'\bWHERE\b', '\nWHERE'),
        (r'\bGROUP\s+BY\b', '\nGROUP BY'),
        (r'\bORDER\s+BY\b', '\nORDER BY'),
        (r'\bHAVING\b', '\nHAVING'),
        (r'\bLEFT\s+JOIN\b', '\nLEFT JOIN'),
        (r'\bRIGHT\s+JOIN\b', '\nRIGHT JOIN'),
        (r'\bINNER\s+JOIN\b', '\nINNER JOIN'),
        (r'\bOUTER\s+JOIN\b', '\nOUTER JOIN'),
        (r'\bJOIN\b', '\nJOIN'),
        (r'\bUNION\b', '\nUNION'),
        (r'\bINTERSECT\b', '\nINTERSECT'),
        (r'\bMINUS\b', '\nMINUS'),
        (r'\bAND\b', '\n  AND'),
        (r'\bOR\b', '\n  OR'),
    ]
    
    formatted = single_line
    for pattern, repl in replacements:
        formatted = re.compile(pattern, re.IGNORECASE).sub(repl, formatted)
        
    lines = []
    for line in formatted.split('\n'):
        line_str = line.strip()
        if not line_str:
            continue
        # Capitalize leading keywords in each line to make it look professional
        words = line_str.split()
        if words:
            first_word = words[0].upper()
            if first_word in ["SELECT", "FROM", "WHERE", "GROUP", "ORDER", "HAVING", "UNION", "LEFT", "RIGHT", "INNER", "JOIN", "AND", "OR"]:
                if len(words) >= 2 and words[0].upper() in ["GROUP", "ORDER"] and words[1].upper() == "BY":
                    line_str = words[0].upper() + " " + words[1].upper() + " " + " ".join(words[2:])
                elif len(words) >= 2 and words[0].upper() in ["LEFT", "RIGHT", "INNER", "OUTER"] and words[1].upper() == "JOIN":
                    line_str = words[0].upper() + " " + words[1].upper() + " " + " ".join(words[2:])
                elif words[0].upper() in ["AND", "OR"]:
                    line_str = "  " + words[0].upper() + " " + " ".join(words[1:])
                else:
                    line_str = words[0].upper() + " " + " ".join(words[1:])
        lines.append(line_str)
        
    return "\n".join(lines)


def parse_sql_to_html(sql: str, config: OracleConfig) -> tuple:
    """Parse SQL and return a tuple (HTML string, partitioned_tables list)."""
    normalized_sql = re.sub(r'\s+', ' ', sql.strip())
    partitioned_tables = []

    try:
        objects = extract_table_objects(normalized_sql)
        func_candidates = extract_function_objects(normalized_sql)
        parts = []

        if not objects and not func_candidates:
            parts.append(
                "<div class='no-result'>"
                "<span class='no-result-icon'>&#9432;</span>"
                " No SQL objects found in statement."
                "</div>"
            )
        else:
            db_info_list = []
            db_routine_list = []
            db_error = None
            try:
                db_info_list = _fetch_all_object_info(objects, config)
                
                # Fetch routines from Oracle DB if candidates exist
                if func_candidates:
                    with get_connection(config) as connection:
                        cursor = connection.cursor()
                        for name, type_hint in sorted(func_candidates):
                            parts_name = name.upper().split('.')
                            if len(parts_name) == 3:
                                schema_part = parts_name[0]
                                name_part = parts_name[1]
                            elif len(parts_name) == 2:
                                schema_part = parts_name[0]
                                name_part = parts_name[1]
                            else:
                                schema_part = None
                                name_part = parts_name[0]
                                
                            if schema_part:
                                cursor.execute(
                                    "SELECT OWNER, OBJECT_NAME, OBJECT_TYPE FROM DBA_OBJECTS "
                                    "WHERE OWNER = :owner AND OBJECT_NAME = :name "
                                    "AND OBJECT_TYPE IN ('FUNCTION','PROCEDURE','PACKAGE')",
                                    owner=schema_part, name=name_part
                                )
                                rows = cursor.fetchall()
                                if not rows:
                                    cursor.execute(
                                        "SELECT OWNER, OBJECT_NAME, OBJECT_TYPE FROM DBA_OBJECTS "
                                        "WHERE OBJECT_NAME = :name "
                                        "AND OBJECT_TYPE IN ('FUNCTION','PROCEDURE','PACKAGE') "
                                        "ORDER BY OWNER",
                                        name=schema_part
                                    )
                                    rows = cursor.fetchall()
                            else:
                                cursor.execute(
                                    "SELECT OWNER, OBJECT_NAME, OBJECT_TYPE FROM DBA_OBJECTS "
                                    "WHERE OBJECT_NAME = :name "
                                    "AND OBJECT_TYPE IN ('FUNCTION','PROCEDURE','PACKAGE') "
                                    "ORDER BY OWNER",
                                    name=name_part
                                )
                                rows = cursor.fetchall()
                                
                            if rows:
                                for row_owner, row_name, row_type in rows:
                                    r_type = row_type.lower()
                                    r_ddl = ""
                                    try:
                                        q_type = row_type.upper()
                                        cursor.execute(
                                            f"SELECT DBMS_METADATA.GET_DDL(:q_type, :name, :owner) FROM DUAL",
                                            q_type=q_type, name=name_part, owner=row_owner
                                        )
                                        ddl_row = cursor.fetchone()
                                        if ddl_row and ddl_row[0]:
                                            r_ddl = ddl_row[0].read() if hasattr(ddl_row[0], 'read') else str(ddl_row[0])
                                    except Exception:
                                        pass
                                    db_routine_list.append((name, r_type, row_owner, r_ddl))
            except Exception as exc:
                db_error = str(exc)

            # Build metadata summary list
            summary_list = []
            if not db_error and (db_info_list or db_routine_list):
                for obj, info in db_info_list:
                    obj_type = "테이블"
                    if info.obj_type == "VIEW":
                        obj_type = "뷰"
                    elif info.obj_type and info.obj_type != "UNKNOWN":
                        obj_type = info.obj_type.lower()
                    
                    size_str = "none"
                    if info.size_mb > 0:
                        size_str = f"{info.size_mb:.2f} MB"
                        
                    summary_list.append({
                        "type": obj_type,
                        "name": f"{info.owner}.{obj}" if info.owner != "NONE" else obj,
                        "size_mb": size_str
                    })
                for name, obj_type, owner, r_ddl in db_routine_list:
                    summary_list.append({
                        "type": obj_type,
                        "name": f"{owner}.{name}" if owner else name,
                        "size_mb": "none"
                    })
            else:
                for owner, obj in sorted(objects):
                    obj_type = "뷰" if obj.lower().startswith("vw_") or obj.lower().startswith("v_") else "테이블"
                    summary_list.append({
                        "type": obj_type,
                        "name": f"{owner}.{obj}" if owner != "TEST" else obj,
                        "size_mb": "none"
                    })
                for name, type_hint in sorted(func_candidates):
                    summary_list.append({
                        "type": type_hint,
                        "name": name,
                        "size_mb": "none"
                    })

            # Build Metadata Summary Table HTML
            types_count = {}
            for item in summary_list:
                t = item["type"]
                types_count[t] = types_count.get(t, 0) + 1

            badge_cards_html = ""
            for t in ["테이블", "뷰", "function", "procedure", "package"]:
                cnt = types_count.get(t, 0)
                badge_cards_html += (
                    f"<div style='background: var(--surface2); padding: 10px 14px; border-radius: 8px;"
                    f" border: 1px solid var(--border); flex: 1; text-align: center; min-width: 100px;'>"
                    f"<div style='font-size: 10px; color: var(--muted); margin-bottom: 4px;'>{t.upper()}</div>"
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
                    f"<td style='text-align: right; font-family: var(--font);'>{html.escape(item['size_mb'])}</td>"
                    f"</tr>"
                )

            summary_table_html = (
                f"<div style='background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 16px; margin-bottom: 20px;'>"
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
                f"        {summary_rows_html if summary_rows_html else '<tr><td colspan=3 style=text-align:center;color:var(--muted);>검출된 오브젝트가 없습니다.</td></tr>'}"
                f"      </tbody>"
                f"    </table>"
                f"  </div>"
                f"</div>"
            )

            parts.append(summary_table_html)

            # If there's a DB error OR we got no info back for any object, show the simplified table.
            if db_error or (not db_info_list and not db_routine_list):
                if db_error:
                    parts.append(
                        f"<div class='error-bar'><strong>DB Error:</strong> Could not fetch details. {html.escape(db_error)}</div>"
                    )
                else:
                    parts.append(
                        "<div class='no-result'><strong>Warning:</strong> Could not retrieve details for any objects. Check permissions on DBA views.</div>"
                    )

                parts.append(
                    "<div class='result-panel'>"
                    "<div class='panel-header'><span class='panel-title'>Parsed objects (details unavailable)</span></div>"
                    "<div class='table-scroll'><table><thead><tr><th>OWNER</th><th>OBJECT_NAME</th><th>TYPE</th></tr></thead><tbody>"
                )
                for owner, obj in sorted(objects):
                    obj_type = "VIEW" if obj.lower().startswith("vw_") or obj.lower().startswith("v_") else "TABLE"
                    parts.append(f"<tr><td>{html.escape(owner)}</td><td><strong>{html.escape(obj)}</strong></td><td><span class='type-badge'>{obj_type}</span></td></tr>")
                for name, type_hint in sorted(func_candidates):
                    parts.append(f"<tr><td>—</td><td><strong>{html.escape(name)}</strong></td><td><span class='type-badge' style='background:rgba(210,153,34,0.15); color:var(--orange); border-color:rgba(210,153,34,0.25);'>{type_hint.upper()}</span></td></tr>")
                parts.append("</tbody></table></div></div>")
            else:
                # --- DB info is available: Show full details ---
                total_size = sum(info.size_mb for _, info in db_info_list)
                partitioned_count = sum(
                    1 for _, info in db_info_list if info.is_partitioned != "NO"
                )
                
                # Get the partitioned tables list
                partitioned_tables = [
                    {"owner": info.owner, "table": obj}
                    for obj, info in db_info_list if info.is_partitioned != "NO"
                ]

                # Unique schemas / 고유 스키마 목록 추출 (필터 버튼용)
                schemas_set = set(info.owner for _, info in db_info_list if info.owner != "NONE")
                for _, _, owner in db_routine_list:
                    if owner:
                        schemas_set.add(owner)
                all_schemas = sorted(schemas_set)

                parts.append(
                    f"<div class='stats-grid'>"
                    f"<div class='stat-card'><div class='stat-val'>{len(db_info_list) + len(db_routine_list)}</div>"
                    f"<div class='stat-lbl'>objects found</div></div>"
                    f"<div class='stat-card'><div class='stat-val'>{round(total_size, 1)}</div>"
                    f"<div class='stat-lbl'>total size (MB)</div></div>"
                    f"<div class='stat-card'><div class='stat-val'>{partitioned_count}</div>"
                    f"<div class='stat-lbl'>partitioned</div></div>"
                    f"</div>"
                )

                # --- Schema filter buttons ---
                parts.append("<div class='schema-filter-bar'>")
                parts.append("<span class='filter-label'>Schema:</span>")
                parts.append(
                    "<button class='schema-btn active' data-schema='ALL' onclick='filterSchema(this)'>ALL</button>"
                )
                for schema in all_schemas:
                    parts.append(
                        f"<button class='schema-btn' data-schema='{html.escape(schema)}' onclick='filterSchema(this)'>"
                        f"{html.escape(schema)}</button>"
                    )
                parts.append("</div>")

                # --- Result table with sortable headers ---
                col_headers = [
                    ("OWNER", 0), ("OBJECT_NAME", 1), ("TYPE", 2),
                    ("SIZE_MB", 3), ("PARTITIONED", 4), ("LAST_ANALYZED", 5),
                ]
                header_html = "".join(
                    f"<th class='sortable-th' data-col-idx='{idx}' onclick='sortTable(this)'>"
                    f"{name} <span class='sort-icon'>⇅</span></th>"
                    for name, idx in col_headers
                )
                header_html += "<th>INDEXES</th>"

                parts.append(
                    "<div class='result-panel'>"
                    "<div class='panel-header'>"
                    "<span class='panel-title'>Parsed objects</span>"
                    f"<span class='row-badge' id='row-count-badge'>{len(db_info_list) + len(db_routine_list)} rows</span>"
                    "</div>"
                    "<div class='table-scroll'>"
                    f"<table id='result-table'><thead><tr>{header_html}</tr></thead><tbody>"
                )
                
                # Tables & Views rows
                for obj, info in db_info_list:
                    if not info.indexes:
                        indexes_html = "<span class='muted'>NONE</span>"
                    else:
                        index_rows_html = []
                        for idx_data in info.indexes:
                            # Safeguard against old structure or unpack issues
                            if len(idx_data) >= 11:
                                (idx_name, uniq, status, blevel, num_rows, distinct_keys, 
                                 leaf_blocks, clustering_factor, analyzed, cols, size_mb) = idx_data[:11]
                            else:
                                # Fallback
                                idx_name = idx_data[0]
                                cols = idx_data[1] if len(idx_data) > 1 else ""
                                uniq = status = blevel = num_rows = distinct_keys = leaf_blocks = clustering_factor = analyzed = size_mb = None
                            
                            uniq_str = uniq if uniq else "N/A"
                            status_str = status if status else "N/A"
                            blevel_str = str(blevel) if blevel is not None else "-"
                            num_rows_str = f"{num_rows:,}" if num_rows is not None else "-"
                            distinct_keys_str = f"{distinct_keys:,}" if distinct_keys is not None else "-"
                            leaf_blocks_str = f"{leaf_blocks:,}" if leaf_blocks is not None else "-"
                            cf_str = f"{clustering_factor:,}" if clustering_factor is not None else "-"
                            analyzed_str = analyzed if analyzed else "-"
                            cols_str = cols if cols else "-"
                            size_mb_str = f"{size_mb:.2f}" if size_mb is not None else "0.00"
                            
                            index_rows_html.append(
                                f"<tr>"
                                f"<td><strong>{html.escape(idx_name)}</strong></td>"
                                f"<td>{html.escape(cols_str)}</td>"
                                f"<td><span class='type-badge'>{html.escape(uniq_str)}</span></td>"
                                f"<td><span class='status-dot {'ok' if status_str == 'VALID' else 'fail'}' style='display:inline-block; vertical-align:middle; margin-right:4px;'></span>{html.escape(status_str)}</td>"
                                f"<td>{size_mb_str} MB</td>"
                                f"<td>{blevel_str}</td>"
                                f"<td>{num_rows_str}</td>"
                                f"<td>{distinct_keys_str}</td>"
                                f"<td>{leaf_blocks_str}</td>"
                                f"<td>{cf_str}</td>"
                                f"<td><span class='muted'>{html.escape(analyzed_str)}</span></td>"
                                f"</tr>"
                            )
                        
                        indexes_html = (
                            "<table class='inner-table' style='font-size:11px;'>"
                            "<thead><tr>"
                            "<th>INDEX_NAME</th>"
                            "<th>COLUMNS</th>"
                            "<th>UNIQ</th>"
                            "<th>STATUS</th>"
                            "<th>SIZE</th>"
                            "<th>BLEVEL</th>"
                            "<th>NUM_ROWS</th>"
                            "<th>DISTINCT</th>"
                            "<th>LEAF_BLKS</th>"
                            "<th>CLUST_FACT</th>"
                            "<th>ANALYZED</th>"
                            "</tr></thead>"
                            f"<tbody>{''.join(index_rows_html)}</tbody>"
                            "</table>"
                        )

                    part_html = (
                        f"<span class='part-yes'>{html.escape(info.is_partitioned)}</span>"
                        if info.is_partitioned != "NO"
                        else "<span class='part-no'>NO</span>"
                    )
                    
                    ddl_btn = ""
                    if info.ddl:
                        ddl_btn = f" <button type='button' class='btn-secondary' style='font-size:10px; padding:2px 6px; margin-left:6px;' data-obj-name='{html.escape(obj)}' data-ddl='{html.escape(info.ddl)}' onclick='openDdlFromBtn(this)'>DDL</button>"
                        
                    parts.append(
                        f"<tr data-owner='{html.escape(info.owner)}'>"
                        f"<td>{html.escape(info.owner)}</td>"
                        f"<td><strong>{html.escape(obj)}</strong>{ddl_btn}</td>"
                        f"<td><span class='type-badge'>{html.escape(info.obj_type)}</span></td>"
                        f"<td>{info.size_mb}</td><td>{part_html}</td>"
                        f"<td><span class='muted'>{html.escape(info.last_analyzed)}</span></td>"
                        f"<td class='index-cell{' no-indexes' if not info.indexes else ''}'>{indexes_html}</td></tr>"
                    )
                
                # Routines rows
                for name, obj_type, owner, r_ddl in db_routine_list:
                    ddl_btn = ""
                    if r_ddl:
                        ddl_btn = f" <button type='button' class='btn-secondary' style='font-size:10px; padding:2px 6px; margin-left:6px;' data-obj-name='{html.escape(name)}' data-ddl='{html.escape(r_ddl)}' onclick='openDdlFromBtn(this)'>DDL</button>"
                        
                    parts.append(
                        f"<tr data-owner='{html.escape(owner)}'>"
                        f"<td>{html.escape(owner)}</td>"
                        f"<td><strong>{html.escape(name)}</strong>{ddl_btn}</td>"
                        f"<td><span class='type-badge' style='background:rgba(210,153,34,0.15); color:var(--orange); border-color:rgba(210,153,34,0.25);'>{html.escape(obj_type)}</span></td>"
                        f"<td>none</td><td><span class='part-no'>NO</span></td>"
                        f"<td><span class='muted'>—</span></td>"
                        f"<td class='index-cell no-indexes'><span class='muted'>NONE</span></td></tr>"
                    )
                    
                parts.append("</tbody></table></div></div>")

        parts.append(
            "<div class='result-panel'>"
            "<div class='panel-header'><span class='panel-title'>Normalized SQL</span></div>"
            f"<pre class='sql-block'>{_highlight_sql(format_normalized_sql(normalized_sql))}</pre>"
            "</div>"
        )
        return "".join(parts), partitioned_tables

    except Exception as exc:
        log_error_to_file(f"[SQL Parse HTML Error]\n{traceback.format_exc()}")
        return (
            f"<div class='error-bar'>"
            f"<strong>Error:</strong> {html.escape(str(exc))}"
            f"</div>",
            []
        )


# ---------------------------------------------------------------------------
# Web interface
# ---------------------------------------------------------------------------

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Oracle SQL Parser</title>
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600;700&display=swap" rel="stylesheet">
<style>
  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

  :root {
    --bg: #0d1117;
    --surface: #161b22;
    --surface2: #21262d;
    --border: #30363d;
    --text: #e6edf3;
    --muted: #8b949e;
    --accent: #1f6feb;
    --accent-text: #58a6ff;
    --green: #3fb950;
    --red: #f85149;
    --orange: #d29922;
    --font: 'JetBrains Mono', monospace;
  }

  body {
    background: var(--bg);
    color: var(--text);
    font-family: var(--font);
    font-size: 14px;
    line-height: 1.6;
    min-height: 100vh;
  }

  .page { max-width: 1500px; width: 95%; margin: 0 auto; padding: 2rem 1.5rem 4rem; transition: max-width 0.3s ease; }

  /* Header */
  .header {
    display: flex;
    align-items: center;
    gap: 14px;
    margin-bottom: 2rem;
    padding-bottom: 1.25rem;
    border-bottom: 1px solid var(--border);
  }
  .logo {
    width: 38px; height: 38px;
    background: var(--accent);
    border-radius: 9px;
    display: flex; align-items: center; justify-content: center;
    font-size: 20px; font-weight: 700; color: #fff;
    flex-shrink: 0;
  }
  .header-text h1 { font-size: 17px; font-weight: 600; letter-spacing: -0.2px; }
  .header-text p  { font-size: 12px; color: var(--muted); margin-top: 1px; }
  .header-badge {
    margin-left: auto;
    font-size: 11px; padding: 3px 10px;
    border-radius: 99px;
    background: rgba(31,111,235,.15);
    color: var(--accent-text);
    border: 1px solid rgba(31,111,235,.3);
  }

  /* Editor */
  .editor-wrap {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    overflow: hidden;
    margin-bottom: 1.25rem;
  }
  .editor-bar {
    display: flex; align-items: center; gap: 7px;
    padding: 9px 14px;
    background: var(--surface2);
    border-bottom: 1px solid var(--border);
  }
  .dot { width: 11px; height: 11px; border-radius: 50%; }
  .editor-filename { font-size: 12px; color: var(--muted); margin-left: 4px; flex: 1; }
  .editor-hint { font-size: 11px; color: var(--muted); }
  textarea {
    width: 100%;
    background: var(--bg);
    color: #79c0ff;
    font-family: var(--font);
    font-size: 13px;
    line-height: 1.75;
    padding: 14px 16px;
    border: none;
    outline: none;
    resize: vertical;
    min-height: 130px;
  }

  /* Controls */
  .controls { display: flex; align-items: center; gap: 10px; margin-bottom: 1.75rem; flex-wrap: wrap; }
  .btn-primary {
    background: var(--accent); color: #fff;
    border: none; border-radius: 8px;
    padding: 9px 22px; font-size: 13px; font-weight: 600;
    cursor: pointer; font-family: var(--font);
    transition: opacity .15s;
  }
  .btn-primary:hover:not(:disabled) { opacity: .85; }
  .btn-primary:disabled { opacity: 0.5; cursor: not-allowed; }
  .btn-secondary {
    background: none; color: var(--muted);
    border: 1px solid var(--border); border-radius: 8px;
    padding: 9px 18px; font-size: 13px;
    cursor: pointer; font-family: var(--font);
    transition: background .15s, color .15s;
  }
  .btn-secondary:hover:not(:disabled) { background: var(--surface); color: var(--text); }
  .btn-secondary:disabled { opacity: 0.5; cursor: not-allowed; }
  .btn-danger {
    background: var(--red); color: #fff;
    border: none; border-radius: 8px;
    padding: 9px 18px; font-size: 13px; font-weight: 600;
    cursor: pointer; font-family: var(--font);
  }
  .shortcut-hint { font-size: 11px; color: var(--muted); margin-left: auto; }
  .controls select {
    background: var(--surface); color: var(--text);
    border: 1px solid var(--border); border-radius: 8px;
    padding: 8px 12px; font-family: var(--font); font-size: 13px;
    outline: none;
  }

  /* Stats grid */
  .stats-grid {
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 12px;
    margin-bottom: 1.25rem;
  }
  .stat-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
  }
  .stat-val { font-size: 22px; font-weight: 700; color: var(--text); }
  .stat-lbl { font-size: 11px; color: var(--muted); margin-top: 2px; }

  /* Result panels */
  .result-panel {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    overflow: hidden;
    margin-bottom: 1.25rem;
  }
  .panel-header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 10px 16px;
    background: var(--surface2);
    border-bottom: 1px solid var(--border);
  }
  .panel-title { font-size: 13px; font-weight: 600; color: var(--text); }
  .row-badge {
    font-size: 11px; padding: 2px 9px;
    border-radius: 99px;
    background: #238636;
    color: #fff;
  }

  /* Table */
  .table-scroll { overflow-x: auto; max-height: 600px; }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; min-width: 640px; }
  thead tr { background: var(--surface); position: sticky; top: 0; z-index: 10; }
  th {
    padding: 9px 14px; text-align: left;
    color: var(--muted); font-weight: 600; font-size: 11px; letter-spacing: .5px;
    border-bottom: 1px solid var(--border);
    white-space: nowrap; background: var(--surface);
  }
  td { padding: 10px 14px; border-bottom: 1px solid var(--border); vertical-align: top; }
  tbody tr:last-child td { border-bottom: none; }
  tbody tr:hover td { background: #1c2128; }

  .query-result-table td { padding: 6px 14px; font-family: var(--font); white-space: pre-wrap; }

  .type-badge {
    font-size: 11px; padding: 2px 8px; border-radius: 99px;
    background: rgba(31,111,235,.15); color: var(--accent-text);
    border: 1px solid rgba(31,111,235,.25);
    white-space: nowrap;
  }
  .part-yes { color: var(--green); font-size: 12px; }
  .part-no  { color: var(--muted); font-size: 12px; }
  .muted    { color: var(--muted); }
  .index-cell { font-size: 12px; padding: 0; vertical-align: top; }
  .index-cell.no-indexes { padding: 10px 14px; }
  .inner-table { width: 100%; border-collapse: collapse; }
  .inner-table th {
    background: var(--surface2);
    padding: 6px 12px;
    font-size: 10px;
    font-weight: 600;
    color: var(--muted);
    border-bottom: 1px solid var(--border);
    text-align: left;
    position: relative;
  }
  .inner-table td {
    padding: 7px 12px;
    border-bottom: 1px solid var(--surface2);
    line-height: 1.5;
  }
  .inner-table tr:last-child td { border-bottom: none; }

  /* SQL block */
  .sql-block {
    padding: 16px;
    background: var(--bg);
    font-family: var(--font);
    font-size: 13px;
    line-height: 1.8;
    overflow-x: auto;
    white-space: pre;
    color: var(--text);
    tab-size: 4;
  }

  /* Status messages */
  .no-result {
    padding: 14px 16px;
    color: var(--orange);
    font-size: 13px;
    background: rgba(210,153,34,.08);
    border: 1px solid rgba(210,153,34,.2);
    border-radius: 8px;
    margin-bottom: 1.25rem;
  }
  .error-bar {
    padding: 14px 16px;
    color: var(--red);
    font-size: 13px;
    background: rgba(248,81,73,.08);
    border: 1px solid rgba(248,81,73,.2);
    border-radius: 8px;
    margin-bottom: 1.25rem;
    white-space: pre-wrap;
  }
  .success-bar {
    padding: 14px 16px;
    color: var(--green);
    font-size: 13px;
    background: rgba(63,185,80,.08);
    border: 1px solid rgba(63,185,80,.2);
    border-radius: 8px;
    margin-bottom: 1.25rem;
  }

  /* Connection Settings */
  .conn-settings-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 16px;
    padding: 16px;
    background: var(--bg);
  }
  .form-group label {
    display: block;
    font-size: 11px;
    color: var(--muted);
    margin-bottom: 6px;
    font-weight: 600;
  }
  .form-group input {
    width: 100%;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 7px 10px;
    color: var(--text);
    font-family: var(--font);
    font-size: 13px;
  }
  .form-group input:focus { outline: none; border-color: var(--accent); }

  /* DB Status */
  .db-status-wrap {
    margin-bottom: 1.75rem;
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow: hidden;
  }
  .db-status-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 12.5px;
  }
  .db-status-table thead tr {
    background: var(--surface2);
    border-bottom: 1px solid var(--border);
  }
  .db-status-table th {
    padding: 8px 14px;
    text-align: left;
    color: var(--muted);
    font-weight: 600;
    font-size: 11px;
    letter-spacing: .5px;
    white-space: nowrap;
  }
  .db-status-table td {
    padding: 11px 14px;
    background: var(--surface);
    color: var(--text);
    vertical-align: middle;
  }
  .db-status-table .mono { font-family: var(--font); color: var(--muted); }
  .db-status-table .db-name { font-weight: 600; color: var(--accent-text); }
  .db-status-table .db-version { color: var(--muted); font-size: 11.5px; }
  .status-ok   { display: flex; align-items: center; gap: 6px; color: var(--green); font-size: 12.5px; }
  .status-fail { display: flex; align-items: center; gap: 6px; color: var(--red);   font-size: 12.5px; }
  .status-dot  { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }
  .status-dot.ok   { background: var(--green); }
  .status-dot.fail { background: var(--red); }
  .db-error-msg {
    padding: 8px 14px;
    font-size: 11.5px;
    color: var(--red);
    background: rgba(248,81,73,.06);
    border-top: 1px solid rgba(248,81,73,.2);
  }

  /* Tabs */
  .tabs-nav {
    display: flex;
    border-bottom: 1px solid var(--border);
    margin-bottom: 1.25rem;
    gap: 20px;
  }
  .tab-item {
    padding: 10px 4px;
    color: var(--muted);
    font-size: 13.5px;
    font-weight: 600;
    cursor: pointer;
    border-bottom: 2px solid transparent;
    transition: color .2s;
  }
  .tab-item:hover { color: var(--text); }
  .tab-item.active {
    color: var(--accent-text);
    border-bottom-color: var(--accent);
  }
  .tab-pane { display: none; }
  .tab-pane.active { display: block; }

  .spinner {
    display: inline-block; width: 14px; height: 14px;
    border: 2px solid rgba(255,255,255,.3);
    border-radius: 50%;
    border-top-color: #fff;
    animation: spin 1s ease-in-out infinite;
    margin-right: 6px;
    vertical-align: middle;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  /* Schema filter bar */
  .schema-filter-bar {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-bottom: 1.25rem;
    padding: 12px 16px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    flex-wrap: wrap;
  }
  .filter-label {
    font-size: 12px;
    color: var(--muted);
    font-weight: 600;
    margin-right: 4px;
  }
  .schema-btn {
    background: var(--surface2);
    color: var(--muted);
    border: 1px solid var(--border);
    border-radius: 99px;
    padding: 5px 14px;
    font-size: 12px;
    font-family: var(--font);
    cursor: pointer;
    transition: all .2s;
    font-weight: 500;
  }
  .schema-btn:hover {
    background: rgba(31,111,235,.12);
    color: var(--accent-text);
    border-color: rgba(31,111,235,.3);
  }
  .schema-btn.active {
    background: rgba(31,111,235,.2);
    color: var(--accent-text);
    border-color: var(--accent);
    font-weight: 600;
  }

  /* Sortable table headers */
  .sortable-th { cursor: pointer; user-select: none; transition: color .15s; position: relative; }
  .sortable-th:hover { color: var(--accent-text); }
  .sort-icon { font-size: 10px; opacity: .4; margin-left: 3px; transition: opacity .15s; }
  .sortable-th:hover .sort-icon { opacity: .8; }
  .sortable-th.sort-asc .sort-icon,
  .sortable-th.sort-desc .sort-icon { opacity: 1; color: var(--accent-text); }
  .sortable-th.sort-asc .sort-icon::after { content: ' ▲'; }
  .sortable-th.sort-desc .sort-icon::after { content: ' ▼'; }

  /* Collapsible 2-Column Layout with transitions */
  .page-layout {
    display: flex;
    gap: 20px;
    margin-top: 1.5rem;
    transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
  }
  .left-col {
    display: flex;
    flex-direction: column;
    gap: 20px;
    width: 350px;
    min-width: 350px;
    transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
    overflow: hidden;
    opacity: 1;
  }
  .left-col.collapsed {
    width: 0;
    min-width: 0;
    margin-right: -20px; /* Offset the flex gap */
    opacity: 0;
    pointer-events: none;
  }
  .right-col {
    display: flex;
    flex-direction: column;
    gap: 20px;
    min-width: 0;
    flex: 1;
  }
  
  /* Mini Tabs in Settings Card */
  .mini-tabs {
    display: flex;
    gap: 0;
  }
  .mini-tab {
    padding: 12px 20px;
    font-size: 12px;
    font-weight: 600;
    color: var(--muted);
    cursor: pointer;
    border-bottom: 2px solid transparent;
    transition: all .2s;
  }
  .mini-tab:hover { color: var(--text); background: rgba(255,255,255,0.02); }
  .mini-tab.active {
    color: var(--accent-text);
    border-bottom-color: var(--accent);
  }
  .settings-pane { display: none; }
  .settings-pane.active { display: block; }
  
  /* Chat Bubble CSS */
  .chat-msg {
    display: flex;
    flex-direction: column;
    max-width: 85%;
    padding: 12px 16px;
    border-radius: 12px;
    font-size: 13px;
    line-height: 1.6;
    word-break: break-word;
    white-space: pre-wrap;
  }
  .chat-msg.user {
    align-self: flex-end;
    background: var(--accent);
    color: #fff;
    border-bottom-right-radius: 2px;
  }
  .chat-msg.assistant {
    align-self: flex-start;
    background: var(--surface2);
    color: var(--text);
    border-bottom-left-radius: 2px;
    border: 1px solid var(--border);
  }
  .chat-msg .msg-meta {
    font-size: 10px;
    color: rgba(255,255,255,0.7);
    margin-bottom: 4px;
    font-weight: 600;
  }
  .chat-msg.assistant .msg-meta {
    color: var(--muted);
  }
  .chat-msg pre {
    background: rgba(0,0,0,0.3);
    padding: 8px 12px;
    border-radius: 6px;
    margin-top: 8px;
    overflow-x: auto;
    font-family: var(--font);
    font-size: 12px;
  }
</style>
</head>
<body>
<div class="page">

  <div class="header">
    <div class="logo">&#931;</div>
    <div class="header-text">
      <h1>Oracle SQL Parser</h1>
      <p>Analyze objects, sizes, partitions &amp; indexes</p>
    </div>
    <button type="button" id="btn-toggle-sidebar" class="btn-secondary" style="margin-left: auto; padding: 8px 16px; font-weight: 600; display: flex; align-items: center; gap: 8px; border-color: var(--accent); color: var(--accent-text); font-family: var(--font);">
      <span>⚙️</span> Hide Settings
    </button>
    <span class="header-badge" style="margin-left: 12px;">python-oracledb</span>
  </div>

  <!-- DB Status Table -->
  <div class="db-status-wrap">
    <table class="db-status-table">
      <thead>
        <tr>
          <th>DB NAME</th>
          <th>HOST</th>
          <th>TARGET</th>
          <th>USER</th>
          <th>CONN ID (SID,SERIAL#)</th>
          <th>VERSION</th>
          <th>STATUS</th>
        </tr>
      </thead>
      <tbody>
        <tr>
          <td id="status-db-name" class="db-name">{{ db.db_name }}</td>
          <td id="status-host" class="mono">{{ db.host }}</td>
          <td id="status-target" class="mono">{{ db.connect_target }}</td>
          <td id="status-user" class="mono">{{ db.user }}</td>
          <td id="status-conn-id" class="mono" style="color:var(--accent-text);font-weight:600;">{{ db.connection_id if db.connection_id else '—' }}</td>
          <td id="status-version" class="db-version">{{ db.version if db.version != 'UNKNOWN' else '—' }}</td>
          <td id="status-cell">
            {% if db.connected %}
              <span class="status-ok">
                <span class="status-dot ok"></span>Connected
              </span>
            {% else %}
              <span class="status-fail" title="{{ db.error or 'Not connected' }}">
                <span class="status-dot fail"></span>Disconnected
              </span>
            {% endif %}
          </td>
        </tr>
      </tbody>
    </table>
    {% if db.error %}
    <div id="status-error-msg" class="db-error-msg">{{ db.error }}</div>
    {% else %}
    <div id="status-error-msg" class="db-error-msg" style="display: none;"></div>
    {% endif %}
  </div>

  <div class="page-layout">
    <!-- Left Column: Settings with Tabs -->
    <div class="left-col">
      <div class="result-panel">
        <div class="panel-header" style="padding: 0; display: flex; justify-content: space-between; align-items: center;">
          <div class="mini-tabs">
            <div class="mini-tab active" data-settings-tab="db-settings">Database</div>
            <div class="mini-tab" data-settings-tab="ai-settings">AI Settings</div>
          </div>
          <div style="display: flex; gap: 6px; padding-right: 12px;" id="db-settings-actions">
              <button type="button" id="test-conn-btn" class="btn-secondary" style="padding: 4px 10px; font-size: 11px;">Test</button>
              <button type="button" id="disconnect-btn" class="btn-secondary" style="padding: 4px 10px; font-size: 11px; background: #282e36;">Exit</button>
          </div>
        </div>
        
        <!-- DB Settings Panel -->
        <div id="db-settings-content" class="settings-pane active">
          <div style="padding: 16px 16px 0; display: flex; flex-direction: column; gap: 8px; border-bottom: 1px solid var(--border); padding-bottom: 12px;">
            <label style="font-size: 11px; font-weight: 600; color: var(--muted);">Connection Profile (DBeaver Style)</label>
            <div style="display: flex; gap: 8px; margin-bottom: 4px;">
              <select id="db_profile_select" style="flex: 1; background: var(--surface); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 7px 10px; font-size: 13px; font-family: var(--font);">
                <option value="">-- Select Profile --</option>
              </select>
              <button type="button" id="btn-delete-profile" class="btn-danger" style="padding: 7px 12px; font-size: 12px;">Del</button>
            </div>
            <div style="display: flex; gap: 8px;">
              <input type="text" id="db_profile_name" placeholder="Connection Profile Name..." style="flex: 1; background: var(--surface); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 7px 10px; font-size: 13px; font-family: var(--font);">
              <button type="button" id="btn-save-profile" class="btn-primary" style="padding: 7px 12px; font-size: 12px; background: var(--green);">Save</button>
              <button type="button" id="btn-toggle-json" class="btn-secondary" style="padding: 7px 12px; font-size: 12px;" title="Edit db_profiles.json directly">JSON</button>
            </div>
            <div id="json-editor-wrap" style="display: none; flex-direction: column; gap: 6px; margin-top: 4px;">
              <div style="display:flex; justify-content: space-between; align-items: center;">
                <span id="json-editor-path" class="mono" style="font-size: 11px; color: var(--muted);">db_profiles.json</span>
                <div style="display: flex; gap: 6px;">
                  <button type="button" id="btn-reload-json" class="btn-secondary" style="padding: 4px 10px; font-size: 11px;">Reload</button>
                  <button type="button" id="btn-save-json" class="btn-primary" style="padding: 4px 10px; font-size: 11px; background: var(--green);">Save JSON</button>
                </div>
              </div>
              <textarea id="db_profiles_json" spellcheck="false" style="width: 100%; min-height: 180px; background: var(--surface); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px; font-size: 12px; font-family: var(--mono, monospace); resize: vertical;"></textarea>
              <span id="json-editor-status" style="font-size: 11px; color: var(--muted); min-height: 14px;"></span>
            </div>
          </div>
          <div class="conn-settings-grid" style="grid-template-columns: 1fr; padding: 16px; gap: 12px;">
              <div class="form-group">
                  <label for="db_host">Host</label>
                  <input type="text" id="db_host" name="db_host" value="{{ cfg.host }}">
              </div>
              <div class="form-group" style="display: grid; grid-template-columns: 1fr 1fr; gap: 10px;">
                <div>
                  <label for="db_port">Port</label>
                  <input type="text" id="db_port" name="db_port" value="{{ cfg.port }}">
                </div>
                <div>
                  <label for="db_sid">SID</label>
                  <input type="text" id="db_sid" name="db_sid" value="{{ cfg.sid or '' }}">
                </div>
              </div>
              <div class="form-group">
                  <label for="db_user">User</label>
                  <input type="text" id="db_user" name="db_user" value="{{ cfg.user }}">
              </div>
              <div class="form-group">
                  <label for="db_password">Password</label>
                  <input type="password" id="db_password" name="db_password" value="{{ cfg.password }}">
              </div>
              <div class="form-group">
                  <label for="db_service_name">Service Name</label>
                  <input type="text" id="db_service_name" name="db_service_name" value="{{ cfg.service_name or '' }}">
              </div>
          </div>
        </div>
        
        <!-- AI Settings Panel -->
        <div id="ai-settings-content" class="settings-pane">
          <div class="conn-settings-grid" style="grid-template-columns: 1fr; padding: 16px; gap: 12px;">
            <div class="form-group">
              <label for="ai_provider">AI Provider</label>
              <select id="ai_provider" style="width: 100%; background: var(--surface); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 7px 10px; font-size: 13px; font-family: var(--font);">
                <option value="gemini" selected>Google Gemini</option>
                <option value="openai">OpenAI (ChatGPT)</option>
                <option value="anthropic">Anthropic (Claude)</option>
                <option value="custom">Custom Endpoint (Ollama/Local)</option>
                <option value="gateway">Internal AI Gateway</option>
              </select>
            </div>
            <div class="form-group" id="ai_key_group">
              <label for="ai_key">API Key</label>
              <input type="password" id="ai_key" placeholder="Enter API Key">
            </div>
            <div class="form-group" id="ai_model_group">
              <label for="ai_model">Model Name</label>
              <input type="text" id="ai_model" value="gemini-2.5-flash">
            </div>
            <div class="form-group" id="ai_base_url_group" style="display: none;">
              <label for="ai_base_url">Base URL</label>
              <input type="text" id="ai_base_url" value="http://localhost:11434/v1">
            </div>
            <div id="ai_gateway_fields" style="display: none;">
              <div class="form-group" style="margin-bottom: 8px;">
                <label for="ai_gateway_url">Gateway URL</label>
                <input type="text" id="ai_gateway_url" placeholder="e.g., https://gateway.company.com">
              </div>
              <div class="form-group" style="margin-bottom: 8px;">
                <label for="ai_client_id">Client ID</label>
                <input type="text" id="ai_client_id" value="usr-" placeholder="Enter Client ID">
              </div>
              <div class="form-group" style="margin-bottom: 8px;">
                <label for="ai_client_secret">Client Secret</label>
                <input type="password" id="ai_client_secret" placeholder="Enter Client Secret">
              </div>
              <div class="form-group" style="margin-bottom: 8px;">
                <label for="ai_agent_id">Agent ID</label>
                <input type="text" id="ai_agent_id" value="c65d4f39-0eb9-4fd9-8a54-023025ca3d2c">
              </div>
              <div class="form-group" style="margin-bottom: 8px;">
                <label for="ai_agent_code">Agent Code</label>
                <input type="text" id="ai_agent_code" value="custom_82aeeea254fe415789f53bf6ee1668dd">
              </div>
              <div class="form-group" style="margin-bottom: 8px;">
                <label for="ai_user_id">User ID (사원번호 등)</label>
                <input type="text" id="ai_user_id" value="20260107_01bb7de7c69c4bd">
              </div>
            </div>
            <div class="form-group">
              <label for="ai_system_instruction">System Instructions (AI 지침)</label>
              <textarea id="ai_system_instruction" rows="5" style="width: 100%; background: var(--surface); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 7px 10px; font-size: 12px; font-family: var(--font); resize: vertical; line-height: 1.4;">You are an expert Oracle Database Performance Tuning Specialist. Analyze this SQL statement and its actual Execution Plan. Identify the bottlenecks (e.g. Full Table Scans, Index Range Scans on large tables, Cardinality Mismatches, high CPU/Buffer Gets), and recommend concrete solutions (e.g. specific indexes, hints, query rewriting). Respond in Korean.</textarea>
            </div>
          </div>
        </div>
      </div>
    </div>
    
    <!-- Right Column: Editor & Results -->
    <div class="right-col">
      <form id="parse-form" onsubmit="event.preventDefault();" style="width: 100%;">
        <div class="editor-wrap">
          <div class="editor-bar">
            <div class="dot" style="background:#ff5f57"></div>
            <div class="dot" style="background:#febc2e"></div>
            <div class="dot" style="background:#28c840"></div>
            <span class="editor-filename">sql_input.sql</span>
            <span class="editor-hint">Ctrl+Enter to Run</span>
          </div>
          <textarea
            id="sql-input"
            name="sql"
            placeholder="/*+ gather_plan_statistics */&#10;SELECT * FROM employees a, jobs b WHERE a.job_id = b.job_id"
            spellcheck="false"
            style="min-height: 180px;"
          >{{ sql|default('') }}</textarea>
        </div>

        <!-- Bind Variables Section -->
        <div id="bind-variables-card" class="editor-wrap" style="display: none; margin-top: 10px; margin-bottom: 10px; padding: 15px; background: rgba(31, 111, 235, 0.04); border: 1px dashed rgba(31, 111, 235, 0.35); border-radius: 8px;">
          <!-- Top Row: Title and Sub-Tabs -->
          <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; border-bottom: 1px solid var(--border); padding-bottom: 8px;">
            <div style="display: flex; align-items: center; gap: 8px;">
              <span style="font-size: 14px;">🔑</span>
              <strong style="font-size: 13px; color: var(--text);">Bind Variables (바인드 변수 유형 및 값 설정)</strong>
            </div>
            <!-- Sub-Tabs -->
            <div style="display: flex; gap: 4px; background: var(--surface2); padding: 2px; border-radius: 6px; border: 1px solid var(--border);">
              <button type="button" id="btn-bind-tab-grid" style="font-size: 11px; padding: 4px 10px; border-radius: 4px; border: none; background: rgba(31, 111, 235, 0.2); color: var(--text); cursor: pointer; transition: all 0.2s; font-family: var(--font);">Grid View</button>
              <button type="button" id="btn-bind-tab-bulk" style="font-size: 11px; padding: 4px 10px; border-radius: 4px; border: none; background: transparent; color: var(--text-muted); cursor: pointer; transition: all 0.2s; font-family: var(--font);">Smart Bulk Paste (일괄 파싱)</button>
            </div>
          </div>

          <!-- Tab Content 1: Grid View -->
          <div id="bind-view-grid" style="display: block;">
            <div id="bind-inputs-grid" style="display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 12px;">
              <!-- Generated dynamically by JS -->
            </div>
          </div>

          <!-- Tab Content 2: Smart Bulk Paste -->
          <div id="bind-view-bulk" style="display: none;">
            <div style="margin-bottom: 8px; font-size: 11px; color: var(--text-muted); line-height: 1.5;">
              💡 <strong>SQL을 먼저 입력해 바인드를 인식시킨 뒤, 아래에 값들을 한 번에 붙여넣으세요.</strong><br>
              지원 형식: <code>:1 = 20</code> · <code>name = 'val'</code> · MyBatis <code>100(Integer)</code> · Hibernate <code>binding parameter [1] as [INTEGER] - [100]</code><br>
              <code>#</code>, <code>--</code>, <code>//</code> 로 시작하는 라인은 무시됩니다. 작은따옴표로 감싼 값은 <strong>VARCHAR2</strong>(또는 날짜 패턴이면 DATE)로 보존됩니다.
            </div>
            <textarea id="bind-bulk-textarea" placeholder="#bind&#10;:1 = 20&#10;:2 = 30&#10;:3 = 40&#10;:4 = '20250405'" style="width: 100%; min-height: 130px; background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 10px; font-size: 12px; font-family: var(--font-mono); resize: vertical; line-height: 1.5;"></textarea>
            <div style="display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: 6px;">
              <div id="bind-bulk-status" style="font-size: 11px; color: var(--muted); min-height: 14px; flex: 1;"></div>
              <button type="button" id="btn-bind-apply" class="btn-primary" style="padding: 5px 12px; font-size: 12px; background: var(--green);">Apply &amp; Verify ▶ Grid</button>
            </div>
          </div>
        </div>

        <div class="controls">
          <button type="button" id="btn-parse" class="btn-primary" title="Parse objects without executing">Parse SQL</button>
          <button type="button" id="btn-run" class="btn-primary" style="background:var(--green);">Run SQL</button>
          <button type="button" id="btn-explain" class="btn-secondary">Explain</button>
          
          <div style="display:flex; gap:4px;">
            <button type="button" id="btn-explain-analyze" class="btn-secondary">Explain Analyze</button>
            <select id="explain-analyze-opt" style="font-family: var(--font);">
              <option value="ALLSTATS LAST" selected>ALLSTATS LAST</option>
              <option value="ADVANCED">ADVANCED</option>
              <option value="TYPICAL">TYPICAL</option>
            </select>
          </div>
          <button type="button" id="btn-session" class="btn-secondary">Session Monitor</button>
          <button type="button" id="btn-cancel" class="btn-danger" style="display:none;">Cancel</button>
          <button type="button" id="btn-clear" class="btn-secondary" style="margin-left:auto;">Clear</button>
        </div>
      </form>

      <div class="tabs-nav">
        <div class="tab-item active" data-tab="tab-parse">Parse Result</div>
        <div class="tab-item" data-tab="tab-query">Query Result</div>
        <div class="tab-item" data-tab="tab-plan">Execution Plan</div>
        <div class="tab-item" data-tab="tab-session">Session Monitor</div>
        <div class="tab-item" data-tab="tab-plan-lookup">Plan Lookup (플랜 조회)</div>
        <div class="tab-item" data-tab="tab-partition" id="tab-partition-header" style="display: none;">Partition Info</div>
        <div class="tab-item" data-tab="tab-aichat" style="color: var(--accent-text); font-weight: bold;">💬 AI Chat</div>
      </div>

  <div id="tab-parse" class="tab-pane active">
    <div id="parse-container">
      <div class="no-result">No parsed SQL results yet. Click "Parse SQL".</div>
    </div>
  </div>

  <div id="tab-query" class="tab-pane">
    <div id="query-container">
      <div class="no-result">No query executed yet. Click "Run SQL".</div>
    </div>
    <button type="button" id="btn-load-more" class="btn-secondary" style="display:none; width:100%; margin-top:1rem; padding: 12px; text-align:center;">Load More Rows (Next 50)</button>
  </div>

  <div id="tab-plan" class="tab-pane">
    <div id="plan-container">
      <div class="no-result">No plan available yet. Click "Explain" or "Explain Analyze".</div>
    </div>
  </div>

  <div id="tab-session" class="tab-pane">
    <div id="session-container">
      <div class="no-result">Click "Session Monitor" to view active sessions.</div>
    </div>
  </div>

  <div id="tab-plan-lookup" class="tab-pane">
    <div class="result-panel" style="padding: 20px;">
      <div style="display: flex; flex-wrap: wrap; align-items: center; gap: 15px; margin-bottom: 20px; background: rgba(31, 111, 235, 0.03); border: 1px dashed var(--border); padding: 15px; border-radius: 8px;">
        <div style="display: flex; flex-direction: column; gap: 4px; min-width: 200px;">
          <label style="font-size: 11px; font-weight: 600; color: var(--text-muted);">SQL_ID</label>
          <input type="text" id="lookup-sql-id" placeholder="예: 31a7x7y3mz11a" style="background: var(--bg); border: 1px solid var(--border); color: var(--text); border-radius: 6px; padding: 6px 12px; font-family: var(--font-mono); font-size: 13px;">
        </div>
        
        <div style="display: flex; flex-direction: column; gap: 4px;">
          <label style="font-size: 11px; font-weight: 600; color: var(--text-muted);">Plan Source</label>
          <select id="lookup-source" style="background: var(--bg); border: 1px solid var(--border); color: var(--text); border-radius: 6px; padding: 6px 12px; font-family: var(--font); font-size: 12px;">
            <option value="memory">In-Memory (GV$SQL_PLAN)</option>
            <option value="awr">AWR History (DBA_HIST_SQL_PLAN)</option>
          </select>
        </div>

        <div style="display: flex; flex-direction: column; gap: 4px;">
          <label style="font-size: 11px; font-weight: 600; color: var(--text-muted);">Detail Level (DBMS_XPLAN)</label>
          <select id="lookup-format" style="background: var(--bg); border: 1px solid var(--border); color: var(--text); border-radius: 6px; padding: 6px 12px; font-family: var(--font); font-size: 12px;">
            <option value="TYPICAL" selected>TYPICAL</option>
            <option value="ALL">ALL</option>
            <option value="ADVANCED">ADVANCED</option>
            <option value="ALLSTATS LAST">ALLSTATS LAST</option>
          </select>
        </div>

        <div style="display: flex; gap: 8px; margin-top: auto; padding-top: 2px;">
          <button type="button" id="btn-lookup-text" class="btn-primary" style="padding: 8px 16px;">View Plan (텍스트)</button>
          <button type="button" id="btn-lookup-table" class="btn-secondary" style="padding: 8px 16px; border-color: var(--border);">View Raw Table (원시 테이블)</button>
        </div>
      </div>

      <div id="plan-lookup-container">
        <div class="no-result">SQL_ID를 입력한 후 조회 버튼을 눌러주세요.</div>
      </div>
    </div>
  </div>

  <div id="tab-partition" class="tab-pane">
    <div class="result-panel" style="padding: 20px;">
      <div style="display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 15px; margin-bottom: 20px; background: rgba(31, 111, 235, 0.03); border: 1px dashed var(--border); padding: 15px; border-radius: 8px;">
        <div style="display: flex; align-items: center; gap: 10px;">
          <span style="font-size: 16px;">📊</span>
          <strong style="font-size: 14px; color: var(--text);">Select Partitioned Table:</strong>
          <select id="partition-table-select" style="background: var(--bg); border: 1px solid var(--border); color: var(--text); border-radius: 6px; padding: 6px 12px; font-family: var(--font); font-size: 13px;">
            <!-- Populated dynamically -->
          </select>
        </div>
        
        <div id="partition-meta-info" style="font-size: 12px; color: var(--muted); display: flex; gap: 15px;">
          <!-- Populated dynamically: Type, Keys -->
        </div>
      </div>
      
      <div style="display: flex; justify-content: space-between; align-items: center; gap: 15px; margin-bottom: 15px; flex-wrap: wrap;">
        <div style="display: flex; align-items: center; gap: 8px; flex: 1; max-width: 400px;">
          <input type="text" id="partition-search-input" placeholder="Search by partition name..." style="width: 100%; background: var(--bg); border: 1px solid var(--border); color: var(--text); border-radius: 6px; padding: 7px 12px; font-size: 13px; font-family: var(--font);">
          <button type="button" id="btn-partition-search" class="btn-primary" style="padding: 7px 15px; font-size: 13px;">Search</button>
        </div>
        
        <div style="display: flex; align-items: center; gap: 10px;">
          <button type="button" id="btn-partition-prev" class="btn-secondary" style="padding: 6px 12px; font-size: 12px;">&lt; Prev</button>
          <span id="partition-page-info" style="font-size: 12px; color: var(--muted); font-family: var(--font);">Page 1 / 1 (Total: 0)</span>
          <button type="button" id="btn-partition-next" class="btn-secondary" style="padding: 6px 12px; font-size: 12px;">Next &gt;</button>
        </div>
      </div>

      <div id="partition-results-container" class="table-scroll">
        <div class="no-result">No partitions loaded. Select a table above.</div>
      </div>
    </div>
  </div>

  <div id="tab-aichat" class="tab-pane">
    <div class="result-panel" style="display: flex; flex-direction: column; min-height: 450px;">
      <div class="panel-header" style="display: flex; justify-content: space-between; align-items: center;">
        <span class="panel-title">AI Tuning Assistant</span>
        <button type="button" id="btn-quick-analyze" class="btn-secondary" style="padding: 4px 12px; font-size: 11px; color: var(--accent-text); border-color: rgba(31,111,235,.4);">
          ⚡ Run AI Analysis
        </button>
      </div>
      <div id="ai-chat-log" style="flex: 1; overflow-y: auto; padding: 16px; background: var(--bg); display: flex; flex-direction: column; gap: 16px; max-height: 400px;">
        <div class="no-result" style="margin-bottom:0; background:none; border:none; color:var(--muted); text-align:center; padding: 40px 20px;">
          <div style="font-size: 24px; margin-bottom: 12px;">🤖</div>
          안녕하세요! 멀티 AI 튜닝 도우미입니다.<br>
          좌측 <strong>AI Settings</strong> 탭에서 API Key를 입력한 뒤 대화를 시작해 보세요.<br>
          우측 상단의 <strong>Run AI Analysis</strong> 버튼을 누르면 직전에 조회한 실행 계획을 자동으로 분석해 드립니다.
        </div>
      </div>
      <div style="padding: 12px; border-top: 1px solid var(--border); display: flex; gap: 10px; background: var(--surface);">
        <input type="text" id="ai-chat-input" placeholder="Type your tuning question here... (e.g., 이 쿼리 인덱스 가이드 줘)" style="flex:1; background: var(--bg); border: 1px solid var(--border); border-radius: 6px; padding: 10px 14px; color: var(--text); font-family: var(--font); font-size:13px;" disabled>
        <button type="button" id="btn-ai-chat-send" class="btn-primary" style="padding: 10px 20px;" disabled>Send</button>
      </div>
    </div>
  </div>

</div>
</div> <!-- Close right-col -->
</div> <!-- Close page-layout -->

<script>
  document.addEventListener('DOMContentLoaded', () => {
    // --- Collapsible Sidebar Toggle ---
    const btnToggleSidebar = document.getElementById('btn-toggle-sidebar');
    const leftCol = document.querySelector('.left-col');
    
    btnToggleSidebar.addEventListener('click', () => {
      leftCol.classList.toggle('collapsed');
      if (leftCol.classList.contains('collapsed')) {
        btnToggleSidebar.style.background = 'rgba(31,111,235,.1)';
        btnToggleSidebar.innerHTML = '<span>⚙️</span> Show Settings';
      } else {
        btnToggleSidebar.style.background = 'none';
        btnToggleSidebar.innerHTML = '<span>⚙️</span> Hide Settings';
      }
    });

    const testBtn = document.getElementById('test-conn-btn');
    const disconnectBtn = document.getElementById('disconnect-btn');

    function getConfig() {
      return {
        db_host: document.getElementById('db_host').value,
        db_port: document.getElementById('db_port').value,
        db_user: document.getElementById('db_user').value,
        db_password: document.getElementById('db_password').value,
        db_sid: document.getElementById('db_sid').value,
        db_service_name: document.getElementById('db_service_name').value,
      };
    }

    function updateStatusUI(data) {
      document.getElementById('status-db-name').textContent = data.db_name;
      document.getElementById('status-host').textContent = data.host;
      document.getElementById('status-target').textContent = data.connect_target;
      document.getElementById('status-user').textContent = data.user;
      document.getElementById('status-version').textContent = data.version.includes('UNKNOWN') ? '—' : data.version;
      document.getElementById('status-conn-id').textContent = data.connection_id ? data.connection_id : '—';

      const statusCellEl = document.getElementById('status-cell');
      const errorMsgEl = document.getElementById('status-error-msg');

      if (data.connected) {
        statusCellEl.innerHTML = `<span class="status-ok"><span class="status-dot ok"></span>Connected</span>`;
        errorMsgEl.textContent = '';
        errorMsgEl.style.display = 'none';
      } else {
        const errorText = data.error || 'Not connected';
        statusCellEl.innerHTML = `<span class="status-fail" title="${errorText}"><span class="status-dot fail"></span>Disconnected</span>`;
        errorMsgEl.textContent = errorText;
        errorMsgEl.style.display = 'block';
      }
    }

    testBtn.addEventListener('click', async () => {
      testBtn.textContent = 'Testing...';
      testBtn.disabled = true;
      try {
        const response = await fetch('/test_connection', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(getConfig()),
        });
        const data = await response.json();
        updateStatusUI(data);
      } catch (error) {
        updateStatusUI({ connected: false, error: 'Failed to send request to server.', ...getConfig() });
      } finally {
        testBtn.textContent = 'Test Connection';
        testBtn.disabled = false;
      }
    });

    disconnectBtn.addEventListener('click', () => {
      document.getElementById('db_password').value = '';
      updateStatusUI({
        connected: false, error: 'Disconnected by user.', db_name: 'UNKNOWN', version: '—',
        host: document.getElementById('db_host').value, user: document.getElementById('db_user').value,
        connect_target: '', connection_id: ''
      });
    });

    // --- Tabs Logic ---
    const tabItems = document.querySelectorAll('.tab-item');
    const tabPanes = document.querySelectorAll('.tab-pane');
    
    function switchTab(tabId) {
      tabItems.forEach(t => t.classList.remove('active'));
      tabPanes.forEach(p => p.classList.remove('active'));
      document.querySelector(`[data-tab="${tabId}"]`).classList.add('active');
      document.getElementById(tabId).classList.add('active');
    }

    tabItems.forEach(t => {
      t.addEventListener('click', () => switchTab(t.getAttribute('data-tab')));
    });

    // --- API Action Logic ---
    const btnParse = document.getElementById('btn-parse');
    const btnRun = document.getElementById('btn-run');
    const btnExplain = document.getElementById('btn-explain');
    const btnExplainAnalyze = document.getElementById('btn-explain-analyze');
    const btnSession = document.getElementById('btn-session');
    const btnCancel = document.getElementById('btn-cancel');
    const btnClear = document.getElementById('btn-clear');
    const btnLoadMore = document.getElementById('btn-load-more');
    const sqlInput = document.getElementById('sql-input');

    // --- Plan Lookup DOM Elements ---
    const btnLookupText = document.getElementById('btn-lookup-text');
    const btnLookupTable = document.getElementById('btn-lookup-table');
    const lookupSqlId = document.getElementById('lookup-sql-id');
    const lookupSource = document.getElementById('lookup-source');
    const lookupFormat = document.getElementById('lookup-format');
    const planLookupContainer = document.getElementById('plan-lookup-container');

    // --- Bind Variables Logic ---
    const bindVariablesCard = document.getElementById('bind-variables-card');
    const bindInputsGrid = document.getElementById('bind-inputs-grid');
    const bindBulkTextarea = document.getElementById('bind-bulk-textarea');
    
    const btnBindTabGrid = document.getElementById('btn-bind-tab-grid');
    const btnBindTabBulk = document.getElementById('btn-bind-tab-bulk');
    const bindViewGrid = document.getElementById('bind-view-grid');
    const bindViewBulk = document.getElementById('bind-view-bulk');

    let activeBinds = {}; // Track user inputs to preserve them when they edit other parts of the SQL!

    // Dynamic Tab Switching
    btnBindTabGrid.addEventListener('click', () => {
      btnBindTabGrid.style.background = 'rgba(31, 111, 235, 0.2)';
      btnBindTabGrid.style.color = 'var(--text)';
      btnBindTabBulk.style.background = 'transparent';
      btnBindTabBulk.style.color = 'var(--text-muted)';
      bindViewGrid.style.display = 'block';
      bindViewBulk.style.display = 'none';
    });

    btnBindTabBulk.addEventListener('click', () => {
      btnBindTabBulk.style.background = 'rgba(31, 111, 235, 0.2)';
      btnBindTabBulk.style.color = 'var(--text)';
      btnBindTabGrid.style.background = 'transparent';
      btnBindTabGrid.style.color = 'var(--text-muted)';
      bindViewGrid.style.display = 'none';
      bindViewBulk.style.display = 'block';
    });

    // Helper to auto-detect data type based on variable name
    function autoDetectType(name) {
      const lower = name.toLowerCase();
      // Numeric indicators: id, no, sal, amt, cnt, num, seq, index, score, or purely numeric (e.g. :1, :2)
      if (/^[0-9]+$/.test(lower) || 
          lower.includes('id') || 
          lower.includes('no') || 
          lower.includes('sal') || 
          lower.includes('amt') || 
          lower.includes('cnt') || 
          lower.includes('num') || 
          lower.includes('seq') || 
          lower.includes('score')) {
        return 'NUMBER';
      }
      // Date/Time indicators: dt, date, ymd, time, day, year
      if (lower.includes('dt') || 
          lower.includes('date') || 
          lower.includes('ymd') || 
          lower.includes('time') || 
          lower.includes('day')) {
        return 'DATE';
      }
      return 'VARCHAR2';
    }

    function renderGridInputs(foundNames) {
      bindInputsGrid.innerHTML = '';
      foundNames.forEach(name => {
        const item = activeBinds[name];
        const row = document.createElement('div');
        row.className = 'bind-input-row';
        row.style.display = 'flex';
        row.style.flexDirection = 'column';
        row.style.gap = '4px';
        row.style.background = 'var(--surface)';
        row.style.border = '1px solid var(--border)';
        row.style.padding = '8px 12px';
        row.style.borderRadius = '6px';

        row.innerHTML = `
          <div style="display: flex; justify-content: space-between; align-items: center;">
            <span style="font-family: var(--font-mono); font-size: 12px; color: var(--accent); font-weight: 600;">:${name}</span>
            <select class="bind-type-select" data-name="${name}" style="font-family: var(--font); font-size: 11px; padding: 2px 6px; border-radius: 4px; border: 1px solid var(--border); background: var(--surface2); color: var(--text);">
              <option value="VARCHAR2" ${item.type === 'VARCHAR2' ? 'selected' : ''}>VARCHAR2 (문자열)</option>
              <option value="NUMBER" ${item.type === 'NUMBER' ? 'selected' : ''}>NUMBER (숫자)</option>
              <option value="DATE" ${item.type === 'DATE' ? 'selected' : ''}>DATE (날짜)</option>
            </select>
          </div>
          <input type="text" class="bind-val-input" data-name="${name}" value="${item.value}" placeholder="${item.type === 'DATE' ? 'YYYY-MM-DD 또는 YYYY-MM-DD HH:MI:SS' : '값을 입력하세요'}" style="font-family: var(--font); font-size: 12px; padding: 4px 8px; border-radius: 4px; border: 1px solid var(--border); background: var(--bg); color: var(--text); width: 100%;">
        `;

        // Listen for type changes
        const select = row.querySelector('.bind-type-select');
        const input = row.querySelector('.bind-val-input');
        select.addEventListener('change', (e) => {
          activeBinds[name].type = e.target.value;
          if (e.target.value === 'DATE') {
            input.placeholder = 'YYYY-MM-DD 또는 YYYY-MM-DD HH:MI:SS';
          } else {
            input.placeholder = '값을 입력하세요';
          }
        });

        // Listen for value changes
        input.addEventListener('input', (e) => {
          activeBinds[name].value = e.target.value;
        });

        bindInputsGrid.appendChild(row);
      });
    }

    function updateBindVariables() {
      const sql = sqlInput.value;
      // Regular expression for named bind variables like :emp_id (excluding ::cast etc.)
      const regex = /(?<!:):([a-zA-Z_]\w*|\d+)/g;
      const found = [];
      let match;
      while ((match = regex.exec(sql)) !== null) {
        const bindName = match[1];
        if (!found.includes(bindName)) {
          found.push(bindName);
        }
      }

      if (found.length === 0) {
        bindVariablesCard.style.display = 'none';
        bindInputsGrid.innerHTML = '';
        activeBinds = {};
        return;
      }

      // Preserve existing bind values and types, and auto-detect for new ones!
      const nextBinds = {};
      found.forEach(name => {
        if (activeBinds[name]) {
          nextBinds[name] = activeBinds[name];
        } else {
          // Dynamic Auto Detection!
          nextBinds[name] = { type: autoDetectType(name), value: '' };
        }
      });
      activeBinds = nextBinds;

      // Render
      renderGridInputs(found);
      bindVariablesCard.style.display = 'block';
    }

    // Smart Bulk Log Parser
    function setBulkStatus(msg, isError) {
      const el = document.getElementById('bind-bulk-status');
      if (!el) return;
      el.textContent = msg || '';
      el.style.color = isError ? 'var(--red, #e06c75)' : 'var(--muted)';
    }

    function parseBulkBindInput() {
      const text = bindBulkTextarea.value;
      if (!text.trim()) { setBulkStatus(''); return; }

      // Split by newlines only (preserve semicolons/commas inside values)
      const lines = text.split(/\r?\n/);
      let updated = 0;
      const missing = [];

      lines.forEach(raw => {
        const line = raw.trim();
        if (!line) return;
        // Skip comment/header markers like #bind, --, //
        if (line.startsWith('#') || line.startsWith('--') || line.startsWith('//')) return;

        // 1. Standard patterns: name = value, :name = value, [name] = value, name: value
        // Capture quoting via group around the value
        const stdMatch = line.match(/^(?::|\[)?([a-zA-Z0-9_]+)\]?\s*[:=]\s*(.+?)\s*$/);
        if (stdMatch) {
          const name = stdMatch[1].trim();
          let raw_val = stdMatch[2].trim();
          // Strip a trailing comma (e.g. when user pastes "x = 1,")
          raw_val = raw_val.replace(/,\s*$/, '').trim();
          // Detect quoted string: 'foo', "foo", N'foo'
          const quoted = /^N?(['"]).*\1$/.test(raw_val);
          let val = raw_val;
          if (quoted) {
            val = raw_val.replace(/^N?['"]/, '').replace(/['"]$/, '');
          }

          if (!activeBinds[name]) {
            missing.push(name);
            return;
          }
          activeBinds[name].value = val;
          if (quoted) {
            // Quoted intent = string; promote to DATE only if value looks like a date literal
            if (/^\d{4}[-\/]\d{2}[-\/]\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?$/.test(val)) {
              activeBinds[name].type = 'DATE';
            } else {
              activeBinds[name].type = 'VARCHAR2';
            }
          } else {
            if (/^-?\d+(\.\d+)?$/.test(val)) {
              activeBinds[name].type = 'NUMBER';
            } else if (/^\d{4}[-\/]\d{2}[-\/]\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?$/.test(val)) {
              activeBinds[name].type = 'DATE';
            } else {
              activeBinds[name].type = 'VARCHAR2';
            }
          }
          updated++;
          return;
        }

        // 2. Check for Hibernate logs: binding parameter [1] as [VARCHAR] - [Steven]
        // binding parameter [emp_id] as [INTEGER] - [100]
        const hibMatch = line.match(/binding parameter\s+\[?([a-zA-Z0-9_]+)\]?\s+as\s+\[?([a-zA-Z]+)\]?\s*-\s*\[?([^\]\n]+)\]?/i);
        if (hibMatch) {
          const name = hibMatch[1].trim();
          const typeStr = hibMatch[2].trim().toUpperCase();
          const val = hibMatch[3].trim();

          if (activeBinds[name]) {
            activeBinds[name].value = val;
            if (typeStr.includes('INT') || typeStr.includes('NUM') || typeStr.includes('DEC') || typeStr.includes('LONG') || typeStr.includes('FLOAT')) {
              activeBinds[name].type = 'NUMBER';
            } else if (typeStr.includes('DATE') || typeStr.includes('TIME')) {
              activeBinds[name].type = 'DATE';
            } else {
              activeBinds[name].type = 'VARCHAR2';
            }
            updated++;
          } else {
            missing.push(name);
          }
          return;
        }

        // 3. Check for MyBatis format parameters: 100(Integer), Steven(String), 2000-01-01(Date)
        const myBatisMatch = line.match(/([a-zA-Z0-9_]+)\(([a-zA-Z]+)\)\s*=\s*(.+)/);
        if (myBatisMatch) {
          const name = myBatisMatch[1].trim();
          const typeStr = myBatisMatch[2].trim().toUpperCase();
          const val = myBatisMatch[3].trim();
          if (activeBinds[name]) {
            activeBinds[name].value = val;
            if (typeStr.includes('INT') || typeStr.includes('NUM') || typeStr.includes('DEC') || typeStr.includes('LONG') || typeStr.includes('FLOAT')) {
              activeBinds[name].type = 'NUMBER';
            } else if (typeStr.includes('DATE') || typeStr.includes('TIME')) {
              activeBinds[name].type = 'DATE';
            } else {
              activeBinds[name].type = 'VARCHAR2';
            }
            updated++;
          } else {
            missing.push(name);
          }
        }
      });

      // If we parsed ordered parameters (like MyBatis "Parameters: 100(Integer), 5000(Long)")
      const orderedParamsMatch = text.match(/Parameters:\s*(.+)/i) || text.match(/매개변수:\s*(.+)/i);
      if (orderedParamsMatch) {
        const paramStr = orderedParamsMatch[1];
        const parts = paramStr.split(/,\s*/);
        const activeKeys = Object.keys(activeBinds);
        parts.forEach((part, index) => {
          const partMatch = part.match(/(.+?)\(([a-zA-Z]+)\)/);
          if (partMatch) {
            const val = partMatch[1].trim();
            const typeStr = partMatch[2].trim().toUpperCase();
            
            let key = (index + 1).toString();
            if (!activeBinds[key] && activeKeys[index]) {
              key = activeKeys[index];
            }

            if (activeBinds[key]) {
              activeBinds[key].value = val;
              if (typeStr.includes('INT') || typeStr.includes('NUM') || typeStr.includes('DEC') || typeStr.includes('LONG') || typeStr.includes('FLOAT')) {
                activeBinds[key].type = 'NUMBER';
              } else if (typeStr.includes('DATE') || typeStr.includes('TIME')) {
                activeBinds[key].type = 'DATE';
              } else {
                activeBinds[key].type = 'VARCHAR2';
              }
              updated++;
            }
          }
        });
      }

      if (updated > 0) {
        renderGridInputs(Object.keys(activeBinds));
        let msg = `✓ ${updated}개 바인드 매핑됨 (자동). [Apply & Verify] 누르면 Grid로 이동.`;
        if (missing.length > 0) {
          const uniqMissing = [...new Set(missing)];
          msg += ` SQL에 없는 변수 무시: ${uniqMissing.slice(0, 5).map(n => ':' + n).join(', ')}${uniqMissing.length > 5 ? '…' : ''}`;
        }
        setBulkStatus(msg, false);
      } else if (missing.length > 0) {
        const uniqMissing = [...new Set(missing)];
        setBulkStatus(`매핑된 변수가 없습니다. SQL에 다음 바인드가 없습니다: ${uniqMissing.slice(0, 5).map(n => ':' + n).join(', ')}`, true);
      } else {
        setBulkStatus('인식 가능한 패턴을 찾지 못했습니다.', true);
      }
      return { updated: updated, missing: [...new Set(missing)] };
    }

    // Apply & Verify - 명시적으로 검증 후 Grid View 로 전환
    function applyAndVerifyBinds() {
      const result = parseBulkBindInput();
      if (!result) { setBulkStatus('입력 내용이 비어있습니다.', true); return; }

      // 빈 값 / 매칭되지 않은 변수 정리
      const emptyBinds = [];
      Object.keys(activeBinds).forEach(name => {
        const v = (activeBinds[name].value || '').toString().trim();
        if (!v) emptyBinds.push(name);
      });

      if (result.updated === 0 && result.missing.length === 0) {
        setBulkStatus('인식 가능한 패턴을 찾지 못했습니다. 형식을 확인하세요.', true);
        return;
      }

      // Grid 로 전환
      btnBindTabGrid.click();

      let msg = `✓ Apply 완료: ${result.updated}개 매핑`;
      if (emptyBinds.length > 0) {
        msg += ` (값 비어있음: ${emptyBinds.slice(0, 5).map(n => ':' + n).join(', ')}${emptyBinds.length > 5 ? '…' : ''})`;
      }
      if (result.missing.length > 0) {
        msg += ` / SQL 미존재 무시: ${result.missing.slice(0, 5).map(n => ':' + n).join(', ')}${result.missing.length > 5 ? '…' : ''}`;
      }
      setBulkStatus(msg, false);
    }

    bindBulkTextarea.addEventListener('input', parseBulkBindInput);
    bindBulkTextarea.addEventListener('paste', () => setTimeout(parseBulkBindInput, 50));

    const btnBindApply = document.getElementById('btn-bind-apply');
    if (btnBindApply) {
      btnBindApply.addEventListener('click', applyAndVerifyBinds);
    }

    // Bind real-time events to the SQL editor
    sqlInput.addEventListener('input', updateBindVariables);
    sqlInput.addEventListener('paste', () => setTimeout(updateBindVariables, 50));


    let currentActionBtn = null;
    let originalBtnText = '';

    function setExecuting(btn, text) {
      currentActionBtn = btn;
      originalBtnText = btn.innerHTML;
      btn.innerHTML = `<div class="spinner"></div> ${text}...`;
      btnParse.disabled = true;
      btnRun.disabled = true;
      btnExplain.disabled = true;
      btnExplainAnalyze.disabled = true;
      btnCancel.style.display = 'inline-block';
    }

    function clearExecuting() {
      if (currentActionBtn) {
        currentActionBtn.innerHTML = originalBtnText;
        currentActionBtn = null;
      }
      btnParse.disabled = false;
      btnRun.disabled = false;
      btnExplain.disabled = false;
      btnExplainAnalyze.disabled = false;
      btnCancel.style.display = 'none';
    }

    async function doApiCall(endpoint, payload, containerId, tabId) {
      const btnMap = {
        '/api/parse': btnParse,
        '/api/run': btnRun,
        '/api/explain': btnExplain,
        '/api/explain_analyze': btnExplainAnalyze,
        '/api/sessions': btnSession,
        '/api/load_more': btnLoadMore
      };
      
      const btn = btnMap[endpoint];
      if (btn && endpoint !== '/api/load_more') setExecuting(btn, 'Running');
      if (endpoint === '/api/load_more') {
        btn.textContent = 'Loading...';
        btn.disabled = true;
      }

      if (tabId) switchTab(tabId);
      
      const container = document.getElementById(containerId);
      if (endpoint !== '/api/load_more') {
        container.innerHTML = `<div class="no-result"><div class="spinner" style="border-color:var(--muted);border-top-color:var(--text);"></div> Executing query...</div>`;
      }

      try {
        const res = await fetch(endpoint, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        
        if (data.error) {
          container.innerHTML = `<div class="error-bar">${data.error}</div>`;
        } else {
          if (data.partitioned_tables !== undefined) {
            handlePartitionedTables(data.partitioned_tables);
          }
          
          if (endpoint === '/api/load_more') {
            const tbody = container.querySelector('tbody');
            if (tbody) tbody.insertAdjacentHTML('beforeend', data.html);
          } else {
            container.innerHTML = data.html || `<div class="no-result">No results found.</div>`;
          }
          
          if (endpoint === '/api/run' || endpoint === '/api/load_more') {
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
        if (endpoint !== '/api/load_more') clearExecuting();
        else {
          btn.textContent = 'Load More Rows (Next 50)';
          btn.disabled = false;
        }
      }
    }

    function getPayload() {
      const cfg = getConfig();
      return { ...cfg, sql: sqlInput.value, binds: activeBinds };
    }

    btnParse.addEventListener('click', () => {
      doApiCall('/api/parse', getPayload(), 'parse-container', 'tab-parse');
    });

    btnRun.addEventListener('click', () => {
      btnLoadMore.style.display = 'none';
      doApiCall('/api/run', getPayload(), 'query-container', 'tab-query');
    });

    btnExplain.addEventListener('click', async () => {
      const payload = getPayload();
      const btn = btnExplain;
      setExecuting(btn, 'Running');
      switchTab('tab-plan');
      const container = document.getElementById('plan-container');
      container.innerHTML = `<div class="no-result"><div class="spinner" style="border-color:var(--muted);border-top-color:var(--text);"></div> Getting plan...</div>`;
      
      try {
        const res = await fetch('/api/explain', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        
        if (data.error) {
          container.innerHTML = `<div class="error-bar">${data.error}</div>`;
        } else {
          container.innerHTML = data.html || `<div class="no-result">No results found.</div>`;
          if (data.plan_text) {
            lastExplainPlanText = data.plan_text;
          }
        }
      } catch (e) {
        container.innerHTML = `<div class="error-bar">Network error: ${e.message}</div>`;
      } finally {
        clearExecuting();
      }
    });

    btnExplainAnalyze.addEventListener('click', async () => {
      const payload = getPayload();
      payload.option = document.getElementById('explain-analyze-opt').value;
      
      // Intercept explain analyze data to cache it for AI Chat
      const btn = btnExplainAnalyze;
      setExecuting(btn, 'Running');
      switchTab('tab-plan');
      
      const container = document.getElementById('plan-container');
      container.innerHTML = `<div class="no-result"><div class="spinner" style="border-color:var(--muted);border-top-color:var(--text);"></div> Executing query & getting plan...</div>`;
      
      try {
        const res = await fetch('/api/explain_analyze', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        
        if (data.error) {
          container.innerHTML = `<div class="error-bar">${data.error}</div>`;
        } else {
          container.innerHTML = data.html || `<div class="no-result">No results found.</div>`;
          // Save plan text
          if (data.plan_text) {
            lastExplainPlanText = data.plan_text;
          }
        }
      } catch (e) {
        container.innerHTML = `<div class="error-bar">Network error: ${e.message}</div>`;
      } finally {
        clearExecuting();
      }
    });

    btnSession.addEventListener('click', () => {
      doApiCall('/api/sessions', getPayload(), 'session-container', 'tab-session');
    });

    // --- Plan Lookup Action Listeners ---
    async function doPlanLookup(viewMode) {
      const sqlId = lookupSqlId.value.trim();
      if (!sqlId) {
        alert('Please enter a valid SQL_ID.');
        return;
      }
      
      const payload = getPayload();
      payload.sql_id = sqlId;
      payload.source = lookupSource.value;
      payload.view_mode = viewMode;
      payload.format = lookupFormat.value;
      
      planLookupContainer.innerHTML = '<div style="display:flex; justify-content:center; align-items:center; min-height:100px;"><div class="spinner"></div><span style="margin-left:10px; color:var(--text-muted);">Fetching Plan...</span></div>';
      
      try {
        const response = await fetch('/api/plan_lookup', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await response.json();
        if (data.error) {
          planLookupContainer.innerHTML = `<div class="error-bar">⚠️ Error: ${data.error}</div>`;
        } else {
          planLookupContainer.innerHTML = data.html || '<div class="no-result">No plan output returned.</div>';
        }
      } catch (e) {
        planLookupContainer.innerHTML = `<div class="error-bar">Network error: ${e.message}</div>`;
      }
    }

    btnLookupText.addEventListener('click', () => doPlanLookup('text'));
    btnLookupTable.addEventListener('click', () => doPlanLookup('table'));

    btnCancel.addEventListener('click', async () => {
      btnCancel.disabled = true;
      btnCancel.textContent = 'Canceling...';
      try {
        await fetch('/api/cancel', { method: 'POST' });
      } finally {
        btnCancel.textContent = 'Cancel';
        btnCancel.disabled = false;
      }
    });
    // --- Left Settings Mini Tabs ---
    const miniTabs = document.querySelectorAll('.mini-tab');
    const settingsPanes = document.querySelectorAll('.settings-pane');
    const dbActions = document.getElementById('db-settings-actions');
    
    miniTabs.forEach(tab => {
      tab.addEventListener('click', () => {
        miniTabs.forEach(t => t.classList.remove('active'));
        settingsPanes.forEach(p => p.classList.remove('active'));
        
        tab.classList.add('active');
        const targetPane = tab.getAttribute('data-settings-tab') + '-content';
        document.getElementById(targetPane).classList.add('active');
        
        if (tab.getAttribute('data-settings-tab') === 'db-settings') {
          dbActions.style.display = 'flex';
        } else {
          dbActions.style.display = 'none';
        }
      });
    });

    // --- AI Provider Change Handler ---
    const aiProvider = document.getElementById('ai_provider');
    const aiKey = document.getElementById('ai_key');
    const aiModel = document.getElementById('ai_model');
    const aiBaseUrlGroup = document.getElementById('ai_base_url_group');
    
    const providerDefaults = {
      gemini: { model: 'gemini-2.5-flash', placeholder: 'Enter Gemini API Key' },
      openai: { model: 'gpt-4o-mini', placeholder: 'Enter OpenAI API Key' },
      anthropic: { model: 'claude-3-5-sonnet-20241022', placeholder: 'Enter Anthropic API Key' },
      custom: { model: 'llama3', placeholder: 'API Key (Optional)' }
    };
    
    aiProvider.addEventListener('change', () => {
      const p = aiProvider.value;
      if (p === 'gateway') {
        document.getElementById('ai_gateway_fields').style.display = 'block';
        document.getElementById('ai_key_group').style.display = 'none';
        document.getElementById('ai_model_group').style.display = 'none';
        aiBaseUrlGroup.style.display = 'none';
      } else {
        document.getElementById('ai_gateway_fields').style.display = 'none';
        document.getElementById('ai_key_group').style.display = 'block';
        document.getElementById('ai_model_group').style.display = 'block';
        
        const def = providerDefaults[p];
        aiModel.value = def.model;
        aiKey.placeholder = def.placeholder;
        
        if (p === 'custom') {
          aiBaseUrlGroup.style.display = 'block';
        } else {
          aiBaseUrlGroup.style.display = 'none';
        }
      }
      checkAiConfig();
    });
    
    function checkAiConfig() {
      const provider = aiProvider.value;
      const key = aiKey.value.trim();
      
      let hasConfig = false;
      if (provider === 'gateway') {
        const gwUrl = document.getElementById('ai_gateway_url').value.trim();
        const cId = document.getElementById('ai_client_id').value.trim();
        const cSec = document.getElementById('ai_client_secret').value.trim();
        const aId = document.getElementById('ai_agent_id').value.trim();
        const aCode = document.getElementById('ai_agent_code').value.trim();
        hasConfig = gwUrl !== '' && cId !== '' && cSec !== '' && aId !== '' && aCode !== '';
      } else {
        hasConfig = key.length > 0 || provider === 'custom';
      }
      
      const chatInput = document.getElementById('ai-chat-input');
      const chatSend = document.getElementById('btn-ai-chat-send');
      
      if (hasConfig) {
        chatInput.removeAttribute('disabled');
        chatSend.removeAttribute('disabled');
        chatInput.placeholder = 'Type your tuning question here...';
      } else {
        chatInput.setAttribute('disabled', 'true');
        chatSend.setAttribute('disabled', 'true');
        if (provider === 'gateway') {
          chatInput.placeholder = 'Please configure Gateway settings first!';
        } else {
          chatInput.placeholder = 'Please enter an API Key in AI Settings first!';
        }
      }
    }
    
    aiKey.addEventListener('input', checkAiConfig);
    ['ai_gateway_url', 'ai_client_id', 'ai_client_secret', 'ai_agent_id', 'ai_agent_code'].forEach(id => {
      document.getElementById(id).addEventListener('input', checkAiConfig);
    });
    checkAiConfig();

    // --- AI Chat Logic ---
    const aiChatLog = document.getElementById('ai-chat-log');
    const aiChatInput = document.getElementById('ai-chat-input');
    const btnAiChatSend = document.getElementById('btn-ai-chat-send');
    const btnQuickAnalyze = document.getElementById('btn-quick-analyze');
    
    let chatHistory = [];
    let lastExplainPlanText = "";

    function formatMarkdown(text) {
      if (!text) return "";
      let html = text;
      
      // HTML escape
      html = html.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      
      // Code blocks
      html = html.replace(/```(sql|html|javascript|json|python)?\n([\s\S]*?)```/g, (match, lang, code) => {
        return `<pre><code>${code.trim()}</code></pre>`;
      });
      
      // Inline code
      html = html.replace(/`([^`]+)`/g, "<code>$1</code>");
      
      // Bold
      html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
      
      return html;
    }

    function appendMessage(role, text) {
      // Clear greeting if first message
      const noResult = aiChatLog.querySelector('.no-result');
      if (noResult) noResult.remove();
      
      const msgDiv = document.createElement('div');
      msgDiv.className = `chat-msg ${role === 'user' ? 'user' : 'assistant'}`;
      
      const meta = document.createElement('div');
      meta.className = 'msg-meta';
      meta.textContent = role === 'user' ? 'YOU' : 'AI ASSISTANT';
      
      const contentSpan = document.createElement('span');
      contentSpan.innerHTML = formatMarkdown(text);
      
      msgDiv.appendChild(meta);
      msgDiv.appendChild(contentSpan);
      aiChatLog.appendChild(msgDiv);
      aiChatLog.scrollTop = aiChatLog.scrollHeight;
    }

    async function sendAiMessage(message) {
      if (!message.strip && message.trim() === '') return;
      
      appendMessage('user', message);
      chatHistory.push({ role: 'user', content: message });
      
      aiChatInput.value = '';
      aiChatInput.disabled = true;
      btnAiChatSend.disabled = true;
      
      // Add loading indicator
      const loadingDiv = document.createElement('div');
      loadingDiv.className = 'chat-msg assistant';
      loadingDiv.id = 'ai-loading';
      loadingDiv.innerHTML = `<div class='msg-meta'>AI ASSISTANT</div><span><div class="spinner" style="border-color:var(--muted);border-top-color:var(--text);margin-right:8px;"></div>Thinking...</span>`;
      aiChatLog.appendChild(loadingDiv);
      aiChatLog.scrollTop = aiChatLog.scrollHeight;
      
      const payload = {
        message: message,
        history: chatHistory.slice(0, -1), // Exclude the last message we just pushed
        sql: sqlInput.value,
        plan_text: lastExplainPlanText,
        ai_provider: aiProvider.value,
        ai_key: aiKey.value.trim(),
        ai_model: aiModel.value.trim(),
        ai_base_url: document.getElementById('ai_base_url').value.trim(),
        ai_system_instruction: document.getElementById('ai_system_instruction').value.trim(),
        ai_gateway_url: document.getElementById('ai_gateway_url').value.trim(),
        ai_client_id: document.getElementById('ai_client_id').value.trim(),
        ai_client_secret: document.getElementById('ai_client_secret').value.trim(),
        ai_agent_id: document.getElementById('ai_agent_id').value.trim(),
        ai_agent_code: document.getElementById('ai_agent_code').value.trim(),
        ai_user_id: document.getElementById('ai_user_id').value.trim()
      };
      
      try {
        const res = await fetch('/api/ai/chat', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        
        const loader = document.getElementById('ai-loading');
        if (loader) loader.remove();
        
        if (data.error) {
          appendMessage('assistant', `⚠️ Error: ${data.error}`);
        } else {
          appendMessage('assistant', data.response);
          chatHistory.push({ role: 'model', content: data.response });
        }
      } catch (e) {
        const loader = document.getElementById('ai-loading');
        if (loader) loader.remove();
        appendMessage('assistant', `⚠️ Network error: ${e.message}`);
      } finally {
        aiChatInput.disabled = false;
        btnAiChatSend.disabled = false;
        checkAiConfig();
        aiChatInput.focus();
      }
    }

    btnAiChatSend.addEventListener('click', () => {
      const msg = aiChatInput.value;
      sendAiMessage(msg);
    });

    aiChatInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        btnAiChatSend.click();
      }
    });

    // Handle Quick Analyze
    btnQuickAnalyze.addEventListener('click', async () => {
      const providerVal = aiProvider.value;
      const keyVal = aiKey.value.trim();
      
      let hasConfig = false;
      if (providerVal === 'gateway') {
        const gwUrl = document.getElementById('ai_gateway_url').value.trim();
        const cId = document.getElementById('ai_client_id').value.trim();
        const cSec = document.getElementById('ai_client_secret').value.trim();
        const aId = document.getElementById('ai_agent_id').value.trim();
        const aCode = document.getElementById('ai_agent_code').value.trim();
        hasConfig = gwUrl !== '' && cId !== '' && cSec !== '' && aId !== '' && aCode !== '';
      } else {
        hasConfig = keyVal.length > 0 || providerVal === 'custom';
      }
      
      if (!hasConfig) {
        if (providerVal === 'gateway') {
          alert('Please configure AI Gateway settings first!');
        } else {
          alert('Please enter an API Key in AI Settings first!');
        }
        return;
      }
      
      btnQuickAnalyze.disabled = true;
      const originalText = btnQuickAnalyze.innerHTML;
      btnQuickAnalyze.innerHTML = `<div class="spinner"></div> Analyzing...`;
      
      appendMessage('user', '🔍 쿼리 실행 계획(Explain Analyze) 분석을 시작해 줘.');
      
      const payload = {
        sql: sqlInput.value,
        plan_text: lastExplainPlanText,
        ai_provider: providerVal,
        ai_key: keyVal,
        ai_model: aiModel.value.trim(),
        ai_base_url: document.getElementById('ai_base_url').value.trim(),
        ai_system_instruction: document.getElementById('ai_system_instruction').value.trim(),
        ai_gateway_url: document.getElementById('ai_gateway_url').value.trim(),
        ai_client_id: document.getElementById('ai_client_id').value.trim(),
        ai_client_secret: document.getElementById('ai_client_secret').value.trim(),
        ai_agent_id: document.getElementById('ai_agent_id').value.trim(),
        ai_agent_code: document.getElementById('ai_agent_code').value.trim(),
        ai_user_id: document.getElementById('ai_user_id').value.trim()
      };
      
      try {
        const res = await fetch('/api/ai/analyze', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        
        if (data.error) {
          appendMessage('assistant', `⚠️ Error: ${data.error}`);
        } else {
          appendMessage('assistant', data.response);
          chatHistory.push({ role: 'user', content: '🔍 쿼리 실행 계획(Explain Analyze) 분석을 시작해 줘.' });
          chatHistory.push({ role: 'model', content: data.response });
        }
      } catch (e) {
        appendMessage('assistant', `⚠️ Network error: ${e.message}`);
      } finally {
        btnQuickAnalyze.innerHTML = originalText;
        btnQuickAnalyze.disabled = false;
      }
    });


    btnLoadMore.addEventListener('click', () => {
      doApiCall('/api/load_more', {}, 'query-container', null);
    });

    btnClear.addEventListener('click', () => {
      sqlInput.value = '';
    });

    // --- Connection Profiles Logic ---
    const profileSelect = document.getElementById('db_profile_select');
    const saveProfileBtn = document.getElementById('btn-save-profile');
    const deleteProfileBtn = document.getElementById('btn-delete-profile');
    
    async function loadProfiles() {
      try {
        const res = await fetch('/api/profiles');
        const profiles = await res.json();
        
        const currentVal = profileSelect.value;
        
        profileSelect.innerHTML = '<option value="">-- Select Profile --</option>';
        Object.keys(profiles).sort().forEach(name => {
          const opt = document.createElement('option');
          opt.value = name;
          opt.textContent = name;
          profileSelect.appendChild(opt);
        });
        
        if (profiles[currentVal]) {
          profileSelect.value = currentVal;
        }
      } catch (e) {
        console.error('Failed to load profiles', e);
      }
    }
    
    profileSelect.addEventListener('change', async () => {
      const name = profileSelect.value;
      if (!name) {
        document.getElementById('db_profile_name').value = '';
        return;
      }
      
      try {
        const res = await fetch('/api/profiles');
        const profiles = await res.json();
        const cfg = profiles[name];
        if (cfg) {
          document.getElementById('db_profile_name').value = name;
          document.getElementById('db_host').value = cfg.db_host || '';
          document.getElementById('db_port').value = cfg.db_port || '1521';
          document.getElementById('db_user').value = cfg.db_user || '';
          document.getElementById('db_password').value = cfg.db_password || '';
          document.getElementById('db_sid').value = cfg.db_sid || '';
          document.getElementById('db_service_name').value = cfg.db_service_name || '';
        }
      } catch (e) {
        alert('Failed to load profile details: ' + e.message);
      }
    });
    
    saveProfileBtn.addEventListener('click', async () => {
      const name = document.getElementById('db_profile_name').value.trim();
      if (!name) {
        alert('Please enter a connection profile name.');
        return;
      }
      
      const config = getConfig();
      try {
        const res = await fetch('/api/profiles', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: name, config: config })
        });
        const data = await res.json();
        if (data.error) {
          alert('Error: ' + data.error);
        } else {
          alert('Profile saved successfully.');
          await loadProfiles();
          profileSelect.value = name;
        }
      } catch (e) {
        alert('Network error: ' + e.message);
      }
    });
    
    deleteProfileBtn.addEventListener('click', async () => {
      const name = profileSelect.value;
      if (!name) {
        alert('Please select a profile to delete.');
        return;
      }
      if (!confirm(`Are you sure you want to delete profile "${name}"?`)) return;
      
      try {
        const res = await fetch('/api/profiles', {
          method: 'DELETE',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: name })
        });
        const data = await res.json();
        if (data.error) {
          alert('Error: ' + data.error);
        } else {
          alert('Profile deleted.');
          document.getElementById('db_profile_name').value = '';
          await loadProfiles();
        }
      } catch (e) {
        alert('Network error: ' + e.message);
      }
    });
    
    // --- Raw JSON editor for db_profiles.json ---
    const jsonToggleBtn = document.getElementById('btn-toggle-json');
    const jsonWrap = document.getElementById('json-editor-wrap');
    const jsonArea = document.getElementById('db_profiles_json');
    const jsonStatus = document.getElementById('json-editor-status');
    const jsonPathLabel = document.getElementById('json-editor-path');
    const jsonReloadBtn = document.getElementById('btn-reload-json');
    const jsonSaveBtn = document.getElementById('btn-save-json');

    function setJsonStatus(msg, isError) {
      jsonStatus.textContent = msg || '';
      jsonStatus.style.color = isError ? 'var(--red, #e06c75)' : 'var(--muted)';
    }

    async function loadRawJson() {
      try {
        const res = await fetch('/api/profiles/raw');
        const data = await res.json();
        if (data.error) {
          setJsonStatus('Load error: ' + data.error, true);
          return;
        }
        jsonArea.value = data.content || '{}';
        if (data.path) jsonPathLabel.textContent = data.path;
        setJsonStatus('Loaded from file.', false);
      } catch (e) {
        setJsonStatus('Network error: ' + e.message, true);
      }
    }

    jsonToggleBtn.addEventListener('click', async () => {
      const shown = jsonWrap.style.display !== 'none';
      if (shown) {
        jsonWrap.style.display = 'none';
      } else {
        jsonWrap.style.display = 'flex';
        await loadRawJson();
      }
    });

    jsonReloadBtn.addEventListener('click', loadRawJson);

    jsonSaveBtn.addEventListener('click', async () => {
      // Client-side JSON validation first
      try {
        JSON.parse(jsonArea.value);
      } catch (e) {
        setJsonStatus('Invalid JSON: ' + e.message, true);
        return;
      }
      try {
        const res = await fetch('/api/profiles/raw', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ content: jsonArea.value })
        });
        const data = await res.json();
        if (data.error) {
          setJsonStatus('Save error: ' + data.error, true);
          return;
        }
        if (data.content) jsonArea.value = data.content;
        setJsonStatus('Saved. Reloading profile list...', false);
        await loadProfiles();
        setJsonStatus('Saved to file.', false);
      } catch (e) {
        setJsonStatus('Network error: ' + e.message, true);
      }
    });

    // Load initial profiles
    loadProfiles();


    // --- Partition tab variables ---
    let currentPartitionOwner = '';
    let currentPartitionTable = '';
    let currentPartitionPage = 1;
    let currentPartitionSearch = '';

    window.handlePartitionedTables = function(tables) {
      const tabHeader = document.getElementById('tab-partition-header');
      const select = document.getElementById('partition-table-select');
      
      if (!tables || tables.length === 0) {
        tabHeader.style.display = 'none';
        select.innerHTML = '<option value="">-- No Partitioned Tables --</option>';
        return;
      }
      
      // Show tab header
      tabHeader.style.display = 'block';
      
      // Populate select options
      select.innerHTML = '';
      tables.forEach(t => {
        const val = `${t.owner}.${t.table}`;
        const opt = document.createElement('option');
        opt.value = val;
        opt.textContent = val;
        select.appendChild(opt);
      });
      
      // Load partitions for the first table
      const first = tables[0];
      loadPartitionDetails(first.owner, first.table, 1, '');
    }

    async function loadPartitionDetails(owner, table, page, search) {
      currentPartitionOwner = owner;
      currentPartitionTable = table;
      currentPartitionPage = page;
      currentPartitionSearch = search;
      
      const container = document.getElementById('partition-results-container');
      const meta = document.getElementById('partition-meta-info');
      
      container.innerHTML = '<div style="display:flex; justify-content:center; align-items:center; min-height:100px;"><div class="spinner"></div><span style="margin-left:10px; color:var(--text-muted);">Loading partition details...</span></div>';
      
      const payload = {
        ...getConfig(),
        owner: owner,
        table: table,
        page: page,
        search: search
      };
      
      try {
        const response = await fetch('/api/partitions', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await response.json();
        
        if (data.error) {
          container.innerHTML = `<div class="error-bar">⚠️ Error: ${data.error}</div>`;
          meta.innerHTML = '';
          return;
        }
        
        if (!data.is_partitioned) {
          container.innerHTML = '<div class="no-result">Selected table is not partitioned or not found.</div>';
          meta.innerHTML = '';
          return;
        }
        
        // Show meta info: Type, Keys
        const keysStr = data.partition_keys && data.partition_keys.length > 0 ? data.partition_keys.join(', ') : 'None';
        meta.innerHTML = `
          <span><strong>Type:</strong> ${data.partition_type || 'N/A'}</span>
          <span><strong>Keys:</strong> ${keysStr}</span>
        `;
        
        // Update pagination UI
        const total = data.total_count || 0;
        const totalPages = Math.ceil(total / data.limit) || 1;
        document.getElementById('partition-page-info').textContent = `Page ${page} / ${totalPages} (Total: ${total})`;
        
        document.getElementById('btn-partition-prev').disabled = (page <= 1);
        document.getElementById('btn-partition-next').disabled = (page >= totalPages);
        
        if (!data.partitions || data.partitions.length === 0) {
          container.innerHTML = '<div class="no-result">No partitions found matching criteria.</div>';
          return;
        }
        
        // Build table
        let htmlStr = `
          <table class="query-result-table">
            <thead>
              <tr>
                <th style="width:250px;">PARTITION NAME</th>
                <th>SIZE (MB)</th>
                <th>ROW COUNT</th>
                <th>LAST ANALYZED</th>
                <th>CREATED DATE</th>
                <th>INDEX PARTITIONS</th>
              </tr>
            </thead>
            <tbody>
        `;
        
        data.partitions.forEach(p => {
          let idxHtml = '<span class="muted">None</span>';
          if (p.indexes && p.indexes.length > 0) {
            const idxRows = p.indexes.map(i => {
              const statusClass = i.status === 'USABLE' || i.status === 'VALID' ? 'ok' : 'fail';
              const sizeStr = i.size_mb !== null ? `${i.size_mb.toFixed(2)} MB` : '-';
              const numRowsStr = i.num_rows !== null ? i.num_rows.toLocaleString() : '-';
              const isLocal = i.locality === 'LOCAL';
              const localityColor = isLocal ? '#4ade80' : '#fb923c';
              const localityBg = isLocal ? 'rgba(34, 197, 94, 0.15)' : 'rgba(249, 115, 22, 0.15)';
              const localityBadge = `<span style="padding: 2px 6px; border-radius: 4px; font-size: 9.5px; font-weight: bold; background: ${localityBg}; color: ${localityColor}; text-transform: uppercase;">${i.locality || 'GLOBAL'}</span>`;
              return `
                <tr>
                  <td><strong>${i.index_name}</strong></td>
                  <td>${localityBadge}</td>
                  <td><span class="status-dot ${statusClass}" style="display:inline-block; vertical-align:middle; margin-right:4px;"></span>${i.status}</td>
                  <td>${sizeStr}</td>
                  <td>${numRowsStr}</td>
                  <td><span class="muted">${i.last_analyzed || '-'}</span></td>
                </tr>
              `;
            }).join('');
            
            idxHtml = `
              <table class="inner-table" style="font-size:10.5px; width:100%;">
                <thead>
                  <tr>
                    <th>INDEX NAME</th>
                    <th>TYPE</th>
                    <th>STATUS</th>
                    <th>SIZE</th>
                    <th>ROWS</th>
                    <th>ANALYZED</th>
                  </tr>
                </thead>
                <tbody>
                  ${idxRows}
                </tbody>
              </table>
            `;
          }
          
          htmlStr += `
            <tr>
              <td><strong>${p.partition_name}</strong></td>
              <td>${p.size_mb.toFixed(2)} MB</td>
              <td>${p.num_rows.toLocaleString()}</td>
              <td><span class="muted">${p.last_analyzed}</span></td>
              <td><span class="muted">${p.created}</span></td>
              <td style="padding:0; vertical-align:top;">${idxHtml}</td>
            </tr>
          `;
        });
        
        htmlStr += '</tbody></table>';
        container.innerHTML = htmlStr;
        
      } catch (err) {
        container.innerHTML = `<div class="error-bar">Network error loading partitions: ${err.message}</div>`;
      }
    }

    // Partition Event Listeners
    document.getElementById('partition-table-select').addEventListener('change', () => {
      const val = document.getElementById('partition-table-select').value;
      if (!val) return;
      const parts = val.split('.');
      const owner = parts[0];
      const table = parts[1];
      loadPartitionDetails(owner, table, 1, '');
      document.getElementById('partition-search-input').value = '';
    });
    
    document.getElementById('btn-partition-search').addEventListener('click', () => {
      const val = document.getElementById('partition-table-select').value;
      if (!val) return;
      const parts = val.split('.');
      const owner = parts[0];
      const table = parts[1];
      const search = document.getElementById('partition-search-input').value.trim();
      loadPartitionDetails(owner, table, 1, search);
    });
    
    document.getElementById('partition-search-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        document.getElementById('btn-partition-search').click();
      }
    });
    
    document.getElementById('btn-partition-prev').addEventListener('click', () => {
      if (currentPartitionPage > 1) {
        loadPartitionDetails(currentPartitionOwner, currentPartitionTable, currentPartitionPage - 1, currentPartitionSearch);
      }
    });
    
    document.getElementById('btn-partition-next').addEventListener('click', () => {
      loadPartitionDetails(currentPartitionOwner, currentPartitionTable, currentPartitionPage + 1, currentPartitionSearch);
    });

  });

  /* --- Schema filter (from backend HTML) --- */
  function filterSchema(btn) {
    const schema = btn.getAttribute('data-schema');
    document.querySelectorAll('.schema-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');

    const table = document.getElementById('result-table');
    if (!table) return;
    const tbody = table.tBodies[0];
    const rows = Array.from(tbody.children);
    let visibleCount = 0;
    rows.forEach(row => {
      if (schema === 'ALL' || row.getAttribute('data-owner') === schema) {
        row.style.display = '';
        visibleCount++;
      } else {
        row.style.display = 'none';
      }
    });
    const badge = document.getElementById('row-count-badge');
    if (badge) badge.textContent = visibleCount + ' rows';
  }

  /* --- Column sort (from backend HTML) --- */
  function sortTable(th) {
    const table = document.getElementById('result-table');
    if (!table) return;
    const colIdx = parseInt(th.getAttribute('data-col-idx'), 10);
    const tbody = table.tBodies[0];
    const rows = Array.from(tbody.children);

    const isAsc = th.classList.contains('sort-asc');
    table.querySelectorAll('.sortable-th').forEach(h => {
      h.classList.remove('sort-asc', 'sort-desc');
      const icon = h.querySelector('.sort-icon');
      if (icon) icon.textContent = '⇅';
    });

    const dir = isAsc ? -1 : 1;
    th.classList.add(dir === 1 ? 'sort-asc' : 'sort-desc');
    const icon = th.querySelector('.sort-icon');
    if (icon) icon.textContent = dir === 1 ? '▲' : '▼';

    rows.sort((a, b) => {
      const cellsA = Array.from(a.children).filter(el => el.tagName === 'TD');
      const cellsB = Array.from(b.children).filter(el => el.tagName === 'TD');
      const cellA = cellsA[colIdx];
      const cellB = cellsB[colIdx];
      if (!cellA || !cellB) return 0;
      
      let valA = cellA.textContent.trim();
      let valB = cellB.textContent.trim();

      const numA = parseFloat(valA);
      const numB = parseFloat(valB);
      if (!isNaN(numA) && !isNaN(numB)) {
        return (numA - numB) * dir;
      }
      return valA.localeCompare(valB) * dir;
    });

    rows.forEach(row => tbody.appendChild(row));
  }

  /* --- DDL Viewer Helper functions --- */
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
</html>"""

if FLASK_AVAILABLE:
    app = Flask(__name__)

    @app.route("/test_connection", methods=["POST"])
    def test_connection():
        data = request.json
        cfg = OracleConfig(
            host=data.get("db_host") or "localhost",
            port=data.get("db_port") or "1521",
            service_name=data.get("db_service_name") or None,
            sid=data.get("db_sid") or "ORCL",
            user=data.get("db_user") or "system",
            password=data.get("db_password") or "oracle",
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

    def _parse_date(val_str):
        for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"]:
            try:
                return datetime.strptime(val_str, fmt)
            except ValueError:
                continue
        return val_str

    def _process_bind_variables(binds):
        """Process incoming raw binds (dict of key -> {type, value}) into python types."""
        if not binds:
            return {}
        processed = {}
        for k, item in binds.items():
            t = item.get("type", "VARCHAR2")
            v = item.get("value", "").strip()
            if not v:
                processed[k] = None
                continue
            if t == "NUMBER":
                try:
                    processed[k] = float(v) if "." in v else int(v)
                except ValueError:
                    processed[k] = v # Fallback
            elif t == "DATE":
                processed[k] = _parse_date(v)
            else:
                processed[k] = v
        return processed

    def _binds_for_execute(processed_binds):
        """
        oracledb 는 :1, :2 같은 숫자형 바인드를 dict로 받으면 ORA-01036 을 낼 수 있다.
        키가 모두 숫자면 위치 바인드(list)로 변환해 안전하게 전달한다.
        """
        if not processed_binds:
            return None
        if all(isinstance(k, str) and k.isdigit() for k in processed_binds.keys()):
            sorted_keys = sorted(processed_binds.keys(), key=int)
            return [processed_binds[k] for k in sorted_keys]
        return processed_binds

    def _get_cfg_from_request():
        data = request.json or {}
        return OracleConfig(
            host=data.get("db_host") or "localhost",
            port=data.get("db_port") or "1521",
            service_name=data.get("db_service_name") or None,
            sid=data.get("db_sid") or "ORCL",
            user=data.get("db_user") or "system",
            password=data.get("db_password") or "oracle",
        )

    @app.route("/", methods=["GET"])
    def index():
        cfg = OracleConfig()
        db = get_db_info(cfg)
        return render_template_string(HTML_TEMPLATE, db=db, cfg=cfg)

    @app.route("/api/parse", methods=["POST"])
    def api_parse():
        data = request.json or {}
        sql = data.get("sql", "")
        cfg = _get_cfg_from_request()
        if not sql:
            return {"html": "", "partitioned_tables": []}
        html_out, partitioned_tables = parse_sql_to_html(sql, cfg)
        return {"html": html_out, "partitioned_tables": partitioned_tables}

    def _get_profiles_file_path():
        import sys
        if getattr(sys, 'frozen', False):
            base_dir = os.path.dirname(sys.executable)
        else:
            base_dir = os.path.dirname(os.path.abspath(__file__))
        return os.path.join(base_dir, "db_profiles.json")

    @app.route("/api/profiles", methods=["GET"])
    def get_profiles():
        import json
        profiles_file = _get_profiles_file_path()
        if not os.path.exists(profiles_file):
            try:
                with open(profiles_file, "w", encoding="utf-8") as f:
                    json.dump({}, f, ensure_ascii=False, indent=4)
            except Exception:
                pass
            return {}
        try:
            with open(profiles_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            return {"error": str(e)}, 500

    @app.route("/api/profiles", methods=["POST"])
    def save_profile():
        import json
        data = request.json or {}
        name = data.get("name", "").strip()
        config = data.get("config", {})
        if not name:
            return {"error": "Profile name is required"}, 400
        
        profiles_file = _get_profiles_file_path()
        profiles = {}
        if os.path.exists(profiles_file):
            try:
                with open(profiles_file, "r", encoding="utf-8") as f:
                    profiles = json.load(f)
            except Exception:
                pass
        
        profiles[name] = config
        try:
            with open(profiles_file, "w", encoding="utf-8") as f:
                json.dump(profiles, f, ensure_ascii=False, indent=4)
            return {"success": True, "profiles": profiles}
        except Exception as e:
            return {"error": str(e)}, 500

    @app.route("/api/profiles/raw", methods=["GET"])
    def get_profiles_raw():
        """Return raw JSON file contents as text for direct editing."""
        profiles_file = _get_profiles_file_path()
        if not os.path.exists(profiles_file):
            return {"content": "{}", "path": profiles_file}
        try:
            with open(profiles_file, "r", encoding="utf-8") as f:
                return {"content": f.read(), "path": profiles_file}
        except Exception as e:
            return {"error": str(e)}, 500

    @app.route("/api/profiles/raw", methods=["POST"])
    def save_profiles_raw():
        """Write raw JSON text to db_profiles.json after validating syntax."""
        import json
        data = request.json or {}
        content = data.get("content", "")
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as e:
            return {"error": f"Invalid JSON: {e}"}, 400
        if not isinstance(parsed, dict):
            return {"error": "Top-level JSON must be an object (map of profile name -> config)."}, 400

        profiles_file = _get_profiles_file_path()
        try:
            with open(profiles_file, "w", encoding="utf-8") as f:
                json.dump(parsed, f, ensure_ascii=False, indent=4)
            with open(profiles_file, "r", encoding="utf-8") as f:
                saved_text = f.read()
            return {"success": True, "profiles": parsed, "content": saved_text}
        except Exception as e:
            return {"error": str(e)}, 500

    @app.route("/api/profiles", methods=["DELETE"])
    def delete_profile():
        import json
        data = request.json or {}
        name = data.get("name", "").strip()
        if not name:
            return {"error": "Profile name is required"}, 400
            
        profiles_file = _get_profiles_file_path()
        profiles = {}
        if os.path.exists(profiles_file):
            try:
                with open(profiles_file, "r", encoding="utf-8") as f:
                    profiles = json.load(f)
            except Exception:
                pass
                
        if name in profiles:
            del profiles[name]
            try:
                with open(profiles_file, "w", encoding="utf-8") as f:
                    json.dump(profiles, f, ensure_ascii=False, indent=4)
                return {"success": True, "profiles": profiles}
            except Exception as e:
                return {"error": str(e)}, 500
        return {"error": "Profile not found"}, 404

    @app.route("/api/partitions", methods=["POST"])
    def get_partitions():
        data = request.json or {}
        owner = data.get("owner", "").strip().upper()
        table = data.get("table", "").strip().upper()
        search = data.get("search", "").strip().upper()
        page = int(data.get("page", 1))
        limit = 30
        
        cfg = _get_cfg_from_request()
        
        if not owner or not table:
            return {"error": "Owner and Table Name are required"}, 400
            
        try:
            with get_connection(cfg) as conn:
                cursor = conn.cursor()
                
                # Check partitioned status
                cursor.execute(
                    "SELECT PARTITIONING_TYPE FROM DBA_PART_TABLES "
                    "WHERE OWNER = :owner AND TABLE_NAME = :tbl",
                    owner=owner, tbl=table
                )
                pt_row = cursor.fetchone()
                if not pt_row:
                    return {"is_partitioned": False, "partitions": [], "total_count": 0}
                    
                part_type = pt_row[0]
                
                # Get partitioning keys
                cursor.execute(
                    "SELECT COLUMN_NAME FROM DBA_PART_KEY_COLUMNS "
                    "WHERE OWNER = :owner AND NAME = :tbl AND OBJECT_TYPE = 'TABLE' "
                    "ORDER BY COLUMN_POSITION",
                    owner=owner, tbl=table
                )
                part_keys = [r[0] for r in cursor.fetchall()]
                
                # Get total count
                count_query = (
                    "SELECT COUNT(*) FROM DBA_TAB_PARTITIONS p "
                    "WHERE p.TABLE_OWNER = :owner AND p.TABLE_NAME = :tbl"
                )
                params = {"owner": owner, "tbl": table}
                if search:
                    count_query += " AND p.PARTITION_NAME LIKE :search"
                    params["search"] = f"%{search}%"
                    
                cursor.execute(count_query, params)
                total_count = cursor.fetchone()[0]
                
                # Fetch page rows
                min_row = (page - 1) * limit
                max_row = page * limit
                
                rows_query = """
                SELECT * FROM (
                    SELECT a.*, ROWNUM rnum FROM (
                        SELECT 
                            p.PARTITION_NAME,
                            p.NUM_ROWS,
                            TO_CHAR(p.LAST_ANALYZED, 'YYYY-MM-DD HH24:MI:SS') AS LAST_ANALYZED,
                            ROUND(NVL(s.BYTES, 0) / 1024 / 1024, 2) AS SIZE_MB,
                            TO_CHAR(o.CREATED, 'YYYY-MM-DD HH24:MI:SS') AS CREATED
                        FROM DBA_TAB_PARTITIONS p
                        LEFT JOIN DBA_SEGMENTS s 
                          ON s.OWNER = p.TABLE_OWNER 
                         AND s.SEGMENT_NAME = p.TABLE_NAME 
                         AND s.PARTITION_NAME = p.PARTITION_NAME
                         AND s.SEGMENT_TYPE = 'TABLE PARTITION'
                        LEFT JOIN DBA_OBJECTS o
                          ON o.OWNER = p.TABLE_OWNER
                         AND o.OBJECT_NAME = p.TABLE_NAME
                         AND o.SUBOBJECT_NAME = p.PARTITION_NAME
                         AND o.OBJECT_TYPE = 'TABLE PARTITION'
                        WHERE p.TABLE_OWNER = :owner AND p.TABLE_NAME = :tbl
                """
                if search:
                    rows_query += " AND p.PARTITION_NAME LIKE :search"
                rows_query += """
                        ORDER BY o.CREATED DESC NULLS LAST, p.PARTITION_NAME DESC
                    ) a WHERE ROWNUM <= :max_row
                ) WHERE rnum > :min_row
                """
                
                page_params = {**params, "min_row": min_row, "max_row": max_row}
                cursor.execute(rows_query, page_params)
                part_rows = cursor.fetchall()
                
                partitions = []
                if part_rows:
                    part_names = [r[0] for r in part_rows]
                    
                    # Fetch index partitions
                    idx_part_map = {}
                    in_clause_parts = []
                    idx_params = {"owner": owner, "tbl": table}
                    for i, name in enumerate(part_names):
                        param_name = f"pn_{i}"
                        in_clause_parts.append(f":{param_name}")
                        idx_params[param_name] = name
                        
                    in_clause = ", ".join(in_clause_parts)
                    
                    idx_query = f"""
                    SELECT 
                        ip.PARTITION_NAME,
                        ip.INDEX_NAME,
                        ip.STATUS,
                        ip.NUM_ROWS,
                        TO_CHAR(ip.LAST_ANALYZED, 'YYYY-MM-DD HH24:MI:SS') AS LAST_ANALYZED,
                        ROUND(NVL(s.BYTES, 0) / 1024 / 1024, 2) AS SIZE_MB,
                        pi.LOCALITY
                    FROM DBA_IND_PARTITIONS ip
                    JOIN DBA_INDEXES i ON i.OWNER = ip.INDEX_OWNER AND i.INDEX_NAME = ip.INDEX_NAME
                    LEFT JOIN DBA_PART_INDEXES pi ON pi.OWNER = ip.INDEX_OWNER AND pi.INDEX_NAME = ip.INDEX_NAME
                    LEFT JOIN DBA_SEGMENTS s 
                      ON s.OWNER = ip.INDEX_OWNER 
                     AND s.SEGMENT_NAME = ip.INDEX_NAME 
                     AND s.PARTITION_NAME = ip.PARTITION_NAME
                     AND s.SEGMENT_TYPE = 'INDEX PARTITION'
                    WHERE i.TABLE_OWNER = :owner 
                      AND i.TABLE_NAME = :tbl
                      AND ip.PARTITION_NAME IN ({in_clause})
                    ORDER BY ip.PARTITION_NAME, ip.INDEX_NAME
                    """
                    cursor.execute(idx_query, idx_params)
                    for ip_row in cursor.fetchall():
                        p_name, idx_name, status, num_rows, last_analyzed, size_mb, locality = ip_row
                        if p_name not in idx_part_map:
                            idx_part_map[p_name] = []
                        idx_part_map[p_name].append({
                            "index_name": idx_name,
                            "status": status,
                            "num_rows": num_rows,
                            "last_analyzed": last_analyzed,
                            "size_mb": size_mb,
                            "locality": locality
                        })
                        
                    for r in part_rows:
                        p_name = r[0]
                        partitions.append({
                            "partition_name": p_name,
                            "num_rows": r[1] if r[1] is not None else 0,
                            "last_analyzed": r[2] if r[2] else "-",
                            "size_mb": r[3] if r[3] is not None else 0.0,
                            "created": r[4] if r[4] else "-",
                            "indexes": idx_part_map.get(p_name, [])
                        })
                
                return {
                    "is_partitioned": True,
                    "partition_type": part_type,
                    "partition_keys": part_keys,
                    "partitions": partitions,
                    "total_count": total_count,
                    "page": page,
                    "limit": limit
                }
                
        except Exception as e:
            log_error_to_file(f"[Fetch Partitions Error]\n{traceback.format_exc()}")
            return {"error": str(e)}, 500

    @app.route("/api/run", methods=["POST"])
    def api_run():
        data = request.json or {}
        sql = data.get("sql", "").strip()
        cfg = _get_cfg_from_request()
        if not sql:
            return {"error": "No SQL provided."}
        binds = data.get("binds", {})
        processed_binds = _process_bind_variables(binds)
        try:
            conn = session_state.get_or_create_connection(cfg)
            session_state.close_cursor()
            cursor = conn.cursor()
            session_state.cursor = cursor
            binds_arg = _binds_for_execute(processed_binds)
            if binds_arg is not None:
                cursor.execute(sql, binds_arg)
            else:
                cursor.execute(sql)

            if cursor.description:
                session_state.row_counter = 0
                columns = [col[0] for col in cursor.description]
                session_state.columns = columns
                rows = cursor.fetchmany(50)
                
                html_out = "<div class='table-scroll'><table class='query-result-table'><thead><tr><th>#</th>"
                for c in columns:
                    html_out += f"<th>{html.escape(c)}</th>"
                html_out += "</tr></thead><tbody>"
                for row in rows:
                    session_state.row_counter += 1
                    html_out += f"<tr><td class='mono muted' style='font-size: 11px; text-align: center; width: 40px;'>{session_state.row_counter}</td>"
                    for val in row:
                        val_str = "" if val is None else str(val)
                        html_out += f"<td>{html.escape(val_str)}</td>"
                    html_out += "</tr>"
                html_out += "</tbody></table></div>"
                has_more = len(rows) == 50
                return {"html": html_out, "has_more": has_more}
            else:
                conn.commit()
                return {"html": f"<div class='success-bar'>Statement executed successfully. Rows affected: {cursor.rowcount}</div>", "has_more": False}
        except oracledb.DatabaseError as e:
            error_obj, = e.args
            if error_obj.code == 1013:
                return {"error": "Cancelled by user."}
            return {"error": str(e)}
        except Exception as e:
            return {"error": str(e)}

    @app.route("/api/load_more", methods=["POST"])
    def api_load_more():
        try:
            cursor = session_state.cursor
            if not cursor:
                return {"error": "No active cursor."}
            
            rows = cursor.fetchmany(50)
            if not rows:
                return {"html": "", "has_more": False}
                
            html_out = ""
            for row in rows:
                session_state.row_counter += 1
                html_out += f"<tr><td class='mono muted' style='font-size: 11px; text-align: center; width: 40px;'>{session_state.row_counter}</td>"
                for val in row:
                    val_str = "" if val is None else str(val)
                    html_out += f"<td>{html.escape(val_str)}</td>"
                html_out += "</tr>"
            
            has_more = len(rows) == 50
            return {"html": html_out, "has_more": has_more}
        except Exception as e:
            return {"error": str(e)}

    @app.route("/api/explain", methods=["POST"])
    def api_explain():
        data = request.json or {}
        sql = data.get("sql", "").strip()
        cfg = _get_cfg_from_request()
        if not sql:
            return {"error": "No SQL provided."}
        binds = data.get("binds", {})
        processed_binds = _process_bind_variables(binds)
        try:
            conn = session_state.get_or_create_connection(cfg)
            session_state.close_cursor()
            cursor = conn.cursor()
            session_state.cursor = cursor
            binds_arg = _binds_for_execute(processed_binds)
            if binds_arg is not None:
                cursor.execute("EXPLAIN PLAN FOR " + sql, binds_arg)
            else:
                cursor.execute("EXPLAIN PLAN FOR " + sql)
            cursor.execute("SELECT * FROM TABLE(DBMS_XPLAN.DISPLAY())")
            rows = cursor.fetchall()
            plan_text = "\n".join(row[0] for row in rows if row[0] is not None)
            note = ""
            if processed_binds:
                note = (
                    "<div style='font-size:11px; color:var(--muted); padding:6px 12px;'>"
                    "ℹ EXPLAIN PLAN은 바인드 변수 값을 peeking하지 않습니다. "
                    "바인드 값이 반영된 실제 실행계획은 <strong>Explain Analyze</strong>를 사용하세요."
                    "</div>"
                )
            return {
                "html": f"<div class='result-panel'><div class='panel-header'><span class='panel-title'>Explain Plan</span></div>{note}<pre class='sql-block'>{html.escape(plan_text)}</pre></div>",
                "plan_text": plan_text,
            }
        except oracledb.DatabaseError as e:
            error_obj, = e.args
            if error_obj.code == 1013:
                return {"error": "Cancelled by user."}
            return {"error": str(e)}
        except Exception as e:
            return {"error": str(e)}

    @app.route("/api/explain_analyze", methods=["POST"])
    def api_explain_analyze():
        data = request.json or {}
        sql = data.get("sql", "").strip()
        option = data.get("option", "ALLSTATS LAST")
        cfg = _get_cfg_from_request()
        if not sql:
            return {"error": "No SQL provided."}
        binds = data.get("binds", {})
        processed_binds = _process_bind_variables(binds)
        try:
            conn = session_state.get_or_create_connection(cfg)
            session_state.close_cursor()
            cursor = conn.cursor()
            session_state.cursor = cursor
            
            # Execute the query to gather statistics (if hint is present)
            # Ignore row output for this action
            binds_arg = _binds_for_execute(processed_binds)
            if binds_arg is not None:
                cursor.execute(sql, binds_arg)
            else:
                cursor.execute(sql)
            if cursor.description:
                # Fetching max 1000 rows to populate A-Rows in cursor, if needed.
                cursor.fetchmany(1000)
            
            cursor.execute(f"SELECT * FROM TABLE(DBMS_XPLAN.DISPLAY_CURSOR(NULL, NULL, '{option}'))")
            rows = cursor.fetchall()
            plan_text = "\n".join(row[0] for row in rows if row[0] is not None)
            
            # Extract SQL_ID and child_number from plan_text to query V$SQL
            vsql_html = ""
            import re
            m = re.search(r"SQL_ID\s+([a-zA-Z0-9]+),\s+child number\s+(\d+)", plan_text)
            if m:
                sql_id = m.group(1)
                child_num = m.group(2)
                try:
                    cursor.execute(
                        "SELECT EXECUTIONS, ELAPSED_TIME, CPU_TIME, BUFFER_GETS, DISK_READS, ROWS_PROCESSED "
                        "FROM V$SQL WHERE SQL_ID = :1 AND CHILD_NUMBER = :2",
                        (sql_id, child_num)
                    )
                    vsql_row = cursor.fetchone()
                    if vsql_row:
                        execs, elapsed, cpu, buffer_gets, disk_reads, rows_proc = vsql_row
                        elapsed_sec = round(elapsed / 1000000, 3) if elapsed else 0
                        cpu_sec = round(cpu / 1000000, 3) if cpu else 0
                        vsql_html = (
                            "<div class='stats-grid' style='margin-bottom: 1rem;'>"
                            f"<div class='stat-card'><div class='stat-lbl'>SQL_ID</div><div class='stat-val' style='font-size:16px;'>{sql_id}</div></div>"
                            f"<div class='stat-card'><div class='stat-lbl'>Executions</div><div class='stat-val' style='font-size:16px;'>{execs}</div></div>"
                            f"<div class='stat-card'><div class='stat-lbl'>Rows Processed</div><div class='stat-val' style='font-size:16px;'>{rows_proc}</div></div>"
                            f"<div class='stat-card'><div class='stat-lbl'>Elapsed / CPU (s)</div><div class='stat-val' style='font-size:16px;'>{elapsed_sec} / {cpu_sec}</div></div>"
                            f"<div class='stat-card'><div class='stat-lbl'>Buffer Gets</div><div class='stat-val' style='font-size:16px;'>{buffer_gets}</div></div>"
                            f"<div class='stat-card'><div class='stat-lbl'>Disk Reads</div><div class='stat-val' style='font-size:16px;'>{disk_reads}</div></div>"
                            "</div>"
                        )
                except Exception as e:
                    vsql_html = f"<div class='muted' style='margin-bottom:1rem;'>Could not fetch V$SQL stats: {e}</div>"

            return {"html": f"<div class='result-panel'><div class='panel-header'><span class='panel-title'>Explain Analyze ({html.escape(option)})</span></div><div style='padding:16px;'>{vsql_html}<pre class='sql-block' style='padding:0;'>{html.escape(plan_text)}</pre></div></div>", "plan_text": plan_text}
        except oracledb.DatabaseError as e:
            error_obj, = e.args
            if error_obj.code == 1013:
                return {"error": "Cancelled by user."}
            return {"error": str(e)}
        except Exception as e:
            return {"error": str(e)}

    @app.route("/api/sessions", methods=["POST"])
    def api_sessions():
        cfg = _get_cfg_from_request()
        try:
            conn = session_state.get_or_create_connection(cfg)
            session_state.close_cursor()
            cursor = conn.cursor()
            session_state.cursor = cursor
            
            query = '''
            SELECT 
                s.INST_ID, s.SID, s.SERIAL#, s.USERNAME, s.MACHINE, s.PROGRAM,
                p.SPID, s.SQL_ID, s.LAST_CALL_ET as SECONDS_IN_WAIT, s.EVENT
            FROM gv$session s
            JOIN gv$process p ON s.paddr = p.addr AND s.inst_id = p.inst_id
            WHERE s.type = 'USER' AND s.status = 'ACTIVE'
            ORDER BY s.LAST_CALL_ET DESC
            '''
            cursor.execute(query)
            columns = [col[0] for col in cursor.description]
            rows = cursor.fetchall()
            
            if not rows:
                return {"html": "<div class='no-result'>No active user sessions found.</div>"}
                
            html_out = "<div class='table-scroll'><table class='query-result-table'><thead><tr>"
            for c in columns:
                html_out += f"<th>{html.escape(c)}</th>"
            html_out += "</tr></thead><tbody>"
            for row in rows:
                html_out += "<tr>"
                for val in row:
                    val_str = "" if val is None else str(val)
                    html_out += f"<td>{html.escape(val_str)}</td>"
                html_out += "</tr>"
            html_out += "</tbody></table></div>"
            
            # Wrap in a panel
            html_out = f"<div class='result-panel'><div class='panel-header'><span class='panel-title'>Active Sessions (GV$SESSION)</span></div>{html_out}</div>"
            
            return {"html": html_out, "has_more": False}
            
        except Exception as e:
            return {"error": str(e)}

    @app.route("/api/plan_lookup", methods=["POST"])
    def api_plan_lookup():
        data = request.json or {}
        sql_id = data.get("sql_id", "").strip()
        source = data.get("source", "memory") # "memory" or "awr"
        view_mode = data.get("view_mode", "text") # "text" or "table"
        opt_format = data.get("format", "TYPICAL")
        cfg = _get_cfg_from_request()
        
        if not sql_id:
            return {"error": "Please provide a valid SQL_ID."}
            
        try:
            conn = session_state.get_or_create_connection(cfg)
            session_state.close_cursor()
            cursor = conn.cursor()
            session_state.cursor = cursor
            
            if view_mode == "text":
                if source == "memory":
                    query = f"SELECT PLAN_TABLE_OUTPUT FROM TABLE(DBMS_XPLAN.DISPLAY_CURSOR(:sql_id, NULL, '{opt_format}'))"
                else:
                    query = f"SELECT PLAN_TABLE_OUTPUT FROM TABLE(DBMS_XPLAN.DISPLAY_AWR(:sql_id, NULL, NULL, '{opt_format}'))"
                
                cursor.execute(query, {"sql_id": sql_id})
                rows = cursor.fetchall()
                plan_text = "\n".join(row[0] for row in rows if row[0] is not None)
                
                if not plan_text.strip():
                    return {"html": f"<div class='no-result'>No plan output returned from DBMS_XPLAN for SQL_ID '{html.escape(sql_id)}' in {source.upper()}.</div>"}
                
                return {
                    "html": f"<div class='result-panel'><div class='panel-header'><span class='panel-title'>DBMS_XPLAN Output ({source.upper()})</span></div><pre class='sql-block'>{html.escape(plan_text)}</pre></div>"
                }
                
            else: # view_mode == "table"
                if source == "memory":
                    query = """
                    SELECT 
                        INST_ID, CHILD_NUMBER, PLAN_HASH_VALUE, ID, PARENT_ID,
                        LPAD(' ', DEPTH*2, ' ') || OPERATION || ' ' || OPTIONS AS OPERATION,
                        OBJECT_OWNER, OBJECT_NAME, CARDINALITY, COST, TEMP_SPACE, BYTES
                    FROM GV$SQL_PLAN 
                    WHERE SQL_ID = :sql_id 
                    ORDER BY INST_ID, CHILD_NUMBER, ID
                    """
                else:
                    query = """
                    SELECT 
                        DBID, PLAN_HASH_VALUE, ID, PARENT_ID,
                        LPAD(' ', DEPTH*2, ' ') || OPERATION || ' ' || OPTIONS AS OPERATION,
                        OBJECT_OWNER, OBJECT_NAME, CARDINALITY, COST, TEMP_SPACE, BYTES
                    FROM DBA_HIST_SQL_PLAN 
                    WHERE SQL_ID = :sql_id 
                    ORDER BY DBID, PLAN_HASH_VALUE, ID
                    """
                
                cursor.execute(query, {"sql_id": sql_id})
                columns = [col[0] for col in cursor.description]
                rows = cursor.fetchall()
                
                if not rows:
                    return {"html": f"<div class='no-result'>No raw plan rows found in {source == 'memory' and 'GV$SQL_PLAN' or 'DBA_HIST_SQL_PLAN'} for SQL_ID '{html.escape(sql_id)}'.</div>"}
                
                html_out = "<div class='table-scroll'><table class='query-result-table'><thead><tr>"
                for c in columns:
                    html_out += f"<th>{html.escape(c)}</th>"
                html_out += "</tr></thead><tbody>"
                for row in rows:
                    html_out += "<tr>"
                    for idx, val in enumerate(row):
                        val_str = "" if val is None else str(val)
                        if columns[idx] == "OPERATION":
                            val_escaped = html.escape(val_str).replace(" ", "&nbsp;")
                            html_out += f"<td class='mono' style='text-align: left; font-size: 11px; white-space: nowrap;'>{val_escaped}</td>"
                        else:
                            html_out += f"<td>{html.escape(val_str)}</td>"
                    html_out += "</tr>"
                html_out += "</tbody></table></div>"
                
                table_name = "GV$SQL_PLAN" if source == "memory" else "DBA_HIST_SQL_PLAN"
                html_out = f"<div class='result-panel'><div class='panel-header'><span class='panel-title'>Raw Rows ({table_name})</span></div>{html_out}</div>"
                return {"html": html_out}
                
        except Exception as e:
            return {"error": str(e)}


    # --- AI Integration Helpers & Routes ---
    def call_ai_api(provider, api_key, model, messages, base_url=None, gateway_params=None):
        import urllib.request
        import urllib.error
        import json
        
        try:
            if provider == "gateway":
                if not gateway_params:
                    raise ValueError("Gateway parameters are missing.")
                
                gw_url = gateway_params.get("gateway_url", "").strip()
                client_id = gateway_params.get("client_id", "").strip()
                client_secret = gateway_params.get("client_secret", "").strip()
                agent_id = gateway_params.get("agent_id", "").strip()
                agent_code = gateway_params.get("agent_code", "").strip()
                user_id = gateway_params.get("user_id", "").strip() or "user_oracle_tuner"
                
                if not gw_url or not client_id or not client_secret or not agent_id or not agent_code:
                    raise ValueError("All AI Gateway configurations (Gateway URL, Client ID, Client Secret, Agent ID, Agent Code) are required.")
                
                # Normalize Gateway URL to extract base domain and prevent path duplication
                if gw_url.endswith("/api/v1/auth/token"):
                    base_url = gw_url[:-len("/api/v1/auth/token")]
                elif gw_url.endswith("/api/v1/agent/chat"):
                    base_url = gw_url[:-len("/api/v1/agent/chat")]
                elif gw_url.endswith("/api/v1"):
                    base_url = gw_url[:-len("/api/v1")]
                else:
                    base_url = gw_url.rstrip("/")
                
                token_url = base_url + "/api/v1/auth/token"
                
                import requests
                
                token_res = requests.post(
                    token_url,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=15
                )
                token_res.raise_for_status()
                token = token_res.json()["access_token"]
                
                query_parts = []
                system_msg = next((m for m in messages if m["role"] == "system"), None)
                if system_msg:
                    query_parts.append(f"[Instruction]\n{system_msg['content']}\n")
                
                # Keep recent messages, prevent payload from exploding in subsequent turns
                for msg in messages[-5:]:
                    if msg["role"] == "system":
                        continue
                    elif msg["role"] == "user":
                        query_parts.append(f"User: {msg['content']}")
                    else:
                        ai_content = msg['content']
                        if len(ai_content) > 800:
                            ai_content = ai_content[:800] + "\n...(truncated)"
                        query_parts.append(f"AI: {ai_content}")
                
                query_payload = "\n".join(query_parts)
                if len(query_payload) > 12000:
                    query_payload = query_payload[-12000:]
                
                payload = {
                    "user": user_id,
                    "query": query_payload,
                    "response_mode": "streaming",
                    "agent_id": agent_id,
                    "agent_code": agent_code,
                    "knowledge_ids": []
                }
                
                chat_url = base_url + "/api/v1/agent/chat"
                chat_res = requests.post(
                    chat_url,
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream"
                    },
                    stream=True,
                    timeout=60
                )
                chat_res.raise_for_status()
                
                # Consume SSE
                full_response = []
                import json
                for line in chat_res.iter_lines(decode_unicode=True):
                    if line and line.startswith("data: "):
                        chunk = line[6:]
                        if chunk.strip() == "[DONE]":
                            break
                        try:
                            # Try parsing as JSON first
                            data_json = json.loads(chunk)
                            if isinstance(data_json, dict):
                                text = data_json.get("answer", "") or data_json.get("message", "") or data_json.get("content", "")
                                if text:
                                    full_response.append(str(text))
                            else:
                                full_response.append(str(data_json))
                        except json.JSONDecodeError:
                            # If not JSON, it's just raw text
                            full_response.append(chunk.replace("\\n", "\n"))
                            
                return "".join(full_response)
                
            elif provider == "gemini":
                contents = []
                system_instruction = None
                for msg in messages:
                    if msg["role"] == "system":
                        system_instruction = {"parts": [{"text": msg["content"]}]}
                    else:
                        role = "user" if msg["role"] == "user" else "model"
                        contents.append({"role": role, "parts": [{"text": msg["content"]}]})
                
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
                data = {"contents": contents}
                if system_instruction:
                    data["systemInstruction"] = system_instruction
                    
                req = urllib.request.Request(
                    url,
                    data=json.dumps(data).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=30) as response:
                    res_json = json.loads(response.read().decode("utf-8"))
                    return res_json['candidates'][0]['content']['parts'][0]['text']
                
            elif provider in ("openai", "custom"):
                url = f"{base_url}/chat/completions" if base_url else "https://api.openai.com/v1/chat/completions"
                headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}"
                }
                openai_messages = []
                for msg in messages:
                    role = msg["role"]
                    if role == "model":
                        role = "assistant"
                    openai_messages.append({"role": role, "content": msg["content"]})
                    
                data = {
                    "model": model,
                    "messages": openai_messages
                }
                req = urllib.request.Request(
                    url,
                    data=json.dumps(data).encode("utf-8"),
                    headers=headers,
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=30) as response:
                    res_json = json.loads(response.read().decode("utf-8"))
                    return res_json['choices'][0]['message']['content']
                
            elif provider == "anthropic":
                url = "https://api.anthropic.com/v1/messages"
                headers = {
                    "Content-Type": "application/json",
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01"
                }
                system_prompt = ""
                anthropic_messages = []
                for msg in messages:
                    if msg["role"] == "system":
                        system_prompt = msg["content"]
                    else:
                        role = "user" if msg["role"] == "user" else "assistant"
                        anthropic_messages.append({"role": role, "content": msg["content"]})
                        
                data = {
                    "model": model,
                    "messages": anthropic_messages,
                    "max_tokens": 4096
                }
                if system_prompt:
                    data["system"] = system_prompt
                    
                req = urllib.request.Request(
                    url,
                    data=json.dumps(data).encode("utf-8"),
                    headers=headers,
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=30) as response:
                    res_json = json.loads(response.read().decode("utf-8"))
                    return res_json['content'][0]['text']
                
            else:
                raise ValueError(f"Unknown AI provider: {provider}")
                
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8")
            try:
                err_json = json.loads(err_body)
                if "error" in err_json and isinstance(err_json["error"], dict) and "message" in err_json["error"]:
                    raise Exception(err_json["error"]["message"])
                elif "error" in err_json and isinstance(err_json["error"], str):
                    raise Exception(err_json["error"])
            except Exception:
                pass
            raise Exception(f"HTTP {e.code}: {e.reason} - {err_body[:200]}")

    @app.route("/api/ai/analyze", methods=["POST"])
    def api_ai_analyze():
        data = request.json or {}
        sql = data.get("sql", "").strip()
        plan_text = data.get("plan_text", "").strip()
        provider = data.get("ai_provider", "gemini")
        api_key = data.get("ai_key", "").strip()
        model = data.get("ai_model", "").strip()
        base_url = data.get("ai_base_url", "").strip() or None
        custom_system = data.get("ai_system_instruction", "").strip()
        
        gateway_params = {
            "gateway_url": data.get("ai_gateway_url", "").strip(),
            "client_id": data.get("ai_client_id", "").strip(),
            "client_secret": data.get("ai_client_secret", "").strip(),
            "agent_id": data.get("ai_agent_id", "").strip(),
            "agent_code": data.get("ai_agent_code", "").strip(),
            "user_id": data.get("ai_user_id", "").strip() or "user_oracle_tuner"
        }
        
        if provider != "gateway" and provider != "custom" and not api_key:
            return {"error": "API Key is required."}
            
        system_prompt = custom_system
        if not system_prompt:
            system_prompt = (
                "You are an expert Oracle Database Performance Tuning Specialist. "
                "Analyze this SQL statement and its actual Execution Plan (DBMS_XPLAN output). "
                "Identify the bottlenecks (e.g., Full Table Scans, large Index Range Scans, Cardinality Mismatches where E-Rows differ heavily from A-Rows, high CPU/Buffer Gets), "
                "and recommend concrete optimization solutions (e.g., specific indexes, hints, query rewriting). "
                "Be concise and professional. Respond in Korean."
            )
        
        user_prompt = f"SQL Statement:\n{sql}\n\nExecution Plan:\n{plan_text if plan_text else 'No plan available.'}"
        
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ]
        
        try:
            response_text = call_ai_api(provider, api_key, model, messages, base_url, gateway_params)
            return {"response": response_text}
        except Exception as e:
            log_error_to_file(f"[AI Analyze Error]\n{traceback.format_exc()}")
            return {"error": str(e)}

    @app.route("/api/ai/chat", methods=["POST"])
    def api_ai_chat():
        data = request.json or {}
        message = data.get("message", "").strip()
        history = data.get("history", [])
        sql = data.get("sql", "").strip()
        plan_text = data.get("plan_text", "").strip()
        provider = data.get("ai_provider", "gemini")
        api_key = data.get("ai_key", "").strip()
        model = data.get("ai_model", "").strip()
        base_url = data.get("ai_base_url", "").strip() or None
        custom_system = data.get("ai_system_instruction", "").strip()
        
        gateway_params = {
            "gateway_url": data.get("ai_gateway_url", "").strip(),
            "client_id": data.get("ai_client_id", "").strip(),
            "client_secret": data.get("ai_client_secret", "").strip(),
            "agent_id": data.get("ai_agent_id", "").strip(),
            "agent_code": data.get("ai_agent_code", "").strip(),
            "user_id": data.get("ai_user_id", "").strip() or "user_oracle_tuner"
        }
        
        if provider != "gateway" and provider != "custom" and not api_key:
            return {"error": "API Key is required."}
            
        if not custom_system:
            custom_system = "You are an expert Oracle Database Performance Tuning Specialist helping a developer optimize their queries."
            
        system_prompt = (
            f"{custom_system}\n\n"
            f"Current SQL being worked on:\n{sql}\n\n"
            f"Current Execution Plan:\n{plan_text if plan_text else 'No plan available.'}\n\n"
            "Answer the developer's question, keeping this database context in mind. Respond in Korean."
        )
        
        # Build prompt messages list
        messages = [{"role": "system", "content": system_prompt}]
        for hist_msg in history:
            messages.append({"role": hist_msg["role"], "content": hist_msg["content"]})
            
        messages.append({"role": "user", "content": message})
        
        try:
            response_text = call_ai_api(provider, api_key, model, messages, base_url, gateway_params)
            return {"response": response_text}
        except Exception as e:
            log_error_to_file(f"[AI Chat Error]\n{traceback.format_exc()}")
            return {"error": str(e)}
    @app.route("/api/cancel", methods=["POST"])
    def api_cancel():
        success = session_state.cancel()
        return {"success": success}

    @app.route("/api/mock_gateway/api/v1/auth/token", methods=["POST"])
    @app.route("/api/v1/auth/token", methods=["POST"])
    def mock_token():
        grant_type = request.form.get("grant_type")
        client_id = request.form.get("client_id")
        client_secret = request.form.get("client_secret")
        
        if grant_type != "client_credentials" or not client_id or not client_secret:
            return {"error": "invalid_client"}, 400
            
        return {
            "access_token": "mock_token_123456789",
            "token_type": "Bearer",
            "expires_in": 3600
        }

    @app.route("/api/mock_gateway/api/v1/agent/chat", methods=["POST"])
    @app.route("/api/v1/agent/chat", methods=["POST"])
    def mock_chat():
        auth_header = request.headers.get("Authorization")
        if not auth_header or not auth_header.startswith("Bearer "):
            return {"error": "unauthorized"}, 401
            
        token = auth_header.split(" ")[1]
        if token != "mock_token_123456789":
            return {"error": "invalid_token"}, 401
            
        data = request.json or {}
        user = data.get("user")
        query = data.get("query")
        agent_id = data.get("agent_id")
        agent_code = data.get("agent_code")
        response_mode = data.get("response_mode", "blocking")
        
        if not user or not query or not agent_id or not agent_code:
            return {"error": "missing_parameters"}, 400
            
        answer_text = (
            "### 🤖 [Mock AI Gateway Response]\n"
            "사내 AI Gateway 연동 테스트가 성공했습니다!\n\n"
            f"- **요청자 (User ID):** `{user}`\n"
            f"- **Agent ID:** `{agent_id}`\n"
            f"- **Agent Code:** `{agent_code}`\n\n"
            "**전송된 쿼리 프롬프트 내용 요약:**\n"
            "수신된 프롬프트 데이터가 정상적으로 파싱되었습니다. AI Gateway 연동이 정상 작동 중입니다."
        )
        
        if response_mode == "streaming":
            from flask import Response
            import time
            import json
            def generate():
                lines = answer_text.split("\n")
                for line in lines:
                    time.sleep(0.05)
                    chunk_json = json.dumps({"answer": line + "\n"})
                    yield f"data: {chunk_json}\n\n"
                yield "data: [DONE]\n\n"
            return Response(generate(), mimetype="text/event-stream")
            
        return {
            "answer": answer_text
        }


# ---------------------------------------------------------------------------
# Query runner
# ---------------------------------------------------------------------------

def run_query(query: str) -> None:
    """Execute a query and print results as a markdown table."""
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query)
            columns = [col[0] for col in cursor.description] if cursor.description else []
            rows = cursor.fetchall()
            if columns:
                print("| " + " | ".join(columns) + " |")
                print("|" + "---|" * len(columns))
            for row in rows:
                print("| " + " | ".join(str(v) for v in row) + " |")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    if len(sys.argv) == 1 or (len(sys.argv) > 1 and sys.argv[1] == "--web"):
        if FLASK_AVAILABLE:
            print("Starting web server at http://127.0.0.1:5000")
            app.run(host="127.0.0.1", port=5000, debug=False)
        else:
            print("Flask not available. Install with: pip install flask")
            sys.exit(1)
        return

    if len(sys.argv) >= 2:
        if sys.argv[1] == "--cli" and len(sys.argv) == 2:
            print("Running default TEST owner segment size query...")
            try:
                run_query(DEFAULT_QUERY)
            except Exception as exc:
                print(f"Error executing query: {exc}")
                log_error_to_file(f"[CLI Query Error]\n{traceback.format_exc()}")
                sys.exit(1)
            return

        sql = sys.argv[1]
        if sql.upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE", "FROM", "JOIN")):
            try:
                parse_sql_objects(sql)
            except Exception as exc:
                print(f"Error parsing SQL: {exc}")
                log_error_to_file(f"[CLI Parse Error]\n{traceback.format_exc()}")
                sys.exit(1)
        else:
            try:
                run_query(sql)
            except Exception as exc:
                print(f"Error executing query: {exc}")
                log_error_to_file(f"[CLI Query Error]\n{traceback.format_exc()}")
                sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # 예기치 않은 에러 발생 시 화면에 출력하고 로그 파일로 저장
        error_msg = traceback.format_exc()
        print(f"\n[FATAL ERROR]\n{error_msg}")
        log_error_to_file(error_msg)
        print("Error details have been saved to 'oracle_parser_error.log'.")
        sys.exit(1)