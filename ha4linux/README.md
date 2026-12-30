# HA4Linux Workstation API Add-on

Add-on modular para Home Assistant orientado a monitorizacion y control operativo de sistemas Linux tratados como un dispositivo con entidades.

## Estado actual

Version funcional `0.7.0` con:

Changelog 0.7.0: vistas, ordenes y servicios permanentes de las herramientas. Una herramienta puede ensenar vistas (`<vista>.view`, un JSON que ella escribe; token `read`), admitir ordenes con argumentos cerrados (`<orden>.order`, token `action`) y publicar el estado de sus servicios permanentes (lecturas `service`). Las ordenes vienen cerradas: se permiten una a una en `actuators.tools.allowed_orders`, y el helper root comprueba que el ejecutable y sus carpetas solo los puede cambiar root. `simular_antes` y `aviso` en el manifiesto, para la confirmacion del cliente. `api_version` y `schema_version` (1.2) en `capabilities`. Home Assistant no cambia. Contrato en `docs/TOOLS.md` y `docs/ha4/PLUGINS.md`.

Changelog 0.6.1: datos de inventario, sin privilegios y solo añadiendo campos. `network` da por interfaz `mac`, `state` y `addresses` (familia, direccion, prefijo y ambito, desde `ip -json address`; sin `ip`, la MAC y el estado salen de `/sys/class/net` y no hay `addresses`). Sensor nuevo `hardware` (activo por defecto, `modules.hardware.enabled`): modelo de CPU, fabricante, producto, placa y BIOS de `/sys/class/dmi/id` (sin numeros de serie del equipo), hora de arranque y discos fisicos con `lsblk` (modelo, tamaño, numero de serie, giratorio o no, transporte). Lo estatico se cachea 5 minutos. Lo que necesita root (modulos de memoria, SMART) queda fuera. Home Assistant no cambia.

Changelog 0.6.0: plugins de sensores y actuadores (contrato 1 de la familia ha4, `docs/ha4/PLUGINS.md` en la raiz del repositorio): un manifiesto `ha4-plugin.yaml` y ejecutables que devuelven JSON, en `/etc/ha4linux/plugins.d/`, con comprobacion de dueño y permisos antes de cada ejecucion, sensores con la cuenta sin privilegios `ha4plugin`, tiempo maximo y limite de salida; acciones solo con lista blanca a traves de un helper root. Sensor `plugins`, `GET /v1/plugins` y actuador `plugin_manager`; las herramientas de 0.5.19 aparecen como plugins de tipo `tool` (el sensor `tools` y `tool_manager` no cambian). Tokens por alcance (`read`, `action`, `admin`) guardados como hash; el token de siempre conserva todo. `schema_version` 1.1 con `platform: "linux"`. Caducidad y huella del certificado propio en `capabilities.tls`. Plugin de ejemplo en `plugin-examples/heartbeat-file`. Home Assistant no cambia.

Changelog 0.5.19: herramientas (servicios descritos por un manifiesto `herramienta.yaml`). Sensor `tools` con sus tareas, ultimo estado y programacion, y actuador `tool_manager` para lanzar una tarea, simularla, activar o desactivar su temporizador y leer sus registros, a traves de un helper root con lista de herramientas permitidas. Desactivado por defecto; Home Assistant no cambia. Auditoria de las acciones de los actuadores en el registro del servicio. Contrato en `docs/TOOLS.md`.

Changelog 0.5.18: progreso de actualizacion remota en Home Assistant hasta confirmar la version; instalacion de requisitos con `python -m pip` y sustitucion segura de venvs rotos; copia y restauracion ampliadas del worker. El worker de aplicacion ya instalado ejecuta el salto a 0.5.18, por lo que la nueva restauracion protege desde la siguiente actualizacion.

La version 0.5.16 del agente se omite para alinear la numeracion con la integracion.

