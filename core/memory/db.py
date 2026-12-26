import sqlite3
import json
import threading
from datetime import datetime

class ContextDB:
    def __init__(self, db_path="context.db"):
        self.db_path = db_path
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA busy_timeout=5000;")
        self.create_tables()

    def create_tables(self):
        with self._lock:
            cursor = self.conn.cursor()
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS memory (
                    id INTEGER PRIMARY KEY,
                    timestamp TEXT,
                    role TEXT,
                    content TEXT
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS state (
                    id INTEGER PRIMARY KEY,
                    key TEXT UNIQUE,
                    value TEXT
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    query TEXT,
                    status TEXT,
                    created_at TEXT,
                    finished_at TEXT
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    run_id TEXT,
                    intent TEXT,
                    agent_name TEXT,
                    status TEXT,
                    depends_on_json TEXT,
                    params_json TEXT,
                    result_json TEXT,
                    error TEXT,
                    created_at TEXT,
                    started_at TEXT,
                    finished_at TEXT,
                    duration_ms INTEGER,
                    FOREIGN KEY (run_id) REFERENCES runs(run_id)
                )
            ''')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_tasks_run_id ON tasks(run_id)')
            self.conn.commit()

    def add_memory(self, role, content):
        with self._lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "INSERT INTO memory (timestamp, role, content) VALUES (?, ?, ?)",
                (datetime.now().isoformat(), role, content),
            )
            self.conn.commit()

    def get_recent_memory(self, turns=10):
        with self._lock:
            cursor = self.conn.cursor()
            cursor.execute("SELECT role, content FROM memory ORDER BY id DESC LIMIT ?", (turns,))
            rows = cursor.fetchall()
        return [(r["role"], r["content"]) for r in rows[::-1]]

    def get_markdown_context(self):
        memories = self.get_recent_memory()
        md = "# Recent Conversation History\n\n"
        for role, content in memories:
            md += f"**{role.capitalize()}**: {content}\n\n"
        return md

    def create_run(self, run_id, query, status="running"):
        now = datetime.now().isoformat()
        with self._lock:
            self.conn.execute(
                "INSERT INTO runs (run_id, query, status, created_at) VALUES (?, ?, ?, ?)",
                (run_id, query, status, now),
            )
            self.conn.commit()

    def finish_run(self, run_id, status):
        now = datetime.now().isoformat()
        with self._lock:
            self.conn.execute(
                "UPDATE runs SET status = ?, finished_at = ? WHERE run_id = ?",
                (status, now, run_id),
            )
            self.conn.commit()

    def create_task(self, task_id, run_id, intent, agent_name=None, depends_on=None, params=None, status="queued"):
        now = datetime.now().isoformat()
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO tasks (
                    task_id, run_id, intent, agent_name, status,
                    depends_on_json, params_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    run_id,
                    intent,
                    agent_name,
                    status,
                    json.dumps(depends_on or []),
                    json.dumps(params or {}),
                    now,
                ),
            )
            self.conn.commit()

    def update_task(
        self,
        task_id,
        status=None,
        agent_name=None,
        result=None,
        error=None,
        started_at=None,
        finished_at=None,
        duration_ms=None,
    ):
        fields = []
        values = []
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if agent_name is not None:
            fields.append("agent_name = ?")
            values.append(agent_name)
        if result is not None:
            fields.append("result_json = ?")
            values.append(json.dumps(result))
        if error is not None:
            fields.append("error = ?")
            values.append(str(error))
        if started_at is not None:
            fields.append("started_at = ?")
            values.append(started_at)
        if finished_at is not None:
            fields.append("finished_at = ?")
            values.append(finished_at)
        if duration_ms is not None:
            fields.append("duration_ms = ?")
            values.append(duration_ms)
        if not fields:
            return
        values.append(task_id)
        with self._lock:
            self.conn.execute(
                f"UPDATE tasks SET {', '.join(fields)} WHERE task_id = ?",
                values,
            )
            self.conn.commit()

    @staticmethod
    def _row_to_task(row):
        return {
            "task_id": row["task_id"],
            "run_id": row["run_id"],
            "intent": row["intent"],
            "agent_name": row["agent_name"],
            "status": row["status"],
            "depends_on": json.loads(row["depends_on_json"]) if row["depends_on_json"] else [],
            "parameters": json.loads(row["params_json"]) if row["params_json"] else {},
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "error": row["error"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "duration_ms": row["duration_ms"],
        }

    def get_run(self, run_id):
        with self._lock:
            run_row = self.conn.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if not run_row:
                return None
            task_rows = self.conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? ORDER BY created_at ASC", (run_id,)
            ).fetchall()
        return {
            "run_id": run_row["run_id"],
            "query": run_row["query"],
            "status": run_row["status"],
            "created_at": run_row["created_at"],
            "finished_at": run_row["finished_at"],
            "tasks": [self._row_to_task(r) for r in task_rows],
        }

    def get_recent_runs(self, limit=20):
        with self._lock:
            run_rows = self.conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            runs = []
            for run_row in run_rows:
                task_rows = self.conn.execute(
                    "SELECT * FROM tasks WHERE run_id = ? ORDER BY created_at ASC",
                    (run_row["run_id"],),
                ).fetchall()
                runs.append({
                    "run_id": run_row["run_id"],
                    "query": run_row["query"],
                    "status": run_row["status"],
                    "created_at": run_row["created_at"],
                    "finished_at": run_row["finished_at"],
                    "tasks": [self._row_to_task(r) for r in task_rows],
                })
        return runs

    def close(self):
        with self._lock:
            self.conn.close()
