"""
erd_engine.py — Standalone SQL analyzer + Logical ERD inference engine.

This module is pure-Python and has no Flask / web dependency. It can be
imported by other tools that want to:
  - Extract referenced tables / functions / procedures from raw SQL
  - Infer logical relationships (JOIN candidates with PK/FK heuristics)
  - Generate Mermaid `erDiagram` text from inferred relationships
  - Aggregate join patterns across MySQL performance_schema digests

Optional dependency:
  - sqlparse (improves table extraction precision)

Required for some helpers:
  - pymysql (only for collect_digest_join_pairs and fetch_erd_metadata, which
    take an already-open pymysql connection — no direct connection here)
"""

import re

try:
    import sqlparse
    from sqlparse.sql import IdentifierList, Identifier, Parenthesis
    SQLPARSE_AVAILABLE = True
except ImportError:
    SQLPARSE_AVAILABLE = False


# ── SQL Parsing Helpers (general purpose) ────────────────────────────────

def _extract_cte_names(sql: str) -> set:
    """Return CTE alias names from a WITH clause by tracking parenthesis depth."""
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
    """Extract (database, table) pairs from an sqlparse identifier token."""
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
                if real_name.upper() not in cte_names:
                    owner = token.get_parent_name()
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
                temp_idx = idx
                while True:
                    next_res = token.token_next(temp_idx, skip_ws=True, skip_cm=True)
                    if not next_res:
                        break

                    if isinstance(next_res, tuple):
                        temp_idx, next_tok = next_res
                    else:
                        temp_idx = next_res
                        next_tok = token.tokens[temp_idx] if temp_idx < len(token.tokens) else None

                    if next_tok is None:
                        break

                    if next_tok.ttype in (sqlparse.tokens.Keyword, sqlparse.tokens.Keyword.DML):
                        break
                    if isinstance(next_tok, (Identifier, IdentifierList)) or next_tok.is_group:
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


def extract_table_objects(sql: str) -> set:
    """Extract table objects from SQL using sqlparse (with regex fallback).

    Returns a set of (schema_or_None, table_name) tuples. CTE alias names
    declared in WITH are excluded.
    """
    objects: set = set()
    sql_clean = re.sub(r'--.*', '', sql)
    sql_clean = re.sub(r'/\*.*?\*/', '', sql_clean, flags=re.DOTALL)

    cte_names = _extract_cte_names(sql_clean)

    if SQLPARSE_AVAILABLE:
        try:
            parsed = sqlparse.parse(sql_clean)
            for statement in parsed:
                objects.update(_extract_from_token(statement, cte_names))
        except Exception:
            pass

    # Regex-based extraction (always run to complement sqlparse results)
    table_pattern = re.compile(
        r'\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\b\s+([^;()]+?)(?=\s+(?:WHERE|GROUP|ORDER|LIMIT|HAVING|UNION|SELECT|SET|VALUES|ON)\b|\)|;|$)',
        re.IGNORECASE | re.DOTALL
    )
    raw_matches = table_pattern.findall(sql_clean)
    skip_keywords = {'select', 'where', 'and', 'or', 'on', 'set', 'values', 'null', 'not',
                     'in', 'dual', 'as', 'group', 'order', 'limit', 'having', 'union',
                     'distinct', 'inner', 'left', 'right', 'cross', 'full', 'join'}

    for match_str in raw_matches:
        for part in match_str.split(','):
            table_match = re.search(r'[`"\[]?([\w.]+)[`"\]]?', part.strip())
            if table_match:
                t_name = table_match.group(1).strip('`"[]')
                if t_name.lower() not in skip_keywords and t_name.upper() not in cte_names:
                    if '.' in t_name:
                        parts = t_name.split('.', 1)
                        objects.add((parts[0], parts[1]))
                    else:
                        objects.add((None, t_name))
    return objects


