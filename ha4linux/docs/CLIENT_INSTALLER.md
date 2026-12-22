# Instalador cliente API (Linux)

Este proyecto incluye un instalador multi-distro para desplegar el cliente HA4Linux como servicio `systemd`.

## Soporte

- Debian
- Raspbian (Raspberry Pi OS)
- Red Hat / Rocky / Alma (dnf/yum)
- openSUSE
- Arch Linux

## Instalacion directa (recomendada para MVP)

En la maquina cliente Linux (por ejemplo `192.0.2.10`):


```bash
cd /ruta/ha-addons/ha4linux
sudo ./packaging/common/install-client.sh
```

Esto realiza:

- Instalacion de dependencias
- Creacion de usuario/grupo `ha4linux`
- Instalacion en `/opt/ha4linux`
- Config estructurada en `/etc/ha4linux/config.json`
- Bootstrap minimo en `/etc/ha4linux/ha4linux.env`
- TLS autofirmado en `/etc/ha4linux/certs`
- Politicas de apps en `/etc/ha4linux/policies/apps.json`
  - Se crea vacio por defecto (`{\"apps\": []}`); anade solo las apps que quieras controlar.
- Servicio `systemd` `ha4linux.service`
- Drop-in gestionado en `/etc/systemd/system/ha4linux.service.d/10-ha4linux-managed.conf`
- Politica `sudoers` limitada para `loginctl`, `systemctl/kill`, mensajeria X11, updates y `VBoxManage`
- Agente grafico opcional `ha4linux-tray` en `/opt/ha4linux/tray`
- Entrada autostart global en `/etc/xdg/autostart/ha4linux-tray.desktop`

## Ajustes post-instalacion

Editar configuracion principal:

```bash
sudo nano /etc/ha4linux/config.json
```

Bloques relevantes del JSON:

- `modules.raid.enabled`
- `modules.virtualbox.enabled`
- `modules.virtualbox.user`
- `actuators.virtualbox.enabled`
- `actuators.message.enabled`
- `actuators.message.allowed_targets`
- `actuators.virtualbox.allowed_actions`
- `actuators.virtualbox.allowed_vms`
- `actuators.virtualbox.start_type`
- `actuators.virtualbox.switch_turn_off_action`
- `modules.virtualbox.status_cache_ttl_sec`
- `modules.virtualbox.status_stale_ttl_sec`
- `modules.virtualbox.failure_backoff_min_sec`
- `modules.virtualbox.failure_backoff_max_sec`
- `modules.services.enabled`
- `modules.services.watchlist`
- `modules.tools.enabled`, `modules.tools.allowed`, `modules.tools.search_paths`, `modules.tools.cache_sec` (ver `TOOLS.md`)
- `actuators.tools.enabled`, `actuators.tools.allowed_actions`, `actuators.tools.logs_max_lines`, `actuators.tools.logs_max_bytes`
- `modules.network.include_interfaces`
- `modules.network.exclude_interfaces`
- `modules.network.aggregate_mode`
- `modules.filesystem.enabled`
- `modules.filesystem.exclude_types`
- `modules.filesystem.exclude_mounts`
- `modules.system_info.enabled`
- `modules.system_info.updates_enabled`
- `modules.system_info.updates_check_interval_sec`
- `modules.system_info.updates_command_timeout_sec`
- `modules.system_info.updates_max_packages`
- `readonly_mode`

Ejemplo:

```json
{
  "api": {
    "bind_port": 8099,
    "token": "CAMBIAR_TOKEN"
  },
  "modules": {
    "network": {
      "enabled": true,
      "include_interfaces": ["enp1s0", "bond0"],
      "exclude_interfaces": ["docker*", "veth*"],
      "aggregate_mode": "selected"
    },
    "raid": {
      "enabled": true
    },
    "virtualbox": {
      "enabled": true,
      "user": "ignacio",
      "status_cache_ttl_sec": 30,
      "status_stale_ttl_sec": 900,
      "failure_backoff_min_sec": 30,
      "failure_backoff_max_sec": 300
    },
    "services": {
      "enabled": true,
      "watchlist": ["apache2.service", "mariadb.service", "docker.service"]
    }
  },
  "actuators": {
    "message": {
      "enabled": true,
      "allowed_targets": ["broadcast", "x11"]
    },
    "virtualbox": {
      "enabled": true,
      "allowed_actions": ["start", "acpi_shutdown", "savestate"],
      "allowed_vms": ["vm-lab", "12345678-1234-1234-1234-123456789abc"],
      "start_type": "headless",
      "switch_turn_off_action": "acpi_shutdown"
    }
  },
  "readonly_mode": false
}
```

Fallback legacy por entorno:

- `HA4LINUX_CONFIG_FILE=/etc/ha4linux/config.json`
- Cualquier `HA4LINUX_*` antigua sigue funcionando como fallback si el valor no esta en JSON

Variables de update remoto (opcional, desactivado por defecto):

