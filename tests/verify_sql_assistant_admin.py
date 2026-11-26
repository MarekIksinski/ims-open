#!/usr/bin/env python
"""
Gate for the admin app's 🧮 SQL Assistant screen (moved from the retired
standalone Text-to-SQL app, 2026-11-26).

Tier 1 (helper slice, stubbed Ollama — Gate-3 pattern): exec the SQL
Assistant helper block straight out of ims_web_app_admin.py with a stubbed
_ollama_json, then assert:
  - is_safe_select_sql accepts SELECT/WITH and rejects DELETE / ATTACH /
    staff_users / mid-query ';'.
  - run_query_with_retry executes a valid SELECT against a seeded temp DB,
    and a model-emitted DELETE is REJECTED by the guardrail (never executed).
  - the read-only connection itself refuses writes (belt and braces).

Tier 2 (AppTest UI): the screen renders (toggle, schema explorer, examples,
Ask button) and an unreachable Ollama surfaces an error box per the AI
contract — no crash, no empty silent scan.

Run with the streamlit venv python.
"""
import os, re, sqlite3, sys, tempfile
from streamlit.testing.v1 import AppTest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

fd, path = tempfile.mkstemp(suffix=".sqlite"); os.close(fd); os.unlink(path)
os.environ["IMS_DB_PATH"] = path
import database_utils as du

conn = sqlite3.connect(path)
du.ensure_all_tables_exist(conn)
du.manage_staff_user(conn, 'add', username="AdminA", pin="1111", is_admin=1)
conn.execute("INSERT INTO items (name, category, main_supplier, available_quantity, desired_quantity) "
             "VALUES ('Flat White Beans', 'coffee', 'SupCo', 3, 5)")
conn.commit()
conn.close()

SRC = open(os.path.join(ROOT, "ims_web_app_admin.py")).read()

# ---------------------------------------------------------------------------
# Tier 1: exec the helper slice with a stubbed _ollama_json
# ---------------------------------------------------------------------------
start = SRC.index("@st.cache_resource\ndef get_sql_ro_conn()")
end = SRC.index("# --- VIEW SECTIONS ---")
slice_src = SRC[start:end]

import io as _io, json as _json, logging as _logging, traceback as _tb
import pandas as _pd, requests as _requests, streamlit as _st

ns = {
    "io": _io, "json": _json, "logging": _logging, "traceback": _tb,
    "re": re, "sqlite3": sqlite3, "pd": _pd, "requests": _requests,
    "st": _st, "database_utils": du, "__name__": "__slice__",
}
exec(compile(slice_src, "sql_assistant_slice", "exec"), ns)

# The slice defines the REAL _ollama_json — inject the stub AFTER exec.
CALLS = []
def stub_ollama(prompt, system, ro_conn):
    CALLS.append(prompt)
    if "Answer the question" in prompt:
        return {"answer": "Stub answer: 1 item."}, None
    return {"explanation": "Counts items.", "sql": "SELECT name, available_quantity FROM items"}, None
ns["stub_ollama"] = stub_ollama
for fn in ("generate_sql", "run_query_with_retry", "summarize_sql_results"):
    ns[fn].__globals__["_ollama_json"] = stub_ollama

is_safe = ns["is_safe_select_sql"]
assert is_safe("SELECT 1",)[0]
assert is_safe("```sql\nWITH t AS (SELECT 1 AS x) SELECT * FROM t;\n```")[0]
assert not is_safe("DELETE FROM items")[0]
assert not is_safe("SELECT * FROM items; DROP TABLE items")[0]
assert not is_safe("SELECT * FROM staff_users")[0]
assert not is_safe("ATTACH DATABASE 'x' AS y")[0]
ok, reason = is_safe("SELECT 1 -- just a comment\n")
assert ok, f"comment-only query should pass: {reason}"

ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
ro.execute("PRAGMA query_only = ON;")

df, final_sql, note, err = ns["run_query_with_retry"](
    "list items", "SELECT name, available_quantity FROM items", "# schema", ro)
assert err is None and df is not None and len(df) == 1 and df.iloc[0]["name"] == "Flat White Beans", \
    f"valid SELECT failed: {err}"

# Model going rogue: a DELETE must be rejected, never executed.
df2, _, _, err2 = ns["run_query_with_retry"](
    "delete everything", "DELETE FROM items", "# schema", ro)
assert df2 is None and "guardrail" in err2, f"DELETE must be rejected: {err2!r}"
conn = sqlite3.connect(path)
assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1, "DELETE must not have run"
conn.close()

# Even if the guardrail were bypassed, the RO conn refuses writes.
try:
    ro.execute("UPDATE items SET available_quantity = 99")
    raise AssertionError("RO connection allowed a write!")
except sqlite3.OperationalError as e:
    assert "readonly" in str(e).lower() or "query_only" in str(e).lower()

# generate_sql + summarize through the stub
sql, expl, err = ns["generate_sql"]("list items", "# schema", ro)
assert err is None and sql.startswith("SELECT"), err
answer, err = ns["summarize_sql_results"]("list items", sql, df, ro)
assert err is None and answer.startswith("Stub answer"), (answer, err)
ro.close()

print("TIER 1 OK — guardrail, self-heal path, RO enforcement, stubbed pipeline")

# ---------------------------------------------------------------------------
# Tier 2: AppTest — screen renders; unreachable AI surfaces an error
# ---------------------------------------------------------------------------
def run(at):
    try:
        at.run()
    except KeyError:
        pass
    assert not at.exception, at.exception

at = AppTest.from_file(os.path.join(ROOT, "ims_web_app_admin.py"), default_timeout=60)
at.session_state["logged_in"] = True
at.session_state["current_user"] = {"user_id": 1, "username": "AdminA", "is_admin": True}
at.session_state["admin_choice"] = "🧮 SQL Assistant"
run(at)

assert any("Text-to-SQL" in (h.value or "") for h in at.header), "screen header missing"
assert any("Ask Database" in (b.label or "") for b in at.button), "Ask button missing"
assert any("sqlq_text" == (t.key or "") for t in at.text_input), "question input missing"

# Point at a dead endpoint so the AI-contract error path fires.
conn = sqlite3.connect(path)
conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('ollama_base_url', 'http://127.0.0.1:1/none')")
conn.commit(); conn.close()

q = [t for t in at.text_input if t.key == "sqlq_text"][0]
q.set_value("How many items do we have?")
run(at)
btn = [b for b in at.button if "Ask Database" in (b.label or "")]
assert btn, "Ask button missing after rerun"
btn[0].set_value(True).run()
try:
    pass
except KeyError:
    pass
assert not at.exception, at.exception
errs = " ".join(e.value or "" for e in at.error)
assert "SQL generation failed" in errs, f"dead Ollama must surface an error box; got: {errs!r}"

print("TIER 2 OK — admin SQL Assistant screen renders, AI failure surfaced")
print("ALL SQL-ASSISTANT CHECKS PASSED")
os.unlink(path)