# MySQL built-in functions — used to filter out non-user-defined function references
_MYSQL_BUILTIN_FUNCS = {
    "abs", "acos", "adddate", "addtime", "aes_decrypt", "aes_encrypt", "any_value", "ascii", "asin",
    "atan", "atan2", "avg", "benchmark", "bin", "bin_to_uuid", "binary", "bit_and", "bit_count",
    "bit_length", "bit_or", "bit_xor", "cast", "ceil", "ceiling", "char", "char_length",
    "character_length", "charset", "coalesce", "coercibility", "collation", "compress", "concat",
    "concat_ws", "connection_id", "conv", "convert", "convert_tz", "cos", "cot", "count", "crc32",
    "cume_dist", "curdate", "current_date", "current_time", "current_timestamp", "current_user",
    "curtime", "database", "date", "date_add", "date_format", "date_sub", "datediff", "day",
    "dayname", "dayofmonth", "dayofweek", "dayofyear", "decode", "default", "degrees", "dense_rank",
    "des_decrypt", "des_encrypt", "elt", "encrypt", "exp", "export_set", "extract", "extractvalue",
    "field", "find_in_set", "first_value", "floor", "format", "format_bytes", "format_pico_time",
    "found_rows", "from_base64", "from_days", "from_unixtime", "geomfromtext", "get_format",
    "get_lock", "greatest", "group_concat", "grouping", "gtid_subset", "gtid_subtract", "hex",
    "hour", "if", "ifnull", "in", "inet_aton", "inet_noc", "inet6_aton", "inet6_ntoa", "insert",
    "instr", "interval", "is_free_lock", "is_ipv4", "is_ipv4_compat", "is_ipv4_mapped", "is_ipv6",
    "is_used_lock", "isnull", "json_array", "json_array_append", "json_array_insert",
    "json_contains", "json_contains_path", "json_depth", "json_extract", "json_insert",
    "json_keys", "json_length", "json_merge", "json_merge_patch", "json_merge_preserve",
    "json_object", "json_overlaps", "json_pretty", "json_quote", "json_remove", "json_replace",
    "json_schema_valid", "json_schema_validation_report", "json_search", "json_storage_free",
    "json_storage_size", "json_table", "json_type", "json_unquote", "json_valid", "json_value",
    "lag", "last_day", "last_insert_id", "last_value", "lcase", "lead", "least", "left", "length",
    "lengthb", "linefromtext", "ln", "load_file", "local", "locale", "localtime", "localtimestamp",
    "locate", "log", "log10", "log2", "lower", "lpad", "ltrim", "make_envelope", "makedate",
    "maketime", "master_pos_wait", "max", "md5", "mlinefromtext", "microsecond", "mid", "min",
    "minute", "mod", "month", "monthname", "mpointfromtext", "mpolyfromtext",
    "multilinestringfromtext", "multipointfromtext", "multipolygonfromtext", "name_const", "now",
    "nth_value", "ntile", "nullif", "oct", "octet_length", "old_password", "ord", "over",
    "polygonfromtext", "password", "percent_rank", "period_add", "period_diff", "pi",
    "pointfromtext", "polyfromtext", "position", "pow", "power", "ps_current_thread_id",
    "ps_thread_id", "quarter", "quote", "radians", "rand", "random_bytes", "rank", "regexp_like",
    "regexp_instr", "regexp_replace", "regexp_substr", "release_all_locks", "release_lock",
    "repeat", "replace", "reverse", "right", "round", "row_count", "row_number", "rpad", "rtrim",
    "schema", "sec_to_time", "second", "session_user", "sha", "sha1", "sha2", "sign", "sin",
    "sleep", "soundex", "space", "split", "sqrt", "std", "stddev", "stddev_pop", "stddev_samp",
    "str_to_date", "strcmp", "subdate", "substr", "substring", "substring_index", "subtime",
    "sum", "sysdate", "system_user", "tan", "time", "time_format", "time_to_sec", "timediff",
    "timestamp", "timestampadd", "timestampdiff", "to_base64", "to_days", "to_seconds", "trim",
    "truncate", "ucase", "uncompress", "uncompressed_length", "unhex", "unix_timestamp",
    "updatexml", "upper", "user", "utc_date", "utc_time", "utc_timestamp", "uuid", "uuid_short",
    "uuid_to_bin", "validate_password_strength", "value", "values", "var_pop", "var_samp",
    "variance", "version", "week", "weekday", "weekofyear", "weight_string", "year", "yearweek"
}


def extract_function_objects(sql: str) -> set:
    """Extract candidate user-defined functions and procedures from SQL using regex.

    Returns a set of (name, kind) where kind is 'function' or 'procedure'.
    Built-in MySQL functions are excluded.
    """
    sql_clean = re.sub(r'--.*', '', sql)
    sql_clean = re.sub(r'/\*.*?\*/', '', sql_clean, flags=re.DOTALL)

    func_pattern = re.compile(r'\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(', re.IGNORECASE)
    matches = func_pattern.findall(sql_clean)

    proc_pattern = re.compile(r'\b(?:CALL|EXECUTE|EXEC)\s+([a-zA-Z_][a-zA-Z0-9_]*)\b', re.IGNORECASE)
    proc_matches = proc_pattern.findall(sql_clean)

    candidates = set()
    for m in matches:
        if m.lower() not in _MYSQL_BUILTIN_FUNCS:
            candidates.add((m, "function"))

    for pm in proc_matches:
        if pm.lower() not in _MYSQL_BUILTIN_FUNCS:
            candidates.add((pm, "procedure"))

    return candidates


# ── Logical ERD: JOIN condition extraction & scoring ─────────────────────