- `HA4LINUX_REMOTE_UPDATE_ENABLED=true|false`
- `HA4LINUX_REMOTE_UPDATE_MANIFEST_URL=https://.../manifest.json`
- `HA4LINUX_REMOTE_UPDATE_CHANNEL=stable`
- `HA4LINUX_REMOTE_UPDATE_CHECK_INTERVAL_SEC=1800`
- `HA4LINUX_REMOTE_UPDATE_CHECK_TIMEOUT_SEC=10`
- `HA4LINUX_REMOTE_UPDATE_COMMAND_TIMEOUT_SEC=300`
- `HA4LINUX_REMOTE_UPDATE_APPLY_COMMAND=/opt/ha4linux/update/ha4linux-update-apply`
- `HA4LINUX_REMOTE_UPDATE_ROLLBACK_COMMAND=/opt/ha4linux/update/ha4linux-update-rollback`
- `HA4LINUX_REMOTE_UPDATE_ALLOW_IN_READONLY=false`

Variables de updates del sistema:

- `HA4LINUX_SENSORS_SYSTEM_INFO=true|false`
- `HA4LINUX_SYSTEM_UPDATES_ENABLED=true|false`
- `HA4LINUX_SYSTEM_UPDATES_CHECK_INTERVAL_SEC=86400`
- `HA4LINUX_SYSTEM_UPDATES_COMMAND_TIMEOUT_SEC=60`
- `HA4LINUX_SYSTEM_UPDATES_MAX_PACKAGES=25`

Variables de mensajeria:

- `HA4LINUX_ACTUATOR_MESSAGE=true|false`
- `HA4LINUX_MESSAGE_ALLOWED_TARGETS=broadcast,x11`

Notas operativas:

- El check de paquetes pendientes se ejecuta en segundo plano y se cachea; no bloquea `GET /v1/sensors`.
- Hasta completar el primer refresh valido, el host devolvera `updates_state=checking`.
- El modulo `virtualbox` cachea el inventario de VMs, aplica backoff exponencial y sirve cache estale controlada cuando `VBoxManage` falla, para no degradar Home Assistant.
- La mensajeria `broadcast` usa `wall`.
- La mensajeria `x11` necesita `loginctl` y al menos `notify-send` o `xmessage` instalados en el host destino.

## Icono de bandeja

El instalador copia un agente grafico opcional:

- `/opt/ha4linux/tray/ha4linux-tray`
- `/etc/xdg/autostart/ha4linux-tray.desktop`

El agente se ejecuta como el usuario de escritorio en el siguiente inicio de sesion grafica. No forma parte de `ha4linux.service` y no necesita privilegios root.

Funciones actuales:

- Muestra estado local del API.
- Muestra version de la API.
- Muestra ultimo cliente autenticado observado por el servicio, normalmente la IP de Home Assistant.
- Muestra contador de mensajes recibidos.
- Permite abrir los ultimos mensajes registrados por `message_dispatcher`.

Requisitos:

- Sesion grafica con area de notificacion.
- Python 3 con PyQt5 disponible en el sistema.

Compatibilidad esperada:

- KDE/openSUSE: `QSystemTrayIcon` funciona con el area de notificacion de Plasma.
- Raspberry Pi OS/Raspbian con LXDE/LXPanel: funciona si `lxpanel` esta ejecutandose y el panel tiene plugin `tray`.

Si no hay area de notificacion disponible, el agente avisa al arrancar y el servicio API sigue funcionando sin cambios.

Endpoints locales usados por el tray:

- `GET https://127.0.0.1:8099/v1/tray/status`
- `GET https://127.0.0.1:8099/v1/tray/messages`

Estos endpoints solo aceptan peticiones desde localhost.

Formato minimo de manifest para update remoto con instalacion:

```json
{
  "version": "0.5.10",
  "changelog_url": "https://github.com/ikseth/ha-addons/releases/tag/ha4linux-api-v0.5.10",
  "asset_url": "https://raw.githubusercontent.com/ikseth/ha-addons/main/ha4linux/update-assets/ha4linux-client-update-0.5.10.tar.gz",
  "sha256": "..."
}
```

Tambien se admite formato por canales:

```json
{
  "channels": {
    "stable": {
      "version": "0.5.10",
      "changelog_url": "https://github.com/ikseth/ha-addons/releases/tag/ha4linux-api-v0.5.10",
      "asset_url": "https://raw.githubusercontent.com/ikseth/ha-addons/main/ha4linux/update-assets/ha4linux-client-update-0.5.10.tar.gz",
      "sha256": "..."
    }
  }
}
```

El instalador cliente deja preparados por defecto los helpers:

- `/opt/ha4linux/ha4linux-message-root.py`
- `/opt/ha4linux/ha4linux-tools-root.py` (herramientas; necesita PyYAML del sistema, que el instalador instala salvo con `--skip-deps`)
- `/opt/ha4linux/update/ha4linux-update-apply`
- `/opt/ha4linux/update/ha4linux-update-rollback`
- `/opt/ha4linux/update/ha4linux-update-apply-root.py`
- `/opt/ha4linux/update/ha4linux-update-rollback-root.py`
- `/opt/ha4linux/update/ha4linux-update-apply-worker.py`
- `/opt/ha4linux/update/ha4linux-update-rollback-worker.py`
- `/opt/ha4linux/update/ha4linux-venv.py`

