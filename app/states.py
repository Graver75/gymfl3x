from aiogram.fsm.state import State, StatesGroup


class OnboardingSG(StatesGroup):
    display_name = State()
    age = State()
    body_weight = State()
    height = State()
    sex = State()
    experience = State()


class WorkoutSG(StatesGroup):
    pick_mode = State()
    pick_template = State()
    pick_archive = State()
    pick_exercise = State()
    pick_replace = State()
    confirm_replace = State()
    replace_photo_wait = State()
    replace_draft = State()
    replace_edit_field = State()
    weight = State()
    custom_weight = State()
    reps = State()
    custom_reps = State()
    timed = State()
    set_rpe = State()
    after_set = State()
    difficulty = State()
    note = State()
    checkin_energy = State()
    checkin_sleep = State()
    checkin_pain = State()


class EditSessionSG(StatesGroup):
    pick_set = State()
    edit_weight = State()
    edit_reps = State()


class AdminSG(StatesGroup):
    new_template_name = State()
    rotation_day_name = State()
    add_exercise_name = State()
    add_exercise_machine = State()
    add_exercise_targets = State()
    edit_exercise_name = State()
    edit_exercise_machine = State()
    edit_exercise_pair = State()
    edit_exercise_targets = State()
    edit_archive_pair = State()
    machine_photo_wait = State()
    machine_photo_confirm = State()
    set_hours = State()
    set_backup_hour = State()
    set_backup_keep = State()
    set_tokenn_key = State()
    set_tokenn_model = State()
    persona_create_title = State()
    persona_create_style = State()
    persona_edit_style = State()
    persona_edit_title = State()
    quota_set_default_solo = State()
    quota_set_default_crew = State()
    quota_set_user = State()
    quota_grant_user = State()
    quota_set_crew = State()
    quota_grant_crew = State()
    compose_chat = State()
    ai_chat = State()
    edit_level_thresholds = State()
    soft_ask_title = State()
    soft_ask_instruction = State()
    soft_ask_audience = State()
    article_title = State()
    article_brief = State()
    article_edit_title = State()
    article_edit_brief = State()
    article_hour_custom = State()


class ProfileSG(StatesGroup):
    edit_weight = State()
    edit_experience = State()
    edit_name = State()
    edit_code = State()
    edit_age = State()
    edit_height = State()
    add_coach_memory = State()


class TennisSG(StatesGroup):
    pick_a = State()
    pick_b = State()
    enter_score_a = State()
    enter_score_b = State()


class CoachSG(StatesGroup):
    chatting = State()


class ProposalSG(StatesGroup):
    template_name = State()
    exercise_name = State()
    exercise_targets = State()
    photo_wait = State()
    photo_card = State()
    photo_field = State()
    blurb = State()


class ExerciseSearchSG(StatesGroup):
    query = State()
    results = State()


class ProgramDraftSG(StatesGroup):
    """Named program-variant editor and choice-vote picker."""

    text = State()
    picking = State()