_ERD_SKIP_KEYWORDS = {
    'select', 'where', 'group', 'order', 'limit', 'having', 'union', 'on',
    'using', 'inner', 'left', 'right', 'cross', 'full', 'outer', 'join',
    'set', 'values', 'lateral', 'natural', 'straight_join', 'as', 'dual',
    'and', 'or', 'not', 'in', 'is', 'null', 'true', 'false', 'distinct',
    'all', 'with', 'recursive', 'returning'
}


def _build_alias_map(sql_clean: str) -> dict:
    """Build alias/table -> (schema, real_table) mapping from FROM/JOIN clauses.

    Handles both ANSI JOIN syntax and legacy comma-separated FROM lists.
    """
    alias_map = {}

    def _add(schema, table, alias):
        if not table or table.lower() in _ERD_SKIP_KEYWORDS:
            return
        alias_map[table.lower()] = (schema, table)
        if alias and alias.lower() not in _ERD_SKIP_KEYWORDS:
            alias_map[alias.lower()] = (schema, table)

    # 1) ANSI JOIN / UPDATE / INTO — single-table-after-keyword pattern
    join_pattern = re.compile(
        r'\b(?:JOIN|UPDATE|INTO)\s+'
        r'(?:`?(\w+)`?\.)?'
        r'`?(\w+)`?'
        r'(?:\s+(?:AS\s+)?`?(\w+)`?)?',
        re.IGNORECASE
    )
    for m in join_pattern.finditer(sql_clean):
        _add(m.group(1), m.group(2), m.group(3))

    # 2) FROM block — supports comma-list legacy syntax (e.g. "FROM a, b")
    from_block_pattern = re.compile(
        r'\bFROM\s+(.+?)'
        r'(?=\b(?:WHERE|GROUP|ORDER|HAVING|LIMIT|UNION|JOIN|INNER|LEFT|RIGHT|CROSS|FULL|OUTER|RETURNING|ON|USING)\b|;|$)',
        re.IGNORECASE | re.DOTALL
    )
    table_entry = re.compile(
        r'^\s*(?:`?(\w+)`?\.)?`?(\w+)`?(?:\s+(?:AS\s+)?`?(\w+)`?)?\s*$',
        re.IGNORECASE
    )
    for m in from_block_pattern.finditer(sql_clean):
        block = m.group(1)
        # Top-level comma split (skip commas inside parentheses)
        parts = []
        depth = 0
        buf = []
        for ch in block:
            if ch == '(':
                depth += 1
                buf.append(ch)
            elif ch == ')':
                depth -= 1
                buf.append(ch)
            elif ch == ',' and depth == 0:
                parts.append(''.join(buf))
                buf = []
            else:
                buf.append(ch)
        if buf:
            parts.append(''.join(buf))

        for part in parts:
            part = part.strip()
            if not part or part.startswith('('):  # skip subqueries
                continue
            m2 = table_entry.match(part)
            if not m2:
                continue
            _add(m2.group(1), m2.group(2), m2.group(3))

    return alias_map


def _normalize_sql_for_parse(sql: str) -> str:
    """Normalize SQL text so the regex-based parser handles both user-written SQL
    and MySQL digest text consistently.

    Steps:
      1. Strip line and block comments.
      2. Remove backticks around identifiers (MySQL quoting).
      3. Collapse whitespace around dots between identifier tokens
         (digest text emits ``a` . `b``  -> we want ``a.b``).
    """
    s = re.sub(r'--.*', '', sql)
    s = re.sub(r'/\*.*?\*/', '', s, flags=re.DOTALL)
    s = s.replace('`', '')
    s = re.sub(r'(\w)\s*\.\s*(\w)', r'\1.\2', s)
    return s


def extract_join_conditions(sql: str) -> list:
    """Extract list of dicts describing column-to-column join conditions.

    Each entry: {a_schema, a_table, a_col, b_schema, b_table, b_col, op}
    Resolves aliases back to real table names.
    """
    sql_clean = _normalize_sql_for_parse(sql)

    alias_map = _build_alias_map(sql_clean)
    if not alias_map:
        return []

    pair_pattern = re.compile(
        r'([A-Za-z_][\w]*)\.([A-Za-z_][\w]*)\s*'
        r'(=|>=|<=|<>|!=|>|<)\s*'
        r'([A-Za-z_][\w]*)\.([A-Za-z_][\w]*)'
    )

    pairs = []
    seen = set()
    for m in pair_pattern.finditer(sql_clean):
        a_ref, a_col, op, b_ref, b_col = m.groups()
        a_resolved = alias_map.get(a_ref.lower())
        b_resolved = alias_map.get(b_ref.lower())
        if not a_resolved or not b_resolved:
            continue
        if a_resolved == b_resolved and a_col.lower() == b_col.lower():
            continue

        key = frozenset([
            (a_resolved[0], a_resolved[1].lower(), a_col.lower()),
            (b_resolved[0], b_resolved[1].lower(), b_col.lower()),
        ])
        if key in seen:
            continue
        seen.add(key)

        pairs.append({
            'a_schema': a_resolved[0],
            'a_table': a_resolved[1],
            'a_col': a_col,
            'b_schema': b_resolved[0],
            'b_table': b_resolved[1],
            'b_col': b_col,
            'op': op,
        })
    return pairs


