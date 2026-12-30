# Contrato de plugins de la familia ha4 (contrato 1)

Documento común de los agentes ha4 (`ha4linux`, `ha4win` y los que vengan). Define cómo un servicio enseña
a su agente lo que hay que vigilar y lo que se puede hacer con él **sin cambiar el código del agente**.

- **Implementado en:** ha4linux 0.6.0 ([detalles](#implementación-en-ha4linux)). Las vistas, las órdenes y los
  servicios permanentes de las herramientas (sección 9), desde 0.7.0.
- **Especificado para:** ha4win ([qué tiene que hacer](#especificación-para-ha4win)), pendiente de implementar.

## 1. Idea

- **Un solo agente por equipo.** El agente pone el canal (API `v1`, TLS, tokens), la seguridad y este contrato.
  No lleva código de ninguna aplicación concreta.
- **Lo propio de cada servicio viaja con el servicio,** como un plugin: un manifiesto y unos ejecutables que
  devuelven JSON. Sirve cualquier lenguaje (shell, Python, PowerShell, un binario).
- **Hay dos tipos de plugin:**
  - **`exec`:** una carpeta con `ha4-plugin.yaml` (secciones 2 a 6);
  - **`tool`:** una herramienta descrita por `herramienta.yaml`, el sensor `tools` de ha4linux 0.5.19
    ([TOOLS.md](../../ha4linux/docs/TOOLS.md)). Es el mismo contrato visto desde aquí (sección 9).
- **Plugins de dispositivo:** un plugin puede leer un equipo que no tiene agente (BMC, SAI, enchufe, cortafuegos,
  SNMP) desde un ha4 que hace de pasarela (sección 10).

Tiene la misma idea que los *local checks* de Checkmk, los `UserParameter` de Zabbix, el `exec` de Telegraf o
los plugins de Nagios, y que los `sensors/` y `devices/` del cyclops original.

## 2. Un plugin `exec`

```text
<carpeta de plugins>/<nombre>/
  ha4-plugin.yaml        manifiesto
  bin/...                ejecutables (los que cite el manifiesto)
  ...                    lo que necesiten (bibliotecas, plantillas)
```

- `<nombre>`: `^[a-z0-9][a-z0-9-]{0,62}$`, igual que el campo `name` del manifiesto.
- **La configuración de cada instalación va aparte,** nunca dentro del plugin: direcciones, umbrales o
  credenciales. Así el plugin es el mismo en todos los equipos. El agente le pasa la ruta (sección 5).

## 3. Manifiesto `ha4-plugin.yaml`

```yaml
contract: 1                      # obligatorio
name: ups-office                 # obligatorio, igual que la carpeta
version: 1.2.0
description: SAI de la oficina
platforms: [linux]               # linux | windows; si se omite, la del agente que lo lee
target:
  kind: device                   # host (por defecto) | device (sección 10)
  device_type: ups               # texto libre, solo descriptivo
privileged: false                # sección 7
collect:                         # obligatorio si hay sensores
  command: [bin/collect]         # lista; el programa, relativo a la carpeta del plugin
  interval: 60s                  # por defecto 60 s; mínimo 10 s, máximo 1 d
  timeout: 10s                   # por defecto 10 s; el agente lo recorta a 30 s
sensors:                         # lo que puede devolver collect
  - name: battery                # ^[a-z0-9][a-z0-9_-]{0,62}$
    description: carga de la batería
    unit: "%"
actions:
  - name: self-test              # ^[a-z0-9][a-z0-9-]{0,62}$
    description: prueba de batería
    command: [bin/act, self-test]
    modifies: true               # cambia algo fuera del plugin (por defecto true)
    simulable: true              # admite --simulate (por defecto false)
    timeout: 60s                 # por defecto 60 s; el agente lo recorta a 300 s
```

Reglas:

- **Duraciones:** un entero en segundos o un texto con `s`, `m`, `h` o `d` (`90s`, `5m`, `1d`).
- **Órdenes:** una lista de textos, sin shell. El primer elemento es una ruta relativa a la carpeta del plugin y
  no puede salir de ella. Los demás son argumentos fijos.
- **Las acciones no reciben parámetros** en el contrato 1 (`params` está reservado; un manifiesto que lo use se
  rechaza). Lo que se pide desde fuera es solo «esta acción de este plugin» y, si se puede, «simulada».
- **Un manifiesto que no cumple deja fuera el plugin entero** (`manifest_invalid`), nunca a los demás.
- Los campos desconocidos se ignoran, para que versiones posteriores del contrato puedan añadir campos.

## 4. Lo que devuelve `collect`

El programa escribe **un único JSON** en la salida estándar y termina con código 0:

```json
{
  "contract": 1,
  "readings": [
    {"sensor": "battery", "status": "ok", "value": 97, "summary": "carga completa",
     "metrics": {"runtime_s": 3120}},
    {"sensor": "battery", "instance": "ups-2", "status": "fail", "value": 12, "summary": "batería agotada"}
  ]
}
```

| Campo | Obligatorio | Qué es |
|---|---|---|
| `sensor` | sí | uno de los sensores declarados en el manifiesto |
| `instance` | no | para varias lecturas del mismo sensor (un fichero, un disco, un SAI): `^[A-Za-z0-9][A-Za-z0-9_.:@/+-]{0,63}$`; la pareja `sensor` + `instance` no se repite |
| `status` | sí | uno de los estados comunes (sección 6) |
| `value` | no | número, booleano, `null` o texto de hasta 512 caracteres |
| `summary` | no | texto corto para una persona (hasta 512 caracteres) |
| `metrics` | no | objeto plano: claves `^[a-z0-9][a-z0-9_-]{0,62}$` y valores escalares; hasta 50 |

- La unidad no viaja en la lectura: la pone el agente desde el manifiesto.
- **Lecturas malas no tumban las buenas.** Si una lectura no cumple, el agente la descarta o la marca con
  `status: "error"` y lo apunta en `problems`. El resto se publica.
- Como mucho 500 lecturas por ejecución y 64 KiB de salida (el administrador puede ajustar la salida entre 4 y
  256 KiB).
- La salida de errores (`stderr`) no forma parte del contrato. El agente guarda su última línea como pista si el
  plugin falla.

## 5. Ejecución

El agente ejecuta cada orden así:

- **Sin shell,** con la carpeta del plugin como directorio de trabajo y la entrada estándar cerrada.
- **Con un entorno limpio:** solo `PATH` del sistema, `LC_ALL`/`LANG` `C.UTF-8`, `TZ=UTC` y estas variables:

  | Variable | Valor |
  |---|---|
  | `HA4_PLUGIN_CONTRACT` | `1` |
  | `HA4_PLUGIN_NAME` | nombre del plugin |
  | `HA4_PLUGIN_DIR` | carpeta del plugin |
  | `HA4_PLUGIN_PLATFORM` | `linux` o `windows` |
  | `HA4_PLUGIN_CONFIG` | ruta del fichero de configuración de esta instalación, si existe |
  | `HA4_PLUGIN_SIMULATE` | solo en acciones: `1` si es una simulación, `0` si no |

- **Con tiempo máximo:** si se pasa, el agente mata el plugin **y todos sus procesos hijos** y lo da como
  `timeout`.
- **Con límite de salida:** si escribe más de lo permitido, el agente lo mata y lo da como `output_too_large`.
- **`collect` no se lanza en cada consulta.** El agente guarda la última lectura y la renueva en segundo plano
  como mucho una vez por `interval`, mientras alguien consulte. Las consultas nunca esperan a un plugin.

## 6. Estados comunes

Los seis estados del cyclops original, en minúsculas:

| Estado | Sentido | Ejemplo |
|---|---|---|
| `ok` | bien | la copia de anoche terminó |
| `up` | en marcha o accesible | el servicio responde |
| `mark` | atención, sin ser un fallo | la copia lleva 30 h sin hacerse; aviso de mantenimiento |
| `check` | indeterminado o en curso | no se puede leer todavía; la tarea se está ejecutando |
| `fail` | fallo funcional | la última ejecución terminó con error |
| `down` | caído o ausente | el equipo no responde; el fichero no existe |

El agente añade **`error`** cuando el plugin no cumple el contrato. Ese estado no es una lectura del equipo: dice
que hay que arreglar el plugin.

## 7. Seguridad

Un plugin es código que ejecuta el agente. Estas reglas son obligatorias en cualquier agente de la familia:

1. **Solo el administrador escribe plugins.** La carpeta de plugins, cada plugin, cada fichero y todas las
   carpetas superiores son del administrador del sistema y nadie más puede escribirlos. No se admiten enlaces
   simbólicos ni ficheros con setuid/setgid. Se comprueba **antes de cada ejecución**; si falla, ese plugin
   queda en `error` con el código `insecure` y no se ejecuta.
2. **Los plugins se activan uno a uno,** por configuración del agente. Por defecto, ninguno. Existe la opción
   «todos los que pasen las comprobaciones».
3. **Los sensores corren con una cuenta sin privilegios,** propia de los plugins y distinta de la del agente, para
   que un sensor no pueda leer el token del agente. Un plugin que necesite privilegios lo declara
   (`privileged: true`) **y además** el administrador lo autoriza en la configuración. Si solo lo declara, queda
   en `error` (`privileged_not_allowed`).
4. **Las acciones solo se ejecutan si la configuración las permite** (lista blanca por plugin y acción). Corren con
   privilegios, a través del mecanismo de órdenes fijas del agente, y nunca reciben órdenes ni parámetros libres.
5. **La política la lee el componente privilegiado del agente de un fichero del administrador,** nunca de quien
   llama ni de variables de entorno.
6. **Cada acción queda en la auditoría** del agente: quién (cliente y nombre del token), qué plugin y acción, si
   fue simulada y el resultado.
7. **La configuración de cada plugin** (sección 2) también tiene que ser del administrador y no escribible por
   otros. Si guarda credenciales, el administrador decide quién la lee.

## 8. Cómo se ve en la API `v1`

Solo se añaden cosas; nada de lo que ya había cambia.

### Sensor `plugins` (`GET /v1/sensors`)

Mismo envoltorio que el resto de sensores (`enabled`, `available`, `data`). `data`:

```json
{
  "status": "ok",
  "contract": 1,
  "refresh_in_progress": false,
  "refreshed_at": "2026-12-22T20:00:00+00:00",
  "plugins_total": 2,
  "plugins_error": 0,
  "readings_total": 4,
  "readings_problem": 1,
  "readings_attention": 0,
  "plugins": [
    {
      "name": "heartbeat-file",
      "kind": "exec",
      "version": "1.0.0",
      "description": "...",
      "target": {"kind": "host"},
      "privileged": false,
      "privileged_allowed": false,
      "collect": {"interval": 60, "timeout": 10},
      "sensors": [{"name": "age", "description": "...", "unit": "s"}],
      "actions": [{"name": "selftest", "description": "...", "modifies": false, "simulable": true,
                   "timeout": 10, "allowed": true}],
      "status": "ok",
      "error": null,
      "collected_at": "2026-12-22T20:00:03+00:00",
      "duration_ms": 41,
      "readings": [{"sensor": "age", "instance": "nightly-backup", "status": "ok", "value": 3600,
                    "unit": "s", "summary": "...", "metrics": {}}],
      "problems": []
    }
  ],
  "invalid": [{"name": "otro", "kind": "exec", "code": "insecure", "reason": "..."}],
  "policy": {"module_enabled": true, "actuator_enabled": true, "allowed": ["*"], "...": "..."},
  "tools": {"status": "ok", "error": null}
}
```

- `status` de la lista: `loading` (todavía sin inventario), `ok`, `stale` (falló el último inventario: se sirven
  los datos anteriores con `error` y `error_code`) o `error` (nunca hubo inventario).
- `status` de cada plugin: `pending` (aún sin leer), `ok` (la última ejecución cumplió el contrato) o `error` (con
  `error.code` y `error.message`). El estado de lo vigilado está en cada lectura.
- `readings_problem` cuenta las lecturas en `fail`, `down` o `error`; `readings_attention`, las de `mark` o
  `check`.
- `actions[].allowed` dice si la configuración de este equipo permite la acción. Se publican también las que no.
- Las órdenes (`command`) nunca se publican.

### `GET /v1/plugins`

El mismo contenido, más `enabled`. Con los plugins desactivados devuelve
`{"enabled": false, "contract": 1, "plugins": [], "invalid": []}`.

### Actuador `plugin_manager`

`POST /v1/actuators/plugin_manager/<acción>`:

| Acción | Cuerpo | Alcance (sección 11) | Qué hace |
|---|---|---|---|
| `status` | `{}` o `{"plugin": "x", "refresh": true}` | `read` | la vista; con `refresh`, lee el plugin `exec` en el momento |
| `invoke` | `{"plugin": "x", "action": "y", "simulate": false}` | `action` (`read` para `<tarea>.logs` y `<vista>.view`) | ejecuta una acción declarada y permitida |

Respuesta de `invoke` en un plugin `exec`:

```json
{"ok": true, "action": "invoke", "plugin": "x", "plugin_action": "y", "simulated": false,
 "requested_at": "...", "summary": "...", "data": {}, "duration_ms": 812}
```

En un plugin `tool`, la respuesta es la de `tool_manager` ([TOOLS.md](../../ha4linux/docs/TOOLS.md)) más
`action: "invoke"`, `plugin`, `plugin_action`, `simulated` y `tool_action`, que es la acción de `tool_manager` que
se ejecutó (`run`, `simulate`, `logs`…).

- **La acción escribe** un JSON `{"ok": <bool>, "summary": "...", "data": {...}}` y termina con código 0. Si el
  plugin dice `ok: false`, la respuesta lleva `code: "action_failed"` y el `summary` como `error`.
- **Las acciones `exec` son síncronas,** con su tiempo máximo (como mucho 300 s). Lo que tarda más se monta como
  herramienta (tipo `tool`), que se lanza con systemd y no se espera.
- **Con `simulate: true`,** la orden recibe además el argumento `--simulate` y `HA4_PLUGIN_SIMULATE=1`. Solo en
  acciones `simulable: true`.

Códigos de error (`code`) de los plugins y de `invoke`:

| Código | Significado |
|---|---|
| `disabled` | módulo o actuador de plugins desactivado |
| `plugin_not_allowed` / `plugin_not_found` | el plugin no está permitido o no existe |
| `action_not_allowed` / `action_not_found` | la acción no está en la lista blanca o el plugin no la declara |
| `not_simulable` | la acción no admite simulación |
| `invalid_argument` | nombres no válidos o parámetros que el contrato no admite |
| `argument_not_allowed` | una orden de una herramienta con un valor fuera de su lista, su rango o su vista |
| `not_found` / `invalid_name` | la carpeta del plugin no existe o su nombre no es válido |
| `manifest_invalid` | manifiesto ilegible o que no cumple la sección 3 |
| `insecure` | dueño, permisos, enlaces o setuid incorrectos (sección 7) |
| `privileged_not_allowed` | el plugin pide privilegios y el administrador no los ha dado |
| `user_missing` | no existe la cuenta sin privilegios de los plugins |
| `timeout` / `output_too_large` | se pasó de tiempo o de salida (sección 5) |
| `plugin_failed` / `exec_failed` | terminó con código distinto de 0 / no se pudo lanzar |
| `invalid_output` | la salida no es el JSON de las secciones 4 u 8 |
| `action_failed` | la acción se ejecutó y dijo `ok: false` |
| `helper_failed` / `helper_timeout` | falló el componente privilegiado del agente |
| `forbidden_scope` | el token no tiene alcance para eso (HTTP 403, sección 11) |

## 9. Tipo `tool`: las herramientas como plugins

Las herramientas con `herramienta.yaml` (servicios con tareas programadas por systemd,
[TOOLS.md](../../ha4linux/docs/TOOLS.md)) aparecen en la misma lista con `kind: "tool"`:

- **Un sensor, `task`, con una lectura por tarea** (`instance` = nombre de la tarea):

  | Situación de la tarea | `status` |
  |---|---|
  | la tarea o su simulación se está ejecutando | `check` |
  | el servicio está en `failed` o el último estado dice `fallo` | `fail` |
  | el último estado dice `ok` | `ok` |
  | el último estado dice `omitido` u `ocupado` | `mark` |
  | sin estado todavía | `check` |
  | la tarea no es válida (unidades mal declaradas) | `error` |

  `value` es el `resultado` del estado, `summary` su `resumen` y `metrics` sus `metricas` escalares.
- **Acciones `<tarea>.run`, `<tarea>.enable_schedule`, `<tarea>.disable_schedule` y `<tarea>.logs`.**
  `<tarea>.run` con `simulate: true` es la simulación de la herramienta. `<tarea>.logs` admite `lines` y solo
  necesita alcance `read`.
- **Vistas** (0.7.0): el plugin lleva `views` (`name`, `description`). `<vista>.view` devuelve en `data` el JSON que
  escribe la herramienta, y solo necesita alcance `read`.
- **Órdenes** (0.7.0): una acción `<orden>.order` por cada orden que se puede pedir, con `arguments` (lo que admite).
  Se piden con `"arguments": {"<nombre>": "<valor>"}` y siempre con alcance `action`, también simuladas. `allowed` es
  `false` mientras el administrador no la permita en `actuators.tools.allowed_orders`.
- **`simulate_first` y `notice`** (0.7.0), en `<tarea>.run` y `<orden>.order`: si el cliente tiene que exigir una
  simulación previa, y una frase para su pregunta de confirmación. El agente los publica y no los impone.
- **Servicios permanentes** (0.7.0): un sensor `service` con una lectura por servicio (`instance` = su nombre) y
  estado `up`, `check`, `fail` o `down`. `value` es el estado en systemd. No tienen acciones.
- **Las tareas las controla el mismo código y la misma política que en 0.5.19.** El sensor `tools` y el actuador
  `tool_manager` siguen igual, como vista de compatibilidad.
- Si un plugin `exec` y una herramienta se llaman igual, gana el `exec` y la herramienta sale en `invalid` con
  `name_conflict`.

## 10. Plugins de dispositivo (capa de consulta)

Un plugin con `target.kind: device` lee un equipo **que no tiene agente** desde un ha4 que hace de pasarela: un
BMC por IPMI o Redfish, un SAI, un enchufe inteligente, un cortafuegos, cualquier cosa por SNMP. En el contrato 1
solo se especifica; no hay ninguno implementado.

- **Usa el mismo contrato:** el mismo manifiesto, el mismo JSON y los mismos estados.
- **La dirección y las credenciales del equipo van en la configuración del plugin,** nunca en el manifiesto.
  - En ha4linux: `/etc/ha4linux/plugins.conf.d/<nombre>.json`.
  - Si un plugin vigila varios equipos, cada uno es una `instance`.
- **`down`** quiere decir que el equipo no responde. **`error`** sigue siendo que el plugin no cumple.
- **El agente pasarela no sabe qué es un SAI:** publica lo que declara el plugin. Quien lo consume (Home Assistant,
  cyclops) ve en `target` que la lectura es de otro equipo.
- **Si necesita privilegios** (por ejemplo, IPMI local), se aplica la regla 3 de la sección 7.
- **Una lectura que tarda** (SNMP lento) se ajusta con `collect.timeout` y `collect.interval`. Si no cabe en
  30 s, el plugin tiene que guardar un estado propio con systemd y que `collect` solo lo lea.

## 11. Tokens por alcance

Cada token tiene un alcance. Cada alcance incluye al anterior:

| Alcance | Qué permite |
|---|---|
| `read` | Todos los `GET` (`/v1/version`, `/v1/capabilities`, `/v1/sensors`, `/v1/plugins`, `/v1/update/status`). Las acciones `status` de cualquier actuador. `logs` y `view` de `tool_manager`; `<tarea>.logs` y `<vista>.view` de `plugin_manager` |
| `action` | Además, el resto de acciones de los actuadores (`POST /v1/actuators/...`) |
| `admin` | Además, `POST /v1/update/check`, `/v1/update/apply` y `/v1/update/rollback` |

- **El token de siempre** (`api.token` en ha4linux) **conserva todo**: es `admin`. Home Assistant no cambia nada.
- **Los tokens nuevos se guardan como hash SHA-256,** con un nombre. El token en claro solo se ve al crearlo.
- **Toda comparación de tokens es en tiempo constante.**
- **Fuera de alcance:** HTTP `403` con
  `{"ok": false, "code": "forbidden_scope", "error": "...", "required_scope": "action"}`. Un token que no existe
  sigue recibiendo `401`.
- **Un actuador que no existe** exige alcance `action`: con un token `read` también da `403`.
- `GET /v1/capabilities` dice con qué token y alcance se pregunta:
  `"auth": {"token": "monitor-read", "scope": "read"}`. El token antiguo se llama `legacy`.
- **La auditoría apunta el nombre del token** en cada acción y en cada intento denegado.

## 12. Certificado del agente

`GET /v1/capabilities` publica el certificado TLS del propio agente:

```json
"tls": {"enabled": true, "available": true, "subject_cn": "host", "san": [],
        "not_after": "2027-03-07T10:00:00+00:00", "days_remaining": 74, "expiring": false,
        "warning_days": 30, "sha256": "AB:CD:..."}
```

- Si faltan menos de `warning_days` días, `expiring` pasa a `true` y el agente lo avisa en su registro una vez al
  día.
- **Al renovar el certificado, cambia `sha256`.** Quien haya fijado la huella (*pinning*) tiene que actualizarla.
  `sha256` aquí es informativo: un cliente que fija la huella la compara con la que ve en la conexión TLS.

## 13. Versiones y compatibilidad

- **Contrato de plugins:** `contract: 1` en el manifiesto, en la salida de `collect` y en la vista. Añadir campos
  opcionales no cambia el número; cambiar el sentido de uno, sí.
- **API `v1`:** ha4linux 0.6.0 pasa a `schema_version` `1.1` y publica `platform: "linux"`, como ya hacía ha4win.
  ha4linux 0.7.0, a `1.2`. Solo se añaden campos, acciones y rutas.
- **Qué admite un agente** se ve en `api_version` y `schema_version`, en `GET /v1/version` y, desde 0.7.0, también en
  `GET /v1/capabilities`.
- **Home Assistant:** la integración no crea entidades para `plugins` ni `plugin_manager` (los ignora, como
  `tools`). Las entidades de plugins en HA son una mejora aparte.

## Implementación en ha4linux

Desde 0.6.0. Desactivado por defecto.

### Dónde y con qué permisos

| Qué | Dónde | Dueño y permisos |
|---|---|---|
| Plugins | `/etc/ha4linux/plugins.d/<nombre>/` | `root:root`, carpetas 755, ficheros 644 y ejecutables 755 |
| Configuración de cada plugin | `/etc/ha4linux/plugins.conf.d/<nombre>.json` | `root`, sin escritura para grupo ni otros; `root:ha4plugin 640` si la lee un sensor |
| Componente privilegiado | `/opt/ha4linux/ha4linux-plugins-root.py` | `root`, 755; `sudoers`: `ha4linux ALL=(root) NOPASSWD: /opt/ha4linux/ha4linux-plugins-root.py *` |
| Cuenta de los sensores | `ha4plugin` | usuario del sistema, sin login ni carpeta personal, fuera del grupo `ha4linux` |
| Tokens por alcance | `api.tokens` de `/etc/ha4linux/config.json` | `root:ha4linux 640`; se gestionan con `/opt/ha4linux/ha4linux-token.py` |

El instalador crea las carpetas, la cuenta y la línea de `sudoers`. Instalar un plugin es copiar su carpeta con
esos permisos (`install -d -m 755`, `install -m 644` y `install -m 755`), activarlo en la configuración y reiniciar
el agente.

### Configuración (`/etc/ha4linux/config.json`)

```json
{
  "api": {"token": "...", "tokens": [{"name": "monitor-read", "sha256": "...", "scope": "read"}]},
  "modules": {
    "plugins": {
      "enabled": false,
      "allowed": [],
      "privileged": [],
      "user": "ha4plugin",
      "max_output_bytes": 65536,
      "inventory_sec": 300
    }
  },
  "actuators": {
    "plugins": {"enabled": false, "allowed_actions": {"heartbeat-file": ["selftest"]}}
  }
}
```

- `modules.plugins.enabled`: publica el sensor `plugins` y `GET /v1/plugins`.
- `modules.plugins.allowed`: nombres de plugin permitidos, o `["*"]` para todos los que pasen las comprobaciones.
  Las herramientas siguen saliendo de `modules.tools.allowed`.
- `modules.plugins.privileged`: plugins que pueden correr sus sensores como root (además de declararlo).
- `modules.plugins.inventory_sec`: cada cuánto se relee la carpeta de plugins (30 s a 1 d).
- `actuators.plugins.enabled`: publica `plugin_manager`. `readonly_mode: true` lo desactiva.
- `actuators.plugins.allowed_actions`: por plugin, las acciones que se pueden ejecutar. Para las herramientas
  mandan `actuators.tools.allowed_actions` y `actuators.tools.allowed_orders`.

**El componente privilegiado lee la política solo de este fichero.** Las variables `HA4LINUX_SENSORS_PLUGINS` y
`HA4LINUX_ACTUATOR_PLUGINS` solo pueden apagar la parte del agente.

### Tokens

```bash
/opt/ha4linux/ha4linux-token.py add monitor-read read      # muestra el token una sola vez
/opt/ha4linux/ha4linux-token.py add monitor-action action
/opt/ha4linux/ha4linux-token.py list
/opt/ha4linux/ha4linux-token.py remove monitor-read
systemctl restart ha4linux.service
```

### Plugin de ejemplo

[`ha4linux/plugin-examples/heartbeat-file/`](../../ha4linux/plugin-examples/heartbeat-file/): antigüedad de
ficheros de latido (`ok`, `mark`, `fail`, `down`), con la acción `selftest` simulable. Sus pruebas están en
`tests/ha4linux/test_plugins_helper.py`.

```bash
install -d -m 755 /etc/ha4linux/plugins.d/heartbeat-file/bin
install -m 644 ha4-plugin.yaml /etc/ha4linux/plugins.d/heartbeat-file/
install -m 755 bin/heartbeat-file /etc/ha4linux/plugins.d/heartbeat-file/bin/
install -m 640 -g ha4plugin mi-config.json /etc/ha4linux/plugins.conf.d/heartbeat-file.json
```

### Límites de la implementación

- Las acciones corren dentro del entorno aislado del servicio (`ProtectSystem=full`): pueden escribir en `/var` y
  hablar con systemd, pero no escribir en `/usr` ni en `/etc`. Lo que lo necesite se monta como herramienta.
- `collect` corre de uno en uno por plugin y hasta 4 plugins a la vez.

## Especificación para ha4win

ha4win cumple este contrato cuando:

1. **Carpeta de plugins:** `%ProgramData%\ha4win\plugins\<nombre>\`, con el mismo manifiesto. La configuración de
   cada plugin, en `%ProgramData%\ha4win\plugins.conf.d\<nombre>.json`.
2. **Permisos (regla 1):** antes de cada ejecución comprueba que el dueño de la carpeta y de cada fichero es
   `SYSTEM` o `Administradores` y que la ACL efectiva no da escritura (`FILE_WRITE_DATA`, `FILE_APPEND_DATA`,
   `WRITE_DAC`, `WRITE_OWNER`, `DELETE`) a nadie más, también en las carpetas superiores. Rechaza los *reparse
   points* (enlaces y uniones). Si falla: `insecure`.
3. **Ejecución:** con `CreateProcess`, sin `cmd.exe`; un `.ps1` se lanza con
   `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File <ruta>` como orden fija que añade el
   agente según la extensión. Entorno limpio con las variables de la sección 5.
4. **Tiempo y salida:** cada ejecución en un *Job Object* con `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`; al pasarse de
   tiempo o de salida, `TerminateJobObject` (mata también los hijos).
5. **Cuenta de los sensores (regla 3):** una cuenta virtual o local sin privilegios (por ejemplo
   `NT SERVICE\ha4win-plugins`), con un token restringido. `privileged: true` con autorización, como `LocalSystem`.
6. **Acciones (regla 4):** como el servicio, solo las de `actuators.plugins.allowed_actions`.
7. **API:** el sensor `plugins`, `GET /v1/plugins` y el actuador `plugin_manager`, con los mismos campos y
   códigos. Sin tipo `tool`, que es de systemd. El equivalente de Windows (tareas programadas) sería otro tipo y
   otro contrato.
8. **Tokens por alcance (sección 11),** con `api.tokens` y el mismo formato.
9. **Certificado (sección 12)** en `capabilities.tls`.

Implementación pendiente: apuntada como mejora.

## Mejoras apuntadas

- **ha4win:** implementar esta especificación.
- **Adaptador de los sensores del cyclops original:** formato `nombre:ESTADO valor@` en la última línea, como un
  tipo de plugin `legacy`.
- **Acciones `exec` con parámetros cerrados,** como los de las órdenes de las herramientas.
- **Entidades de plugins en Home Assistant.**
- **Firmas de plugins:** sumas o firmas declaradas, comprobadas por el agente.
