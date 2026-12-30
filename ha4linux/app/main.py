import logging
import os
import sys
from typing import Any, Optional

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from app.core.auth import Principal, TokenStore
from app.core.config import Settings
from app.core.registry import ModuleRegistry
from app.core.runtime_state import (
    load_message_history,
    load_runtime_state,
    record_authenticated_client,
)
from app.core.tls_info import CertificateInfo
from app.core.update_manager import UpdateManager

settings = Settings()
registry = ModuleRegistry(settings=settings)
registry.load()

API_VERSION = "0.7.0"
API_SCHEMA_VERSION = "1.2"
API_PLATFORM = "linux"
API_MIN_INTEGRATION_VERSION = "0.3.0"
API_MAX_INTEGRATION_VERSION = "0.6.x"

update_manager = UpdateManager(
    api_version=API_VERSION,
    enabled=settings.remote_update_enabled,
    readonly_mode=settings.readonly_mode,
    allow_in_readonly=settings.remote_update_allow_in_readonly,
    manifest_url=settings.remote_update_manifest_url,
    channel=settings.remote_update_channel,
    check_interval_sec=settings.remote_update_check_interval_sec,
    check_timeout_sec=settings.remote_update_check_timeout_sec,
    command_timeout_sec=settings.remote_update_command_timeout_sec,
    apply_command=settings.remote_update_apply_command,
    rollback_command=settings.remote_update_rollback_command,
)

token_store = TokenStore(settings.api_token, settings.api_tokens)
certificate = CertificateInfo(settings.tls_enabled, settings.tls_certfile)

app = FastAPI(title="HA4Linux", version=API_VERSION)


class ScopeForbidden(Exception):
    def __init__(self, principal: Principal, required: str) -> None:
        super().__init__(required)
        self.principal = principal
        self.required = required


@app.exception_handler(ScopeForbidden)
def _scope_forbidden(_: Request, exc: ScopeForbidden) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={
            "ok": False,
            "code": "forbidden_scope",
            "error": f"token '{exc.principal.name}' has scope '{exc.principal.scope}'; '{exc.required}' required",
            "required_scope": exc.required,
        },
    )

AUDIT_LOGGER = logging.getLogger("ha4linux.audit")
if not AUDIT_LOGGER.handlers:
    _audit_handler = logging.StreamHandler(sys.stderr)
    _audit_handler.setFormatter(logging.Formatter("%(name)s %(message)s"))
    AUDIT_LOGGER.addHandler(_audit_handler)
    AUDIT_LOGGER.setLevel(logging.INFO)
    AUDIT_LOGGER.propagate = False


def audit_actuator_action(
    client_host: Optional[str],
    actuator_id: str,
    action: str,
    params: dict[str, Any],
    result: dict[str, Any],
    token_name: str = "-",
) -> None:
    """Log who ran which action and the outcome; never the free-form parameters.

    The arguments of an order are closed: they are logged only as the helper resolved them.
    """
    target = ""
    if actuator_id == "tool_manager":
        name = "view" if action == "view" else "order" if action in {"order", "simulate_order"} else "task"
        target = f" tool={params.get('tool')!r} {name}={params.get(name)!r}"
    elif actuator_id == "plugin_manager":
        target = (
            f" plugin={params.get('plugin')!r} plugin_action={params.get('action')!r}"
            f" simulate={params.get('simulate') is True}"
        )
    if result.get("ok") and isinstance(result.get("arguments"), dict):
        target += f" arguments={result['arguments']!r}"
    AUDIT_LOGGER.info(
        "actuator=%s action=%s client=%s token=%s%s ok=%s code=%s",
        actuator_id,
        action,
        client_host or "-",
        token_name,
        target,
        bool(result.get("ok")),
        result.get("code") or "-",
    )


def require_auth(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    user_agent: Optional[str] = Header(default=None),
) -> Principal:
    principal = token_store.authenticate(authorization)
    if principal is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    record_authenticated_client(
        host=request.client.host if request.client else None,
        user_agent=user_agent,
        path=request.url.path,
    )
    return principal


def require_scope(scope: str):
    def dependency(principal: Principal = Depends(require_auth)) -> Principal:
        if not principal.allows(scope):
            raise ScopeForbidden(principal, scope)
        return principal

    return dependency


require_read = require_scope("read")
require_admin = require_scope("admin")


