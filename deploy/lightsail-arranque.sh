#!/bin/bash
# Script de arranque de la instancia Lightsail (Ubuntu 24.04).
# Pégalo en "Launch script" al crear la instancia: instala Docker, descarga la
# app y deja preparado /opt/dfin. No arranca la app: falta rellenar .env.
# Lightsail antepone sus propias líneas al script, así que corre con sh (no bash): solo opciones POSIX.
set -eux

# 2 GB de swap: el plan de 1 GB de RAM se queda corto al construir la imagen.
if [ ! -f /swapfile ]; then
    fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

apt-get update
apt-get install -y docker.io docker-compose-v2 git
systemctl enable --now docker
usermod -aG docker ubuntu

git clone -b miguel/aws-v2 https://github.com/VictorArgenta/App-Procesos-FinancierosWEB.git /opt/dfin
cd /opt/dfin
cp .env.example .env
chmod 600 .env
mkdir -p datos/Empresas datos/auditoria datos/privado
chown -R ubuntu:ubuntu /opt/dfin
