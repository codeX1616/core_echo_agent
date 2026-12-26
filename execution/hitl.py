import asyncio
import uuid


class HITLEngine:
    def __init__(self, broadcast_callback, default_timeout=60.0):
        self.broadcast = broadcast_callback
        self.default_timeout = default_timeout
        self.pending = {}
        self.pending_details = {}

    async def require_confirmation(self, action_details, task_id=None, timeout=None):
        """
        Halts only the calling sub-agent task until explicitly confirmed or rejected.
        Fails closed (returns False) on timeout or cancellation.
        """
        tid = task_id or uuid.uuid4().hex[:8]
        effective_timeout = self.default_timeout if timeout is None else timeout
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        self.pending[tid] = future
        self.pending_details[tid] = {
            "task_id": tid,
            "run_id": action_details.get("run_id"),
            "description": action_details.get("description", "Destructive action"),
            "parameters": action_details.get("parameters", {}),
            "timeout_s": effective_timeout,
        }

        print(f"HITL awaiting confirmation for task '{tid}': {action_details.get('description')}")
        await self.broadcast("hitl", {
            "task_id": tid,
            "run_id": action_details.get("run_id"),
            "message": f"Confirm action: {action_details.get('description', 'Destructive action')}",
            "parameters": action_details.get("parameters", {}),
            "timeout_s": effective_timeout,
            "pending_count": len(self.pending),
        })

        try:
            approved = await asyncio.wait_for(future, timeout=effective_timeout)
            return bool(approved)
        except asyncio.TimeoutError:
            print(f"HITL timed out for task '{tid}'; aborting action (fail-closed).")
            return False
        except asyncio.CancelledError:
            print(f"HITL cancelled for task '{tid}'.")
            raise
        finally:
            self.pending.pop(tid, None)
            self.pending_details.pop(tid, None)
            await self.broadcast("hitl_resolved", {
                "task_id": tid,
                "pending_count": len(self.pending),
            })

    def resolve(self, task_id, approved):
        """Resolves a pending confirmation request from UI/WebSocket or API."""
        future = self.pending.get(task_id)
        if future is None or future.done():
            return False
        future.set_result(bool(approved))
        return True

    def list_pending(self):
        return [dict(details) for details in self.pending_details.values()]
