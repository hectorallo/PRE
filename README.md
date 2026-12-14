# Comparador de precios — app Android

La app consulta las tiendas directo desde el teléfono (`www/api.js`, port de `server.py`). No necesita servidor.

## Cómo sacar el APK
1. Copiá estos archivos a la raíz del repo (conviven con `server.py` y `static/`).
2. En GitHub: Settings → Secrets and variables → Actions → New secret: `COTO_KEY` con tu clave de Coto.
3. Creá un tag: `git tag v1.0.0 && git push --tags` (o corré el workflow a mano desde la pestaña Actions).
4. Bajá `comparador-precios.apk` desde Releases e instalalo en el celu (hay que permitir "instalar apps de orígenes desconocidos").

La clave de Coto va dentro del APK; no la subas al repo.

El escáner usa ML Kit (`@capacitor-mlkit/barcode-scanning`): en la app abre el escáner de Google y no pide permiso de cámara. La primera vez puede descargar un módulo de Google Play Services.
