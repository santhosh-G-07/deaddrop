from django.urls import path
from . import views

urlpatterns = [
    path('', views.landing, name='landing'),
    path('sw.js', views.service_worker, name='service_worker'),
    path('push-public-key/', views.push_public_key, name='push_public_key'),
    path('push-subscribe/', views.push_subscribe, name='push_subscribe'),
    path('push-unsubscribe/', views.push_unsubscribe, name='push_unsubscribe'),
    path('validate/', views.validate_code, name='validate_code'),
    path('rooms/', views.get_room_list, name='room_list'),
    path('update-room-name/', views.update_room_name, name='update_room_name'),
    path('update-room-code/', views.update_room_code, name='update_room_code'),
    path('update-room-members/', views.update_room_members, name='update_room_members'),
    path('delete-room/', views.delete_room, name='delete_room'),
    path('assets/', views.asset_list, name='asset_list'),
    path('upload-asset/', views.upload_asset, name='upload_asset'),
    path('download-asset/<int:asset_id>/', views.download_asset, name='download_asset'),
    path('message-updates/', views.message_updates, name='message_updates'),
    path('check-messages/', views.check_new_messages, name='check_messages'),
    path('board/', views.board, name='board'),
    path('task-board/', views.task_board, name='task_board'),
    path('create-task/', views.create_task, name='create_task'),
    path('update-task-status/', views.update_task_status, name='update_task_status'),
    path('add-task-update/', views.add_task_update, name='add_task_update'),
    path('logout/', views.logout_view, name='logout'),
]
