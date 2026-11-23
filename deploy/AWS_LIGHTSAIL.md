# Despliegue en AWS (Lightsail)

## Por qué Lightsail

Es la opción más barata que encaja con cómo funciona la app:

- La app guarda en disco todo lo que genera (memoria de chats, informes, escenarios, índice de búsqueda, logs). Lightsail es un servidor con disco propio, así que no hace falta S3 ni EFS.
- La empresa activa vive en la memoria del proceso, así que la app va con un solo proceso. Un servidor pequeño basta.
- El precio es fijo al mes e incluye la IP, el disco de 40 GB y el tráfico. El plan de 1 GB de RAM cuesta unos 7 USD al mes (comprueba el precio actual en la consola). Si se queda corto, se sube de plan desde una instantánea.
- App Runner, ECS o Fargate cuestan más y no tienen disco persistente. EC2 es parecido de precio pero necesita más configuración (IP, discos, grupos de seguridad).

Los datos de la empresa llegan al servidor así:

- **Con el repositorio:** la configuración de `Empresas/META/` (tema, sector, competidores, KPIs, diccionario, logo y los 10-K en HTML). Va dentro de la imagen y al arrancar se copia a `datos/Empresas/` sin pisar nada.
- **Lo que la app genera después** se queda en `datos/` en el disco del servidor.
- **Los PDF** no se suben al repositorio, que es público. Se copian aparte (paso 7).

## Pasos

1. **Crear la instancia.** En la consola de AWS ve a **Lightsail → Create instance**:
   - Plataforma: *Linux/Unix*. Blueprint: *OS Only → Ubuntu 24.04 LTS*.
   - Región: la más cercana (p. ej. París o Fráncfort).
   - En **Add launch script**, pega el contenido de [`lightsail-arranque.sh`](lightsail-arranque.sh).
   - Plan: 1 GB de RAM con IPv4 pública.
   - Nombre: `dfin`.
2. **Configurar la red.** En la pestaña *Networking* de la instancia:
   - Crea una **IP estática** y asóciala a la instancia. Es gratis mientras esté asociada.
   - En el firewall IPv4, añade la regla **HTTPS (443)**. HTTP (80) y SSH (22) ya vienen abiertos.
3. **Esperar al script.** Entra por SSH desde el navegador (*Connect using SSH*) y ejecuta:
   ```bash
   cloud-init status --wait     # hasta que diga "status: done"
   ```
4. **Rellenar `.env`:**
   ```bash
   cd /opt/dfin
   nano .env
   ```
   - `ANTHROPIC_API_KEY` y `GOOGLE_API_KEY`.
   - `APP_PASSWORD`: obligatoria. Sin ella la app no arranca. El usuario es `APP_USER`, por defecto `admin`.
   - `SITE_ADDRESS`: la IP estática con guiones más `.sslip.io`, p. ej. `3-120-45-67.sslip.io`. Así el HTTPS sale gratis y solo. Con `:80` iría sin HTTPS y la contraseña viajaría en claro.
   - Gmail: solo si se usa el módulo de inversores.
5. **Arrancar.** La primera vez tarda unos 5 a 10 minutos, porque construye la imagen.
   ```bash
   docker compose up -d --build
   docker compose logs -f app   # Ctrl+C para salir
   ```
6. **Entrar.** Abre `https://<ip-con-guiones>.sslip.io`, pon el usuario y la contraseña y elige **META** en el selector. La primera vez indexa los documentos en segundo plano.
7. **Subir los PDF (opcional).** Desde tu PC:
   - Descarga la clave SSH de la región en *Lightsail → Account → SSH keys*.
   - Copia los PDF al servidor:
     ```bash
     scp -i LightsailDefaultKey.pem Meta/docs/*.pdf ubuntu@<IP>:/opt/dfin/datos/Empresas/META/docs/
     ```
   - Reinicia la app con `docker compose restart app` y vuelve a elegir META. Solo se indexan los ficheros nuevos.

## Mantenimiento

- **Actualizar la app:**
  ```bash
  cd /opt/dfin && git pull && docker compose up -d --build
  ```
- **Copia de seguridad:**
  - Instantánea de la instancia en Lightsail (*Snapshots*).
  - O un comprimido de los datos: `tar czf datos.tgz datos/`.
- **Coste de la IA:** la página *Coste* de la app lleva el acumulado en `datos/Empresas/<TICKER>/auditoria/coste_tokens.txt`.
- **Añadir otra empresa:** crea `datos/Empresas/<TICKER>/` en el servidor con la misma estructura que META.