def require_local_request(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host not in {"127.0.0.1", "::1"}:
        raise HTTPException(status_code=403, detail="Local access only")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/v1/capabilities")
def capabilities(principal: Principal = Depends(require_read)) -> dict[str, Any]:
    return {
        "api_version": API_VERSION,
        "schema_version": API_SCHEMA_VERSION,
        "transport": "https" if settings.tls_enabled else "http",
        "platform": API_PLATFORM,
        "auth": {"token": principal.name, "scope": principal.scope},
        "tls": certificate.describe(),
        "plugins": {
            "contract": 1,
            "enabled": registry.plugins_client is not None,
        },
        "sensors": sorted(registry.sensors.keys()),
        "actuators": sorted(registry.actuators.keys()),
        "actuator_details": registry.actuator_capabilities(),
        "management": {
            "remote_update": {
                "enabled": settings.remote_update_enabled,
                "readonly_mode": settings.readonly_mode,
                "allow_in_readonly": settings.remote_update_allow_in_readonly,
                "channel": settings.remote_update_channel,
            }
        },
    }


@app.get("/v1/version")
def version(_: Principal = Depends(require_read)) -> dict[str, Any]:
    return {
        "api_version": API_VERSION,
        "schema_version": API_SCHEMA_VERSION,
        "platform": API_PLATFORM,
        "min_integration_version": API_MIN_INTEGRATION_VERSION,
        "max_integration_version": API_MAX_INTEGRATION_VERSION,
        "build": {
            "commit": os.getenv("HA4LINUX_BUILD_COMMIT", "unknown"),
            "date": os.getenv("HA4LINUX_BUILD_DATE", "unknown"),
            "channel": os.getenv("HA4LINUX_BUILD_CHANNEL", "stable"),
        },
    }


@app.get("/v1/sensors")
def sensors(_: Principal = Depends(require_read)) -> dict[str, Any]:
    return registry.collect_sensors()


@app.get("/v1/plugins")
def plugins(_: Principal = Depends(require_read)) -> dict[str, Any]:
    if registry.plugins_client is None:
        return {"enabled": False, "contract": 1, "plugins": [], "invalid": []}
    return {"enabled": True, **registry.plugins_client.view()}


@app.get("/v1/update/status")
def update_status(_: Principal = Depends(require_read)) -> dict[str, Any]:
    return update_manager.status()


@app.post("/v1/update/check")
def update_check(_: Principal = Depends(require_admin)) -> dict[str, Any]:
    return update_manager.check()


@app.post("/v1/update/apply")
def update_apply(
    payload: Optional[dict[str, Any]] = None,
    _: Principal = Depends(require_admin),
) -> dict[str, Any]:
    requested = payload or {}
    target_version = requested.get("target_version")
    return update_manager.apply(target_version=str(target_version).strip() if target_version else None)


@app.post("/v1/update/rollback")
def update_rollback(_: Principal = Depends(require_admin)) -> dict[str, Any]:
    return update_manager.rollback()


@app.get("/v1/tray/status")
def tray_status(_: None = Depends(require_local_request)) -> dict[str, Any]:
    return {
        "ok": True,
        "api_version": API_VERSION,
        "schema_version": API_SCHEMA_VERSION,
        "platform": API_PLATFORM,
        "bind_port": settings.bind_port,
        "tls_enabled": settings.tls_enabled,
        "readonly_mode": settings.readonly_mode,
        "last_authenticated_client": load_runtime_state().get("last_authenticated_client"),
        "capabilities": {
            "sensors": sorted(registry.sensors.keys()),
            "actuators": sorted(registry.actuators.keys()),
            "actuator_details": registry.actuator_capabilities(),
        },
        "message_count": len(load_message_history(limit=100)),
    }


@app.get("/v1/tray/messages")
def tray_messages(_: None = Depends(require_local_request)) -> dict[str, Any]:
    return {
        "ok": True,
        "messages": load_message_history(limit=50),
    }


@app.post("/v1/actuators/{actuator_id}/{action}")
def actuator_action(
    actuator_id: str,
    action: str,
    request: Request,
    payload: Optional[dict[str, Any]] = None,
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    params = payload or {}
    required = registry.required_scope(actuator_id, action, params)
    if not principal.allows(required):
        AUDIT_LOGGER.info(
            "actuator=%s action=%s client=%s token=%s denied scope=%s required=%s",
            actuator_id, action, request.client.host if request.client else "-",
            principal.name, principal.scope, required,
        )
        raise ScopeForbidden(principal, required)
    result = registry.execute_actuator(
        actuator_id=actuator_id,
        action=action,
        params=params,
    )
    audit_actuator_action(
        request.client.host if request.client else None,
        actuator_id,
        action,
        params,
        result,
        principal.name,
    )
    return result


if __name__ == "__main__":
    uvicorn_args: dict[str, Any] = {
        "app": app,
        "host": settings.bind_host,
        "port": settings.bind_port,
    }

    if settings.tls_enabled:
        uvicorn_args["ssl_certfile"] = settings.tls_certfile
        uvicorn_args["ssl_keyfile"] = settings.tls_keyfile

    uvicorn.run(**uvicorn_args)
