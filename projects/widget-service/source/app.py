import os

import asyncpg
import httpx
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

app = FastAPI(title="Widget Service")
bearer = HTTPBearer()


class WidgetCreate(BaseModel):
    name: str


def require_token(credentials: HTTPAuthorizationCredentials = Depends(bearer)) -> None:
    if credentials.credentials != os.environ["API_TOKEN"]:
        raise HTTPException(status_code=401, detail="invalid token")


@app.get("/widgets/{widget_id}", dependencies=[Depends(require_token)])
async def get_widget(widget_id: str) -> dict[str, object]:
    connection = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        row = await connection.fetchrow("SELECT id, name FROM widgets WHERE id = $1", widget_id)
    finally:
        await connection.close()
    if row is None:
        raise HTTPException(status_code=404, detail="widget not found")
    async with httpx.AsyncClient(base_url=os.environ["INVENTORY_URL"]) as client:
        inventory = await client.get(f"/v1/items/{widget_id}")
    return {"id": row["id"], "name": row["name"], "available": inventory.status_code == 200}


@app.post("/widgets", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_token)])
async def create_widget(widget: WidgetCreate) -> dict[str, str]:
    connection = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        widget_id = await connection.fetchval(
            "INSERT INTO widgets(name) VALUES($1) RETURNING id", widget.name
        )
    finally:
        await connection.close()
    return {"id": str(widget_id), "name": widget.name}
