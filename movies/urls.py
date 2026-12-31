from django.urls import path
from . import views, tv_views

urlpatterns = [
    path('', views.index, name='movies_index'),
    path('health/', views.health_check, name='health_check'),
    path('search_ajax/', views.search_ajax, name='movies_search_ajax'),
    path('random_movie/', views.random_movie_ajax, name='random_movie_ajax'),
    path('movie/<int:movie_id>/detail/', views.movie_detail_ajax, name='movie_detail'),
    path('movie/<int:movie_id>/refresh/', views.movie_refresh_ajax, name='movie_refresh_ajax'),
    path('series/', tv_views.series_index, name='series_index'),
    path('series/search_ajax/', tv_views.series_search_ajax, name='series_search_ajax'),
    path('series/random/', tv_views.random_series_ajax, name='random_series_ajax'),
    path('series/<int:series_id>/detail/', tv_views.series_detail_ajax, name='series_detail'),
    path('series/<int:series_id>/refresh/', tv_views.series_refresh_ajax, name='series_refresh_ajax'),
    path('manage/', views.manage_dashboard, name='manage_dashboard'),
    path('manage/api/stats/', views.manage_stats_api, name='manage_stats_api'),
    path('manage/api/task/start/', views.manage_task_start_api, name='manage_task_start_api'),
    path('manage/api/task/status/', views.manage_task_status_api, name='manage_task_status_api'),
    path('manage/api/task/stop/', views.manage_task_stop_api, name='manage_task_stop_api'),
    path('manage/api/movies/', views.manage_movies_api, name='manage_movies_api'),
    path('manage/api/movies/batch_action/', views.manage_batch_action_api, name='manage_batch_action_api'),
    path('manage/api/database/export/', views.manage_database_export, name='manage_database_export'),
    path('manage/api/database/import/', views.manage_database_import, name='manage_database_import'),
    path('manage/api/sources/', views.manage_sources_api, name='manage_sources_api'),
    path('manage/api/sources/save/', views.manage_source_save_api, name='manage_source_save_api'),
    path('manage/api/sources/delete/', views.manage_source_delete_api, name='manage_source_delete_api'),
    path('manage/api/sources/test/', views.manage_source_test_api, name='manage_source_test_api'),
    path('manage/api/movie/<int:movie_id>/action/', views.manage_movie_action_api, name='manage_movie_action_api'),
]

