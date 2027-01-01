import hmac
from typing import Literal

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from support_ops.config import get_settings

ServiceRole = Literal["admin", "mcp"]

_bearer = HTTPBearer(auto_error=False)


def get_service_role(
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer),
) -> ServiceRole:
    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization bearer token.",
        )

    settings = get_settings()
    token = credentials.credentials

    if hmac.compare_digest(token, settings.api_admin_token):
        return "admin"
    if hmac.compare_digest(token, settings.api_mcp_token):
        return "mcp"

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid service credential.",
    )


def require_admin(role: ServiceRole = Depends(get_service_role)) -> ServiceRole:
    if role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This endpoint requires the admin service credential.",
        )
    return role
