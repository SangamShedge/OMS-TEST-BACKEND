"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from app.accounts.views import HealthPingAPIView

from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularSwaggerView,
    SpectacularRedocView,
)

urlpatterns = [
    path('admin/', admin.site.urls),

    # Load balancer / uptime check
    path("health/", HealthPingAPIView.as_view()),

    # Swagger Documentation
    path('api/schema/', SpectacularAPIView.as_view(), name='schema'),
    path('api/docs/', SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
    path('api/redoc/', SpectacularRedocView.as_view(url_name='schema'), name='redoc'),

    # Application APIs
    path('accounts/',include('app.accounts.urls')),
    path('clients/',include('app.clients.urls')),
    path('projects/',include('app.projects.urls')),
    path('employees/',include('app.employees.urls')),
    path('location_master/',include('app.location_master.urls')),
    path('payments/',include('app.payments.urls')),
    path('vendors/',include('app.vendors.urls')),
    path('expenses/',include('app.expenses.urls')),
    path('social_media/',include('app.social_media.urls')),
    path('attendance/', include("app.attendance.urls")),
    path('calendar/', include("app.calendar_app.urls")),
    path('leave/', include("app.leave.urls")),
    path("payroll/", include("app.payroll.urls")),
    path("disbursements/", include("app.disbursements.urls")),
    path("communications/", include("app.communications.urls")),
    path("recruitment/", include("app.recruitment.urls")),
    path("helpdesk/", include("app.helpdesk.urls")),
    path("assets/", include("app.assets.urls")),
    path("visitors/", include("app.visitors.urls")),
    path("reports/", include("app.reports.urls")),
    path("worklog/", include("app.worklog.urls")),
    path("gatepass/", include("app.gatepass.urls")),
    path("approvals/", include("app.approvals.urls")),
    path("tax/", include("app.tax.urls")),
    path("exits/", include("app.exits.urls")),
    path("support/", include("app.platform_support.urls")),
    path("loans/", include("app.loans.urls")),
    path("bonus/", include("app.bonus.urls")),
    path("audit/", include("app.audit.urls")),
    path("performance/", include("app.performance.urls")),
    path("storage/", include("app.storage_manager.urls")),
    path("engagement/", include("app.engagement.urls")),
    path("imports/", include("app.data_import.urls")),
    path("subscriptions/", include("app.subscriptions.urls")),
]
