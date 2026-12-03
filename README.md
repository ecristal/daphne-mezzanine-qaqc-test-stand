# DAPHNE Mezzanine QA/QC test stand

Banco de QA/QC de componentes para las mezzanines FD1-HD y FD2-VD de membrana, variantes FBK y HPK. El flujo eléctrico comprende una prueba en caliente a temperatura ambiente y un barrido sinusoidal por placa. La referencia de este banco son los controles de QA y las secciones 2 y 3 del procedimiento DAPHNE QA/QC (`DAPHNE_QA_QC.pdf`, copia local de referencia). El documento describe el SoF de cátodo en una sección propia y trata el QC de integración final como una campaña posterior.

## Traspaso para la implementación

El repositorio de implementación es `daphne-mezzanine-qaqc-test-stand`. Este README documenta las decisiones de diseño y el alcance del piloto. El clon hermano `dmem-qaqc-test-stand`, en `v0.40.0` (`21ace07`), sirve como referencia de procesos y control de instrumentos. El [esquema editable entre sedes](tests_stand_database_scheme.drawio) está versionado en el repositorio. El historial de `main` parte del commit `c6b2745`.

### Primer chat de implementación · Comunicación con PCELET27

El central del piloto estará en PCELET27, en UNIMIB. Desde esta computadora ya se verificó que el alias `daphne-JTAG-server` accede por SSH al host `pcelet27`. Esta computadora representará a una segunda institución. El primer hito es verificar el canal por el que esa sede intercambiará registros con el central.

1. Verificar el entorno de PCELET27 y acordar la ubicación, la cuenta de ejecución y el puerto de un servicio de prueba. Usar un entorno propio del piloto, con datos ficticios.
2. Levantar un servicio de prueba en la interfaz local de PCELET27. Abrir un reenvío local SSH desde esta computadora hacia ese servicio.
3. Desde esta computadora, enviar un mensaje con un identificador de sede de prueba y recibir una confirmación reconocible. Cerrar el túnel, verificar que se pierde la comunicación, reabrirlo y repetir el intercambio. Registrar los resultados de esta prueba antes de pasar al siguiente hito.

Después de verificar el enlace, el siguiente chat de implementación puede abordar el almacenamiento local y central, la sincronización de registros tras un corte y la copia íntegra de evidencia. Las etapas QA/QC, las tres variantes de placa y las pruebas con instrumentos emulados están detalladas en las secciones siguientes. El SoF y los ensayos en frío quedan fuera del flujo de este banco. Los límites de aceptación y el perfil real del barrido se definirán con la caracterización de preproducción.

**Mensaje para abrir el primer chat**

> Lee la sección «Traspaso para la implementación» del README de `daphne-mezzanine-qaqc-test-stand`. Implementa el primer hito de comunicación con PCELET27 usando `ssh daphne-JTAG-server` y esta computadora como sede simulada. Verifica el intercambio de un mensaje por el túnel SSH antes y después de un corte. Trabaja con un entorno de prueba y reporta el resultado de ese hito antes de avanzar a persistencia, sincronización o control de instrumentos.

### Emulación local en AlmaLinux 9 sobre WSL

El [piloto local](scripts/pilot_ssh_wsl.py) ejecuta un central HTTP de prueba, un servidor SSH temporal con Paramiko y una sede simulada que abre el túnel con OpenSSH. Los tres puertos se asignan en `127.0.0.1`. El piloto genera sus propias claves temporales y verifica el cierre de los puertos al terminar.

Desde la raíz del repositorio en AlmaLinux, con Python 3, Paramiko y el cliente OpenSSH disponibles, ejecuta el piloto.

```bash
python3 scripts/pilot_ssh_wsl.py
```

La corrida del 3 de diciembre de 2026 a las 10:53:02 (Asunción, UTC−03:00) usó el puerto HTTP `36239`, el puerto SSH `60551` y el puerto reenviado `45391`. Los mensajes llevaron el identificador de sede `SEDE-PILOTO-02`.

| Fase | Resultado observado |
| --- | --- |
| Antes del corte | HTTP 200 y confirmación del mensaje `5b60556a-7b08-442e-8900-8c14390b4b2c`. |
| Túnel cerrado | La solicitud al puerto `45391` recibió un rechazo de conexión. |
| Túnel reabierto | HTTP 200 y confirmación del mensaje nuevo `534bfb9a-f6f2-4a2d-96c5-75cb9c717d4c` por la misma instancia del central. |
| Cierre | Se verificó el cierre de los tres puertos y la eliminación del directorio temporal con las claves. |

