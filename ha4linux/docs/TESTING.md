# Testing seguro (entorno HA productivo)

Objetivo: validar la API en `192.0.2.10` minimizando impacto en HA `192.0.2.20`.

## Fase 0: conectividad (no intrusiva)

Desde una maquina con red a ambos hosts:

```bash
ping -c 1 192.0.2.10
ping -c 1 192.0.2.20
nc -zv 192.0.2.10 8099
nc -zv 192.0.2.20 8123
```

## Fase 1: desplegar API en cliente Linux

En `192.0.2.10`, ejecutar con TLS y token:

```bash
docker run -d --name ha4linux \
  -p 8099:8099 \
  -e HA4LINUX_API_TOKEN='<TOKEN_SEGURA>' \
  -e HA4LINUX_TLS_ENABLED='true' \
  -e HA4LINUX_TLS_CERTFILE='/ssl/fullchain.pem' \
  -e HA4LINUX_TLS_KEYFILE='/ssl/privkey.pem' \
  -e HA4LINUX_ALLOWED_SESSION_USERS='usuario1,usuario2' \
  -v /ruta/certs:/ssl:ro \
  <imagen_ha4linux>:0.2.0
```

Nota: si aun no tienes PKI lista, para prueba puntual puedes usar `HA4LINUX_TLS_ENABLED='false'` solo en red aislada.

## Fase 2: smoke test (solo lectura por defecto)

Desde HA server (`192.0.2.20`) o desde otra maquina de admin:

```bash
cd /ruta/al/repo/ha-addons
./ha4linux/scripts/smoke_test_api.sh https://192.0.2.10:8099 '<TOKEN_SEGURA>' --insecure
```

- `--insecure` evita fallo por certificado no confiado durante pruebas.
- Sin `--with-actuation`, no ejecuta acciones intrusivas.

## Fase 3: prueba de actuador (controlada)

Solo cuando se autorice:

```bash
./ha4linux/scripts/smoke_test_api.sh https://192.0.2.10:8099 '<TOKEN_SEGURA>' --insecure --with-actuation
```

Esto intenta `terminate` de la sesion grafica activa.

## Recomendacion para HA productivo

- Primero integrar solo sensores (lectura).
- Actuadores deshabilitados hasta validar permisos y efectos.
- Ejecutar pruebas de actuacion fuera de horario de operacion.

## Pruebas automaticas de la integracion

- `tests/ha4linux/test_system_updates.py`: logica pura, sin Home Assistant (`python3 -m pytest`).
- `tests/ha4linux/test_plugins_helper.py`, `test_plugins_agent.py`: plugins (helper root con plugins reales en una carpeta temporal, cliente, actuador y registro).
- `tests/ha4linux/test_api_scopes.py`: tokens por alcance contra la API real; necesita FastAPI (`requirements.txt`), se omite sin el.
- `tests/ha4linux/test_ha_*.py`: con Home Assistant real en memoria. Se omiten si no esta instalado `pytest-homeassistant-custom-component`:

```bash
python3 -m venv .venv-ha && .venv-ha/bin/pip install pytest-homeassistant-custom-component
.venv-ha/bin/python -m pytest tests/ha4linux
```
