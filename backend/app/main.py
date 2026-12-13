"""FastAPI application entry point.

Run from the backend/ folder:  uvicorn app.main:app --port 8080
"""

from fastapi import FastAPI

app = FastAPI(title="FirstDrop")


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}