- Sensores base: `cpu_load`, `memory`, `network`.
- Sensores de infraestructura: `raid_mdstat`, `virtualbox`, `services`.
- Sensor de almacenamiento local: `filesystem` (sin FS de red por defecto).
- Sensor de sistema: `system_info` (distro/kernel/gestor de paquetes y updates pendientes cacheadas).
- Sensor de inventario: `hardware` (CPU, equipo, placa y BIOS, arranque y discos fisicos; desde 0.6.1).
- Sensor modular de politicas de apps: `app_policies`.
- Actuador de sesion grafica: `session_manager` (`status`, `activate`, `terminate`).
- Actuador modular de politicas de apps: `app_policy` (`status`, `allow`, `block`, `enforce`, `reload`).
- Actuador de mensajeria: `message_dispatcher` (`send`) con rutas configurables `broadcast` y `x11`.
- Agente grafico opcional de bandeja (`ha4linux-tray`) para estado local y mensajes en sesiones KDE/LXDE compatibles.
- Plugins (opcional y desactivado por defecto): sensor `plugins`, `GET /v1/plugins` y actuador `plugin_manager` (`status`, `invoke`). Contrato en `../docs/ha4/PLUGINS.md`.
- Tokens por alcance (`read`, `action`, `admin`) ademas del token de siempre; ver `../docs/ha4/PLUGINS.md`, seccion 11.
- Herramientas (opcional y desactivado por defecto): sensor `tools` y actuador `tool_manager` (`status`, `run`, `simulate`, `enable_schedule`, `disable_schedule`, `logs`, `view`, `order`, `simulate_order`). Ver `docs/TOOLS.md`.
- Actuador de VirtualBox: `virtualbox_manager` (`status`, `start`, `acpi_shutdown`, `savestate`, con acciones peligrosas opt-in).
- Robustez de VirtualBox: cache de estado, backoff exponencial y circuit breaker para evitar que un `VBoxManage` degradado arrastre el poll de HA.
- Gestion remota de actualizaciones (opcional y desactivada por defecto): `/v1/update/*`.
- Ultima milla de actualizacion remota: manifiesto con artefacto y checksum, helper local con backup y rollback.
- Seguridad de transporte: TLS configurable (`tls_enabled`, `tls_certfile`, `tls_keyfile`).
- Seguridad de API: token Bearer (`api_token`).
- Configuracion estructurada por JSON en cliente Linux, con compatibilidad hacia atras para `env`.
- Modo de solo lectura para entornos criticos (`readonly_mode`).

## Entidades objetivo en Home Assistant

- Un host Linux = `device`.
- Sensores = entidades de telemetria.
- Actuadores = entidades tipo switch/button o servicios cuando la accion requiere payload libre.

## Control de apps (declarativo)

El control es generico por politica declarativa (JSON), no hardcodeado a una app concreta.
Por defecto, el instalador crea `apps.json` vacio y solo se exponen controles para apps que declares explicitamente.

Ruta por defecto en add-on:

- `/data/app_policies.json`

Ruta por defecto en instalador Linux:

- `/etc/ha4linux/policies/apps.json`

Ejemplo de politica (opcional):

```json
{
  "apps": [
    {
      "id": "kodi",
      "process_names": ["kodi.bin", "kodi"],
      "service_names": [],
      "executable_paths": ["/usr/lib/aarch64-linux-gnu/kodi/kodi.bin"],
      "allowed": true,
      "action_on_block": "disable_exec",
      "monitor_only": false
    }
  ]
}
```

Semantica:

- `allowed=true`: la app esta permitida.
- `allowed=false`: la app queda bloqueada.
- `action_on_block=terminate`: termina procesos detectados.
- `action_on_block=stop_service`: intenta parar servicios declarados via `sudo -n systemctl stop`.
- `action_on_block=disable_exec`: elimina los bits de ejecucion de los binarios declarados en `executable_paths`, termina procesos ya activos y restaura el modo original al volver a `allowed=true`.
- `executable_paths`: rutas absolutas de binarios reales. Para Kodi suele ser mas robusto usar `kodi.bin` que el lanzador `/usr/bin/kodi`.
- `monitor_only=true`: solo monitoriza, sin aplicar bloqueo.

## API basica

- `GET /health`
- `GET /v1/version`
- `GET /v1/capabilities`
- `GET /v1/sensors`
- `GET /v1/plugins`
- `GET /v1/update/status`
- `POST /v1/update/check`
- `POST /v1/update/apply`
- `POST /v1/update/rollback`

### Unidades systemd vigiladas

El sensor `services` de `/v1/sensors` conserva `name`, `exists`, `load_state`,
`active_state`, `sub_state`, `is_active`, `is_failed` y `status`. Cada unidad
existente añade `unit_type`, `result`, `last_run_start`, `last_run_end`,
`last_exit_status`, `last_trigger` y `next_trigger`. Las fechas son ISO 8601 UTC;
los valores desconocidos o no aplicables son `null`. Los servicios usan
`last_run_start`, `last_run_end` y `last_exit_status`; los timers usan
`last_trigger` y `next_trigger`. `next_trigger` solo tiene valor en timers de
calendario (`OnCalendar=`); en timers monotonicos (`OnBootSec=`,
`OnUnitActiveSec=`...) systemd no publica una hora de reloj y queda `null`.
La bandeja (`/v1/tray/status`) no cambia.

