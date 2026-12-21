from django.urls import path

from .views import (
    BadgesAPIView, FeedAPIView, GiveAPIView, LeaderboardAPIView, LikeAPIView, MyRecognitionAPIView,
    MySurveysAPIView, RecognitionHideAPIView, RecognitionListAPIView, RecognitionReportAPIView, SettingsAPIView,
    SurveyCloseAPIView, SurveyDeleteAPIView, SurveyDetailAPIView, SurveyListAPIView, SurveyPublishAPIView,
    SurveyResultsAPIView, SurveyAdminDetailAPIView, SurveySaveAPIView, SurveySubmitAPIView,
)

# ---------------------------------------------------------------------------
# Engagement (batch 49): polls, surveys, recognition. HR code: engagement.manage (HR Manager role).
# ---------------------------------------------------------------------------
urlpatterns = [
    path("settings/", SettingsAPIView.as_view()),                          #A  perm: engagement.manage
    path("surveys/list/", SurveyListAPIView.as_view()),                    #A  perm: engagement.manage
    path("surveys/save/", SurveySaveAPIView.as_view()),                    #A  perm: engagement.manage  poll / survey
    path("surveys/publish/", SurveyPublishAPIView.as_view()),              #A  perm: engagement.manage  audience told
    path("surveys/close/", SurveyCloseAPIView.as_view()),                  #A  perm: engagement.manage
    path("surveys/delete/", SurveyDeleteAPIView.as_view()),                #A  perm: engagement.manage  drafts only
    path("surveys/results/", SurveyResultsAPIView.as_view()),              #A  perm: engagement.manage  json | xlsx
    path("surveys/admin-detail/", SurveyAdminDetailAPIView.as_view()),     #A  perm: engagement.manage  any status; questions, audience, response rate (batch 53)
    path("recognition/list/", RecognitionListAPIView.as_view()),           #A  perm: engagement.manage  incl. private / hidden
    path("recognition/hide/", RecognitionHideAPIView.as_view()),           #A  perm: engagement.manage  moderation
    path("recognition/report/", RecognitionReportAPIView.as_view()),       #A  perm: engagement.manage

    path("my/surveys/", MySurveysAPIView.as_view()),                       #E  surveys / polls for me
    path("surveys/detail/", SurveyDetailAPIView.as_view()),                #E  questions, my answers, results if allowed
    path("surveys/submit/", SurveySubmitAPIView.as_view()),                #E  once
    path("recognition/badges/", BadgesAPIView.as_view()),                  #E
    path("recognition/give/", GiveAPIView.as_view()),                      #E
    path("recognition/feed/", FeedAPIView.as_view()),                      #E  public, newest first
    path("recognition/like/", LikeAPIView.as_view()),                      #E  toggle
    path("recognition/my/", MyRecognitionAPIView.as_view()),               #E  received / given
    path("recognition/leaderboard/", LeaderboardAPIView.as_view()),        #E  this month by default
]
