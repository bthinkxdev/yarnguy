from django.urls import path

from shipnext.views import shipnext_callback

app_name = "shipnext"

urlpatterns = [
    path("webhook/", shipnext_callback, name="webhook-any"),
    path("webhook/<str:order_ref>/", shipnext_callback, name="webhook"),
    #Ship Next calls /shipnext/webhook with no trailing slash. APPEND_SLASH would answer a POST
    #with a 301, which clients replay as a GET (405) and the update is lost. Serve the slash-less
    #forms directly, exactly like the Delhivery callback does.
    path("webhook", shipnext_callback, name="webhook-any-no-slash"),
    path("webhook/<str:order_ref>", shipnext_callback, name="webhook-no-slash"),
]
