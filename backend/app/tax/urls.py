from django.urls import path

from .views import (
    DeclarationDetailAPIView, DeclarationListAPIView, Form138APIView, MyDeclarationSaveAPIView, MyOverviewAPIView,
    MyProofUploadAPIView, MyRegimeAPIView, MyStatementAPIView, MyWorksheetAPIView, ProofReviewAPIView,
    RegimeSetAPIView, RuleListAPIView, RuleSaveAPIView, StatementAPIView, TaxSettingsAPIView, WorksheetAPIView,
)

# ---------------------------------------------------------------------------
# Income tax on salary (batch 30). tax_year = starting year (2026 = 2026-27), default the current one.
# ---------------------------------------------------------------------------
urlpatterns = [
    path("my/overview/", MyOverviewAPIView.as_view()),                    #E  declaration, regime, windows, sections
    path("my/regime/", MyRegimeAPIView.as_view()),                        #E  OLD | NEW while the regime window is open
    path("my/declaration/save/", MyDeclarationSaveAPIView.as_view()),     #E  items, rent, previous employer; submit
    path("my/proof/upload/", MyProofUploadAPIView.as_view()),             #E  multipart: item_id, file, proof_amount
    path("my/worksheet/", MyWorksheetAPIView.as_view()),                  #E  TDS working, old vs new
    path("my/statement/", MyStatementAPIView.as_view()),                  #E  PDF annual tax computation statement

    path("settings/", TaxSettingsAPIView.as_view()),                      #A  perm: tax.manage  windows + tds_mode
    path("declarations/list/", DeclarationListAPIView.as_view()),         #A  perm: tax.manage, tax.review_proofs (any)
    path("declarations/detail/", DeclarationDetailAPIView.as_view()),     #A  perm: tax.manage, tax.review_proofs (any)
    path("proofs/review/", ProofReviewAPIView.as_view()),                 #A  perm: tax.review_proofs  not own
    path("regime/set/", RegimeSetAPIView.as_view()),                      #A  perm: tax.manage  any time; lock / unlock
    path("worksheet/", WorksheetAPIView.as_view()),                       #A  perm: tax.manage
    path("statement/", StatementAPIView.as_view()),                       #A  perm: tax.manage  PDF
    path("form138/", Form138APIView.as_view()),                           #A  perm: tax.manage  quarter 1-4, format json | xlsx

    path("rules/list/", RuleListAPIView.as_view()),                       #SU
    path("rules/save/", RuleSaveAPIView.as_view()),                       #SU
]
