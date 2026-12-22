from django.urls import path

from .views import (
    ChallanDeleteAPIView, ChallanListAPIView, ChallanSaveAPIView, Form138ReturnAPIView, StatementsBulkAPIView,
    StatementsEmailAPIView,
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

    # Batch 58: TDS challans, quarterly return file, bulk statements
    path("challans/list/", ChallanListAPIView.as_view()),                 #A  perm: tax.manage  {tax_year?, quarter?}
    path("challans/save/", ChallanSaveAPIView.as_view()),                 #A  perm: tax.manage  {challan_id?, month YYYY-MM, bsr_code, deposit_date, challan_serial, tax_amount, surcharge?, cess?, interest?, fee?, other?, minor_head?, is_book_entry?, note?}
    path("challans/delete/", ChallanDeleteAPIView.as_view()),             #A  perm: tax.manage  {challan_id}
    path("form138/return/", Form138ReturnAPIView.as_view()),              #A  perm: tax.manage  {tax_year, quarter, format json | xlsx} deductor + challans + annexures + warnings
    path("statements/bulk/", StatementsBulkAPIView.as_view()),            #A  perm: tax.manage  {tax_year, employee_ids?} -> ZIP of PDFs (max 500)
    path("statements/email/", StatementsEmailAPIView.as_view()),          #A  perm: tax.manage  {tax_year, employee_ids?, message?}

    path("rules/list/", RuleListAPIView.as_view()),                       #SU
    path("rules/save/", RuleSaveAPIView.as_view()),                       #SU
]
