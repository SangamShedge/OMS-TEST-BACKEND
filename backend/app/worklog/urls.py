from django.urls import path

from .views import (
    CategoryCreateAPIView, CategoryDeactivateAPIView, CategoryListAPIView, CategoryOptionsAPIView,
    CategoryUpdateAPIView, EntryDetailAPIView, EntryListAPIView, EntryReviewAPIView, EntrySummaryAPIView,
    MyDaySubmitAPIView, MyEntryCreateAPIView, MyEntryDeleteAPIView, MyEntryDetailAPIView, MyEntryListAPIView,
    MyEntrySubmitAPIView, MyEntryUpdateAPIView, MyEntryWithdrawAPIView, MyProjectsAPIView, WorkLogSettingsAPIView,
)

# ---------------------------------------------------------------------------
# My Work Diary (batch 26). Who calls what:
#   #A  organization admin side      #E  employee self-service
#   perm: <code>  enforced permission code (organization owner always passes)
#   scope: worklog.view_team | worklog.view_all (+ entries of projects the caller heads)
# ---------------------------------------------------------------------------
urlpatterns = [
    # Employee
    path("categories/options/", CategoryOptionsAPIView.as_view()),             #E  active categories + rules
    path("my/projects/", MyProjectsAPIView.as_view()),                         #E  my projects + open tasks
    path("my/create/", MyEntryCreateAPIView.as_view()),                        #E  multipart for files; submit=true
    path("my/update/", MyEntryUpdateAPIView.as_view()),                        #E  DRAFT / RETURNED only
    path("my/submit/", MyEntrySubmitAPIView.as_view()),                        #E
    path("my/submit-day/", MyDaySubmitAPIView.as_view()),                      #E  all drafts of a date
    path("my/withdraw/", MyEntryWithdrawAPIView.as_view()),                    #E  SUBMITTED -> DRAFT
    path("my/delete/", MyEntryDeleteAPIView.as_view()),                        #E  DRAFT / RETURNED only
    path("my/list/", MyEntryListAPIView.as_view()),                            #E  + day_totals
    path("my/detail/", MyEntryDetailAPIView.as_view()),                        #E  + history

    # Admin
    path("settings/", WorkLogSettingsAPIView.as_view()),                       #A  perm: worklog.manage
    path("categories/list/", CategoryListAPIView.as_view()),                   #A  perm: worklog.manage
    path("categories/create/", CategoryCreateAPIView.as_view()),               #A  perm: worklog.manage
    path("categories/update/", CategoryUpdateAPIView.as_view()),               #A  perm: worklog.manage
    path("categories/deactivate/", CategoryDeactivateAPIView.as_view()),       #A  perm: worklog.manage
    path("list/", EntryListAPIView.as_view()),                                 #A #RM  scope; format: json | xlsx  | reporting manager: own team (batch 32)
    path("summary/", EntrySummaryAPIView.as_view()),                           #A  scope; format: json | xlsx
    path("detail/", EntryDetailAPIView.as_view()),                             #A #RM  scope  | reporting manager: own team (batch 32)
    path("review/", EntryReviewAPIView.as_view()),                             #A #RM  perm: worklog.approve (in scope) | project head; not own  | reporting manager: own team (batch 32)
]
