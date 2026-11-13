from django.urls import path
from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("login/", views.portal_login, name="login"),
    path("logout/", views.portal_logout, name="logout"),
    path("register/", views.portal_register, name="register"),
    path("register/pending/", views.registration_pending, name="registration_pending"),
    # 5.2.5 Product Catalog (Grid/Tile) & 5.2.6 Product Detail
    path("products/", views.product_catalog, name="product_catalog"),
    path("products/<uuid:product_id>/", views.product_detail, name="product_detail"),
    # 5.2.8 Unified Global Search
    path("search/", views.global_search, name="global_search"),
    # Documents Library & 5.2.7 Modernized Document Experience (Inline Preview + Download)
    path("documents/", views.document_library, name="document_library"),
    path("documents/<uuid:doc_id>/download/", views.download_document, name="download_document"),
    path("documents/<uuid:doc_id>/preview/", views.preview_document, name="preview_document"),
    # Batch Number Search & Certificate Access
    path("batch-search/", views.batch_search, name="batch_search"),
    path("batch/<uuid:batch_id>/certificate/", views.download_certificate, name="download_certificate"),
    path("batch/<uuid:batch_id>/preview/", views.preview_certificate, name="preview_certificate"),
    # Entity-Based LP User Approvals
    path("approvals/", views.approval_dashboard, name="approval_dashboard"),
    path("approvals/<uuid:user_id>/approve/", views.approve_user, name="approve_user"),
    path("approvals/<uuid:user_id>/reject/", views.reject_user, name="reject_user"),
    path("approvals/<uuid:user_id>/toggle/", views.toggle_user_active, name="toggle_user_active"),
]
