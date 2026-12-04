from ...database.discussion.enums import CommentsStatusEnum, DiscussionsStatusEnum
from ...schemas.default_schemas import AuthorizationData, UserRole


def can_view_discussion(discussion, user: AuthorizationData) -> bool:
    """Unapproved discussions are visible only to their author and COS admins."""
    return (
        discussion.status == DiscussionsStatusEnum.APPROVED
        or discussion.user_id == user["user_id"]
        or user["user_role"] == UserRole.COS_ADMIN
    )


def can_view_comment(comment, user: AuthorizationData) -> bool:
    if (
        comment.user_id == user["user_id"]
        or user["user_role"] == UserRole.COS_ADMIN
    ):
        return True
    return comment.status == CommentsStatusEnum.APPROVED and can_view_discussion(
        comment.discussion, user
    )
