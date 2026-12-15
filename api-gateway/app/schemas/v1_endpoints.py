"""Pydantic schemas for the three-endpoint /api/v1 architecture."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class DeepfakeDetectionResult(BaseModel):
    """Deepfake detection result from PellaV2."""

    model_config = ConfigDict(extra="allow")

    label: Literal["FAKE", "GENUINE", "INCONCLUSIVE"] = Field(
        ..., description="Predicted authenticity label"
    )
    confidence: float = Field(
        ..., ge=0.0, le=1.0, description="Model confidence score between 0.0 and 1.0"
    )
    is_deepfake: bool = Field(
        ..., description="True if the audio is classified as synthetic/deepfake"
    )


class DeepfakeDetectionResponse(BaseModel):
    """Standardized response for POST /api/v1/detect."""

    success: bool = Field(default=True, description="Whether detection succeeded")
    task: Literal["deepfake_detection"] = Field(
        default="deepfake_detection", description="Task identifier"
    )
    result: DeepfakeDetectionResult = Field(..., description="Deepfake detection result")

    model_config = {
        "json_schema_extra": {
            "example": {
                "success": True,
                "task": "deepfake_detection",
                "result": {
                    "label": "FAKE",
                    "confidence": 0.982,
                    "is_deepfake": True,
                },
            }
        }
    }


class DeepfakeEvidenceInput(BaseModel):
    """Optional explicit deepfake evidence passed to risk assessment."""

    label: Literal["FAKE", "GENUINE", "INCONCLUSIVE"] | None = Field(
        default=None, description="Optional prior deepfake label"
    )
    confidence: float | None = Field(
        default=None, ge=0.0, le=1.0, description="Optional prior deepfake confidence"
    )
    is_deepfake: bool | None = Field(
        default=None, description="Optional prior deepfake boolean"
    )


class RiskAssessmentRequest(BaseModel):
    """Request payload for POST /api/v1/risk-assessment."""

    transcript: str = Field(
        ...,
        min_length=1,
        description="Call transcript text to evaluate for social engineering and fraud risk",
    )
    deepfake_evidence: DeepfakeEvidenceInput | None = Field(
        default=None,
        description="Optional explicit deepfake evidence (never triggers PellaV2 inference)",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "transcript": "This is your bank security team. Share your OTP immediately to avoid account suspension.",
                "deepfake_evidence": {
                    "label": "FAKE",
                    "confidence": 0.982,
                    "is_deepfake": True,
                },
            }
        }
    }


class RiskAssessmentResult(BaseModel):
    """Risk assessment result from the Risk Assessment Engine (RIAS)."""

    risk_score: int = Field(
        ..., ge=0, le=100, description="Calculated risk score (0-100)"
    )
    risk_level: Literal["LOW", "MEDIUM", "HIGH"] = Field(
        ..., description="Categorical risk level"
    )
    indicators: list[str] = Field(
        default_factory=list, description="Detected risk indicators or rationale"
    )
    language: str | None = Field(
        default=None, description="Detected audio language (en, te, hi)"
    )
    transcript: str | None = Field(
        default=None, description="Generated ASR transcript"
    )


class RiskAssessmentResponse(BaseModel):
    """Standardized response for POST /api/v1/risk-assessment."""

    success: bool = Field(default=True, description="Whether risk assessment succeeded")
    task: Literal["risk_assessment"] = Field(
        default="risk_assessment", description="Task identifier"
    )
    result: RiskAssessmentResult = Field(..., description="Risk assessment result")

    model_config = {
        "json_schema_extra": {
            "example": {
                "success": True,
                "task": "risk_assessment",
                "result": {
                    "risk_score": 87,
                    "risk_level": "HIGH",
                    "indicators": [
                        "Potential impersonation",
                        "Suspicious communication pattern",
                    ],
                },
            }
        }
    }


class CombinedRiskSummary(BaseModel):
    """Risk assessment summary within combined analysis."""

    risk_score: int = Field(
        ..., ge=0, le=100, description="Calculated risk score (0-100)"
    )
    risk_level: Literal["LOW", "MEDIUM", "HIGH"] = Field(
        ..., description="Categorical risk level"
    )


class CombinedAnalysisResult(BaseModel):
    """Combined deepfake detection and risk assessment result."""

    deepfake_detection: DeepfakeDetectionResult = Field(
        ..., description="Deepfake detection result"
    )
    risk_assessment: CombinedRiskSummary = Field(
        ..., description="Risk assessment summary"
    )
    overall_status: Literal["LOW_RISK", "MEDIUM_RISK", "HIGH_RISK", "INCONCLUSIVE"] = Field(
        ..., description="Overall combined risk status"
    )


class CombinedAnalysisResponse(BaseModel):
    """Standardized response for POST /api/v1/analyze."""

    success: bool = Field(default=True, description="Whether combined analysis succeeded")
    task: Literal["combined_analysis"] = Field(
        default="combined_analysis", description="Task identifier"
    )
    result: CombinedAnalysisResult = Field(..., description="Combined analysis result")

    model_config = {
        "json_schema_extra": {
            "example": {
                "success": True,
                "task": "combined_analysis",
                "result": {
                    "deepfake_detection": {
                        "label": "FAKE",
                        "confidence": 0.982,
                        "is_deepfake": True,
                    },
                    "risk_assessment": {
                        "risk_score": 87,
                        "risk_level": "HIGH",
                    },
                    "overall_status": "HIGH_RISK",
                },
            }
        }
    }
