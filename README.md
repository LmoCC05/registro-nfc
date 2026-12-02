# Registro NFC

Aplicación local en Python y FastAPI. El panel web permite administrar personas y tarjetas, simular lecturas, consultar el historial y exportarlo a CSV. PostgreSQL guarda los datos por separado. `crear_registro_nfc.sql` es el script de instalación del esquema de marcaciones.

## Ejecutar desde VS Code

Abre esta carpeta y usa la terminal PowerShell integrada. Si aún no existe el entorno `.venv`, créalo e instala las dependencias.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Con PostgreSQL activo y la base `registro_nfc` creada, registra tu primera cuenta. La terminal pedirá la contraseña de PostgreSQL y después te permitirá elegir la contraseña de la aplicación. Los caracteres de las contraseñas quedan ocultos al escribir. El comando prepara las tablas de autenticación si faltan.

```powershell
.\.venv\Scripts\python.exe app.py iniciar --primer-admin --usuario admin
```

Abre [el panel local](http://127.0.0.1:8000/) e inicia sesión con la cuenta de la aplicación. El servidor solo escucha en este equipo. Detén el servidor con `Ctrl+C`.

El rol `administrador` puede agregar personas, asignar y desactivar tarjetas y simular lecturas. Para crear una cuenta que solo vea el historial y descargue CSV, ejecuta `.\.venv\Scripts\python.exe app.py crear-usuario --rol consulta`.

En el historial puedes combinar los filtros de persona, día y hora. La hora coincide con el minuto completo en horario de Santiago. El CSV descarga todas las filas que coinciden con los filtros aplicados.

En **Personas y tarjetas**, usa **Dar de baja** cuando una persona se vaya. Sus tarjetas quedarán desactivadas y sin asignación, y podrás seguir consultando sus marcaciones. Usa **Reactivar** si vuelve y asígnale una tarjeta. Para un cambio de tarjeta, usa **Retirar tarjeta** en la anterior y asigna la nueva a la persona.

## Simular una lectura

En **Personas y tarjetas**, agrega una persona ficticia y asígnale una tarjeta activa con un identificador de prueba. En **Simulador**, selecciona esa tarjeta y registra una entrada y una salida. Estas marcaciones quedan guardadas en la base con el lector `SIMULADOR` y aparecen en el historial y en el CSV.

## Contrato inicial del lector

La integración usa `POST /api/registros` con JSON y `Authorization: Bearer <token-del-lector>`. Define un valor secreto en la variable de entorno `NFC_LECTOR_TOKEN` antes de iniciar la aplicación. Sin esa variable, el endpoint rechaza las lecturas externas. La simulación del panel funciona con la sesión de administrador.

```json
{
  "identificador_nfc": "NFC-PRUEBA-001",
  "tipo": "entrada",
  "lector_id": "RECEPCION",
  "evento_id": "cb543242-30bc-4987-9f4e-7245ece88010",
  "ocurrido_en": "2026-11-26T08:30:00-03:00"
}
```

`tipo` admite `entrada` o `salida`. El identificador NFC debe coincidir con una tarjeta activa y asignada. `ocurrido_en` es opcional y, si se omite, PostgreSQL usa la hora de recepción. El lector debe generar un UUID por evento y reutilizar el mismo UUID y los mismos datos al reintentar. La API devuelve `duplicado: true` si ya lo recibió y `409` si se reutiliza con datos distintos. La documentación interactiva está en [la página de la API](http://127.0.0.1:8000/docs).

El modo local usa PostgreSQL en `127.0.0.1:5432`, con la base `registro_nfc` y el usuario `postgres`. Se pueden ajustar `PGHOST`, `PGPORT`, `PGDATABASE` y `PGUSER` desde la terminal. Mantén el servicio en modo local hasta definir el despliegue, el acceso del lector y las credenciales del servicio.
