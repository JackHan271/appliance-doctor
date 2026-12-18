"""个人家电名单接口模型。"""
from pydantic import BaseModel, ConfigDict, Field, field_validator


class ApplianceCreate(BaseModel):
    """字段名 `date` 对应数据库列 purchase_date，保持与前端/旧接口兼容。"""

    model_config = ConfigDict(extra="ignore")

    brand: str = Field(min_length=1, max_length=100)
    model: str = Field(min_length=1, max_length=100)
    category: str = Field(default="冰箱", max_length=50)
    category_en: str = Field(default="refrigerator", max_length=50)
    date: str = Field(default="", max_length=64)
    warranty: str = Field(default="", max_length=200)

    @field_validator("brand", "model")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("不能为空")
        return value


class ApplianceOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    brand: str
    model: str
    category: str
    category_en: str
    date: str
    warranty: str


class ModelCatalogOut(BaseModel):
    """品牌可选型号目录（来自 data/models/seed_models.json，仅作选择提示）。"""

    brand: str
    models: list[str] = Field(default_factory=list)
    prefixes: list[str] = Field(default_factory=list)
