from datetime import UTC, datetime
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator

MRDEM_MAX_COMPRESSION_ERROR_M = 0.05


class ElevationPointRequest(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    id: str
    coordinates: tuple[float, float]

    @model_validator(mode="after")
    def validate_point(self) -> ElevationPointRequest:
        if not self.id.strip():
            raise ValueError("Point id must be a non-empty string")

        lng, lat = self.coordinates
        if not -180 <= lng <= 180:
            raise ValueError("Longitude must be between -180 and 180")
        if not -90 <= lat <= 90:
            raise ValueError("Latitude must be between -90 and 90")
        return self


class ElevationsRequestBody(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    points: list[ElevationPointRequest]

    @model_validator(mode="after")
    def validate_points(self) -> ElevationsRequestBody:
        if not self.points:
            raise ValueError("points must contain at least one point")

        seen_ids: set[str] = set()
        for point in self.points:
            if point.id in seen_ids:
                raise ValueError("Point ids must be unique")
            seen_ids.add(point.id)
        return self


class HealthResponse(BaseModel):
    ok: bool
    status: Literal["alive"]


class ReadyResponse(BaseModel):
    ok: bool
    status: Literal["ready", "not_ready"]
    checks: dict[str, bool]


class SampledPointResponse(BaseModel):
    id: str
    elevation_m: float | None = None
    status: Literal["ok", "nodata", "out_of_coverage"]


class SourceMetaResponse(BaseModel):
    provider: Literal["mrdem"] = "mrdem"
    max_compression_error_m: float = MRDEM_MAX_COMPRESSION_ERROR_M
    generated_at: datetime
    request_id: str
    etag: str | None = Field(default=None, exclude_if=lambda value: value is None)
    last_modified: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_serializer("generated_at")
    def serialize_generated_at(self, generated_at: datetime) -> str:
        return generated_at.astimezone(UTC).isoformat().replace("+00:00", "Z")


class QualityResponse(BaseModel):
    total: int
    ok: int
    nodata: int
    out_of_coverage: int
    coverage_ratio: float


class ElevationPointsDataResponse(BaseModel):
    points: list[SampledPointResponse]


class ElevationPointsResponse(BaseModel):
    version: Literal[1]
    source: SourceMetaResponse
    data: ElevationPointsDataResponse
    quality: QualityResponse
