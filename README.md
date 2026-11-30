# Bizneo Signin para Home Assistant

Integración HACS que usa la geometría de una zona de Home Assistant para detectar
la entrada y salida del trabajo, conservar la jornada localmente y enviar a Bizneo
un único registro completo al salir. Los días laborables sin fichajes genera una
jornada automática, y nunca ficha un día con una ausencia aprobada en Bizneo.

> Requiere Home Assistant 2026.1 o posterior. No comparte archivos ni código con el
> CLI `bizneo_jornada.py`.

## Funcionamiento

- Acepta una entidad `person` o `device_tracker` y una entidad `zone`.
- Usa latitud, longitud, radio de zona y precisión GPS; nunca compara el nombre de la zona.
- Confirma los cruces tras un tiempo configurable dentro/fuera, conservando la hora
  original del cruce. Una reentrada cancela una salida pendiente.
- De lunes a jueves incluye pausa corta y larga; el viernes solo la larga. Las pausas
  no registradas se completan al salir dentro de sus ventanas configuradas.
- Envía un solo `POST` con la entrada, salida y todos los tramos.
- Guarda sesión, cruces, payload pendiente y fechas enviadas en `Store` de Home Assistant.
- No infiere entradas al arrancar ya dentro de la zona. Crea una notificación para
  que el usuario decida si debe iniciar la jornada manualmente.
