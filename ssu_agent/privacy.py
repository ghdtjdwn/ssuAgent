"""Which tool results are school records, and what is kept of them (ADR 0030).

Results of u-SAINT and LMS lookups are never stored: not in the conversation store,
not in the LangGraph checkpoints. A turn that called one of ACADEMIC_RECORD_TOOLS
keeps only its metadata in the conversation store, and the sub-agent answer built
from those results is checkpointed as REDACTED_ANSWER instead of its text.

The set is every u-SAINT and every LMS private tool of ssuMCP's tool inventory (its
static server card, tests/fixtures/ssumcp_tools.json): grades and records, but also
course lists (수강 내역), course texts and announcements, which can quote other
students' data. tests/test_privacy.py fails when a private tool there is missing
from both sets below or the set differs from the inventory's u-SAINT and LMS tools.
"""

from __future__ import annotations

ACADEMIC_RECORD_TOOLS = frozenset(
    {
        # u-SAINT
        "get_my_grades",
        "get_my_schedule",
        "get_my_chapel_info",
        "check_graduation_requirements",
        "get_my_scholarships",
        "evaluate_graduation_with_policy",
        "simulate_gpa",
        # LMS
        "get_my_assignments",
        "get_lms_dashboard",
        "get_my_lms_terms",
        "get_my_lms_courses",
        "get_my_lms_materials",
        "read_lms_material",
        "get_lms_course_assignments",
        "read_lms_assignment",
        "get_lms_announcements",
        "read_lms_announcement",
        "read_lms_syllabus",
        "prepare_lms_material_export",
        "export_all_lms_materials",
        "confirm_lms_material_export",
    }
)

# Private (session-bound) tools that are not school records: library and session tools.
REVIEWED_PRIVATE_TOOLS = frozenset(
    {
        "get_my_library_loans",
        "get_library_available_seats",
        "get_room_available_seats",
        "recommend_library_seats",
        "get_my_library_seat",
        "prepare_reserve_library_seat",
        "prepare_cancel_library_seat",
        "prepare_swap_library_seat",
        "confirm_action",
        "wait_for_library_seat",
        "get_library_wait_status",
        "cancel_library_wait",
        "get_auth_status",
        "start_auth",
        "logout_provider",
        "logout_all",
    }
)

REDACTED_ANSWER = "[학사·LMS 조회 결과는 저장하지 않습니다. 필요하면 다시 조회하세요.]"


def looked_up_academic_records(tool_names) -> bool:
    return not ACADEMIC_RECORD_TOOLS.isdisjoint(tool_names)
