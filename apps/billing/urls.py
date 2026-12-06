from django.urls import path

from . import views

app_name = "billing"
urlpatterns = [
    path("", views.billing_home, name="home"),
    path("pricing/", views.pricing, name="pricing"),
    path("pricing/modal/", views.pricing_modal, name="pricing_modal"),
    path("checkout/", views.checkout, name="checkout"),
    path("razorpay/callback/", views.razorpay_callback, name="razorpay_callback"),
    path("status/", views.subscription_status, name="status"),
    path("cancel/", views.cancel_subscription, name="cancel"),
    path("portal/", views.customer_portal, name="portal"),
    path("invoices/<int:pk>/", views.invoice_download, name="invoice"),
    path("webhooks/razorpay/", views.razorpay_webhook, name="webhook_razorpay"),
    path("webhooks/stripe/", views.stripe_webhook, name="webhook_stripe"),
]
