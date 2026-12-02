from aiogram import Router

from app.handlers import (
    admin,
    agent,
    coach,
    errors,
    exercise_search,
    fallback,
    group,
    history,
    privacy,
    profile,
    program,
    program_drafts,
    proposal,
    start,
    tennis,
    workout,
)


def setup_routers() -> Router:
    root = Router()
    root.include_router(errors.router)
    root.include_router(privacy.router)
    root.include_router(start.router)
    root.include_router(profile.router)
    root.include_router(coach.router)
    root.include_router(agent.router)
    root.include_router(program.router)
    root.include_router(program_drafts.router)
    root.include_router(proposal.router)
    root.include_router(history.router)
    root.include_router(workout.router)
    # Search must be before admin/fallback so xs:* and query state win
    root.include_router(exercise_search.router)
    root.include_router(tennis.router)
    root.include_router(admin.router)
    root.include_router(group.router)
    # Last: restore menu for stray texts from onboarded users
    root.include_router(fallback.router)
    return root
