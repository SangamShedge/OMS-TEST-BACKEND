from django.urls import path

from .views import (
    OptionsAPIView, SuSettingsAPIView, SuSummaryAPIView, SuTicketAssignAPIView, SuTicketDetailAPIView,
    SuTicketListAPIView, SuTicketReplyAPIView, SuTicketUpdateAPIView, TicketCloseAPIView, TicketCreateAPIView,
    TicketDetailAPIView, TicketListAPIView, TicketRateAPIView, TicketReplyAPIView,
)

# ---------------------------------------------------------------------------
# Platform support (batch 34): organizations -> product team (super admins).
# Customer side: organization owner always; support.raise (own tickets); support.view_all (all of the org's).
# ---------------------------------------------------------------------------
urlpatterns = [
    path("options/", OptionsAPIView.as_view()),                  #A  perm: support.raise | support.view_all | owner
    path("tickets/create/", TicketCreateAPIView.as_view()),      #A  same  (JSON or multipart "attachments")
    path("tickets/list/", TicketListAPIView.as_view()),          #A  same  own, or the organization's with support.view_all
    path("tickets/detail/", TicketDetailAPIView.as_view()),      #A  same  internal notes hidden
    path("tickets/reply/", TicketReplyAPIView.as_view()),        #A  same  (JSON or multipart)
    path("tickets/close/", TicketCloseAPIView.as_view()),        #A  same  action close | reopen
    path("tickets/rate/", TicketRateAPIView.as_view()),          #A  same  1-5 after resolved

    path("su/tickets/list/", SuTicketListAPIView.as_view()),     #SU queue across organizations
    path("su/tickets/detail/", SuTicketDetailAPIView.as_view()), #SU incl. internal notes
    path("su/tickets/reply/", SuTicketReplyAPIView.as_view()),   #SU public reply or internal note (+ status)
    path("su/tickets/assign/", SuTicketAssignAPIView.as_view()), #SU to a super admin / unassign
    path("su/tickets/update/", SuTicketUpdateAPIView.as_view()), #SU status / priority / category
    path("su/summary/", SuSummaryAPIView.as_view()),             #SU counts, overdue, response times, rating
    path("su/settings/", SuSettingsAPIView.as_view()),           #SU targets per priority, auto-close days
]
