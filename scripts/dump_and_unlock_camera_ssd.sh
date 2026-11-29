#!/usr/bin/env bash
# ==============================================================================
# Скрипт Машеньки для Live USB:
# 1. Безопасное снятие слепка (Read-Only) с M.2 NVMe SSD спецкамеры Starlink
# 2. Разблокировка SSH root-доступа по сети (добавление SSH-ключа и пароля)
# Проект: Camera_Starlink
# ==============================================================================

set -eo pipefail

RED='\033[1;31m'
GREEN='\033[1;32m'
YELLOW='\033[1;33m'
BLUE='\033[1;34m'
CYAN='\033[1;36m'
NC='\033[0m' # No Color

echo -e "${CYAN}================================================================${NC}"
echo -e "${CYAN}   МАШЕНЬКА: АВТОМАТИЧЕСКИЙ СНЯТИЕ СЛЕПКА И РАЗБЛОКИРОВКА SSD   ${NC}"
echo -e "${CYAN}   Спецкамера дрона Starlink (MBNVSOM VER3 / NVIDIA Jetson)     ${NC}"
echo -e "${CYAN}================================================================${NC}"
echo ""

# Проверка root прав
if [ "$EUID" -ne 0 ]; then
    echo -e "${RED}[ОШИБКА] Этот скрипт необходимо запускать от root (sudo $0)${NC}"
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKUP_DIR="${SCRIPT_DIR}/camera_backup_$(date +'%Y%m%d_%H%M%S')"
mkdir -p "${BACKUP_DIR}"

LOG_FILE="${BACKUP_DIR}/dump_execution.log"
exec > >(tee -a "${LOG_FILE}") 2>&1

echo -e "${YELLOW}[1/6] Поиск накопителя M.2 NVMe...${NC}"
NVME_DEV=""
for dev in /dev/nvme*n1; do
    if [ -b "$dev" ]; then
        NVME_DEV="$dev"
        break
    fi
done

if [ -z "${NVME_DEV}" ]; then
    echo -e "${RED}[ОШИБКА] Накопитель NVMe не обнаружен! Проверь установку SSD в слот.${NC}"
    lsblk
    exit 1
fi

echo -e "${GREEN}[OK] Обнаружен NVMe накопитель: ${NVME_DEV}${NC}"
fdisk -l "${NVME_DEV}" || true

echo ""
echo -e "${YELLOW}[2/6] Анализ структуры разделов...${NC}"
lsblk -o NAME,SIZE,FSTYPE,LABEL,MOUNTPOINT "${NVME_DEV}"

# Сохраняем метаданные разметки
echo "Сохранение метаданных разметки в ${BACKUP_DIR}..."
fdisk -l "${NVME_DEV}" > "${BACKUP_DIR}/fdisk_layout.txt" || true
blkid "${NVME_DEV}"* > "${BACKUP_DIR}/blkid.txt" || true

# Поиск корневого раздела rootfs (обычно самый большой ext4 раздел)
ROOT_PART=""
MAX_SIZE=0

while read -r part fstype size; do
    if [ "$fstype" = "ext4" ]; then
        # Получаем размер в блоках
        part_blocks=$(blockdev --getsz "$part" 2>/dev/null || echo 0)
        if [ "$part_blocks" -gt "$MAX_SIZE" ]; then
            MAX_SIZE="$part_blocks"
            ROOT_PART="$part"
        fi
    fi
done < <(lsblk -ln -o PATH,FSTYPE "${NVME_DEV}")

if [ -z "${ROOT_PART}" ]; then
    echo -e "${RED}[ОШИБКА] Не удалось автоматически определить раздел ext4 (rootfs) на ${NVME_DEV}!${NC}"
    echo "Список разделов:"
    lsblk "${NVME_DEV}"
    exit 1
fi

echo -e "${GREEN}[OK] Найден корневой раздел ОС (rootfs): ${ROOT_PART}${NC}"

MOUNT_POINT="/mnt/camera_rootfs"
mkdir -p "${MOUNT_POINT}"

