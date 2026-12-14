from django.urls import path

from .views import (
    ApplicantCreateAPIView,
    ApplicantListAPIView,
    ApplicantDetailAPIView,
    ApplicantUpdateAPIView,
    ApplicantStatusUpdateAPIView,
    ApplicantVerificationAPIView,
    ApplicantOnboardingAPIView,
    ApplicantConvertAPIView,
    ApplicantOfferLetterDownloadAPIView,
    OfferResponsePublicView,
    OfferLetterPublicPDFView,
)

# ---------------------------------------------------------------------------
# Who calls what:
#   #SU  super admin (platform)        #A  organization admin side
#   #E   employee self-service         #PUB public (no token)   #DEV debug only
#   perm: <code>  enforced permission code (organization owner always passes;
#                 others need an access role that has the code)
# ---------------------------------------------------------------------------
from .views import (  # batch 46
    PreboardingSendAPIView, PreboardingPublicView, CriteriaListAPIView, CriteriaSaveAPIView, ScorecardSubmitAPIView,
    MyInterviewsAPIView, ReferralSettingsAPIView, ReferralListAPIView, ReferralReviewAPIView, MyReferralsAPIView,
)

urlpatterns = [
    path("applicant/create/", ApplicantCreateAPIView.as_view(), name="applicant-create"),                                               #A  perm: applicant.create
    path("applicant/list/", ApplicantListAPIView.as_view(), name="applicant-list"),                                                     #A  perm: applicant.view  (view-only users: assigned / interviewer)
    path("applicant/detail/", ApplicantDetailAPIView.as_view(), name="applicant-detail"),                                               #A  perm: applicant.view
    path("applicant/update/", ApplicantUpdateAPIView.as_view(), name="applicant-update"),                                               #A  perm: applicant.update (applicant.view: own interview feedback only)
    path("applicant/status-update/", ApplicantStatusUpdateAPIView.as_view(), name="applicant-status-update"),                           #A  perm: applicant.status_update
    path("applicant/verification/", ApplicantVerificationAPIView.as_view(), name="applicant-verification"),                             #A  perm: verification.update
    path("applicant/onboarding/", ApplicantOnboardingAPIView.as_view(), name="applicant-onboarding"),                                   #A  perm: onboarding.complete (access_role_id needs access.manage)
    path("applicant/convert/", ApplicantConvertAPIView.as_view(), name="applicant-convert"),                                            #A  perm: onboarding.complete (+ employee.create_user for the login)
    path("applicant/offer-letter/download/", ApplicantOfferLetterDownloadAPIView.as_view(), name="applicant-offer-letter-download"),    #A  perm: verification.update, onboarding.complete (any)  returns PDF

    # Candidate pages (browser, no login; the token in the emailed link is the key)
    path("offer/<str:token>/", OfferResponsePublicView.as_view(), name="offer-response"),                                               #PUB  GET page / POST accept or decline (final)
    path("offer/<str:token>/letter/", OfferLetterPublicPDFView.as_view(), name="offer-letter-public"),                                  #PUB  GET offer letter PDF

    # Batch 46: pre-joining link, interview scorecards, referral rewards
    path("applicant/preboarding/send/", PreboardingSendAPIView.as_view(), name="applicant-preboarding-send"),  #A  perm: onboarding.complete | applicant.update  email the pre-joining link (SELECTED, not converted)
    path("preboarding/<str:token>/", PreboardingPublicView.as_view(), name="preboarding-public"),  #PUB  GET form / POST multipart (details + documents)
    path("interview-criteria/list/", CriteriaListAPIView.as_view(), name="interview-criteria-list"),  #E #A  include_inactive needs applicant.update
    path("interview-criteria/save/", CriteriaSaveAPIView.as_view(), name="interview-criteria-save"),  #A  perm: applicant.update  create / update
    path("interviews/scorecard/", ScorecardSubmitAPIView.as_view(), name="interview-scorecard"),  #E #A  the interviewer, or perm applicant.update
    path("interviews/my/", MyInterviewsAPIView.as_view(), name="interviews-my"),  #E  interviews I take (pending scorecards by default)
    path("referrals/settings/", ReferralSettingsAPIView.as_view(), name="referral-settings"),  #A  read: applicant.view; change: settings.manage
    path("referrals/list/", ReferralListAPIView.as_view(), name="referral-list"),  #A  perm: applicant.view
    path("referrals/review/", ReferralReviewAPIView.as_view(), name="referral-review"),  #A  perm: applicant.update  DUE -> payroll earning for the referrer
    path("referrals/my/", MyReferralsAPIView.as_view(), name="referrals-my"),  #E
]
