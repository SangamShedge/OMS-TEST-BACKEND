from django.urls import path

from .views import (
    OptionalHolidayAvailableAPIView, OptionalHolidayRequestAPIView, MyOptionalHolidayListAPIView,
    OptionalHolidayCancelAPIView, OptionalHolidayListAPIView, OptionalHolidayReviewAPIView,
    WeeklyOffRuleListAPIView,
    WeeklyOffRuleCreateAPIView,
    WeeklyOffRuleUpdateAPIView,
    WeeklyOffRuleDeactivateAPIView,
    WeeklyOffRuleBulkCreateAPIView,
    CalendarHolidayListAPIView,
    CalendarHolidayCreateAPIView,
    CalendarHolidayUpdateAPIView,
    CalendarHolidayDeactivateAPIView,
    CalendarHolidayBulkImportAPIView,
    EmployeeCalendarAPIView,
)


# ---------------------------------------------------------------------------
# Who calls what:
#   #SU  super admin (platform)        #A  organization admin side
#   #E   employee self-service         #PUB public (no token)   #DEV debug only
#   perm: <code>  enforced permission code (organization owner always passes;
#                 others need an access role that has the code)
# ---------------------------------------------------------------------------
urlpatterns = [
    # Weekly-off rules
    path("weekly-offs/list/", WeeklyOffRuleListAPIView.as_view()),                 #A  perm: calendar.manage, settings.manage, attendance.view_all, attendance.view_team (any)
    path("weekly-offs/create/", WeeklyOffRuleCreateAPIView.as_view()),             #A  perm: calendar.manage
    path("weekly-offs/update/", WeeklyOffRuleUpdateAPIView.as_view()),             #A  perm: calendar.manage
    path("weekly-offs/deactivate/", WeeklyOffRuleDeactivateAPIView.as_view()),     #A  perm: calendar.manage

    path("weekly-offs/bulk-create/", WeeklyOffRuleBulkCreateAPIView.as_view()),    #A  perm: calendar.manage

    # Organization holidays
    path("holidays/list/", CalendarHolidayListAPIView.as_view()),                  #E #A
    path("holidays/create/", CalendarHolidayCreateAPIView.as_view()),              #A  perm: calendar.manage
    path("holidays/update/", CalendarHolidayUpdateAPIView.as_view()),              #A  perm: calendar.manage
    path("holidays/deactivate/", CalendarHolidayDeactivateAPIView.as_view()),      #A  perm: calendar.manage
    path("holidays/bulk-import/", CalendarHolidayBulkImportAPIView.as_view()),     #A  perm: calendar.manage

    # Employee Calendar
    path("employee/", EmployeeCalendarAPIView.as_view()),                          #E

    # Optional holidays (batch 29)
    path("optional-holidays/available/", OptionalHolidayAvailableAPIView.as_view()),  #E  + quota
    path("optional-holidays/request/", OptionalHolidayRequestAPIView.as_view()),      #E
    path("optional-holidays/my/", MyOptionalHolidayListAPIView.as_view()),            #E
    path("optional-holidays/cancel/", OptionalHolidayCancelAPIView.as_view()),        #E  pending, or approved before the day
    path("optional-holidays/list/", OptionalHolidayListAPIView.as_view()),            #A #RM  scope: leave.view_team | leave.view_all  | reporting manager: own team (batch 32)
    path("optional-holidays/review/", OptionalHolidayReviewAPIView.as_view()),        #A #RM  perm: leave.approve | leave.approve_final (approval engine OPTIONAL_HOLIDAY) + scope, not own  | reporting manager: own team (batch 32)
]