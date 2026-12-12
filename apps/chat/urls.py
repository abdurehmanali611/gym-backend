from django.urls import path

from . import views

urlpatterns = [
    path("trainer/chats/", views.TrainerChatsView.as_view()),
    path("trainer/chats/broadcast/", views.TrainerBroadcastView.as_view()),
    path("trainer/chats/<int:member_id>/messages/", views.TrainerMessagesView.as_view()),
    path("trainer/chats/<int:member_id>/read/", views.TrainerReadView.as_view()),
    path("me/chat/", views.MyChatView.as_view()),
    path("me/chat/messages/", views.MyMessagesView.as_view()),
    path("me/chat/read/", views.MyReadView.as_view()),
]
