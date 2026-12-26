import json
import math
import os
import sqlite3
from contextlib import contextmanager

from flask import Flask, Response, jsonify, request, send_from_directory

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "skills.db")
app = Flask(__name__)


class ApiError(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


@app.errorhandler(ApiError)
def api_error(e):
    return jsonify(error=str(e)), e.code


@contextmanager
def db():
    con = sqlite3.connect(DB, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.execute("COMMIT")
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def init_db():
    con = sqlite3.connect(DB)
    con.executescript("""
    CREATE TABLE IF NOT EXISTS skills (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        target_value REAL NOT NULL,
        target_unit TEXT NOT NULL,
        completed INTEGER DEFAULT 0 CHECK (completed IN (0, 1))
    );
    CREATE TABLE IF NOT EXISTS edges (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        parent_id INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
        child_id INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
        UNIQUE (parent_id, child_id),
        CHECK (parent_id <> child_id)
    );
    """)
    con.close()


def body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError("A JSON object is required.")
    return data


def clean_skill(d):
    if not isinstance(d, dict):
        raise ApiError("Each skill must be an object.")
    name, unit, value = d.get("name"), d.get("target_unit"), d.get("target_value")
    if not isinstance(name, str) or not name.strip():
        raise ApiError("Skill name is required.")
    if not isinstance(unit, str) or not unit.strip():
        raise ApiError("Target unit is required.")
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not 0 <= value <= 1e12 or not math.isfinite(value)):
        raise ApiError("Target value must be a number from 0 to 1,000,000,000,000.")
    done = d.get("completed", 0)
    if done not in (0, 1):
        raise ApiError("Completed must be 0 or 1.")
    return name.strip()[:100], float(value), unit.strip()[:30], int(done)


def add_edge(con, parent, child):
    if type(parent) is not int or type(child) is not int:
        raise ApiError("Skill ids must be integers.")
    if parent == child:
        raise ApiError("A skill cannot link to itself.")
    found = con.execute("SELECT COUNT(*) FROM skills WHERE id IN (?, ?)", (parent, child)).fetchone()[0]
    if found != 2:
        raise ApiError("Skill not found.", 404)
    if con.execute("SELECT 1 FROM edges WHERE parent_id=? AND child_id=?", (parent, child)).fetchone():
        raise ApiError("These skills are already linked.", 409)
    cycle = con.execute("""
        WITH RECURSIVE reach(id) AS (
            SELECT ?
            UNION
            SELECT e.child_id FROM edges e JOIN reach r ON e.parent_id = r.id
        )
        SELECT 1 FROM reach WHERE id = ?""", (child, parent)).fetchone()
    if cycle:
        raise ApiError("This link would create a cycle.", 409)
    return con.execute("INSERT INTO edges (parent_id, child_id) VALUES (?, ?)", (parent, child)).lastrowid


def tree(con):
    return {
        "skills": [dict(r) for r in con.execute("SELECT * FROM skills ORDER BY id")],
        "edges": [dict(r) for r in con.execute("SELECT * FROM edges ORDER BY id")],
    }


@app.get("/")
def index():
    return send_from_directory(BASE, "index.html")


@app.get("/api/tree")
def get_tree():
    with db() as con:
        return jsonify(tree(con))


@app.post("/api/skills")
def create_skill():
    d = body()
    values = clean_skill(d)
    # "id" and "edges" are only sent by Undo, to restore a deleted skill.
    sid = d.get("id")
    if sid is not None and (type(sid) is not int or not 0 < sid < 2**62):
        raise ApiError("Invalid id.")
    with db() as con:
        if sid is not None and con.execute("SELECT 1 FROM skills WHERE id=?", (sid,)).fetchone():
            raise ApiError("This skill already exists.", 409)
        sid = con.execute(
            "INSERT INTO skills (id, name, target_value, target_unit, completed) VALUES (?, ?, ?, ?, ?)",
            (sid, *values)).lastrowid
        skipped = 0
        for e in d.get("edges") or []:
            try:
                add_edge(con, e.get("parent_id"), e.get("child_id"))
            except ApiError:
                skipped += 1
    return jsonify(id=sid, skipped=skipped), 201


@app.put("/api/skills/<int:sid>")
def update_skill(sid):
    d = body()
    with db() as con:
        row = con.execute("SELECT * FROM skills WHERE id=?", (sid,)).fetchone()
        if not row:
            raise ApiError("Skill not found.", 404)
        values = clean_skill({**dict(row), **d})
        con.execute("UPDATE skills SET name=?, target_value=?, target_unit=?, completed=? WHERE id=?",
                    (*values, sid))
    return jsonify(ok=True)


@app.delete("/api/skills/<int:sid>")
def delete_skill(sid):
    with db() as con:
        if not con.execute("DELETE FROM skills WHERE id=?", (sid,)).rowcount:
            raise ApiError("Skill not found.", 404)
    return jsonify(ok=True)


@app.post("/api/edges")
def create_edge():
    d = body()
    with db() as con:
        eid = add_edge(con, d.get("parent_id"), d.get("child_id"))
    return jsonify(id=eid), 201


@app.delete("/api/edges/<int:eid>")
def delete_edge(eid):
    with db() as con:
        if not con.execute("DELETE FROM edges WHERE id=?", (eid,)).rowcount:
            raise ApiError("Link not found.", 404)
    return jsonify(ok=True)


@app.get("/api/export")
def export_data():
    with db() as con:
        data = tree(con)
    return Response(json.dumps(data, indent=2), mimetype="application/json",
                    headers={"Content-Disposition": "attachment; filename=skill-tree.json"})


@app.post("/api/import")
def import_data():
    d = body()
    mode, data = d.get("mode"), d.get("data")
    if mode not in ("replace", "merge"):
        raise ApiError("Mode must be replace or merge.")
    if (not isinstance(data, dict) or not isinstance(data.get("skills"), list)
            or not isinstance(data.get("edges"), list)):
        raise ApiError("The file must contain 'skills' and 'edges' lists.")
    # One transaction: any invalid item rolls back the whole import.
    with db() as con:
        if mode == "replace":
            con.execute("DELETE FROM edges")
            con.execute("DELETE FROM skills")
        ids = {}
        for s in data["skills"]:
            values = clean_skill(s)
            old = s.get("id")
            if type(old) is not int or old in ids:
                raise ApiError("Every skill needs a unique integer id.")
            ids[old] = con.execute(
                "INSERT INTO skills (name, target_value, target_unit, completed) VALUES (?, ?, ?, ?)",
                values).lastrowid
        for e in data["edges"]:
            if not isinstance(e, dict):
                raise ApiError("Each link must be an object.")
            p, c = e.get("parent_id"), e.get("child_id")
            if type(p) is not int or type(c) is not int or p not in ids or c not in ids:
                raise ApiError("A link refers to a skill that is not in the file.")
            add_edge(con, ids[p], ids[c])
    return jsonify(ok=True)


init_db()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8080)
