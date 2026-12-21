from pydantic import BaseModel, ConfigDict


class OrderCreateBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
