import asyncio
import json
import os
import uuid
from datetime import datetime

from core.agent_builder import AgentBuilder
from core.memory.db import ContextDB
from core.memory.router import IntentRouter
from core.memory.slm import SLMEngine
from execution.hitl import HITLEngine
from execution.sandbox import SandboxRunner


class CoreEcho:
    def __init__(
        self,
        db_path="context.db",
        plugins_dir="plugins",
        max_concurrency=4,
        task_timeout=30.0,
        hitl_timeout=60.0,
        broadcast_callback=None,
        enable_audio=True,
    ):
        self.broadcast = broadcast_callback or self._noop_broadcast
        self.db = ContextDB(db_path=db_path)
        self.slm = SLMEngine()
        self.router = IntentRouter(plugins_dir=plugins_dir)
        self.agent_builder = AgentBuilder(plugins_dir=plugins_dir)
        self.sandbox = SandboxRunner(default_timeout=task_timeout)
        self.hitl = HITLEngine(broadcast_callback=self.broadcast, default_timeout=hitl_timeout)
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self.enable_audio = enable_audio
        self.audio = None
        self._active_runs = set()

        if self.enable_audio:
            from core.audio.pipeline import AudioPipeline
            self.audio = AudioPipeline()

    @staticmethod
    async def _noop_broadcast(state, payload):
        return None

    async def _emit_task_update(self, run_id, task, status, **extra):
        payload = {
            "run_id": run_id,
            "task_id": task["task_id"],
            "intent": task["intent"],
            "query": task.get("query", ""),
            "depends_on": task.get("depends_on", []),
            "parameters": task.get("parameters", {}),
            "status": status,
        }
        payload.update(extra)
        await self.broadcast("task_update", payload)

    async def _prepare_run(self, text):
        run_id = uuid.uuid4().hex[:8]
        self.db.add_memory("user", text)
        context = self.db.get_markdown_context()
        schemas = self.router.get_schemas_snapshot()
        tasks = self.slm.plan_tasks(text, context, schemas)

        self.db.create_run(run_id, text, status="running")
        for task in tasks:
            self.db.create_task(
                task_id=task["task_id"],
                run_id=run_id,
                intent=task["intent"],
                depends_on=task.get("depends_on", []),
                params=task.get("parameters", {}),
                status="queued",
            )
        return run_id, tasks

    async def submit_query(self, text):
        """Plans a query and spawns parallel sub-agent execution in the background."""
        run_id, tasks = await self._prepare_run(text)
        run_task = asyncio.create_task(self._execute_run(run_id, text, tasks))
        self._active_runs.add(run_task)
        run_task.add_done_callback(self._active_runs.discard)
        return run_id, tasks

    async def run_query(self, text):
        """Plans and executes a query, awaiting completion of all parallel sub-agents."""
        run_id, tasks = await self._prepare_run(text)
        return await self._execute_run(run_id, text, tasks)

    async def handle_audio_text(self, text):
        """Non-blocking callback invoked by AudioPipeline."""
        print(f"Heard: {text}")
        await self.broadcast("listening", {})
        await self.submit_query(text)

    async def _execute_task(self, run_id, task, task_outcomes):
        task_id = task["task_id"]
        query = task.get("query", "")
        params = dict(task.get("parameters") or {})
        depends_on = task.get("depends_on") or []

        if depends_on:
            params["upstream_results"] = {
                dep_id: task_outcomes[dep_id].get("result")
                for dep_id in depends_on
                if dep_id in task_outcomes
            }

        async with self.semaphore:
            started_at = datetime.now().isoformat()
            self.db.update_task(task_id, status="building", started_at=started_at)

            # 1. Dynamic Agent Creation if no matching agent exists
            intent = task["intent"]
            if intent == "create_agent":
                target_query = params.get("query", query)
                print(f"[{run_id}/{task_id}] No existing agent for '{target_query}'. Building dynamically...")
                await self._emit_task_update(run_id, task, "building")
                new_agent_name, new_manifest = await asyncio.to_thread(
                    self.agent_builder.build_agent_from_query,
                    target_query,
                )
                self.router.register_schema(new_manifest, new_manifest["plugin_dir"])
                intent = new_agent_name
                params["input_data"] = query

            # 2. Route Intent
            schema = self.router.route({"intent": intent})
            if not schema:
                err = f"No matching schema found for intent '{intent}'"
                finished_at = datetime.now().isoformat()
                self.db.update_task(
                    task_id,
                    status="failed",
                    agent_name=intent,
                    error=err,
                    finished_at=finished_at,
                )
                await self._emit_task_update(run_id, task, "failed", agent_name=intent, error=err)
                task_outcomes[task_id] = {"status": "failed", "error": err}
                return

            agent_name = schema["name"]
            self.db.update_task(task_id, agent_name=agent_name)

            # 3. Per-task HITL gate for destructive agents
            if schema.get("destructive", False):
                self.db.update_task(task_id, status="awaiting_hitl")
                await self._emit_task_update(run_id, task, "awaiting_hitl", agent_name=agent_name)
                confirmed = await self.hitl.require_confirmation(
                    {
                        "run_id": run_id,
                        "description": schema.get("description", agent_name),
                        "parameters": params,
                    },
                    task_id=task_id,
                )
                if not confirmed:
                    finished_at = datetime.now().isoformat()
                    self.db.update_task(
                        task_id,
                        status="aborted",
                        agent_name=agent_name,
                        error="HITL confirmation rejected or timed out",
                        finished_at=finished_at,
                    )
                    await self._emit_task_update(
                        run_id,
                        task,
                        "aborted",
                        agent_name=agent_name,
                        error="HITL confirmation rejected or timed out",
                    )
                    task_outcomes[task_id] = {"status": "aborted", "error": "HITL rejected"}
                    return

            # 4. Async subprocess execution
            self.db.update_task(task_id, status="running")
            await self._emit_task_update(run_id, task, "running", agent_name=agent_name)

            plugin_dir = schema.get("plugin_dir", os.path.join("plugins", "base_plugin"))
            plugin_path = os.path.join(plugin_dir, "plugin.py")
            result = await self.sandbox.execute_plugin_async(plugin_path, params)
            finished_at = datetime.now().isoformat()

            if result.get("status") == "success":
                self.db.update_task(
                    task_id,
                    status="success",
                    agent_name=agent_name,
                    result=result,
                    finished_at=finished_at,
                    duration_ms=result.get("duration_ms"),
                )
                await self._emit_task_update(
                    run_id,
                    task,
                    "success",
                    agent_name=agent_name,
                    result=result,
                    duration_ms=result.get("duration_ms"),
                )
                task_outcomes[task_id] = {"status": "success", "result": result}
            else:
                err = result.get("error", "Unknown plugin error")
                self.db.update_task(
                    task_id,
                    status="failed",
                    agent_name=agent_name,
                    error=err,
                    finished_at=finished_at,
                    duration_ms=result.get("duration_ms"),
                )
                await self._emit_task_update(
                    run_id,
                    task,
                    "failed",
                    agent_name=agent_name,
                    error=err,
                    duration_ms=result.get("duration_ms"),
                )
                task_outcomes[task_id] = {"status": "failed", "error": err}

    async def _execute_run(self, run_id, text, tasks):
        await self.broadcast("run_started", {
            "run_id": run_id,
            "query": text,
            "tasks": tasks,
        })

        pending = {t["task_id"]: t for t in tasks}
        task_outcomes = {}

        while pending:
            ready = []
            blocked_by_failure = []

            for tid, task in pending.items():
                deps = task.get("depends_on") or []
                if all(dep in task_outcomes for dep in deps):
                    if any(task_outcomes[dep]["status"] != "success" for dep in deps):
                        blocked_by_failure.append(task)
                    else:
                        ready.append(task)

            for task in blocked_by_failure:
                tid = task["task_id"]
                del pending[tid]
                reason = "Skipped because an upstream dependency did not succeed"
                self.db.update_task(
                    tid,
                    status="skipped",
                    error=reason,
                    finished_at=datetime.now().isoformat(),
                )
                await self._emit_task_update(run_id, task, "skipped", error=reason)
                task_outcomes[tid] = {"status": "skipped", "error": reason}

            if not ready:
                if pending:
                    for tid, task in list(pending.items()):
                        reason = "Cyclic or unresolved task dependency"
                        self.db.update_task(
                            tid,
                            status="failed",
                            error=reason,
                            finished_at=datetime.now().isoformat(),
                        )
                        await self._emit_task_update(run_id, task, "failed", error=reason)
                        task_outcomes[tid] = {"status": "failed", "error": reason}
                    pending.clear()
                break

            for task in ready:
                del pending[task["task_id"]]

            results = await asyncio.gather(
                *(self._execute_task(run_id, task, task_outcomes) for task in ready),
                return_exceptions=True,
            )
            for task, outcome in zip(ready, results):
                if isinstance(outcome, Exception):
                    tid = task["task_id"]
                    err = str(outcome)
                    self.db.update_task(
                        tid,
                        status="failed",
                        error=err,
                        finished_at=datetime.now().isoformat(),
                    )
                    await self._emit_task_update(run_id, task, "failed", error=err)
                    task_outcomes[tid] = {"status": "failed", "error": err}

        statuses = [o["status"] for o in task_outcomes.values()]
        if statuses and all(s == "success" for s in statuses):
            final_status = "success"
        elif any(s == "success" for s in statuses):
            final_status = "partial"
        else:
            final_status = "failed"

        self.db.finish_run(run_id, final_status)
        run_record = self.db.get_run(run_id)
        self.db.add_memory("system", json.dumps({
            "run_id": run_id,
            "status": final_status,
            "task_count": len(statuses),
            "succeeded": statuses.count("success"),
        }))

        await self.broadcast("run_finished", {
            "run_id": run_id,
            "status": final_status,
            "task_count": len(statuses),
        })
        await self.broadcast("idle", {})
        return run_record

    async def run(self):
        import uvicorn
        from dashboard.app import app, broadcast_state, set_orchestrator

        self.broadcast = broadcast_state
        self.hitl.broadcast = broadcast_state
        set_orchestrator(self)

        server_config = uvicorn.Config(app, host="127.0.0.1", port=8000, log_level="info")
        server = uvicorn.Server(server_config)

        coros = [server.serve()]
        if self.audio is not None:
            coros.append(self.audio.run(self.handle_audio_text))

        await asyncio.gather(*coros)


if __name__ == "__main__":
    echo = CoreEcho()
    try:
        asyncio.run(echo.run())
    except KeyboardInterrupt:
        print("Shutting down...")
