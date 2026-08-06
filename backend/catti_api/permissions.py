from __future__ import annotations


ROLES = ("learner", "contributor", "reviewer", "admin", "owner")

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "learner": frozenset(
        {
            "public.read",
            "profile.manage",
            "practice.manage",
            "models.manage",
        }
    ),
    "contributor": frozenset(
        {
            "public.read",
            "profile.manage",
            "practice.manage",
            "models.manage",
            "submissions.create",
            "submissions.withdraw_own",
        }
    ),
    "reviewer": frozenset(
        {
            "public.read",
            "profile.manage",
            "practice.manage",
            "models.manage",
            "submissions.create",
            "submissions.withdraw_own",
            "moderation.review",
            "content.publish",
        }
    ),
    "admin": frozenset(
        {
            "public.read",
            "profile.manage",
            "practice.manage",
            "models.manage",
            "submissions.create",
            "submissions.withdraw_own",
            "moderation.review",
            "content.publish",
            "users.read_metadata",
            "users.manage_roles",
            "users.suspend",
            "prompts.manage_official",
            "jobs.manage",
            "audit.read",
            "settings.manage",
        }
    ),
    "owner": frozenset(
        {
            "public.read",
            "profile.manage",
            "practice.manage",
            "models.manage",
            "submissions.create",
            "submissions.withdraw_own",
            "moderation.review",
            "content.publish",
            "users.read_metadata",
            "users.manage_roles",
            "users.suspend",
            "users.manage_admins",
            "prompts.manage_official",
            "jobs.manage",
            "audit.read",
            "settings.manage",
            "owner.manage",
        }
    ),
}


def permissions_for_role(role: str) -> list[str]:
    return sorted(ROLE_PERMISSIONS.get(role, frozenset()))


def has_permission(role: str, permission: str) -> bool:
    return permission in ROLE_PERMISSIONS.get(role, frozenset())


def can_assign_role(actor_role: str, target_role: str) -> bool:
    if target_role not in ROLES:
        return False
    if actor_role == "owner":
        return True
    return actor_role == "admin" and target_role in {
        "learner",
        "contributor",
        "reviewer",
    }
