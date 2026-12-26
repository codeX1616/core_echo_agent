from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import json

app = FastAPI()

# Mount static files for the frontend
app.mount("/static", StaticFiles(directory="dashboard/static"), name="static")

clients = []
_orchestrator = None


def set_orchestrator(orchestrator):
    global _orchestrator
    _orchestrator = orchestrator


class QueryRequest(BaseModel):
    query: str
    wait: bool = False


class HITLResponse(BaseModel):
    approved: bool


@app.get("/")
async def root():
    return RedirectResponse(url="/static/index.html")


@app.post("/query")
async def submit_query(req: QueryRequest):
    if _orchestrator is None:
        raise HTTPException(status_code=503, detail="Orchestrator is not initialized")
    text = req.query.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Query must not be empty")

    if req.wait:
        result = await _orchestrator.run_query(text)
        return result

    run_id, tasks = await _orchestrator.submit_query(text)
    return {"run_id": run_id, "status": "accepted", "tasks": tasks}


@app.get("/runs")
async def list_runs(limit: int = 20):
    if _orchestrator is None:
        raise HTTPException(status_code=503, detail="Orchestrator is not initialized")
    return {"runs": _orchestrator.db.get_recent_runs(limit=limit)}


@app.get("/runs/{run_id}")
async def get_run(run_id: str):
    if _orchestrator is None:
        raise HTTPException(status_code=503, detail="Orchestrator is not initialized")
    run = _orchestrator.db.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return run


@app.get("/agents")
async def list_agents():
    if _orchestrator is None:
        raise HTTPException(status_code=503, detail="Orchestrator is not initialized")
    return {"agents": _orchestrator.router.list_schemas()}


@app.get("/hitl/pending")
async def list_pending_hitl():
    if _orchestrator is None:
        raise HTTPException(status_code=503, detail="Orchestrator is not initialized")
    return {"pending": _orchestrator.hitl.list_pending()}


@app.post("/hitl/{task_id}")
async def resolve_hitl(task_id: str, body: HITLResponse):
    if _orchestrator is None:
        raise HTTPException(status_code=503, detail="Orchestrator is not initialized")
    resolved = _orchestrator.hitl.resolve(task_id, body.approved)
    if not resolved:
        raise HTTPException(status_code=404, detail="No pending confirmation for task_id")
    return {"task_id": task_id, "approved": body.approved}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    clients.append(websocket)
    try:
        while True:
            raw = await websocket.receive_text()
            if _orchestrator is None:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            msg_type = msg.get("type")
            if msg_type == "hitl_response":
                task_id = msg.get("task_id")
                if task_id:
                    _orchestrator.hitl.resolve(task_id, bool(msg.get("approved")))
            elif msg_type == "query":
                text = (msg.get("text") or "").strip()
                if text:
                    await _orchestrator.submit_query(text)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"WS error: {e}")
    finally:
        if websocket in clients:
            clients.remove(websocket)


async def broadcast_state(state: str, payload: dict):
    message = json.dumps({"state": state, "payload": payload})
    stale = []
    for client in list(clients):
        try:
            await client.send_text(message)
        except Exception:
            stale.append(client)
    for client in stale:
        if client in clients:
            clients.remove(client)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