Flujo esperado:

- HA detecta una version nueva via `/v1/update/status`
- HA invoca `/v1/update/apply`
- El helper root lanza un worker transitorio con `systemd-run`, fuera del sandbox de `ha4linux.service`
- El host descarga el artefacto desde GitHub, valida `sha256`, crea backup y reinstala
- `ha4linux.service` se reinicia de forma controlada mediante una unidad transitoria diferida gestionada por `systemd`
- Si la instalacion falla, se restaura el backup automaticamente

El instalador y los workers usan `python -m pip`. Si `.venv/bin/python` y `python -m pip --version` funcionan, instalan los requisitos en ese entorno. Si el venv esta roto, crean otro junto a el con `python3` (minimo 3.9), instalan los requisitos y solo entonces lo sustituyen. Si la preparacion falla, conservan el venv anterior.

La copia incluye `app`, `tray`, `update`, `requirements.txt`, el icono y los helpers de mensajes y de herramientas (este desde 0.5.19) en `/opt/ha4linux`; `/etc/ha4linux`; la entrada de autoinicio; la unidad y el drop-in de systemd; y la regla sudoers. Al restaurar solo se tocan las rutas que contiene la copia (las copias hechas por workers anteriores a 0.5.18 cubren menos rutas, y lo que no esta en la copia se deja como esta). `app`, `tray` y `update`, si estan en la copia, se sustituyen por completo para retirar ficheros nuevos. La configuracion y el directorio de drop-ins se copian encima para conservar otros ficheros del usuario. El venv no se copia: se valida o reconstruye con el helper.

El worker usado al aplicar una version es el que ya esta instalado en el host. La restauracion ampliada de 0.5.18 protege las actualizaciones posteriores a la instalacion de 0.5.18; el instalador del bundle 0.5.18 ya corrige el venv durante el salto a esta version.

La actualizacion remota ejecuta el instalador con `--skip-deps`: al pasar a 0.5.19 por esa via no se instala PyYAML. Si vas a activar las herramientas, instala antes el paquete de la distribucion (`zypper install python3-PyYAML`, `apt-get install python3-yaml`, ...). Sin el, el sensor `tools` sale como no disponible y lo dice.

Preflight de update remoto:

- Antes de exponer `supports_apply=true`, la API valida prerequisitos operativos.
- Si el host esta arrancado sobre un snapshot Btrfs, si `/` no es escribible o si no existe `systemd-run`, la API bloquea el `apply` y expone el motivo.
- La actualizacion ya no reescribe de forma ciega `ha4linux.service`; el unit base se preserva y la evolucion del servicio se gestiona mediante el drop-in administrado.
- Compatibilidad heredada: si un host `0.5.6/0.5.7` ejecuta el instalador desde el sandbox antiguo y no puede escribir en `/etc/systemd/system`, el instalador preserva la definicion `systemd` existente y completa el salto a la nueva generacion del updater.

Para `modules.virtualbox.enabled=true` con `modules.virtualbox.user` distinto de `ha4linux`,
el instalador deja configurada una regla `sudoers` para `VBoxManage` limitada a:

- `list`
- `showvminfo --machinereadable`
- `startvm --type`
- `controlvm acpipowerbutton`
- `controlvm savestate`
- `controlvm poweroff`
- `controlvm reset`

Reiniciar servicio:

```bash
sudo systemctl restart ha4linux.service
sudo systemctl status ha4linux.service
```

## Desinstalacion

```bash
sudo ./packaging/common/uninstall-client.sh
```

## Paquetes nativos

### Debian / Raspbian (.deb)

Requisitos de build: `dpkg-deb`, `jq`.

```bash
cd /ruta/ha-addons/ha4linux
./packaging/scripts/build-deb.sh
sudo dpkg -i ./packaging/ha4linux-client_0.5.10_$(dpkg --print-architecture).deb
```

### Red Hat / openSUSE (.rpm)

Requisitos de build: `rpmbuild`, `jq`.

```bash
cd /ruta/ha-addons/ha4linux
./packaging/scripts/build-rpm.sh
sudo rpm -Uvh ./packaging/ha4linux-client-*.rpm
```

### Arch Linux (.pkg.tar.*)

Requisitos de build: `makepkg`.

```bash
cd /ruta/ha-addons/ha4linux
./packaging/scripts/build-arch.sh
sudo pacman -U ./packaging/ha4linux-client-*.pkg.tar.*
```

## Flags utiles del instalador

- `--skip-deps`: no instala dependencias (pensado para postinst de paquetes).
- `--no-start`: instala archivos pero no arranca servicio.

Ejemplo:

```bash
sudo ./packaging/common/install-client.sh --skip-deps --no-start
```