- Antes de cada envío consulta en Bizneo las ausencias aprobadas del día (ver
  [Ausencias](#ausencias)).
- Si un día laborable termina sin jornada, genera y envía una automática (ver
  [Fichaje automático](#fichaje-automático)).

Para comprobar fichajes existentes, el token de Bizneo necesita, además de permiso para
registrar la jornada, permiso de lectura sobre `users/{id}/logged-times`. Las ausencias se
leen del enlace iCal de tu calendario de Bizneo o, si no lo configuras, de la API
(`absences`). Sin permiso de lectura la integración sigue fichando y avisa (ver
[Ausencias](#ausencias)). También conserva sus propias fechas enviadas y omitidas para
no repetir un envío.

## Instalación

1. En HACS, añade este repositorio como repositorio personalizado de tipo **Integration**.
2. Instala **Bizneo Signin** y reinicia Home Assistant.
3. Ve a **Ajustes → Dispositivos y servicios → Añadir integración**.
4. Busca **Bizneo Signin** y completa el flujo. No existe configuración YAML.

Configura el dominio como `https://empresa.bizneohr.com`, sin ruta final. El token y el
ID de usuario se guardan en la entrada de configuración y nunca se incluyen en estados,
eventos, diagnósticos ni logs. Cada entrada representa un usuario Bizneo; se admiten varias.

## Ventanas y calendario

La entrada solo empieza dentro de su ventana. La salida usa una ventana normal de lunes
a jueves y otra específica para el viernes. Una salida fuera de ventana **no** cierra la
jornada: deja la sesión activa, crea una notificación y requiere
`bizneo_signin.finalizar_jornada_manual`.

Los sábados, domingos, festivos nacionales/autonómicos y fechas de `no_laborables` se
omiten. La comunidad autónoma se elige en un desplegable y sus festivos se suman a los
nacionales; con «Ninguna» solo se aplican los festivos nacionales.
Las fechas adicionales aceptan valores y rangos separados por comas o líneas:

```text
2026-03-19, 2026-04-06..2026-04-10
```

Las pausas pueden enviarse como huecos entre tramos o como descansos explícitos de Bizneo.
En el segundo caso son obligatorios los IDs de tipo de descanso corto y largo.

## Fichaje automático

Con la opción **Jornada automática en días sin fichajes** activada (por defecto), cuando
se cierra la ventana de salida de un día laborable (fin de la ventana + minutos requeridos
fuera + 2 minutos) y ese día no ha habido jornada, la integración:

1. Comprueba las ausencias aprobadas en Bizneo. Si el día tiene una, no ficha.
2. Comprueba si Bizneo ya tiene fichajes ese día (por ejemplo, hechos desde la app). Si
   los tiene, no ficha. Si el token no puede leerlos, envía igualmente: Bizneo rechaza con
   un 409 las horas que se solapan, y la jornada se cierra como `skipped` sin duplicar nada.
3. Genera una jornada con horas aleatorias: la entrada dentro de su ventana, las pausas
   dentro de las suyas (lunes a jueves corta y larga, viernes solo larga) y la salida
   dentro de su ventana.
4. La envía en un único `POST`, con las mismas garantías frente a duplicados que una
   jornada detectada.

El tiempo efectivo (salida − entrada − pausas) es como mínimo **8 h de lunes a jueves**
y **6 h 30 min los viernes**, ambos configurables. La salida cae al azar entre ese mínimo y un
margen configurable (15 minutos por defecto). Si las ventanas no permiten el mínimo, las
opciones muestran un error al guardarlas.

No se genera la jornada si hay una sesión activa, pendiente, fallida o dudosa. Si Home
Assistant arranca después de la hora prevista, se recupera solo el día en curso. Para
un día anterior (por ejemplo, si Home Assistant estuvo apagado o Bizneo no respondió),
usa la acción `bizneo_signin.generar_jornada_automatica` con `fecha`.

## Ausencias

Con la opción **Omitir días con ausencias aprobadas** activada (por defecto), antes de
cualquier envío (por zona, manual, reintento o automático) la integración consulta en
Bizneo las ausencias del usuario:

- Con una ausencia de **día completo** (vacaciones, bajas, asuntos propios…), la jornada
  pasa a `skipped`, no se envía nada y se crea una notificación.
- Una ausencia por horas no bloquea una jornada real, pero impide la jornada automática,
  porque no se puede componer bien. Se avisa para que uses las acciones manuales.
- Si Bizneo no responde a la consulta o el enlace del calendario ya no es válido, no se
  ficha: la jornada queda en `failed` con una notificación, y
  `bizneo_signin.reintentar_envio` vuelve a comprobar las ausencias antes de enviar.

Las ausencias se leen de una de estas dos fuentes.

### Calendario de Bizneo (recomendado)

Muchos tokens de API no pueden leer ausencias. Para no depender de ese permiso, copia el
enlace iCal de tu calendario de ausencias de Bizneo (en **Ausencias → Mi calendario**, la
opción de sincronizar o exportar el calendario; tiene la forma
`https://<empresa>.bizneohr.com/icalendar/<clave>`) y pégalo en la opción **Enlace del
calendario de ausencias de Bizneo (iCal)**. También se aceptan enlaces `webcal://`.

- Con el enlace configurado, las ausencias se leen de ahí y no se consulta la API.
- Los eventos de día completo bloquean el día. Los eventos con hora cuentan como ausencias
  por horas.
- El calendario no indica si una ausencia está aprobada o pendiente, así que se toma como
  ausencia todo lo que Bizneo publica en él.
- Los IDs de tipos de ausencia que no bloquean no se aplican al calendario, que solo
  publica el nombre del tipo.
- **Trata el enlace como una contraseña:** quien lo tenga puede ver tus ausencias. No se
  muestra en el diagnóstico, los registros ni los mensajes. Si se filtra, regenéralo en
  Bizneo y actualiza la opción.

### API de Bizneo

Sin enlace de calendario, la integración usa `GET /api/v1/absences` y bloquea el día con
cualquier ausencia aprobada. Si tu empresa tiene tipos de ausencia en los que sí se
trabaja, como el teletrabajo, indica sus IDs en **IDs de tipos de ausencia que no
bloquean**. El ID de cada tipo es el `value` de su opción en el desplegable «Tipo de
ausencias» al crear una solicitud en Bizneo.

Si el token no tiene permiso para leer `absences`, la integración sigue fichando sin esa
comprobación y muestra un aviso. Configura el enlace del calendario, pide el permiso a
quien administre la API de Bizneo o, mientras tanto, apunta tus vacaciones en **Fechas o
rangos no laborables adicionales**. Bizneo responde 403 tanto a un token sin permiso como
a uno inválido, y solo el mensaje los distingue. Un token inválido o caducado deja la
jornada en `failed` y pide reautenticación.

## Acciones

- `bizneo_signin.registrar_pausa`: `tipo: corta` o `larga`; usa la hora real de llamada.
- `bizneo_signin.iniciar_jornada_manual`: recupera una entrada ausente.
- `bizneo_signin.finalizar_jornada_manual`: cierra y envía la sesión activa.
- `bizneo_signin.descartar_jornada`: borra solo el estado local actual.
- `bizneo_signin.reintentar_envio`: disponible únicamente para fallos inequívocos.
- `bizneo_signin.resolver_envio_dudoso`: tras comprobar Bizneo, indica `creado` o
  `no_creado`.
- `bizneo_signin.generar_jornada_automatica`: genera y envía la jornada automática de
  `fecha` (`AAAA-MM-DD`, por defecto hoy una vez cerrada la ventana de salida) con las
  mismas comprobaciones que la ejecución diaria.

Si hay varias cuentas, añade `config_entry_id` a la acción. Las acciones manuales aceptan
opcionalmente `hora` en ISO 8601; si se omite usan la hora actual.

## Automatizaciones de pausas aleatorias

La integración sortea la duración cuando esa opción está habilitada. El instante de llamada
siempre es real; para sortearlo, usa un `delay` propio de Home Assistant. Ejemplo de pausa
corta entre 10:00 y 11:00 de lunes a jueves:

```yaml
alias: Bizneo - pausa corta aleatoria
triggers:
  - trigger: time
    at: "10:00:00"
conditions:
  - condition: state
    entity_id: binary_sensor.bizneo_signin_jornada_activa
    state: "on"
  - condition: template
    value_template: "{{ now().weekday() < 4 }}"
actions:
  - delay:
      minutes: "{{ range(0, 61) | random }}"
  - action: bizneo_signin.registrar_pausa
    data:
      tipo: corta
mode: single
```

Crea otra automatización equivalente para la pausa larga dentro de su ventana. La acción
rechaza duplicados, pausas sin jornada y llamadas fuera de ventana.

## Entidades y eventos

- `binary_sensor.bizneo_signin_jornada_activa`
- `sensor.bizneo_signin_estado_de_jornada`
- `sensor.bizneo_signin_ultima_jornada`

El estado puede ser `idle`, `entry_pending`, `working`, `exit_pending`, `submitting`,
`submitted`, `failed`, `uncertain` o `skipped` (día cerrado sin enviar por una ausencia o
porque Bizneo ya tenía fichajes). Se publican los eventos
`bizneo_signin_started`, `bizneo_signin_pause`, `bizneo_signin_exit`,
`bizneo_signin_submitted`, `bizneo_signin_skipped` y `bizneo_signin_error`. Los eventos
de la jornada automática llevan `automatic: true`.

## Errores y seguridad frente a duplicados

La integración solo reintenta automáticamente HTTP 429, HTTP 503 y fallos claros al abrir
la conexión. Un timeout, un corte durante la respuesta, un HTTP 5xx distinto o un reinicio
durante el envío quedan en `uncertain`; comprueba Bizneo antes de resolverlos. Un 401/403
inicia reautenticación y un 404 pide revisar dominio e ID de usuario.

## Desarrollo y releases

```bash
python3 -m pip install -r requirements_test.txt
python3 -m pytest
python3 -m compileall -q custom_components
```

Las validaciones de HACS y hassfest se ejecutan en GitHub Actions. Las releases deben usar
SemVer (`v0.1.0`, `v0.2.0`, `v1.0.0`) y mantener el mismo valor sin `v` en `manifest.json`.

## Desinstalación

Elimina primero la entrada desde **Ajustes → Dispositivos y servicios**, después desinstala
el repositorio desde HACS y reinicia Home Assistant. Al descargar la entrada se cancelan
listeners y temporizadores; al eliminarla también se borra su estado local privado. Los
registros ya creados en Bizneo no se modifican.

## Licencia

[MIT](LICENSE)