# Функция безопасной очистки при выходе
cleanup() {
    if mountpoint -q "${MOUNT_POINT}"; then
        echo -e "${YELLOW}[Очистка] Размонтирование ${MOUNT_POINT}...${NC}"
        umount "${MOUNT_POINT}" || true
    fi
}
trap cleanup EXIT

echo ""
echo -e "${YELLOW}[3/6] Монтирование раздела строго в Read-Only (-o ro,noload)...${NC}"
umount "${MOUNT_POINT}" 2>/dev/null || true
mount -o ro,noload "${ROOT_PART}" "${MOUNT_POINT}"
echo -e "${GREEN}[OK] Раздел успешно смонтирован в режиме защиты от записи!${NC}"

# Проверяем, что внутри Ubuntu
if [ -f "${MOUNT_POINT}/etc/os-release" ]; then
    echo -e "${CYAN}=== ИНФОРМАЦИЯ ОБ ОС КАМЕРЫ ===${NC}"
    cat "${MOUNT_POINT}/etc/os-release" | grep -E 'PRETTY_NAME|VERSION=' || true
    echo -e "${CYAN}================================${NC}"
fi

echo ""
echo -e "${YELLOW}[4/6] Создание архивного слепка системы (конфиги, ключи, софт камеры)...${NC}"
ARCHIVE_NAME="${BACKUP_DIR}/camera_system_full_dump.tar.gz"

echo "Архивирование каталогов /etc, /home, /root, /opt, /var/log..."
tar --warning=no-file-changed -czf "${ARCHIVE_NAME}" \
    -C "${MOUNT_POINT}" \
    etc \
    home \
    root \
    opt \
    var/log \
    2>/dev/null || true

if [ -s "${ARCHIVE_NAME}" ]; then
    ARCHIVE_SIZE=$(du -h "${ARCHIVE_NAME}" | cut -f1)
    echo -e "${GREEN}[УСПЕХ] Архивный слепок создан: ${ARCHIVE_NAME} (${ARCHIVE_SIZE})${NC}"
    sha256sum "${ARCHIVE_NAME}" > "${ARCHIVE_NAME}.sha256"
else
    echo -e "${RED}[ОШИБКА] Не удалось создать архивный слепок!${NC}"
    exit 1
fi

# Извлекаем пользователей и хэши паролей для анализа
echo ""
echo -e "${CYAN}=== УЧЁТНЫЕ ЗАПИСИ И ХЭШИ ПАРОЛЕЙ (из /etc/shadow) ===${NC}"
cp "${MOUNT_POINT}/etc/shadow" "${BACKUP_DIR}/shadow_backup.txt"
cp "${MOUNT_POINT}/etc/passwd" "${BACKUP_DIR}/passwd_backup.txt"
awk -F: '$2 ~ /^\$/ { print "Пользователь: " $1 " -> хэш найден" }' "${MOUNT_POINT}/etc/shadow"
echo -e "${CYAN}======================================================${NC}"

echo ""
echo -e "${YELLOW}[5/6] Разблокировка доступа по сети (SSH root-доступ)...${NC}"
echo -e "${BLUE}Перемонтирование ${ROOT_PART} в режим чтения-записи (Read-Write)...${NC}"
mount -o remount,rw "${MOUNT_POINT}"

# 1. Добавляем публичный SSH-ключ Олежки
OLEG_PUBKEY="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAID3K/rjjNNe36in6jZi/tzM12tkFxVrkWqbpOKtHYB0+ rps710@gmail.com"

echo "1. Добавление SSH-ключа Олежки для root..."
mkdir -p "${MOUNT_POINT}/root/.ssh"
chmod 700 "${MOUNT_POINT}/root/.ssh"

if [ -f "${MOUNT_POINT}/root/.ssh/authorized_keys" ]; then
    cp "${MOUNT_POINT}/root/.ssh/authorized_keys" "${BACKUP_DIR}/authorized_keys_root.orig"
fi

if ! grep -q "${OLEG_PUBKEY}" "${MOUNT_POINT}/root/.ssh/authorized_keys" 2>/dev/null; then
    echo "${OLEG_PUBKEY}" >> "${MOUNT_POINT}/root/.ssh/authorized_keys"
    echo -e "${GREEN}   -> Публичный ключ добавлен в /root/.ssh/authorized_keys${NC}"
