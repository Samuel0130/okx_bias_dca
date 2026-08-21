from fastapi.responses import PlainTextResponse

from app.api.routes import router
from app.core.db import get_session
from app.services.queries import list_fills
from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession


@router.get("/fills.csv")
async def fills_csv(session: AsyncSession = Depends(get_session)) -> PlainTextResponse:
    items = await list_fills(session, limit=5000)
    lines = ["time,instId,side,price,size,fee,realizedPnl,fillId"]
    for row in items:
        lines.append(
            ",".join(
                [
                    row["time"],
                    row["instId"],
                    row["side"],
                    row["price"],
                    row["size"],
                    row["fee"],
                    row["realizedPnl"],
                    row["fillId"],
                ]
            )
        )
    return PlainTextResponse("\n".join(lines), media_type="text/csv")
