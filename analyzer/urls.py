from django.urls import path
from . import views

urlpatterns = [
    path('chat/', views.chat_workspace_view, name='chat_workspace'),
    path('chat/<int:conversation_id>/status/', views.chat_conversation_status_api, name='chat_conversation_status'),
    path('projects/', views.project_list_view, name='project_list'),
    path('projects/workspace/', views.project_workspace_view, name='project_workspace'),
    path('projects/<int:project_id>/setup/', views.project_setup_view, name='project_setup'),
    path('projects/<int:project_id>/', views.project_detail_view, name='project_detail'),
    path('projects/<int:project_id>/chat-upload-start/', views.chat_upload_start_api, name='chat_upload_start'),
    path('projects/<int:project_id>/chat-upload-chunk/', views.chat_upload_chunk_api, name='chat_upload_chunk'),
    path('projects/<int:project_id>/delete/', views.delete_project_view, name='delete_project'),
    path('projects/<int:project_id>/status/', views.upload_status_api, name='upload_status'),
    path('projects/<int:project_id>/delete/<int:upload_id>/', views.delete_upload_view, name='delete_upload'),
    path('projects/<int:project_id>/bulk-delete/', views.bulk_delete_uploads_view, name='bulk_delete_uploads'),
    path('projects/<int:project_id>/download/', views.download_report_view, name='download_report'),
    path('projects/<int:project_id>/account/<int:account_id>/edit/', views.edit_account_view, name='edit_account'),
    path('projects/<int:project_id>/account/<int:account_id>/delete/', views.delete_account_view, name='delete_account'),
    path('bank-accounts/', views.bank_account_list_view, name='bank_account_list'),
    path('api/global-status/', views.global_upload_status_api, name='global_upload_status'),
]