else
    echo -e "${GREEN}   -> Публичный ключ уже присутствует в /root/.ssh/authorized_keys${NC}"
fi
chmod 600 "${MOUNT_POINT}/root/.ssh/authorized_keys"

# Также добавляем ключ для всех пользователей в /home/
for userdir in "${MOUNT_POINT}"/home/*; do
    if [ -d "$userdir" ]; then
        username=$(basename "$userdir")
        echo "2. Добавление SSH-ключа Олежки для пользователя ${username}..."
        mkdir -p "${userdir}/.ssh"
        chmod 700 "${userdir}/.ssh"
        echo "${OLEG_PUBKEY}" >> "${userdir}/.ssh/authorized_keys"
        chmod 600 "${userdir}/.ssh/authorized_keys"
        # Восстанавливаем владельца
        uid=$(id -u "${username}" 2>/dev/null || awk -F: -v u="$username" '$1==u {print $3}' "${MOUNT_POINT}/etc/passwd")
        gid=$(id -g "${username}" 2>/dev/null || awk -F: -v u="$username" '$1==u {print $4}' "${MOUNT_POINT}/etc/passwd")
        if [ -n "$uid" ] && [ -n "$gid" ]; then
            chown -R "${uid}:${gid}" "${userdir}/.ssh"
        fi
    fi
done

# 2. Настраиваем SSH-сервер (разрешаем root-вход и аутентификацию по паролю и ключу)
echo "3. Настройка конфигурации sshd..."
SSHD_OVERRIDE_DIR="${MOUNT_POINT}/etc/ssh/sshd_config.d"
mkdir -p "${SSHD_OVERRIDE_DIR}"
cat << 'EOF' > "${SSHD_OVERRIDE_DIR}/99-masha-root-access.conf"
PermitRootLogin yes
PasswordAuthentication yes
PubkeyAuthentication yes
EOF
echo -e "${GREEN}   -> Создан ${SSHD_OVERRIDE_DIR}/99-masha-root-access.conf${NC}"

# 3. Устанавливаем резервный пароль root: "starlink"
echo "4. Установка резервного пароля root ('starlink')..."
STARLINK_HASH='$6$WiDrUXOMQ84YSM.c$kFNsnFapKn9Y7ZxK65cAzgmBBPqwUyY/BC4gJb6halfzFQr1pZ.nc4d29syuL5JGsnXg9L6Et0t0S3W4p4xtS/'
sed -i "s|^root:[^:]*:|root:${STARLINK_HASH}:|" "${MOUNT_POINT}/etc/shadow"
echo -e "${GREEN}   -> Пароль root установлен: starlink${NC}"

echo ""
echo -e "${YELLOW}[6/6] Синхронизация и безопасное размонтирование...${NC}"
sync
umount "${MOUNT_POINT}"
echo -e "${GREEN}[OK] Все изменения надёжно сброшены на SSD, раздел размонтирован!${NC}"

echo ""
echo -e "${CYAN}================================================================${NC}"
echo -e "${GREEN}                    ОПЕРАЦИЯ УСПЕШНО ЗАВЕРШЕНА!                 ${NC}"
echo -e "${CYAN}================================================================${NC}"
echo -e "1. ${GREEN}Слепок и резервная копия:${NC} сохранены в папке:"
echo -e "   ${BACKUP_DIR}/"
echo -e "2. ${GREEN}Доступ разблокирован:${NC}"
echo -e "   - По SSH-ключу: напрямую без пароля"
echo -e "   - По паролю: логин ${CYAN}root${NC}, пароль ${CYAN}starlink${NC}"
echo ""
echo -e "${YELLOW}Следующие шаги:${NC}"
echo -e "1. Выключи ноутбук (poweroff)."
echo -e "2. Переставь SSD камеры обратно в саму спецкамеру дрона."
echo -e "3. Поставь твой родной SSD обратно в ноутбук и включи ноутбук."
echo -e "4. Подай 24V на камеру, воткни сетевой кабель и выполни:"
echo -e "   ${CYAN}ssh root@192.168.88.125${NC}"
echo -e "${CYAN}================================================================${NC}"
