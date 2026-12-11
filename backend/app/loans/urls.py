from django.urls import path

from .views import (
    LoanCancelAPIView, LoanCreateAPIView, LoanDetailAPIView, LoanDisburseAPIView, LoanListAPIView, LoanPrepayAPIView,
    LoanReviewAPIView, LoanSkipAPIView, LoanSummaryAPIView, LoanWaiveAPIView, MyApplyAPIView, MyCancelAPIView,
    MyDetailAPIView, MyListAPIView, MyOptionsAPIView, MyPreviewAPIView, PolicyCreateAPIView, PolicyListAPIView,
    PolicyUpdateAPIView,
)

# Loans and salary advances (batch 39). Base: /loans/
urlpatterns = [
    # Employee self-service
    path("my/options/", MyOptionsAPIView.as_view()),                    #E  policies I can apply for + my limits
    path("my/preview/", MyPreviewAPIView.as_view()),                    #E  {policy_id, amount, installments} -> EMI, schedule, problems
    path("my/apply/", MyApplyAPIView.as_view()),                        #E  {policy_id, amount, installments, reason}
    path("my/list/", MyListAPIView.as_view()),                          #E  my loans / advances + outstanding
    path("my/detail/", MyDetailAPIView.as_view()),                      #E  {loan_id} schedule, repayments
    path("my/cancel/", MyCancelAPIView.as_view()),                      #E  {loan_id} pending only

    # Policies
    path("policies/list/", PolicyListAPIView.as_view()),                #A  perm: loan.view_all, loan.manage, loan.approve, loan.approve_final (any)
    path("policies/create/", PolicyCreateAPIView.as_view()),            #A  perm: loan.manage
    path("policies/update/", PolicyUpdateAPIView.as_view()),            #A  perm: loan.manage

    # Requests and loans
    path("list/", LoanListAPIView.as_view()),                           #A  perm: loan.view_all, loan.manage, loan.approve, loan.approve_final (any)
    path("detail/", LoanDetailAPIView.as_view()),                       #A  perm: loan.view_all, loan.manage, loan.approve, loan.approve_final (any)
    path("summary/", LoanSummaryAPIView.as_view()),                     #A  perm: loan.view_all, loan.manage, loan.approve, loan.approve_final (any)
    path("create/", LoanCreateAPIView.as_view()),                       #A  perm: loan.manage  on behalf of an employee
    path("review/", LoanReviewAPIView.as_view()),                       #A  perm: loan.approve, loan.approve_final  (approval engine LOAN)
    path("cancel/", LoanCancelAPIView.as_view()),                       #A  perm: loan.manage  pending / approved
    path("disburse/", LoanDisburseAPIView.as_view()),                   #A  perm: loan.manage  manual pay; direct pay: disbursements source LOAN
    path("skip/", LoanSkipAPIView.as_view()),                           #A  perm: loan.manage  {loan_id, installment_id}
    path("prepay/", LoanPrepayAPIView.as_view()),                       #A  perm: loan.manage  {loan_id, amount, paid_on, mode, reference}
    path("waive/", LoanWaiveAPIView.as_view()),                         #A  perm: loan.manage  {loan_id, note}
]
