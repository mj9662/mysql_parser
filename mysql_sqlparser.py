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
        self.conn = pymysql.connect(
            host=cfg.host,
            port=cfg.port,
            user=cfg.user,
            password=cfg.password,
            database=cfg.database,
            charset='utf8mb4',
            cursorclass=pymysql.cursors.Cursor,
            connect_timeout=5
        )
        self.active_cfg = cfg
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


session_state = ConnectionState()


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
            connect_timeout=3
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
          <div class="form-group">
            <label for="ai-provider">AI Provider</label>
            <select id="ai-provider">
              <option value="gemini" selected>Google Gemini</option>
            </select>
          </div>
          <div class="form-group">
            <label for="ai-model">Model Name</label>
            <select id="ai-model">
              <option value="gemini-1.5-flash" selected>gemini-1.5-flash</option>
              <option value="gemini-1.5-pro">gemini-1.5-pro</option>
            </select>
          </div>
          <div class="form-group">
            <label for="ai-key">API Key</label>
            <input type="password" id="ai-key" placeholder="Enter API Key...">
          </div>
          <div class="form-group">
            <label for="ai-instruction">System Instruction (Tuning Guide)</label>
            <textarea id="ai-instruction" rows="8" style="font-size: 11px;" placeholder="AI에게 특별한 분석 지침을 전달하세요..."></textarea>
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
              <button type="button" id="btn-run" class="btn-primary" style="background-color: var(--success);">Run SQL</button>
              <button type="button" id="btn-explain" class="btn-secondary">Explain</button>
              <button type="button" id="btn-explain-analyze" class="btn-secondary">Explain Analyze</button>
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
        binds: activeBinds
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
    }

    function clearExecuting() {
      isRunning = false;
      btnCancel.style.display = 'none';
      btnRun.disabled = false;
      btnExplain.disabled = false;
      btnExplainAnalyze.disabled = false;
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

    btnSession.addEventListener('click', () => {
      doApiCall('/api/sessions', getPayload(), 'session-container', 'tab-session');
    });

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

    btnClear.addEventListener('click', () => {
      sqlInput.value = '';
      activeBinds = {};
      renderBindInputs([]);
      document.getElementById('parse-container').innerHTML = '<div class="no-result">No parsed SQL results yet. Click "Parse SQL".</div>';
      document.getElementById('query-container').innerHTML = '<div class="no-result">No query executed yet. Click "Run SQL".</div>';
      document.getElementById('plan-container').innerHTML = '<div class="no-result">No plan available yet. Click "Explain" or "Explain Analyze".</div>';
      btnLoadMore.style.display = 'none';
    });

    // --- AI Chat Logic ---
    const aiKey = document.getElementById('ai-key');
    const aiChatInput = document.getElementById('ai-chat-input');
    const btnSendChat = document.getElementById('btn-send-chat');
    const aiChatLog = document.getElementById('ai-chat-log');
    const btnQuickAnalyze = document.getElementById('btn-quick-analyze');
    const aiInstruction = document.getElementById('ai-instruction');

    function checkAiState() {
      const active = aiKey.value.trim().length > 0;
      aiChatInput.disabled = !active;
      btnSendChat.disabled = !active;
    }

    aiKey.addEventListener('input', checkAiState);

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

    async function sendChat(customText = null) {
      const text = customText || aiChatInput.value.trim();
      if (!text) return;

      if (!customText) aiChatInput.value = '';
      appendChatMessage('user', text);

      // Add temporary loading indicator
      const loader = document.createElement('div');
      loader.className = 'ai-msg';
      loader.id = 'ai-loading-bubble';
      loader.innerHTML = `
        <div style="font-weight:600; font-size:11px; color:var(--text-muted); margin-bottom:4px;">🤖 MySQL AI Tuning Assistant</div>
        <div style="display:flex; align-items:center; gap:8px;"><div class="spinner"></div><span style="color:var(--text-muted); font-size:12px;">생각 중...</span></div>
      `;
      aiChatLog.appendChild(loader);
      aiChatLog.scrollTop = aiChatLog.scrollHeight;

      try {
        const response = await fetch('/api/ai_chat', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            message: text,
            provider: document.getElementById('ai-provider').value,
            model: document.getElementById('ai-model').value,
            api_key: aiKey.value.trim(),
            instruction: aiInstruction.value.trim(),
            sql: sqlInput.value,
            plan: lastExplainPlanText
          })
        });
        const data = await response.json();
        
        // Remove loading indicator
        const ld = document.getElementById('ai-loading-bubble');
        if (ld) ld.remove();

        if (data.error) {
          appendChatMessage('ai', `⚠️ Error: ${data.error}`);
        } else {
          appendChatMessage('ai', data.reply);
        }
      } catch (e) {
        const ld = document.getElementById('ai-loading-bubble');
        if (ld) ld.remove();
        appendChatMessage('ai', `Network error: ${e.message}`);
      }
    }

    btnSendChat.addEventListener('click', () => sendChat());
    aiChatInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        sendChat();
      }
    });

    btnQuickAnalyze.addEventListener('click', () => {
      if (!aiKey.value.trim()) {
        alert('AI Settings 탭에 Gemini API Key를 먼저 입력해 주세요.');
        return;
      }
      switchTab('tab-aichat');
      sendChat("⚡ Run AI Analysis: 직전의 쿼리와 실행 계획을 종합 분석해 줘.");
    });

    // Run connection test silently on load if fields are populated
    testConnection(false);
  </script>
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

    def _parse_date(val_str):
        for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"]:
            try:
                return datetime.strptime(val_str, fmt)
            except ValueError:
                continue
        return val_str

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

        # ── 2. Table Name Extraction from SQL ─────────────────────────────
        # Capture table names after: FROM, JOIN (LEFT/RIGHT/INNER/CROSS/FULL), INTO, UPDATE, TABLE
        table_pattern = re.compile(
            r'(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+([`"\[]?\w+[`"\]]?)(?:\s+(?:AS\s+)?\w+)?',
            re.IGNORECASE
        )
        raw_tables = table_pattern.findall(sql)
        # Deduplicate, strip backticks, lowercase-normalize
        skip_keywords = {'select', 'where', 'and', 'or', 'on', 'set', 'values', 'null', 'not', 'in', 'dual'}
        tables = []
        seen = set()
        for t in raw_tables:
            clean = t.strip('`"[]')
            if clean.lower() not in skip_keywords and clean not in seen:
                tables.append(clean)
                seen.add(clean)

        if not tables:
            # No table found — just return formatted sql
            return {"html": sql_panel}

        # ── 3. Try DB connection to get metadata ──────────────────────────
        cfg = _get_cfg_from_request()
        db_sections_html = ""

        try:
            conn = session_state.get_or_create_connection(cfg)
            schema_name = cfg.database or ""

            for table_name in tables:
                # Determine schema: use explicit schema if dot present, else current schema
                if "." in table_name:
                    parts = table_name.split(".", 1)
                    t_schema, t_name = parts[0], parts[1]
                else:
                    t_schema = schema_name
                    t_name = table_name

                section_html = f"<div style='margin-bottom: 28px;'>"
                section_html += (
                    f"<div style='font-size:15px; font-weight:700; color:var(--accent-text);"
                    f" padding: 10px 16px; background: var(--surface-overlay);"
                    f" border-left: 3px solid var(--accent); border-radius: 6px 6px 0 0; margin-bottom:0;'>"
                    f"🗂 테이블: <code style='color:var(--text);'>{html.escape(table_name)}</code></div>"
                )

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
                        # Group by index name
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
                        # page size is typically 16KB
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
                        # Fallback: try INFORMATION_SCHEMA.TABLE_STATISTICS (Percona/MariaDB)
                        section_html += (
                            "<div style='padding:10px 16px; background:var(--surface); border:1px solid var(--border);"
                            " margin-top:2px; border-radius: 0 0 6px 6px; color:var(--text-muted); font-size:12px;'>"
                            "ℹ️ InnoDB 통계 정보를 찾을 수 없습니다 (비InnoDB 테이블이거나 ANALYZE TABLE이 아직 수행되지 않았을 수 있습니다)."
                            "</div>"
                        )
                except Exception:
                    # mysql.innodb_table_stats 접근 권한 없을 수 있음 → INFORMATION_SCHEMA 방식으로 fallback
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

        except Exception as conn_err:
            db_sections_html = (
                f"<div style='padding:12px 16px; color:var(--text-muted); background:var(--surface);"
                f" border:1px solid var(--border); border-radius:6px; margin-top:12px;'>"
                f"⚠️ DB에 연결되지 않아 테이블/인덱스/통계 정보를 조회할 수 없습니다.<br>"
                f"<span style='font-size:11px;'>{html.escape(str(conn_err))}</span></div>"
            )

        # ── 4. Compose Final HTML ──────────────────────────────────────────
        tables_badge_html = " ".join(
            f"<span style='background:rgba(31,111,235,.2); color:var(--accent-text);"
            f" border:1px solid rgba(31,111,235,.4); border-radius:4px; padding:2px 8px; font-size:11px;'>"
            f"🗂 {html.escape(t)}</span>"
            for t in tables
        )

        meta_panel = (
            "<div class='result-panel' style='margin-top:16px;'>"
            "<div class='panel-header'>"
            f"<span class='panel-title'>🔍 테이블 메타데이터 &amp; 인덱스 분석</span>"
            f"<span style='font-size:11px; color:var(--text-muted); margin-left:10px;'>감지된 테이블: {tables_badge_html}</span>"
            "</div>"
            f"<div style='padding: 16px;'>{db_sections_html}</div>"
            "</div>"
        )

        return {"html": sql_panel + meta_panel}


    @app.route("/api/explain", methods=["POST"])
    def api_explain():
        data = request.json or {}
        sql = data.get("sql", "").strip()
        cfg = _get_cfg_from_request()
        if not sql:
            return {"error": "No SQL provided."}
        
        binds = data.get("binds", {})
        processed_binds = _process_bind_variables(binds)
        
        # Format for MySQL Explain
        # Strip any existing EXPLAIN from the start
        clean_sql = re.sub(r'^explain\s+(analyze\s+)?', '', sql, flags=re.IGNORECASE).strip()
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

            # Build premium explain grid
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
            
            # Wrap in panel
            html_out = f"<div class='result-panel'><div class='panel-header'><span class='panel-title'>MySQL Tabular Execution Plan</span></div>{html_out}</div>"
            
            # Build plain text fallback for AI analysis
            plan_text = "Columns: " + ", ".join(columns) + "\n"
            for r in rows:
                plan_text += " | ".join("" if x is None else str(x) for x in r) + "\n"

            return {"html": html_out, "plan_text": plan_text}
            
        except Exception as e:
            return {"error": str(e)}

    @app.route("/api/explain_analyze", methods=["POST"])
    def api_explain_analyze():
        data = request.json or {}
        sql = data.get("sql", "").strip()
        cfg = _get_cfg_from_request()
        if not sql:
            return {"error": "No SQL provided."}
        
        binds = data.get("binds", {})
        processed_binds = _process_bind_variables(binds)
        
        clean_sql = re.sub(r'^explain\s+(analyze\s+)?', '', sql, flags=re.IGNORECASE).strip()
        explain_sql = f"EXPLAIN ANALYZE {clean_sql}"

        try:
            conn = session_state.get_or_create_connection(cfg)
            session_state.close_cursor()
            cursor = conn.cursor()
            session_state.cursor = cursor
            
            pos_sql, pos_vals = _mysql_to_positional(explain_sql, processed_binds)
            
            cursor.execute(pos_sql, pos_vals)
            rows = cursor.fetchall()
            
            if not rows:
                return {"html": "<div class='no-result'>No explain analyze output returned.</div>"}
            
            plan_text = "\n".join(row[0] for row in rows if row[0] is not None)
            
            html_out = (
                "<div class='result-panel'>"
                "<div class='panel-header'><span class='panel-title'>EXPLAIN ANALYZE (Actual Execution Tree)</span></div>"
                f"<div style='padding: 16px;'><pre class='sql-block'>{html.escape(plan_text)}</pre></div>"
                "</div>"
            )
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
        # Connection closing or thread interruption
        try:
            session_state.close()
            return {"status": "cancelled"}
        except Exception as e:
            return {"error": str(e)}

    # --- AI Integration Helpers & Routes ---
    def call_ai_api(provider, api_key, model, messages, base_url=None):
        import urllib.request
        import urllib.error
        import json
        
        try:
            if provider == "gemini":
                contents = []
                system_instruction = None
                for msg in messages:
                    if msg["role"] == "system":
                        system_instruction = {"parts": [{"text": msg["content"]}]}
                    else:
                        role_map = {"user": "user", "assistant": "model"}
                        contents.append({
                            "role": role_map.get(msg["role"], "user"),
                            "parts": [{"text": msg["content"]}]
                        })
                
                payload = {"contents": contents}
                if system_instruction:
                    payload["system_instruction"] = system_instruction
                
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST"
                )
                
                with urllib.request.urlopen(req, timeout=30) as response:
                    res_body = response.read().decode("utf-8")
                    res_data = json.loads(res_body)
                    
                    try:
                        reply = res_data["candidates"][0]["content"]["parts"][0]["text"]
                        return {"reply": reply}
                    except (KeyError, IndexErrors) as e:
                        return {"error": f"Invalid Gemini response structure: {res_body}"}
            else:
                return {"error": f"Unsupported provider: {provider}"}
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read().decode("utf-8")
                err_json = json.loads(err_body)
                err_msg = err_json.get("error", {}).get("message", err_body)
                return {"error": f"AI API Error (HTTP {e.code}): {err_msg}"}
            except Exception:
                return {"error": f"AI API Error (HTTP {e.code}): {e.reason}"}
        except Exception as e:
            return {"error": str(e)}

    @app.route("/api/ai_chat", methods=["POST"])
    def api_ai_chat():
        data = request.json or {}
        msg = data.get("message", "").strip()
        provider = data.get("provider", "gemini")
        model = data.get("model", "gemini-1.5-flash")
        api_key = data.get("api_key", "").strip()
        custom_sys_inst = data.get("instruction", "").strip()
        sql = data.get("sql", "").strip()
        plan = data.get("plan", "").strip()
        
        if not api_key:
            return {"error": "API Key is required to call the AI assistant."}
            
        # MySQL Dedicated Tuning Guidelines
        default_inst = (
            "당신은 세계 최고 권위의 MySQL 튜닝 아키텍트이자 데이터베이스 관리자(DBA)입니다.\n"
            "사용자가 입력한 SQL 질의문과 MySQL 실행 계획(EXPLAIN 또는 EXPLAIN ANALYZE)을 집중적으로 분석하여 실질적인 해결책을 주어야 합니다.\n\n"
            "**핵심 분석 가이드라인**:\n"
            "1. **조인 타입(Join Type) 분석**: ALL (Full Table Scan), index, range, ref, const 등 각 레벨을 유심히 살피고 ALL 스캔이 발생하는 부분은 반드시 지적하며 적절한 인덱스를 가이드해 주세요.\n"
            "2. **인덱스(Key) 분석**: possible_keys와 실제 사용된 key의 불일치 원인을 진단해 주세요.\n"
            "3. **Extra 컬럼의 위험요소 지적**: Using filesort, Using temporary 가 발생하는 정렬/그룹화 구문의 문제점을 짚고, Covering Index 등을 이용해 이를 극대화할 수 있는 방안을 제안하세요.\n"
            "4. **EXPLAIN ANALYZE 지표 해석**: 실제 수행 소요시간(actual time)과 예상 행 수(rows) 간의 오차가 발생하는 스텝을 지목해 주세요.\n"
            "5. **답변 작성 언어**: 반드시 친근하고 신뢰성 높은 한국어(존댓말)로 마크다운 형식을 가미하여 일목요연하게 작성하세요."
        )
        
        system_instruction = custom_sys_inst if custom_sys_inst else default_inst
        
        messages = [
            {"role": "system", "content": system_instruction}
        ]
        
        context_msg = ""
        if sql:
            context_msg += f"[Target MySQL Query]\n{sql}\n\n"
        if plan:
            context_msg += f"[Execution Plan / EXPLAIN Output]\n{plan}\n\n"
            
        context_msg += f"[User Question]\n{msg}"
        messages.append({"role": "user", "content": context_msg})
        
        res = call_ai_api(provider, api_key, model, messages)
        return res

    @app.route("/", methods=["GET"])
    def index():
        return HTML_TEMPLATE


def main():
    import argparse
    parser = argparse.ArgumentParser(description="MySQL Performance Tuning Helper")
    parser.add_argument("--web", action="store_true", help="Start the web server")
    parser.add_argument("--port", type=int, default=5001, help="Port to run the web server on (default: 5001)")
    args = parser.parse_args()

    # Automatically start web server since we are primarily a web utility!
    if FLASK_AVAILABLE:
        print(f"Starting web server at http://127.0.0.1:{args.port}")
        app.run(host="127.0.0.1", port=args.port, debug=False)
    else:
        print("Flask is not installed. Web dashboard is unavailable. Run 'pip install flask'")


if __name__ == "__main__":
    main()
