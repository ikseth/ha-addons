# Herramientas: sensor `tools` y actuador `tool_manager`

> Desde 0.6.0 las herramientas son un tipo de plugin (`kind: tool`) del contrato comun de la familia ha4
> ([`docs/ha4/PLUGINS.md`](../../docs/ha4/PLUGINS.md), seccion 9). Este sensor y este actuador siguen igual,
> como vista de compatibilidad. Con tokens por alcance, `status`, `logs` y `view` piden `read`; el resto, `action`.
>
> Desde 0.7.0, una herramienta puede declarar tambien **vistas** (lo que ensena), **ordenes** (lo que se le puede
> pedir, con argumentos cerrados) y **servicios permanentes** (solo su estado). Ver
> [Vistas, ordenes y servicios](#vistas-ordenes-y-servicios-070).

Desde 0.5.19, ha4linux sabe ver y controlar **herramientas**: servicios con tareas programadas que se
describen a si mismos con un manifiesto. ha4linux no necesita conocer cada herramienta: le basta con que
cumpla el formato de esta pagina. Viene **desactivado** y solo actua sobre las herramientas que la
configuracion permite.

## Que es una herramienta para ha4linux

Una herramienta `<h>` instalada en `<raiz>` (por ejemplo `/srv/docker/stacks/<h>`) tiene:

| Pieza | Ubicacion | Uso en ha4linux |
|---|---|---|
| Manifiesto | `<raiz>/herramienta.yaml` | nombre, descripcion, version y tareas |
| Version | fichero indicado por `version_fichero` (relativo a `<raiz>`) | primera linea |
| Punto de entrada | `<raiz>/bin/<h>` | la simulacion (`ejecutar <tarea> --simular`) y las ordenes |
| Estado de cada tarea | `/var/lib/<h>/estado/<tarea>.json` | se devuelve tal cual |
| Servicio de cada tarea | `<h>-<tarea>.service` (`Type=oneshot`) | lanzar y registros |
| Temporizador (opcional) | `<h>-<tarea>.timer` | programacion |
| Vistas (opcional) | `/var/lib/<h>/vistas/<vista>.json` | se devuelven tal cual |
| Servicios permanentes (opcional) | `<h>-<nombre>.service` o `<h>.service` | solo su estado |

Manifiesto (formato 1). ha4linux lee estos campos e ignora el resto:

```yaml
formato: 1
nombre: ejemplo
descripcion: que hace la herramienta
version_fichero: VERSION
tareas:
  - nombre: escanear
    descripcion: que hace la tarea
    servicio: ejemplo-escanear.service      # obligatorio y exactamente <nombre>-<tarea>.service
    temporizador: ejemplo-escanear.timer    # opcional; exactamente <nombre>-<tarea>.timer
    modifica: true                          # cambia datos fuera de la herramienta
    simulable: true                         # true | parcial | false
    duracion_max: 4h
    simular_antes: true                     # opcional: el cliente debe exigir una simulacion previa
    aviso: que conviene saber antes         # opcional: frase para la pregunta de confirmacion
```

Reglas que aplica ha4linux:

- `nombre` del manifiesto = nombre permitido en la configuracion = carpeta de `<raiz>`.
- Nombres de herramienta y tarea: `^[a-z0-9][a-z0-9-]{0,62}$`.
- Una tarea cuyas unidades no se llaman exactamente `<h>-<tarea>.service|timer` se publica como no valida
  (`valid: false`) y no se puede usar. Asi un manifiesto no puede apuntar a otra unidad del sistema.
- Un manifiesto escribible por cualquiera (`o+w`) se rechaza.
- `simulable: parcial` se acepta y se publica como `simulation: "partial"`.

Estado de una tarea (lo escribe la herramienta; ha4linux no lo interpreta salvo `resultado` para el
contador de fallos):

```json
{"formato": 1, "herramienta": "ejemplo", "tarea": "escanear", "version": "1.0.0",
 "resultado": "ok", "inicio": "...", "fin": "...", "duracion_s": 1751, "codigo": 0,
 "simulado": false, "resumen": "...", "metricas": {}, "informe": "..."}
```

`resultado`: `en_curso`, `ok`, `fallo`, `omitido` u `ocupado`.

## Vistas, ordenes y servicios (0.7.0)

```yaml
vistas:
  - nombre: retirados
    descripcion: lo retirado, por lote
servicios:
  - nombre: web
    descripcion: pagina de revision
    servicio: ejemplo-web.service           # <h>-<nombre>.service o <h>.service (se admite `unidad:`)
ordenes:
  - nombre: restaurar
    descripcion: devuelve a su sitio un lote
    argumentos:
      - {nombre: lote, tipo: fila, vista: retirados}
    modifica: true                          # obligatorio para poder pedirla
    simulable: true
    simular_antes: true
    aviso: mueve ficheros
    duracion_max: 1h                        # por defecto 1h
```

### Vistas

- La herramienta escribe `/var/lib/<h>/vistas/<vista>.json` y ha4linux lo devuelve sin interpretarlo. La ruta sale
  del nombre: un manifiesto no puede apuntar a otro fichero. No se siguen enlaces simbolicos.
- Tiene que ser un objeto con `formato: 1` y `filas` (lista), de 1 MiB como mucho. Si es mayor, da error: no se
  recorta. Conviene escribirlo aparte y renombrarlo, para que nunca se lea a medias.
- Una vista **no lleva secretos**: se lee con el token `read`.
- Forma de `formato: 1`:

  ```json
  {"formato": 1, "generado": "2026-01-31T08:00:00+00:00", "datos_de": "2026-01-31T07:55:00+00:00",
   "titulo": "Retirados",
   "totales": [{"nombre": "Lotes", "valor": 2, "tipo": "numero"}],
   "avisos": ["texto para una persona"],
   "columnas": [{"nombre": "lote", "titulo": "Lote", "tipo": "fecha", "filtro": true}],
   "columnas_detalle": [{"nombre": "ruta", "titulo": "Fichero", "tipo": "texto"}],
   "filas": [{"id": "2026-01-31", "valores": {"lote": "2026-01-31"}, "nota": "texto del detalle",
              "detalle": [{"ruta": "a/b.txt"}], "ordenes": ["restaurar"]}]}
  ```

  `generado` es cuando se escribio la vista y `datos_de`, de cuando son sus datos. `tipo`: `texto`, `numero`, `bytes`, `fecha` o `etiquetas` (lista de textos). Para ha4linux solo importan `id` y
  `ordenes` de cada fila; el resto es para quien la pinta.

### Ordenes

- **Una orden sin `modifica:` es solo de consola:** ha4linux no la publica.
- **Estan cerradas por defecto.** Cada equipo las permite una a una en `actuators.tools.allowed_orders`; no hay un
  valor para permitirlas todas. Simular una orden tambien exige que este permitida.
- **Argumentos cerrados,** tres como mucho:

  | `tipo` | Campos | Que admite |
  |---|---|---|
  | `fila` | `vista` | el `id` de una fila de esa vista que lleve la orden en `ordenes` |
  | `opcion` | `valores` | uno de la lista (50 como mucho) |
  | `numero` | `minimo`, `maximo` | un entero de ese rango, de 0 a 999999999 |

  Todo valor cumple ademas `[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}`: sin espacios, barras ni guion al principio.
- **Que se ejecuta:** `<raiz>/bin/<h> <orden> <valores en el orden declarado> [--simular]`, en la unidad transitoria
  `<h>-<orden>.service` (o `<h>-<orden>-simular.service`), sin esperar. La herramienta **vuelve a validar** los
  argumentos.
- **Quien puede cambiar lo que se ejecuta:** antes de cada orden se comprueba que `<raiz>/bin/<h>`, el manifiesto y
  todas las carpetas superiores son de root, sin escritura para grupo ni otros y sin enlaces simbolicos. Si no,
  `insecure`.
- **Estado:** `/var/lib/<h>/estado/<orden>.json`, como el de una tarea, con `argumentos` (`{"lote": "2026-01-31"}`).
- Una orden no puede llamarse como una tarea, su simulacion o un servicio permanente. Si algo no cumple, se publica
  con `valid: false` y el motivo.
- **`simular_antes` y `aviso` los aplica el cliente.** ha4linux los publica (`simulate_first`, `notice`); no lleva la
  cuenta de lo simulado.

### Servicios permanentes

Se publica el estado de su unidad. No se pueden parar ni arrancar desde aqui. En la vista de plugins son lecturas
del sensor `service`: `up`, `check` (arrancando o parando), `fail` o `down` (parado o no instalado).

## Configuracion

En `/etc/ha4linux/config.json` (propiedad de root, legible por el grupo `ha4linux`):

```json
{
  "modules": {
    "tools": {
      "enabled": false,
      "allowed": [],
      "search_paths": ["/srv/docker/stacks"],
      "cache_sec": 60
    }
  },
  "actuators": {
    "tools": {
      "enabled": false,
      "allowed_actions": ["run", "simulate", "enable_schedule", "disable_schedule", "logs"],
      "allowed_orders": {"ejemplo": ["restaurar"]},
      "logs_max_lines": 200,
      "logs_max_bytes": 65536
    }
  }
}
```

- `modules.tools.enabled`: publica el sensor `tools`.
- `modules.tools.allowed`: herramientas permitidas. Las demas no se ven ni se controlan.
- `modules.tools.search_paths`: donde buscar `<ruta>/<h>/herramienta.yaml`; gana la primera que exista.
- `modules.tools.cache_sec`: vida de la cache del sensor (5-3600 s).
- `actuators.tools.enabled`: publica el actuador `tool_manager`. `readonly_mode=true` lo desactiva.
- `actuators.tools.allowed_actions`: subconjunto de `run`, `simulate`, `enable_schedule`,
  `disable_schedule` y `logs`. `status` esta siempre disponible si el actuador lo esta.
- `actuators.tools.allowed_orders`: ordenes permitidas de cada herramienta. Vacio por defecto: ninguna.
- `actuators.tools.logs_max_lines` (1-2000) y `logs_max_bytes` (1024-1048576): topes de `logs`.

El helper root lee la politica **solo de este fichero**. Las variables `HA4LINUX_SENSORS_TOOLS`,
`HA4LINUX_ACTUATOR_TOOLS`, `HA4LINUX_TOOLS_*` del agente pueden reducir lo que se ofrece, nunca ampliarlo.
Si el agente usa otro fichero (`HA4LINUX_CONFIG_FILE`), el helper no lo ve y rechaza todo.

Tras cambiar la configuracion: `systemctl restart ha4linux.service`.

## Permisos

El agente no ejecuta `systemctl`, `systemd-run` ni `journalctl` directamente ni lee `/var/lib/<h>`
(suele ser `700 root`). Todo pasa por un helper root:

```sudoers
Cmnd_Alias HA4LINUX_TOOLS = /opt/ha4linux/ha4linux-tools-root.py *
ha4linux ALL=(root) NOPASSWD: HA4LINUX_TOOLS
```

El helper:

- acepta solo `inventory [<h>]`, `run|simulate|enable-schedule|disable-schedule <h> <tarea>`,
  `logs <h> <tarea> <lineas>`, `view <h> <vista>` y `order|simulate-order <h> <orden> [<nombre>=<valor> ...]`, con
  nombres validados;
- comprueba la politica de `config.json` (activado, herramienta permitida, accion permitida);
- toma las unidades del manifiesto, nunca del llamador;
- ejecuta ordenes fijas sin shell y devuelve un JSON.

La linea de `sudoers` se instala siempre; con el modulo desactivado, el helper lo rechaza todo.
El helper usa el `python3` del sistema y necesita PyYAML del paquete de la distribucion
(`python3-PyYAML` en openSUSE, `python3-yaml` en Debian, `python3-pyyaml` en Fedora, `python-yaml` en Arch).
El instalador lo instala salvo con `--skip-deps` (la actualizacion remota usa `--skip-deps`). Sin PyYAML,
el sensor queda `available: false` con el motivo.

## Contrato

### Sensor `tools` (`GET /v1/sensors`)

`sensors.tools.data`:

```json
{
  "status": "ok",
  "refresh_in_progress": false,
  "refreshed_at": "2026-12-22T18:06:02+00:00",
  "tools_total": 1,
  "tasks_total": 3,
  "tasks_running": 0,
  "tasks_failed": 0,
  "tools": [
    {
      "name": "ejemplo",
      "description": "...",
      "version": "0.1.1",
      "manifest_format": 1,
      "root": "/srv/docker/stacks/ejemplo",
      "manifest": "/srv/docker/stacks/ejemplo/herramienta.yaml",
      "tasks": [
        {
          "name": "aplicar",
          "description": "...",
          "modifies": true,
          "simulation": "full",
          "simulate_first": false,
          "notice": null,
          "max_duration": "1h",
          "valid": true,
          "error": null,
          "state": {"formato": 1, "resultado": "ok", "simulado": true},
          "state_error": null,
          "service": {
            "unit": "ejemplo-aplicar.service", "exists": true,
            "active_state": "inactive", "sub_state": "dead", "result": "success",
            "last_run_start": "2026-12-21T12:38:07+00:00",
            "last_run_end": "2026-12-21T18:42:30+00:00",
            "last_exit_status": 0
          },
          "schedule": {
            "unit": "ejemplo-aplicar.timer", "exists": true,
            "enabled": false, "unit_file_state": "disabled",
            "active": false, "active_state": "inactive",
            "next_run": null, "last_trigger": null
          },
          "running": false,
          "simulation_running": false
        }
      ],
      "views": [{"name": "retirados", "description": "..."}],
      "orders": [
        {
          "name": "restaurar", "description": "...", "modifies": true, "simulation": "full",
          "simulate_first": true, "notice": "mueve ficheros", "max_duration": "1h",
          "arguments": [{"name": "lote", "description": "", "type": "row", "view": "retirados"}],
          "valid": true, "error": null, "allowed": true,
          "state": {"formato": 1, "resultado": "ok", "simulado": true, "argumentos": {"lote": "2026-01-31"}},
          "state_error": null, "running": false, "simulation_running": false
        }
      ],
      "services": [
        {"name": "web", "description": "...", "valid": true, "error": null,
         "service": {"unit": "ejemplo-web.service", "exists": true, "active_state": "active", "...": "..."}}
      ]
    }
  ],
  "invalid": [{"name": "otra", "code": "tool_not_found", "reason": "..."}],
  "policy": {"module_enabled": true, "actuator_enabled": true, "readonly_mode": false,
             "allowed_tools": ["ejemplo", "otra"], "search_paths": ["/srv/docker/stacks"],
             "allowed_actions": ["run", "simulate", "enable_schedule", "disable_schedule", "logs"],
             "allowed_orders": {"ejemplo": ["restaurar"]},
             "logs_max_lines": 200, "logs_max_bytes": 65536}
}
```

- `status`: `loading` (aun sin primer inventario; listas vacias), `ok` o `stale` (fallo el ultimo
  refresco; se sirven los ultimos datos con `error` y `error_code`). Si nunca hubo datos y el helper
  falla, el sensor sale `available: false` con `reason`.
- La cache se refresca en segundo plano: `GET /v1/sensors` nunca espera al helper. Las acciones que cambian
  algo invalidan la cache.
- Fechas en ISO 8601 UTC; `null` si no aplican o no se conocen. `next_run` es `null` en temporizadores
  monotonicos o desactivados.
- `state` es el JSON de la herramienta sin traducir; `state_error` explica si no se pudo leer.
- `running`: el servicio de la tarea esta activo; `simulation_running`: la simulacion lanzada por
  ha4linux sigue en marcha.
- `tasks_failed`: tareas con el servicio en `failed` o con `resultado: "fallo"`.
- `arguments[].type`: `row` (con `view`), `option` (con `values`) o `number` (con `minimum` y `maximum`).
- Los totales (`tasks_*`) cuentan solo tareas.
- Una tarea no valida tiene `valid: false`, `error`, y `service`/`schedule` a `null`.

### Actuador `tool_manager`

`POST /v1/actuators/tool_manager/<accion>` con cuerpo JSON. Toda respuesta lleva `ok`; si es `false`,
tambien `code` (estable) y `error` (texto).

| Accion | Cuerpo | Que hace | Respuesta (`ok: true`) |
|---|---|---|---|
| `status` | `{}` o `{"tool": "<h>"}` | inventario sin cache | lo mismo que el sensor (sin `status`) |
| `run` | `{"tool", "task"}` | `systemctl start --no-block <h>-<t>.service` | `unit`, `simulated: false`, `requested_at` |
| `simulate` | `{"tool", "task"}` | unidad transitoria `<h>-<t>-simular.service` con `systemd-run --no-block --collect` que ejecuta `<raiz>/bin/<h> ejecutar <t> --simular` | `unit`, `simulated: true`, `simulation`, `requested_at` |
| `enable_schedule` | `{"tool", "task"}` | `systemctl enable --now <h>-<t>.timer` | `unit`, `previous`, `schedule` |
| `disable_schedule` | `{"tool", "task"}` | `systemctl disable --now <h>-<t>.timer` | `unit`, `previous`, `schedule` |
| `logs` | `{"tool", "task", "lines": 50}` | `journalctl -u <h>-<t>.service -u <h>-<t>-simular.service -n N -o short-iso` | `units`, `lines[]`, `truncated`, `requested_lines`, `max_lines`, `max_bytes` |
| `view` | `{"tool", "view"}` | lee la vista | `data` (la vista), `modified_at` |
| `order` | `{"tool", "order", "arguments": {"<nombre>": "<valor>"}}` | lanza la orden sin esperar | `unit`, `simulated: false`, `arguments`, `requested_at` |
| `simulate_order` | lo mismo | lo mismo, con `--simular` | `unit`, `simulated: true`, `arguments`, `requested_at` |

Las respuestas de las acciones que llegan al helper incluyen ademas `action`, `tool` y `task` (`view` u `order`).

Detalles:

- `run` y `simulate` **no esperan** a que la tarea termine: el resultado se ve en el sensor (`running`,
  `service`, `state`) y en `logs`.
- `run` y `simulate` se rechazan con `busy` si la tarea o su simulacion ya estan en marcha.
- `simulate` solo con `simulation` `full` o `partial`. Antes comprueba que el `ExecStart` del servicio real
  es exactamente `<raiz>/bin/<h> ejecutar <t>` y copia de el `Nice`, `IOSchedulingClass`,
  `IOSchedulingPriority` y `TimeoutStartSec`; anade `SuccessExitStatus=75 76`.
- `logs`: `lines` por defecto 50; se recorta a `logs_max_lines` y despues a `logs_max_bytes`, conservando
  las lineas mas recientes. `truncated: true` si se recorto algo.
- `previous` y `schedule` tienen la forma de `schedule` del sensor (antes y despues del cambio).

Codigos de error (`code`):

| Codigo | Significado |
|---|---|
| `disabled` | modulo o actuador desactivado en `config.json` |
| `action_not_allowed` | la accion no esta en `allowed_actions` |
| `unknown_action` | accion inexistente |
| `invalid_argument` | falta `tool`/`task` o tienen caracteres no validos; `lines` no valido |
| `tool_not_allowed` | la herramienta no esta en `allowed` |
| `tool_not_found` | no hay manifiesto en `search_paths` |
| `manifest_invalid` / `manifest_insecure` | manifiesto ilegible, de otro formato, de otro nombre o escribible por todos |
| `task_not_found` / `task_invalid` | la tarea no existe o sus unidades no siguen el formato |
| `not_simulable` | la tarea declara `simulable: false` |
| `no_schedule` | la tarea no declara temporizador |
| `unit_not_found` | la unidad declarada no esta cargada en systemd |
| `busy` | la tarea (o la orden) o su simulacion ya estan en marcha |
| `view_not_found` / `view_not_ready` | la herramienta no declara la vista / todavia no la ha escrito |
| `view_invalid` / `view_too_large` | no es un JSON con la forma pedida / pasa de 1 MiB |
| `order_not_found` / `order_invalid` | no hay orden que se pueda pedir con ese nombre / esta mal declarada |
| `argument_not_allowed` | el valor no esta en la vista (o la fila no admite la orden), en la lista o en el rango |
| `insecure` | el ejecutable, el manifiesto o una carpeta superior los puede cambiar alguien que no es root |
| `unexpected_exec_start` | el servicio no ejecuta `<raiz>/bin/<h> ejecutar <t>` (no se simula) |
| `yaml_missing` | falta PyYAML en el `python3` del sistema |
| `command_failed` / `command_timeout` | fallo `systemctl`, `systemd-run` o `journalctl` |
| `helper_failed` / `helper_timeout` / `not_root` | el helper no se pudo ejecutar como root |
| `config_invalid` | `config.json` no se puede leer |

### Auditoria

Cada llamada a un actuador deja una linea en el registro de `ha4linux.service` (journald):

```text
ha4linux.audit actuator=tool_manager action=run client=192.0.2.20 tool='ejemplo' task='escanear' ok=True code=-
```

En una orden sale `order=` en lugar de `task=` y, si se acepto, `arguments=` con los valores ya comprobados. No se
registran otros parametros.

## Trampas conocidas

- **`enable --now` con `Persistent=true`**: si el temporizador se perdio una ejecucion mientras estaba
  desactivado, la tarea **arranca en el momento** al activarlo. En una tarea que modifica datos, activar
  la programacion equivale a lanzarla.
- **La configuracion de la herramienta manda**: si su instalador activa o desactiva los temporizadores
  segun su propia configuracion, reinstalarla deshace lo hecho desde ha4linux.
- **Desactivar el temporizador descarga el servicio**: systemd puede olvidar `last_run_start`, `last_run_end`
  y `last_exit_status` del servicio (salen `null`). La ultima ejecucion sigue en `state` (`inicio`, `fin`,
  `resultado`), que es la fuente fiable.
- **La simulacion no hereda dependencias** del servicio (`After=`, `Wants=`): se lanza tal cual. La
  herramienta debe hacer su comprobacion previa (salida 76 si falta algo).
- **Token de lectura**: desde 0.6.0 hay tokens por alcance; un token `read` ve el sensor y los registros pero
  recibe 403 en `run`, `simulate` y la programacion. El token de siempre sigue pudiendo todo.

## Home Assistant

La integracion no crea entidades para `tools` ni `tool_manager` (las ignora); los equipos que ya tenian
ha4linux siguen igual. Solo se anaden campos y acciones: `schema_version` es 1.2 desde 0.7.0, y tambien sale en
`GET /v1/capabilities` junto a `api_version`.