`last_trigger` indica el ultimo disparo del timer, no la finalizacion ni el
exito del servicio asociado. El `result` del timer describe al propio timer.
Systemd puede perder los timestamps `ExecMain*` del servicio al descargar la
unidad (GC), hacer `daemon-reload` o reiniciar. Para un latido persistente
entre reinicios, vigila un timer con `Persistent=true`. Un servicio en `failed`
permanece cargado y permite detectar el fallo mediante `active_state` y
`result` mientras nadie ejecute `systemctl reset-failed`. Esa orden devuelve
`active_state` a `inactive` y `result` a `success`, pero conserva
`last_run_start`, `last_run_end` y `last_exit_status` de la ultima ejecucion
mientras la unidad siga cargada (verificado con systemd 258). Para detectar un
fallo aunque se haya hecho `reset-failed`, considera tambien
`last_exit_status` distinto de `0`. Recuperar fallos historicos despues de
perderse el estado queda fuera de alcance.

Ejemplo generico de latido mediante el atributo del sensor de estado:

```yaml
template:
  - binary_sensor:
      - name: "Backup heartbeat overdue"
        state: >
          {% set t = state_attr('sensor.myhost_service_backup_timer', 'last_trigger') %}
          {{ t is none or (now() - as_datetime(t)) > timedelta(days=3) }}
```

Si activas la entidad `Service backup.timer Last Run`, que viene desactivada
por defecto, puedes usar su estado timestamp:

```yaml
template:
  - binary_sensor:
      - name: "Backup heartbeat overdue"
        state: >
          {% set t = states('sensor.myhost_service_backup_timer_last_run') %}
          {{ t in ['unknown', 'unavailable'] or (now() - as_datetime(t)) > timedelta(days=3) }}
```
- `POST /v1/actuators/session_manager/status`
- `POST /v1/actuators/session_manager/activate`
- `POST /v1/actuators/session_manager/terminate`
- `POST /v1/actuators/app_policy/status`
- `POST /v1/actuators/app_policy/allow`
- `POST /v1/actuators/app_policy/block`
- `POST /v1/actuators/app_policy/enforce`
- `POST /v1/actuators/app_policy/reload`
- `POST /v1/actuators/message_dispatcher/send`
- `POST /v1/actuators/virtualbox_manager/status`
- `POST /v1/actuators/virtualbox_manager/start`
- `POST /v1/actuators/virtualbox_manager/acpi_shutdown`
- `POST /v1/actuators/virtualbox_manager/savestate`
- `POST /v1/actuators/virtualbox_manager/poweroff`
- `POST /v1/actuators/virtualbox_manager/reset`
- `POST /v1/actuators/tool_manager/{status,run,simulate,enable_schedule,disable_schedule,logs,view,order,simulate_order}` (ver `docs/TOOLS.md`)
- `POST /v1/actuators/plugin_manager/{status,invoke}` (ver `../docs/ha4/PLUGINS.md`)

`GET /v1/version` expone metadatos de version y rango de compatibilidad de la integracion HA:

- `api_version`
- `schema_version`
- `min_integration_version`
- `max_integration_version`
- `build` (`commit`, `date`, `channel`)

`/v1/update/*` permite comprobacion/aplicacion de updates desde HA bajo estas condiciones:

- `HA4LINUX_REMOTE_UPDATE_ENABLED=true`
- `HA4LINUX_REMOTE_UPDATE_MANIFEST_URL` configurada
- `HA4LINUX_REMOTE_UPDATE_APPLY_COMMAND` (para instalar) y opcionalmente `...ROLLBACK_COMMAND`

Por seguridad:

- Esta funcionalidad esta desactivada por defecto.
- Si `readonly_mode=true`, update/rollback quedan bloqueados salvo que `HA4LINUX_REMOTE_UPDATE_ALLOW_IN_READONLY=true`.

`filesystem` expone por mountpoint:

- `used_percent`
- `used_gib`
- `free_gib`

`system_info` expone:

- distribucion Linux detectada via `/etc/os-release`
- version y codename de la distribucion
- kernel y arquitectura
- gestor de paquetes detectado
- numero de updates de sistema pendientes y preview de paquetes

La comprobacion de updates de sistema se ejecuta localmente en el host y se cachea por defecto durante 24 horas para evitar sondeos pesados en cada poll de Home Assistant. El refresco se lanza en segundo plano para no bloquear `GET /v1/sensors`; mientras no exista una muestra valida, el estado expuesto sera `checking`. La deteccion actual es best effort para `apt`, `dnf`, `yum`, `zypper` y `pacman/checkupdates`.

Con filtros configurables:

- `HA4LINUX_FILESYSTEM_EXCLUDE_TYPES`
- `HA4LINUX_FILESYSTEM_EXCLUDE_MOUNTS`

`network` expone:

