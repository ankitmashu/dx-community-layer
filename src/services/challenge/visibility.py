from fastapi import status

from ...database.challenge.enums import CompetitionStatusEnum
from ...schemas.custom_responses import CustomJSONResponse
from ...schemas.default_schemas import AuthorizationData, UserRole

UNRELEASED_STATUSES = (CompetitionStatusEnum.DRAFT, CompetitionStatusEnum.SCHEDULED)


def can_view_status(
    competition_status: CompetitionStatusEnum, user: AuthorizationData
) -> bool:
    """Draft and scheduled challenges are visible only to COS admins."""
    return (
        competition_status not in UNRELEASED_STATUSES
        or user["user_role"] == UserRole.COS_ADMIN
    )


def challenge_not_found() -> CustomJSONResponse:
    return CustomJSONResponse(
        success=False,
        status_code=status.HTTP_404_NOT_FOUND,
        message="Resource not found",
        error={"code": "NOT_FOUND", "details": "Challenge not found."},
    )
