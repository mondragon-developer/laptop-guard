# Acceso de asistentes en Laptop Guard

El acceso de asistentes permite que una integración autorizada solicite una sesión temporal. La llave de la integración es distinta de la combinación del propietario. Se genera localmente, se almacena cifrada y no se muestra en el chat, los comandos ni los registros.

Esta función está disponible en **Windows**. Una credencial identifica una integración configurada; no demuestra qué modelo de IA produjo una acción.

## Elegir el modo

| Modo | Comportamiento |
| --- | --- |
| `background` — segundo plano | Conserva la protección de entrada de Laptop Guard. Adecuado para archivos, comandos y conexiones al navegador que funcionen sin controlar el escritorio físico. |
| `supervised` — visual supervisado | Retira la advertencia y libera temporalmente el teclado y el mouse. Alguien frente al computador también puede usarlo durante ese intervalo. |

La autorización de una sesión visual no significa que la entrada ya se haya liberado. El estado `guard.state` debe confirmar `supervised` antes de comenzar una tarea visual. La conexión local debe seguir funcionando para recibir confirmaciones.

Laptop Guard sigue siendo una alarma y una protección de entrada de una aplicación; no sustituye la pantalla de bloqueo segura de Windows. Conservar el bloqueo físico y permitir trabajo visual independiente requiere un entorno separado o una conexión compatible verificada.

La llave del asistente no desbloquea una sesión bloqueada por Windows ni reemplaza su autenticación. El estado `supervised` confirma la retirada de los controles de Laptop Guard; no confirma que una pantalla segura del sistema esté accesible.

## Autorizar una integración

1. Abre **Acceso de asistentes** en Laptop Guard. También puedes abrirlo con `LaptopGuard.exe --assistant-settings` o `python guard_app.py --assistant-settings`.
2. Introduce tu combinación de propietario actual, separando las teclas con `+`. No se muestra un valor de ejemplo ni se acepta una combinación de recuperación por defecto si la configuración falta o está dañada.
3. Abre la pestaña **Autorizar integración** y escribe un nombre y su límite por sesión. El valor inicial es 30 minutos; el máximo permitido es 60 minutos.
4. Habilita **Permitir modo visual supervisado** únicamente para integraciones que deban liberar el escritorio. Por defecto, solo se permite el modo en segundo plano.
5. Pulsa **Crear credencial local**. La aplicación vuelve a **Integraciones** y selecciona la fila nueva. Copia el identificador si lo necesitas para los comandos; no es una contraseña.

Puedes cambiar de pestaña con **Ctrl + Tab** o con **Alt + I** / **Alt + A**. El estado y el botón para finalizar la sesión permanecen visibles en ambas pestañas.

Autorizar una integración no inicia una sesión y no desactiva la protección. Desde la misma ventana puedes revocar una credencial o finalizar la sesión activa. Una credencial revocada permanece en la lista para identificarla, pero ya no puede iniciar ni mantener sesiones.

La administración verifica al propietario antes de consultar o modificar credenciales. Tres intentos fallidos bloquean nuevos intentos durante 30 segundos en esa ventana.

## Usar la conexión local

Ejecuta los comandos bajo la misma cuenta de Windows y sobre la misma instalación de Laptop Guard que autorizó la integración. Los ejemplos usan identificadores ilustrativos; reemplázalos por los devueltos en tu instalación.

```powershell
python assistantctl.py clients
python assistantctl.py status --client INTEGRATION_ID
```

### Trabajo en segundo plano

```powershell
python assistantctl.py start --client INTEGRATION_ID --mode background --minutes 30
```

### Trabajo visual supervisado

La credencial debe permitir este modo. Cada solicitud también debe reconocer explícitamente que libera la entrada física:

```powershell
python assistantctl.py start --client INTEGRATION_ID --mode supervised --minutes 30 --acknowledge-physical-access
```

La respuesta JSON incluye el identificador de sesión, el modo, el tiempo restante y el estado observado del guard. Consulta `status` para confirmar el cambio de estado antes de usar la pantalla.

### Mantener y terminar una sesión

El conector debe enviar una señal de actividad al menos cada 30 segundos. Tras 90 segundos sin señal, el permiso caduca. Esta señal no prolonga el límite total de la sesión.

```powershell
python assistantctl.py heartbeat --client INTEGRATION_ID --session SESSION_ID
python assistantctl.py stop --client INTEGRATION_ID --session SESSION_ID
```

