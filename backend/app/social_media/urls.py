from django.urls import path

from .views import (
    MetaConnectAPIView,
    MetaCallbackAPIView,
    SocialAccountListAPIView,
    SocialAccountActivateAPIView,
    SocialAccountDeactivateAPIView,
    SocialAccountDeleteAPIView,
    SocialAccountMediaListAPIView,
    SocialPostCreateAPIView,
    SocialPostListAPIView,
    SocialPostDetailAPIView,
    SocialPostUpdateAPIView,
    SocialPostDeleteAPIView,
    SocialPostPublishAPIView,
    SocialPostScheduleAPIView,
    SocialPostUnscheduleAPIView,
    SocialPublicationListAPIView,
    SocialPublicationDetailAPIView,
)

# ---------------------------------------------------------------------------
# Who calls what:
#   #SU  super admin (platform)        #A  organization admin side
#   #E   employee self-service         #PUB public (no token)   #DEV debug only
#   perm: <code>  enforced permission code (organization owner always passes;
#                 others need an access role that has the code)
# Batch 58b: every #A endpoint needs perm social.manage and the module "social_media", which is switched
# off for the whole platform by default (super admin: subscriptions/su/settings/ disabled_modules).
# Rows belong to the company (organization); rows from before are matched by created_by.
# ---------------------------------------------------------------------------
urlpatterns = [
    # META OAUTH
    path("meta/connect/", MetaConnectAPIView.as_view(), name="meta-connect"),                                    #A  perm: social.manage  GET -> authorization_url
    path("meta/callback/", MetaCallbackAPIView.as_view(), name="meta-callback"),                                 #PUB Meta OAuth redirect (signed state: user + company; perm social.manage)

    # SOCIAL ACCOUNTS
    path("accounts/list/", SocialAccountListAPIView.as_view(), name="social-account-list"),                      #A  perm: social.manage
    path("accounts/activate/", SocialAccountActivateAPIView.as_view(), name="social-account-activate"),          #A  perm: social.manage
    path("accounts/deactivate/", SocialAccountDeactivateAPIView.as_view(), name="social-account-deactivate"),    #A  perm: social.manage
    path("accounts/delete/", SocialAccountDeleteAPIView.as_view(), name="social-account-delete"),                #A  perm: social.manage
    path("accounts/media/list/",SocialAccountMediaListAPIView.as_view(),name="social-account-media-list"),       #A  perm: social.manage
    # SOCIAL POSTS
    path("posts/create/", SocialPostCreateAPIView.as_view(), name="social-post-create"),                         #A  perm: social.manage
    path("posts/list/", SocialPostListAPIView.as_view(), name="social-post-list"),                               #A  perm: social.manage
    path("posts/detail/", SocialPostDetailAPIView.as_view(), name="social-post-detail"),                         #A  perm: social.manage
    path("posts/update/", SocialPostUpdateAPIView.as_view(), name="social-post-update"),                         #A  perm: social.manage
    path("posts/delete/", SocialPostDeleteAPIView.as_view(), name="social-post-delete"),                         #A  perm: social.manage
    path("posts/publish/", SocialPostPublishAPIView.as_view(), name="social-post-publish"),                      #A  perm: social.manage
    path("posts/schedule/", SocialPostScheduleAPIView.as_view(), name="social-post-schedule"),                   #A  perm: social.manage
    path("posts/unschedule/", SocialPostUnscheduleAPIView.as_view(), name="social-post-unschedule"),             #A  perm: social.manage
    # PUBLICATIONS
    path("publications/list/", SocialPublicationListAPIView.as_view(), name="social-publication-list"),          #A  perm: social.manage
    path("publications/detail/", SocialPublicationDetailAPIView.as_view(), name="social-publication-detail"),    #A  perm: social.manage
]