def fetch_erd_metadata(conn, default_schema, table_keys):
    """Fetch column/index metadata for the given (schema, table) set.

    For each column we distinguish:
      - is_pk_solo:      standalone single-column PRIMARY KEY
      - is_pk_part:      part of a multi-column PRIMARY KEY (composite PK)
      - is_unique_solo:  standalone single-column UNIQUE index (non-PK)
      - is_unique_part:  part of a multi-column UNIQUE index (non-PK)
      - is_indexed:      any index participation

    This separation prevents composite-PK columns from being misread as
    standalone PKs (which would falsely flag relationships as 1:1).

    `conn` is any DB-API 2.0 connection (e.g. pymysql) with INFORMATION_SCHEMA access.

    Returns: dict {(schema_lower, table_lower): {col_lower: {...}}}
    """
    meta = {}
    for s, t in table_keys:
        eff_schema = s if s else default_schema
        if not eff_schema or not t:
            continue
        cols = {}
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COLUMN_NAME, DATA_TYPE
                    FROM INFORMATION_SCHEMA.COLUMNS
                    WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s
                    """,
                    (eff_schema, t),
                )
                for col_name, dt in cur.fetchall():
                    cl = col_name.lower()
                    cols[cl] = {
                        'type': (dt or '').lower(),
                        'is_pk_solo': False,
                        'is_pk_part': False,
                        'is_unique_solo': False,
                        'is_unique_part': False,
                        'is_indexed': False,
                    }

                cur.execute(
                    """
                    SELECT INDEX_NAME, COLUMN_NAME, NON_UNIQUE, SEQ_IN_INDEX
                    FROM INFORMATION_SCHEMA.STATISTICS
                    WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s
                    ORDER BY INDEX_NAME, SEQ_IN_INDEX
                    """,
                    (eff_schema, t),
                )
                idx_groups = {}
                for idx_name, col_name, non_unique, seq in cur.fetchall():
                    idx_groups.setdefault(idx_name, []).append(
                        (col_name.lower(), int(seq), int(non_unique))
                    )

                for idx_name, entries in idx_groups.items():
                    n_cols = len(entries)
                    is_unique_idx = entries[0][2] == 0
                    is_primary = (idx_name or '').upper() == 'PRIMARY'

                    for col_lower, _seq, _nu in entries:
                        if col_lower not in cols:
                            continue
                        cols[col_lower]['is_indexed'] = True

                        if is_primary:
                            if n_cols == 1:
                                cols[col_lower]['is_pk_solo'] = True
                            else:
                                cols[col_lower]['is_pk_part'] = True
                        elif is_unique_idx:
                            if n_cols == 1:
                                cols[col_lower]['is_unique_solo'] = True
                            else:
                                cols[col_lower]['is_unique_part'] = True
        except Exception:
            pass
        meta[(eff_schema.lower(), t.lower())] = cols
    return meta


def _erd_lookup_col(meta, default_schema, schema, table, col):
    eff = (schema if schema else default_schema) or ''
    return meta.get((eff.lower(), table.lower()), {}).get(col.lower(), {})


def score_relationship(pair, meta, default_schema):
    """Score a single JOIN pair and determine relationship type.

    Distinguishes standalone PK/UK (column is uniquely identifying on its own)
    from composite PK/UK parts (the column alone is NOT unique — typical of
    junction tables). This prevents composite-PK columns from being misread as
    standalone PKs and inflating the score / mislabeling 1:1.

    Returns dict: {score, rel_type, parent_table, parent_col, child_table,
                   child_col, op, frequency, reasons}
    """
    a_meta = _erd_lookup_col(meta, default_schema, pair['a_schema'], pair['a_table'], pair['a_col'])
    b_meta = _erd_lookup_col(meta, default_schema, pair['b_schema'], pair['b_table'], pair['b_col'])

    score = 0
    reasons = []

    def _classify(side_meta):
        if side_meta.get('is_pk_solo'):
            return 'solo', 40, "is PK"
        if side_meta.get('is_unique_solo'):
            return 'solo', 25, "is UNIQUE"
        if side_meta.get('is_pk_part'):
            return 'composite', 15, "is part of composite PK"
        if side_meta.get('is_unique_part'):
            return 'composite', 10, "is part of composite UNIQUE"
        return None, 0, None

    a_role, a_pts, a_label = _classify(a_meta)
    b_role, b_pts, b_label = _classify(b_meta)

    if a_role:
        score += a_pts
        reasons.append(f"{pair['a_table']}.{pair['a_col']} {a_label} (+{a_pts})")
    if b_role:
        score += b_pts
        reasons.append(f"{pair['b_table']}.{pair['b_col']} {b_label} (+{b_pts})")

    a_type = a_meta.get('type')
    b_type = b_meta.get('type')
    if a_type and b_type and a_type == b_type:
        score += 15
        reasons.append(f"Type match ({a_type}) (+15)")

    suffixes = ('_id', '_no', '_cd', '_seq', '_key')
    col_a_l, col_b_l = pair['a_col'].lower(), pair['b_col'].lower()
    if col_a_l.endswith(suffixes) or col_b_l.endswith(suffixes):
        score += 10
        reasons.append("FK-like suffix (_id/_no/_cd/_seq/_key) (+10)")

    tbl_a, tbl_b = pair['a_table'].lower(), pair['b_table'].lower()
    a_sing = tbl_a.rstrip('s')
    b_sing = tbl_b.rstrip('s')
    if (tbl_a and (tbl_a in col_b_l or (a_sing and a_sing in col_b_l))) or \
       (tbl_b and (tbl_b in col_a_l or (b_sing and b_sing in col_a_l))):
        score += 10
        reasons.append("Column name contains other table name (+10)")

    if pair['op'] != '=':
        score = int(score * 0.3)
        reasons.append(f"Non-equality operator '{pair['op']}' (x0.3)")

    # Frequency weight (Digest mode): boost relationships seen in many production queries.
    # +min(15, ln(freq+1) * 3): freq=10 -> +7, freq=100 -> +13, freq=1000 -> +15(cap)
    frequency = int(pair.get('frequency') or 0)
    if frequency > 1:
        import math
        bonus = min(15, int(round(math.log(frequency + 1) * 3)))
        if bonus > 0:
            score += bonus
            reasons.append(f"Frequency {frequency:,} occurrences (+{bonus})")

    if score > 100:
        score = 100

    a_uniq_alone = a_role == 'solo'
    b_uniq_alone = b_role == 'solo'

    if a_uniq_alone and b_uniq_alone:
        rel_type = '1:1'
        parent_table, parent_col = pair['a_table'], pair['a_col']
        child_table, child_col = pair['b_table'], pair['b_col']
    elif a_uniq_alone and not b_uniq_alone:
        rel_type = '1:N'
        parent_table, parent_col = pair['a_table'], pair['a_col']
        child_table, child_col = pair['b_table'], pair['b_col']
    elif b_uniq_alone and not a_uniq_alone:
        rel_type = '1:N'
        parent_table, parent_col = pair['b_table'], pair['b_col']
        child_table, child_col = pair['a_table'], pair['a_col']
    else:
        a_comp = a_role == 'composite'
        b_comp = b_role == 'composite'
        if a_comp and not b_comp:
            rel_type = '1:N'
            parent_table, parent_col = pair['b_table'], pair['b_col']
            child_table, child_col = pair['a_table'], pair['a_col']
        elif b_comp and not a_comp:
            rel_type = '1:N'
            parent_table, parent_col = pair['a_table'], pair['a_col']
            child_table, child_col = pair['b_table'], pair['b_col']
        else:
            rel_type = 'N:M?'
            parent_table, parent_col = pair['a_table'], pair['a_col']
            child_table, child_col = pair['b_table'], pair['b_col']

    return {
        'score': score,
        'rel_type': rel_type,
        'parent_table': parent_table,
        'parent_col': parent_col,
        'child_table': child_table,
        'child_col': child_col,
        'op': pair['op'],
        'frequency': frequency,
        'reasons': reasons,
    }


def collect_digest_join_pairs(conn, schema_name, top_n=100, min_count=1):
    """Pull top-N digests from performance_schema and aggregate join pairs by frequency.

    Returns:
        (pairs_list, stats_dict)
        pairs_list: same shape as extract_join_conditions() entries, plus 'frequency' key
        stats_dict: {digests_scanned, digests_with_joins, schema_filtered, total_count_star}

    Raises RuntimeError with a friendly Korean guide message when perf_schema is
    inaccessible.
    """
    rows = []
    try:
        with conn.cursor() as cur:
            sql = (
                "SELECT DIGEST_TEXT, COUNT_STAR, SCHEMA_NAME "
                "FROM performance_schema.events_statements_summary_by_digest "
                "WHERE DIGEST_TEXT IS NOT NULL "
                "AND COUNT_STAR >= %s "
                "ORDER BY COUNT_STAR DESC "
                "LIMIT %s"
            )
            cur.execute(sql, (int(min_count), int(top_n)))
            rows = cur.fetchall()
    except Exception as e:
        msg = str(e)
        raise RuntimeError(
            "performance_schema.events_statements_summary_by_digest 접근 실패: "
            f"{msg}\n\n해결 가이드:\n"
            "  1. GRANT SELECT ON performance_schema.* TO '<user>'@'<host>';\n"
            "  2. performance_schema 활성 여부 확인: SHOW VARIABLES LIKE 'performance_schema';\n"
            "  3. statements_digest 소비자 활성 여부 확인: "
            "SELECT * FROM performance_schema.setup_consumers WHERE NAME LIKE '%statements_digest%';"
        )

    pair_freq = {}
    digests_with_joins = 0
    total_count_star = 0
    schema_filtered = 0

    for row in rows:
        digest_text, count_star, row_schema = row[0], int(row[1] or 0), row[2]
        total_count_star += count_star

        if schema_name and row_schema and row_schema != schema_name:
            schema_filtered += 1
            continue

        try:
            local_pairs = extract_join_conditions(digest_text or "")
        except Exception:
            continue
        if not local_pairs:
            continue
        digests_with_joins += 1

        for p in local_pairs:
            key = frozenset([
                ((p['a_schema'] or '').lower(), p['a_table'].lower(), p['a_col'].lower()),
                ((p['b_schema'] or '').lower(), p['b_table'].lower(), p['b_col'].lower()),
            ])
            if key in pair_freq:
                pair_freq[key]['frequency'] += count_star
                pair_freq[key]['digest_occurrences'] += 1
            else:
                pair_freq[key] = {
                    **p,
                    'frequency': count_star,
                    'digest_occurrences': 1,
                }

    stats = {
        'digests_scanned': len(rows),
        'digests_with_joins': digests_with_joins,
        'schema_filtered': schema_filtered,
        'total_count_star': total_count_star,
    }
    return list(pair_freq.values()), stats


def _detect_csv_columns(headers, sample_rows):
    """Auto-detect which CSV columns hold the SQL text and the execution count.

    Looks at common aliases first; for SQL it also verifies the column actually
    contains SQL-like text (so the SHA hash 'Fingerprint' column isn't picked
    over the real 'SQL Pattern' column).

    Returns (sql_col_idx, count_col_idx). Either may be None.
    """
    def _norm(s):
        return re.sub(r'\W+', '_', (s or '').lower().strip()).strip('_')

    norm_headers = [_norm(h) for h in headers]

    sql_aliases = [
        'sql_pattern', 'sql_text', 'sql', 'statement', 'query',
        'digest_text', 'sql_query', 'fingerprint',
        '쿼리', '쿼리문', 'sql패턴'
    ]
    count_aliases = [
        'exec_count', 'count_star', 'execution_count', 'executions',
        'calls', 'count', 'cnt',
        '실행_횟수', '실행횟수', '호출_횟수'
    ]

    sql_keywords_re = re.compile(
        r'\b(SELECT|INSERT|UPDATE|DELETE|MERGE|WITH|REPLACE|CALL)\b',
        re.IGNORECASE
    )

    def _looks_like_sql(values):
        """True if any sample value in the column looks like SQL text."""
        for v in values:
            if not v:
                continue
            if sql_keywords_re.search(str(v)):
                return True
        return False

    # SQL column — prefer named matches that actually contain SQL text
    sql_col_idx = None
    for alias in sql_aliases:
        if alias in norm_headers:
            idx = norm_headers.index(alias)
            samples = [row[idx] for row in sample_rows if idx < len(row)]
            if _looks_like_sql(samples):
                sql_col_idx = idx
                break
    # Fallback: scan every column for SQL-shaped content
    if sql_col_idx is None:
        for i in range(len(headers)):
            samples = [row[i] for row in sample_rows if i < len(row)]
            if _looks_like_sql(samples):
                sql_col_idx = i
                break

    # Count column — best-effort, no content validation required
    count_col_idx = None
    for alias in count_aliases:
        if alias in norm_headers:
            count_col_idx = norm_headers.index(alias)
            break

    return sql_col_idx, count_col_idx


def collect_csv_join_pairs(csv_text, default_count=1):
    """Parse a slow-query / TOP-SQL CSV export and aggregate JOIN pairs.

    Auto-detects the SQL text column ('SQL Pattern', 'Query', 'Statement',
    'Fingerprint', etc.) and the execution count column ('Exec Count',
    'COUNT_STAR', 'Calls', etc.). Each pair's frequency is the sum of the
    exec counts across all CSV rows that contained that pair.

    Args:
        csv_text: Raw CSV content (string). UTF-8 with optional BOM handled.
        default_count: Used when no exec-count column is detected. Default 1.

    Returns:
        (pairs_list, stats_dict)  — same shape as collect_digest_join_pairs.
        stats_dict carries the keys used by the UI:
            digests_scanned, digests_with_joins, schema_filtered,
            total_count_star, sql_column, count_column

    Raises:
        ValueError when the CSV cannot be parsed or no SQL column is found.
    """
    import csv
    import io

    if not csv_text or not csv_text.strip():
        raise ValueError("CSV 내용이 비어 있습니다.")

    # Strip UTF-8 BOM if present
    if csv_text.startswith('﻿'):
        csv_text = csv_text[1:]

    try:
        # Sniff dialect (delimiter, quote) to handle semicolon-separated files too
        sample = csv_text[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=',;\t|')
        except csv.Error:
            dialect = csv.get_dialect('excel')
        reader = csv.reader(io.StringIO(csv_text), dialect)
        rows = list(reader)
    except Exception as e:
        raise ValueError(f"CSV 파싱 실패: {e}")

    if len(rows) < 2:
        raise ValueError("CSV에 헤더와 최소 1개 이상의 데이터 행이 필요합니다.")

    headers = rows[0]
    data_rows = rows[1:]
    sample_rows = data_rows[:5]  # peek at first 5 rows for column detection

    sql_col_idx, count_col_idx = _detect_csv_columns(headers, sample_rows)

    if sql_col_idx is None:
        raise ValueError(
            "SQL 컬럼을 찾을 수 없습니다. CSV 헤더에 'SQL Pattern', 'Query', "
            "'Statement', 'Fingerprint' 등 SQL 텍스트를 담은 컬럼이 있어야 합니다.\n"
            f"감지된 헤더: {headers}"
        )

    pair_freq = {}
    rows_scanned = 0
    rows_with_joins = 0
    total_count_star = 0

    for data_row in data_rows:
        if sql_col_idx >= len(data_row):
            continue
        sql_text = data_row[sql_col_idx]
        if not sql_text or not sql_text.strip():
            continue

        rows_scanned += 1

        # Exec count for this row
        cnt = default_count
        if count_col_idx is not None and count_col_idx < len(data_row):
            raw = (data_row[count_col_idx] or '').strip().replace(',', '')
            if raw:
                try:
                    cnt = max(0, int(float(raw)))
                except (ValueError, TypeError):
                    cnt = default_count
        total_count_star += cnt

        try:
            pairs = extract_join_conditions(sql_text)
        except Exception:
            continue
        if not pairs:
            continue
        rows_with_joins += 1

        for p in pairs:
            key = frozenset([
                ((p['a_schema'] or '').lower(), p['a_table'].lower(), p['a_col'].lower()),
                ((p['b_schema'] or '').lower(), p['b_table'].lower(), p['b_col'].lower()),
            ])
            if key in pair_freq:
                pair_freq[key]['frequency'] += cnt
                pair_freq[key]['digest_occurrences'] += 1
            else:
                pair_freq[key] = {
                    **p,
                    'frequency': cnt,
                    'digest_occurrences': 1,
                }

    stats = {
        'digests_scanned': rows_scanned,         # reuse digest naming for UI compatibility
        'digests_with_joins': rows_with_joins,
        'schema_filtered': 0,
        'total_count_star': total_count_star,
        'sql_column': headers[sql_col_idx] if sql_col_idx < len(headers) else None,
        'count_column': headers[count_col_idx] if (count_col_idx is not None and count_col_idx < len(headers)) else None,
    }
    return list(pair_freq.values()), stats


def _mermaid_id(name: str) -> str:
    """Sanitize a table name into a Mermaid-safe entity id."""
    safe = re.sub(r'[^A-Za-z0-9_]', '_', name or '')
    if not safe:
        safe = 'T'
    if safe[0].isdigit():
        safe = 'T_' + safe
    return safe.upper()


def _get_table_cols_from_meta(meta, default_schema, table_name):
    """Look up column info for a table from the meta dict produced by
    fetch_erd_metadata. Tries (default_schema, table) first, then any schema.
    """
    if not meta:
        return {}
    t_lower = (table_name or '').lower()
    if not t_lower:
        return {}
    # Exact match with default schema
    key = ((default_schema or '').lower(), t_lower)
    if key in meta:
        return meta[key]
    # Any schema with this table name
    for (s, t), cols in meta.items():
        if t == t_lower:
            return cols
    return {}


def _sanitize_mermaid_type(raw_type: str) -> str:
    """Make a column type safe for Mermaid attribute syntax."""
    s = re.sub(r'\s+', '_', (raw_type or '').strip())
    s = re.sub(r'[^A-Za-z0-9_]', '', s)
    return s or 'unknown'


def _sanitize_mermaid_name(name: str) -> str:
    """Make an attribute name safe for Mermaid (must start with letter)."""
    s = re.sub(r'[^A-Za-z0-9_]', '_', name or '')
    if not s:
        s = 'col'
    if not s[0].isalpha():
        s = 'c_' + s
    return s


def build_erd_mermaid(relationships, all_tables, threshold=60,
                     meta=None, default_schema='', show_attributes=True) -> str:
    """Build a Mermaid erDiagram from scored relationships.

    Args:
        relationships: list of scored relationship dicts
        all_tables:    list of table names to potentially include
        threshold:     minimum score for an edge to qualify
        meta:          (optional) metadata dict from fetch_erd_metadata. When
                       provided AND show_attributes=True, each entity body
                       renders its columns with PK/FK/UK markers.
        default_schema: schema to try when looking up table columns
        show_attributes: if False, render minimal entities (no column lists)
    """
    lines = ['erDiagram']
    filtered = [r for r in relationships if r['score'] >= threshold]

    # Dedup edges by column-pair signature
    dedup = []
    seen_keys = set()
    for r in filtered:
        key = frozenset([
            (r['parent_table'].lower(), r['parent_col'].lower()),
            (r['child_table'].lower(), r['child_col'].lower()),
        ])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        dedup.append(r)

    # FK column tracking: any child-side column in a qualifying relationship
    fk_columns_by_table = {}  # table_lower -> set(col_lower)
    for r in dedup:
        fk_columns_by_table.setdefault(r['child_table'].lower(), set()).add(
            r['child_col'].lower())

    # The set of tables that need an entity body in the diagram. Includes
    # standalone tables AND tables involved in relationships, so attribute
    # blocks can render for every box.
    bodies_for = set()
    for t in (all_tables or []):
        if t:
            bodies_for.add(t)
    for r in dedup:
        bodies_for.add(r['parent_table'])
        bodies_for.add(r['child_table'])

    # Map of mermaid_id -> canonical (cased) name to avoid duplicate blocks
    rendered = {}
    for t in sorted(bodies_for, key=str.lower):
        mid = _mermaid_id(t)
        if mid in rendered:
            continue
        rendered[mid] = t

    # Render entity bodies (with attributes when meta + show_attributes)
    for mid, t in rendered.items():
        cols = _get_table_cols_from_meta(meta, default_schema, t) if (meta and show_attributes) else {}
        if cols:
            lines.append(f'    {mid} {{')
            # Sort columns: PK first, then UK, then FK, then by name
            def col_sort_key(item):
                name, info = item
                is_pk = info.get('is_pk_solo') or info.get('is_pk_part')
                is_uk = info.get('is_unique_solo') or info.get('is_unique_part')
                is_fk = name.lower() in fk_columns_by_table.get(t.lower(), set())
                return (0 if is_pk else (1 if is_uk else (2 if is_fk else 3)), name.lower())
            for col_name, info in sorted(cols.items(), key=col_sort_key):
                markers = []
                is_pk = info.get('is_pk_solo') or info.get('is_pk_part')
                is_uk_only = (info.get('is_unique_solo') or info.get('is_unique_part')) and not is_pk
                is_fk = col_name.lower() in fk_columns_by_table.get(t.lower(), set())
                if is_pk:
                    markers.append('PK')
                if is_fk:
                    markers.append('FK')
                elif is_uk_only:
                    markers.append('UK')

                col_type = _sanitize_mermaid_type(info.get('type'))
                col_safe = _sanitize_mermaid_name(col_name)
                marker_str = (' ' + ','.join(markers)) if markers else ''
                lines.append(f'        {col_type} {col_safe}{marker_str}')
            lines.append(f'    }}')
        else:
            # Minimal entity body so the table still appears as a box even
            # without metadata. Using a valid attribute name (no leading _).
            lines.append(f'    {mid} {{')
            lines.append(f'        unknown id')
            lines.append(f'    }}')

    # Render relationship edges
    for r in dedup:
        pid = _mermaid_id(r['parent_table'])
        cid = _mermaid_id(r['child_table'])
        if r['rel_type'] == '1:1':
            arrow = '||--||'
        elif r['rel_type'] == '1:N':
            arrow = '||--o{'
        else:
            arrow = '}o--o{'
        # Cleaner label — same column on both sides is the common case
        if r['parent_col'].lower() == r['child_col'].lower():
            label_raw = f"{r['parent_col']} s{r['score']}"
        else:
            label_raw = f"{r['parent_col']} to {r['child_col']} s{r['score']}"
        label = re.sub(r'[^A-Za-z0-9_ ]', '_', label_raw)
        lines.append(f'    {pid} {arrow} {cid} : "{label}"')

    return '\n'.join(lines)
