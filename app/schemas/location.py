from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class LocationPingRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    lat: float = Field(
        ge=-90,
        le=90,
        allow_inf_nan=False,
        validation_alias=AliasChoices("lat", "latitude"),
    )
    lng: float = Field(
        ge=-180,
        le=180,
        allow_inf_nan=False,
        validation_alias=AliasChoices("lng", "longitude"),
    )
