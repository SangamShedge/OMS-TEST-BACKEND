from django.urls import path

from .views import (
    CycleActivateAPIView, CycleCloseAPIView, CycleListAPIView, CycleSaveAPIView, FinalizeAPIView, GoalDeleteAPIView,
    GoalSaveAPIView, ManagerReviewAPIView, MyReviewsAPIView, ReportAPIView, ReviewDetailAPIView, ReviewListAPIView,
    SelfReviewAPIView, SendBackAPIView, SettingsAPIView, TeamReviewsAPIView,
)

# ---------------------------------------------------------------------------
# Who calls what:
#   #SU  super admin (platform)        #A  organization admin side
#   #E   employee self-service         #RM reporting manager (no role needed: the employee's manager)
#   #PUB public (no token)             perm: <code> enforced permission code (owner always passes)
# ---------------------------------------------------------------------------
urlpatterns = [
    path("settings/", SettingsAPIView.as_view()),                    #A  perm: performance.manage | view_all | review_team (change: manage)  task_rating_enabled, default_weights
    path("cycles/list/", CycleListAPIView.as_view()),                #A  perm: performance.manage | view_all | review_team
    path("cycles/save/", CycleSaveAPIView.as_view()),                #A  perm: performance.manage  create / update (draft; started: name + due dates)
    path("cycles/activate/", CycleActivateAPIView.as_view()),        #A  perm: performance.manage  one review per active employee (or employee_ids)
    path("cycles/close/", CycleCloseAPIView.as_view()),              #A  perm: performance.manage
    path("reviews/list/", ReviewListAPIView.as_view()),              #A  perm: performance.manage | view_all (all) | review_team (team)
    path("reviews/detail/", ReviewDetailAPIView.as_view()),          #E #RM #A  own (no suggested score), manager, team, HR; "can" flags
    path("my/reviews/", MyReviewsAPIView.as_view()),                 #E
    path("goals/save/", GoalSaveAPIView.as_view()),                  #E #RM #A  employee while self review open; manager / HR until final
    path("goals/delete/", GoalDeleteAPIView.as_view()),              #E #RM #A  same rules
    path("reviews/self/", SelfReviewAPIView.as_view()),              #E  rating 1-5, comments, goal progress
    path("reviews/team/", TeamReviewsAPIView.as_view()),             #E #RM #A  waiting for my manager review
    path("reviews/manager/", ManagerReviewAPIView.as_view()),        #E #RM #A  the employee's manager | performance.review_team (team) | manage; not own
    path("reviews/finalize/", FinalizeAPIView.as_view()),            #A  perm: performance.manage; not own
    path("reviews/send-back/", SendBackAPIView.as_view()),           #A  perm: performance.manage  to SELF / MANAGER
    path("report/", ReportAPIView.as_view()),                        #A  perm: performance.manage | view_all | review_team (team)
]