En la prueba inicial desde Windows, la primera solicitud por el túnel a PCELET27 recibió un reinicio de conexión. El intercambio posterior desde AlmaLinux sobre WSL quedó validado en el [piloto v0.5.0](#piloto-verificado-en-pcelet27).

## Primera versión local del banco

La aplicación de sede usa FastAPI, Jinja2, SQLAlchemy y PostgreSQL. Permite registrar un lote recibido y sus placas, buscar por serie o variante, registrar la documentación de recepción y la referencia fotográfica de la inspección visual, y liberar una placa a QC. La inspección visual requiere una recepción aprobada. Para liberar una placa, ambas etapas deben estar aprobadas.

Las decisiones de QA agregan una entrada al historial con el responsable, la fecha, el resultado y la evidencia de referencia. Las altas y las decisiones de QA guardan un evento de envío en la misma transacción. El resumen muestra cuántos eventos están pendientes.

### Ejecutar en AlmaLinux 9 sobre WSL

Se requiere Python 3.12 con `venv` y el paquete `postgresql-server`. Desde AlmaLinux, en la raíz del repositorio, inicializa la base y arranca la aplicación.

```bash
bash scripts/local.sh init
bash scripts/local.sh operator revision --name 'Responsable de QA' --role reviewer
bash scripts/local.sh serve
```

La aplicación estará en [127.0.0.1:8000](http://127.0.0.1:8000). Para cargar ejemplos ficticios, ejecuta `bash scripts/local.sh demo`. Los lotes y números de serie de ejemplo tienen el prefijo `DEMO-`. Detén la web con Ctrl+C y el PostgreSQL del piloto con `bash scripts/local.sh stop`.

El comando de alta de cuentas solicita la contraseña de forma interactiva. El rol `viewer` consulta, `operator` registra altas e inspecciones y `reviewer` también puede liberar placas a QC. El historial nuevo registra el usuario autenticado en la estación.

El directorio del piloto es `${XDG_DATA_HOME:-$HOME/.local/share}/daphne-mezzanine-qaqc` y se puede elegir otro mediante `MEZZ_PILOT_HOME`. PostgreSQL escucha en un socket Unix privado y la web en la interfaz local. El comando `init` aplica las migraciones numeradas en [db/migrations](db/migrations/) y registra el hash de cada una en `schema_migrations`. El arranque de la web solo lee el esquema existente.

## Plan de implementación por versiones

Cada sede ejecutará la misma aplicación con su propia configuración y base PostgreSQL. PCELET27 alojará el servicio de sincronización y la base consolidada. El piloto probará primero el circuito completo en AlmaLinux sobre WSL.

| Versión | Alcance | Criterio de aceptación |
| --- | --- | --- |
| `v0.1.0` | Web de sede, PostgreSQL local, recepción, inspección visual, liberación a QC y cola persistente. | Se registran las tres variantes de placa, se bloquea la liberación prematura, dos solicitudes simultáneas registran una sola liberación y la web conserva el historial al reiniciar. El túnel de prueba en WSL intercambia mensajes antes y después de un corte. |
| `v0.2.0` | Servicio central de prueba en WSL con PostgreSQL separado, credencial por sede y recepción de eventos de la cola local. | Un alta real del piloto llega al central, el servicio confirma tras guardarla, reconoce su reenvío y rechaza escrituras sobre lotes de otra sede. |
| `v0.3.0` | Sincronización automática y consulta entre dos sedes simuladas, con autenticación y permisos de operadores. | Una sede trabaja durante un corte y reanuda el envío tras reiniciar. La otra consulta el estado y la fecha de última recepción. Se verifica la pérdida de confirmación y la conciliación de un número de serie duplicado. |
| `v0.4.0` | Carga local y copia de archivos de evidencia al central por separado. | Tras interrumpir una transferencia, se obtiene una copia íntegra por archivo validada por su suma de verificación. La sede conserva su original y el vínculo al intento. |
| `v0.5.0` | Piloto con PCELET27 como central real y la estación AlmaLinux sobre WSL como primera sede externa. | El servicio de prueba confirma registros y archivos ficticios por el túnel SSH antes y después de un corte. Se comprueba la recuperación de la cola. |
| `v0.6.0` | QC eléctrico con instrumentos emulados, historial de intentos, NCR y revisión final. | Se verifica el flujo de las tres variantes con resultados ficticios, incluidos el barrido por canal, la medida directa de tensión en HPK y una corrida de cinco placas con el mapeo correcto. |
| `v0.8.0` | Diagnóstico de hardware en PCELET27 con el perfil `default` de DAPHNE-010 y el cliente de DMEM. | Se verifica una captura real por SpyBuffer con el Tektronix apagado y se comprueba la configuración de los límites del HD-Mezzanine de AFE4. La prueba bajo carga queda pendiente tras una alerta de 5 V. |

`main` reúne hitos verificados. Cada entrega se registra en Git con commits centrados en el cambio y una etiqueta anotada `vX.Y.Z` cuando cumple su criterio de aceptación. Los números de las versiones futuras son objetivos del plan. Los datos locales, archivos de evidencia, claves, credenciales y volcados de base quedan en el entorno de ejecución.

### Servicio central de prueba en WSL

Ejecuta `bash scripts/local.sh init` para aplicar las migraciones a la base de sede. Para inicializar la base separada del central, define `MEZZ_SYNC_SITES_FILE` con la ruta a un JSON privado que vincule cada código de sede con su `name` y un `token` aleatorio y exclusivo. Usa `bash scripts/local.sh central-init` y luego `bash scripts/local.sh central-serve`. El central escucha en `127.0.0.1:8027` por defecto.

Desde la sede, configura `MEZZ_CENTRAL_URL` con la dirección de loopback del central o del túnel y `MEZZ_SYNC_TOKEN_FILE` con la ruta al archivo privado que contiene el token de esa sede. El comando `bash scripts/local.sh sync-once` envía los eventos pendientes y registra la confirmación local tras recibirla. El central conserva la fecha de origen y su fecha de recepción. Para probar la recepción, el reenvío y el rechazo de escrituras entre sedes con bases temporales, ejecuta `bash scripts/local.sh verify-sync`.

Para operar dos sedes en WSL, inicia cada web con su propio `MEZZ_SITE_CODE`, `MEZZ_SITE_NAME`, `MEZZ_DB_NAME` y `MEZZ_WEB_PORT`. Registra ambos códigos en el archivo de credenciales del central. Ejecuta `bash scripts/local.sh sync-watch` en cada sede con su token. Este proceso conserva la cola durante los cortes y reintenta cada cinco segundos. La vista **Placas** muestra el último listado recibido de otras instituciones. El central conserva la asignación del primer número de serie recibido y registra una incidencia y los eventos de la sede contendiente para revisión.

### Archivos de evidencia

Los operadores pueden adjuntar archivos de hasta 64 MiB a un lote, una placa o una entrada concreta del historial. Cada carga conserva el nombre, tamaño, SHA-256, fecha y vínculo al registro. El original se guarda bajo `MEZZ_PILOT_HOME/evidence`, con un directorio para cada sede y otro para el central. `MEZZ_EVIDENCE_DIR` permite asignar un directorio explícito a un proceso.

El sincronizador envía primero los eventos. Luego transmite los archivos pendientes. El central confirma el archivo tras verificar el tamaño y el SHA-256 y guardar los metadatos. Una carga incompleta se descarta y se reintenta desde el principio. Si se pierde la confirmación, el archivo conserva su identificador y el central reconoce el reenvío. La copia de origen permanece descargable en la web de sede.

### Piloto verificado en PCELET27

El lanzador [scripts/pcelet27_pilot.sh](scripts/pcelet27_pilot.sh) inicia un PostgreSQL 17 temporal con Podman sin privilegios y el servicio central en `127.0.0.1:8027`. Usa la imagen `docker.io/library/postgres:17` disponible en el servidor y Python 3.12. La base, las copias de evidencia y las credenciales de este entorno son descartables. El lanzador retira los recursos que crea al terminar.

El 3 de diciembre de 2026, a las 13:28 (Asunción, UTC−03:00), se ejecutó la prueba de `v0.5.0` con AlmaLinux sobre WSL como sede externa. El túnel reenviaba el puerto local `39509` hacia `127.0.0.1:8027` en PCELET27.

| Fase | Resultado observado |
| --- | --- |
| Antes del corte | PCELET27 confirmó cinco eventos de un lote ficticio y un archivo de evidencia. |
| Túnel cerrado | El central siguió disponible en PCELET27. La sede WSL registró otro lote y dejó cinco eventos y un archivo en cola. |
| Túnel reabierto | Un nuevo proceso de sincronización envió los pendientes. El central confirmó los cinco eventos y el archivo, y mantuvo las confirmaciones originales al reenviar la liberación de la primera placa y su archivo. |
| Verificación y cierre | Se comprobaron los SHA-256 de las dos copias en PCELET27, la disponibilidad de ambos originales en la sede y el retiro del entorno temporal remoto. |

Para repetir el piloto, usa una cuenta autorizada para reenviar hacia `127.0.0.1:8027`. Prepara el JSON privado de las sedes y arranca el central en PCELET27.

```bash
MEZZ_SYNC_SITES_FILE="$HOME/.config/daphne-pilot/sites.json" bash scripts/pcelet27_pilot.sh
```

En AlmaLinux sobre WSL, abre el túnel con la cuenta autorizada y verifica el servicio desde la estación.

```bash
ssh -NT -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=yes \
  -L 127.0.0.1:18027:127.0.0.1:8027 pcelet27
```

En otra terminal, configura `MEZZ_CENTRAL_URL=http://127.0.0.1:18027` y la ruta al token privado de la sede. Usa una base de sede y un directorio de evidencia del piloto. Ejecuta `bash scripts/local.sh sync-watch`, registra un alta y un archivo ficticios y comprueba su confirmación. Cierra el túnel, registra una segunda alta con un archivo distinto y reinicia el sincronizador. Al reabrir el túnel deben confirmarse ambos envíos pendientes, conservarse sus originales y coincidir el SHA-256 en el central.

### QC eléctrico simulado en v0.6.0

Actualiza primero el central a `v0.6.0` y aplica [la migración de QC](db/migrations/005_qc_pilot.sql) con `bash scripts/local.sh central-init`. En una estación existente, aplica sus migraciones con `bash scripts/local.sh init` y vuelve a iniciar la web y el sincronizador. El lanzador temporal de PCELET27 inicializa el central al arrancar.

1. Libera las placas en QA. En **QC**, crea una corrida y asigna hasta cinco placas a AFE distintos. El mapeo emulado conserva el canal local de 0 a 7 y su canal DAPHNE de 0 a 39.
2. Ejecuta **Prueba en caliente**. FD1-HD y FD2-VD FBK usan el monitor emulado con 50 lecturas por riel. En HPK ingresa las dos tensiones ficticias tomadas directamente en sus puntos de prueba. El consumo aparece como «No aplica».
3. Ejecuta **Barrido sinusoidal** para las placas con caliente conforme. La ficha de cada intento muestra los RMS, las amplitudes por frecuencia y los archivos descargables.
4. Con una cuenta revisora, cierra un intento con ambas etapas conformes mediante **Aceptar en simulación**. Un fallo o una ejecución inválida abre su propio NCR. Puedes autorizar una repetición, un retrabajo o el rechazo de la placa. El retrabajo habilita un nuevo ciclo de QA que requiere una recepción del lote posterior al retrabajo, una inspección visual y una nueva liberación. La placa conserva los resultados y disposiciones previos.

El perfil ficticio `qc-sim-v1` captura 32 muestras por forma de onda a 8 kHz, usa 1000 formas de onda por canal y por punto del barrido y fija las frecuencias en 250, 500 y 1000 Hz. El ruido es el promedio de los RMS individuales. El barrido estima la amplitud pico de la componente sinusoidal en la forma de onda promedio. Las tensiones, corrientes, amplitud de inyección y ventanas del perfil son valores de simulación. El segundo riel usa el nombre provisional «Riel 2».

Cada intento conserva por separado los CSV de ondas y de alimentación. La cola de la sede transmite los eventos QC y los archivos por las vías de sincronización existentes. El central conserva la trazabilidad por número de serie y las otras sedes consultan el último estado QC consolidado.

Ejecuta `bash scripts/local.sh verify-qc` para comprobar los 40 canales, las medidas HPK, la repetición y el retrabajo, la recuperación tras un corte y los SHA-256 de las copias con bases temporales en WSL. Las pruebas anteriores se ejecutan con `bash scripts/local.sh verify-sync`.

El 3 de diciembre de 2026 a las 14:31 (Asunción, UTC−03:00), se confirmó un intento FD1-HD desde WSL antes de cerrar el túnel real a PCELET27. Durante el corte se completó el QC de una FD2-VD HPK. Al reabrir el túnel, el sincronizador confirmó los pendientes y se verificó la consulta de ambos resultados desde otra sede. PCELET27 recibió 18 eventos y seis archivos ficticios. Los SHA-256 coincidieron con los originales y se retiró el central temporal.

### Diagnóstico de hardware en PCELET27 en v0.8.0

PCELET27 es la estación de adquisición de UNIMIB y alojará el servicio central de sincronización. El diagnóstico se ejecuta en PCELET27 con la cuenta de la estación. DAPHNE-010 responde en `193.206.157.36:40001`, ruta `mezz/0`. El Tektronix AFG3252, serial `C021179`, responde por VXI-11 en `172.29.253.2`, en la red local del banco.

Usa el perfil de arranque `default` de DAPHNE-010, que en este banco corresponde a `self-trigger` y a `daphne.service`. Si la placa está en modo experimental, cambia el perfil en la propia DAPHNE-010 con el selector instalado.

```bash
cd ~/scripts
sudo ./daphne-mode default
```

El [diagnóstico de banco](scripts/bench_diagnostic.py) reutiliza el cliente de DMEM `v0.40.0` para configurar y leer el front-end y capturar por SpyBuffer. Comprueba primero que responde el selector de disparo de SpyBuffer. La captura selecciona disparo por software y restituye la selección anterior si la cambió. Antes y después de configurar o adquirir se comprueba que ambos canales del Tektronix estén apagados.

El perfil del Tektronix prepara una forma de decaimiento exponencial, 15 kHz, amplitud programada de 75 mVpp por canal, carga de 50 Ω y polaridad invertida en CH2. Para programarlo, el operador debe desconectar físicamente el BNC **Trigger Out** y confirmar esa condición al invocar el comando. El conector puede emitir una señal ligada al perfil de CH1. Las operaciones de DAPHNE consultan el generador y dejan su configuración intacta. [Manual de Tektronix AFG3000](https://download.tek.com/manual/071163106web_0.pdf#page=66)

Con DMEM `v0.40.0` disponible en PCELET27, prepara un entorno Python 3.12 para el diagnóstico. La variable `DMEM_REF` apunta al repositorio de DMEM en PCELET27.

```bash
python3.12 -m venv "$HOME/.local/share/daphne-mezzanine-qaqc/bench-venv"
source "$HOME/.local/share/daphne-mezzanine-qaqc/bench-venv/bin/activate"
python -m pip install 'numpy>=1.26,<3' 'pyzmq>=25,<27' 'protobuf>=4.25,<7' python-vxi11==0.9
```

Consulta ambos equipos con `inspect-daphne` e `inspect-generator`. Usa un directorio de salida nuevo para cada operación. El diagnóstico conserva los parámetros, las lecturas y el estado de la operación en `diagnostic.json`.

```bash
python scripts/bench_diagnostic.py inspect-daphne --dmem-root "$DMEM_REF"
python scripts/bench_diagnostic.py inspect-generator --generator-ip 172.29.253.2

bench="$HOME/.local/share/daphne-mezzanine-qaqc/diagnostics/$(date -u +%Y%m%dT%H%M%SZ)"
generator=(--generator-ip 172.29.253.2 --generator-serial C021179)

python scripts/bench_diagnostic.py configure-daphne --apply "${generator[@]}" \
    --dmem-root "$DMEM_REF" --output "$bench/configure-daphne"
python scripts/bench_diagnostic.py capture --apply "${generator[@]}" \
    --dmem-root "$DMEM_REF" --afe 0 --slot 1 --waveforms 8 --samples 1024 --output "$bench/capture-afe0-slot1"
```

El comando `configure-daphne` aplica el perfil nominal de front-end de DMEM a los cinco AFE. El ejemplo de `capture` adquiere CH4–CH7, correspondientes a AFE0, slot 1. Para programar el Tektronix con Trigger Out desconectado, ejecuta `configure-generator` con `--apply`, `--trigger-out-disconnected`, `"${generator[@]}"` y un directorio nuevo.

Cada `channel_<N>.dat` contiene las cuentas ADC devueltas por SpyBuffer en enteros sin signo de 16 bits. El diagnóstico registra el orden de bytes, verifica el tamaño y el SHA-256, y conserva los archivos e informes como evidencia de puesta en marcha en la estación.

La primera prueba del 3 de diciembre de 2026 se efectuó en el perfil experimental Raw DMA que estaba cargado entonces. Sus datos se conservan como evidencia de esa prueba. El modo operativo del banco es `default`. La aplicación del perfil del Tektronix queda pendiente de desconectar Trigger Out.

El 3 de diciembre se confirmó en DAPHNE-010 el perfil `self-trigger`, firmware `0x0E8FAA9A` y `daphne.service` activo. Desde PCELET27 se aplicó el perfil nominal de DMEM y se capturaron por SpyBuffer ocho formas de onda de 1 024 muestras en cada canal CH4–CH7. Se verificaron por SHA-256 los cuatro archivos de 16 384 bytes. Ambas salidas del generador confirmaron OFF y el selector de disparo de DAPHNE volvió a su ajuste previo `all`.

#### Monitor del HD-Mezzanine en AFE4

Las lecturas de DMEM se dirigen al bloque AFE completo. En este banco el HD-Mezzanine está conectado a AFE4. `inspect-hdmezz` consulta las muestras del monitor y compara la configuración leída con el perfil nominal de DMEM. El perfil usa escalas de 200 mA en 5 V y CE, con umbrales de corte de 120 mA y 50 mA, respectivamente. El informe conserva las muestras en voltios, miliamperios y milivatios.

```bash
python scripts/bench_diagnostic.py inspect-hdmezz --dmem-root "$DMEM_REF" \
    --afe 4 --output "$bench/hdmezz-afe4-lectura"
```

`test-hdmezz` parte con ambas líneas apagadas, las alertas libres y los límites nominales verificados. Comprueba el Tektronix, aplica y relee los límites mediante la secuencia de DMEM, mide con 5 V y CE activos y apaga ambas líneas al terminar. El informe conserva cada respuesta de configuración, las lecturas bajo carga y la confirmación del apagado.

```bash
python scripts/bench_diagnostic.py test-hdmezz --apply "${generator[@]}" \
    --dmem-root "$DMEM_REF" --afe 4 --output "$bench/hdmezz-afe4-carga"
```

En la primera prueba de AFE4, DAPHNE confirmó la escritura y la lectura independiente de los dos límites nominales. Tras solicitar el encendido apareció una alerta de 5 V. El monitor indicó ambas líneas apagadas, con 0 V y sin una lectura estable bajo carga. El diagnóstico confirmó el apagado y conservó la alerta.

## Flujo de QA/QC de componentes

| Etapa | Registro y criterio de avance |
| --- | --- |
| Documentación de proveedor y recepción | Por lote, registrar y revisar certificado de conformidad, identificación de fabricación y montaje, BOM, resultados eléctricos del proveedor y desviaciones, dispensas o retrabajos aplicables. Verificar cantidad, embalaje, daños, etiquetas y consistencia documental. |
| Inspección visual y liberación de QA | Por placa, verificar número de serie y revisión, inspeccionar PCB, conectores, soldaduras, contaminación y daños, y adjuntar un registro fotográfico. La persona responsable verifica manipulación y almacenamiento, aprueba la liberación a QC cuando se cumplen las condiciones de QA y documenta cualquier autorización de excepción por NCR. |
| Prueba en caliente | Por placa, medir y verificar las líneas de alimentación según la variante y medir el ruido de base de cada canal sin señal inyectada. El resultado de ruido es el promedio de los RMS individuales de 1000 formas de onda por canal. En HD y VD FBK, el consumo reportado es el promedio de 50 lecturas tras estabilizar la alimentación. |
| Barrido sinusoidal (*sine sweep*) | Por canal y frecuencia, inyectar una señal sinusoidal sincronizada, adquirir 1000 formas de onda, promediarlas y extraer la amplitud de la forma de onda promedio. Registrar esa amplitud como respuesta del canal en el punto de frecuencia. |
| Revisión y disposición | Revisar las dos etapas eléctricas, los datos, los parámetros y las evidencias del intento. Abrir NCR ante fallo eléctrico o ejecución inválida, conservar el historial y registrar la disposición. Los retrabajos requieren repetir la secuencia completa de QA/QC. |

**Configuración del ensayo.** La figura 1 muestra cinco mezzanines en una DAPHNE autónoma, una por AFE y ocho canales por módulo. Una corrida puede adquirir datos en paralelo, con una asignación registrada entre DAPHNE, AFE y número de serie de cada placa. Las mediciones, la revisión y la disposición se registran por número de serie. El mapeo de ocho canales por mezzanine sigue la figura 1 y las secciones 2.1 y 3.1.

| Variante | Verificación de alimentación |
| --- | --- |
| FD1-HD | Medir corriente y verificar tensión de ambas líneas mediante el monitor de la mezzanine. La sección 2.3 las denomina +5 V y +3,3 V. |
| FD2-VD FBK | Aplicar el mismo procedimiento y criterios de FD1-HD, según la sección 3.3. |
| FD2-VD HPK | Medir tensiones directamente en los puntos de prueba y registrar el resultado. La medición de consumo tiene estado «no aplica». El ruido y el barrido siguen el procedimiento común. |

El perfil de barrido y las ventanas de aceptación se definirán más adelante con la caracterización de una muestra representativa de preproducción en el banco aprobado. El banco registrará las mediciones y sus parámetros. La decisión formal de PASS/FAIL en producción requerirá los criterios aprobados y la identificación de su versión. Quedan pendientes los límites, el rango y los puntos del barrido, la amplitud de inyección y la confirmación del nombre y punto de medida de la segunda línea, descrita como +3,3 V en el PDF y como CE en el cliente DMEM.

Los datos adquiridos y sus parámetros deben quedar disponibles en un formato legible como CSV. La política de la página 15 requiere preparar el registro para DUNE Hardware Database después de completar y revisar el QA/QC, enlazado por número de serie y con revisión, fecha, institución, métricas y referencia a los datos brutos. La sincronización con PCELET27 y la publicación en DUNE Hardware Database son pasos distintos.

## Propuesta de arquitectura entre sedes

El esquema `tests_stand_database_scheme` sitúa la base principal en PCELET27 (UNIMIB). Cada institución tendría una estación Linux o WSL, una DAPHNE, un generador de ondas y almacenamiento local. La propuesta inicial es que el software de cada banco controle sus instrumentos en la red local y se comunique con un servicio central en PCELET27 mediante un túnel SSH. Se verificó desde esta computadora que el alias `daphne-JTAG-server` devuelve el nombre de host `pcelet27`.

### Decisiones acordadas

- Cada institución recibe un lote de la producción total y completa todo el QA/QC de sus placas. La sede da de alta el lote y forma su lista de números de serie al recibir físicamente las placas. Cada número de serie es único en toda la producción.
- Durante un corte, la sede conserva todas sus atribuciones sobre su lote, incluidos el alta local de placas, los ensayos, el registro de no conformidades y la liberación por un usuario autorizado. La liberación queda registrada con su responsable y fecha en la sede. Al volver la conexión, la sincronización con PCELET27 se reanuda automáticamente.
- Cada sede puede consultar las placas de las demás instituciones por número de serie y ver el estado de cada etapa de QA/QC. La edición de los registros corresponde a la institución que recibió la placa y se rige por los permisos de sus usuarios.
- Las formas de onda, fotos, documentos y demás archivos de evidencia se conservan en la sede y se copian automáticamente a UNIMIB al restablecerse la conexión. Cada sede conserva sus archivos locales después de que UNIMIB confirme la recepción.

| Componente | Responsabilidad propuesta |
| --- | --- |
| Estación de cada sede | Autentica a sus operadores y comprueba sus permisos localmente. Mantiene disponibles los procedimientos y perfiles necesarios para el QA/QC. Registra resultados, evidencia, el modelo y el número de serie de cada instrumento usado. Los controladores por modelo traducen las operaciones comunes del banco al generador instalado. |
| Base local y sincronización | Guarda el alta de un lote o una placa y cada cambio de QA/QC junto con su registro de envío pendiente en la misma transacción. Usa identificadores generados localmente y conserva el orden de los cambios de cada placa. La sede reintenta al reconectar, incluso después de un reinicio. El central confirma cada cambio tras guardarlo y reconoce las repeticiones sin duplicar registros. Cada sede muestra cuándo recibió el último estado de las placas de otras instituciones. |
| Servicio central y base principal | Identifica la sede por su credencial de servicio, comprueba que la placa pertenece a un lote registrado por esa sede y consolida el historial con fecha de registro local y fecha de recepción central. Publica el estado de cada etapa por número de serie para consulta de otras sedes y aplica los permisos de edición en el servidor. |
| Túnel SSH | Cada sede inicia un reenvío local hacia el servicio de sincronización de PCELET27. El túnel se vincula a la interfaz loopback de la estación y transporta las solicitudes de ese servicio. Las conexiones a PostgreSQL y a los instrumentos quedan en sus respectivas redes. |

Una réplica PostgreSQL en modo *hot standby* admite consultas de solo lectura. La replicación lógica puede aplicar cambios entrantes en tablas con escrituras locales, con riesgo de conflictos que detengan la réplica. Para mantener la operación durante un corte, la propuesta usa una base local escribible por sede. Cada sede origina los cambios de su lote y PCELET27 reúne los historiales cuando hay conexión. El estado del QA/QC y el del envío se registran por separado. Una placa liberada puede aparecer como pendiente de sincronización en su sede. [Hot Standby de PostgreSQL](https://www.postgresql.org/docs/18/hot-standby.html) · [Conflictos de replicación lógica](https://www.postgresql.org/docs/18/logical-replication-conflicts.html) · [LocalForward de OpenSSH](https://man.openbsd.org/ssh_config#LocalForward)

### Registro y conciliación propuestos

- Cada lote queda vinculado a la sede que lo registra y cada placa a su lote. El número de serie identifica la placa física. Los identificadores internos generados en la sede permiten registrar lotes, placas y cambios aun durante un corte y reconocer sus reenvíos al sincronizar.
- La estación detecta números de serie ya registrados en su propia base. PCELET27 verifica la unicidad en toda la producción al recibir un alta. Si dos sedes registran el mismo número durante un corte, PCELET27 abre una incidencia para conciliación y conserva el historial y la evidencia de ambos registros para revisión. La asignación existente se mantiene hasta resolver el conflicto.
- La consulta entre sedes muestra el número de serie, la institución responsable, el estado de cada etapa y la fecha de la última sincronización. Durante un corte se muestra el último estado recibido. Las etapas y sus reglas se definirán con el plan QA/QC.

### Copia de evidencia a UNIMIB

- La sede vincula cada archivo a su registro de origen, por ejemplo, un lote, una inspección o un ensayo. Guarda el identificador del archivo, su tamaño, su suma de verificación y el estado del envío.
- La propuesta es sincronizar por separado los registros de QA/QC y los archivos. Así, PCELET27 puede actualizar el estado de una placa mientras continúa la copia de su evidencia. La base principal guarda el vínculo al registro, los metadatos y la referencia al archivo en el almacenamiento de UNIMIB.
- El central confirma el archivo tras verificar que está completo y que su suma de verificación coincide. Los envíos interrumpidos se reintentan al reconectar. Si se pierde la confirmación, el central reconoce el mismo archivo por su identificador y su suma de verificación.

La confirmación actualiza el estado del envío y la copia local sigue disponible en la sede. El almacenamiento local debe dimensionarse para el volumen acumulado de evidencia de cada sede.

### Primer piloto

Simular PCELET27 y dos sedes con instrumentos emulados y datos de ensayo de HD, VD FBK y VD HPK. Usar parámetros y resultados ficticios, identificados como datos de prueba, para comprobar las transiciones del flujo. Cortar el túnel de una sede y registrar un lote y una placa. Completar QA, prueba en caliente, barrido y revisión final local, y reiniciar la estación antes de reconectar. Usar una corrida simulada con cinco placas para verificar que cada medición queda vinculada al serial y a los canales correctos, incluida la medición directa de tensión para HPK. Simular la pérdida de una confirmación tras el guardado central y verificar que el reenvío conserva un único historial con el responsable y la fecha originales de liberación.

Comprobar que la otra sede ve el estado actualizado de cada etapa por número de serie y que el servidor rechaza intentos de editar etapas ajenas o de controlar los instrumentos de otra institución. Registrar también el mismo número de serie en las dos sedes desconectadas y comprobar que la sincronización detecta el conflicto y preserva los dos historiales para revisión.

Generar una forma de onda y adjuntar una foto y un documento durante el corte. Tras reconectar, interrumpir una transferencia a mitad de camino y simular también la pérdida de confirmación de un archivo ya guardado. Verificar que UNIMIB recibe una copia íntegra de cada archivo, vinculada a su registro, sin duplicados. Después de confirmar los envíos y reiniciar la estación, comprobar que todos los archivos originales siguen disponibles en la sede.

## Referencia de implementación

El banco DMEM se estudió en la etiqueta `v0.40.0`, commit `21ace074aaff8f59503368f8600dd5b07e2f846a`. El clon de referencia está en el directorio hermano `dmem-qaqc-test-stand` y su origen SSH es `pcelet04:/home/cristaldo/dmem_qaqc/dmem-qaqc-test-stand`.

Se pueden reutilizar los patrones de recepción, inspección, liberación de QA, revisión de resultados, NCR e historial de intentos. El barrido de DMEM sirve de referencia para controlar los instrumentos y analizar las formas de onda. El nuevo flujo aplica sus reglas a cada serial y usa las mediciones y ventanas aprobadas para las variantes de mezzanine.

| Área | Implementación en DMEM | Archivos de referencia en el clon |
| --- | --- | --- |
| Aplicación | FastAPI y plantillas Jinja2 para la interfaz, SQLAlchemy y PostgreSQL para persistencia, y migraciones SQL numeradas con un registro de aplicación. | `app/application.py`, `app/models.py`, `db/migrations/`, `scripts/migration_ledger.py` |
| QA | Registra proveedor, lote y número de serie. La documentación y las inspecciones de recepción y visual condicionan la liberación de QA. | `app/routers/qa.py`, `app/services/qa.py`, `app/domain/qa_policy.py` |
| QC y no conformidades | El flujo DMEM agrupa placas liberadas en pares y encadena WP, CT y WVT. La revisión final verifica los resultados y los NCR bloqueantes. Su modelo conserva los intentos, las disposiciones y las acciones de retrabajo o repetición. | `app/domain/qc_policy.py`, `app/domain/qc_review_policy.py`, `app/services/ncr_closure.py` |
| Control de HD Mezzanine | El cliente selecciona el AFE y accede a `daphneServer` por ZeroMQ y Protobuf. El flujo de encendido verifica la configuración antes de activar las líneas. El monitor reporta voltaje, corriente, potencia y alertas de 5 V y CE. Los campos `3V3` del protocolo corresponden a CE. | `app/services/daphne/hdmezz.py`, `app/services/daphne/operations.py`, `tests/test_hdmezz_server_contract.py` |
| Evidencia de ensayo | Las adquisiciones asocian muestras de telemetría y formas de onda con un trabajo. Los archivos brutos tienen suma de verificación y las métricas y gráficas se generan por separado para la revisión. | `app/services/qc_acquisition.py`, `app/services/qc_metrics.py`, `app/services/qc_review.py` |

El cliente HD Mezzanine de `v0.40.0` usa TCP `40001`, definido en `app/services/daphne/constants.py`. La referencia `docs/hdmezz-integration-reference.md` describe el contrato y todavía menciona el puerto anterior `9876`.
