FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MPLCONFIGDIR=/tmp/matplotlib

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Las empresas del repositorio son la semilla: al arrancar se copian al volumen
# /app/Empresas sin pisar lo que ya haya (memoria, informes, escenarios...).
RUN mkdir -p Empresas && mv Empresas /app/empresas_semilla \
    && chmod +x deploy/entrypoint.sh

EXPOSE 5000

ENTRYPOINT ["deploy/entrypoint.sh"]
# Un solo worker: la empresa activa vive en memoria del proceso (TICKER_FIJO).
# Los hilos atienden peticiones en paralelo; el timeout cubre las llamadas largas a la IA.
CMD ["gunicorn", "--workers", "1", "--threads", "8", "--timeout", "600", \
     "--bind", "0.0.0.0:5000", "--access-logfile", "-", "app:app"]
