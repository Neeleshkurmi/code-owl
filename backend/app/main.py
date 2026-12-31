from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes.health import router as health_router
from app.core.config import settings
from app.api.routes.repositories import router as repositories_router
from app.api.routes.webhooks import router as webhook_router
from app.api.routes.billing import router as billing_router
from app.api.routes.billing import webhook_router as payment_webhook_router
from app.api.routes.installations import router as installations_router
from app.api.routes.auth import get_current_user, send_browsers_to_dashboard, router as auth_router
from app.api.routes.metrics import router as metrics_router

# The API docs cannot ask for a login, so they are off.
app = FastAPI(title=settings.app_name, docs_url=None, redoc_url=None, openapi_url=None)

raw_origins = [
    getattr(settings, 'frontend_dev_url', 'http://localhost:8080'),
    getattr(settings, 'frontend_prod_url', 'https://owl.neeleshdev.me'),
    'http://localhost:8080',
    'http://localhost:5173',
    'http://localhost:3000',
    'http://127.0.0.1:8080',
    'http://127.0.0.1:5173',
    'http://127.0.0.1:3000',
]
allowed_origins = list(dict.fromkeys(origin.rstrip('/') for origin in raw_origins if origin))

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=['*'],
    allow_headers=['*'],
)

app.add_exception_handler(HTTPException, send_browsers_to_dashboard)

login_required = [Depends(get_current_user)]

app.include_router(health_router, dependencies=login_required)
app.include_router(repositories_router, dependencies=login_required)
app.include_router(installations_router, dependencies=login_required)
app.include_router(billing_router, dependencies=login_required)

# These check the caller in their own way: the webhooks by the signature of
# GitHub or Razorpay, metrics by METRICS_TOKEN, and the login routes are how a user gets a token.
app.include_router(webhook_router)
app.include_router(payment_webhook_router)
app.include_router(metrics_router)
app.include_router(auth_router)

@app.get('/', dependencies=login_required)
def root():
    return {'message': f'{settings.app_name} is running'}