Solo hay una sesión activa a la vez. Otra solicitud `start` no toma el control de una sesión existente ni reinicia su duración. Para una sesión nueva debe haber terminado la anterior.

Si la tarea es un proceso concreto, `run` administra las señales de actividad mientras ese proceso continúa y solicita finalizar la sesión cuando termina:

```powershell
python assistantctl.py run --client INTEGRATION_ID --mode background --minutes 30 -- python my_task.py
```

`run` distingue el fin de la tarea (`task_finished`) de la confirmación del fin del permiso (`session_end_confirmed`). Si no puede confirmar la finalización de la sesión, devuelve un error aunque el proceso haya terminado correctamente. La confirmación del permiso no sustituye la consulta de `guard.state` para verificar el bloqueo de entrada.

En modo visual, `run` comprueba que el guard confirma `supervised` antes de lanzar el proceso y en cada señal de actividad. Si el estado deja de ser reciente, se pierde la conexión o vuelve la protección, intenta detener el proceso y finalizar el permiso. Administra únicamente el proceso hijo que lanzó directamente; no controla todos sus posibles descendientes. Evita tareas que se separen del proceso principal o dejen procesos independientes funcionando.

No uses un proceso que permanece abierto sin relación con el trabajo para mantener artificialmente una sesión. El nombre de una aplicación abierta no es una autorización ni una prueba de que exista una tarea activa.

### Aplicación empaquetada

El ejecutable de Windows no abre una consola. Puede usar la misma interfaz de cliente mediante `--assistant-client` y escribir la respuesta en un archivo con `--output`:

```powershell
.\LaptopGuard.exe --assistant-client status --client INTEGRATION_ID --output .\assistant-status.json
```

Coloca `--output` antes del separador `--` cuando utilices `run`. Las respuestas contienen metadatos y estados, no claves. Conserva la ubicación de datos de la instalación al mover o actualizar la aplicación.

## Límites, revocación y recuperación

- El límite efectivo es el menor entre la duración solicitada, el límite de la credencial y 60 minutos. Las solicitudes fuera de los límites se rechazan; el cliente debe solicitar un valor permitido.
- Las sesiones existen en memoria y no sobreviven a un reinicio del servicio. Reiniciar no renueva un permiso anterior.
- Mientras existe una sesión válida, el servicio solicita evitar la suspensión automática por inactividad, incluso para trabajo en segundo plano. Libera esa solicitud al terminar y no modifica el plan de energía. Esto no impide una suspensión manual, el cierre de tapa, la batería crítica ni otras políticas del sistema.
- La revocación impide solicitudes futuras y termina la sesión asociada. Consulta el estado de protección para confirmar la transición de vuelta.
- Si el servicio deja de responder, el guard invalida localmente la sesión visual que conocía y vuelve a proteger la entrada. Recuperar la conexión no reabre automáticamente esa sesión. Solicita una sesión nueva; si el servicio todavía conserva la anterior, primero termínala con `stop`. Un estado guardado no es prueba de autorización vigente.
- La ventana de administración diferencia **entrada bloqueada**, **entrada física liberada**, **vigilancia sin bloqueo de entrada**, **protección no activa** y **estado no confirmado**. Si Windows rechaza la supresión y solo quedan escuchas pasivas, el estado indica expresamente que teclado y mouse no están bloqueados. Cerrar esa ventana no cambia el modo de protección.
- El acceso del asistente no permite cambiar la combinación del propietario, borrar el historial ni desactivar permanentemente Laptop Guard.

## Protección de las credenciales

La implementación utiliza un canal local de Windows con permisos restringidos, mensajes firmados con HMAC y protección contra repetición. El canal rechaza clientes remotos; no abre un puerto de red. Las credenciales se protegen mediante DPAPI para la cuenta de Windows y se guardan en el directorio privado `assistant_access` de los datos de la aplicación. Ese directorio debe excluirse de Git y de las distribuciones públicas.

**El límite de confianza es la cuenta de Windows.** Un programa que ya puede ejecutar código con tu misma cuenta y modificar Laptop Guard puede interferir con él. Las credenciales por integración evitan accesos accidentales y permiten revocación individual; no crean una barrera de seguridad contra programas hostiles con los mismos permisos del usuario.

No copies el almacén de credenciales al repositorio, no compartas sus archivos y no añadas secretos como argumentos de consola. Si los archivos cifrados están dañados o no corresponden a la cuenta, la aplicación rechaza el acceso; no los reemplaza silenciosamente por credenciales nuevas.
