"""请求/响应模型（OpenAPI 文档由此生成，/docs 可直接演示）。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class SortsIn(BaseModel):
    sorts: dict[str, int] = Field(
        description="各字的活字枚数，键为单个字符（空白键拒收）；只排同一字号，故不区分字号"
    )


class PageIn(BaseModel):
    page_id: str = Field(description="页号", examples=["p1"])
    body: str = Field(description="页正文；空白字符不占字，建页时自动剥离", examples=["天地玄黃"])


class PrintedIn(BaseModel):
    run_no: int = Field(ge=1, description="印次号；首印为 1，重印另开印次")


class InspectionIn(BaseModel):
    run_no: int = Field(ge=1, description="受检印次号")
    ok: bool = Field(description="true 抽检通过；false 退样")
    reason: str | None = Field(default=None, description="退样原因（ok=false 时建议填写）")


class ErrorOut(BaseModel):
    error: str
    code: str
    detail: dict[str, Any] | None = None