- Contadores agregados RX/TX (`total_*` y `*_kib_window`).
- Contadores diferenciados por interfaz en `interfaces`.
- Desde 0.6.1, por interfaz: `mac`, `state` (`up`, `down`, `lowerlayerdown`...) y `addresses` (lista de `family`, `address`, `prefix` y `scope`). Si `ip` no esta disponible, `addresses` no aparece (no se sabe), que no es lo mismo que una lista vacia (no tiene).
- Seleccion declarativa de interfaces via `include_interfaces` y `exclude_interfaces`.
- Modo de agregado `selected|all` para decidir si el resumen usa solo las interfaces elegidas o todas las disponibles.

`message_dispatcher` acepta payload JSON con:

- `message` requerido
- `title` opcional
- `targets` opcional (`broadcast`, `x11`)

Semantica de entrega:

- `broadcast`: usa `wall`.
- `x11`: intenta `notify-send` sobre sesiones graficas activas y cae a `xmessage` si existe X11 pero no hay daemon de notificaciones disponible.
- Si hay varias sesiones graficas activas, la entrega se intenta en todas.

## Modelo de configuracion

En cliente Linux la configuracion principal pasa a ser JSON estructurado en:

- `/etc/ha4linux/config.json`

El servicio `systemd` mantiene un bootstrap minimo en:

- `/etc/ha4linux/ha4linux.env`

## Agente de bandeja

El cliente Linux puede instalar un agente grafico de usuario, separado del servicio principal, para mostrar un icono de bandeja con estado basico:

- version de API
- ultimo Home Assistant autenticado visto por el servicio
- contador e historial corto de mensajes recibidos
- estado local del API

El agente usa PyQt5 y se arranca mediante `/etc/xdg/autostart/ha4linux-tray.desktop` en sesiones graficas con area de notificacion.

Precedencia efectiva:

- variables `HA4LINUX_*`
- `config.json`
- defaults internos

## Requisitos para acciones privilegiadas

### Sesion grafica

```sudoers
Cmnd_Alias HA4LINUX_SESSION = /usr/bin/loginctl activate *, /usr/bin/loginctl terminate-session *
ha4linux ALL=(root) NOPASSWD: HA4LINUX_SESSION
Defaults:ha4linux !requiretty
```

### Politicas de apps

```sudoers
Cmnd_Alias HA4LINUX_APPS = /usr/bin/systemctl stop *, /bin/kill -15 *, /bin/kill -9 *, /usr/bin/kill -15 *, /usr/bin/kill -9 *, /bin/chmod *, /usr/bin/chmod *
ha4linux ALL=(root) NOPASSWD: HA4LINUX_APPS
Defaults:ha4linux !requiretty
```

Para `action_on_block=disable_exec`, el instalador cliente incluye tambien `chmod` limitado al alias `HA4LINUX_APPS`.
El servicio gestionado permite escritura en `/usr/bin`, `/usr/local/bin` y `/usr/lib` para que `ProtectSystem=full` no bloquee el cambio de permisos.
Si una politica apunta a binarios fuera de esas rutas, anade un drop-in systemd especifico con `ReadWritePaths=<directorio-del-binario>`.

### Plugins

```sudoers
Cmnd_Alias HA4LINUX_PLUGINS = /opt/ha4linux/ha4linux-plugins-root.py *
ha4linux ALL=(root) NOPASSWD: HA4LINUX_PLUGINS
```

El helper comprueba dueño y permisos de cada plugin y lee la politica de `/etc/ha4linux/config.json`.
Detalle en `../docs/ha4/PLUGINS.md`.

### Herramientas

```sudoers
Cmnd_Alias HA4LINUX_TOOLS = /opt/ha4linux/ha4linux-tools-root.py *
ha4linux ALL=(root) NOPASSWD: HA4LINUX_TOOLS
```

El helper solo acepta un verbo y nombres validados, y aplica la politica de `/etc/ha4linux/config.json`
(herramientas permitidas y acciones). Detalle en `docs/TOOLS.md`.

### Mensajeria X11

La ruta `x11` usa un helper local con privilegios para inspeccionar sesiones graficas y ejecutar la entrega con el usuario de escritorio correspondiente. El instalador cliente copia este helper y ajusta `sudoers` automaticamente.

## Notas de despliegue

- Si `tls_enabled=true`, los ficheros de certificado deben existir.
- En Home Assistant Add-on se mapea `/ssl` de solo lectura para usar certificados del sistema.
- El control de sesiones depende de disponer de `loginctl` y permisos de sistema adecuados en el entorno donde corra el API.
- La mensajeria `broadcast` depende de `wall`.
- La mensajeria `x11` requiere `loginctl` y al menos una de estas utilidades en el host Linux: `notify-send` o `xmessage`.

## Instalador Linux cliente

Se incluye instalador multi-distro y empaquetado nativo en:

- `packaging/common/install-client.sh`
- `packaging/scripts/build-deb.sh`
- `packaging/scripts/build-rpm.sh`
- `packaging/scripts/build-arch.sh`

Guia: `docs/CLIENT_INSTALLER.md`.
