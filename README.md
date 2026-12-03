# HD Mezzanine QA/QC test stand

Repositorio del futuro banco de QA/QC de la HD Mezzanine para ensayos a temperatura ambiente. Las etapas, las mediciones requeridas y los criterios de aceptación quedan pendientes de la revisión del plan QA/QC de la HD Mezzanine.

## Referencia de implementación

El banco DMEM se estudió en la etiqueta `v0.40.0`, commit `21ace074aaff8f59503368f8600dd5b07e2f846a`. El clon de referencia está en el directorio hermano `dmem-qaqc-test-stand` y su origen SSH es `pcelet04:/home/cristaldo/dmem_qaqc/dmem-qaqc-test-stand`.

| Área | Implementación en DMEM | Archivos de referencia en el clon |
| --- | --- | --- |
| Aplicación | FastAPI y plantillas Jinja2 para la interfaz, SQLAlchemy y PostgreSQL para persistencia, y migraciones SQL numeradas con un registro de aplicación. | `app/application.py`, `app/models.py`, `db/migrations/`, `scripts/migration_ledger.py` |
| QA | Registra proveedor, lote y número de serie. La documentación y las inspecciones de recepción y visual condicionan la liberación de QA. | `app/routers/qa.py`, `app/services/qa.py`, `app/domain/qa_policy.py` |
| QC y no conformidades | El flujo DMEM agrupa placas liberadas en pares y encadena WP, CT y WVT. La revisión final verifica los resultados y los NCR bloqueantes. Su modelo conserva los intentos, las disposiciones y las acciones de retrabajo o repetición. | `app/domain/qc_policy.py`, `app/domain/qc_review_policy.py`, `app/services/ncr_closure.py` |
| Control de HD Mezzanine | El cliente selecciona el AFE y accede a `daphneServer` por ZeroMQ y Protobuf. El flujo de encendido verifica la configuración antes de activar las líneas. El monitor reporta voltaje, corriente, potencia y alertas de 5 V y CE. Los campos `3V3` del protocolo corresponden a CE. | `app/services/daphne/hdmezz.py`, `app/services/daphne/operations.py`, `tests/test_hdmezz_server_contract.py` |
| Evidencia de ensayo | Las adquisiciones asocian muestras de telemetría y formas de onda con un trabajo. Los archivos brutos tienen suma de verificación y las métricas y gráficas se generan por separado para la revisión. | `app/services/qc_acquisition.py`, `app/services/qc_metrics.py`, `app/services/qc_review.py` |

El cliente HD Mezzanine de `v0.40.0` usa TCP `40001`, definido en `app/services/daphne/constants.py`. La referencia `docs/hdmezz-integration-reference.md` describe el contrato y todavía menciona el puerto anterior `9876`.
