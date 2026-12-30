from django.urls import path

from .views import (UndoAPIView, 
    CancelAPIView, ConfirmAPIView, DetailAPIView, ListAPIView, PreviewAPIView, ResultFileAPIView, TemplateAPIView,
)

# ---------------------------------------------------------------------------
# Data import (batch 51). kind EMPLOYEES (employee.update; logins + employee.create_user),
# LEAVE_BALANCES (settings.manage), SALARY (salary.assign).
# ---------------------------------------------------------------------------
urlpatterns = [
    path("templates/", TemplateAPIView.as_view()),        #A  perm: by kind  {kind} -> xlsx
    path("preview/", PreviewAPIView.as_view()),           #A  perm: by kind  multipart {kind, file, create_logins?}
    path("confirm/", ConfirmAPIView.as_view()),           #A  perm: by kind  {job_id} -> background
    path("cancel/", CancelAPIView.as_view()),             #A  perm: by kind  {job_id}
    path("list/", ListAPIView.as_view()),                 #A  perm: any import code  {kind?, status?, page?}
    path("detail/", DetailAPIView.as_view()),             #A  perm: by kind  {job_id}
    path("result-file/", ResultFileAPIView.as_view()),    #A  perm: by kind  {job_id} -> xlsx
    path("undo/", UndoAPIView.as_view()),                 #A  perm: expense.manage  batch 66 {job_id} (kind EXPENSES)
]
